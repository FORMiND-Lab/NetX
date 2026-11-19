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
import os
from benchmarks.contest_rules import PROFILES,eco_patch_cost
from netx.application.partitioning import COMPOSITION_RESERVE_SECONDS, partition_jobs, prove_partitioned_artifact
from netx.application.service import Investigation
from netx.api.session import MAX_PROOF_TIMEOUT
from netx.domain.identity import implementation_id


REVERSE_FLOWS = ('netx', 'wolfex', 'netx-portfolio')
WEIGHTED_FALLBACK_SECONDS = 95.
LARGE_WEIGHTED_FALLBACK_SECONDS = 360.
LARGE_WEIGHTED_SOURCE_BYTES = 8 * 1024 * 1024
WEIGHTED_REFINEMENT_MIN_COST = 32
SHIFTED_PROOF_SECONDS = 300.


ECO_STRATEGIES = {
    'bitwise': ('bitwise',),
    'frontier': ('frontier',),
    'portfolio': ('frontier','bitwise'),
    'material-portfolio': ('frontier','shared-material','bitwise'),
    'sparse-portfolio': ('frontier','shared-pi','paired-pi','word-rewire','control-phase','shared-material','bitwise',
                         'shared-imports','binary-material','unary-boundaries'),
}
MATERIAL_OPTIONS = {
    'source_cap':512,'target_cap':512,'source_slots':2,'gate_slots':0,
    'max_cost':2,'max_repairs':4,'max_iterations':300,'conflicts':200000,
}
EXTENDED_MATERIAL_OPTIONS = {
    'source_cap':512,'target_cap':512,'max_cost':4,'max_iterations':350,'conflicts':100000,
}
UNARY_BOUNDARY_OPTIONS = {
    'source_cap':128,'target_cap':128,'source_slots':4,'gate_slots':3,'max_cost':7,
    'max_repairs':3,'max_iterations':512,'conflicts':120000,'unary_boundaries':True,
}
PI_SHARING_OPTIONS = {
    'source_cap':128,'target_cap':512,'max_cost':2,'max_iterations':256,'conflicts':200000,
}
PI_FUNCTION_OPTIONS = {
    'pi_cap':64,'pair_cap':512,'source_cap':256,'selector_cap':16,
    'patterns':256,'max_leaves':3,'max_refinements':4,
}
WORD_REWIRE_OPTIONS = {
    'max_profiles':512,'support_cap':256,'beam':12,'max_candidates':8,
    'patterns':1024,'max_refinements':4,'conflicts':100000,
}
ECO_PROPOSALS = {
    'shared-pi': ('propose_pi_sharing', PI_SHARING_OPTIONS, 45., 'pi_sharing_stage'),
    'paired-pi': ('propose_pi_functions', PI_FUNCTION_OPTIONS, 75., 'paired_pi_stage'),
    'word-rewire': ('propose_word_rewire', WORD_REWIRE_OPTIONS, 60., 'word_rewire_stage'),
    'control-phase': ('propose_control_phase', {}, 45., 'control_phase_stage'),
    'shared-material': ('propose_shared_material', MATERIAL_OPTIONS, 100., 'material_stage'),
    'shared-imports': ('propose_shared_material',
                       {**EXTENDED_MATERIAL_OPTIONS,'source_slots':4,'gate_slots':0,'max_repairs':8},
                       100., 'shared_imports_stage'),
    'binary-material': ('propose_shared_material',
                        {**EXTENDED_MATERIAL_OPTIONS,'source_slots':2,'gate_slots':1,'max_repairs':2},
                        100., 'binary_material_stage'),
    'unary-boundaries': ('propose_shared_material',UNARY_BOUNDARY_OPTIONS,30.,'unary_boundary_stage'),
}


def _eco_quality(trial):
    payload = trial.get('result',{})
    cost = payload.get('patch_cost_audit',{}).get('cost')
    proved = trial['status']=='proved'
    if proved and payload.get('artifact_application',{}).get('status')=='proved' and type(cost) is int:
        return 0, cost, 0
    return 1, float('inf'), 0 if proved else 1


def _proposal_trial(app, session, deadline, operation, options):
    """Search one bounded family, then verify each staged candidate."""
    attempts = []

    def call(operation, arguments, timeout):
        result = app.call(dict(session_id=session,operation=operation,arguments=arguments,timeout=timeout))
        attempts.append({'operation':operation,'evidence_id':result['evidence_id'],'status':result['status'],
                         'timeout_seconds':timeout})
        if result.get('result',{}).get('omitted'):
            return app.ledger.evidence(result['evidence_id'])
        return result

    timeout = min(75., (deadline-time.monotonic())*.75)
    if timeout<.05:
        return None, attempts
    result = call(operation,{**options,'budget_s':min(60.,timeout*.8)},timeout)
    if result['status']!='candidate':
        return result, attempts
    candidates=sorted(result['result']['candidates'],key=lambda candidate:candidate.get('cost',float('inf')))
    for candidate in candidates:
        time_left = deadline-time.monotonic()
        if time_left<.05:
            break
        staged = call('propose_patch',{'verilog':candidate['patch_v']},min(5.,time_left/4))
        if staged['status']!='candidate':
            continue
        time_left = deadline-time.monotonic()
        if time_left<.05:
            break
        result = call('combine',{'abc_timeout':min(15.,time_left/4)},min(20.,time_left))
        if result['status']=='proved':
            break
    return result, attempts


