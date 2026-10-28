"""Reproducible bounded matrix through the SAME application API as MCP/CLI.

No reference RTL is supplied for reverse engineering. ECO legitimately receives
its old/new specifications. Every row retains immutable evidence, time budget,
source identities and candidate-versus-proof distinctions. Published numbers
are not silently combined with new measurements.
"""
from __future__ import annotations
import argparse
from concurrent.futures import ThreadPoolExecutor,as_completed
import json
import hashlib
import importlib.metadata
from pathlib import Path
import platform
import time
from netx.application.service import Investigation
from netx.domain.identity import implementation_id


def run_case(root,suite,path,flow,timeout):
    started=time.monotonic()
    spec={'path':str(path/'top_primitive.v')} if suite=='reverse' else {
        'path':str(path/'g1.v'),'task':'eco2021','golden':str(path/'r2.v'),'old_spec':str(path/'r1.v')}
    name=f'{suite}-{flow}-{path.name}'
    row={'case':path.name,'suite':suite,'policy':flow,'budget_seconds':timeout}
    try:
        app=Investigation(root/'workspace')
        opened=app.open(spec,timeout=min(timeout,30))
        row.update(session_id=opened['session_id'],target_digest=opened['target_digest'])
        if opened['status']=='error':
            row.update(status='error',reason=opened['reason']);return name,row
        remaining=timeout-(time.monotonic()-started)
        if remaining<=0:
            row.update(status='unknown',reason='opening exhausted budget');return name,row
        args={'flow':flow,'abc_timeout':min(10.0,remaining/4),'egraph':False} if suite=='reverse' else {'budget_s':min(20.0,remaining/4)}
        result=app.call(dict(session_id=opened['session_id'],operation='recover' if suite=='reverse' else 'solve',arguments=args,timeout=remaining))
        row.update(status=result['status'],evidence_id=result['evidence_id'],reason=result.get('reason'),result=result['result'])
        app.export(opened['session_id'],root/f'{name}.evidence.json')
        if suite=='reverse' and result['status']=='proved' and result['result'].get('candidate_verilog'):
            try:
                from exp.rtl_cost import source_cost
                audit=source_cost(result['result']['candidate_verilog'],top='top')
                row['rtl_cost_audit']={'cost':audit['cost'],'parser':audit['parser'],'metric':'in-repository Appendix A/B implementation; not official executable'}
            except Exception as exc:
                row['rtl_cost_audit']={'status':'unavailable','reason':str(exc)}
    except Exception as exc:
        row.update(status='error',reason=f'{type(exc).__name__}: {exc}')
    finally:
        row['seconds']=round(time.monotonic()-started,3)
    return name,row


def package_version(name):
    try:return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:return 'unpackaged-or-unavailable'


def main():
    p=argparse.ArgumentParser()
    p.add_argument('--suite',choices=['reverse','eco2021','both'],default='both')
    p.add_argument('--flows',default='netx,wolfex')
    p.add_argument('--timeout',type=float,default=60)
    p.add_argument('--jobs',type=int,default=2)
    p.add_argument('--cases',default='')
    p.add_argument('--out',required=True)
    args=p.parse_args()
    if not 0<args.timeout<=1800 or not 1<=args.jobs<=8: p.error('invalid budget or concurrency')
    root=Path(args.out).resolve();root.mkdir(parents=True,exist_ok=False)
    base=Path(__file__).parent
    selections=set(args.cases.split(',')) if args.cases else None
    tasks=[]
    if args.suite in ('reverse','both'):
        tasks.extend(('reverse',d,flow) for d in sorted((base/'iccad22/testcase').glob('test*')) for flow in args.flows.split(','))
    if args.suite in ('eco2021','both'):
        tasks.extend(('eco2021',d,'symbolic') for d in sorted((base/'iccad21').glob('test*')) if d.is_dir())
    if selections:tasks=[t for t in tasks if t[1].name in selections]
    manifest={'implementation':implementation_id(),'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              'packages':{name:package_version(name) for name in ('numpy','sympy','z3-solver','networkx','pydantic','jsonschema','psutil','python-sat','scipy','mcp')},'host':platform.platform(),'python':platform.python_version(),
              'budget_per_case_seconds':args.timeout,'jobs':args.jobs,'cases':len(tasks),
              'policy':'fixed symbolic; no paid model invocation','metrics':{
                  'reverse':'strict full-output proof; expression shared cost is a proxy, not official scorer output',
                  'eco2021':'whole-patch CEC; AIG nodes are a proxy, not official scorer output'},
              'sota_claim':False}
    (root/'manifest.json').write_text(json.dumps(manifest,indent=2))
    Investigation(root/'workspace')  # Initialize schema before parallel workers.
    rows=[]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        pending=[pool.submit(run_case,root,suite,path,flow,args.timeout) for suite,path,flow in tasks]
        for f in as_completed(pending):
            name,row=f.result();rows.append(row)
            (root/f'{name}.json').write_text(json.dumps(row,indent=2))
            print(name,row['status'],row['seconds'],row.get('reason') or '',flush=True)
    rows.sort(key=lambda x:(x['suite'],x['policy'],x['case']))
    summary={'manifest':manifest,'counts':{s:sum(r['status']==s for r in rows) for s in sorted({r['status'] for r in rows})},'rows':rows}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))


if __name__=='__main__':main()
