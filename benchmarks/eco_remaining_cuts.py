"""Replay original-source test09 cost-three queries beyond four cuts."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

from pysat.card import CardEnc, EncType

from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_four_cut_bound import SOLVERS, verified_incumbent
from benchmarks.eco_unit_lower_bound import build_query
from benchmarks.public_artifacts import FRAMEWORK, read_exact


def remaining_query(raw, samples, family):
    """Model every original named site and allow five or more active sites."""
    def cut_constraints(cnf, donors, taps, _table):
        active_sites = []
        for bit, flags in taps.items():
            selected = cnf.new_var()
            cnf.gate_or(selected, list(flags))
            active_sites.append(selected)
            # A positive tap of the same old driver can always be removed.
            for index, choices in enumerate(donors[:2] if family == 'binary' else donors):
                cnf.add([-choices[bit], -flags[2 * index]])
        card = CardEnc.atleast(active_sites, bound=5, top_id=cnf.nvars, encoding=EncType.seqcounter)
        cnf.nvars = card.nv
        for clause in card.clauses:
            cnf.add(clause)

    query, named = build_query(raw['g1.v'], raw['r2.v'], samples, 3, family=family,
                               root_constraints=cut_constraints)
    fingerprint = sha256(f'p cnf {query.nvars} {len(query.clauses)}\n'.encode())
    for clause in query.clauses:
        fingerprint.update((' '.join(map(str, clause)) + ' 0\n').encode())
    return query, {'named_bits': named, 'variables': query.nvars, 'clauses': len(query.clauses),
                   'cnf_sha256': fingerprint.hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    receipt = json.loads((FRAMEWORK / 'eco-test09-remaining-cuts.json').read_bytes())
    if (receipt['schema'] != 'netx.eco.remaining-cuts.v1' or receipt['case'] != 'test09'
            or receipt['cost_cap'] != 3 or receipt['min_cuts'] != 5 or receipt['max_cuts'] is not None):
        raise ValueError('unsupported remaining-cuts receipt')
    if not receipt['families'] or set(receipt['families']) - {'unary', 'binary'}:
        raise ValueError('remaining cuts require a supported solver family')
    corpus, hashes, raw = load_originals('test09')
    samples = json.loads(read_exact(FRAMEWORK / 'eco-four-cut-test09-refinement-samples.json',
                                    receipt['sample_sha256']))
    previous = json.loads(read_exact(FRAMEWORK / 'eco-four-cut-test09.json',
                                      receipt['prior_four_cut_receipt_sha256']))
    if previous['source_sha256'] != samples['source_sha256'] or samples['source_sha256'] != hashes:
        raise ValueError('remaining cuts receipt uses another original input')
    if receipt['source_sha256'] != hashes or len(samples['samples']) != receipt['sample_count']:
        raise ValueError('remaining cuts source or sample count differs')
    incumbent = verified_incumbent(corpus, previous, hashes)
    results = {}
    for family, expected in receipt['families'].items():
        query, identity = remaining_query(raw, samples['samples'], family)
        if any(expected[key] != value for key, value in identity.items()):
            raise ValueError(f'{family} query differs from its exact recorded identity')
        trials = {}
        for name in expected['unsat_solvers']:
            started = monotonic()
            with SOLVERS[name](bootstrap_with=query.clauses) as solver:
                result = solver.solve()
            if result is not False:
                raise ValueError(f'{family} was not excluded by {name}')
            trials[name] = {'satisfiable': result, 'seconds': monotonic() - started}
        if not trials:
            raise ValueError(f'{family} requires at least one complete SAT result')
        results[family] = dict(identity, trials=trials)
    report = dict(case='test09', min_cuts=5, max_cuts=None, cost_cap=3,
                  incumbent=incumbent, source_sha256=hashes, excluded_families=results)
    encoded = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')


if __name__ == '__main__':
    main()
