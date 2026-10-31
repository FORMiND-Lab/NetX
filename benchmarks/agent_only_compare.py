"""External paired-artifact comparison; this code is never exposed to Agent."""
from __future__ import annotations
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import sys
from benchmarks.agent_only import grade,evaluator_identity
from benchmarks.gpt_agent import public_input


def metrics(report):
    usage=report.get('usage',{});a=usage.get('input_tokens');b=usage.get('output_tokens')
    return {'original_status':report.get('status'),'original_quality_accepted':report.get('quality_accepted'),
            'seconds':report.get('seconds'),'whole_trial_wall_seconds':report.get('seconds'),
            'timed_out':report.get('timed_out'),'transport_abort':report.get('transport_abort'),
            'client_diagnostic_count':len(report.get('client_diagnostics') or []),
            'network_disturbance_observed':bool(report.get('client_diagnostics') or report.get('transport_abort') or report.get('turn_errors')),
            'first_valid_artifact_seconds':None,
            'first_valid_artifact_note':'Unavailable: original logs/ledger have no trustworthy global terminal-proof/artifact version timestamps; no latency is inferred from final mtime.',
            'input_tokens':a,'cached_input_tokens':usage.get('cached_input_tokens'),
            'output_tokens':b,'reasoning_output_tokens':usage.get('reasoning_output_tokens'),
            'total_reported_tokens':a+b if isinstance(a,int) and isinstance(b,int) else None,
            'usage_complete':report.get('usage_complete',bool(usage) and not report.get('timed_out',False)),
            'original_cost':report.get('cost_audit',{}).get('cost')}


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--pilot',required=True);p.add_argument('--netx-reverse',required=True);p.add_argument('--netx-eco',required=True);p.add_argument('--out',required=True);args=p.parse_args()
    pilot=Path(args.pilot);plan=json.loads((pilot/'plan.json').read_text());out=Path(args.out);out.mkdir(parents=True,exist_ok=False);rows=[]
    for item in plan['planned']:
        suite,case_name=item['suite'],item['case'];case,_=public_input(suite,case_name)
        baseline=pilot/'trials'/item['id'];baseline_manifest=json.loads((baseline/'manifest.json').read_text()) if (baseline/'manifest.json').exists() else None
        policies=['atomic','mixed'] if suite=='reverse' else ['atomic']
        paths=[('agent-only',baseline)]
        paths += [('netx-'+policy,(Path(args.netx_reverse) if suite=='reverse' else Path(args.netx_eco))/(f'{suite}-{case_name}-{policy}-r1')) for policy in policies]
        for arm,directory in paths:
            report_path=directory/'report.json';row={'suite':suite,'case':case_name,'arm':arm,'source_report':str(report_path)}
            if not report_path.exists():row['state']='pending';rows.append(row);continue
            report=json.loads(report_path.read_text());row.update(state='complete',**metrics(report))
            manifest=json.loads((directory/'manifest.json').read_text());row['source_manifest_sha256']=hashlib.sha256((directory/'manifest.json').read_bytes()).hexdigest()
            if arm=='agent-only':row['isolation_profile_sha256']=manifest.get('isolation_profile_sha256')
            elif baseline_manifest:
                row['configuration_match']={
                    'model':manifest.get('model')==baseline_manifest.get('model'),
                    'reasoning':manifest.get('reasoning')==baseline_manifest.get('reasoning'),
                    'client_version':manifest.get('client')==baseline_manifest.get('client_version'),
                    'budget_seconds':manifest.get('budget_seconds')==baseline_manifest.get('budget_seconds'),
                    'input_provenance':manifest.get('source_provenance')==baseline_manifest.get('source_provenance')}
                evidence=directory/'evidence.json'
                if evidence.exists():
                    records=json.loads(evidence.read_text()).get('records',[]);tools=records[0].get('provider',{}).get('tools',{}) if records else {}
                    row['backend_hash_match']={name:baseline_manifest['programs'][name]['sha256']==tools.get(key,{}).get('sha256') for name,key in [('yosys','yosys'),('abc','yosys-abc'),('arisca','arisca')]}
            filename='candidate.v' if suite=='reverse' else 'patch.v';artifact=directory/filename
            if artifact.exists():
                common=out/item['id']/arm;work=common/'work';work.mkdir(parents=True)
                shutil.copyfile(artifact,work/filename)
                result=grade(suite,case,common,common)
                row['common_grader']={'status':result['status'],'seconds':result.get('seconds'),'cost':result.get('cost_audit',{}).get('cost'),
                    'quality_accepted':bool(result['status']=='proved' and (result.get('cost_audit',{}).get('passes_reduction_threshold') if suite=='reverse' else isinstance(result.get('cost_audit',{}).get('cost'),int))),
                    'artifact_sha256':result.get('artifact_sha256')}
                (common/'common-grader.json').write_text(json.dumps(result,indent=2))
            else:row['common_grader']={'status':'missing-artifact'}
            rows.append(row)
    record={'schema':'agent-only-paired-comparison.v1','scope':'predeclared four-case pilot; not a corpus claim or causal IR ablation',
            'token_convention':'input + output total only; cached_input subset of input and reasoning_output subset of output. Missing usage is null, never zero.',
            'timing_convention':'seconds is whole-trial wall time, not first-valid-artifact latency. Original logs lack trustworthy global artifact-version times, so first completion is unavailable. Network-disturbed rows cannot establish pure algorithm speed. Common external regrading time is separate. Concurrent host load and source-version differences remain confounders.',
            'proof_convention':'retain original framework proof and common external grader independently. A common-grader timeout does not erase a valid original SCA proof.',
            'planned_cases':len(plan['planned']),'rows':rows,'sota_claim':False}
    (out/'evaluation-provenance.json').write_text(json.dumps(evaluator_identity(),indent=2))
    (out/'comparison.json').write_text(json.dumps(record,indent=2))
    lines=['Agent-only / NetX pilot comparison','',record['scope'],'','suite / case | arm | original status | common grade | cost | whole-trial seconds | timed out | client diagnostics | input | cached input | output | reasoning output']
    for r in rows:
        if r['state']!='complete':lines.append(f"{r['suite']} / {r['case']} | {r['arm']} | pending");continue
        g=r.get('common_grader',{});number=lambda k:str(r[k]) if r.get(k) is not None else 'unavailable'
        lines.append(f"{r['suite']} / {r['case']} | {r['arm']} | {r['original_status']} | {g.get('status')} | {g.get('cost')} | {r['seconds']:.2f} | {r.get('timed_out')} | {r.get('client_diagnostic_count')} | {number('input_tokens')} | {number('cached_input_tokens')} | {number('output_tokens')} | {number('reasoning_output_tokens')}")
    lines += ['',record['token_convention'],record['timing_convention'],record['proof_convention']]
    (out/'comparison.txt').write_text('\n'.join(lines)+'\n');print('\n'.join(lines))


if __name__=='__main__':main()
