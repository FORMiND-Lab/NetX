"""Check raw test09 signed-copy bounds with one original internal donor."""

from __future__ import annotations

import argparse
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from time import monotonic

from benchmarks.eco_exact_five_bound import SOLVERS
from benchmarks.eco_pi_donor_bound import PUBLISHED, load_test09_samples
from benchmarks.eco_unit_lower_bound import build_query
from netx.verify.raw_eco import port_bits


def check(receipt_path, solver_name, pi_pair_group=None):
    source_hashes, raw, samples, receipt_sha = load_test09_samples(receipt_path)
    primary = {bit for pins in port_bits(raw['g1.v'], 'input').values() for bit in pins}

    admitted = None
    if pi_pair_group is not None:
        if type(pi_pair_group) is not int or not 0 <= pi_pair_group < 6 or len(primary) != 28:
            raise ValueError('expected one of six PI-pair groups on the original 28 input bits')
        pairs = list(combinations(sorted(primary), 2))
        begin = pi_pair_group * 63
        admitted = pairs[begin:begin + 63]
        allowed = set(admitted)

    def restrict(cnf, donors, _taps, _table):
        # PI and literal roots never depend on repairs, so the internal
        # old driver can always follow them in the topological root order.
        if admitted is None:
            for bit, selector in donors[0].items():
                if bit not in primary:
                    cnf.set_const(selector, False)
            cnf.set_const(donors[1]['0'], True)
        else:
            front = ({a for a, _ in admitted}, {b for _, b in admitted})
            for choices, eligible in zip(donors[:2], front, strict=True):
                for bit, selector in choices.items():
                    if bit not in eligible:
                        cnf.set_const(selector, False)
            for a in sorted(front[0]):
                for b in sorted(front[1]):
                    if (a, b) not in allowed:
                        cnf.add([-donors[0][a], -donors[1][b]])
        for bit, selector in donors[2].items():
            if type(bit) is not int or bit in primary:
                cnf.set_const(selector, False)

    cnf, named = build_query(raw['g1.v'], raw['r2.v'], samples, 3, family='unary',
                             root_constraints=restrict)
    identity = sha256(f'p cnf {cnf.nvars} {len(cnf.clauses)}\n'.encode())
    for clause in cnf.clauses:
        identity.update((' '.join(map(str, clause)) + ' 0\n').encode())
    report = {
        'case': 'test09',
        'source_sha256': source_hashes,
        'witness_receipt_sha256': receipt_sha,
        'named_repair_sites': named,
        'sample_count': len(samples),
        'material_basis': ['primary input', 'literal', 'original internal old driver'],
        'cut_cap': None,
        'variables': cnf.nvars,
        'clauses': len(cnf.clauses),
        'dimacs_sha256': identity.hexdigest(),
        'solver': solver_name,
    }
    if admitted is not None:
        report.update(material_basis=['two distinct primary inputs', 'original internal old driver'],
                      pi_pair_group=pi_pair_group, pi_pairs=admitted)
    print(json.dumps(report), flush=True)
    start = monotonic()
    with SOLVERS[solver_name](bootstrap_with=cnf.clauses) as solver:
        satisfiable = solver.solve()
    return dict(report, satisfiable=satisfiable, seconds=monotonic() - start,
                status='excluded' if satisfiable is False else 'open')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--receipt', type=Path, default=PUBLISHED)
    parser.add_argument('--solver', choices=SOLVERS, default='Kissat404')
    parser.add_argument('--pi-pair-group', type=int, choices=range(6),
                        help='choose one of six groups of two PI donors instead of a PI and literal')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    encoded = json.dumps(check(args.receipt, args.solver, args.pi_pair_group), indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')


if __name__ == '__main__':
    main()
