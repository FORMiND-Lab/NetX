"""Exercise the actual installed ICCAD commands on the original contests."""
from collections import Counter
from hashlib import file_digest
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from benchmarks.contest_rules import PROFILES
from benchmarks.public_artifacts import port_contract
from exp.rtl_cost import gate_reduction, source_cost
from netx.application.toolchain import fingerprints
from netx.domain.identity import implementation_id
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import _primitive_keywords, verify

CHECK = Path('/check')
INSTALL = CHECK / 'submission-install'
WORK = Path('/case-tests')
PLAN = json.loads((CHECK / 'contest-entry-native-plan.json').read_bytes())


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def emit(event, data):
    print('NETX_CONTEST_ENTRY_' + event + ' ' + json.dumps(data), flush=True)


def execute(command, timeout, cwd):
    started = monotonic()
    child = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, start_new_session=True)
    try:
        output, _ = child.communicate(timeout=timeout)
        timed_out = False
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        output, _ = child.communicate()
        timed_out = True
    return {'exit_code':child.returncode, 'seconds':monotonic()-started,
            'timed_out':timed_out, 'output':output.decode(errors='replace')[-2400:]}


def run_case(suite, case, expected):
    with TemporaryDirectory(prefix='netx-entry-', dir=WORK) as where:
        root = Path(where)
        files = {}
        for name, checksum in expected['inputs'].items():
            content = CHECK / 'contest-entry-inputs' / suite / case / name
            assert sha(content) == checksum
            files[name] = root / name
            files[name].write_bytes(content.read_bytes())
        output = root / 'candidate.v'
        solver = INSTALL / 'bin' / ('eco' if suite == 'eco2021' else 'netx-iccad22')
        if suite == 'reverse':
            original = files['top_primitive.v']
            if case == 'test01':
                original.with_suffix('.words').write_text('untrusted invalid sidecar for entry-point isolation check\n')
            argv = [str(solver), '-input', str(original), '-output', str(output)]
        else:
            argv = [str(solver), *(str(files[name]) for name in ('r1.v', 'r2.v', 'g1.v')), str(output)]
        result = execute(argv, PROFILES[suite]['seconds'], root)
        result.update(suite=suite, case=case, published_artifact_sha256=expected['published_artifact_sha256'],
                      artifact_sha256=sha(output) if output.is_file() else None, status='failed')
        assert all(sha(files[name]) == checksum for name, checksum in expected['inputs'].items())
        if result['exit_code'] != 0 or result['timed_out'] or not output.is_file():
            return result

        text = output.read_text()
        if suite == 'reverse':
            normal, _ = _primitive_keywords(original.read_text())
            orig = source_cost(normal)
            rtl = source_cost(text)
            reduction = gate_reduction(rtl['cost'], orig)
            result.update(cost=rtl['cost'], reduction=reduction,
                          positional=orig['top']==rtl['top'] and
                          port_contract(normal, top=orig['top'])==port_contract(text, top=orig['top']))
            if result['positional'] and reduction['passes_reduction_threshold']:
                result['status'] = ('published_proved_bytes' if result['artifact_sha256']==expected['published_artifact_sha256']
                                    else 'new_candidate_needs_independent_proof')
            if result['status'] == 'new_candidate_needs_independent_proof' or case in ('test01','test26'):
                result['candidate_v'] = text
        else:
            proof = verify(files['g1.v'], files['r2.v'], text, 120.)
            expected_scope = {name:expected['inputs'][name] for name in ('g1.v', 'r2.v')}
            result.update(cost=eco_patch_cost(text)['cost'], raw_proof=proof, candidate_v=text)
            if (proof['status']=='proved' and proof['source_sha256']==expected_scope
                    and proof['artifact_sha256']==result['artifact_sha256']):
                result['status'] = 'independently_proved'
        return result


def preflight():
    contest_checkout = Path('/netx-checkout').resolve()
    assert sys.platform == 'linux' and len(os.sched_getaffinity(0)) == 1
    import netx
    import benchmarks.contest_submission as submission

    assert INSTALL in Path(netx.__file__).resolve().parents
    assert INSTALL in Path(submission.__file__).resolve().parents
    assert contest_checkout not in Path(submission.__file__).resolve().parents
    assert sha(Path(__file__)) == PLAN['runner_sha256']
    assert sha(CHECK / PLAN['wheel_filename']) == PLAN['wheel_sha256']
    assert sha(Path(submission.__file__)) == PLAN['adapter_sha256']
    assert implementation_id() == PLAN['netx_implementation']
    with TemporaryDirectory(prefix='netx-entry-negative-', dir=WORK) as where:
        root = Path(where)
        inp = root/'bad.v'
        out = root/'saved.v'
        inp.write_bytes(b'deliberately invalid structural Verilog\n')
        out.write_bytes(b'preexisting output retained\n')
        command = [str(INSTALL/'bin/netx-iccad22'), '-input', str(inp), '-output']
        first = execute([*command, str(inp)], 15., root)
        second = execute([*command, str(out)], 30., root)
        assert first['exit_code'] != 0 and not first['timed_out'] and 'different from every input' in first['output']
        assert second['exit_code'] != 0 and not second['timed_out']
        assert inp.read_bytes() == b'deliberately invalid structural Verilog\n'
        assert out.read_bytes() == b'preexisting output retained\n'
        assert not list(root.glob('.netx-output-*'))
    return {'input_alias_rejected':True, 'invalid_source_preserved_existing_output':True,
            'contest_wheel_install':True}


def main():
    session = dict(PLAN, validation=preflight(), toolchain=fingerprints(),
                   platform=platform.platform(), cpu_affinity=sorted(os.sched_getaffinity(0)),
                   executables={name:sha(INSTALL/'bin'/name) for name in ('netx-iccad22','eco')})
    emit('PLAN', session)
    statuses = Counter()
    for suite, case in PLAN['order']:
        emit('STARTED', {'suite':suite, 'case':case})
        row = run_case(suite,case,PLAN['cases'][suite][case])
        statuses[suite,row['status']] += 1
        emit('ROW',row)
    emit('SUMMARY', {suite:{status:count for (group,status),count in statuses.items() if group==suite}
                     for suite in ('reverse','eco2021')})


if __name__ == '__main__':
    main()
