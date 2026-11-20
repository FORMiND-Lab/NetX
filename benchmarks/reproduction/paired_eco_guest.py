"""Run two fixed-function ECO solvers serially against aligned public inputs."""
from collections import Counter
from hashlib import file_digest
import json
import os
from pathlib import Path
import platform
import signal
import subprocess
import sys
import time

from benchmarks.contest_rules import PROFILES
from netx.application.toolchain import fingerprints
from netx.domain.identity import implementation_id
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import _primitive_keywords, verify

RAW = Path('/netx-checkout/benchmarks/iccad21')
REFERENCE = Path('/check/functionaleco')
ENGINE = REFERENCE / 'eco/build/eco'
ABC = '/usr/bin/yosys-abc'
RUNNER = Path(__file__).resolve()
WORK = Path('/case-tests')
SOLVER_SECONDS = PROFILES['eco2021']['seconds']
CHECK_SECONDS = 120


def sha(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def emit(label, payload):
    print(label + ' ' + json.dumps(payload, sort_keys=True), flush=True)


def execute(command, cwd, env, seconds, log):
    started = time.monotonic()
    with log.open('wb') as stream:
        task = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            task.wait(timeout=seconds)
            timed_out = False
        except subprocess.TimeoutExpired:
            os.killpg(task.pid, signal.SIGKILL)
            task.wait()
            timed_out = True
    return {'exit_code': task.returncode, 'timed_out': timed_out,
            'seconds': round(time.monotonic() - started, 6), 'log_sha256': sha(log)}


def run_netx(case, directory):
    from benchmarks.framework import run_case

    _, row = run_case(directory, 'eco2021', RAW / case, 'symbolic', SOLVER_SECONDS,
                      eco_strategy='guided')
    payload = row.get('result', {})
    patch = payload.get('patch_v')
    if patch:
        (directory / 'patch.v').write_text(patch)
    evidence = {key: row.get(key) for key in ('status', 'seconds', 'reason', 'target_digest', 'evidence_id')}
    evidence.update(cost=row.get('patch_cost_audit', {}).get('cost'),
                    raw_proof=payload.get('artifact_application', {}).get('raw_source'))
    (directory / 'netx-result.json').write_text(json.dumps(evidence))


def grade(case, aligned, directory, env):
    patch = directory / 'patch.v'
    if not patch.exists():
        return {'status': 'missing'}
    source = RAW / case
    text = patch.read_text()
    proof = verify(source / 'g1.v', source / 'r2.v', text, CHECK_SECONDS)
    checker_log = directory / 'external-check.log'
    external = execute([sys.executable, str(REFERENCE / 'evaluator/evaluate.py'),
                        str(aligned / 'g1.v'), str(aligned / 'r2.v'), str(patch),
                        '--abc=' + ABC], directory, env, CHECK_SECONDS, checker_log)
    cost_error = None
    try:
        cost = eco_patch_cost(text)['cost']
    except (ValueError, IndexError) as error:
        cost = None
        cost_error = str(error)
    external['tail'] = checker_log.read_text(errors='replace')[-1200:]
    external['passed'] = (external['exit_code'] == 0 and not external['timed_out']
                          and any(line.startswith(f'PASS cost={cost}')
                                  and line[len(f'PASS cost={cost}'):][:1] in ('', ' ', '\t')
                                  for line in external['tail'].splitlines()))
    status = proof['status']
    if status == 'proved' and not external['passed']:
        status = 'disagreement'
    return {'status':status, 'cost':cost, 'cost_error':cost_error, 'patch_sha256':sha(patch),
            'patch_v':text, 'raw_proof':proof, 'external_evaluator':external}


def main():
    identity = json.loads(Path('/check/paired-eco-identity.json').read_text())
    affinity = sorted(os.sched_getaffinity(0))
    assert sys.platform == 'linux' and len(affinity) == 1 and SOLVER_SECONDS == 3600
    assert implementation_id() == identity['netx_implementation']
    assert sha(RUNNER) == identity['driver_sha256']
    cases = [f'test{index:02d}' for index in range(1, 15)]
    aligned_paths = {case: REFERENCE / 'testcase' / ('hidden cases' if index >= 9 else '') / case
                     for index, case in enumerate(cases, 1)}
    inputs = {}
    for case in cases:
        source, aligned = RAW / case, aligned_paths[case]
        inputs[case] = {'raw': {name:sha(source / name) for name in ('g1.v', 'r1.v', 'r2.v')},
                        'reference': {}, 'keyword_normalizations': {}}
        assert inputs[case]['raw'] == identity['raw_inputs'][case]
        for name in ('g1.v', 'r2.v'):
            text, kinds = _primitive_keywords((source / name).read_bytes().decode())
            assert text.encode() == (aligned / name).read_bytes(), (case, name)
            inputs[case]['reference'][name] = sha(aligned / name)
            inputs[case]['keyword_normalizations'][name] = kinds
    env = {key:value for key,value in os.environ.items() if not key.startswith('ECO_')}
    env.update(ECO_SERIAL='1', ECO_ABC=ABC)
    tools = fingerprints()
    for name, executable in {'reference_engine':ENGINE, 'reference_evaluator':REFERENCE / 'evaluator/evaluate.py',
                             'cadical_library':REFERENCE / 'tools/cadical/build/libcadical.a',
                             'gcc':Path('/usr/bin/g++-14'), 'abc':Path(ABC)}.items():
        tools[name + '_sha256'] = sha(executable)
    plan = dict(identity, case_inputs=inputs, official_per_case_cap_seconds=SOLVER_SECONDS,
                proof_cap_seconds_per_checker=CHECK_SECONDS, guest=platform.platform(),
                tools=tools, cpu_affinity=affinity, netx_strategy='guided',
                functionaleco_serial=True, model_calls=0,
                case_order=cases, order_policy='NetX first on odd cases, FunctionalECO first on even cases',
                timing_scope='Cold solver subprocess wall time, including solver-native certification. '
                             'Grading of both outputs follows each timed pair and is recorded independently.')
    emit('NETX_MATCHED_ECO_PLAN', plan)
    results = []
    for idx, case in enumerate(cases, 1):
        order = ('netx', 'functionaleco') if idx % 2 else ('functionaleco', 'netx')
        pair = {}
        for arm in order:
            directory = WORK / case / arm
            directory.mkdir(parents=True)
            temporary = directory / 'tmp'
            temporary.mkdir()
            command_env = dict(env, TMPDIR=str(temporary))
            aligned = aligned_paths[case]
            if arm == 'netx':
                command = [sys.executable, str(RUNNER), '--netx', case, str(directory)]
            else:
                command = [str(ENGINE), str(aligned / 'g1.v'), str(aligned / 'r2.v'), str(directory / 'patch.v')]
            emit('NETX_MATCHED_ECO_STARTED', {'case':case, 'arm':arm})
            pair[arm] = execute(command, directory, command_env, SOLVER_SECONDS, directory / 'solver.log')
            solver_log = directory / 'solver.log'
            with solver_log.open('rb') as stream:
                stream.seek(max(0, solver_log.stat().st_size - 1800))
                pair[arm]['solver_log_tail'] = stream.read().decode(errors='replace')
            if (directory / 'netx-result.json').exists():
                pair[arm]['solver_receipt'] = json.loads((directory / 'netx-result.json').read_text())
        for arm in order:
            directory = WORK / case / arm
            result = pair[arm]
            result['grade'] = grade(case, aligned_paths[case], directory, env)
            result['accepted'] = (result['exit_code'] == 0 and not result['timed_out']
                                  and result['grade']['status'] == 'proved')
            if result['accepted']:
                proof = result['grade']['raw_proof']
                assert proof['artifact_sha256'] == result['grade']['patch_sha256']
                assert proof['source_sha256'] == {name:inputs[case]['raw'][name] for name in ('g1.v', 'r2.v')}
            emit('NETX_MATCHED_ECO_ROW', dict(case=case, arm=arm, **result))
        results.append(pair)
    summary = {}
    for arm in ('netx', 'functionaleco'):
        rows = [pair[arm] for pair in results]
        accepted = [row for row in rows if row['accepted']]
        summary[arm] = {'proved':len(accepted), 'planned':len(cases),
                        'wall_seconds':sum(row['seconds'] for row in rows),
                        'accepted_patch_cost':sum(row['grade']['cost'] for row in accepted),
                        'grade_counts':dict(Counter(row['grade']['status'] for row in rows))}
    emit('NETX_MATCHED_ECO_SUMMARY', summary)


if __name__ == '__main__':
    if len(sys.argv) == 4 and sys.argv[1] == '--netx':
        run_netx(sys.argv[2], Path(sys.argv[3]))
    else:
        main()
