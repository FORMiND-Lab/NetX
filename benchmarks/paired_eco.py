"""Re-score and independently prove the published paired ICCAD2021-A run."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import ExitStack
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
from zipfile import ZipFile

from benchmarks.contest_rules import PROFILES
from benchmarks.public_artifacts import FRAMEWORK, ROOT, read_exact
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import _primitive_keywords, verify


MANIFEST = FRAMEWORK / 'eco-paired-native-results.json'
RUNNER = ROOT / 'benchmarks' / 'reproduction' / 'paired_eco_guest.py'
ARMS = 'netx', 'functionaleco'
CASES = tuple(f'test{index:02d}' for index in range(1, 15))

CORPUS = ROOT / 'benchmarks' / 'iccad21'


def organizer_sources():
    provenance = json.loads((CORPUS / 'public_provenance.json').read_bytes())
    filenames = [*(f'test{i:02d}.zip' for i in range(1, 9)), 'hidden cases.zip']
    with ExitStack() as resources:
        archives = []
        for filename, spec in zip(filenames, provenance['archives'], strict=True):
            data = (CORPUS / filename).read_bytes()
            if sha256(data).hexdigest() != spec['sha256']:
                raise ValueError(f'organizer archive checksum mismatch for {filename}')
            archives.append(resources.enter_context(ZipFile(BytesIO(data))))

        cases = {}
        for row in provenance['cases']:
            hashes = {}
            for name, entry in row['files'].items():
                original = archives[entry['archive_index']].read(entry['official_member'])
                checksum = sha256(original).hexdigest()
                if checksum != entry['sha256']:
                    raise ValueError(f'organizer archive member checksum mismatch for {row["case"]}/{name}')
                hashes[name] = checksum
            cases[row['case']] = hashes
    return cases


def audit(manifest, *, score_only=False):
    """Check the published timings, patch costs and proofs against their inputs."""
    plan = manifest['plan']
    if (manifest['schema'] != 'netx.eco-paired-native-results.v1'
            or plan['case_order'] != list(CASES)
            or plan['official_per_case_cap_seconds'] != PROFILES['eco2021']['seconds']
            or not plan['functionaleco_serial'] or plan['model_calls'] != 0
            or len(plan['cpu_affinity']) != 1):
        raise ValueError('paired run does not match the ICCAD2021-A profile')
    read_exact(RUNNER, plan['driver_sha256'])

    expected = [(case, arm) for index, case in enumerate(CASES, 1)
                for arm in (ARMS if index % 2 else ARMS[::-1])]
    rows = manifest['rows']
    if [(row['case'], row['arm']) for row in rows] != expected:
        raise ValueError('missing, duplicated, or reordered solver rows')

    organizer = organizer_sources()
    sources = {}
    for case in CASES:
        inputs = plan['case_inputs'][case]
        source = CORPUS / case
        sources[case] = source
        if (set(inputs['raw']) != {'g1.v', 'r1.v', 'r2.v'}
                or set(inputs['reference']) != {'g1.v', 'r2.v'}
                or inputs['raw'] != plan['raw_inputs'][case] or inputs['raw'] != organizer[case]):
            raise ValueError(f'incomplete source identity for {case}')
        for name, checksum in inputs['raw'].items():
            original = read_exact(source / name, checksum)
            if name in inputs['reference']:
                aligned, kinds = _primitive_keywords(original)
                if (sha256(aligned.encode()).hexdigest() != inputs['reference'][name]
                        or kinds != inputs['keyword_normalizations'][name]):
                    raise ValueError(f'{case}/{name} no longer matches the reference input')

    costs = {}
    checks = []
    for row in rows:
        case, arm = row['case'], row['arm']
        inputs = plan['case_inputs'][case]
        source = sources[case]
        duration = row['seconds']
        if not math.isfinite(duration) or duration < 0:
            raise ValueError(f'invalid recorded duration for {case}/{arm}')
        grade = row['grade']
        accepted = row['exit_code'] == 0 and not row['timed_out'] and grade['status'] == 'proved'
        if row['accepted'] != accepted:
            raise ValueError(f'inconsistent acceptance for {case}/{arm}')
        if not accepted:
            continue

        text = grade['patch_v']
        patch_hash = sha256(text.encode()).hexdigest()
        source_hashes = {name: inputs['raw'][name] for name in ('g1.v', 'r2.v')}
        if grade['patch_sha256'] != patch_hash or duration > PROFILES['eco2021']['seconds']:
            raise ValueError(f'invalid patch identity or duration for {case}/{arm}')
        cost = eco_patch_cost(text)['cost']
        recorded = grade['raw_proof']
        external = grade['external_evaluator']
        if (grade['cost'] != cost or recorded['status'] != 'proved'
                or recorded['artifact_sha256'] != patch_hash or recorded['source_sha256'] != source_hashes
                or not external['passed'] or external['exit_code'] != 0 or external['timed_out']
                or f'PASS cost={cost}' not in external['tail'].splitlines()):
            raise ValueError(f'invalid recorded proof or cost for {case}/{arm}')
        costs[case, arm] = cost
        check = {'case': case, 'arm': arm, 'cost': cost, 'status': 'score-checked'}
        if not score_only:
            proof = verify(source / 'g1.v', source / 'r2.v', text, 120.)
            if proof['artifact_sha256'] != patch_hash or proof.get('source_sha256') != source_hashes:
                raise ValueError(f'fresh proof scope differs for {case}/{arm}')
            check.update(status=proof['status'], proof_seconds=proof['seconds'], reason=proof.get('reason'))
        checks.append(check)

    summary = {}
    for arm in ARMS:
        arm_rows = [row for row in rows if row['arm'] == arm]
        accepted_costs = [cost for (_, key), cost in costs.items() if key == arm]
        summary[arm] = {'proved': len(accepted_costs), 'planned': len(CASES),
                        'wall_seconds': sum(row['seconds'] for row in arm_rows),
                        'accepted_patch_cost': sum(accepted_costs),
                        'grade_counts': dict(Counter(row['grade']['status'] for row in arm_rows))}
    pairs = Counter()
    for case in CASES:
        left, right = (costs.get((case, arm)) for arm in ARMS)
        if left is not None and right is not None:
            result = 'netx_lower' if left < right else 'equal' if left == right else 'functionaleco_lower'
            pairs[result] += 1
    summary['paired_quality'] = {**pairs, 'eligible_pairs': sum(pairs.values())}
    if summary != manifest['summary']:
        raise ValueError('published aggregate differs from the audited rows')
    return {'summary': summary, 'checks': checks}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', type=Path, default=MANIFEST)
    parser.add_argument('--score-only', action='store_true',
                        help='check hashes, recorded proofs and scores without running fresh proofs')
    args = parser.parse_args()
    result = audit(json.loads(args.manifest.read_bytes()), score_only=args.score_only)
    print(json.dumps(result, indent=2))
    expected = 'score-checked' if args.score_only else 'proved'
    return 0 if len(result['checks']) == 2 * len(CASES) and all(
        row['status'] == expected for row in result['checks']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
