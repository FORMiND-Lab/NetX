"""Read the installed reverse and full control-domain experiment receipts."""
import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path

from benchmarks.contest_rules import PROFILES
from benchmarks.installed_contest import grade_reverse
from benchmarks.installed_contest_audit import SGR_PREFIX
from benchmarks.public_artifacts import FRAMEWORK, ROOT

ARTIFACTS = Path(__file__).resolve().parent


def digest(contents):
    return sha256(contents).hexdigest()


def installed(plan):
    contents = gzip.decompress((ARTIFACTS/'guest.log.gz').read_bytes())
    lines = [SGR_PREFIX.sub(b'', line) for line in contents.splitlines()]
    def records(event):
        prefix = f'NETX_TEST26_{event} '.encode()
        return [json.loads(line[len(prefix):]) for line in lines if line.startswith(prefix)]

    baseline = json.loads((FRAMEWORK/'public-contest-results.json').read_bytes())
    published, = [row for row in baseline['ICCAD2022-A']['rows'] if row['case'] == 'test26']
    assert plan['case'] == 'test26'
    assert plan['seconds'] == PROFILES['reverse']['seconds']
    assert plan['source_sha256'] == published['original_netlist_sha256']
    assert plan['published_artifact_sha256'] == published['netx_rtl_sha256']
    assert plan['published_artifact_cost'] == published['netx_typed_source_cost']
    assert plan['runner_sha256'] == digest((ARTIFACTS/'guest_runner.py').read_bytes())
    assert records('PLAN') == [plan]
    assert [line for line in lines if line.startswith(b'NETX_VM_COMPLETE=')] == [b'NETX_VM_COMPLETE=0']
    rows = records('ROW')
    assert [row['arm'] for row in rows] == list(plan['implementations'])
    assert records('STARTED') == [
        {'arm': name, 'implementation_id': arm['implementation_id']}
        for name, arm in plan['implementations'].items()
    ]
    source = ROOT/'benchmarks/iccad22/testcase/test26/top_primitive.v'
    known = FRAMEWORK/'artifacts/iccad2022-a/test26.v'
    graded = {}
    for row in rows:
        checksum = digest(row['verilog'].encode())
        assert row['status'] == 'candidate' and row['process_exit'] == 0
        assert row['artifact_sha256'] == checksum == plan['published_artifact_sha256']
        assert row['source_sha256'] == plan['source_sha256'] == digest(source.read_bytes())
        assert 0 <= row['seconds'] <= plan['seconds']
        grade = grade_reverse(source, row['verilog'], known, plan['source_sha256'],
                              plan['published_artifact_sha256'], reprove=False)
        assert grade['status'] == 'proved' and grade['cost'] == plan['published_artifact_cost']
        graded[row['arm']] = {'seconds': row['seconds'], 'grade': grade,
                              'artifact_sha256': checksum, 'command_sha256': row['command_sha256']}
    return {'transcript_sha256': digest(contents), 'arms': graded}


def cofactors(plan):
    contents = gzip.decompress((ARTIFACTS/'cofactors.jsonl.gz').read_bytes())
    frozen = json.loads((ARTIFACTS/'cofactor-plan.json').read_bytes())
    assert digest(contents) == frozen['trace_sha256']
    for arm, observed in frozen['implementations'].items():
        assert observed['artifact_sha256'] == plan['published_artifact_sha256']
        assert observed['source_sha256'] == plan['source_sha256']
        assert observed['implementation_id'] == plan['implementations'][arm]['implementation_id']
        assert observed['controls'] == [{'name': 'in16', 'width': 9}]
    assert set(frozen['implementations']) == set(plan['implementations'])
    rows = [json.loads(line) for line in contents.splitlines()]
    assert [row['index'] for row in rows] == list(range(512))
    arms = ('control', 'direct')
    seconds = {arm: 0. for arm in arms}
    for row in rows:
        assert tuple(row['arm_order']) == (arms if row['index'] % 2 == 0 else arms[::-1])
        a, b = (row['arms'][name] for name in arms)
        for key in ('source_view_digest', 'variable_order', 'input_bits', 'compared_output_bits'):
            assert a[key] == b[key]
        for arm in arms:
            fact = row['arms'][arm]
            assert fact['status'] == 'proved' and fact['complete'] and 0 <= fact['seconds'] < 2.
            seconds[arm] += fact['seconds']
    return {'trace_sha256': digest(contents), 'control_word': 'in16', 'control_bits': 9,
            'proved_contexts_each': len(rows), 'seconds': seconds}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    plan_bytes = (ARTIFACTS/'plan.json').read_bytes()
    plan = json.loads(plan_bytes)
    report = {'plan_sha256': digest(plan_bytes), 'implementations': plan['implementations'],
              'original_source_sha256': plan['source_sha256'],
              'cofactors': cofactors(plan), 'installed_command': installed(plan)}
    text = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(text)
    print(text, end='')


if __name__ == '__main__':
    main()
