"""Serial, version-bound corpus evaluation of the target-bound GPT/MCP runner.

Every planned case remains in the denominator. Partial runs are explicitly
incomplete. A report's verified artifact and quality gate, not model prose,
determine acceptance. Resuming requires identical configuration and source.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from benchmarks.gpt_agent import public_input
from benchmarks.preflight import settings as preflight_settings
from benchmarks.contest_rules import PROFILES
from netx.domain.identity import implementation_id
from netx.application.toolchain import fingerprints


def plan(suites, policies, repeats):
    rows=[]
    for repeat in range(1,repeats+1):
        for suite in suites:
            for number in range(1,(30 if suite=='reverse' else 14)+1):
                # Alternate policy order by case and repeat to reduce order bias.
                order=policies if (number+repeat)%2==0 else list(reversed(policies))
                for policy in order:
                    case=f'test{number:02d}'
                    rows.append({'id':f'{suite}-{case}-{policy}-r{repeat}',
                                 'suite':suite,'case':case,'policy':policy,'repeat':repeat})
    return rows


def summarize(planned, rows):
    groups={}
    for item in planned:
        key=item['suite']+'/'+item['policy'];g=groups.setdefault(key,{'planned':0,'completed':0,'proved':0,'quality_accepted':0,'statuses':{}})
        g['planned']+=1
        if item['id'] in rows:
            r=rows[item['id']];g['completed']+=1;g['proved']+=r['status']=='proved';g['quality_accepted']+=bool(r.get('quality_accepted'))
            g['statuses'][r['status']]=g['statuses'].get(r['status'],0)+1
    return {'complete':len(rows)==len(planned),'planned':len(planned),'completed':len(rows),'groups':groups,'rows':rows,'sota_claim':False}


def run(args):
    preflight=preflight_settings(args)
    root=Path(__file__).resolve().parents[1];out=Path(args.out).resolve()
    suites=['reverse','eco2021'] if args.suite=='both' else [args.suite]
    policies=args.policies.split(',')
    if len(set(policies))!=len(policies) or set(policies)-{'atomic','mixed'}:raise ValueError('invalid policies')
    if args.repeats<1:raise ValueError('positive repeats required')
    batch_calls=getattr(args,'batch_calls',False)
    response_view=getattr(args,'response_view','compact')
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    planned=plan(suites,policies,args.repeats)
    for suite in suites:
        for number in range(1,(30 if suite=='reverse' else 14)+1):public_input(suite,f'test{number:02d}')
    # All experiment code, including the harness, is frozen for resume.
    if args.arisca:os.environ['NETX_ARISCA']=str(Path(args.arisca).resolve(strict=True))
    def source_hash():
        files=sorted(p for directory in ('netx','benchmarks','exp') for p in (root/directory).rglob('*.py'))
        digest=hashlib.sha256()
        for p in files:digest.update(str(p.relative_to(root)).encode()+b'\0'+p.read_bytes()+b'\0')
        return digest.hexdigest()
    manifest={'schema':'netx.gpt-matrix.v1','implementation':implementation_id(),'source_sha256':source_hash(),'toolchain':fingerprints(),
              'model':args.model,'reasoning':args.reasoning,'client':str(Path(args.client).resolve()),
              'client_version':subprocess.run([args.client,'--version'],capture_output=True,text=True,check=True,timeout=10).stdout.strip(),
              'arisca':str(Path(args.arisca).resolve()) if args.arisca else None,
              'arisca_mode':os.environ.get('NETX_ARISCA_MODE','single'),'response_view':response_view,'batch_calls':batch_calls,'policies':policies,'repeats':args.repeats,
              'preflight':preflight,'budgets':{s:PROFILES[s]['seconds'] for s in suites},'planned':planned,
              'resource_profile':'cloud GPT and local tools; contest deadlines only; not certified hardware compliance',
              'sota_claim':False,'stop_after_consecutive_infrastructure_errors':3}
    if args.resume:
        if json.loads((out/'manifest.json').read_text())!=manifest:raise ValueError('resume configuration/source mismatch')
    else:
        out.mkdir(parents=True,exist_ok=False);(out/'manifest.json').write_text(json.dumps(manifest,indent=2))
    rows={}; consecutive_errors=0
    def save(reason=None):
        summary=summarize(planned,rows)
        if reason:summary['stop_reason']=reason
        temp=out/'summary.tmp';temp.write_text(json.dumps(summary,indent=2));temp.replace(out/'summary.json')
    for item in planned:
        if source_hash()!=manifest['source_sha256'] or fingerprints()!=manifest['toolchain']:
            raise ValueError('source or toolchain changed during matrix')
        case_out=out/item['id'];report=case_out/'report.json'
        if report.exists():
            rows[item['id']]=json.loads(report.read_text());continue
        if case_out.exists():
            # Never overwrite a partial trajectory. Operator may archive it,
            # then resume; distinguish this from a completed algorithm unknown.
            raise ValueError(f'partial case directory requires inspection: {case_out}')
        save();started=time.monotonic()
        cmd=[sys.executable,'-m','benchmarks.gpt_agent','--client',args.client,'--model',args.model,
             '--reasoning',args.reasoning,'--suite',item['suite'],'--case',item['case'],'--policy',item['policy'],'--response-view',response_view,'--out',str(case_out)]
        if preflight['enabled']:cmd+=['--preflight-seconds',str(preflight['seconds']),'--preflight-proof-timeout',str(preflight['proof_timeout_seconds'])]
        if batch_calls:cmd+=['--batch-calls']
        if args.arisca:cmd+=['--arisca',args.arisca]
        with (out/(item['id']+'.log')).open('w') as stream:
            # gpt_agent owns the hard per-case wall clock and its process tree.
            completed=subprocess.run(cmd,cwd=root,stdout=stream,stderr=subprocess.STDOUT)
        if report.exists():rows[item['id']]=json.loads(report.read_text())
        else:
            # Infrastructure failures remain in the denominator, with raw logs.
            case_out.mkdir(exist_ok=True)
            rows[item['id']]={'status':'infrastructure-error','quality_accepted':False,'exit_code':completed.returncode,'seconds':time.monotonic()-started}
            report.write_text(json.dumps(rows[item['id']],indent=2))
        save();print(item['id'],rows[item['id']]['status'],rows[item['id']].get('quality_accepted',False),flush=True)
        consecutive_errors=consecutive_errors+1 if rows[item['id']]['status']=='infrastructure-error' else 0
        if consecutive_errors>=3:
            save('three consecutive infrastructure errors; unfinished cases remain pending')
            raise RuntimeError('repeated infrastructure errors; inspect logs before resuming')
    save()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--client',required=True);parser.add_argument('--model',required=True)
    parser.add_argument('--reasoning',default='high',choices=['low','medium','high','xhigh'])
    parser.add_argument('--arisca');parser.add_argument('--suite',choices=['reverse','eco2021','both'],default='both')
    parser.add_argument('--policies',default='atomic,mixed');parser.add_argument('--repeats',type=int,default=1)
    parser.add_argument('--preflight-seconds',type=float,default=0.)
    parser.add_argument('--preflight-proof-timeout',type=float,default=5.)
    parser.add_argument('--batch-calls',action='store_true')
    parser.add_argument('--response-view',choices=['full','compact','focused'],default='compact')
    parser.add_argument('--out',required=True);parser.add_argument('--resume',action='store_true')
    run(parser.parse_args())


if __name__=='__main__':main()
