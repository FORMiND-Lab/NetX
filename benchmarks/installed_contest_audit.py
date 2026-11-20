"""Audit a single-vCPU run of the installed ICCAD contest commands."""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path
import re

from benchmarks.contest_rules import PROFILES
from benchmarks.installed_contest import grade_reverse
from benchmarks.public_artifacts import CONTEST, FRAMEWORK, ROOT, read_exact
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import verify


RUNNER = ROOT / 'benchmarks' / 'reproduction' / 'installed_iccad_guest.py'
PREFIX = b'NETX_CONTEST_ENTRY_'
SGR_PREFIX = re.compile(rb'^(?:\x1b\[[0-9;]*m)+')


def _events(contents):
    events = []
    terminal = None
    for record in contents.splitlines(keepends=True):
        if not record.endswith(b'\n'):
            continue
        # pip can leave the terminal styling reset at the start of the first guest event.
        line = SGR_PREFIX.sub(b'', record.rstrip(b'\r\n'))
        if line.startswith(b'NETX_VM_COMPLETE='):
            if terminal is not None:
                raise ValueError('duplicate guest terminal marker')
            terminal = line
        elif line.startswith(PREFIX):
            if terminal is not None:
                raise ValueError('contest event after guest terminal marker')
            kind, data = line[len(PREFIX):].split(b' ', 1)
            events.append((kind, json.loads(data)))
    return events, terminal


def _references(frozen):
    """Bind expected outputs to published source/RTL pairs in the repository."""
    manifest = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())
    references = {}
    for suite, contest in CONTEST.items():
        for row in manifest[contest]['rows']:
            case = row['case']
            if suite == 'reverse':
                if row['netx_proof'] != 'independently-proved-identical-source-artifact-pair':
                    raise ValueError(f'missing published proof for {suite}/{case}')
                hashes = {'top_primitive.v': row['original_netlist_sha256']}
                fingerprint = row['netx_rtl_sha256']
            else:
                hashes = row['source_sha256']
                fingerprint = row['netx_patch_sha256']
            artifact = FRAMEWORK / 'artifacts' / contest.lower() / f'{case}.v'
            references[suite, case] = (hashes, fingerprint, artifact)

    if 'test07_successor_manifest_sha256' in frozen:
        report = json.loads(read_exact(FRAMEWORK / 'reverse-low-slice-test07.json',
                                       frozen['test07_successor_manifest_sha256']))
        original, fingerprint, _ = references['reverse', 'test07']
        if (report['source_sha256'] != original['top_primitive.v']
                or report['before_artifact_sha256'] != fingerprint
                or report['source_proof_with_untrusted_witness']['status'] != 'proved'):
            raise ValueError('test07 successor lacks a proof on its original source')
        references['reverse', 'test07'] = (original, report['artifact_sha256'],
                                          FRAMEWORK / report['artifact'])
    return references


def _validate_plan(plan, frozen, references):
    validation = dict(input_alias_rejected=True, invalid_source_preserved_existing_output=True,
                      contest_wheel_install=True)
    if (any(plan.get(key) != value for key, value in frozen.items())
            or not plan['platform'].startswith('Linux-') or plan['cpu_affinity'] != [0]
            or plan['validation'] != validation or set(plan['executables']) != {'eco', 'netx-iccad22'}):
        raise ValueError('guest did not match the frozen installed-command platform or plan')
    read_exact(RUNNER, plan['runner_sha256'])
    order = [tuple(pair) for pair in plan['order']]
    expected = {suite: {} for suite in CONTEST}
    for (suite, case), (hashes, fingerprint, _) in references.items():
        expected[suite][case] = {'inputs': hashes, 'published_artifact_sha256': fingerprint}
    if plan['cases'] != expected or len(order) != len(references) or set(order) != references.keys():
        raise ValueError('the plan must cover every published original source and reference hash once')
    return order


def _corpus(suite, case):
    base = 'iccad22/testcase' if suite == 'reverse' else 'iccad21'
    return ROOT / 'benchmarks' / base / case


