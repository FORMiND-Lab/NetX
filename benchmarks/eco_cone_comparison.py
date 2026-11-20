"""Audit paired single-vCPU ICCAD2021 A ECO experiments."""
from __future__ import annotations

import argparse
import gzip
from hashlib import sha256
import json
import math
from pathlib import Path

from benchmarks.contest_rules import PROFILES
from benchmarks.paired_eco import CASES, organizer_sources
from benchmarks.public_artifacts import ROOT, read_exact
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import verify


ARMS = ('control', 'treatment')
SCHEMAS = {'netx.eco.cones-paired.v1', 'netx.eco.word-rewire-paired.v1'}
RUNNER = ROOT / 'benchmarks' / 'reproduction' / 'eco_cut_cones_guest.py'


def _events(contents):
    observations = []
    terminal = []
    runtime = []
    for record in contents.splitlines(keepends=True):
        if not record.endswith(b'\n'):
            continue
        line = record.rstrip(b'\r\n')
        if line.startswith(b'NETX_VM_COMPLETE='):
            if line == b'NETX_VM_COMPLETE=0' and (not observations or observations[-1][0] != b'SUMMARY'):
                raise ValueError('guest reported success before its paired summary')
            terminal.append(line)
        elif line.startswith(b'NETX_REBUILT_DEPS '):
            runtime.append(json.loads(line.split(b' ', 1)[1]))
        elif line.startswith(b'NETX_CONES_'):
            if terminal:
                raise ValueError('paired experiment emitted events after the guest completion marker')
            marker, payload = line.split(b' ', 1)
            observations.append((marker.removeprefix(b'NETX_CONES_'), json.loads(payload)))
    return observations, terminal, runtime


def _schedule(plan, frozen, organizer):
    if (plan['schema'] not in SCHEMAS or plan['cpu_affinity'] != [0]
            or plan['case_seconds'] != PROFILES['eco2021']['seconds']
            or set(plan['implementations']) != set(ARMS)
            or plan['inputs'] != organizer
            or {k: plan.get(k) for k in frozen} != frozen):
        raise ValueError('paired experiment does not match its frozen ICCAD2021-A plan')
    cases = [case for case, _ in plan['order']]
    if (sorted(cases) != list(CASES)
            or any(tuple(arms) != (ARMS if i % 2 == 0 else ARMS[::-1])
                   for i, (_, arms) in enumerate(plan['order']))):
        raise ValueError('paired schedule must cover every original case and alternate arm order')
    return [(case, arm) for case, arms in plan['order'] for arm in arms]


