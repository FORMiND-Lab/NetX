"""Pair the public NetX ECO workflow across two frozen implementations."""
from hashlib import file_digest
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

CHECK = Path('/check')
ROOT = Path('/netx-checkout')
WORK = Path('/case-tests')
IDENTITY = json.loads((CHECK / 'eco-cut-cones-native-plan.json').read_bytes())


def digest(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def emit(event, row):
    print('NETX_CONES_' + event + ' ' + json.dumps(row), flush=True)


def child(arm, case):
    from benchmarks.contest_rules import PROFILES
    from benchmarks.framework import run_case
    from netx.application.toolchain import fingerprints
    from netx.domain.identity import implementation_id
    from netx.domain.patch_cost import eco_patch_cost
    from netx.verify.source_patch import verify
    import netx

    root = CHECK / 'eco-cones-arms' / arm
    assert root in Path(netx.__file__).resolve().parents
    assert implementation_id() == IDENTITY['implementations'][arm]['implementation_id']
    assert digest(root / 'netx/eco/shared_material.py') == IDENTITY['implementations'][arm]['kernel_sha256']
    assert PROFILES['eco2021']['seconds'] == IDENTITY['case_seconds']
    path = ROOT / 'benchmarks/iccad21' / case
    inputs = IDENTITY['inputs'][case]
    assert {name:digest(path / name) for name in inputs} == inputs
    with TemporaryDirectory(prefix=f'cones-{arm}-{case}-', dir=WORK) as where:
        _, row = run_case(Path(where), 'eco2021', path, 'symbolic', IDENTITY['case_seconds'],
                          eco_strategy='guided')
    result = row.get('result') or {}
    patch = result.get('patch_v')
    seconds = row.get('seconds')
    raw_hashes = {name:inputs[name] for name in ('g1.v','r2.v')}
    proof = verify(path / 'g1.v', path / 'r2.v', patch, 120.) if isinstance(patch, str) else {}
    patch_sha = proof.get('artifact_sha256')
    raw = result.get('artifact_application', {}).get('raw_source', {})
    accepted = (row['status'] == 'proved' and proof.get('status') == 'proved'
                and raw.get('source_sha256') == proof.get('source_sha256') == raw_hashes
                and raw.get('artifact_sha256') == patch_sha and 0 <= seconds <= IDENTITY['case_seconds'])
    cost = eco_patch_cost(patch)['cost'] if accepted else None
    if accepted:
        assert row['patch_cost_audit']['cost'] == cost
    return {'arm':arm,'case':case,'proved':accepted,'status':row['status'],'reason':row.get('reason'),
            'seconds':seconds,'cost':cost,'patch_sha256':patch_sha,'artifacts':result.get('selected_tactic'),
            'first_verified_seconds':result.get('first_verified_seconds'),
            'tactic_attempts':result.get('tactic_attempts'), 'patch_v':patch, 'raw_proof':proof,
            'toolchain':fingerprints()}


def main():
    assert os.uname().sysname == 'Linux'
    assert sorted(os.sched_getaffinity(0)) == [0]
    assert digest(Path(__file__)) == IDENTITY['runner_sha256']
    assert digest(ROOT/'benchmarks/framework.py') == IDENTITY['framework_sha256']
    if len(sys.argv) == 3:
        print(json.dumps(child(*sys.argv[1:])))
        return
    emit('PLAN', {**IDENTITY, 'cpu_affinity':sorted(os.sched_getaffinity(0)), 'kernel':os.uname().release})
    rows = []
    for case, order in IDENTITY['order']:
        for arm in order:
            emit('STARTED', {'arm':arm,'case':case})
            root = CHECK / 'eco-cones-arms' / arm
            env = {**os.environ, 'PYTHONPATH':os.pathsep.join((str(root),str(ROOT),str(CHECK/'python-packages')))}
            began = monotonic()
            try:
                proc = subprocess.run([sys.executable, __file__, arm, case], env=env, cwd=WORK,
                                      text=True, capture_output=True, timeout=IDENTITY['case_seconds']+130.)
            except subprocess.TimeoutExpired:
                row = {'arm':arm,'case':case,'proved':False,'status':'timeout',
                       'seconds':monotonic()-began,'cost':None}
            else:
                if proc.returncode == 0:
                    row = json.loads(proc.stdout)
                    assert row['case']==case and row['arm']==arm
                else:
                    row = {'arm':arm,'case':case,'proved':False,'status':'child_failed',
                           'seconds':monotonic()-began,'cost':None,'reason':proc.stderr[-1600:]}
            rows.append(row)
            emit('ROW', row)
    summary = {}
    for arm in IDENTITY['implementations']:
        measurements = [r for r in rows if r['arm']==arm]
        summary[arm] = {'planned':len(measurements),'proved':sum(r['proved'] for r in measurements),
                        'cost':sum(r['cost'] for r in measurements if r['proved']),
                        'seconds':sum(r['seconds'] for r in measurements)}
    emit('SUMMARY', summary)


if __name__ == '__main__':
    main()
