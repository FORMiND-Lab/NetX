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


_SERVER_INSTRUCTIONS = (
    'NetX neuro-symbolic RTL reverse-engineering, formal equivalence verification, and functional ECO server.\n'
    'Core soundness rules: candidate, observed, sim_only, and unknown results are NEVER proofs; only status="proved" '
    'certifies equivalence. Every call records immutable evidence; use expected_revision to guard concurrent edits.\n'
    'Default Reverse-RTL workflow (even when the user only gives a one-sentence prompt like "recover this netlist"):\n'
    '1. Call open_target(path=...) first and inspect overview.recommended_timeouts, ports, and gate count.\n'
    '2. Semantic-First goal: recover true high-level word-level/architectural RTL (target <=30% Appendix A/B operator cost: '
    'bitwise &|^~ cost their bit width; word +,-,*,/,<<,>>,comparisons,?: cost 1). Never settle for a gate-level copy.\n'
    '3. Prefer passing verilog_path (file on disk) to audit_rtl_cost / check_rtl / check_rtl_rewrite to avoid copying large RTL inline.\n'
    '4. Fast loop: audit_rtl_cost -> check_rtl(sim_only=True) for syntax/latch/4-state/loop/interface/CEX/fault_localization screening '
    '-> check_rtl(sim_only=False) for full formal proof (auto-applies recommended_timeouts when timeouts are omitted).\n'
    '5. On unknown/timeout, inspect timeout_telemetry and pass strategy ({cuts:[...]}, {split:{controls:[...]}}, or {bridge:{verilog:...}}) '
    'rather than blindly retrying monolithic CEC. On proved with cost >30% (quality_warning), iteratively simplify via check_rtl_rewrite.\n'
    '6. Never overwrite a proved RTL file with an unproved draft. Use export_artifact (when enabled) or save the exact proved bytes.\n'
    'For ECO: open_target(path=G1, task="eco", old_spec=R1, golden=R2) or open_target(path=F, task="eco-weighted", golden=G, weights=W), '
    'then inspect operations(session_id, summary=True).'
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


def create_server(workspace=None,response_view='compact',artifact_directory=None,allow_export_to_path=False,max_concurrent_proofs:int|None=None):
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    app=Investigation(workspace)
    max_proofs=_parse_max_concurrent_proofs(max_concurrent_proofs)
    proof_limiter=anyio.CapacityLimiter(max_proofs)
    mcp_log,log_path=_build_mcp_logger(app.ledger.root)
    mcp_log.info('startup pid=%d impl=%s workspace=%s max_concurrent_proofs=%d',os.getpid(),implementation_id()[:12],app.ledger.root,max_proofs)
    def view(record):return present_evidence(app,record,response_view)
    server=FastMCP('netx',instructions=_SERVER_INSTRUCTIONS)

    @server.tool()
    async def check_environment()->dict:
        """Check local EDA binaries (yosys, yosys-abc, arisca, bitwuzla), Python extras, and live MCP server status/log path."""
        diag=await anyio.to_thread.run_sync(lambda: diagnose_environment(app.ledger.root))
        diag['mcp_server']={
            'pid':os.getpid(),
            'implementation':implementation_id()[:12],
            'max_concurrent_proofs':max_proofs,
            'active_proofs':proof_limiter.borrowed_tokens,
            'log_path':str(log_path) if log_path is not None else None,
        }
        return diag

    @server.tool()
    async def open_target(path:str,task:str='reverse',golden:str|None=None,old_spec:str|None=None,weights:str|None=None,seed:int=0,structural_view:bool=False,ctx:Context|None=None)->dict:
        """Snapshot a reverse/ECO target and bind an explicit provider. Returns session_id, overview, and recommended_timeouts. Functional ECO (task='eco') needs old_spec and golden; 'eco-weighted' needs golden and optional weights. structural_view=true analyzes an AIGER target through a primitive-gate Verilog view proved equivalent to it."""
        req=dict(path=path,task=task,golden=golden,old_spec=old_spec,weights=weights,seed=seed,structural_view=structural_view)
        rec=await _run_with_progress(ctx,'open_target',60.0,lambda _ce: app.open(req),logger=mcp_log)
        return view(rec)

    @server.tool()
    async def audit_rtl_cost(session_id:str,verilog:str|None=None,verilog_path:str|None=None,ctx:Context|None=None)->dict:
        """Fast (<0.5s warm) official Appendix A/B source-RTL cost audit against the opened target. Pass verilog_path (preferred for files on disk) or inline verilog. Returns candidate_cost, max_allowed_cost (<=30%), reduction_pct, top_cost_lines hotspots, and quality_warning; does not check functional equivalence."""
        text=_read_verilog_arg(verilog,verilog_path)
        rec=await _run_with_progress(ctx,'audit_cost',60.0,lambda ce: app.call(dict(session_id=session_id,operation='audit_cost',arguments={'verilog':text},timeout=60.0),cancel_event=ce),logger=mcp_log)
        return view(rec)

    @server.tool()
    async def check_rtl(session_id:str,verilog:str|None=None,verilog_path:str|None=None,sim_only:bool=False,strategy:dict|None=None,witnesses:dict[str,str]|None=None,abc_timeout:float|None=None,arithmetic_timeout:float|None=None,timeout:float|None=None,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Verify closed combinational candidate RTL against every original output. Pass verilog_path (preferred) or inline verilog. Set sim_only=True for fast legality/interface/simulation/fault_localization/cost screening (returns candidate, NEVER proved). When timeouts are omitted in full mode, automatically applies overview.recommended_timeouts. Optional untrusted strategy supports {cuts:[...]}, {split:{controls:[...]}}, or {bridge:{verilog:...}}."""
        text=_read_verilog_arg(verilog,verilog_path)
        rec_to=await anyio.to_thread.run_sync(lambda: _recommended_timeouts(app,session_id))
        if sim_only:
            eff_abc=float(abc_timeout if abc_timeout is not None else 60.0)
            eff_outer=float(timeout if timeout is not None else max(120.0,eff_abc+30.0))
            args={'verilog':text,'sim_only':True,'abc_timeout':eff_abc}
            limiter=None
            label='check_rtl(sim_only)'
        else:
            eff_abc=float(abc_timeout if abc_timeout is not None else rec_to['abc_timeout'])
            eff_arith=float(arithmetic_timeout if arithmetic_timeout is not None else rec_to.get('arithmetic_timeout',min(eff_abc,60.0)))
            default_outer=max(float(rec_to.get('outer_timeout',eff_abc+60.0))+float(rec_to.get('cold_first_call_extra_s',30.0)),eff_abc+60.0)
            eff_outer=min(1800.0,float(timeout if timeout is not None else default_outer))
            args={'verilog':text,'abc_timeout':eff_abc,'arithmetic_timeout':eff_arith}
            if strategy is not None:args['strategy']=strategy
            if witnesses is not None:args['witnesses']=witnesses
            limiter=proof_limiter
            label='check_rtl'
        enqueued=time.monotonic()
        rec=await _run_with_progress(
            ctx,label,eff_outer,
            lambda ce: app.call(dict(session_id=session_id,operation='check_artifact',arguments=args,timeout=max(1.0,eff_outer-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            limiter=limiter,logger=mcp_log,
        )
        return view(rec)

    @server.tool()
    async def check_rtl_rewrite(session_id:str,evidence_id:str,artifact_sha256:str,verilog:str|None=None,verilog_path:str|None=None,abc_timeout:float=60.0,timeout:float=180.0,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Verify simplified candidate RTL against an already-proved same-session baseline (evidence_id + artifact_sha256) by transitivity. Pass verilog_path (preferred) or inline verilog."""
        text=_read_verilog_arg(verilog,verilog_path)
        enqueued=time.monotonic()
        rec=await _run_with_progress(
            ctx,'check_rtl_rewrite',float(timeout),
            lambda ce: app.call(dict(session_id=session_id,operation='check_rewrite',arguments={'evidence_id':evidence_id,'artifact_sha256':artifact_sha256,'verilog':text,'abc_timeout':abc_timeout},timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            limiter=proof_limiter,logger=mcp_log,
        )
        return view(rec)

    @server.tool()
    async def recover_rtl(session_id:str,mode:str='idioms',abc_timeout:float=60.0,timeout:float=120.0,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Run automatic bounded RTL recovery on an opened reverse target (fast baseline probe; default timeout=120s). mode='idioms' (fast general decoders/mux/shifts/popcount/LUTs), 'arithmetic' (exact polynomial arithmetic), or 'portfolio' (arithmetic + hierarchy + idioms)."""
        op_map={'idioms':'recover_idioms','arithmetic':'recover_arithmetic','portfolio':'recover_portfolio'}
        if mode not in op_map:
            raise ValueError("mode must be one of 'idioms', 'arithmetic', or 'portfolio'")
        enqueued=time.monotonic()
        def _run(ce):
            rem=max(1.0,float(timeout)-(time.monotonic()-enqueued))
            args={'budget_s':max(1.0,rem-15.0)} if mode=='arithmetic' else {'abc_timeout':min(float(abc_timeout),rem)}
            return app.call(dict(session_id=session_id,operation=op_map[mode],arguments=args,timeout=rem,expected_revision=expected_revision),cancel_event=ce)
        rec=await _run_with_progress(ctx,f'recover_rtl({mode})',float(timeout),_run,limiter=proof_limiter,logger=mcp_log)
        return view(rec)

    @server.tool()
    async def list_sessions()->list[dict]:
        """List durable investigations, including those created through CLI."""
        return await anyio.to_thread.run_sync(app.ledger.sessions)

    @server.tool()
    async def operations(session_id:str,operation:str|None=None,summary:bool=False)->dict:
        """Discover this target's operations. Use summary=true for names and short descriptions, or operation for one exact JSON schema."""
        return await anyio.to_thread.run_sync(lambda: app.operations(session_id,operation,summary))

    @server.tool()
    async def invoke(session_id:str,operation:str,arguments:dict,timeout:float=60.0,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Execute a validated symbolic operation with a hard deadline and atomic snapshot commit."""
        is_heavy=operation in _HEAVY_OPERATIONS and not (operation=='check_artifact' and bool((arguments or {}).get('sim_only')))
        enqueued=time.monotonic()
        rec=await _run_with_progress(
            ctx,f'invoke({operation})',float(timeout),
            lambda ce: app.call(dict(session_id=session_id,operation=operation,arguments=arguments,timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            limiter=proof_limiter if is_heavy else None,logger=mcp_log,
        )
        return view(rec)

    @server.tool()
    async def invoke_batch(session_id:str,calls:list[dict],timeout:float=60.0,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Run 1–8 already planned calls in order. Items: operation, arguments, optional timeout.
        Stop on unknown/refuted/error; committed prefixes remain. Each item has
        its own evidence, not a batch proof. No dynamic references or branching.
        """
        is_heavy=any(isinstance(c,dict) and c.get('operation') in _HEAVY_OPERATIONS for c in (calls or []))
        enqueued=time.monotonic()
        result=await _run_with_progress(
            ctx,'invoke_batch',float(timeout),
            lambda ce: app.batch(dict(session_id=session_id,calls=calls,timeout=max(1.0,float(timeout)-(time.monotonic()-enqueued)),expected_revision=expected_revision),cancel_event=ce),
            limiter=proof_limiter if is_heavy else None,logger=mcp_log,
        )
        result['records']=[view(r) for r in result['records']]
        return result

    @server.tool()
    async def inspect_evidence(evidence_id:str,field:str|None=None,offset:int=0,limit:int=100000)->dict:
        """Read evidence; field is an exact result key or /nested/JSON/pointer, paged in characters."""
        return await anyio.to_thread.run_sync(lambda: app.evidence(evidence_id,field,offset,limit))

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
        async def export_artifact(session_id:str,evidence_id:str,artifact_sha256:str)->dict:
            """Save explicitly selected recorded RTL and untrusted hints to the host-configured directory.
            Fixed task filenames; exact SHA required. Copies bytes, never grants
            a proof or chooses the best result. Existing regular slots replaced.
            """
            return await anyio.to_thread.run_sync(lambda: app.export_artifact(session_id,evidence_id,artifact_sha256,artifact_directory))
    elif allow_export_to_path:
        @server.tool()
        async def export_artifact(session_id:str,evidence_id:str,artifact_sha256:str,directory:str)->dict:
            """Save explicitly selected recorded RTL (candidate.v / patch.v) and hints to `directory`.
            Exact SHA required; creates no symlinks and never grants a proof.
            """
            def _do():
                dest=Path(directory).expanduser().resolve()
                dest.mkdir(parents=True,exist_ok=True)
                return app.export_artifact(session_id,evidence_id,artifact_sha256,dest)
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
    ).run()


if __name__=='__main__':main()
