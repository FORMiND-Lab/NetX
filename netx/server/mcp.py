from __future__ import annotations
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import threading
import time
import uuid
import anyio
from mcp.server.fastmcp import Context, FastMCP
from netx.application.service import Investigation
from netx.application.presentation import present_evidence
from netx.application.toolchain import diagnose_environment, ensure_tool_path
from netx.domain.identity import implementation_id
from netx.domain.unknowns import RecordUnknown, UpdateUnknown, Status


_HEAVY_OPERATIONS = frozenset({
    'check_artifact', 'check_rewrite', 'recover_portfolio', 'recover_arithmetic',
    'recover_idioms', 'recover', 'solve', 'prove_component_chunk',
    'propose_shifted_hierarchy', 'pack_weighted_sum', 'improve_patch',
    'combine', 'rectify_all',
})


def _parse_max_concurrent_proofs(override: int | None = None) -> int:
    if override is not None:
        return max(1, int(override))
    raw = os.environ.get('NETX_MAX_CONCURRENT_PROOFS', '').strip()
    if raw:
        try:
            return max(1, int(raw))
        except ValueError:
            pass
    return 3


def _parse_sync_wait_cap(override: float | None = None) -> float | None:
    if override is not None:
        val = float(override)
        return max(0.05, val) if val > 0 else None
    raw = os.environ.get('NETX_MCP_SYNC_WAIT_CAP_S', '').strip().lower()
    if not raw or raw in ('0', 'off', 'false', 'none'):
        return None
    try:
        val = float(raw)
        return max(1.0, val) if val > 0 else None
    except ValueError:
        return None


def _parse_toolset(override: str | None = None) -> str:
    raw = (override if override is not None else os.environ.get('NETX_MCP_TOOLSET', '')).strip().lower()
    if not raw:
        return 'full'
    if raw not in ('core', 'full'):
        raise ValueError("toolset must be 'core' or 'full'")
    return raw


