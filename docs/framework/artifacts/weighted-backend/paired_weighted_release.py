"""Same-core original-only invocation of both installed PA-30 commands."""

from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from benchmarks.contest_rules import PROFILES
from benchmarks.installed_contest import execute, grade_reverse
from netx.application.toolchain import fingerprints


trial, reference_release, previous_repo = map(Path, sys.argv[1:4])
cases = {'test22': ('candidate', 'baseline'), 'test24': ('baseline', 'candidate')}
case = sys.argv[4]
out = trial / case
cpu = sorted(os.sched_getaffinity(0))
assert len(cpu) == 1
corpus = previous_repo / 'benchmarks' / 'iccad22' / 'testcase'
framework = previous_repo / 'docs/framework'
published = json.loads((framework / 'installed-9f7f70c-results.json').read_bytes())
expected = next(row for row in published['reverse']['cases'] if row['case'] == case)
source = (corpus / case / 'top_primitive.v').read_bytes()
assert sha256(source).hexdigest() == expected['source_sha256']
reference_artifact = framework / expected['proved_artifact']
assert sha256(reference_artifact.read_bytes()).hexdigest() == expected['artifact_sha256']
limit = PROFILES['reverse']['seconds']


def dump(path, value):
    staged = path.with_suffix('.tmp')
    staged.write_text(json.dumps(value, indent=2) + '\n')
    staged.replace(path)


result = {'case': case, 'cpu': cpu, 'case_seconds': limit, 'toolchain': fingerprints(),
          'baseline_revision': published['release']['revision'], 'expected': expected, 'rows': {}}
for arm in cases[case]:
    work = out / arm
    work.mkdir()
    installed = trial / 'after' if arm == 'candidate' else reference_release / 'after'
    wheel_folder = trial / 'wheel' if arm == 'candidate' else reference_release / 'wheel-after'
    wheel, = wheel_folder.glob('*.whl')
    inp, submission = work / 'input.v', work / 'output.v'
    inp.write_bytes(source)
    command = ['env', f'PYTHONPATH={installed}:{reference_release / "deps"}',
               str(installed / 'bin/netx-iccad22'), '-input', inp.name, '-output', submission.name]
    row = execute(command, work, limit)
    assert sha256(inp.read_bytes()).hexdigest() == expected['source_sha256']
    row['wheel_sha256'] = sha256(wheel.read_bytes()).hexdigest()
    if row['exit_code'] == 0 and not row['timed_out'] and submission.is_file():
        row['artifact_sha256'] = sha256(submission.read_bytes()).hexdigest()
        row['grade'] = grade_reverse(inp, submission.read_text(), reference_artifact,
                                     expected['source_sha256'], expected['artifact_sha256'], reprove=False)
    result['rows'][arm] = row
    dump(work / 'receipt.json', row)
    print(json.dumps({'arm': arm, 'seconds': row['command_seconds'], 'grade': row.get('grade'),
                      'output_sha256': row.get('artifact_sha256')}), flush=True)
dump(out / 'pair.json', result)
for row in result['rows'].values():
    assert row.get('artifact_sha256') == expected['artifact_sha256']
    grade = row['grade']
    assert grade['status'] == 'proved' and grade['cost'] == expected['cost'] and grade['positional']
