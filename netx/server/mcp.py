from __future__ import annotations
import os
from pathlib import Path
import threading
import time
import anyio
from mcp.server.fastmcp import Context, FastMCP
from netx.application.service import Investigation
from netx.application.presentation import present_evidence
from netx.application.toolchain import diagnose_environment, ensure_tool_path
from netx.domain.unknowns import RecordUnknown, UpdateUnknown, Status


async def _run_with_progress(ctx: Context | None, label: str, budget_s: float, fn, *, heartbeat_s: float = 10.0):
    """Run blocking Investigation work in a worker thread with periodic MCP progress heartbeats.

    Keeps the FastMCP event loop responsive to lightweight calls (operations/check_environment)
    even during long formal proofs, resets progress-aware MCP client timeouts, and triggers
    immediate worker process-tree cancellation if the client cancels the RPC.
    """
    cancel_event = threading.Event()
    done = anyio.Event()
    started = time.monotonic()
    outcome: dict = {}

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
                        f'{label} running ({elapsed:.0f}s/{budget_s:.0f}s)',
                    )
                except Exception:
                    pass

    async def _runner():
        try:
            outcome['value'] = await anyio.to_thread.run_sync(
                lambda: fn(cancel_event),
                abandon_on_cancel=True,
            )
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
        raise
    if 'error' in outcome:
        raise outcome['error']
    return outcome['value']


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


