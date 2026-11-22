"""Compare NetX's proved contest results with every published per-case table held here.

Per-case score follows the contests' relative form: for each case present in
both tables, an arm scores min(cost) / its cost (1 = at the best of the pair).
Tables cover only the cases they publish; nothing is imputed. The ECO
contest-best table comes from a second-place finalist's thesis, so its case
order is not independently confirmed; ``benchmarks.eco_alignment`` therefore
also reports the margin under the worst possible case alignment.
"""
from __future__ import annotations

import argparse
from fractions import Fraction
import json
from pathlib import Path

FRAMEWORK = Path(__file__).resolve().parents[1] / 'docs/framework'


def pairwise(netx, reference):
    cases = sorted(set(netx) & set(reference))
    a = sum(Fraction(min(netx[c], reference[c]), netx[c]) for c in cases)
    b = sum(Fraction(min(netx[c], reference[c]), reference[c]) for c in cases)
    return {'cases': len(cases), 'netx_cost': sum(netx[c] for c in cases),
            'reference_cost': sum(reference[c] for c in cases),
            'netx_lower': sorted(c for c in cases if netx[c] < reference[c]),
            'netx_higher': sorted(c for c in cases if netx[c] > reference[c]),
            'netx_score': round(float(a), 4), 'reference_score': round(float(b), 4)}


def iccad2017(results='iccad2017-a-results-0ae28d8.json'):
    """NetX against each published top-three team: per-unit cost pairs and the
    contest rank points among these four entries (not the 14-team scores)."""
    doc = json.loads((FRAMEWORK / results).read_text())
    official = json.loads((FRAMEWORK / 'literature/iccad2017-a-final.json').read_text())
    netx = {u['unit']: u['resource_cost'] for u in doc['units']
            if u['status'] == 'equivalent' and u['within_limit']}
    teams = {team: {unit: data['cost'][k] for k, unit in enumerate(official['units'])
                    if data['cost'][k] is not None}
             for team, data in official['teams'].items()}
    points = doc['compare']['points']
    return {'netx': f'proved contest outputs ({results})', 'valid_units': len(netx),
            'comparisons': {team: pairwise(netx, costs) for team, costs in teams.items()},
            'points_among_netx_and_top_three': points,
            'claim': {'statement': ('With the contest ranking (cost, patch size, runtime) applied to NetX and '
                                    'the published top three, NetX scores the most points.'),
                      'holds': all(points['netx'] > v for k, v in points.items() if k != 'netx'),
                      'not_covered': ['the other eleven teams are unpublished',
                                      'runtimes come from different hardware',
                                      'contest executables were not rerun']}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out')
    args = parser.parse_args()
    public = json.loads((FRAMEWORK / 'public-contest-results.json').read_text())
    literature = json.loads((FRAMEWORK / 'literature/pa30-published-costs.json').read_text())
    from benchmarks.paper_targets import TABLE_II
    reverse = {r['case']: r['netx_typed_source_cost'] for r in public['ICCAD2022-A']['rows']}
    references = {
        'RTLREX (published outputs, re-audited)': {r['case']: r['rtlrex_typed_source_cost']
                                                   for r in public['ICCAD2022-A']['rows']},
        'Reported contest best (WolFEx Table II)': {c: row[1] for c, row in TABLE_II.items() if row[1]},
        'WolFEx default (ICCAD 2023)': {c: row[3] for c, row in TABLE_II.items() if row[3]},
        'Hybrid-DATE (RTLREX Table V)': literature['hybrid_date']['costs'],
        "Organizer's original expression cost (WolFEx Table II)": {c: row[0] for c, row in TABLE_II.items() if row[0]},
    }
    agent = FRAMEWORK / 'agent-reverse-cohort-linux-4317e67.json'
    report = {'ICCAD2022-A': {'netx': 'proved published artifacts (public-contest-results.json)',
                              'comparisons': {k: pairwise(reverse, v) for k, v in references.items()}}}
    if agent.exists():
        rows = json.loads(agent.read_text())['rows']
        agent_costs = {r['case']: r['netx']['cost'] for r in rows if r['netx']['accepted']}
        report['ICCAD2022-A']['agent_with_netx_linux'] = {
            k: pairwise(agent_costs, v) for k, v in references.items()}
    eco = {r['case']: r['netx_cost'] for r in public['ICCAD2021-A']['rows']}
    thesis = json.loads((FRAMEWORK / 'literature/ntu2024-eco.json').read_text())
    beta = json.loads((FRAMEWORK / 'eco-beta-results.json').read_text())
    names = [f'test{i:02d}' for i in thesis['case_order']]
    eco_refs = {
        'FunctionalECO (published outputs, re-proved)': {r['case']: r['functionaleco_cost']
                                                        for r in public['ICCAD2021-A']['rows']},
        'Contest per-case best (cada0031 thesis Table 5.1)': dict(zip(names, thesis['contest_per_case_best_as_reported'])),
        'cada0031 thesis results (2nd place team, 2024)': dict(zip(names, thesis['thesis_cost'])),
    }
    beta_costs = {r['netx']['case']: r['beta_rank_one_cost'] for r in beta['cases']}
    eco_refs['Organizer Beta rank-one entries (2021-09-01)'] = beta_costs
    report['ICCAD2021-A'] = {'netx': 'proved published patches (public-contest-results.json)',
                             'comparisons': {k: pairwise(eco, v) for k, v in eco_refs.items()}}
    uncovered = sorted(c for c, row in TABLE_II.items() if row[1] is None)
    known = [v for k, v in references.items() if 'contest best' not in k]
    report['ICCAD2022-A']['cases_without_contest_best'] = {
        c: {'netx': reverse[c], 'published_minimum': min(v[c] for v in known if c in v)} for c in uncovered}
    rows = [report[c]['comparisons'][k] for c in ('ICCAD2022-A', 'ICCAD2021-A') for k in report[c]['comparisons']]
    report['claim'] = {
        'statement': ('On the original ICCAD 2022 A and 2021 A inputs, every proved NetX result is at or below the cost '
                      'of every published per-case result held here, including the per-case contest best, the '
                      "first-place team member's later RTLREX outputs and the organizer's reference expressions."),
        'holds': all(not r['netx_higher'] for r in rows)
                 and all(v['netx'] <= v['published_minimum'] for v in report['ICCAD2022-A']['cases_without_contest_best'].values()),
        'not_covered': ['organizer final per-case tables are unpublished',
                        'contest-winning executables were not rerun',
                        'unpublished later work']}
    report['ICCAD2017-A'] = iccad2017()
    text = json.dumps(report, indent=1)
    if args.out:
        Path(args.out).write_text(text + '\n')
    print(text)


if __name__ == '__main__':
    main()
