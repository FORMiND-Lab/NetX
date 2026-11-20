"""Replay the cut-bounded original-source ECO lower-bound audit."""
from __future__ import annotations

import argparse
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from pysat.solvers import Cadical300, Kissat404

from benchmarks.eco_unit_lower_bound import build_query, raw_module
from benchmarks.paired_eco import organizer_sources
from benchmarks.public_artifacts import FRAMEWORK, ROOT, read_exact
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import verify


SOLVERS = (Cadical300, Kissat404)


def check_family(raw, samples, max_cuts, family, *, solvers=SOLVERS):
    query, bits = build_query(raw['g1.v'], raw['r2.v'], samples, 3,
                              max_cuts=max_cuts, family=family)
    fingerprint = sha256(f'p cnf {query.nvars} {len(query.clauses)}\n'.encode())
    for clause in query.clauses:
        fingerprint.update((' '.join(map(str, clause)) + ' 0\n').encode())
    outcomes = {}
    for engine in solvers:
        started = monotonic()
        with engine(bootstrap_with=query.clauses) as solver:
            satisfiable = solver.solve()
        outcomes[engine.__name__] = {'satisfiable': satisfiable, 'seconds': monotonic() - started}
    return {'family': family, 'modeled_original_bits': bits, 'variables': query.nvars,
            'clauses': len(query.clauses), 'dimacs_sha256': fingerprint.hexdigest(),
            'sat_results': outcomes}


def load_originals(case):
    sources = {name: organizer_sources()[case][name] for name in ('g1.v', 'r2.v')}
    corpus = ROOT / 'benchmarks' / 'iccad21' / case
    raw = {}
    with TemporaryDirectory(prefix='netx-eco-cut-cap-') as folder:
        for name, fingerprint in sources.items():
            read_exact(corpus / name, fingerprint)
            subdir = Path(folder) / name
            subdir.mkdir()
            raw[name], _ = raw_module(corpus / name, subdir)
    return corpus, sources, raw


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, help='also save the fresh proof readback')
    parser.add_argument('--max-cuts', type=int, choices=(2, 3), default=2,
                        help='replay both families at two cuts or the binary family at three')
    args = parser.parse_args()
    reference = json.loads((FRAMEWORK / 'eco-cut-cap-test09.json').read_bytes())
    if reference['schema'] != 'netx.eco.cut-cap.v1' or reference['max_cost'] != 3:
        raise ValueError('unsupported cut-bound receipt')
    case = reference['case']
    corpus, hashes, raw = load_originals(case)
    if hashes != reference['source_sha256']:
        raise ValueError('cut-bound receipt refers to different official inputs')

    two_cuts = args.max_cuts == reference['max_cuts']
    recorded = reference['families'] if two_cuts else {'binary': reference['three_cut_binary']}
    expected = {'unary', 'binary'} if two_cuts else {'binary'}
    if set(recorded) != expected:
        raise ValueError('incomplete cost-three family receipt')
    results = {}
    for family, row in recorded.items():
        query = check_family(raw, row['samples'], args.max_cuts, family)
        query['matches_recorded_query'] = query['dimacs_sha256'] == row['dimacs_sha256']
        results[family] = query
    excluded = [family for family, row in results.items()
                if all(trial['satisfiable'] is False for trial in row['sat_results'].values())]
    excludes_both = set(excluded) == {'unary', 'binary'}

    patch_sha = reference['upper_bound_patch_sha256']
    patch = read_exact(FRAMEWORK / 'artifacts' / 'iccad2021-a' / f'{case}.v', patch_sha)
    proof = verify(corpus / 'g1.v', corpus / 'r2.v', patch, 120.)
    cost = eco_patch_cost(patch)['cost']
    cuts = sum(word.width for word in parse_verilog_netlist(patch).out_words)
    upper_proved = (proof['status'] == 'proved' and proof['artifact_sha256'] == patch_sha
                    and proof['source_sha256'] == hashes and cost == reference['upper_bound_cost'])
    optimal = (excludes_both and upper_proved and cuts <= args.max_cuts
               and cost == reference['max_cost'] + 1)
    report = {'case': case, 'max_cost': 3, 'max_cuts': args.max_cuts,
              'source_sha256': hashes, 'python_sat_version': version('python-sat'),
              'families': results, 'excluded_families': excluded,
              'excluded_within_cut_bound': excludes_both,
              'upper_bound_proved': upper_proved, 'upper_bound_cost': cost,
              'upper_bound_cuts': cuts, 'optimal_within_cut_bound': optimal,
              'upper_bound_patch_sha256': patch_sha}
    encoded = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')
    admitted = optimal if two_cuts else set(excluded) == expected and upper_proved
    return 0 if admitted else 1


if __name__ == '__main__':
    raise SystemExit(main())
