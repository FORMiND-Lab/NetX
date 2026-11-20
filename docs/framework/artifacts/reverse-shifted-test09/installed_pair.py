from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from benchmarks.contest_rules import PROFILES
from benchmarks.installed_contest import execute, grade_reverse
from netx.application.toolchain import fingerprints

directory, lab, repo = map(Path, sys.argv[1:])
source = repo/'benchmarks/iccad22/testcase/test09/top_primitive.v'
reference = repo/'docs/framework/artifacts/iccad2022-a/test09.v'
source_sha = sha256(source.read_bytes()).hexdigest()
expected = sha256(reference.read_bytes()).hexdigest()
out = directory/'installed-pair'
out.mkdir()
summary = {'source_sha256':source_sha, 'expected_proved_rtl_sha256':expected,
           'cpu':sorted(os.sched_getaffinity(0)), 'toolchain':fingerprints(), 'rows':{}}
assert len(summary['cpu']) == 1
cap = PROFILES['reverse']['seconds']
for label, target, wheel_tree in [('canonical', directory/'installed', directory/'wheel'),
                                 ('before', lab/'after', lab/'wheel-after')]:
    work = out/label
    work.mkdir()
    named, candidate = work/'top_primitive.v', work/'candidate.v'
    named.write_bytes(source.read_bytes())
    wheel, = wheel_tree.glob('*.whl')
    command = target/'bin/netx-iccad22'
    result = execute(['env', f'PYTHONPATH={target}:{lab/"deps"}', str(command),
                      '-input', named.name, '-output', candidate.name], work, cap)
    assert result['exit_code'] == 0 and not result['timed_out'], result
    assert sha256(named.read_bytes()).hexdigest() == source_sha
    actual = candidate.read_bytes()
    artifact_sha = sha256(actual).hexdigest()
    assert artifact_sha == expected
    proof = grade_reverse(named, actual.decode(), reference, source_sha, expected, reprove=False)
    assert proof['status'] == 'proved' and proof['cost'] == 3 and proof['positional']
    result.update(artifact_sha256=artifact_sha, grade=proof,
                  wheel_sha256=sha256(wheel.read_bytes()).hexdigest())
    (work/'receipt.json').write_text(json.dumps(result,indent=2)+'\n')
    summary['rows'][label] = result
    print(label, round(result['command_seconds'],3), proof['cost'], artifact_sha, flush=True)
(out/'report.json').write_text(json.dumps(summary,indent=2)+'\n')
