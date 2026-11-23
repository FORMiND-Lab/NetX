from __future__ import annotations
from dataclasses import asdict
from pathlib import Path


def invoke(task, directory, seed, state, operation, arguments):
    if task == 'eco-weighted':
        from netx.eco.session import EcoSession
        from netx.eco import joint_cli as api
        from netx.eco.functional import emit_patch, emit_full
        s = EcoSession(str(directory/'F.v'), str(directory/'G.v'), seed=seed)
        allowed = {'overview','candidates','feasible','validate','greedy_support','min_support','probe_synthesizable','synthesize'}
        if operation == 'solve':
            options = dict(arguments)
            strategy = options.pop('strategy', 'sequential')
            budget = float(options.get('budget_s', 60))
            result = None
            if strategy in ('sequential', 'best'):
                from netx.eco.sequential import search
                share = budget if strategy == 'sequential' else budget / 2
                result = search(s, budget_s=share, seed=seed)
                result['strategy'] = 'sequential'
            if strategy == 'joint' or (strategy == 'best') or (result is not None and result.get('cec') != 'equiv'):
                support = api.min_support(s, budget_s=budget / 3)
                if not support.get('ok'):
                    support = api.greedy_support(s, budget_s=budget / 3)
                joint = api.synthesize(s, support['support'], budget / 3) if support.get('ok') else support
                joint['strategy'] = 'joint'
                if result is None or result.get('cec') != 'equiv' or (
                        joint.get('cec') == 'equiv' and joint['resource_cost'] < result['resource_cost']):
                    result = joint
        elif operation == 'rectify_sequential':
            from netx.eco.sequential import rectify
            result = rectify(s, **arguments)
        elif operation in allowed:
            result = getattr(api, operation)(s, **arguments)
        else:
            raise ValueError('unsupported ECO operation')
        patches = result.pop('_patches', None)
        if patches and result.get('cec') == 'equiv':
            # The same patches that passed joint CEC are serialized; no re-synthesis.
            from netx.eco.patchgen import _patch_module
            text = emit_full(s._patched_netlist_multi(patches))
            # The patches alone define the solution; keep evidence within the response limit.
            if len(text) <= 4_000_000:
                result['patched_verilog'] = text
            else:
                result['patched_verilog_omitted'] = {'bytes': len(text), 'reason': 'recompose from patches'}
            result['patches'] = {k: asdict(v) for k,v in patches.items()}
            # The same repair as one gate-level patch module plus the unchanged
            # implementation with a single instance of it (see netx.eco.patch_module).
            from netx.eco.patch_module import emit, minimized, prune_inputs, splice
            module, instance = emit(result['patches'], [t for t in s.targets if t in patches])
            # Same ports and function with fewer gates, proved module-to-module.
            module, result['patch_minimization'] = minimized(module)
            module, instance, unread = prune_inputs(module, instance)
            if unread:
                # Inputs the smaller module no longer reads are no longer support.
                result['patch_minimization']['unread_inputs'] = unread
                result['support'] = [n for n in result.get('support', []) if n not in set(unread)]
                result['resource_cost'] = sum(s.w(n) for n in result['support'])
            result['patch_v'] = module
            import hashlib
            result['patch_v_sha256'] = hashlib.sha256(module.encode()).hexdigest()
            result['implementation_with_patch'] = splice((directory/'F.v').read_text(), instance)
            state = {'solution': result}
        return result, state
    from netx.eco import cli21 as api
    from netx.eco.session import Patch
    from netx.eco.functional import Case2021, multi_solve_case, frontier_copy_solve
    st = api._St(str(directory))
    st.bits = state.get('bits')
    st.joint_targets = state.get('joint_targets',[])
    st.artifact_candidate = state.get('artifact_candidate')
    st.patches = {int(k): {**v, 'patch': Patch(**v['patch'])} for k,v in state.get('patches',{}).items()}
    if operation == 'solve':
        case = Case2021(str(directory))
        options = dict(arguments); strategy = options.pop('strategy','bitwise')
        if strategy == 'frontier':
            result = frontier_copy_solve(case)
        elif strategy == 'bitwise':
            result = multi_solve_case(case, **options)
            if result.get('cec') != 'equiv':
                result = frontier_copy_solve(case)
        else:
            raise ValueError('strategy must be bitwise or frontier')
        if result.get('cec') != 'equiv':
            result['status'] = 'unknown'
    else:
        result = api._OPS[operation](st, **arguments)
        if result.get('patch_v') and Path(result['patch_v']).is_file():
            result['patch_v'] = Path(result['patch_v']).read_text()
    if result.get('cec')=='equiv' and result.get('patch_v') and 'module top_eco' in result['patch_v']:
        from netx.providers.patch_export import optimize
        from netx.domain.patch_cost import eco_patch_cost
        original=result['patch_v']
        result['patch_v'],result['artifact_optimization']=optimize(original)
        if result['patch_v']!=original:result['patch_before_optimization']=original
        from netx.providers.contextual_patch import optimize as optimize_context
        result['patch_v'],result['contextual_optimization']=optimize_context(Case2021(str(directory)),result['patch_v'])
        from netx.providers.patch_inputs import optimize as optimize_inputs
        result['patch_v'],result['input_optimization']=optimize_inputs(Case2021(str(directory)),result['patch_v'])
        try:result['patch_cost_audit']=eco_patch_cost(result['patch_v'])
        except ValueError as exc:result['patch_cost_audit']={'status':'unsupported','reason':str(exc)}
    if result.get('cec')=='equiv' and result.get('patch_v') and 'module top_eco' in result['patch_v']:
        from netx.providers.eco_proof import prove
        proof=prove(Case2021(str(directory)),result['patch_v'],arguments.get('abc_timeout',30.0))
        result['artifact_application']=proof
        if proof['status']!='proved':
            result['status']=proof['status']
            result['cec']='cex' if proof['status']=='refuted' else 'presumed'
    saved = {'bits': st.bits, 'joint_targets':st.joint_targets, 'artifact_candidate':st.artifact_candidate, 'patches': {str(k): {**v, 'patch': asdict(v['patch'])} for k,v in st.patches.items()}}
    if result.get('cec') == 'equiv':
        # Full exports and proof diagnostics already live in the immutable
        # evidence record. Do not duplicate multi-megabyte Verilog and gate
        # audits in every subsequent session snapshot and worker response.
        import hashlib
        artifact=result.get('patch_v','')
        saved['solution'] = {'cec':'equiv','artifact_sha256':hashlib.sha256(artifact.encode()).hexdigest(),
                             'cost':result.get('patch_cost_audit',{}).get('cost'),
                             'n_targets':result.get('n_targets')}
    elif 'solution' in state:
        saved['solution'] = state['solution']
    return result, saved
