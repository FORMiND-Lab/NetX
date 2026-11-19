"""Compare reported ICCAD2021 ECO scores under every possible case alignment."""
from fractions import Fraction
from functools import cache
import json
from pathlib import Path


def worst_alignment(netx, reference):
    """Minimize the normalized score difference over all one-to-one alignments."""
    count = len(netx)
    if (not 1 <= count <= 14 or len(reference) != count
            or any(type(cost) is not int or cost <= 0 for cost in (*netx, *reference))):
        raise ValueError('matching positive cost tables of at most 14 cases are required')
    deltas = [
        [Fraction(min(x, y), x) - Fraction(min(x, y), y) for y in reference]
        for x in netx
    ]

    @cache
    def best(used):
        case = used.bit_count()
        if case == count:
            return Fraction(0), ()
        choices = []
        for column in range(count):
            bit = 1 << column
            if not used & bit:
                difference, suffix = best(used | bit)
                choices.append((deltas[case][column] + difference, (column, *suffix)))
        return min(choices)

    margin, permutation = best(0)
    return margin, permutation


def compare(netx, reference):
    margin, permutation = worst_alignment(netx, reference)
    pairs = [(cost, reference[j]) for cost, j in zip(netx, permutation)]
    score_netx = sum(Fraction(min(x, y), x) for x, y in pairs)
    score_reference = sum(Fraction(min(x, y), y) for x, y in pairs)
    assert margin == score_netx - score_reference
    return {
        'netx_cost_sum': sum(netx),
        'reference_cost_sum': sum(reference),
        'minimum_score_margin': str(margin),
        'minimum_score_margin_decimal': float(margin),
        'scores_at_minimum_margin': {'netx': float(score_netx), 'reference': float(score_reference)},
        'reference_table_rows_at_minimum_margin': [j + 1 for j in permutation],
    }


def main():
    framework = Path(__file__).resolve().parents[1] / 'docs/framework'
    published = json.loads((framework / 'public-contest-results.json').read_bytes())['ICCAD2021-A']
    literature = json.loads((framework / 'literature/ntu2024-eco.json').read_bytes())
    rows = sorted(published['rows'], key=lambda row: row['case'])
    cases = literature['case_order']
    if (published['proved_cases_each'] != len(cases)
            or [row['case'] for row in rows] != [f'test{i:02d}' for i in cases]):
        raise ValueError('complete public case inventory required')
    netx = [row['netx_cost'] for row in rows]
    contest = literature['contest_per_case_best_as_reported']
    thesis = list(literature['thesis_cost'])
    for case, cost in literature['runeco_overrides'].items():
        index = cases.index(int(case))
        thesis[index] = min(thesis[index], cost)
    combined = [min(a, b) for a, b in zip(contest, thesis, strict=True)]
    print(json.dumps({
        'scope': 'Conditional on the two tables covering the same case set under the same patch cost.',
        'normalization': 'For each matched pair, divide its smaller cost by each arm’s cost.',
        'netx_solver_revision': published['netx_solver_revision'],
        'table_source_sha256': literature['pdf_sha256'],
        'netx_case_order': [row['case'] for row in rows],
        'virtual_best': compare(netx, contest),
        'virtual_best_and_thesis': compare(netx, combined),
    }, indent=2))


if __name__ == '__main__':
    main()
