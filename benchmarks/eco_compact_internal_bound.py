"""Search the remaining cost-three test09 signed-copy donor families."""

from __future__ import annotations

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

from pysat.solvers import Cadical300

from benchmarks.eco_compact_pi_pair_bound import (
    build_signed_copy,
    fingerprint,
    restrict_donors,
    strengthen,
)
from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_exact_five_bound import SOLVERS
from benchmarks.eco_pi_donor_bound import PUBLISHED
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.shared_program import materialize
from netx.verify.raw_eco import gate_lanes, scalar_graph
from netx.verify.source_patch import _resolve, verify


def order_independent_donors(cnf, lanes, bits, sites, choices, taps, allowed, first_slot):
    """Sort adjacent independent internal roots, preserving dependency order."""
    consumers = defaultdict(set)
    for _, out, left, right in lanes:
        for pin in (left, right):
            consumers[pin].add(out)
    for slot in range(first_slot, len(choices) - 1):
        first, second = choices[slot:slot + 2]
        early, late = allowed[slot:slot + 2]
        needed = {bit: cnf.new_var() for bit in bits}
        through = dict(needed)
        for bit, site in sites.items():
            through[bit] = cnf.new_var()
            cnf.gate_and(through[bit], [needed[bit], -site])
        late_bits = set(late)
        for bit, flag in needed.items():
            fanout = sorted(consumers[bit])
            cnf.gate_or(flag, [*(through[out] for out in fanout),
                               *(second[out] for out in fanout if out in late_bits)])
        dependencies = []
        for bit, flags in taps.items():
            for tap in flags[2 * slot:2 * slot + 2]:
                both = cnf.new_var()
                cnf.gate_and(both, [needed[bit], tap])
                dependencies.append(both)
        depends = cnf.new_var()
        cnf.gate_or(depends, dependencies)

        prefix = None
        early_bits = set(early)
        for bit in sorted(early_bits | late_bits):
            if bit in early_bits and prefix is not None:
                cnf.add([depends, -prefix, -first[bit]])
            if bit in late_bits:
                if prefix is None:
                    prefix = second[bit]
                else:
                    flag = cnf.new_var()
                    cnf.gate_or(flag, [prefix, second[bit]])
                    prefix = flag


def build(receipt, family, group, groups):
    """Partition on the first internal donor after canonical ordering."""
    external_basis = {'literal': 'literal', 'pi': 'primary input'}
    if family not in (*external_basis, 'internal') or not 0 <= group < groups <= 223:
        raise ValueError('choose a donor family and a group in the partition')

    def configure(cnf, _zero, primary, lanes, bits, sites, donors, taps):
        internal = [bit for bit in donors[0] if type(bit) is int and bit not in primary]
        lower = group * len(internal) // groups
        upper = (group + 1) * len(internal) // groups
        admitted = internal[lower:upper]
        if not admitted:
            raise ValueError('empty internal donor group')
        first_slot = int(family in external_basis)
        allowed = (admitted,) + (internal,) * (2 - first_slot)
        basis = ['distinct original internal old driver'] * (3 - first_slot)
        if first_slot:
            external = ('0',) if family == 'literal' else sorted(primary)
            allowed = (external, *allowed)
            basis.insert(0, external_basis[family])
        restrict_donors(cnf, donors, allowed)
        order_independent_donors(cnf, lanes, bits, sites, donors, taps, allowed, first_slot)
        return allowed, {
            'family': family, 'material_basis': basis, 'group': group, 'groups': groups,
            'first_internal_donors': admitted, 'internal_donor_count': len(internal),
        }

    return build_signed_copy(receipt, configure)


def verify_model(model, donors, taps, source_sha256):
    """Bind a satisfiable sample model to the emitted patch and raw G1/R2 proof."""
    corpus, hashes, raw = load_originals('test09')
    if hashes != source_sha256:
        raise ValueError('original source changed during search')
    g1 = raw['g1.v']
    graph, named = scalar_graph(g1)
    _, _, source_ids = gate_lanes(g1)
    local = dict(zip(source_ids, named, strict=True))
    for name, wire in g1['netnames'].items():
        if wire['hide_name']:
            continue
        width = len(wire['bits'])
        for lane, bit in enumerate(wire['bits']):
            if bit in local:
                index = wire.get('offset', 0) + (width - 1 - lane if wire.get('upto') else lane)
                label = name if width == 1 else f'{name}[{index}]'
                if _resolve(g1, label) != bit:
                    raise ValueError('original source name failed to round-trip')
                graph.net_names[local[bit]] = label

    positives = set(model)
    roots = [next(bit for bit, flag in options.items() if flag in positives) for options in donors]
    imports = [bit for bit in roots if type(bit) is int]
    repairs = []
    for bit, row in taps.items():
        for slot, flag in enumerate(row):
            if flag in positives:
                root, phase = roots[slot // 2], slot % 2
                label = ('source', imports.index(root), phase) if type(root) is int else ('const', int(root) ^ phase)
                repairs.append({'target': local[bit], 'label': label})
    text, _, cost, _, _ = materialize(graph, {
        'imports': [local[bit] for bit in imports], 'gates': [], 'repairs': repairs,
    })
    if cost != 3 or cost != eco_patch_cost(text)['cost']:
        raise ValueError('emitted patch cost differs from the sample model')
    proof = verify(corpus / 'g1.v', corpus / 'r2.v', text, 120.)
    if proof.get('source_sha256') != hashes or proof['artifact_sha256'] != sha256(text.encode()).hexdigest():
        raise ValueError('independent proof used different source or patch bytes')
    return text, {'cost': cost, 'repairs': len(repairs), 'proof': proof}


def check(receipt, family, group, groups, solver_name, build_only):
    cnf, implied, report, donors, taps = build(receipt, family, group, groups)
    with Cadical300(bootstrap_with=cnf.clauses) as checker:
        entailed = strengthen(cnf, implied, checker)
    report.update(solver=solver_name, variables=cnf.nvars, clauses=len(cnf.clauses),
                  dimacs_sha256=fingerprint(cnf), entailed_clauses=entailed)
    print(json.dumps(report), flush=True)
    if build_only:
        return dict(report, status='built'), None
    start = monotonic()
    with SOLVERS[solver_name](bootstrap_with=cnf.clauses) as solver:
        satisfiable = solver.solve()
        model = solver.get_model() if satisfiable is True else None
    report.update(satisfiable=satisfiable, seconds=monotonic() - start)
    if satisfiable is False:
        return dict(report, status='excluded'), None
    if model is None:
        return dict(report, status='open'), None
    text, candidate = verify_model(model, donors, taps, report['source_sha256'])
    status = 'proved_patch' if candidate['proof']['status'] == 'proved' else 'open'
    return dict(report, status=status, candidate=candidate), text


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--family', choices=('literal', 'pi', 'internal'), required=True)
    parser.add_argument('--group', type=int, required=True)
    parser.add_argument('--groups', type=int, default=8)
    parser.add_argument('--solver', choices=SOLVERS, default='Kissat404')
    parser.add_argument('--receipt', type=Path, default=PUBLISHED)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--build-only', action='store_true')
    args = parser.parse_args()
    if not 0 <= args.group < args.groups <= 223:
        parser.error('expected 0 <= group < groups <= 223')
    report, text = check(args.receipt, args.family, args.group, args.groups, args.solver, args.build_only)
    encoded = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
        if text is not None:
            args.out.with_suffix('.v').write_text(text)
    print(encoded, end='')
    return 0 if report['status'] != 'open' else 1


if __name__ == '__main__':
    raise SystemExit(main())
