from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from benchmarks.contest_rules import PROFILES
from benchmarks.installed_contest import execute, grade_reverse
from netx.application.toolchain import fingerprints

d,env_lab,repo=map(Path,sys.argv[1:])
source=repo/'benchmarks/iccad22/testcase/test26/top_primitive.v'
reference=repo/'docs/framework/artifacts/iccad2022-a/test26.v'
reference_manifest=json.loads(reference.with_suffix('.proof.json').read_bytes())
sha=lambda path:sha256(path.read_bytes()).hexdigest()
target=sha(source)
expected=sha(reference)
assert expected==reference_manifest['artifact_sha256']
assert len(os.sched_getaffinity(0))==1
limit=PROFILES['reverse']['seconds']
out=d/'installed-pair'
out.mkdir()
plan={'revision':'32dfb014a9e65ea68d88831cae2c682604c10954',
      'source_sha256':target,'proved_rtl_sha256':expected,'cpu':sorted(os.sched_getaffinity(0)),
      'case_seconds':limit,'rows':{},'toolchain':fingerprints()}
for arm in ('after','before'):
    work=out/arm
    work.mkdir()
    named,candidate=work/'top_primitive.v',work/'candidate.v'
    named.write_bytes(source.read_bytes())
    exe=d/arm/'bin/netx-iccad22'
    wheel,=(d/f'wheel-{arm}').glob('*.whl')
    result=execute(['env',f'PYTHONPATH={d/arm}:{env_lab/"deps"}',str(exe),
                    '-input',named.name,'-output',candidate.name],work,limit)
    assert result['exit_code']==0 and not result['timed_out'],result
    assert sha(named)==target and sha(candidate)==expected
    grade=grade_reverse(named,candidate.read_text(),reference,target,expected,reprove=False)
    assert grade['status']=='proved' and grade['cost']==46 and grade['positional']
    result.update(artifact_sha256=sha(candidate),grade=grade,wheel_sha256=sha(wheel),
                  schedule_file_sha256=sha(d/arm/'netx/regress/shifted_hierarchy.py'))
    (work/'receipt.json').write_text(json.dumps(result,indent=2)+'\n')
    plan['rows'][arm]=result
    print(arm,result['command_seconds'],grade['status'],grade['cost'],flush=True)
(out/'report.json').write_text(json.dumps(plan,indent=2)+'\n')