def _grade(row, reference):
    hashes, expected, artifact = reference
    suite, case = row['suite'], row['case']
    seconds = row['seconds']
    if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f'invalid command time for {suite}/{case}')
    if row['published_artifact_sha256'] != expected:
        raise ValueError(f'wrong reference artifact for {suite}/{case}')
    if row['status'] == 'failed':
        return {'status': 'failed'}
    if row['exit_code'] != 0 or row['timed_out'] is not False or seconds > PROFILES[suite]['seconds']:
        raise ValueError(f'admitted command outside its deadline for {suite}/{case}')

    corpus = _corpus(suite, case)
    for name, fingerprint in hashes.items():
        read_exact(corpus / name, fingerprint)
    actual = row['artifact_sha256']
    data = row.get('candidate_v')
    if data is None and suite == 'reverse' and actual == expected:
        data = read_exact(artifact, expected)
    if not isinstance(data, str) or sha256(data.encode()).hexdigest() != actual:
        raise ValueError(f'command artifact bytes do not match the row for {suite}/{case}')
    if suite == 'reverse':
        admitted = 'published_proved_bytes' if actual == expected else 'new_candidate_needs_independent_proof'
        if row['status'] != admitted or row['positional'] is not True:
            raise ValueError(f'inconsistent RTL admission for {case}')
        grade = grade_reverse(corpus / 'top_primitive.v', data, artifact,
                              hashes['top_primitive.v'], expected, reprove=False)
        if (not grade['positional'] or not grade['reduction']['passes_reduction_threshold']
                or grade['reduction'] != row['reduction'] or grade['cost'] != row['cost']):
            raise ValueError(f'RTL score or interface mismatch for {case}')
        return grade

    scope = {name: hashes[name] for name in ('g1.v', 'r2.v')}
    proof = row['raw_proof']
    if (row['status'] != 'independently_proved' or row['cost'] != eco_patch_cost(data)['cost']
            or proof['status'] != 'proved' or proof['source_sha256'] != scope
            or proof['artifact_sha256'] != actual):
        raise ValueError(f'ECO score or guest proof scope mismatch for {case}')
    replay = verify(corpus / 'g1.v', corpus / 'r2.v', data, 120.)
    if replay['status'] == 'proved' and (replay['source_sha256'] != scope or replay['artifact_sha256'] != actual):
        raise ValueError(f'fresh ECO proof scope mismatch for {case}')
    return {'status': replay['status'], 'cost': row['cost'], 'proof': replay}


def audit(contents, frozen):
    events, terminal = _events(contents)
    if not events or events[0][0] != b'PLAN':
        raise ValueError('no installed-command preflight in the guest log')
    plan = events[0][1]
    references = _references(frozen)
    order = _validate_plan(plan, frozen, references)
    rows = []
    open_case = None
    summary = None
    for kind, item in events[1:]:
        if kind == b'SUMMARY' and len(rows) == len(order) and summary is None:
            summary = item
            continue
        if kind in (b'STARTED', b'ROW') and len(rows) < len(order):
            case = item['suite'], item['case']
            if kind == b'STARTED' and open_case is None and case == order[len(rows)]:
                open_case = case
                continue
            if kind == b'ROW' and case == open_case:
                rows.append(item)
                open_case = None
                continue
        raise ValueError('unexpected, duplicated, or reordered installed-command event')
    complete = terminal == b'NETX_VM_COMPLETE=0' and summary is not None
    if terminal is not None and not complete:
        raise ValueError(f'guest stopped without the complete contest results ({terminal!r})')
    if complete and set(summary) != set(CONTEST):
        raise ValueError('guest summary does not cover both contests')
    totals = {}
    for suite in CONTEST:
        finished = [row for row in rows if row['suite'] == suite]
        states = Counter(row['status'] for row in finished)
        if complete and summary[suite] != states:
            raise ValueError(f'guest summary differs from the emitted {suite} rows')
        proved = []
        if complete:
            for row in finished:
                key = suite, row['case']
                row['host_grade'] = _grade(row, references[key])
                if row['host_grade']['status'] == 'proved':
                    proved.append(row)
        totals[suite] = {'planned': len(plan['cases'][suite]), 'finished': len(finished),
                         'guest_status_counts': dict(states), 'independently_accepted': len(proved),
                         'proved_cost': sum(row['host_grade']['cost'] for row in proved),
                         'command_wall_seconds': sum(row['seconds'] for row in finished)}
    return {'schema': 'netx.installed-contest-readback.v1', 'complete': complete, 'plan': plan,
            'guest_log_sha256': sha256(contents).hexdigest(), 'summary': totals, 'rows': rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--log', type=Path, required=True)
    parser.add_argument('--plan', type=Path, required=True)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    report = audit(args.log.read_bytes(), json.loads(args.plan.read_bytes()))
    print(json.dumps({'complete': report['complete'], 'summary': report['summary']}, indent=2))
    if args.out and report['complete']:
        args.out.write_text(json.dumps(report, indent=2) + '\n')
    return int(report['complete'] and any(row['planned'] != row['independently_accepted']
                                          for row in report['summary'].values()))


if __name__ == '__main__':
    raise SystemExit(main())
