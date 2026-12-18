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
    from netx.application.toolchain import ensure_tool_path
    ensure_tool_path()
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
        if target['task'] != 'reverse':
            raise ValueError(f"unsupported task: {target['task']!r}")
        if target.get('circuit_kind') == 'sequential':
            from netx.providers.sequential import dispatch_sequential_operation

            result = dispatch_sequential_operation(
                op,
                args,
                inputs_dir=inputs,
                target=target,
                verify_cache_dir=request.get('verify_cache_dir') or str(root / '_cache'),
                selected_artifact=request.get('selected_artifact'),
                deadline_monotonic=request.get('worker_deadline_monotonic'),
            )
            answer = {'result': result, 'state': state}
        elif op=='audit_cost':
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
                    result=check_rewrite(s,request['selected_artifact'],args.get('verilog'),
                                         abc_timeout=args.get('abc_timeout',30.),
                                         strategy=args.get('strategy'),
                                         proof_script=args.get('proof_script'),
                                         refactor_control=bool(args.get('refactor_control',False)),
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
        answer={'result':result,'state':state}
    except Exception as exc:
        answer={'error':type(exc).__name__,'reason':str(exc)[:2000]}
    response_path.write_text(canonical(answer))


if __name__=='__main__': main()