class _BackgroundJob:
    """In-process tracked worker job allowing long proofs to outlive short MCP client RPC caps."""

    def __init__(self, job_id: str, tool: str, session_id: str | None, budget_s: float, *, heavy: bool, view_fn):
        self.job_id = job_id
        self.call_tag = job_id[:8]
        self.tool = tool
        self.session_id = session_id
        self.budget_s = float(budget_s)
        self.heavy = bool(heavy)
        self.view_fn = view_fn
        self.started = time.monotonic()
        self.finished_at: float | None = None
        self.stage = 'queued' if heavy else 'running'
        self.cancel_event = threading.Event()
        self.done_event = threading.Event()
        self.result = None
        self.error: BaseException | None = None
        self.detached = False

    def elapsed(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return round(max(0.0, end - self.started), 2)

    def snapshot(self, *, hint: str | None = None) -> dict:
        status = 'pending' if not self.done_event.is_set() else (
            'cancelled' if self.stage == 'cancelled' else ('error' if self.error is not None else 'done')
        )
        snap = {
            'status': status,
            'job_id': self.job_id,
            'tool': self.tool,
            'session_id': self.session_id,
            'stage': self.stage,
            'elapsed_seconds': self.elapsed(),
            'budget_seconds': round(self.budget_s, 1),
        }
        if self.error is not None:
            snap['error_type'] = type(self.error).__name__
            snap['reason'] = str(self.error)
        if hint is not None:
            snap['hint'] = hint
        elif status == 'pending':
            snap['hint'] = (
                f"Job {self.job_id} is {self.stage} in background ({snap['elapsed_seconds']}s/{snap['budget_seconds']}s). "
                f"Call poll_job(job_id={self.job_id!r}, wait_seconds=45) to wait for the final proof record, "
                f"or cancel_job(job_id={self.job_id!r}) to stop it. status='pending' is NEVER a proof."
            )
        return snap


class _JobManager:
    """Bounded-concurrency background worker manager for MCP long-running proof tools."""

    def __init__(self, max_proofs: int, logger: logging.Logger | None = None):
        self.max_proofs = max(1, int(max_proofs))
        self._sem = threading.Semaphore(self.max_proofs)
        self._lock = threading.Lock()
        self._active_proofs = 0
        self._jobs: dict[str, _BackgroundJob] = {}
        self._logger = logger

    @property
    def active_proofs(self) -> int:
        with self._lock:
            return self._active_proofs

    @property
    def active_jobs_count(self) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values() if not j.done_event.is_set())

    def _prune_locked(self) -> None:
        done_jobs = sorted(
            (j for j in self._jobs.values() if j.done_event.is_set()),
            key=lambda j: j.finished_at or j.started,
        )
        while len(done_jobs) > 64:
            victim = done_jobs.pop(0)
            self._jobs.pop(victim.job_id, None)

    def submit(
        self,
        tool: str,
        session_id: str | None,
        budget_s: float,
        fn,
        *,
        heavy: bool,
        view_fn=None,
    ) -> _BackgroundJob:
        job = _BackgroundJob(uuid.uuid4().hex[:16], tool, session_id, budget_s, heavy=heavy, view_fn=view_fn or (lambda r: r))
        with self._lock:
            self._jobs[job.job_id] = job
            self._prune_locked()
            cur_slots = self._active_proofs
        if self._logger is not None:
            slots = f' slots={cur_slots}/{self.max_proofs}' if heavy else ''
            self._logger.info(
                'call_start id=%s job_id=%s tool=%s heavy=%s budget=%.1fs%s',
                job.call_tag, job.job_id, tool, heavy, budget_s, slots,
            )

        def _worker():
            acquired = False
            try:
                if heavy:
                    q_start = time.monotonic()
                    while not acquired:
                        if job.cancel_event.is_set():
                            job.stage = 'cancelled'
                            return
                        if job.budget_s > 0 and (time.monotonic() - job.started) >= job.budget_s:
                            raise TimeoutError(f'{tool} exceeded budget ({job.budget_s:.1f}s) while queued for a proof slot')
                        acquired = self._sem.acquire(timeout=0.05)
                    waited = time.monotonic() - q_start
                    if waited >= 0.05 and self._logger is not None:
                        self._logger.info('queue_acquired id=%s job_id=%s tool=%s waited=%.2fs', job.call_tag, job.job_id, tool, waited)
                    with self._lock:
                        self._active_proofs += 1
                if job.cancel_event.is_set():
                    job.stage = 'cancelled'
                    return
                job.stage = 'running'
                job.result = fn(job.cancel_event)
                job.stage = 'cancelled' if job.cancel_event.is_set() else 'done'
            except Exception as exc:
                if job.cancel_event.is_set():
                    job.stage = 'cancelled'
                else:
                    job.error = exc
                    job.stage = 'error'
            finally:
                if acquired:
                    with self._lock:
                        self._active_proofs = max(0, self._active_proofs - 1)
                    self._sem.release()
                job.finished_at = time.monotonic()
                job.done_event.set()
                if self._logger is not None:
                    elapsed = job.elapsed()
                    if job.stage == 'cancelled':
                        self._logger.warning('call_cancelled id=%s job_id=%s tool=%s elapsed=%.2fs', job.call_tag, job.job_id, tool, elapsed)
                    elif job.error is not None:
                        self._logger.error(
                            'call_error id=%s job_id=%s tool=%s elapsed=%.2fs err=%r',
                            job.call_tag, job.job_id, tool, elapsed, job.error, exc_info=job.error,
                        )
                    else:
                        st = job.result.get('status') if isinstance(job.result, dict) else None
                        ev = job.result.get('evidence_id') if isinstance(job.result, dict) else None
                        self._logger.info(
                            'call_done id=%s job_id=%s tool=%s status=%s evidence=%s elapsed=%.2fs',
                            job.call_tag, job.job_id, tool, st, (ev[:12] if isinstance(ev, str) else None), elapsed,
                        )

        t = threading.Thread(target=_worker, name=f'netx-job-{job.call_tag}', daemon=True)
        t.start()
        return job

    def get(self, job_id: str) -> _BackgroundJob:
        with self._lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise ValueError(f'unknown job_id: {job_id!r}')
        return job

    def list_snapshots(self) -> list[dict]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.started, reverse=True)
        return [j.snapshot() for j in jobs[:32]]

    def cancel(self, job_id: str) -> dict:
        job = self.get(job_id)
        if not job.done_event.is_set():
            job.cancel_event.set()
            if self._logger is not None:
                self._logger.warning('call_cancel_requested id=%s job_id=%s tool=%s stage=%s elapsed=%.2fs', job.call_tag, job.job_id, job.tool, job.stage, job.elapsed())
        return job.snapshot(hint=(
            f'Cancellation requested for job {job_id}; worker process group is being torn down.'
            if not job.done_event.is_set() else None
        ))

    async def wait_for(
        self,
        job: _BackgroundJob,
        ctx: Context | None,
        *,
        wait_s: float | None,
        cancel_on_abort: bool,
        heartbeat_s: float = 10.0,
    ) -> dict:
        wait_deadline = (time.monotonic() + float(wait_s)) if wait_s is not None else None
        try:
            while not job.done_event.is_set():
                if wait_deadline is not None:
                    rem = wait_deadline - time.monotonic()
                    if rem <= 0.0:
                        if not job.detached and self._logger is not None:
                            job.detached = True
                            self._logger.info(
                                'call_detached id=%s job_id=%s tool=%s stage=%s elapsed=%.2fs wait_cap=%.1fs',
                                job.call_tag, job.job_id, job.tool, job.stage, job.elapsed(), float(wait_s),
                            )
                        return job.snapshot()
                    slice_s = min(heartbeat_s, rem)
                else:
                    slice_s = heartbeat_s
                finished = await anyio.to_thread.run_sync(
                    lambda s=slice_s: job.done_event.wait(timeout=s),
                    abandon_on_cancel=True,
                )
                if finished or job.done_event.is_set():
                    break
                if wait_deadline is not None and time.monotonic() >= wait_deadline:
                    continue
                if ctx is not None:
                    elapsed = job.elapsed()
                    try:
                        await ctx.report_progress(
                            round(elapsed, 1),
                            round(job.budget_s, 1) if job.budget_s > 0 else None,
                            f'{job.tool} {job.stage} ({elapsed:.0f}s/{job.budget_s:.0f}s)',
                        )
                    except Exception:
                        pass
        except BaseException:
            if cancel_on_abort and not job.done_event.is_set():
                job.cancel_event.set()
            raise

        if job.error is not None:
            raise job.error
        if job.stage == 'cancelled':
            return job.snapshot()
        return job.view_fn(job.result)


