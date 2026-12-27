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
from netx.audit import (
    AuditManager,
    SemanticAuditManager,
    audit_batch_calls as _audit_batch_calls,
    audit_cone_behavior as _audit_cone_behavior,
    audit_equiv_subcircuit as _audit_equiv_subcircuit,
    audit_export_gates as _audit_export_gates,
    audit_trigger_witness as _audit_trigger_witness,
    audit_verify_invariant as _audit_verify_invariant,
    audit_verify_invariants_batch as _audit_verify_invariants_batch,
)
from netx.domain.identity import implementation_id
from netx.domain.unknowns import RecordUnknown, UpdateUnknown, Status


_HEAVY_OPERATIONS = frozenset({
    'check_artifact', 'check_rewrite', 'recover_portfolio', 'recover_arithmetic',
    'recover_idioms', 'recover', 'prove_component_chunk',
    'propose_shifted_hierarchy', 'pack_weighted_sum', 'verify_ir', 'finalize',
    'seq_recover', 'seq_step_diff',
})
_PREWARM_LOCK = threading.Lock()
_PREWARM_INFLIGHT: set[tuple[str, str]] = set()
_PREWARM_MIN_GATES = 10_000


def _maybe_prewarm_original_aig(app: Investigation, record: dict, logger: logging.Logger | None) -> None:
    """Opportunistically pre-warm `_cache/verify/orig_aig` in a low-priority daemon thread after `open_target`.

    Soundness & host safety:
    - Uses `lower_primitive_original_text` (exact same Yosys check + stat -json validation as
      `_load_original_netlist`) and atomic `store_cached_original_aig` (`os.replace`).
    - Deduplicated per `(verify_cache_dir, source_sha256)`, gated on `check_memory_guard()`,
      and skipped whenever the circuit is small (<10k gates) or already cached.
    """
    if not isinstance(record, dict) or record.get('status') != 'observed':
        return
    session_id = record.get('session_id')
    result = record.get('result') or {}
    if result.get('circuit_kind') == 'sequential':
        return
    gates = result.get('gates')
    top_name = result.get('case') or 'top'
    if not isinstance(session_id, str) or not isinstance(gates, int) or gates < _PREWARM_MIN_GATES:
        return
    try:
        _, target, _ = app.ledger.get(session_id)
    except Exception:
        return
    primary = target.get('primary', '')
    if not isinstance(primary, str) or not primary.endswith('.v'):
        return
    b64 = (target.get('files') or {}).get(primary)
    if not isinstance(b64, str):
        return
    verify_cache = app.ledger.root / '_cache' / 'verify'
    verify_cache.mkdir(parents=True, exist_ok=True)
    tdigest = str(target.get('target_digest') or session_id)
    key = (str(verify_cache), tdigest)
    with _PREWARM_LOCK:
        if key in _PREWARM_INFLIGHT:
            return
        _PREWARM_INFLIGHT.add(key)

    def _bg_warm():
        import base64
        import hashlib
        import tempfile
        from netx.verify.cache import load_cached_original_aig, store_cached_original_aig
        from netx.verify.resource_guard import check_memory_guard
        from netx.verify.rtl_text import _primitive_keywords, lower_primitive_original_text

        t0 = time.monotonic()
        source_sha = tdigest
        try:
            if check_memory_guard():
                return
            raw = base64.b64decode(b64)
            source_sha = hashlib.sha256(raw).hexdigest()
            text, _ = _primitive_keywords(raw.decode())
            norm_sha = hashlib.sha256(text.encode()).hexdigest()
            with tempfile.TemporaryDirectory(prefix='netx-prewarm-') as td:
                tmp_aig = Path(td) / 'original.aig'
                if load_cached_original_aig(source_sha, top_name, norm_sha, tmp_aig, cache_dir=verify_cache):
                    return
                nl = lower_primitive_original_text(
                    text, tmp_aig, timeout=120.0, top=top_name, max_source_bytes=128 * 1024 * 1024,
                )
                if nl is not None and tmp_aig.is_file():
                    store_cached_original_aig(source_sha, top_name, norm_sha, tmp_aig, cache_dir=verify_cache)
                    if logger is not None:
                        logger.info(
                            'orig_aig_prewarm_done sha=%s gates=%d elapsed=%.2fs',
                            source_sha[:12], gates, time.monotonic() - t0,
                        )
        except Exception as exc:
            if logger is not None:
                logger.info('orig_aig_prewarm_skipped sha=%s err=%r', source_sha[:12], exc)
        finally:
            with _PREWARM_LOCK:
                _PREWARM_INFLIGHT.discard(key)

    threading.Thread(target=_bg_warm, name=f'netx-prewarm-{tdigest[:8]}', daemon=True).start()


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
    'NetX neuro-symbolic combinational & sequential gate-level RTL reverse-engineering and formal equivalence verification server.\n'
    'Core soundness rules: candidate, observed, sim_only, pending, and unknown results are NEVER proofs; only status="proved" '
    'certifies equivalence. Every call records immutable evidence; use expected_revision to guard concurrent edits.\n'
    'Default Reverse-RTL workflow (4 steps, auto-adapts to combinational or sequential targets):\n'
    '1. Call open_target(path=...) first — NetX automatically detects circuit_kind ("combinational" or "sequential"), ports, '
    'clock/reset (for sequential), gate/FF counts, max_allowed_cost (<=30%), and recommended_timeouts.\n'
    '2. Run the bounded automatic baseline probe: recover_rtl(session_id) (defaults to mode="portfolio", timeout=90s).\n'
    '   - Combinational: runs arithmetic + weighted + idioms portfolio.\n'
    '   - Sequential: runs 0-token structural register grouping, cone extraction, word-level pre-lifting (dossier.md, folded_cones.v, '
    'prelift.v, prelift_state_map.json, arch_map.json), and certifies prelift.v as an anchored baseline when feasible.\n'
    '   - If status="proved" and quality_accepted=True (cost <=30%): immediately materialize via '
    'export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>).\n'
    '   - If status="proved" with cost >30% (quality_warning): save as baseline and simplify via check_rtl_rewrite.\n'
    '   - If status="observed"/"unknown": inspect analysis_dir/cones (seq_cone, seq_table, seq_check_cone) or white-box netlist and author behavioral RTL.\n'
    '3. Verify handwritten RTL via check_rtl(session_id, verilog_path=...) — auto-routes to combinational CEC/SCA/cuts/split/bridge '
    'or sequential LCF 1-reset-cycle SEC (co-sim + 1-step bijection ABC CEC + Dual-Rail X-Barrier NI + Arisca mul-cut + word-level Bitwuzla + rIC3 + ABC dprove/pdr). '
    'For sequential targets, pass strategy={"state_map_path": "..."} when reusing a state map, or use invoke("seq_sim_diff"/"seq_step_diff") on mismatches/unknowns.\n'
    '4. Always deliver proved RTL via export_artifact BEFORE optimizing (protected against overwriting a lower-cost proved file). '
    'After saving your first proved passing baseline (<=30% cost), explore locally using audit_rtl_cost and certify winning lower-cost '
    'candidates via check_rtl_rewrite (at most 3 optimization certification attempts; supports combinational word-level SMT/LCF proof_script '
    'or sequential LCF SEQ_TRANS with Reset-NI propagation, plus refactor_control=True for both). '
    'Enforce a 2-strike circuit-breaker: if check_rtl or check_rtl_rewrite returns unknown twice on the same route, switch paradigm or deliver the best already-proved artifact.\n'
    'Hardware Security / Trojan Audit workflow (zero-name-loss original-gate provenance, no whole-circuit prelift bloat, supports both reference-guided & golden-free open-set auditing): '
    'audit_netlist(path=...) -> audit_batch(...) / audit_cone(...) / audit_equiv(...) / audit_trigger_witness(...) -> audit_export_gates(...).\n'
    'Semantic Security & Invariant Audit workflow (for flattened/anonymized SoC/CPU netlists with zero topological Trojan anomalies): '
    'audit_semantic_lift(path=...) -> audit_verify_invariants(semantic_id=..., checks=[...]) / audit_verify_invariant(...).'
)

