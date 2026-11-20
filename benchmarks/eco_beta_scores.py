"""Compare independently proved ECO patches to the archived organizer Beta table."""
from __future__ import annotations

import argparse
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

from benchmarks.public_artifacts import FRAMEWORK, ROOT, audit_case


def compare(archive, release):
    """Check current input bytes and prove each patch in the historical crosswalk."""
    if archive['schema'] != 'netx.eco.iccad2021-beta.v1':
        raise ValueError('unsupported organizer Beta table')
    ranked = archive['rank_one_patch_sizes']
    if len(ranked) != 10 or any(type(cost) is not int or cost < 1 for cost in ranked):
        raise ValueError('the Beta table must contain ten positive costs')
    crosswalk = archive['cases']
    if [item['beta_test'] for item in crosswalk] != list(range(1, 6)):
        raise ValueError('the documented Beta crosswalk must cover cases 1 through 5')

    published = {row['case']: row for row in release['rows']}
    rows = []
    netx_score = Fraction()
    beta_score = Fraction()
    for matched in crosswalk:
        number = matched['beta_test']
        case = matched['case']
        if case != f'test{number:02d}':
            raise ValueError(f'{case} does not match the documented Beta number')
        row = published[case]
        package = ROOT / 'benchmarks' / 'iccad21' / f'{case}.zip'
        if sha256(package.read_bytes()).hexdigest() != matched['zip_sha256']:
            raise ValueError(f'{case} ZIP hash differs from the crosswalk')
        with ZipFile(package) as bundle:
            for filename in ('g1.v', 'r1.v', 'r2.v'):
                if sha256(bundle.read(f'{case}/{filename}')).hexdigest() != row['source_sha256'][filename]:
                    raise ValueError(f'{case}/{filename} ZIP hash differs from the proof manifest')
        proof = audit_case(('eco2021', row, False))
        if proof['status'] != 'proved':
            raise ValueError(f'{case} independent proof failed: {proof}')
        proof.pop('audit_seconds')
        cost = proof['cost']
        beta = ranked[number - 1]
        smaller = min(cost, beta)
        netx_score += Fraction(smaller, cost)
        beta_score += Fraction(smaller, beta)
        rows.append({'beta_test': number, 'beta_rank_one_cost': beta, 'netx': proof})

    return {
        'scope': 'Beta comparison under the documented public version crosswalk',
        'crosswalk_basis': archive['case_crosswalk_basis'],
        'beta_table_sha256': archive['score_table_sha256'],
        'problem_specification_sha256': archive['problem_specification']['sha256'],
        'netx_solver_revision': release['netx_solver_revision'],
        'compared': len(rows),
        'lower_netx_cost': sum(row['netx']['cost'] < row['beta_rank_one_cost'] for row in rows),
        'equal_cost': sum(row['netx']['cost'] == row['beta_rank_one_cost'] for row in rows),
        'cost_sum': {
            'netx': sum(row['netx']['cost'] for row in rows),
            'beta_rank_one': sum(row['beta_rank_one_cost'] for row in rows),
        },
        'paired_normalized_score': {'netx': str(netx_score), 'beta_rank_one': str(beta_score)},
        'beta_table_rows_without_crosswalk': list(range(len(crosswalk) + 1, len(ranked) + 1)),
        'cases': rows,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='also write the fresh proof and comparison to this path')
    args = parser.parse_args()
    archive = json.loads((FRAMEWORK / 'literature/iccad2021-a-beta.json').read_bytes())
    release = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())['ICCAD2021-A']
    report = json.dumps(compare(archive, release), indent=2) + '\n'
    if args.out:
        args.out.write_text(report)
    print(report, end='')


if __name__ == '__main__':
    main()