def _build_mcp_logger(workspace_root: Path) -> tuple[logging.Logger, Path | None]:
    """Create a file-only rotating logger (never writes to stdout/stderr)."""
    raw = os.environ.get('NETX_MCP_LOG_PATH', '').strip()
    logger = logging.getLogger(f'netx.mcp.{uuid.uuid4().hex[:8]}')
    logger.setLevel(logging.INFO)
    logger.propagate = False
    if raw.lower() in ('0', 'off', 'false', 'none'):
        logger.addHandler(logging.NullHandler())
        return logger, None
    log_path = Path(raw).expanduser() if raw else (Path(workspace_root) / 'mcp-server.log')
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_path, maxBytes=10 * 1024 * 1024, backupCount=3, encoding='utf-8',
        )
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)s [pid=%(process)d] %(message)s',
            datefmt='%Y-%m-%dT%H:%M:%S',
        ))
        logger.addHandler(handler)
        return logger, log_path
    except OSError:
        logger.addHandler(logging.NullHandler())
        return logger, None


async def _run_with_progress(
    ctx: Context | None,
    label: str,
    budget_s: float,
    fn,
    *,
    heartbeat_s: float = 10.0,
    limiter: anyio.CapacityLimiter | None = None,
    logger: logging.Logger | None = None,
):
    """Run blocking Investigation work in a worker thread with periodic MCP progress heartbeats.

    Keeps the FastMCP event loop responsive to lightweight calls (operations/check_environment)
    even during long formal proofs, bounds heavy proof concurrency via an optional CapacityLimiter,
    resets progress-aware MCP client timeouts, logs full lifecycle/errors to the rotating server log,
    and triggers immediate worker process-tree cancellation if the client cancels the RPC.
    """
    call_tag = uuid.uuid4().hex[:8]
    cancel_event = threading.Event()
    done = anyio.Event()
    started = time.monotonic()
    stage = 'queued' if limiter is not None else 'running'
    outcome: dict = {}

    if logger is not None:
        slots = f' slots={limiter.borrowed_tokens}/{int(limiter.total_tokens)}' if limiter is not None else ''
        logger.info('call_start id=%s tool=%s heavy=%s budget=%.1fs%s', call_tag, label, limiter is not None, budget_s, slots)

    async def _heartbeat():
        while not done.is_set():
            with anyio.move_on_after(heartbeat_s):
                await done.wait()
            if done.is_set():
                break
            elapsed = time.monotonic() - started
            if ctx is not None:
                try:
                    await ctx.report_progress(
                        round(elapsed, 1),
                        round(budget_s, 1) if budget_s > 0 else None,
                        f'{label} {stage} ({elapsed:.0f}s/{budget_s:.0f}s)',
                    )
                except Exception:
                    pass

    async def _execute_fn():
        nonlocal stage
        stage = 'running'
        outcome['value'] = await anyio.to_thread.run_sync(
            lambda: fn(cancel_event),
            abandon_on_cancel=True,
        )

    async def _runner():
        try:
            if limiter is not None:
                q_start = time.monotonic()
                async with limiter:
                    waited = time.monotonic() - q_start
                    if waited >= 0.05 and logger is not None:
                        logger.info('queue_acquired id=%s tool=%s waited=%.2fs', call_tag, label, waited)
                    if budget_s > 0 and (time.monotonic() - started) >= budget_s:
                        raise TimeoutError(f'{label} exceeded budget ({budget_s:.1f}s) while queued for a proof slot')
                    await _execute_fn()
            else:
                await _execute_fn()
        except Exception as exc:
            outcome['error'] = exc
        finally:
            done.set()

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_heartbeat)
            await _runner()
            tg.cancel_scope.cancel()
    except BaseException:
        cancel_event.set()
        if logger is not None:
            logger.warning('call_cancelled id=%s tool=%s stage=%s elapsed=%.2fs', call_tag, label, stage, time.monotonic() - started)
        raise
    elapsed = time.monotonic() - started
    if 'error' in outcome:
        if logger is not None:
            logger.error('call_error id=%s tool=%s elapsed=%.2fs err=%r', call_tag, label, elapsed, outcome['error'], exc_info=outcome['error'])
        raise outcome['error']
    val = outcome['value']
    if logger is not None:
        st = val.get('status') if isinstance(val, dict) else None
        ev = val.get('evidence_id') if isinstance(val, dict) else None
        logger.info('call_done id=%s tool=%s status=%s evidence=%s elapsed=%.2fs', call_tag, label, st, (ev[:12] if isinstance(ev, str) else None), elapsed)
    return val