_SERVER_INSTRUCTIONS = (
    _CORE_INSTRUCTIONS
    + '\nFull-toolset extras: operations(session_id, summary=True) lists available operations for this session '
    '(combinational overlay ops like cone/frontier/simulate, or sequential probes seq_cone/seq_check_cone/seq_table/seq_sim_diff/seq_step_diff), '
    'and invoke/invoke_batch execute them.'
)


def _read_optional_proof_script(proof_script: str | None, proof_script_path: str | None) -> str | None:
    if proof_script is not None and proof_script_path is not None:
        raise ValueError('provide at most one of proof_script or proof_script_path')
    if proof_script is not None:
        return proof_script
    if proof_script_path is None:
        return None
    p = Path(proof_script_path).expanduser()
    if not p.is_file():
        raise ValueError(f'proof_script_path does not exist or is not a file: {proof_script_path!r}')
    raw = p.read_bytes()
    if len(raw) > 262144:
        raise ValueError(f'proof_script_path exceeds 256 KiB limit ({len(raw)} bytes)')
    return raw.decode('utf-8')


def _read_verilog_arg(verilog: str | None, verilog_path: str | None) -> str:
    from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES

    if (verilog is None) == (verilog_path is None):
        raise ValueError('provide exactly one of verilog or verilog_path')
    if verilog is not None:
        return verilog
    p = Path(verilog_path).expanduser()
    if not p.is_file():
        raise ValueError(f'verilog_path does not exist or is not a regular file: {verilog_path}')
    data = p.read_bytes()
    if len(data) > MAX_RTL_SOURCE_BYTES:
        raise ValueError(f'verilog_path exceeds {MAX_RTL_SOURCE_BYTES // 1_000_000} MB limit')
    return data.decode('utf-8')


