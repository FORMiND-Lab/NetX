"""REA-style one-shot JSON CLI over the shared investigation application."""
import argparse
import json
from pathlib import Path
import sys
from netx import __version__
from netx.application.service import Investigation
from netx.application.tool_installer import install_eda_tools
from netx.application.toolchain import diagnose_environment, ensure_tool_path
from netx.application.updater import update_netx
from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES
from netx.server.setup_agent import (
    SUPPORTED_AGENTS,
    apply_agents_setup,
    detect_installed_agents,
    run_interactive_setup,
    uninstall_netx,
)

_VERILOG_PATH_OPS = frozenset({'audit_cost', 'check_artifact', 'check_rewrite', 'seq_check_cone', 'seq_sim_diff', 'seq_step_diff'})


def _load_json_arg(raw_text, file_path, *, default=None, label='args'):
    if raw_text is not None and file_path is not None:
        raise ValueError(f'provide at most one of --{label} or --{label}-file')
    if file_path is not None:
        text = sys.stdin.read() if file_path == '-' else Path(file_path).expanduser().read_text(encoding='utf-8')
        return json.loads(text)
    if raw_text is not None:
        return json.loads(raw_text)
    if default is not None:
        return default
    raise ValueError(f'provide one of --{label} or --{label}-file')


def _expand_cli_verilog_path(operation, arguments):
    if operation not in _VERILOG_PATH_OPS or not isinstance(arguments, dict) or 'verilog_path' not in arguments:
        return arguments
    if arguments.get('verilog') is not None:
        raise ValueError('provide only one of verilog or verilog_path')
    vpath = arguments['verilog_path']
    if not isinstance(vpath, str) or not vpath:
        raise ValueError('verilog_path must be a non-empty file path string')
    p = Path(vpath).expanduser()
    if not p.is_file():
        raise ValueError(f'verilog_path does not exist or is not a regular file: {vpath}')
    data = p.read_bytes()
    if len(data) > MAX_RTL_SOURCE_BYTES:
        raise ValueError(f'verilog_path exceeds {MAX_RTL_SOURCE_BYTES} byte limit')
    out = dict(arguments)
    out.pop('verilog_path', None)
    out['verilog'] = data.decode('utf-8')
    return out


