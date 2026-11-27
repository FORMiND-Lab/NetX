"""Recorded GPT + target-bound MCP experiment, using an installed Codex CLI.

Requires the user's authenticated client and explicit authorization for model
experiments. This runner accepts only hash-audited public contest fixtures.
Cloud inference is a research extension to the original contest CPU rules.
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import subprocess
import shutil
import tempfile
import sys
import time
from benchmarks.contest_rules import PROFILES,eco_patch_cost
from benchmarks.transport import TransportWatch
from benchmarks import preflight
from netx.application.service import Investigation
from netx.application.process import kill_tree
from netx.domain.identity import implementation_id


def toml(value):
    if isinstance(value,dict):return '{'+', '.join(json.dumps(k)+' = '+toml(v) for k,v in value.items())+'}'
    return json.dumps(value)


def public_input(suite,case):
    base=Path(__file__).parent
    if suite=='eco2017':
        from benchmarks.iccad2017 import public_case
        return public_case(case)
    if suite=='epfl':
        from benchmarks.epfl import CASES,FIXTURES
        if case not in CASES:raise ValueError('unknown EPFL case')
        directory=FIXTURES/case;manifest=FIXTURES/'public_provenance.json'
        if not manifest.exists():raise ValueError('prepare EPFL fixtures with python -m benchmarks.epfl prepare')
        row=next((r for r in json.loads(manifest.read_text())['cases'] if r['case']==case),None)
        if row is None or row['aiger_sha256']!=CASES[case][1]:raise ValueError('case lacks pinned EPFL provenance')
        if hashlib.sha256((directory/'top_primitive.v').read_bytes()).hexdigest()!=row['sha256']:
            raise ValueError('fixture differs from its proved structural view')
        return directory,row
    directory=base/('iccad22/testcase' if suite=='reverse' else 'iccad21')/case
    manifest=base/('iccad22' if suite=='reverse' else 'iccad21')/'public_provenance.json'
    provenance=json.loads(manifest.read_text())
    matches=[r for r in provenance['cases'] if r['case']==case]
    if len(matches)!=1:raise ValueError('case lacks public provenance')
    row=matches[0]
    files=row.get('files',{'top_primitive.v':row})
    expected={'top_primitive.v'} if suite=='reverse' else {'g1.v','r1.v','r2.v'}
    if set(files)!=expected:raise ValueError('incomplete provenance')
    for name,record in files.items():
        if not record.get('official_member') or hashlib.sha256((directory/name).read_bytes()).hexdigest()!=record['sha256']:
            raise ValueError('fixture differs from hash-audited public source')
    if suite=='reverse' and any((directory/name).exists() for name in ('cells.v','contract.json','top_primitive.words')):
        raise ValueError('unaudited sidecar file')
    return directory,row


def configuration(root,out,sid,deadline,reasoning,policy,response_view='compact',batch_calls=False,runtime_root=None):
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    config={'model_reasoning_effort':reasoning,'features.shell_tool':False,'features.apps':False,
            'features.plugins':False,'agents.enabled':False,'features.memories':False,
            'features.request_permissions_tool':False,'web_search':'disabled',
            'skills.bundled.enabled':False,'skills.include_instructions':False,'project_doc_max_bytes':0,
            'mcp_servers.netx.command':sys.executable,'mcp_servers.netx.args':['-m','benchmarks.bound_mcp'],
            'mcp_servers.netx.required':True,'mcp_servers.netx.tool_timeout_sec':1800,
            'mcp_servers.netx.startup_timeout_sec':30,
            'mcp_servers.netx.env':{'PYTHONPATH':str(root),'NETX_EVAL_WORKSPACE':str((runtime_root or out)/'workspace'),
                                    'NETX_EVAL_SESSION':sid,'NETX_EVAL_DEADLINE':str(deadline),'NETX_EVAL_POLICY':policy,'NETX_EVAL_RESPONSE_VIEW':response_view}}
    if batch_calls:config['mcp_servers.netx.env']['NETX_EVAL_BATCH_CALLS']='1'
    for key in ('NETX_ARISCA','NETX_ARISCA_MODE','NETX_VERIFY_WORKERS','NETX_YOSYS','NETX_ABC'):
        if key in os.environ:config['mcp_servers.netx.env'][key]=os.environ[key]
    # These tools are explicitly scoped to the authorized local experiment.
    # No global approval setting or user configuration is modified.
    for tool in ('operation_schemas','invoke','read_evidence')+(('invoke_batch',) if batch_calls else ()):
        config[f'mcp_servers.netx.tools.{tool}.approval_mode']='approve'
    return config


def trajectory(path,batch_calls=False):
    usage={};calls=[];violations=[];errors=[];diagnostics=[]
    for line in path.read_text().splitlines():
        try:event=json.loads(line)
        except ValueError:continue  # A deadline may truncate the last JSONL item.
        if event['type']=='turn.completed':
            for k,v in event.get('usage',{}).items():usage[k]=usage.get(k,0)+v
        if event['type']=='turn.failed':errors.append(event)
        if event['type']=='error':diagnostics.append(event)
        item=event.get('item',{})
        if event['type']=='item.completed' and item.get('type')=='mcp_tool_call':
            calls.append({'server':item.get('server'),'tool':item.get('tool'),'arguments':item.get('arguments'),
                          'status':item.get('status'),'error':item.get('error')})
            if item.get('server')!='netx' or item.get('tool') not in ('operation_schemas','invoke','read_evidence')+(('invoke_batch',) if batch_calls else ()):
                violations.append(item.get('id'))
        elif event['type']=='item.completed' and item.get('type')=='error':
            diagnostics.append(event)
        elif event['type']=='item.completed' and item.get('type') not in ('agent_message','reasoning','plan','todo_list',None):
            violations.append(item.get('type'))
    return {'usage':usage,'calls':calls,'policy_violations':violations,'turn_errors':errors,'client_diagnostics':diagnostics}


def run_status(proved, timed_out, exit_code, errors, open_status, transport_abort=None):
    if proved:return 'proved'
    if transport_abort or open_status=='error' or (not timed_out and (exit_code not in (0,None) or errors)):
        return 'infrastructure-error'
    return 'unknown'


def run(args):
    preflight_config=preflight.settings(args)
    case,provenance=public_input(args.suite,args.case)
    root=Path(__file__).resolve().parents[1]
    out=Path(args.out).resolve();out.mkdir(parents=True,exist_ok=False)
    runtime_root=Path(tempfile.mkdtemp(prefix='netx-eval-'))
    process=None
    try:
        empty=runtime_root/'agent-cwd';empty.mkdir()
        budget=args.budget if args.budget is not None else PROFILES[args.suite]['seconds']
        # Client setup/version lookup is infrastructure, before the case timer.
        version=subprocess.run([args.client,'--version'],capture_output=True,text=True,timeout=10,check=True).stdout.strip()
        started=time.monotonic();deadline=time.time()+budget
        app=Investigation(runtime_root/'workspace')
        spec={'path':str(case/'top_primitive.v')} if args.suite=='reverse' else {
            'path':str(case/'g1.v'),'task':'eco2021','golden':str(case/'r2.v'),'old_spec':str(case/'r1.v')}
        opened=app.open(spec,timeout=min(60.0,budget,preflight_config['seconds'] if preflight_config['enabled'] else 60.0));sid=opened['session_id']
        phase=preflight.run(app,opened,case/'top_primitive.v',started,budget,preflight_config) if preflight_config['enabled'] else None
        preflight_accepted=bool(phase and phase['accepted'])
        response_view=getattr(args,'response_view','compact')
        if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
        batch_calls=getattr(args,'batch_calls',False)
        config=configuration(root,out,sid,deadline,args.reasoning,args.policy,response_view,batch_calls,runtime_root)
        manifest={'suite':args.suite,'case':args.case,'policy':args.policy,'response_view':response_view,'batch_calls':batch_calls,'model':args.model,'reasoning':args.reasoning,
                  'preflight':preflight_config,'budget_seconds':budget,'budget_profile':'contest-time' if args.budget is None else 'diagnostic',
                  'contest':PROFILES[args.suite],'resource_profile':'cloud GPT + local tools; NOT original contest hardware compliance',
                  'client':version,'host':platform.platform(),'implementation':implementation_id(),
                  'runner_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                  'preflight_sha256':hashlib.sha256(Path(preflight.__file__).read_bytes()).hexdigest(),
                  'mcp_sha256':hashlib.sha256((Path(__file__).with_name('bound_mcp.py')).read_bytes()).hexdigest(),
                  'transport_sha256':hashlib.sha256((Path(__file__).with_name('transport.py')).read_bytes()).hexdigest(),
                  'transport_failure_policy':{'window_seconds':300,'minimum_errors':3,'last_error_max_age_seconds':90},
                  'source_provenance':provenance,'configuration':config,
                  'runtime_paths':{'layout':'random-temporary-root','client_cwd':str(empty),'workspace':str(runtime_root/'workspace'),
                                   'archive':'workspace','scope':'trial-directory labels removed from client cwd and worker paths; public circuits may still be recognizable'},'sota_claim':False}
        (out/'manifest.json').write_text(json.dumps(manifest,indent=2))
        command=[args.client,'exec','--ignore-user-config','--ephemeral','--skip-git-repo-check','--json','--sandbox','read-only',
                 '-C',str(empty),'-m',args.model]
        for key,value in config.items():command+=['-c',key+'='+toml(value)]
        task=('Recover compact expressions for every original output. Check and commit each candidate, then call finalize. '
              'Minimize published Appendix A/B source-operator RTL cost; accepted reverse artifacts require candidate cost at most 30 percent of the primitive-gate count in the original input netlist (at least 70 percent reduction). Input pin selectors do not add primitive gates to that denominator. For partial recovery you may use mixed word overlays if available, then finalize with mode mixed to prove the original public interface; label partial results explicitly.'
              if args.suite=='reverse' else
              'Inspect the authorized G1/R1/R2 circuits and their behavior differences. Compare repairs at internal or primary-input points, '
              'shared-support joint repair and output repair. If available, compare_inputs evaluates chosen inputs; propose_patch lets you '
              'stage your own scalar primitive-gate patch using original G1 names. Then combine and require actual whole-patch equivalence '
              'against R2. Use a non-ANSI module port list with scalar input/output declarations in the body, matching the published contest format examples. Minimize published patch cost, not just patch gate count; a successful first repair can still be improved.')
        prompt=(f'Investigate one circuit snapshot using only the netx MCP tools. Discover schemas first. {task} '
                f'You have {budget:g} seconds total including model and tool time. Use evidence, not prior benchmark answers. '
                'Simulation is not proof; unknown and candidate must never be promoted. End with proof evidence IDs and unresolved outputs.')
        if args.suite=='reverse' and args.policy=='mixed':
            prompt+=(' When whole-output recovery is difficult, recover internal words with locate and replace, '
                     'then inspect alias_candidates for redundant positive/inverted representations. '
                     'Supply a fresh name with its replace_arguments and prove each batch; re-page after admission. '
                     'Unknown is inconclusive: inspect proof_diagnostics and eligibility/budget reasons before choosing a next probe. '
                     'Only increase a proof budget when an applicable method and remaining case time justify it; '
                     'set the enclosing invoke timeout to cover verification, subject to the server deadline. '
                     'A small residual-gate estimate is not the final cost: use finalize mode mixed and inspect quality_accepted.')
        if args.suite=='eco2021':
            prompt+=(' If available, bounded constant_repair can propose cheap shared-constant joint repairs. '
                     'For small Boolean repairs, select_targets followed by search_patch can search subsets of chosen points, '
                     'including original-value copies and complements. These operations stage candidates only; '
                     'combine must prove the actual artifact against all original outputs. '
                     'A bounded search failure is inconclusive: inspect its pool, family and budget before the next trial, '
                     'and compare actual patch_cost_audit rather than estimated support weight.')
        if phase:
            prompt+=f' A fixed symbolic preflight used part of the same case budget and did not meet the acceptance gate. Its evidence ID is {phase["evidence_id"]}; you may read it. The remaining time is at most {max(0.,budget-(time.monotonic()-started)):g} seconds; the server enforces the original deadline.'
        if batch_calls:prompt+=' When operations and arguments are already known, invoke_batch can submit up to eight in order; inspect each result, and do not treat batch completion as proof.'
        command.append(prompt)
        timed_out=False;exit_code=None;transport_abort=None;model_started_at=None;agent_budget=None
        with (out/'events.jsonl').open('w') as stdout,(out/'stderr.log').open('w') as stderr:
            left=budget-(time.monotonic()-started)
            if not preflight_accepted and left>0 and opened['status']!='error':
                model_started_at=time.monotonic();agent_budget=left
                process=subprocess.Popen(command,stdin=subprocess.DEVNULL,stdout=stdout,stderr=stderr,cwd=empty,
                                         env=os.environ,start_new_session=True)
                watch=TransportWatch()
                while process.poll() is None:
                    left=budget-(time.monotonic()-started)
                    if left<=0:
                        timed_out=True;kill_tree(process);break
                    try:process.wait(timeout=min(5.,left))
                    except subprocess.TimeoutExpired:
                        transport_abort=watch.observe(out/'events.jsonl',time.monotonic())
                        if transport_abort:
                            kill_tree(process);break
                exit_code=process.returncode
        ended=time.monotonic();elapsed=ended-started
        if not preflight_accepted and elapsed>=budget:timed_out=True
        app.export(sid,out/'evidence.json')
        bundle=json.loads((out/'evidence.json').read_text())
        audit=trajectory(out/'events.jsonl',batch_calls)
        model_started=model_started_at is not None
        if not model_started:
            audit['usage']={k:0 for k in ('input_tokens','cached_input_tokens','output_tokens','reasoning_output_tokens')}
        # The model's final message is never a success criterion.
        terminal='finalize' if args.suite=='reverse' else 'combine'
        proved=[r for r in bundle['records'] if r['operation']==terminal and r['status']=='proved']
        if preflight_accepted:
            proved=[r for r in bundle['records'] if r['evidence_id']==phase['evidence_id']]
            assert len(proved)==1 and preflight.gate(proved[0],case/'top_primitive.v')[0]
        report={'preflight':phase,'model_started':model_started,'agent_budget_seconds_at_start':agent_budget,
                'model_seconds':ended-model_started_at if model_started else 0.,
                'solution_source':'preflight' if preflight_accepted else ('agent' if proved else None),
                'usage_complete':not model_started or bool(audit['usage']) and not (timed_out or transport_abort or audit['turn_errors']) and exit_code==0,
                'status':run_status(proved,timed_out,exit_code,audit['turn_errors'],opened['status'],transport_abort),'seconds':elapsed,'timed_out':timed_out,'exit_code':exit_code,'transport_abort':transport_abort,
                'session_id':sid,'revision':bundle['revision'],**audit}
        if audit['policy_violations']:report['status']='invalid-policy'
        if proved:
            record=proved[-1];report['evidence_id']=record['evidence_id']
            result=record['result'];key='candidate_verilog' if args.suite=='reverse' else 'patch_v'
            artifact=result.get(key)
            if artifact:
                (out/('candidate.v' if args.suite=='reverse' else 'patch.v')).write_text(artifact)
                try:
                    if args.suite=='reverse':
                        report['cost_audit']=phase['cost_audit'] if preflight_accepted else preflight.reverse_cost(artifact,case/'top_primitive.v')
                    else:report['cost_audit']=eco_patch_cost(artifact)
                except Exception as exc:report['cost_audit']={'status':'unavailable','reason':str(exc)}
        cost=report.get('cost_audit',{})
        report['quality_accepted']=bool(report['status']=='proved' and (cost.get('passes_reduction_threshold') if args.suite=='reverse' else isinstance(cost.get('cost'),int) and proved[-1]['result'].get('artifact_application',{}).get('status')=='proved'))
        report['postprocess_seconds']=time.monotonic()-ended
        (out/'report.json').write_text(json.dumps(report,indent=2))
        print(json.dumps({k:v for k,v in report.items() if k not in ('calls',)},indent=2),flush=True)
    finally:
        # Never remove a live client's target storage on an exceptional path.
        if process is not None and process.poll() is None:
            kill_tree(process)
        workspace=runtime_root/'workspace'
        if workspace.exists():
            # Model has exited. Archive exactly the original ledger/state;
            # do not rewrite path strings inside content-addressed evidence.
            shutil.copytree(workspace,out/'workspace')
        # Preserve the original runtime if archiving fails.
        shutil.rmtree(runtime_root)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--client',required=True);p.add_argument('--model',required=True)
    p.add_argument('--arisca',help='Optional arithmetic prover executable (propagated to the bound server)')
    p.add_argument('--reasoning',default='high',choices=['low','medium','high','xhigh'])
    p.add_argument('--suite',choices=['reverse','eco2021'],default='reverse')
    p.add_argument('--case',required=True);p.add_argument('--policy',choices=['atomic','mixed'],default='mixed')
    p.add_argument('--response-view',choices=['full','compact','focused'],default='compact',help='Agent response presentation; full immutable evidence is retained in either mode')
    p.add_argument('--preflight-seconds',type=float,default=0.,help='Optional reverse-only fixed WolFEx prefix, charged to the same case deadline; default off')
    p.add_argument('--preflight-proof-timeout',type=float,default=5.)
    p.add_argument('--batch-calls',action='store_true',help='Explicit sequential-call transport ablation; default off')
    p.add_argument('--budget',type=float,help='Diagnostic override; default is official per-case time limit')
    p.add_argument('--out',required=True);args=p.parse_args()
    if args.budget is not None and not 0<args.budget<=PROFILES[args.suite]['seconds']:p.error('invalid budget')
    if args.arisca:os.environ['NETX_ARISCA']=str(Path(args.arisca).resolve(strict=True))
    run(args)


if __name__=='__main__':main()