_CORE_INSTRUCTIONS = (
    'NetX neuro-symbolic RTL reverse-engineering, formal equivalence verification, and functional ECO server.\n'
    'Core soundness rules: candidate, observed, sim_only, pending, and unknown results are NEVER proofs; only status="proved" '
    'certifies equivalence. Every call records immutable evidence; use expected_revision to guard concurrent edits.\n'
    'Default Reverse-RTL workflow (4 steps, even on a one-sentence request):\n'
    '1. Call open_target(path=...) first to inspect ports, gate_histogram, max_depth, and recommended_timeouts.\n'
    '2. Run a bounded automatic baseline probe: recover_rtl(session_id) (defaults to mode="portfolio", timeout=60s).\n'
    '   - If status="proved" and quality_accepted=True (cost <=30% of original primitive gates): immediately materialize via '
    'export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>).\n'
    '   - If status="proved" with cost >30% (quality_warning): save as baseline and simplify via check_rtl_rewrite.\n'
    '   - If status="unknown": move directly to white-box analysis and write high-level behavioral RTL.\n'
    '3. Verify handwritten RTL via check_rtl(session_id, verilog_path=...) — pick the verification route from the high-level '
    'structure you authored: use direct check_rtl for single-stage/control/structurally-close RTL, or pass strategy '
    '({cuts:[...]}, {split:{controls:[...]}}, or {bridge:{verilog:...}}) upfront when you already know the RTL is a deep '
    'multi-stage arithmetic pipeline, narrow-control dispatched datapath, or structurally far from the netlist (proving a '
    'structurally aligned baseline first and refactoring via check_rtl_rewrite is often much faster). Do NOT run a mandatory '
    'audit_rtl_cost -> sim_only -> full 3-call sequence; keep background=False by default, only poll_job(wait_seconds=45) on '
    'status="pending", and combine your semantic understanding with timeout_telemetry if unknown.\n'
    '4. Always deliver proved RTL via export_artifact BEFORE optimizing (protected against overwriting a lower-cost proved file). '
    'After saving your first proved passing baseline (<=30% cost), inspect rtl_cost_audit and run at most 3 check_rtl_rewrite '
    'optimization attempts (exporting each strictly cheaper proved artifact immediately); stop after <=3 attempts or when near-minimal.\n'
    'For ECO: open_target(path=G1, task="eco", old_spec=R1, golden=R2) or open_target(path=F, task="eco-weighted", golden=G, weights=W), '
    'then call solve_eco(session_id) and export_artifact(...).'
)

_SERVER_INSTRUCTIONS = (
    _CORE_INSTRUCTIONS
    + '\nFull-toolset extras: operations(session_id, summary=True) lists stable symbolic ops (pass include_legacy=True for legacy ops), '
    'and invoke/invoke_batch expose expert overlay ops (replace, focus, define, cone, frontier, simulate).'
)


def _read_verilog_arg(verilog: str | None, verilog_path: str | None) -> str:
    if (verilog is None) == (verilog_path is None):
        raise ValueError('provide exactly one of verilog or verilog_path')
    if verilog is not None:
        return verilog
    p = Path(verilog_path).expanduser()
    if not p.is_file():
        raise ValueError(f'verilog_path does not exist or is not a regular file: {verilog_path}')
    data = p.read_bytes()
    if len(data) > 2_000_000:
        raise ValueError('verilog_path exceeds 2 MB limit')
    return data.decode('utf-8')


def _recommended_timeouts(app: Investigation, session_id: str) -> dict:
    default = {'abc_timeout': 60.0, 'arithmetic_timeout': 45.0, 'outer_timeout': 180.0, 'cold_first_call_extra_s': 30.0}
    try:
        items = app.ledger.page(session_id, 0, 5).get('items', [])
        for item in items:
            if item.get('operation') == 'overview':
                rec = (item.get('result') or {}).get('recommended_timeouts')
                if isinstance(rec, dict) and 'abc_timeout' in rec:
                    return rec
    except Exception:
        pass
    return default