def main(argv=None):
    ensure_tool_path()
    p=argparse.ArgumentParser(prog='netx')
    p.add_argument('-V','--version',action='version',version=f'%(prog)s {__version__}')
    p.add_argument('--workspace',default=None)
    commands=p.add_subparsers(dest='command',required=True)
    from netx.tcb.__main__ import arguments as tcb_arguments, execute as tcb_execute
    tcb_arguments(commands.add_parser("tcb", help="Generate or replay Lean combinational certificates"))
    commands.add_parser('doctor',help='Check local EDA binaries and Python dependencies')
    it_cmd=commands.add_parser('install-tools',help='Install missing EDA binaries (yosys, yosys-abc, bitwuzla, iverilog, vvp, sby, arisca) privately into ~/.netx/toolchain')
    it_cmd.add_argument('--toolchain-dir',default=None,help='Private toolchain directory (default: ~/.netx/toolchain)')
    it_cmd.add_argument('--prefix',default=None,help='Alias for --toolchain-dir')
    it_cmd.add_argument('--bundle',default=None,help='Optional local path or URL to netx-toolchain-<plat>.tar.gz')
    it_cmd.add_argument('--skip-eda',action='store_true',help='Skip Yosys/ABC/Bitwuzla installation')
    it_cmd.add_argument('--skip-arisca',action='store_true',help='Skip Arisca arithmetic verifier installation')
    it_cmd.add_argument('--check-only',action='store_true',help='Probe local tools without installing anything')
    un_cmd=commands.add_parser('uninstall',help='Disconnect NetX MCP + Skill from agents and optionally purge ~/.netx')
    un_cmd.add_argument('--agent',choices=['all','claude','codex','dsh'],default='all')
    un_cmd.add_argument('--scope',choices=['user','project'],default='user')
    un_cmd.add_argument('--project-dir',default=None)
    un_cmd.add_argument('--dsh-dir',default=None)
    un_cmd.add_argument('--dsh-profile',default=None)
    un_cmd.add_argument('--purge-data',action='store_true',help='Also remove ~/.netx/toolchain, empty ~/.netx, and ~/.cache/netx')
    un_cmd.add_argument('--dry-run',action='store_true',help='Preview uninstall actions without modifying files')
    up_cmd=commands.add_parser('update',help='Check for and install the latest NetX update')
    up_cmd.add_argument('--version',dest='target_version',default=None,help='Pin/switch to a specific tag, branch, or commit (e.g. v1.0.0)')
    up_cmd.add_argument('--release',action='store_true',help='Update to the latest tagged GitHub release (v*)')
    up_cmd.add_argument('--check-only',action='store_true',help='Check for updates without modifying files')
    up_cmd.add_argument('--skip-sync',action='store_true',help='Skip Python dependency re-sync (git checkout mode only)')
    up_cmd.add_argument('--bin-dir',default=None,help='Optional bin directory for refreshing CLI wrappers (git checkout mode only)')
    sa=commands.add_parser('setup',aliases=['setup-agent'],help='Interactive or flag-driven setup for EDA tools, MCP server, and NetX Skill (auto-detects installed agents)')
    sa.add_argument('--agent',choices=['auto',*SUPPORTED_AGENTS,'all'],default=None,help='Target agent (default: auto-detect installed agents; omit flags for interactive wizard)')
    sa.add_argument('--scope',choices=['user','project'],default='user')
    sa.add_argument('--project-dir',default=None)
    sa.add_argument('--dsh-dir',default=None,help='DeepSeek Harness (DSH) home (~/.dsh) or profile directory')
    sa.add_argument('--dsh-profile',default=None,help='DSH profile name (default: auto-detect desktop/web)')
    sa.add_argument('--install',action='store_true',help='Write MCP config and install NetX Skill (default prints dry-run plan when --agent is given)')
    sa.add_argument('--dry-run',action='store_true',help='Preview MCP + Skill changes without modifying files')
    sa.add_argument('--install-tools',action='store_true',help='Also install missing EDA binaries (yosys, yosys-abc, bitwuzla, iverilog, vvp, sby, arisca) before configuring agents')
    sa.add_argument('--skip-arisca',action='store_true',help='When used with --install-tools, skip optional Arisca Rust build')
    sa.add_argument('--force',action='store_true',help='Back up and replace existing custom Skill directories when installing')
    op=commands.add_parser('open');op.add_argument('path');op.add_argument('--task',choices=['reverse'],default='reverse')
    op.add_argument('--seed',type=int,default=0)
    op.add_argument('--structural-view',action='store_true',help='AIGER targets: analyze a primitive-gate Verilog view proved equivalent to the source')
    op.add_argument('--cells-path',default=None,help='Optional cell-library Verilog file for sequential/standard-cell netlists')
    op.add_argument('--top',default=None,help='Optional explicit top module name override')
    op.add_argument('--clock',default=None,help='Optional explicit clock input port override (sequential targets)')
    op.add_argument('--reset',default=None,help='Optional explicit reset input port override (sequential targets)')
    op.add_argument('--reset-active',type=int,choices=[0,1],default=None,help='Optional reset active polarity (0 or 1)')
    cp=commands.add_parser('call');cp.add_argument('session_id');cp.add_argument('operation');cp.add_argument('--args',default=None);cp.add_argument('--args-file',default=None,help='Path to JSON file (or "-" for stdin) containing operation arguments');cp.add_argument('--timeout',type=float,default=60);cp.add_argument('--revision',type=int)
    bp=commands.add_parser('batch');bp.add_argument('session_id');bp.add_argument('--calls',default=None);bp.add_argument('--calls-file',default=None,help='Path to JSON file (or "-" for stdin) containing batch calls');bp.add_argument('--timeout',type=float,default=60);bp.add_argument('--revision',type=int)
    catalog=commands.add_parser('operations');catalog.add_argument('session_id');catalog.add_argument('--operation');catalog.add_argument('--summary',action='store_true')
    commands.add_parser('unknowns').add_argument('session_id')
    ep=commands.add_parser('evidence');ep.add_argument('evidence_id');ep.add_argument('--field');ep.add_argument('--offset',type=int,default=0);ep.add_argument('--limit',type=int,default=100000)
    xp=commands.add_parser('export');xp.add_argument('session_id');xp.add_argument('path')
    ax=commands.add_parser('export-artifact');ax.add_argument('session_id');ax.add_argument('evidence_id');ax.add_argument('artifact_sha256');ax.add_argument('directory')
    for name in ('record-unknown','update-unknown'):
        up=commands.add_parser(name);up.add_argument('session_id');up.add_argument('--args',default=None);up.add_argument('--args-file',default=None);up.add_argument('--revision',type=int)
    uq=commands.add_parser('unknown-registry');uq.add_argument('session_id');uq.add_argument('--status');uq.add_argument('--offset',type=int,default=0);uq.add_argument('--limit',type=int,default=50);uq.add_argument('--history',action='store_true')
    commands.add_parser('sessions')
    a=p.parse_args(argv)
    if a.command == 'tcb':
        return tcb_execute(a)
    try:
        if a.command=='doctor':
            result=diagnose_environment(a.workspace)
            print(json.dumps(result,indent=2))
            return 0 if result['ready'] else 1
        if a.command=='install-tools':
            result=install_eda_tools(
                prefix=a.prefix,
                toolchain_root=a.toolchain_dir,
                bundle=a.bundle,
                skip_eda=a.skip_eda,
                skip_arisca=a.skip_arisca,
                check_only=a.check_only,
            )
            print(json.dumps(result,indent=2))
            return 0 if result.get('ready', result.get('status')=='ready') else 1
        if a.command=='uninstall':
            un_targets=('claude','codex','dsh') if a.agent=='all' else (a.agent,)
            result=uninstall_netx(
                un_targets,
                scope=a.scope,
                project_dir=a.project_dir,
                dsh_dir=a.dsh_dir,
                dsh_profile=a.dsh_profile,
                purge_data=a.purge_data,
                dry_run=a.dry_run,
            )
            print(json.dumps(result,indent=2))
            return 0
        if a.command=='update':
            result=update_netx(
                version=a.target_version,
                release=a.release,
                check_only=a.check_only,
                skip_sync=a.skip_sync,
                bin_dir=a.bin_dir,
            )
            print(json.dumps(result,indent=2))
            return 0
        if a.command in ('setup-agent','setup'):
            if a.agent is None and not a.install and not a.install_tools and not a.dry_run and sys.stdin.isatty():
                return run_interactive_setup(
                    scope=a.scope,
                    workspace=a.workspace,
                    project_dir=a.project_dir,
                    dsh_dir=a.dsh_dir,
                    dsh_profile=a.dsh_profile,
                    force=a.force,
                )
            tool_res=None
            if a.install_tools and not a.dry_run:
                tool_res=install_eda_tools(skip_arisca=a.skip_arisca)
                if not tool_res.get('ready', False):
                    missing=tool_res.get('missing_required') or []
                    print(json.dumps({
                        'status':'error',
                        'ready':False,
                        'installed':False,
                        'missing_required':missing,
                        'tools':tool_res,
                        'reason':(
                            f"required EDA tools are still missing after installation attempt: {', '.join(missing)}; "
                            "aborting agent setup before writing config or skill files"
                        ),
                    },indent=2))
                    return 1
            eff_agent=a.agent or 'auto'
            detected=None
            if eff_agent=='auto':
                detected=detect_installed_agents()
                targets=tuple(detected) if detected else ('generic',)
            elif eff_agent=='all':
                targets=('claude','codex','dsh')
            else:
                targets=(eff_agent,)
            eff_install = bool(a.install and not a.dry_run)
            items=apply_agents_setup(
                targets,
                scope=a.scope,
                workspace=a.workspace,
                project_dir=a.project_dir,
                dsh_dir=a.dsh_dir,
                dsh_profile=a.dsh_profile,
                install=eff_install,
                force=a.force,
            )
            result=items[0] if len(items)==1 else {'agents':items,'installed':eff_install}
            if a.dry_run and isinstance(result,dict):
                result['dry_run']=True
            if detected is not None and isinstance(result,dict):
                result['detected_agents']=detected
            if tool_res is not None:
                result={'tools':tool_res,'setup':result}
            print(json.dumps(result,indent=2))
            return 0
        app=Investigation(a.workspace)
        if a.command=='open':
            open_req={k:getattr(a,k) for k in ('path','task','seed','structural_view')}
            for opt_k in ('cells_path','top','clock','reset','reset_active'):
                if getattr(a,opt_k,None) is not None:
                    open_req[opt_k]=getattr(a,opt_k)
            result=app.open(open_req)
        elif a.command=='call':
            call_args=_expand_cli_verilog_path(a.operation,_load_json_arg(a.args,a.args_file,default={},label='args'))
            result=app.call({'session_id':a.session_id,'operation':a.operation,'arguments':call_args,'timeout':a.timeout,'expected_revision':a.revision})
        elif a.command=='batch':
            raw_calls=_load_json_arg(a.calls,a.calls_file,label='calls')
            if isinstance(raw_calls,list):
                calls=[
                    ({**item,'arguments':_expand_cli_verilog_path(item.get('operation'),item['arguments'])}
                     if isinstance(item,dict) and 'arguments' in item else item)
                    for item in raw_calls
                ]
            else:
                calls=raw_calls
            result=app.batch({'session_id':a.session_id,'calls':calls,'timeout':a.timeout,'expected_revision':a.revision})
        elif a.command=='operations':result=app.operations(a.session_id,a.operation,a.summary)
        elif a.command=='sessions':result=app.ledger.sessions()
        elif a.command=='unknowns':result=app.ledger.unknowns(a.session_id)
        elif a.command=='record-unknown':result=app.record_unknown(a.session_id,_load_json_arg(a.args,a.args_file,label='args'),a.revision)
        elif a.command=='update-unknown':result=app.update_unknown(a.session_id,_load_json_arg(a.args,a.args_file,label='args'),a.revision)
        elif a.command=='unknown-registry':result=app.ledger.unknown_registry(a.session_id,a.status,a.offset,a.limit,a.history)
        elif a.command=='evidence':result=app.evidence(a.evidence_id,a.field,a.offset,a.limit)
        elif a.command=='export-artifact':result=app.export_artifact(a.session_id,a.evidence_id,a.artifact_sha256,a.directory)
        else:result=app.export(a.session_id,a.path)
        print(json.dumps(result,indent=2));return 0
    except Exception as exc:
        print(json.dumps({'status':'error','type':type(exc).__name__,'reason':str(exc)}));return 1


if __name__=='__main__':sys.exit(main())
