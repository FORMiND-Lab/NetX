from __future__ import annotations
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
import psutil


def kill_tree(process,*,own_group=True):
    # Prefer a descendant walk (covers tools that create their own groups).
    # Sandboxed macOS can deny process enumeration or return EPERM from killpg
    # during zombie/process-group teardown races; fall back to direct kill().
    try:
        children=psutil.Process(process.pid).children(recursive=True)
    except (psutil.Error, PermissionError, OSError):
        children=[]
    for child in reversed(children):
        try: child.kill()
        except (psutil.Error, PermissionError, OSError): pass
    try:
        if own_group:os.killpg(process.pid,signal.SIGKILL)
        else:process.kill()
    except (ProcessLookupError, PermissionError, OSError):
        try: process.kill()
        except (ProcessLookupError, PermissionError, OSError): pass
    try:
        process.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        try: process.kill()
        except (ProcessLookupError, PermissionError, OSError): pass
        try: process.wait(timeout=2.0)
        except (subprocess.TimeoutExpired, OSError): pass


def run(request,directory,timeout,*,own_group=True,cancel_event=None):
    started=time.monotonic()
    directory=Path(directory)
    inp,out,log=directory/'request.json',directory/'response.json',directory/'worker.log'
    inp.write_text(json.dumps(dict(request,worker_deadline_monotonic=started+timeout)))
    env=dict(os.environ)
    source=Path(__file__).parents[2]
    env['PYTHONPATH']=str(source)+os.pathsep+env.get('PYTHONPATH','')
    # Keep backend temporary files inside the disposable call directory.
    env['TMPDIR']=str(directory)
    env['NETX_WORKER_GROUP']='1'
    env['PATH']=str(Path(sys.executable).parent)+os.pathsep+env.get('PATH','')
    def stop(p):
        if own_group:kill_tree(p)
        else:kill_tree(p,own_group=False)
    with log.open('wb') as stream:
        p=subprocess.Popen([sys.executable,'-m','netx.application.worker',str(inp),str(out)],
                           cwd=directory,env=env,stdin=subprocess.DEVNULL,stdout=stream,stderr=stream,start_new_session=own_group)
        while p.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                stop(p)
                return {'cancelled':True,'reason':'request cancelled by client; state not applied'}
            if time.monotonic()-started>=timeout:
                stop(p)
                return {'timeout':True,'reason':'wall-clock deadline exceeded; state not applied'}
            if log.stat().st_size>4*1024*1024:
                stop(p)
                return {'error':'OutputLimit','reason':'provider log limit exceeded; state not applied'}
            time.sleep(.02)
    stop(p)  # reap any provider descendants after normal completion too
    if not out.is_file():
        detail=log.read_bytes()[-2000:].decode(errors='replace')
        return {'error':'ProviderFailure','reason':f'provider exited {p.returncode} without a response; '+detail}
    size=out.stat().st_size
    if size>32*1024*1024:
        return {'error':'OutputLimit','reason':f'provider response is {size} bytes; limit is 33554432 bytes; state not applied'}
    try:return json.loads(out.read_text())
    except (ValueError,OSError) as exc:return {'error':'ProviderFailure','reason':str(exc)}