def audit(contents, frozen, *, runner=RUNNER, corpus=ROOT / 'benchmarks' / 'iccad21', score_only=False):
    observations, terminal, runtime = _events(contents)
    if not observations or observations[0][0] != b'PLAN' or len(runtime) > 1:
        raise ValueError('missing or inconsistent paired experiment preflight')
    plan = observations[0][1]
    schedule = _schedule(plan, frozen, organizer_sources())
    read_exact(runner, plan['runner_sha256'])
    for case, files in plan['inputs'].items():
        for name, checksum in files.items():
            read_exact(corpus / case / name, checksum)

    rows = []
    summary = None
    pending = None
    for kind, row in observations[1:]:
        if kind == b'STARTED' and pending is None and len(rows) < len(schedule):
            pending = row['case'], row['arm']
            if pending == schedule[len(rows)]:
                continue
        elif kind == b'ROW' and pending == (row['case'], row['arm']):
            rows.append(row)
            pending = None
            continue
        elif kind == b'SUMMARY' and len(rows) == len(schedule) and summary is None:
            summary = row
            continue
        raise ValueError('unexpected, duplicated, or reordered paired experiment event')
    complete = len(rows) == len(schedule) and summary is not None and terminal == [b'NETX_VM_COMPLETE=0']
    if terminal and not complete:
        raise ValueError(f'paired experiment terminated without a complete result: {terminal}')

    accepted = {}
    toolchain = None
    for row in rows:
        case, arm = row['case'], row['arm']
        duration = row['seconds']
        if type(duration) not in (float, int) or not math.isfinite(duration) or duration < 0:
            raise ValueError(f'invalid duration for {case}/{arm}')
        if row['proved'] is False:
            continue
        if row['proved'] is not True or row['status'] != 'proved' or duration > plan['case_seconds']:
            raise ValueError(f'inconsistent proof admission for {case}/{arm}')
        if toolchain is None:
            toolchain = row['toolchain']
        if row['toolchain'] != toolchain:
            raise ValueError(f'toolchain changed during the paired run for {case}/{arm}')
        hashes = {name:plan['inputs'][case][name] for name in ('g1.v','r2.v')}
        candidate = row['patch_v']
        patch_hash = sha256(candidate.encode()).hexdigest()
        proof = row['raw_proof']
        if (patch_hash != row['patch_sha256'] or patch_hash != proof['artifact_sha256']
                or row['cost'] != eco_patch_cost(candidate)['cost'] or proof['status'] != 'proved'
                or proof['source_sha256'] != hashes):
            raise ValueError(f'invalid patch identity, cost, or proof scope for {case}/{arm}')
        if complete and not score_only:
            source = corpus / case
            replay = verify(source / 'g1.v', source / 'r2.v', candidate, 120.)
            if (replay['status'] != 'proved' or replay['artifact_sha256'] != patch_hash
                    or replay['source_sha256'] != hashes):
                raise ValueError(f'fresh original-source proof failed for {case}/{arm}')
            row['independent_host_raw_proof'] = replay
        accepted[case, arm] = row

    totals = {}
    for arm in ARMS:
        all_rows = [row for row in rows if row['arm'] == arm]
        proved = [row for row in all_rows if (row['case'], arm) in accepted]
        totals[arm] = {'planned':len(CASES), 'finished':len(all_rows), 'proved':len(proved),
                       'cost':sum(row['cost'] for row in proved),
                       'seconds':sum(row['seconds'] for row in all_rows)}
    if complete and summary != {arm:{k:v for k,v in row.items() if k != 'finished'} for arm,row in totals.items()}:
        raise ValueError('guest summary does not match the audited rows')
    pairs = []
    for case, _ in plan['order']:
        left, right = (accepted.get((case, arm)) for arm in ARMS)
        if left is not None and right is not None:
            pairs.append({'case':case, 'cost_delta':right['cost']-left['cost'],
                          'seconds_delta':right['seconds']-left['seconds'],
                          'identical_patch':right['patch_sha256']==left['patch_sha256']})
    return {'complete':complete, 'host_proofs_replayed':complete and not score_only,
            'plan':plan, 'toolchain':toolchain,
            'runtime':runtime[0] if runtime else None, 'guest_log_sha256':sha256(contents).hexdigest(),
            'summary':totals, 'comparisons':pairs, 'rows':rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', type=Path, required=True, help='raw or gzip-compressed guest log')
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--runner', type=Path, default=RUNNER, help='frozen guest runner source')
    parser.add_argument('--score-only', action='store_true', help='skip fresh proofs on a complete run')
    args = parser.parse_args()
    contents = args.log.read_bytes()
    if args.log.suffix == '.gz':
        contents = gzip.decompress(contents)
    report = audit(contents, json.loads(args.plan.read_bytes()), runner=args.runner, score_only=args.score_only)
    if args.out and report['complete']:
        args.out.write_text(json.dumps(report,indent=2)+'\n')
    print(json.dumps({k:report[k] for k in ('complete','summary','comparisons')},indent=2))
    return 1 if report['complete'] and any(row['proved'] != len(CASES) for row in report['summary'].values()) else 0


if __name__ == '__main__':
    raise SystemExit(main())
