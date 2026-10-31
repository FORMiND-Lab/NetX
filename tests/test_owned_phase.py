import json
import os
from pathlib import Path
import subprocess
import sys
import time
import psutil
import pytest
from netx.application import process


@pytest.mark.parametrize('own_group',[True,False])
def test_owned_phase_deadline_kills_root_even_without_process_enumeration(tmp_path,monkeypatch,own_group):
    # The non-group child is the pure SAT search worker. It must never detach
    # from its outer worker, or its local stop could accidentally kill a parent.
    real=subprocess.Popen;spawned=[]
    def launch(command,**options):
        p=real([sys.executable,'-c','import time;time.sleep(60)'],**options);spawned.append((p,options['start_new_session']));return p
    monkeypatch.setattr(process.subprocess,'Popen',launch)
    monkeypatch.setattr(process.psutil.Process,'children',lambda *a,**k:(_ for _ in ()).throw(PermissionError()))
    answer=process.run({'state':{}},tmp_path,.15,own_group=own_group)
    assert answer['timeout'] and spawned[0][0].poll() is not None and spawned[0][1]==own_group
    request=json.loads((tmp_path/'request.json').read_text());assert request['worker_deadline_monotonic']>0
