"""REA-style one-shot JSON CLI over the shared investigation application."""
import argparse
import json
from pathlib import Path
import sys
from netx.application.service import Investigation
from netx.application.toolchain import diagnose_environment, ensure_tool_path
from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES
from netx.server.setup_agent import SUPPORTED_AGENTS, apply_agent_setup

_VERILOG_PATH_OPS = frozenset({'audit_cost', 'check_artifact', 'check_rewrite'})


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
    p.add_argument('--workspace',default=None)
    commands=p.add_subparsers(dest='command',required=True)
    commands.add_parser('doctor',help='Check local EDA binaries and Python dependencies')
    sa=commands.add_parser('setup-agent',help='Print or install NetX MCP + Skill integration for Claude Code, Codex, or DeepSeek DSH')
    sa.add_argument('--agent',choices=[*SUPPORTED_AGENTS,'all'],default='all')
    sa.add_argument('--scope',choices=['user','project'],default='user')
    sa.add_argument('--project-dir',default=None)
    sa.add_argument('--dsh-dir',default=None,help='DeepSeek Harness (DSH) home (~/.dsh) or profile directory')
    sa.add_argument('--dsh-profile',default=None,help='DSH profile name (default: auto-detect desktop/web)')
    sa.add_argument('--install',action='store_true',help='Write MCP config and link skills/netx/SKILL.md (default prints dry-run plan)')
    op=commands.add_parser('open');op.add_argument('path');op.add_argument('--task',choices=['reverse','eco','eco-weighted','eco2017','eco2021'],default='reverse')
    op.add_argument('--golden');op.add_argument('--old-spec');op.add_argument('--weights');op.add_argument('--seed',type=int,default=0)
    op.add_argument('--structural-view',action='store_true',help='AIGER targets: analyze a primitive-gate Verilog view proved equivalent to the source')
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
    try:
        if a.command=='doctor':
            result=diagnose_environment(a.workspace)
            print(json.dumps(result,indent=2))
            return 0 if result['ready'] else 1
        if a.command=='setup-agent':
            targets=('claude','codex','dsh') if a.agent=='all' else (a.agent,)
            items=[apply_agent_setup(t,scope=a.scope,workspace=a.workspace,project_dir=a.project_dir,dsh_dir=a.dsh_dir,dsh_profile=a.dsh_profile,install=a.install) for t in targets]
            result=items[0] if len(items)==1 else {'agents':items,'installed':a.install}
            print(json.dumps(result,indent=2))
            return 0
        app=Investigation(a.workspace)
        if a.command=='open':result=app.open({k:getattr(a,k) for k in ('path','task','golden','old_spec','weights','seed','structural_view')})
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
