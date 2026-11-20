"""Score reported PA-30 baselines on their published successful case subsets."""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
from pathlib import Path

from benchmarks.paper_targets import TABLE_II
from benchmarks.public_artifacts import FRAMEWORK


def compare(installed, published, literature):
    """Use the 100-point contest scale on each shared scored case."""
    comparison = installed.get('comparisons', {}).get('reverse', {})
    if (not installed.get('complete') or comparison.get('matched_proved_cases') != 30
            or installed['summary']['reverse']['independently_accepted'] != 30):
        raise ValueError('provide a complete independently graded PA-30 installed command audit')
    canonical = {case['case']: case for case in published['rows']}
    cases = {f'test{idx:02d}' for idx in range(1, 31)}
    rows = [case for case in installed['rows'] if case['suite'] == 'reverse']
    if (len(rows) != len(cases) or {case['case'] for case in rows} != cases
            or set(canonical) != cases):
        raise ValueError('expected the complete original PA-30 case set')
    raw = installed['plan']['cases']['reverse']
    netx = {}
    for row in rows:
        name = row['case']
        expected = {'top_primitive.v': canonical[name]['original_netlist_sha256']}
        grade = row['host_grade']
        cost = grade['cost']
        if (raw[name]['inputs'] != expected or grade['status'] != 'proved'
                or grade['positional'] is not True or not grade['reduction']['passes_reduction_threshold']
                or type(cost) is not int or cost <= 0):
            raise ValueError(f'invalid original-source result for {name}')
        netx[name] = cost

    reference_tables = {
        'hybrid_date': literature['hybrid_date']['costs'],
        'wolfex_default': {case: row[3] for case, row in TABLE_II.items() if row[3] is not None},
        'reported_contest_best': {case: row[1] for case, row in TABLE_II.items() if row[1] is not None},
    }
    result = {}
    for label, table in reference_tables.items():
        if not table or any(case not in cases or type(cost) is not int or cost <= 0
                            for case, cost in table.items()):
            raise ValueError(f'invalid published table for {label}')
        a = sum(Fraction(100 * min(netx[case], cost), netx[case]) for case, cost in table.items())
        b = sum(Fraction(100 * min(netx[case], cost), cost) for case, cost in table.items())
        result[label] = {
            'table_source': literature[label]['source'],
            'matched_reported_cases': len(table),
            'score': {'netx': str(a), 'reference': str(b)},
            'score_decimal': {'netx': float(a), 'reference': float(b)},
            'netx_lower_cost': sorted(case for case, cost in table.items() if netx[case] < cost),
            'netx_higher_cost': sorted(case for case, cost in table.items() if netx[case] > cost),
        }
    return {
        'scope': 'Per-case costs from published tables on available PA-30 cases, aligned by case name. NetX outputs use the independently graded installed command audit.',
        'revision': installed['plan']['revision'],
        'installed_guest_log_sha256': installed['guest_log_sha256'],
        'comparisons': result,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('installed_audit', type=Path)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    published = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())['ICCAD2022-A']
    literature = json.loads((FRAMEWORK / 'literature' / 'pa30-published-costs.json').read_bytes())
    report = compare(json.loads(args.installed_audit.read_bytes()), published, literature)
    text = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(text)
    print(text, end='')


if __name__ == '__main__':
    main()
