"""One disposable provider process. Only the host commits its returned snapshot."""
from __future__ import annotations
import base64
import json
import sys
import tempfile
from pathlib import Path
from netx.domain.identity import canonical


def main():
    request_path, response_path = map(Path,sys.argv[1:3])
    request=json.loads(request_path.read_text())
    target, state = request['target'], request['state']
    root=request_path.parent
    inputs=root/'inputs';inputs.mkdir()
    for name,text in target['files'].items(): (inputs/name).write_bytes(base64.b64decode(text))
    op,args=request['operation'],request['arguments']
    try:
        if target['task']=='reverse':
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
                result=check_artifact(s,**args)
            elif op=='finalize':
                from netx.providers.recovery import finalize
                result=finalize(s,**args)
            elif op=='recover':
                from netx.providers.recovery import recover
                result=recover(s,**args)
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
