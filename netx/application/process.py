from __future__ import annotations
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
import psutil
from netx.verify.resource_guard import (
    check_memory_guard,
    check_storage_guard,
    make_child_preexec,
)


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
    mem_err = check_memory_guard()
    if mem_err:
        return {'error':'MemoryGuard','reason':f'{mem_err}; state not applied'}
    disk_err = check_storage_guard(directory)
    if disk_err:
        return {'error':'StorageGuard','reason':f'{disk_err}; state not applied'}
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
    preexec = make_child_preexec(oom_score_adj=500) if sys.platform == 'linux' else None
    with log.open('wb') as stream:
        p=subprocess.Popen([sys.executable,'-m','netx.application.worker',str(inp),str(out)],
                           cwd=directory,env=env,stdin=subprocess.DEVNULL,stdout=stream,stderr=stream,
                           start_new_session=own_group,preexec_fn=preexec)
        last_guard_check = started
        while p.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                stop(p)
                return {'cancelled':True,'reason':'request cancelled by client; state not applied'}
            now = time.monotonic()
            if now-started>=timeout:
                stop(p)
                return {'timeout':True,'reason':'wall-clock deadline exceeded; state not applied'}
            if log.stat().st_size>4*1024*1024:
                stop(p)
                return {'error':'OutputLimit','reason':'provider log limit exceeded; state not applied'}
            if now - last_guard_check >= 0.5:
                last_guard_check = now
                mem_err = check_memory_guard(p.pid)
                if mem_err:
                    stop(p)
                    return {'error':'MemoryGuard','reason':f'{mem_err}; state not applied'}
                disk_err = check_storage_guard(directory, call_dir=directory)
                if disk_err:
                    stop(p)
                    return {'error':'StorageGuard','reason':f'{disk_err}; state not applied'}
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