def _shifted_hierarchy_trial(app, sid, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= COMPOSITION_RESERVE_SECONDS:
        return None, None
    proposal = app.call(dict(session_id=sid, operation='propose_shifted_hierarchy',
                             arguments={}, timeout=min(12., remaining/4)))
    if proposal.get('result',{}).get('omitted'):
        proposal = app.ledger.evidence(proposal['evidence_id'])
    stage = {'strategy':'shifted-hierarchy','status':proposal['status'],
             'proposal_evidence_id':proposal['evidence_id']}
    if proposal['status'] != 'candidate':
        return None, stage
    try:
        result = proposal['result']
        artifact = result['candidate_verilog']
        artifact_sha = hashlib.sha256(artifact.encode()).hexdigest()
        decomposition = result['decomposition']
        jobs = partition_jobs(result['partition_plan'], artifact_sha, decomposition)
        verified, attempts, reason = prove_partitioned_artifact(
            app, sid, {'verilog':artifact,'decomposition':decomposition}, jobs, deadline)
    except (KeyError, TypeError, ValueError) as exc:
        return None, dict(stage,status='unknown',reason=str(exc))
    stage.update(status=verified['status'] if verified else 'unknown', reason=reason, attempts=attempts,
                 artifact_sha256=artifact_sha, partition_count=len(jobs))
    if verified and verified.get('result',{}).get('omitted'):
        verified = app.ledger.evidence(verified['evidence_id'])
    if verified and verified['status'] == 'proved':
        proof = verified['result'].get('artifact_proof',{})
        if (proof.get('status') == 'proved' and proof.get('artifact_sha256') == artifact_sha
                and artifact == verified['result'].get('candidate_verilog')):
            return verified, dict(stage,evidence_id=verified['evidence_id'])
        stage.update(status='unknown',reason='verified artifact identity did not match proposal')
    return None, stage


def run_case(root,suite,path,flow,timeout,proof_timeout=10.0,eco_strategy="bitwise"):
    started=time.monotonic()
    spec={'path':str(path/'top_primitive.v')} if suite=='reverse' else {
        'path':str(path/'g1.v'),'task':'eco2021','golden':str(path/'r2.v'),'old_spec':str(path/'r1.v')}
    name=f'{suite}-{flow}-{path.name}'
    row={'case':path.name,'suite':suite,'policy':flow,'budget_seconds':timeout,'proof_timeout_seconds':proof_timeout if suite=='reverse' else None}
    try:
        app=Investigation(root/'workspace')
        opened=app.open(spec,timeout=min(timeout,30))
        row.update(session_id=opened['session_id'],target_digest=opened['target_digest'])
        if opened['status']=='error':
            row.update(status='error',reason=opened['reason']);return name,row
        remaining=timeout-(time.monotonic()-started)
        if remaining<=0:
            row.update(status='unknown',reason='opening exhausted budget');return name,row
        if suite=='reverse':
            portfolio=flow=='netx-portfolio'
            weighted_cap=WEIGHTED_FALLBACK_SECONDS
            source=path/'top_primitive.v'
            if portfolio and source.is_file() and source.stat().st_size>=LARGE_WEIGHTED_SOURCE_BYTES:
                weighted_cap=LARGE_WEIGHTED_FALLBACK_SECONDS
            reserved=min(weighted_cap, remaining/4) if portfolio else 0.
            initial_budget=remaining-reserved
            effective=min(proof_timeout,initial_budget/4)
            row['proof_budget']={
                'requested_backend_seconds':proof_timeout,
                'effective_backend_seconds':effective,
                'api_maximum_backend_seconds':MAX_PROOF_TIMEOUT,
                'operation_deadline_seconds':initial_budget,
                'allocation':('min(requested, initial operation budget / 4)' if portfolio
                              else 'min(requested, remaining case time / 4)'),
                'semantics':'per backend/stage, not aggregate proof wall time; preprocessing may have separate limits; outer operation deadline remains enforced',
            }
            args={'flow':'netx' if portfolio else flow,'abc_timeout':effective,'egraph':False}
            if portfolio:
                shifted=min(max(proof_timeout, SHIFTED_PROOF_SECONDS), initial_budget/4)
                args['shifted_proof_timeout']=shifted
                row['proof_budget']['shifted_backend_seconds']=shifted
                row['proof_budget']['weighted_operation_reservation_seconds']=reserved
            result=app.call(dict(session_id=opened['session_id'],operation='recover',arguments=args,timeout=initial_budget))
            if result.get('result',{}).get('omitted'):result=app.ledger.evidence(result['evidence_id'])
            if portfolio:
                selected='netx'
                trials=[{'strategy':selected,'status':result['status'],'evidence_id':result['evidence_id']}]
                left=min(reserved,started+timeout-time.monotonic())
                incumbent=result['result']
                modular=incumbent.get('recovery_method')=='modular-quadratic'
                old_cost=incumbent.get('rtl_cost_audit',{}).get('candidate_cost')
                refine=type(old_cost) is int and old_cost>=WEIGHTED_REFINEMENT_MIN_COST
                if (result['status']!='proved' or modular or refine) and left>=.01:
                    weighted_budget=min(weighted_cap-5., .95*left)
                    candidate=app.call(dict(session_id=opened['session_id'],operation='recover_arithmetic',
                        arguments={'polynomial_backend':'weighted','budget_s':weighted_budget},timeout=left))
                    if candidate.get('result',{}).get('omitted'):
                        candidate=app.ledger.evidence(candidate['evidence_id'])
                    payload=candidate['result']
                    trials.append({'strategy':'weighted','status':candidate['status'],
                                   'evidence_id':candidate['evidence_id'],'operation_budget_seconds':left,
                                   'arithmetic_budget_seconds':weighted_budget,
                                   'reason':candidate.get('reason') or payload.get('reason')})
                    if candidate['status']==payload.get('artifact_status')=='proved' and payload.get('candidate_verilog'):
                        new_cost=payload.get('rtl_cost_audit',{}).get('candidate_cost')
                        cheaper=type(old_cost) is int and type(new_cost) is int and new_cost<old_cost
                        if result['status']!='proved' or cheaper:
                            selected,result='weighted',candidate
                if result['status']!='proved' and source.is_file():
                    verified, hierarchy = _shifted_hierarchy_trial(app, opened['session_id'], started+timeout)
                    if hierarchy is not None:
                        trials.append(hierarchy)
                    if verified is not None:
                        selected,result='shifted-hierarchy',verified
                row.update(strategy_trials=trials,selected_strategy=selected)
        else:
            strategies=ECO_STRATEGIES[eco_strategy]
            trials=[]
            for strategy in strategies:
                now=time.monotonic()
                remaining=started+timeout-now
                if remaining<=0:break
                # Commit each result separately. A slower second tactic cannot
                # erase the first tactic's verified artifact on timeout.
                limit=min(120.,remaining/3) if strategy=='frontier' and len(strategies)>1 else remaining
                if strategy in ECO_PROPOSALS:
                    operation,options,maximum,stage_key=ECO_PROPOSALS[strategy]
                    if strategy in ('shared-imports','binary-material','unary-boundaries') and any(
                        _eco_quality(prior)[1] <= options['max_cost'] for _,prior in trials
                    ):
                        row[stage_key]={'options':options,'attempts':[],
                                        'reason':'verified patch meets the material stage cost target'}
                        continue
                    stage_limit=min(maximum,remaining/3)
                    trial,attempts=_proposal_trial(app,opened['session_id'],now+stage_limit,operation,options)
                    row[stage_key]={'budget_seconds':stage_limit,'options':options,'attempts':attempts}
                    if trial is None:
                        continue
                else:
                    args={'strategy':strategy,'budget_s':min(20.,remaining/4)}
                    trial=app.call(dict(session_id=opened['session_id'],operation='solve',arguments=args,timeout=limit))
                    if trial.get('result',{}).get('omitted'):trial=app.ledger.evidence(trial['evidence_id'])
                trials.append((strategy,trial))
            if not trials:
                row.update(status='unknown',reason='opening exhausted budget');return name,row
            selected,result=min(trials,key=lambda item:_eco_quality(item[1]))
            row['eco_strategy']=eco_strategy;row['selected_strategy']=selected
            row['strategy_trials']=[{'strategy':strategy,'status':trial['status'],'evidence_id':trial['evidence_id'],
                                    'reason':trial.get('reason'),'cost':trial.get('result',{}).get('patch_cost_audit',{}).get('cost'),
                                    'artifact_status':trial.get('result',{}).get('artifact_application',{}).get('status')}
                                   for strategy,trial in trials]
        row.update(status=result['status'],evidence_id=result['evidence_id'],reason=result.get('reason'),result=result['result'])
        app.export(opened['session_id'],root/f'{name}.evidence.json')
        if suite=='reverse' and result['status']=='proved' and result['result'].get('candidate_verilog'):
            try:
                from exp.rtl_cost import source_cost,gate_reduction
                audit=source_cost(result['result']['candidate_verilog'],top='top')
                row['rtl_cost_audit']={'cost':audit['cost'],'parser':audit['parser'],'metric':'in-repository Appendix A/B implementation; not official executable'}
                original=source_cost((path/'top_primitive.v').read_text(),top='top')
                row['rtl_cost_audit'].update(original_cost=original['cost'],**gate_reduction(audit['cost'],original))
            except Exception as exc:
                row['rtl_cost_audit']={'status':'unavailable','reason':str(exc)}
        elif suite=='eco2021' and result['status']=='proved' and result['result'].get('patch_v'):
            try:row['patch_cost_audit']=eco_patch_cost(result['result']['patch_v'])
            except ValueError as exc:row['patch_cost_audit']={'status':'unavailable','reason':str(exc)}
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
    p.add_argument('--profile',choices=['diagnostic','contest-time'],default='diagnostic')
    p.add_argument('--timeout',type=float,help='Diagnostic case budget; default 60 seconds')
    p.add_argument('--jobs',type=int,default=1)
    p.add_argument('--eco-strategy',choices=ECO_STRATEGIES,default='portfolio')
    p.add_argument('--proof-timeout',type=float,default=10.0,
                   help=f'Default per-backend limit (max {MAX_PROOF_TIMEOUT:g} seconds); netx-portfolio separately budgets shifted proof')
    p.add_argument('--cases',default='')
    p.add_argument('--out',required=True)
    args=p.parse_args()
    if args.profile=='contest-time':
        if args.timeout is not None or args.jobs!=1:p.error('contest-time uses published per-suite deadlines and one case at a time')
        if os.environ.get('NETX_ARISCA_MODE','single')!='single':p.error('contest-time excludes parallel Arisca portfolio')
    else:
        if args.timeout is None:args.timeout=60.0
        if not 0<args.timeout<=28800:p.error('invalid diagnostic budget')
    if not 1<=args.jobs<=8:p.error('invalid concurrency')
    if not 0<args.proof_timeout<=MAX_PROOF_TIMEOUT:p.error('invalid per-proof timeout')
    if set(args.flows.split(','))-set(REVERSE_FLOWS):p.error('unknown recovery flow')
    budgets={suite:PROFILES[suite]['seconds'] if args.profile=='contest-time' else args.timeout for suite in ('reverse','eco2021')}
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
              'budget_per_case_seconds':budgets,'profile':args.profile,'jobs':args.jobs,'cases':len(tasks),
              'resource_compliance':'not certified; contest-time matches deadlines only; original contest additionally requires Linux and no parallel computation',
              'proof_timeout_seconds':args.proof_timeout,
              'proof_budget_policy':{'api_maximum_backend_seconds':MAX_PROOF_TIMEOUT,
                                     'allocation':'min(requested, initial operation budget / 4)',
                                     'portfolio_shifted_allocation':f'min(max(requested, {SHIFTED_PROOF_SECONDS:g}), initial operation budget / 4)',
                                     'portfolio_weighted_reservation':{
                                         'default_seconds':WEIGHTED_FALLBACK_SECONDS,
                                         'large_source_seconds':LARGE_WEIGHTED_FALLBACK_SECONDS,
                                         'large_source_min_bytes':LARGE_WEIGHTED_SOURCE_BYTES},
                                     'semantics':'per backend/stage; preprocessing may have separate limits; not aggregate proof wall time',
                                     'comparison':'matching allowed caps does not match actual backend schedules or consumed time'},
              'eco_strategy':args.eco_strategy,'policy':'fixed symbolic; no paid model invocation','metrics':{
                  'reverse':'strict full-output proof; expression shared cost is a proxy, not official scorer output',
                  'eco2021':'whole-patch CEC + independent published-formula patch cost; AIG nodes retained only as a proxy'},
              'sota_claim':False}
    (root/'manifest.json').write_text(json.dumps(manifest,indent=2))
    Investigation(root/'workspace')  # Initialize schema before parallel workers.
    rows=[]
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        pending=[pool.submit(run_case,root,suite,path,flow,budgets[suite],args.proof_timeout,args.eco_strategy) for suite,path,flow in tasks]
        for f in as_completed(pending):
            name,row=f.result();rows.append(row)
            (root/f'{name}.json').write_text(json.dumps(row,indent=2))
            print(name,row['status'],row['seconds'],row.get('reason') or '',flush=True)
    rows.sort(key=lambda x:(x['suite'],x['policy'],x['case']))
    summary={'manifest':manifest,'counts':{s:sum(r['status']==s for r in rows) for s in sorted({r['status'] for r in rows})},'rows':rows}
    (root/'summary.json').write_text(json.dumps(summary,indent=2))


if __name__=='__main__':main()