def create_server(workspace=None,response_view='compact',artifact_directory=None,allow_export_to_path=False):
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    app=Investigation(workspace)
    def view(record):return present_evidence(app,record,response_view)
    server=FastMCP('netx',instructions=_SERVER_INSTRUCTIONS)

    @server.tool()
    async def check_environment()->dict:
        """Check local EDA binaries (yosys, yosys-abc, arisca, bitwuzla) and Python extras (pyslang, pysat, mcp)."""
        return await anyio.to_thread.run_sync(lambda: diagnose_environment(app.ledger.root))

    @server.tool()
    async def open_target(path:str,task:str='reverse',golden:str|None=None,old_spec:str|None=None,weights:str|None=None,seed:int=0,structural_view:bool=False,ctx:Context|None=None)->dict:
        """Snapshot a reverse/ECO target and bind an explicit provider. Returns session_id, overview, and recommended_timeouts. Functional ECO (task='eco') needs old_spec and golden; 'eco-weighted' needs golden and optional weights. structural_view=true analyzes an AIGER target through a primitive-gate Verilog view proved equivalent to it."""
        req=dict(path=path,task=task,golden=golden,old_spec=old_spec,weights=weights,seed=seed,structural_view=structural_view)
        rec=await _run_with_progress(ctx,'open_target',60.0,lambda _ce: app.open(req))
        return view(rec)

    @server.tool()
    async def audit_rtl_cost(session_id:str,verilog:str|None=None,verilog_path:str|None=None,ctx:Context|None=None)->dict:
        """Fast (<0.5s warm) official Appendix A/B source-RTL cost audit against the opened target. Pass verilog_path (preferred for files on disk) or inline verilog. Returns candidate_cost, max_allowed_cost (<=30%), reduction_pct, top_cost_lines hotspots, and quality_warning; does not check functional equivalence."""
        text=_read_verilog_arg(verilog,verilog_path)
        rec=await _run_with_progress(ctx,'audit_cost',60.0,lambda ce: app.call(dict(session_id=session_id,operation='audit_cost',arguments={'verilog':text},timeout=60.0),cancel_event=ce))
        return view(rec)

    @server.tool()
    async def check_rtl(session_id:str,verilog:str|None=None,verilog_path:str|None=None,sim_only:bool=False,strategy:dict|None=None,witnesses:dict[str,str]|None=None,abc_timeout:float|None=None,arithmetic_timeout:float|None=None,timeout:float|None=None,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Verify closed combinational candidate RTL against every original output. Pass verilog_path (preferred) or inline verilog. Set sim_only=True for fast legality/interface/simulation/fault_localization/cost screening (returns candidate, NEVER proved). When timeouts are omitted in full mode, automatically applies overview.recommended_timeouts. Optional untrusted strategy supports {cuts:[...]}, {split:{controls:[...]}}, or {bridge:{verilog:...}}."""
        text=_read_verilog_arg(verilog,verilog_path)
        rec_to=_recommended_timeouts(app,session_id)
        if sim_only:
            eff_abc=float(abc_timeout if abc_timeout is not None else 60.0)
            eff_outer=float(timeout if timeout is not None else max(120.0,eff_abc+30.0))
            args={'verilog':text,'sim_only':True,'abc_timeout':eff_abc}
        else:
            eff_abc=float(abc_timeout if abc_timeout is not None else rec_to['abc_timeout'])
            eff_arith=float(arithmetic_timeout if arithmetic_timeout is not None else rec_to.get('arithmetic_timeout',min(eff_abc,60.0)))
            default_outer=max(float(rec_to.get('outer_timeout',eff_abc+60.0))+float(rec_to.get('cold_first_call_extra_s',30.0)),eff_abc+60.0)
            eff_outer=min(1800.0,float(timeout if timeout is not None else default_outer))
            args={'verilog':text,'abc_timeout':eff_abc,'arithmetic_timeout':eff_arith}
            if strategy is not None:args['strategy']=strategy
            if witnesses is not None:args['witnesses']=witnesses
        rec=await _run_with_progress(ctx,'check_rtl',eff_outer,lambda ce: app.call(dict(session_id=session_id,operation='check_artifact',arguments=args,timeout=eff_outer,expected_revision=expected_revision),cancel_event=ce))
        return view(rec)

    @server.tool()
    async def check_rtl_rewrite(session_id:str,evidence_id:str,artifact_sha256:str,verilog:str|None=None,verilog_path:str|None=None,abc_timeout:float=60.0,timeout:float=180.0,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Verify simplified candidate RTL against an already-proved same-session baseline (evidence_id + artifact_sha256) by transitivity. Pass verilog_path (preferred) or inline verilog."""
        text=_read_verilog_arg(verilog,verilog_path)
        rec=await _run_with_progress(ctx,'check_rtl_rewrite',float(timeout),lambda ce: app.call(dict(session_id=session_id,operation='check_rewrite',arguments={'evidence_id':evidence_id,'artifact_sha256':artifact_sha256,'verilog':text,'abc_timeout':abc_timeout},timeout=timeout,expected_revision=expected_revision),cancel_event=ce))
        return view(rec)

    @server.tool()
    async def recover_rtl(session_id:str,mode:str='idioms',abc_timeout:float=60.0,timeout:float=120.0,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Run automatic bounded RTL recovery on an opened reverse target (fast baseline probe; default timeout=120s). mode='idioms' (fast general decoders/mux/shifts/popcount/LUTs), 'arithmetic' (exact polynomial arithmetic), or 'portfolio' (arithmetic + hierarchy + idioms)."""
        op_map={'idioms':'recover_idioms','arithmetic':'recover_arithmetic','portfolio':'recover_portfolio'}
        if mode not in op_map:
            raise ValueError("mode must be one of 'idioms', 'arithmetic', or 'portfolio'")
        args={'budget_s':max(1.0,timeout-15.0)} if mode=='arithmetic' else {'abc_timeout':abc_timeout}
        rec=await _run_with_progress(ctx,f'recover_rtl({mode})',float(timeout),lambda ce: app.call(dict(session_id=session_id,operation=op_map[mode],arguments=args,timeout=timeout,expected_revision=expected_revision),cancel_event=ce))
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
        rec=await _run_with_progress(ctx,f'invoke({operation})',float(timeout),lambda ce: app.call(dict(session_id=session_id,operation=operation,arguments=arguments,timeout=timeout,expected_revision=expected_revision),cancel_event=ce))
        return view(rec)

    @server.tool()
    async def invoke_batch(session_id:str,calls:list[dict],timeout:float=60.0,expected_revision:int|None=None,ctx:Context|None=None)->dict:
        """Run 1–8 already planned calls in order. Items: operation, arguments, optional timeout.
        Stop on unknown/refuted/error; committed prefixes remain. Each item has
        its own evidence, not a batch proof. No dynamic references or branching.
        """
        result=await _run_with_progress(ctx,'invoke_batch',float(timeout),lambda ce: app.batch(dict(session_id=session_id,calls=calls,timeout=timeout,expected_revision=expected_revision),cancel_event=ce))
        result['records']=[view(r) for r in result['records']]
        return result

    @server.tool()
    def inspect_evidence(evidence_id:str,field:str|None=None,offset:int=0,limit:int=100000)->dict:
        """Read evidence; field is an exact result key or /nested/JSON/pointer, paged in characters."""
        return app.evidence(evidence_id,field,offset,limit)

    @server.tool()
    def list_evidence(session_id:str,offset:int=0,limit:int=20)->dict:
        """Page through chronological immutable evidence."""
        page=app.ledger.page(session_id,offset,limit)
        page['items']=[view(app.compact(r)) for r in page['items']]
        return page

    @server.tool()
    def list_unknowns(session_id:str)->list[dict]:
        """Unresolved-at-observation records; a later proof cannot rewrite an old timeout."""
        return app.ledger.unknowns(session_id)

    @server.tool()
    def record_unknown(session_id:str,question:RecordUnknown,expected_session_revision:int|None=None)->dict:
        """Record a scoped analyst question with immutable history; never a circuit proof.
        question: question, domain, optional anchor_evidence_id, severity,
        supporting_evidence_ids, contradicting_evidence_ids, recommended_probes
        [{operation,rationale}], relationships [{type,unknown_id}].
        """
        return app.record_unknown(session_id,question.model_dump(),expected_session_revision)

    @server.tool()
    def update_unknown(session_id:str,update:UpdateUnknown,expected_session_revision:int|None=None)->dict:
        """Replace a question's mutable details with expected_revision and unknown_id.
        status: open/investigating/blocked/contradicted/resolved. Resolved needs
        resolution {disposition: verified/withdrawn/out-of-scope, rationale,
        evidence_ids}. Verified needs a supporting proof matching the immutable
        anchor's operation and semantic scope; prose alone cannot resolve it.
        Supply all desired mutable fields; omitted collections become empty.
        """
        return app.update_unknown(session_id,update.model_dump(),expected_session_revision)

    @server.tool()
    def list_unknown_registry(session_id:str,status:Status|None=None,offset:int=0,limit:int=50,history:bool=False)->dict:
        """Page current analyst questions or complete immutable revisions.
        list_unknowns separately preserves historical operation failures.
        """
        return app.ledger.unknown_registry(session_id,status,offset,limit,history)

    @server.tool()
    def export_evidence_bundle(session_id:str,path:str)->dict:
        """Export an auditable evidence bundle to a new explicit file."""
        return app.export(session_id,path)

    if artifact_directory is not None:
        @server.tool()
        def export_artifact(session_id:str,evidence_id:str,artifact_sha256:str)->dict:
            """Save explicitly selected recorded RTL and untrusted hints to the host-configured directory.
            Fixed task filenames; exact SHA required. Copies bytes, never grants
            a proof or chooses the best result. Existing regular slots replaced.
            """
            return app.export_artifact(session_id,evidence_id,artifact_sha256,artifact_directory)
    elif allow_export_to_path:
        @server.tool()
        def export_artifact(session_id:str,evidence_id:str,artifact_sha256:str,directory:str)->dict:
            """Save explicitly selected recorded RTL (candidate.v / patch.v) and hints to `directory`.
            Exact SHA required; creates no symlinks and never grants a proof.
            """
            dest=Path(directory).expanduser().resolve()
            dest.mkdir(parents=True,exist_ok=True)
            return app.export_artifact(session_id,evidence_id,artifact_sha256,dest)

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