def create_server(workspace=None,response_view='compact',artifact_directory=None,allow_export_to_path=False,max_concurrent_proofs:int|None=None,sync_wait_cap_s:float|None=None,toolset:str|None=None):
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    active_toolset=_parse_toolset(toolset)
    app=Investigation(workspace)
    max_proofs=_parse_max_concurrent_proofs(max_concurrent_proofs)
    wait_cap=_parse_sync_wait_cap(sync_wait_cap_s)
    mcp_log,log_path=_build_mcp_logger(app.ledger.root)
    jobs=_JobManager(max_proofs,logger=mcp_log)
    mcp_log.info('startup pid=%d impl=%s toolset=%s workspace=%s max_concurrent_proofs=%d sync_wait_cap_s=%s',os.getpid(),implementation_id()[:12],active_toolset,app.ledger.root,max_proofs,wait_cap)
    def view(record):return present_evidence(app,record,response_view)
    def view_batch(result):
        out=dict(result)
        out['records']=[view(r) for r in result['records']]
        return out
    async def _dispatch(ctx,label,session_id,budget_s,fn,*,heavy:bool,background:bool=False,view_fn=view):
        job=jobs.submit(label,session_id,budget_s,fn,heavy=heavy,view_fn=view_fn)
        if background:
            return job.snapshot()
        return await jobs.wait_for(job,ctx,wait_s=wait_cap,cancel_on_abort=True)
    server=FastMCP('netx',instructions=_CORE_INSTRUCTIONS if active_toolset=='core' else _SERVER_INSTRUCTIONS)

    if active_toolset=='full':
        @server.tool()
        async def check_environment()->dict:
            """Check local EDA binaries (yosys, yosys-abc, arisca, bitwuzla), Python extras, and live MCP server status/log path."""
            diag=await anyio.to_thread.run_sync(lambda: diagnose_environment(app.ledger.root))
            diag['mcp_server']={
                'pid':os.getpid(),
                'implementation':implementation_id()[:12],
                'toolset':active_toolset,
                'max_concurrent_proofs':max_proofs,
                'active_proofs':jobs.active_proofs,
                'active_jobs':jobs.active_jobs_count,
                'sync_wait_cap_s':wait_cap,
                'log_path':str(log_path) if log_path is not None else None,
            }
            return diag

    @server.tool()
    async def open_target(path:str,task:str='reverse',golden:str|None=None,old_spec:str|None=None,weights:str|None=None,seed:int=0,structural_view:bool=False,ctx:Context|None=None)->dict:
        """Snapshot a reverse/ECO target and bind an explicit provider. Returns session_id, overview (ports, gate_histogram, max_depth, recommended_timeouts), and next-step guidance. Functional ECO (task='eco') needs old_spec and golden; 'eco-weighted' needs golden and optional weights. structural_view=true analyzes an AIGER target through a primitive-gate Verilog view proved equivalent to it."""
        req=dict(path=path,task=task,golden=golden,old_spec=old_spec,weights=weights,seed=seed,structural_view=structural_view)
        return await _dispatch(ctx,'open_target',None,60.0,lambda _ce: app.open(req),heavy=False,view_fn=lambda r: r)

    @server.tool()
    async def audit_rtl_cost(session_id:str,verilog:str|None=None,verilog_path:str|None=None,ctx:Context|None=None)->dict:
        """Fast (<0.5s warm) official Appendix A/B source-RTL cost audit against the opened target (denominator = original primitive gate count). Pass verilog_path (preferred) or inline verilog. Use when actively trimming cost; check_rtl already includes cost audit."""
        text=_read_verilog_arg(verilog,verilog_path)
        return await _dispatch(ctx,'audit_cost',session_id,60.0,lambda ce: app.call(dict(session_id=session_id,operation='audit_cost',arguments={'verilog':text},timeout=60.0),cancel_event=ce),heavy=False)

    @server.tool()
    async def check_rtl(session_id:str,verilog:str|None=None,verilog_path:str|None=None,sim_only:bool=False,strategy:dict|None=None,witnesses:dict[str,str]|None=None,abc_timeout:float|None=None,arithmetic_timeout:float|None=None,timeout:float|None=None,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
        """Verify closed combinational candidate RTL against every original output. Pass verilog_path (preferred) or inline verilog. Full mode (sim_only=False) already runs CEX replay, multi-density simulation, Appendix A/B cost audit, and formal proof in one call (auto-applies recommended_timeouts when omitted). Keep background=False so fast proofs return immediately; only poll_job when status='pending' is returned. Optional untrusted strategy supports {cuts:[...]}, {split:{controls:[...]}}, or {bridge:{verilog:...}}."""
        text=_read_verilog_arg(verilog,verilog_path)
        rec_to=await anyio.to_thread.run_sync(lambda: _recommended_timeouts(app,session_id))
        if sim_only:
            eff_abc=float(abc_timeout if abc_timeout is not None else 60.0)
            eff_outer=float(timeout if timeout is not None else max(120.0,eff_abc+30.0))
            args={'verilog':text,'sim_only':True,'abc_timeout':eff_abc}
            is_heavy=False
            label='check_rtl(sim_only)'
        else:
            eff_abc=float(abc_timeout if abc_timeout is not None else rec_to['abc_timeout'])
            eff_arith=float(arithmetic_timeout if arithmetic_timeout is not None else rec_to.get('arithmetic_timeout',min(eff_abc,60.0)))
            default_outer=max(float(rec_to.get('outer_timeout',eff_abc+60.0))+float(rec_to.get('cold_first_call_extra_s',30.0)),eff_abc+60.0)
            eff_outer=min(1800.0,float(timeout if timeout is not None else default_outer))
            args={'verilog':text,'abc_timeout':eff_abc,'arithmetic_timeout':eff_arith}
            if strategy is not None:args['strategy']=strategy
            if witnesses is not None:args['witnesses']=witnesses
            is_heavy=True
            label='check_rtl'
        enqueued=time.monotonic()
        return await _dispatch(
            ctx,label,session_id,eff_outer,
            lambda ce: app.call(dict(session_id=session_id,operation='check_artifact',arguments=args,timeout=max(1.0,eff_outer-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            heavy=is_heavy,background=background,
        )

    @server.tool()
    async def check_rtl_rewrite(session_id:str,evidence_id:str,artifact_sha256:str,verilog:str|None=None,verilog_path:str|None=None,abc_timeout:float=60.0,timeout:float=180.0,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
        """Verify simplified candidate RTL against an already-proved same-session baseline (evidence_id + artifact_sha256) by transitivity. Pass verilog_path (preferred) or inline verilog. Keep background=False by default so fast rewrites return immediately."""
        text=_read_verilog_arg(verilog,verilog_path)
        enqueued=time.monotonic()
        return await _dispatch(
            ctx,'check_rtl_rewrite',session_id,float(timeout),
            lambda ce: app.call(dict(session_id=session_id,operation='check_rewrite',arguments={'evidence_id':evidence_id,'artifact_sha256':artifact_sha256,'verilog':text,'abc_timeout':abc_timeout},timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            heavy=True,background=background,
        )

    @server.tool()
    async def recover_rtl(session_id:str,mode:str='portfolio',abc_timeout:float=20.0,timeout:float=90.0,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
        """Run automatic bounded RTL recovery on an opened reverse target (fast first-step probe; defaults to mode='portfolio', timeout=90s). mode='portfolio' (recommended: arithmetic + weighted + idioms), 'idioms' (decoders/mux/shifts/popcount/LUTs), or 'arithmetic' (exact polynomial arithmetic). Returns proved candidate, cost audit, evidence_id, and artifact_sha256 ready for export_artifact or check_rtl_rewrite."""
        op_map={'idioms':'recover_idioms','arithmetic':'recover_arithmetic','portfolio':'recover_portfolio'}
        if mode not in op_map:
            raise ValueError("mode must be one of 'portfolio', 'idioms', or 'arithmetic'")
        enqueued=time.monotonic()
        def _run(ce):
            rem=max(1.0,float(timeout)-(time.monotonic()-enqueued))
            args={'budget_s':max(1.0,rem-10.0)} if mode=='arithmetic' else {'abc_timeout':min(float(abc_timeout),rem)}
            return app.call(dict(session_id=session_id,operation=op_map[mode],arguments=args,timeout=rem,expected_revision=expected_revision),cancel_event=ce)
        return await _dispatch(ctx,f'recover_rtl({mode})',session_id,float(timeout),_run,heavy=True,background=background)

    @server.tool()
    async def solve_eco(session_id:str,strategy:str|None=None,budget_s:float=160.0,timeout:float|None=None,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
        """Run bounded ECO patch synthesis for an opened task='eco' (default strategy='guided', or 'bitwise'/'frontier') or task='eco-weighted' (default strategy='sequential', or 'joint'/'best') session. Returns proved patch, cost, evidence_id, and artifact_sha256 ready for export_artifact."""
        def _resolve_strategy():
            _,target,_=app.ledger.get(session_id)
            task=target.get('task')
            if task=='eco':
                chosen=strategy or 'guided'
                if chosen not in ('guided','bitwise','frontier'):
                    raise ValueError("task='eco' strategy must be 'guided', 'bitwise', or 'frontier'")
                return chosen
            if task=='eco-weighted':
                chosen=strategy or 'sequential'
                if chosen not in ('sequential','joint','best'):
                    raise ValueError("task='eco-weighted' strategy must be 'sequential', 'joint', or 'best'")
                return chosen
            raise ValueError("solve_eco requires a session opened with task='eco' or 'eco-weighted'")
        eff_strategy=await anyio.to_thread.run_sync(_resolve_strategy)
        eff_budget=max(1.0,min(float(budget_s),1800.0))
        eff_timeout=min(1800.0,float(timeout if timeout is not None else eff_budget+30.0))
        enqueued=time.monotonic()
        return await _dispatch(
            ctx,f'solve_eco({eff_strategy})',session_id,eff_timeout,
            lambda ce: app.call(dict(session_id=session_id,operation='solve',arguments={'strategy':eff_strategy,'budget_s':eff_budget},timeout=max(1.0,eff_timeout-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            heavy=True,background=background,
        )

    @server.tool()
    async def poll_job(job_id:str|None=None,wait_seconds:float=45.0,ctx:Context|None=None)->dict:
        """Wait for a background/pending NetX proof job (or omit job_id to list active and recent jobs). Defaults to wait_seconds=45s and returns immediately as soon as the job finishes (avoid short 1s polling loops)."""
        if job_id is None:
            return {
                'jobs':jobs.list_snapshots(),
                'active_proofs':jobs.active_proofs,
                'max_concurrent_proofs':max_proofs,
                'sync_wait_cap_s':wait_cap,
            }
        job=jobs.get(job_id)
        eff_wait=max(0.0,min(float(wait_seconds),300.0))
        if wait_cap is not None:
            eff_wait=min(eff_wait,wait_cap)
        return await jobs.wait_for(job,ctx,wait_s=eff_wait,cancel_on_abort=False)

    @server.tool()
    async def cancel_job(job_id:str)->dict:
        """Cancel a queued or running background NetX proof job and immediately tear down its worker process group."""
        return jobs.cancel(job_id)

    @server.tool()
    async def inspect_evidence(evidence_id:str,field:str|None=None,offset:int=0,limit:int=100000)->dict:
        """Read evidence; field is an exact result key or /nested/JSON/pointer, paged in characters."""
        return await anyio.to_thread.run_sync(lambda: app.evidence(evidence_id,field,offset,limit))

    if active_toolset=='full':
        @server.tool()
        async def list_sessions()->list[dict]:
            """List durable investigations, including those created through CLI."""
            return await anyio.to_thread.run_sync(app.ledger.sessions)

        @server.tool()
        async def operations(session_id:str,operation:str|None=None,summary:bool=False,include_legacy:bool=False)->dict:
            """Discover this target's operations. Use summary=true for stable core operations (pass include_legacy=true to also list legacy/experimental ops), or operation for one exact JSON schema."""
            return await anyio.to_thread.run_sync(lambda: app.operations(session_id,operation,summary,include_legacy=include_legacy))

        @server.tool()
        async def invoke(session_id:str,operation:str,arguments:dict,timeout:float=60.0,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
            """Execute a validated symbolic operation with a hard deadline and atomic snapshot commit. Set background=True (or poll returned status='pending') for long operations."""
            is_heavy=operation in _HEAVY_OPERATIONS and not (operation=='check_artifact' and bool((arguments or {}).get('sim_only')))
            enqueued=time.monotonic()
            return await _dispatch(
                ctx,f'invoke({operation})',session_id,float(timeout),
                lambda ce: app.call(dict(session_id=session_id,operation=operation,arguments=arguments,timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
                heavy=is_heavy,background=background,
            )

        @server.tool()
        async def invoke_batch(session_id:str,calls:list[dict],timeout:float=60.0,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
            """Run 1–8 already planned calls in order. Items: operation, arguments, optional timeout.
            Stop on unknown/refuted/error; committed prefixes remain. Each item has
            its own evidence, not a batch proof. No dynamic references or branching.
            """
            is_heavy=any(isinstance(c,dict) and c.get('operation') in _HEAVY_OPERATIONS for c in (calls or []))
            enqueued=time.monotonic()
            return await _dispatch(
                ctx,'invoke_batch',session_id,float(timeout),
                lambda ce: app.batch(dict(session_id=session_id,calls=calls,timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
                heavy=is_heavy,background=background,view_fn=view_batch,
            )

        @server.tool()
        async def list_evidence(session_id:str,offset:int=0,limit:int=20)->dict:
            """Page through chronological immutable evidence."""
            def _load():
                page=app.ledger.page(session_id,offset,limit)
                page['items']=[view(app.compact(r)) for r in page['items']]
                return page
            return await anyio.to_thread.run_sync(_load)

        @server.tool()
        async def list_unknowns(session_id:str)->list[dict]:
            """Unresolved-at-observation records; a later proof cannot rewrite an old timeout."""
            return await anyio.to_thread.run_sync(lambda: app.ledger.unknowns(session_id))

        @server.tool()
        async def record_unknown(session_id:str,question:RecordUnknown,expected_session_revision:int|None=None)->dict:
            """Record a scoped analyst question with immutable history; never a circuit proof.
            question: question, domain, optional anchor_evidence_id, severity,
            supporting_evidence_ids, contradicting_evidence_ids, recommended_probes
            [{operation,rationale}], relationships [{type,unknown_id}].
            """
            return await anyio.to_thread.run_sync(lambda: app.record_unknown(session_id,question.model_dump(),expected_session_revision))

        @server.tool()
        async def update_unknown(session_id:str,update:UpdateUnknown,expected_session_revision:int|None=None)->dict:
            """Replace a question's mutable details with expected_revision and unknown_id.
            status: open/investigating/blocked/contradicted/resolved. Resolved needs
            resolution {disposition: verified/withdrawn/out-of-scope, rationale,
            evidence_ids}. Verified needs a supporting proof matching the immutable
            anchor's operation and semantic scope; prose alone cannot resolve it.
            Supply all desired mutable fields; omitted collections become empty.
            """
            return await anyio.to_thread.run_sync(lambda: app.update_unknown(session_id,update.model_dump(),expected_session_revision))

        @server.tool()
        async def list_unknown_registry(session_id:str,status:Status|None=None,offset:int=0,limit:int=50,history:bool=False)->dict:
            """Page current analyst questions or complete immutable revisions.
            list_unknowns separately preserves historical operation failures.
            """
            return await anyio.to_thread.run_sync(lambda: app.ledger.unknown_registry(session_id,status,offset,limit,history))

        @server.tool()
        async def export_evidence_bundle(session_id:str,path:str)->dict:
            """Export an auditable evidence bundle to a new explicit file."""
            return await anyio.to_thread.run_sync(lambda: app.export(session_id,path))

    if artifact_directory is not None:
        @server.tool()
        async def export_artifact(session_id:str,evidence_id:str,artifact_sha256:str,filename:str|None=None,protect_proved:bool=True,force:bool=False)->dict:
            """Save explicitly selected recorded RTL and untrusted hints to the host-configured directory.
            Exact SHA required. Optional filename (e.g. 'recovered.v') overrides default task slot name.
            With protect_proved=True (default), refuses to overwrite an existing proved file with an unproved or higher-cost artifact unless force=True.
            """
            return await anyio.to_thread.run_sync(lambda: app.export_artifact(session_id,evidence_id,artifact_sha256,artifact_directory,filename=filename,protect_proved=protect_proved,force=force))
    elif allow_export_to_path:
        @server.tool()
        async def export_artifact(session_id:str,evidence_id:str,artifact_sha256:str,directory:str|None=None,path:str|None=None,filename:str|None=None,protect_proved:bool=True,force:bool=False)->dict:
            """Save explicitly selected recorded RTL to `path` (e.g. '/work/recovered.v') or `directory` (+ optional `filename`, default candidate.v/patch.v).
            Exact SHA required; creates no symlinks and never grants a proof.
            With protect_proved=True (default), refuses to overwrite an existing proved file in this session with an unproved or higher-cost artifact unless force=True.
            """
            def _do():
                if path is not None:
                    if directory is not None:
                        raise ValueError('provide only one of path or directory')
                    p=Path(path).expanduser().resolve()
                    if p.suffix.lower() in ('.v','.sv'):
                        if filename is not None and filename != p.name:
                            raise ValueError('filename conflicts with file path basename')
                        dest=p.parent
                        eff_name=p.name
                    else:
                        dest=p
                        eff_name=filename
                elif directory is not None:
                    dest=Path(directory).expanduser().resolve()
                    eff_name=filename
                else:
                    raise ValueError('provide path or directory')
                dest.mkdir(parents=True,exist_ok=True)
                return app.export_artifact(session_id,evidence_id,artifact_sha256,dest,filename=eff_name,protect_proved=protect_proved,force=force)
            return await anyio.to_thread.run_sync(_do)

    return server


def main():
    ensure_tool_path()
    workspace=os.environ.get('NETX_WORKSPACE') or str(Path.home()/'.cache'/'netx'/'workspace')
    allow_export=os.environ.get('NETX_ALLOW_EXPORT_PATH','').strip().lower() in ('1','true','yes')
    create_server(
        workspace=workspace,
        response_view=os.environ.get('NETX_RESPONSE_VIEW','compact'),
        artifact_directory=os.environ.get('NETX_ARTIFACT_DIRECTORY'),
        allow_export_to_path=allow_export,
        toolset=os.environ.get('NETX_MCP_TOOLSET') or None,
    ).run()


if __name__=='__main__':main()
