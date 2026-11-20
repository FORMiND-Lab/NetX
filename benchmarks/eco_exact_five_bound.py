"""Audit the remaining five-site signed-copy ECO region on raw test09."""

from __future__ import annotations

import argparse
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from time import monotonic

from pysat.card import CardEnc, EncType
from pysat.solvers import Cadical300, Kissat404

from benchmarks.eco_pi_donor_bound import PUBLISHED, load_test09_samples
from benchmarks.eco_unit_lower_bound import build_query
from netx.verify.raw_eco import port_bits


SOLVERS = {engine.__name__: engine for engine in (Cadical300, Kissat404)}


def _cardinality(cnf, encode, flags, count, guard=None):
    encoded = encode(flags, bound=count, top_id=cnf.nvars, encoding=EncType.seqcounter)
    cnf.nvars = max(cnf.nvars, encoded.nv)
    for clause in encoded.clauses:
        cnf.add(clause if guard is None else [-guard, *clause])


def _restrict(cnf, donors, taps, primary, roots, distribution):
    """Require three distinct, used materials and exactly five named cuts."""
    selected = []
    for bit, flags in taps.items():
        active = cnf.new_var()
        cnf.gate_or(active, list(flags))
        selected.append(active)
        for index, choices in enumerate(donors):
            # A positive copy of its own old driver is a removable tap.
            cnf.add([-choices[bit], -flags[2 * index]])
    _cardinality(cnf, CardEnc.equals, selected, 5)

    for first, second in combinations(donors, 2):
        for name in first:
            cnf.add([-first[name], -second[name]])
    cnf.add([flag for choices in donors for bit, flag in choices.items()
             if type(bit) is int and bit not in primary])

    constants = [choices['0'] for choices in donors]
    if roots == 'constant':
        cnf.add(constants)
    else:
        for flag in constants:
            cnf.set_const(flag, False)

    triple = []
    for index, choices in enumerate(donors):
        # Both polarities of a single constant can use the same material.
        cnf.set_const(choices['1'], False)
        flags = [flag for row in taps.values() for flag in row[2 * index:2 * index + 2]]
        cnf.add(flags)
        if distribution == 'balanced':
            _cardinality(cnf, CardEnc.atmost, flags, 2)
        else:
            guard = cnf.new_var()
            triple.append(guard)
            _cardinality(cnf, CardEnc.atleast, flags, 3, guard)
    if triple:
        cnf.add(triple)


def check(receipt_path, roots, distribution, solver_name):
    source_hashes, raw, samples, receipt_sha = load_test09_samples(receipt_path)
    primary = {bit for pins in port_bits(raw['g1.v'], 'input').values() for bit in pins}

    def restrict(cnf, donors, taps, _binary_table):
        _restrict(cnf, donors, taps, primary, roots, distribution)

    cnf, named = build_query(raw['g1.v'], raw['r2.v'], samples, 3, family='unary',
                             root_constraints=restrict)
    digest = sha256(f'p cnf {cnf.nvars} {len(cnf.clauses)}\n'.encode())
    for clause in cnf.clauses:
        digest.update((' '.join(map(str, clause)) + ' 0\n').encode())
    result = {
        'case': 'test09',
        'source_sha256': source_hashes,
        'witness_receipt_sha256': receipt_sha,
        'named_repair_sites': named,
        'sample_count': len(samples),
        'exact_cuts': 5,
        'max_cost': 3,
        'material_roots': 3,
        'at_least_one_internal_donor': True,
        'roots': roots,
        'distribution': {'balanced': [2, 2, 1], 'triple': [3, 1, 1]}[distribution],
        'variables': cnf.nvars,
        'clauses': len(cnf.clauses),
        'dimacs_sha256': digest.hexdigest(),
        'solver': solver_name,
    }
    print(json.dumps(result), flush=True)
    start = monotonic()
    with SOLVERS[solver_name](bootstrap_with=cnf.clauses) as solver:
        satisfiable = solver.solve()
    return dict(result, satisfiable=satisfiable, seconds=monotonic() - start,
                status='excluded' if satisfiable is False else 'open')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path, default=PUBLISHED)
    parser.add_argument('--roots', choices=('constant', 'signals'), required=True)
    parser.add_argument('--distribution', choices=('balanced', 'triple'), required=True)
    parser.add_argument('--solver', choices=SOLVERS, default='Kissat404')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    result = check(args.receipt, args.roots, args.distribution, args.solver)
    encoded = json.dumps(result, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')


if __name__ == '__main__':
    main()
