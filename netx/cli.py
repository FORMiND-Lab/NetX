"""REA-style one-shot JSON CLI over the shared investigation application."""
import argparse
import json
import sys
from netx.application.service import Investigation


def main(argv=None):
    p=argparse.ArgumentParser(prog='netx')
    p.add_argument('--workspace',default=None)
    commands=p.add_subparsers(dest='command',required=True)
    op=commands.add_parser('open');op.add_argument('path');op.add_argument('--task',choices=['reverse','eco','eco-weighted','eco2017','eco2021'],default='reverse')
    op.add_argument('--golden');op.add_argument('--old-spec');op.add_argument('--weights');op.add_argument('--seed',type=int,default=0)
    op.add_argument('--structural-view',action='store_true',help='AIGER targets: analyze a primitive-gate Verilog view proved equivalent to the source')
    cp=commands.add_parser('call');cp.add_argument('session_id');cp.add_argument('operation');cp.add_argument('--args',default='{}');cp.add_argument('--timeout',type=float,default=60);cp.add_argument('--revision',type=int)
    bp=commands.add_parser('batch');bp.add_argument('session_id');bp.add_argument('--calls',required=True);bp.add_argument('--timeout',type=float,default=60);bp.add_argument('--revision',type=int)
    catalog=commands.add_parser('operations');catalog.add_argument('session_id');catalog.add_argument('--operation');catalog.add_argument('--summary',action='store_true')
    commands.add_parser('unknowns').add_argument('session_id')
    ep=commands.add_parser('evidence');ep.add_argument('evidence_id');ep.add_argument('--field');ep.add_argument('--offset',type=int,default=0);ep.add_argument('--limit',type=int,default=100000)
    xp=commands.add_parser('export');xp.add_argument('session_id');xp.add_argument('path')
    ax=commands.add_parser('export-artifact');ax.add_argument('session_id');ax.add_argument('evidence_id');ax.add_argument('artifact_sha256');ax.add_argument('directory')
    for name in ('record-unknown','update-unknown'):
        up=commands.add_parser(name);up.add_argument('session_id');up.add_argument('--args',required=True);up.add_argument('--revision',type=int)
    uq=commands.add_parser('unknown-registry');uq.add_argument('session_id');uq.add_argument('--status');uq.add_argument('--offset',type=int,default=0);uq.add_argument('--limit',type=int,default=50);uq.add_argument('--history',action='store_true')
    commands.add_parser('sessions')
    a=p.parse_args(argv);app=Investigation(a.workspace)
    try:
        if a.command=='open':result=app.open({k:getattr(a,k) for k in ('path','task','golden','old_spec','weights','seed','structural_view')})
        elif a.command=='call':result=app.call({'session_id':a.session_id,'operation':a.operation,'arguments':json.loads(a.args),'timeout':a.timeout,'expected_revision':a.revision})
        elif a.command=='batch':result=app.batch({'session_id':a.session_id,'calls':json.loads(a.calls),'timeout':a.timeout,'expected_revision':a.revision})
        elif a.command=='operations':result=app.operations(a.session_id,a.operation,a.summary)
        elif a.command=='sessions':result=app.ledger.sessions()
        elif a.command=='unknowns':result=app.ledger.unknowns(a.session_id)
        elif a.command=='record-unknown':result=app.record_unknown(a.session_id,json.loads(a.args),a.revision)
        elif a.command=='update-unknown':result=app.update_unknown(a.session_id,json.loads(a.args),a.revision)
        elif a.command=='unknown-registry':result=app.ledger.unknown_registry(a.session_id,a.status,a.offset,a.limit,a.history)
        elif a.command=='evidence':result=app.evidence(a.evidence_id,a.field,a.offset,a.limit)
        elif a.command=='export-artifact':result=app.export_artifact(a.session_id,a.evidence_id,a.artifact_sha256,a.directory)
        else:result=app.export(a.session_id,a.path)
        print(json.dumps(result,indent=2));return 0
    except Exception as exc:
        print(json.dumps({'status':'error','type':type(exc).__name__,'reason':str(exc)}));return 1


if __name__=='__main__':sys.exit(main())