def _recommended_timeouts(app: Investigation, session_id: str) -> dict:
    default = {'abc_timeout': 60.0, 'arithmetic_timeout': 45.0, 'outer_timeout': 180.0, 'cold_first_call_extra_s': 30.0}
    try:
        items = app.ledger.page(session_id, 0, 5).get('items', [])
        for item in items:
            if item.get('operation') == 'overview':
                rec = (item.get('result') or {}).get('recommended_timeouts')
                if isinstance(rec, dict):
                    if 'abc_timeout' in rec:
                        return rec
                    if 'proof_timeout' in rec:
                        pt = float(rec['proof_timeout'])
                        return {
                            'abc_timeout': pt,
                            'arithmetic_timeout': pt,
                            'outer_timeout': float(rec.get('outer_timeout', pt + 60.0)),
                            'cold_first_call_extra_s': 0.0,
                        }
    except Exception:
        pass
    return default


def _expand_invoke_verilog_path(operation: str, arguments: dict) -> dict:
    if operation not in ('audit_cost', 'check_artifact', 'check_rewrite', 'seq_check_cone', 'seq_sim_diff', 'seq_step_diff'):
        return arguments
    if not isinstance(arguments, dict) or 'verilog_path' not in arguments:
        return arguments
    out = dict(arguments)
    vpath = out.pop('verilog_path')
    out['verilog'] = _read_verilog_arg(out.get('verilog'), vpath)
    return out


