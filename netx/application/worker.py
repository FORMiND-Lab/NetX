"""One disposable provider process. Only the host commits its returned snapshot."""
from __future__ import annotations
import base64
import json
import sys
import tempfile
from pathlib import Path
from netx.domain.identity import canonical


def main():
    import os
    request_path, response_path = map(Path,sys.argv[1:3])
    request=json.loads(request_path.read_text())
    target, state = request['target'], request['state']
    if request.get('verify_cache_dir'):
        os.environ['NETX_VERIFY_CACHE_DIR'] = str(request['verify_cache_dir'])
    root=request_path.parent
    inputs=root/'inputs';inputs.mkdir()
    if request.get('target_dir'):
        src_dir = Path(request['target_dir'])
        for name in target.get('file_names', ()):
            os.symlink(src_dir / name, inputs / name)
    else:
        for name,text in target['files'].items(): (inputs/name).write_bytes(base64.b64decode(text))
    op,args=request['operation'],request['arguments']
    try:
        if request.get('internal_job') == 'eco-unit-cost-bound' and target['task']=='eco':
            from netx.eco.unit_bound import prove
            result = prove(inputs, args['budget_s'], request['worker_deadline_monotonic'])
        elif op == 'prove_eco_bound' and target['task'] == 'eco':
            from netx.eco.material_bound import prove
            # Leave time to collect a timed-out solver and return completed partitions.
            margin = .15 if args.get('solver', 'cegis') == 'cegis' else .5
            result = prove(inputs, request['worker_deadline_monotonic'] - margin, **args)
        elif request.get('internal_job') in ('eco-improvement-search','eco-incumbent-resub','eco-incumbent-component','eco-incumbent-sharing','eco-incumbent-material','eco-incumbent-relocate') and target['task']=='eco':
            from netx.eco.functional import Case2021
            if request['internal_job']=='eco-incumbent-resub':
                from netx.eco.incumbent_resubstitution import propose
                result=propose(Case2021(str(inputs)),request['selected_artifact']['patch_v'],**args)
            elif request['internal_job']=='eco-incumbent-sharing':
                from netx.eco.source_sharing import propose
                result=propose(Case2021(str(inputs)),request['selected_artifact']['patch_v'],**args)
            elif request['internal_job']=='eco-incumbent-material':
                from netx.eco.shared_material import propose_from_incumbent
                result=propose_from_incumbent(Case2021(str(inputs)),request['selected_artifact']['patch_v'],**args)
            elif request['internal_job']=='eco-incumbent-component':
                from netx.eco.incumbent_resynthesis import propose
                result=propose(Case2021(str(inputs)),request['selected_artifact']['patch_v'],**args)
            elif request['internal_job']=='eco-incumbent-relocate':
                from netx.eco.relocate_cut import propose
                result=propose(Case2021(str(inputs)),request['selected_artifact']['patch_v'],**args)
            else:
                from netx.eco.joint_resubstitution import search
                result=search(Case2021(str(inputs)),**args)
        elif op=='solve' and target['task']=='eco' and args.get('strategy')=='guided':
            from hashlib import sha256
            from netx.application.eco_portfolio import guided
            from netx.application.process import run

            def run_tactic(operation, arguments, seconds, candidate):
                with tempfile.TemporaryDirectory(prefix='eco-tactic-', dir=root) as phase:
                    stage = {} if candidate is None else {'artifact_candidate': candidate}
                    sub_req = {'target':target, 'state':stage, 'operation':operation, 'arguments':arguments}
                    if request.get('target_dir'):
                        sub_req['target_dir'] = request['target_dir']
                    if request.get('verify_cache_dir'):
                        sub_req['verify_cache_dir'] = request['verify_cache_dir']
                    if operation == '_eco_unit_cost_bound':
                        sub_req['internal_job'] = 'eco-unit-cost-bound'
                    return run(sub_req, phase, seconds, own_group=False)

            source_hashes = {name:sha256((inputs/name).read_bytes()).hexdigest() for name in ('g1.v','r2.v')}
            result = guided(run_tactic, source_hashes, budget_s=args.get('budget_s',60.),
                            deadline_monotonic=request['worker_deadline_monotonic'], certify_unit=True)
        elif op=='improve_patch' and target['task']=='eco':
            from netx.providers.patch_improvement import improve
            from netx.application.process import run
            def search_runner(settings,seconds):
                with tempfile.TemporaryDirectory(prefix='improve-search-',dir=root) as phase:
                    if settings.get('strategy')=='incumbent-local':
                        arguments={'pool_cap':min(64,settings['pool_cap']),'max_candidates':8,
                                   'max_sat_checks':min(128,settings['max_iterations']),
                                   'budget_s':settings['budget_s'],'family':settings['family'],
                                   'observability_dont_cares':settings['observability_dont_cares']}
                        job='eco-incumbent-resub';selected={'patch_v':settings['incumbent_patch_v']}
                    elif settings.get('strategy') in ('incumbent-sharing','incumbent-material'):
                        arguments={k:settings[k] for k in ('pool_cap','max_cost','max_iterations','budget_s')}
                        job='eco-'+settings['strategy'];selected={'patch_v':settings['incumbent_patch_v']}
                    elif settings.get('strategy')=='incumbent-component':
                        arguments={'pool_cap':min(64,settings['pool_cap']),'support_cap':settings['support_cap'],
                                   'max_groups':8,'max_iterations':settings['max_iterations'],'target_names':settings.get('component_target_names'),
                                   'budget_s':settings['budget_s'],'family':settings['family']}
                        job='eco-incumbent-component';selected={'patch_v':settings['incumbent_patch_v']}
                    elif settings.get('strategy')=='incumbent-relocate':
                        arguments={k:settings[k] for k in ('pool_cap','max_iterations','budget_s','family')}
                        arguments['max_drops']=min(3,settings['max_targets'])
                        job='eco-incumbent-relocate';selected={'patch_v':settings['incumbent_patch_v']}
                    else:
                        arguments={k:v for k,v in settings.items() if k!='strategy'}
                        job='eco-improvement-search';selected=None
                    return run({'target':target,'state':{},'operation':'_improvement_search',
                                'arguments':arguments,'internal_job':job,'selected_artifact':selected,
                                **({'target_dir':request['target_dir']} if request.get('target_dir') else {}),
                                **({'verify_cache_dir':request['verify_cache_dir']} if request.get('verify_cache_dir') else {})},
                               phase,seconds,own_group=False)
            options={k:v for k,v in args.items() if k not in ('evidence_id','artifact_sha256')}
            result=improve(inputs,request['selected_artifact'],search_runner,
                           deadline_monotonic=request['worker_deadline_monotonic'],**options)
        elif target['task']=='reverse':
            if op=='audit_cost':
                from netx.providers.rtl_cost import audit_source_cost
                result=audit_source_cost(inputs/target['primary'],args['verilog'])
            else:
                fast_result=None
                if (op=='check_artifact' and args.get('sim_only') is True
                        and not state.get('focus')
                        and not args.get('component_proofs')
                        and args.get('decomposition') is None
                        and args.get('strategy') is None
                        and args.get('decomposition_backend','expressions')=='expressions'):
                    from netx.providers.rtl_artifact import check_artifact_sim_only_cached
                    fast_result=check_artifact_sim_only_cached(
                        inputs/target['primary'],args['verilog'],
                        abc_timeout=args.get('abc_timeout',30.),
                        deadline_monotonic=request['worker_deadline_monotonic'],
                        skipped_formal_hints=bool(args.get('witnesses')))
                if fast_result is not None:
                    result=fast_result
                else:
                    from netx.providers.reverse import restore,snapshot,invoke
                    s=restore(inputs/target['primary'],target['seed'],state)
                    if op=='inspect_ir':
                        from netx.providers.mixed import inspect
                        result=inspect(s,target['target_digest'],**args)
                    elif op=='export_ir':
                        from netx.providers.mixed import inspect,compose
                        result={'ir':inspect(s,target['target_digest']),'verilog':compose(s)}
                    elif op=='verify_ir':
                        from netx.providers.mixed import verify
                        result=verify(s,**args)
                    elif op=='check_artifact':
                        from netx.providers.rtl_artifact import check_artifact
                        options={k:v for k,v in args.items() if k!='component_proofs'}
                        result=check_artifact(s,deadline_monotonic=request['worker_deadline_monotonic'],
                                              authorized_component_proofs=request.get('component_proofs',[]),**options)
                    elif op=='prove_component_chunk':
                        from netx.verify.component_chunks import prove
                        result=prove(s,deadline_monotonic=request['worker_deadline_monotonic'],**args)
                    elif op=='propose_shifted_hierarchy':
                        from netx.providers.recovery import propose_shifted_hierarchy
                        result=propose_shifted_hierarchy(s,deadline_monotonic=request['worker_deadline_monotonic'],**args)
                    elif op=='check_rewrite':
                        from netx.providers.rtl_artifact import check_rewrite
                        result=check_rewrite(s,request['selected_artifact'],args['verilog'],
                                             abc_timeout=args.get('abc_timeout',30.),
                                             deadline_monotonic=request['worker_deadline_monotonic'])
                    elif op=='pack_weighted_sum':
                        from netx.providers.rtl_artifact import pack_weighted_sum
                        options = {key: args[key] for key in ('module', 'signal', 'lanes', 'group_sizes', 'order_trials') if key in args}
                        result = pack_weighted_sum(s, request['selected_artifact'],
                                                   deadline_monotonic=request['worker_deadline_monotonic'], **options)
                    elif op=='finalize':
                        from netx.providers.recovery import finalize
                        result=finalize(s,**args)
                    elif op=='recover_idioms':
                        from netx.providers.idioms import recover_idioms
                        result=recover_idioms(s,deadline_monotonic=request['worker_deadline_monotonic'],**args)
                    elif op=='recover_arithmetic':
                        from netx.providers.arithmetic import recover_arithmetic
                        result=recover_arithmetic(s,deadline_monotonic=request['worker_deadline_monotonic'],**args)
                    elif op=='recover':
                        from netx.providers.recovery import recover
                        result=recover(s,deadline_monotonic=request['worker_deadline_monotonic'],**args)
                    else: result=invoke(s,op,args,check_proofs=request.get('check_proofs',[]))
                    state=snapshot(s)
        else:
            from netx.providers.eco import invoke
            result,state=invoke(target['task'],inputs,target['seed'],state,op,args)
        answer={'result':result,'state':state}
    except Exception as exc:
        answer={'error':type(exc).__name__,'reason':str(exc)[:2000]}
    response_path.write_text(canonical(answer))


if __name__=='__main__': main()
