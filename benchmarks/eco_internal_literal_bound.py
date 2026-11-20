"""Check the raw test09 signed-copy family with a PI, internal donor, and literal."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

from benchmarks.eco_exact_five_bound import SOLVERS
from benchmarks.eco_pi_donor_bound import PUBLISHED, load_test09_samples
from benchmarks.eco_unit_lower_bound import build_query
from netx.verify.raw_eco import port_bits


def check(receipt_path, solver_name):
    source_hashes, raw, samples, receipt_sha = load_test09_samples(receipt_path)
    primary = {bit for pins in port_bits(raw['g1.v'], 'input').values() for bit in pins}

    def restrict(cnf, donors, _taps, _table):
        # PI and literal roots have no dependency on other roots. Either one
        # can precede the sole internal old driver in any acyclic repair.
        for bit, selector in donors[0].items():
            if bit not in primary:
                cnf.set_const(selector, False)
        cnf.set_const(donors[1]['0'], True)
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
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    encoded = json.dumps(check(args.receipt, args.solver), indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')


if __name__ == '__main__':
    main()
