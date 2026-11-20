"""Compare reported ICCAD2021 ECO scores under every possible case alignment."""
from fractions import Fraction
from functools import cache
import json
from math import lcm
from pathlib import Path


def worst_alignment(netx, reference, *, unmatched=0):
    """Minimize the score difference across alignments with up to `unmatched` omitted rows."""
    count = len(netx)
    if (not 1 <= count <= 14 or len(reference) != count
            or any(type(cost) is not int or cost <= 0 for cost in (*netx, *reference))):
        raise ValueError('matching positive cost tables of at most 14 cases are required')
    if type(unmatched) is not int or not 0 <= unmatched < count:
        raise ValueError('the omission limit must leave at least one matched row')
    scale = lcm(*netx, *reference)
    deltas = [
        [min(x, y) * (scale // x - scale // y) for y in reference]
        for x in netx
    ]

    @cache
    def best(case, used):
        if case == count:
            return 0, ()
        choices = []
        for column in range(count):
            bit = 1 << column
            if not used & bit:
                difference, suffix = best(case + 1, used | bit)
                choices.append((deltas[case][column] + difference, (column, *suffix)))
        if case - used.bit_count() < unmatched:
            difference, suffix = best(case + 1, used)
            choices.append((difference, (count, *suffix)))
        return min(choices)

    margin, permutation = best(0, 0)
    return Fraction(margin, scale), tuple(None if column == count else column for column in permutation)


def compare(netx, reference, *, unmatched=0):
    margin, permutation = worst_alignment(netx, reference, unmatched=unmatched)
    pairs = [(cost, reference[j]) for cost, j in zip(netx, permutation, strict=True) if j is not None]
    score_netx = sum(Fraction(min(x, y), x) for x, y in pairs)
    score_reference = sum(Fraction(min(x, y), y) for x, y in pairs)
    assert margin == score_netx - score_reference
    return {
        'netx_cost_sum': sum(netx),
        'reference_cost_sum': sum(reference),
        'minimum_score_margin': str(margin),
        'minimum_score_margin_decimal': float(margin),
        'scores_at_minimum_margin': {'netx': float(score_netx), 'reference': float(score_reference)},
        'reference_table_rows_at_minimum_margin': [None if j is None else j + 1 for j in permutation],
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
        'omitted_case_sensitivity': {
            str(omitted): {
                'virtual_best': compare(netx, contest, unmatched=omitted),
                'virtual_best_and_thesis': compare(netx, combined, unmatched=omitted),
            }
            for omitted in (1, 2)
        },
    }, indent=2))


if __name__ == '__main__':
    main()