def create_server(workspace=None,response_view='compact',artifact_directory=None,allow_export_to_path=False,max_concurrent_proofs:int|None=None,sync_wait_cap_s:float|None=None,toolset:str|None=None):
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    active_toolset=_parse_toolset(toolset)
    app=Investigation(workspace)
    audits=AuditManager(max_sessions=8)
    sem_audits=SemanticAuditManager(max_sessions=8)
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
    async def open_target(path:str,task:str='reverse',seed:int=0,structural_view:bool=False,cells_path:str|None=None,top:str|None=None,clock:str|None=None,reset:str|None=None,reset_active:int|None=None,timeout:float|None=None,ctx:Context|None=None)->dict:
        """Snapshot a combinational or sequential gate-level netlist target (.v, .sv, or .aig) and bind a reverse-engineering session. Automatically detects circuit_kind ("combinational" or "sequential") and sibling cells.v/contract.json; optional cells_path/top/clock/reset/reset_active override sequential auto-inference. Returns session_id, overview, and next-step guidance."""
        req=dict(path=path,task=task,seed=seed,structural_view=structural_view)
        if cells_path is not None:req['cells_path']=cells_path
        if top is not None:req['top']=top
        if clock is not None:req['clock']=clock
        if reset is not None:req['reset']=reset
        if reset_active is not None:req['reset_active']=int(reset_active)
        eff_timeout=min(600.0,max(10.0,float(timeout if timeout is not None else (300.0 if structural_view else 120.0))))
        rec=await _dispatch(ctx,'open_target',None,eff_timeout,lambda _ce: app.open(req,timeout=eff_timeout),heavy=False,view_fn=view)
        _maybe_prewarm_original_aig(app,rec,mcp_log)
        return rec

    @server.tool()
    async def audit_rtl_cost(session_id:str,verilog:str|None=None,verilog_path:str|None=None,ctx:Context|None=None)->dict:
        """Fast source-RTL operator cost audit against the opened target (combinational: ICCAD'22 C_ops / N_gates; sequential: Route B SeqRTLCost = (C_ops + C_state) / (N_comb + N_ffs)). Pass verilog_path (preferred) or inline verilog."""
        text=_read_verilog_arg(verilog,verilog_path)
        return await _dispatch(ctx,'audit_cost',session_id,60.0,lambda ce: app.call(dict(session_id=session_id,operation='audit_cost',arguments={'verilog':text},timeout=60.0),cancel_event=ce),heavy=False)

    @server.tool()
    async def check_rtl(session_id:str,verilog:str|None=None,verilog_path:str|None=None,sim_only:bool=False,strategy:dict|None=None,witnesses:dict[str,str]|None=None,abc_timeout:float|None=None,arithmetic_timeout:float|None=None,timeout:float|None=None,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
        """Verify candidate combinational or sequential RTL against every original output (auto-dispatches by session circuit_kind). Pass verilog_path (preferred) or inline verilog. Full mode (sim_only=False) runs co-sim/simulation, source-RTL operator cost audit, and unbounded formal equivalence proof in one call. Optional strategy supports combinational {cuts, split, bridge} or sequential {state_map, state_map_path}."""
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
    async def check_rtl_rewrite(session_id:str,evidence_id:str,artifact_sha256:str,verilog:str|None=None,verilog_path:str|None=None,refactor_control:bool=False,strategy:dict|None=None,proof_script:str|None=None,proof_script_path:str|None=None,abc_timeout:float=60.0,timeout:float=180.0,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
        """Verify simplified combinational or sequential RTL against an already-proved same-session baseline (evidence_id + artifact_sha256) by transitivity (combinational PolynomialRTL/BV-SMT/LCF proof_script or sequential LCF SEQ_TRANS with Reset-NI propagation). Set refactor_control=True (verilog optional) for 0-token certified control-flow lifting. Pass verilog_path (preferred) or inline verilog."""
        args={'evidence_id':evidence_id,'artifact_sha256':artifact_sha256,'abc_timeout':abc_timeout}
        if refactor_control:
            args['refactor_control']=True
            if verilog is not None or verilog_path is not None:
                args['verilog']=_read_verilog_arg(verilog,verilog_path)
        else:
            args['verilog']=_read_verilog_arg(verilog,verilog_path)
        script_text=_read_optional_proof_script(proof_script,proof_script_path)
        enqueued=time.monotonic()
        if strategy is not None:args['strategy']=strategy
        if script_text is not None:args['proof_script']=script_text
        return await _dispatch(
            ctx,'check_rtl_rewrite',session_id,float(timeout),
            lambda ce: app.call(dict(session_id=session_id,operation='check_rewrite',arguments=args,timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            heavy=True,background=background,
        )

    @server.tool()
    async def recover_rtl(session_id:str,mode:str='portfolio',abc_timeout:float=20.0,timeout:float=90.0,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
        """Run automatic bounded RTL recovery on an opened target (defaults to mode='portfolio', timeout=90s). Combinational targets run arithmetic + weighted + idioms portfolio; sequential targets run 0-token structural register grouping, cone folding, word-level pre-lifting (dossier/cones/prelift.v), and optional baseline certification."""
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
            """Execute a validated symbolic or sequential probe operation with a hard deadline and atomic snapshot commit. Supports verilog_path expansion for seq_check_cone/seq_sim_diff/seq_step_diff."""
            eff_args = _expand_invoke_verilog_path(operation, arguments)
            is_heavy=operation in _HEAVY_OPERATIONS and not (operation=='check_artifact' and bool((eff_args or {}).get('sim_only')))
            enqueued=time.monotonic()
            return await _dispatch(
                ctx,f'invoke({operation})',session_id,float(timeout),
                lambda ce: app.call(dict(session_id=session_id,operation=operation,arguments=eff_args,timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
                heavy=is_heavy,background=background,
            )

        @server.tool()
        async def invoke_batch(session_id:str,calls:list[dict],timeout:float=60.0,expected_revision:int|None=None,background:bool=False,ctx:Context|None=None)->dict:
            """Run 1–8 already planned calls in order. Items: operation, arguments, optional timeout.
            Stop on unknown/refuted/error; committed prefixes remain. Each item has
            its own evidence, not a batch proof. No dynamic references or branching.
            """
            eff_calls=[
                ({**c,'arguments':_expand_invoke_verilog_path(c.get('operation',''),c['arguments'])}
                 if isinstance(c,dict) and 'arguments' in c else c)
                for c in (calls or [])
            ]
            is_heavy=any(isinstance(c,dict) and c.get('operation') in _HEAVY_OPERATIONS for c in eff_calls)
            enqueued=time.monotonic()
            return await _dispatch(
                ctx,'invoke_batch',session_id,float(timeout),
                lambda ce: app.batch(dict(session_id=session_id,calls=eff_calls,timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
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

    @server.tool()
    async def audit_netlist(path:str)->dict:
        """Zero-name-loss structural & security audit of a gate-level Verilog netlist (combinational or sequential; no cells.v required). Runs O(N) wide constant-comparator extraction, autonomous LFSR/counter/sequence-detector classification, trigger-gated vs. unconditional payload probing, datapath/shared-cone profiling, and returns a compact dossier + `audit_id`."""
        def _do():
            sess=audits.open(path)
            d=sess.dossier
            return {
                'audit_id':sess.audit_id,
                'path':sess.path,
                'sha256':sess.sha256,
                'circuit_kind':d['circuit_kind'],
                'stats':d['stats'],
                'clocks':d['clocks'],
                'n_highlights':len(d['highlights']),
                'highlights':d['highlights'][:25],
                'activity':d['activity'],
                'dossier_markdown':d['dossier_markdown'],
            }
        return await anyio.to_thread.run_sync(_do)

    @server.tool()
    async def audit_cone(audit_id:str,targets:list[str],stop_nets:list[str]|None=None,include_dffs:bool=False,trojan_regs:list[str]|None=None,mode_bits:list[str]|None=None)->dict:
        """Inspect exact original-gate fanin/forward-sink provenance, exhaustive small-cone truth summary (<=10 inputs), and word-level/mode-switched arithmetic probing for any target bus, net, or register group."""
        def _do():
            sess=audits.get(audit_id)
            return _audit_cone_behavior(
                sess.graph,targets,stop_nets=stop_nets,include_dffs=include_dffs,
                trojan_regs=trojan_regs,mode_bits=mode_bits,
            )
        return await anyio.to_thread.run_sync(_do)

    @server.tool()
    async def audit_equiv(audit_id:str,targets:list[str],stop_nets:list[str]|None=None,reference_verilog:str|None=None,reference_path:str|None=None,reference_top:str|None=None,port_bindings:dict[str,str]|None=None,output_binding:str|None=None,mode_split_bits:list[str]|None=None,timeout:float=30.0,ctx:Context|None=None)->dict:
        """Formally prove combinational equivalence (ABC CEC / NetX SCA Arisca for multipliers & MACs / Yosys SAT) of an exact original-netlist subcircuit cone against inline behavioral Verilog (`reference_verilog`: assigning `y` OR a full `module ... endmodule`) or an external reference file (`reference_path` + `port_bindings`). Optional `mode_split_bits` splits wide MUXed datapaths per mode and reports per-mode results."""
        eff_to=min(180.0,max(5.0,float(timeout)))
        def _do(_ce):
            sess=audits.get(audit_id)
            return _audit_equiv_subcircuit(
                sess.graph,targets,stop_nets=stop_nets,
                reference_verilog=reference_verilog,reference_path=reference_path,
                reference_top=reference_top,port_bindings=port_bindings,
                output_binding=output_binding,mode_split_bits=mode_split_bits,
                timeout_s=eff_to,
            )
        return await _dispatch(ctx,'audit_equiv',None,eff_to,_do,heavy=True,background=False,view_fn=lambda r: r)

    @server.tool()
    async def audit_batch(audit_id:str,calls:list[dict],timeout:float=60.0,ctx:Context|None=None)->dict:
        """Execute 1–16 planned `cone` (`audit_cone`), `equiv` (`audit_equiv`), and/or `witness` (`audit_trigger_witness`) checks in ONE single tool call to minimize turns and token overhead. Each item needs `op` ('cone', 'equiv', or 'witness'), `targets` (or `trigger_net` for 'witness'), optional `label`, and the usual arguments for that op."""
        eff_to=min(180.0,max(5.0,float(timeout)))
        def _do(_ce):
            sess=audits.get(audit_id)
            return _audit_batch_calls(sess.graph,calls,timeout_s=eff_to)
        return await _dispatch(ctx,'audit_batch',None,eff_to,_do,heavy=True,background=False,view_fn=lambda r: r)

    @server.tool()
    async def audit_trigger_witness(audit_id:str,trigger_net:str,target_value:int=1,max_cycles:int=16,reset_signal:str|None=None,reset_active:int|None=None,comb_only:bool=False,timeout:float=30.0,ctx:Context|None=None)->dict:
        """Formally synthesize a cycle-accurate trigger activation witness (`yosys` + `btormc` BMC, independently self-verified on `GateGraph`), estimate trigger rareness, and compute exact forward differential payload impact (`affected_po_buses`, `xor_flip_when_active`, `forced_when_active`, `affected_seq_sinks`) for any candidate trigger net or gate instance."""
        eff_to=min(180.0,max(5.0,float(timeout)))
        def _do(_ce):
            sess=audits.get(audit_id)
            return _audit_trigger_witness(
                sess.graph,trigger_net,target_value=target_value,max_cycles=max_cycles,
                reset_signal=reset_signal,reset_active=reset_active,comb_only=comb_only,
                timeout_s=eff_to,
            )
        return await _dispatch(ctx,'audit_trigger_witness',None,eff_to,_do,heavy=True,background=False,view_fn=lambda r: r)

    @server.tool()
    async def audit_export_gates(audit_id:str,verdict:str='TROJANED',targets:list[str]|None=None,stop_nets:list[str]|None=None,include_dffs:bool=False,trojan_regs:list[str]|None=None,include_async_ctrl:bool=True,exclude_alias_bufs:bool=True,exclude_shared_fanout:bool=False,exclude_gates:list[str]|None=None,extra_gates:list[str]|None=None,output_path:str|None=None)->dict:
        """Extract exact original gate instance names (`g...`) for a verified subcircuit with boundary diagnostics (`shared_fanout_gates` including `likely_shared_host_ctrl`, `alias_bufs`) and optionally write a validated ICCAD-format `result.txt` to `output_path`."""
        def _do():
            sess=audits.get(audit_id)
            return _audit_export_gates(
                sess.graph,verdict=verdict,targets=targets,stop_nets=stop_nets,
                include_dffs=include_dffs,trojan_regs=trojan_regs,
                include_async_ctrl=include_async_ctrl,exclude_alias_bufs=exclude_alias_bufs,
                exclude_shared_fanout=exclude_shared_fanout,exclude_gates=exclude_gates,
                extra_gates=extra_gates,output_path=output_path,
            )
        return await anyio.to_thread.run_sync(_do)

    @server.tool()
    async def audit_semantic_lift(path:str,top:str|None=None,cells_path:str|None=None,run_wordlift:bool=True,out_dir:str|None=None,timeout:float=60.0,ctx:Context|None=None)->dict:
        """0-token deterministic semantic lifting & security audit for flattened/anonymized Verilog netlists (both combinational and sequential, any Yosys-readable Verilog). Runs `netx.seq` register grouping, algebraic cone folding (`folded_cones.v`), optional word-level lifting (`prelift.v`), plus 4 security passes: (1) Reset/Soft-Reset/Auxiliary-Clear Audit, (2) Sibling Register-Bank Guard-Symmetry & Cross-Register Hold-Mux Audit, (3) Security-Port Cone Reachability & Constant-Output Map, and (4) Compact FSM Transition Audit. Returns `semantic_id`, `security_report_markdown`, structured `security_findings`, and `artifacts` paths."""
        eff_to=min(180.0,max(10.0,float(timeout)))
        def _do(_ce):
            sess=sem_audits.open_or_lift(
                path,top=top,cells_path=cells_path,run_wordlift=run_wordlift,
                out_dir=out_dir,timeout_s=eff_to,
            )
            return {
                'semantic_id':sess.semantic_id,
                'path':sess.path,
                'sha256':sess.sha256,
                'top':sess.iface.top,
                'circuit_kind':'sequential' if sess.iface.is_sequential else 'combinational',
                'stats':{
                    'n_cells':sess.iface.n_cells,
                    'n_comb':sess.iface.n_comb,
                    'n_ffs':sess.iface.n_ffs,
                    'n_ports':len(sess.iface.ports),
                },
                'clock_port':sess.iface.clock_port,
                'reset_port':sess.iface.reset_port,
                'reset_active':sess.iface.reset_active,
                'ports':[{'name':p.name,'direction':p.direction,'width':p.width} for p in sess.iface.ports],
                'artifacts':sess.artifacts,
                'security_findings':sess.security_findings,
                'security_report_markdown':sess.report_markdown,
            }
        return await _dispatch(ctx,'audit_semantic_lift',None,eff_to,_do,heavy=True,background=False,view_fn=lambda r: r)

    @server.tool()
    async def audit_verify_invariant(semantic_id:str|None=None,path:str|None=None,check_verilog:str|None=None,monitor_verilog:str|None=None,bmc_k:int=10,auto_reset:bool=True,clock_port:str|None=None,reset_port:str|None=None,reset_active:int|None=None,top:str|None=None,cells_path:str|None=None,replay_witness:bool=True,timeout:float=45.0,ctx:Context|None=None)->dict:
        """Formally verify a top-level port security invariant on a combinational (`yosys sat`) or sequential (`yosys + btormc` BMC) Verilog netlist. Pass `semantic_id` (from `audit_semantic_lift`) or `path`, plus EITHER concise `check_verilog` (inline `always @(posedge clk)` / `always @(*)` with `assume`/`assert` or bare boolean expression — NetX auto-instantiates `dut` with exact port widths, built-in `reg [7:0] cyc`, and optional `auto_reset=True`) OR full `monitor_verilog` (`module prop_check ... endmodule`). Returns `status` ('HOLDS'|'VIOLATED'|'UNKNOWN'|'ERROR'), `proof_kind`, and independently `iverilog`-replayed cycle-by-cycle `witness_trace` (`self_verified=True`) when `VIOLATED`."""
        eff_to=min(180.0,max(5.0,float(timeout)))
        def _do(_ce):
            iface=sem_audits.get(semantic_id).iface if semantic_id else None
            return _audit_verify_invariant(
                path=path,iface=iface,check_verilog=check_verilog,monitor_verilog=monitor_verilog,
                bmc_k=bmc_k,auto_reset=auto_reset,clock_port=clock_port,reset_port=reset_port,
                reset_active=reset_active,top=top,cells_path=cells_path,
                replay_witness=replay_witness,timeout_s=eff_to,
            )
        return await _dispatch(ctx,'audit_verify_invariant',None,eff_to,_do,heavy=True,background=False,view_fn=lambda r: r)

    @server.tool()
    async def audit_verify_invariants(checks:list[dict],semantic_id:str|None=None,path:str|None=None,top:str|None=None,cells_path:str|None=None,timeout:float=90.0,ctx:Context|None=None)->dict:
        """Batch-verify 1–8 security invariants in ONE single tool call (`yosys sat` / `btormc` + independent `iverilog` witness replay). Each item in `checks` has `id` (e.g. 'INV_1'), `check_verilog` (or `monitor_verilog`), and optional `bmc_k` (default 10), `auto_reset` (default True), `clock_port`, `reset_port`, `reset_active`. Returns `violated_invariants`, `holding_invariants`, `unresolved_invariants`, and per-invariant self-verified witnesses."""
        eff_to=min(300.0,max(10.0,float(timeout)))
        def _do(_ce):
            iface=sem_audits.get(semantic_id).iface if semantic_id else None
            return _audit_verify_invariants_batch(
                path=path,iface=iface,checks=checks,top=top,cells_path=cells_path,timeout_s=eff_to,
            )
        return await _dispatch(ctx,'audit_verify_invariants',None,eff_to,_do,heavy=True,background=False,view_fn=lambda r: r)

    return server


def main():
    ensure_tool_path()
    workspace=os.environ.get('NETX_WORKSPACE') or str(Path.home()/'.cache'/'netx'/'workspace')
    allow_export=os.environ.get('NETX_ALLOW_EXPORT_PATH','').strip().lower() in ('1','true','yes')
    create_server(
        workspace=workspace,
        response_view=os.environ.get('NETX_RESPONSE_VIEW','focused'),
        artifact_directory=os.environ.get('NETX_ARTIFACT_DIRECTORY'),
        allow_export_to_path=allow_export,
        toolset=os.environ.get('NETX_MCP_TOOLSET') or None,
    ).run()


if __name__=='__main__':main()
