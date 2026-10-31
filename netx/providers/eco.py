from __future__ import annotations
from dataclasses import asdict
from pathlib import Path


def invoke(task, directory, seed, state, operation, arguments):
    if task == 'eco2017':
        from netx.eco.session import EcoSession
        from netx.eco import joint_cli as api
        from netx.eco.iccad21 import emit_patch, emit_full
        s = EcoSession(str(directory/'F.v'), str(directory/'G.v'), seed=seed)
        allowed = {'overview','candidates','feasible','validate','greedy_support','min_support','probe_synthesizable','synthesize'}
        if operation == 'solve':
            support = api.min_support(s, **arguments)
            if not support.get('ok'):
                support = api.greedy_support(s, **arguments)
            result = api.synthesize(s, support['support'], arguments.get('budget_s',60)) if support.get('ok') else support
        elif operation in allowed:
            result = getattr(api, operation)(s, **arguments)
        else:
            raise ValueError('unsupported ECO operation')
        patches = result.pop('_patches', None)
        if patches and result.get('cec') == 'equiv':
            # The same patches that passed joint CEC are serialized; no re-synthesis.
            from netx.eco.patchgen import _patch_module
            result['patched_verilog'] = emit_full(s._patched_netlist_multi(patches))
            result['patches'] = {k: asdict(v) for k,v in patches.items()}
            state = {'solution': result}
        return result, state
    from netx.eco import cli21 as api
    from netx.eco.session import Patch
    from netx.eco.iccad21 import Case2021, multi_solve_case, frontier_copy_solve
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
        from netx.eco.patch_artifact import verify
        try:
            proof=verify(Case2021(str(directory)),result['patch_v'],arguments.get('abc_timeout',30.0))
            if proof['status']=='proved':
                from netx.verify.source_patch import verify as verify_source
                raw=verify_source(directory/'g1.v',directory/'r2.v',result['patch_v'],arguments.get('abc_timeout',30.0))
                proof=dict(proof,status=raw['status'],raw_source=raw,
                           method='parsed-graph CEC + independent raw-source Yosys CEC')
        except Exception as exc:
            proof={'status':'unknown','reason':f'{type(exc).__name__}: {exc}'}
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
