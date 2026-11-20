from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic

CHECK = Path('/check')
plan = json.loads((CHECK/'test26-plan.json').read_bytes())
assert sorted(os.sched_getaffinity(0)) == [0]
assert sha256(Path(__file__).read_bytes()).hexdigest() == plan['runner_sha256']

print('NETX_TEST26_PLAN ' + json.dumps(plan), flush=True)
for arm, frozen in plan['implementations'].items():
    directory = Path('/case-tests')/arm
    directory.mkdir()
    source = directory/'top_primitive.v'
    source.write_bytes((CHECK/'case-top_primitive.v').read_bytes())
    assert sha256(source.read_bytes()).hexdigest() == plan['source_sha256']
    package = CHECK/'installed'/arm
    executable = package/'bin/netx-iccad22'
    stage = dict(os.environ, PYTHONPATH=os.pathsep.join((str(package),str(CHECK/'python-packages'))))
    verify = 'from netx.domain.identity import implementation_id; print(implementation_id())'
    live = subprocess.check_output([sys.executable, '-c', verify], cwd=directory, env=stage, text=True).strip()
    assert live == frozen['implementation_id']
    print('NETX_TEST26_STARTED '+json.dumps({'arm':arm,'implementation_id':live}),flush=True)
    began = monotonic()
    try:
        child = subprocess.run([str(executable), '-input', source.name, '-output', 'answer.v'],
                               cwd=directory, env=stage, capture_output=True, timeout=plan['seconds'])
    except subprocess.TimeoutExpired:
        print('NETX_TEST26_ROW '+json.dumps({'arm':arm,'seconds':monotonic()-began,'status':'timeout'}),flush=True)
        continue
    elapsed = monotonic()-began
    candidate = directory/'answer.v'
    mark = sha256(source.read_bytes()).hexdigest()
    row = {'arm':arm,'seconds':elapsed,'source_sha256':mark,
           'command_sha256':sha256(executable.read_bytes()).hexdigest(),
           'status':'candidate' if child.returncode == 0 and candidate.is_file() else 'failed',
           'process_exit':child.returncode}
    if row['status'] == 'candidate':
        data = candidate.read_bytes()
        row.update(artifact_sha256=sha256(data).hexdigest(), verilog=data.decode())
    else:
        row['diagnostic_tail'] = (child.stdout+child.stderr).decode(errors='replace')[-1800:]
    print('NETX_TEST26_ROW '+json.dumps(row),flush=True)
