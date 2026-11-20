"""Replay an exact test09 compact signed-copy exclusion for two PIs and one old driver."""

from __future__ import annotations

import argparse
from collections import defaultdict
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from time import monotonic

from pysat.card import CardEnc, EncType
from pysat.solvers import Cadical300

from benchmarks.eco_four_cut_bound import prove_compaction
from benchmarks.eco_pi_donor_bound import PUBLISHED, load_test09_samples
from benchmarks.eco_signed_cut_bound import golden_values, ordered_lanes, packed_lanes, sample_inputs
from benchmarks.eco_unit_lower_bound import _restrict_family, _root_program, _validate_sample
from netx.sat.engine import Cnf
from netx.verify.raw_eco import gate_lanes, port_bits


def _require_live_cuts(cnf, lanes, bits, sites, donors, outputs):
    """Trace the repaired output cone through both versions of each wire."""
    bits = sorted(bits)
    live = {bit: cnf.new_var() for bit in bits}
    old = {bit: cnf.new_var() for bit in bits}
    users = defaultdict(set)
    for _, dest, left, right in lanes:
        for bit in (left, right):
            if bit in live:
                users[bit].add(dest)
    public = set(outputs)
    for bit in bits:
        direct = live[bit]
        if bit in sites:
            direct = cnf.new_var()
            cnf.gate_and(direct, [live[bit], -sites[bit]])
            cnf.add([-sites[bit], live[bit]])
        cnf.gate_or(old[bit], [direct, *(options[bit] for options in donors if bit in options)])
        if bit in public:
            cnf.set_const(live[bit], True)
        else:
            cnf.gate_or(live[bit], [old[user] for user in sorted(users[bit])])


def _controlling_clauses(operations, sites, affected, before, expected):
    """Propose clauses along sampled output mismatches and controlling fanins."""
    pending = [(bit, bool(value), ()) for bit, value in expected.items()
               if bool(before[bit]) != bool(value)]
    visited, clauses = set(), set()
    while pending and len(visited) < 2048:
        bit, want, guards = pending.pop()
        if (bit, want, guards) in visited or want == bool(before[bit]):
            continue
        visited.add((bit, want, guards))
        if bit in sites:
            guards = tuple(sorted(set(guards) | {sites[bit]}))
        fanin = {affected[bit]} if bit in affected else set()
        clause = tuple(sorted(set(guards) | fanin))
        if clause:
            clauses.add(clause)
        gate = operations.get(bit)
        if gate is None or len(guards) >= 8:
            continue
        op, left, right, phase = gate
        value = want ^ bool(phase)
        if op == 0:
            required = (left,)
        elif (op == 2 and value) or (op == 3 and not value):
            required = (left, right)
        else:
            continue
        for wire in required:
            pending.append((wire >> 1, value ^ bool(wire & 1), guards))
    return clauses


def _add_sample(cnf, zero, packed, sites, donors, taps, allowed, affected, inputs, before, expected):
    old = {bit: -zero if value else zero for bit, value in inputs.items()}
    old.update({0: zero, 1: -zero})
    old.update({out: cnf.new_var() for _, out, *_ in packed})
    live = dict(old)
    live.update({bit: cnf.new_var() for bit in sites})
    for kind, out, left, right, phase in packed:
        a = (-1 if left & 1 else 1) * live[left >> 1]
        b = (-1 if right & 1 else 1) * live[right >> 1]
        result = -old[out] if phase else old[out]
        if kind == 0:
            cnf.eq(result, a)
        elif kind == 2:
            cnf.gate_and(result, [a, b])
        elif kind == 3:
            cnf.gate_or(result, [a, b])
        else:
            cnf.gate_xor2(-result if kind == 5 else result, a, b)

    roots = [cnf.new_var() for _ in donors]
    for root, choices, candidates in zip(roots, donors, allowed, strict=True):
        for bit in candidates:
            flag, value = choices[bit], old[int(bit)]
            cnf.add([-flag, -root, value])
            cnf.add([-flag, root, -value])
    signed = [value for root in roots for value in (root, -root)]
    for bit, flags in taps.items():
        after, original = live[bit], old[bit]
        cnf.add([*flags, -after, original])
        cnf.add([*flags, after, -original])
        for flag, value in zip(flags, signed, strict=True):
            cnf.add([-flag, -after, value])
            cnf.add([-flag, after, -value])
    for bit, flag in affected.items():
        cnf.add([flag, old[bit] if before[bit] else -old[bit]])
    for bit, value in expected.items():
        cnf.set_const(live[bit], bool(value))


def build_signed_copy(receipt_path, configure):
    """Build the compact original-source query with a supplied donor partition."""
    hashes, raw, samples, witness_sha = load_test09_samples(receipt_path)
    g1, r2 = raw['g1.v'], raw['r2.v']
    compaction = prove_compaction(g1)
    gin, gout = port_bits(g1, 'input'), port_bits(g1, 'output')
    rin, rout = port_bits(r2, 'input'), port_bits(r2, 'output')
    lanes, bits, named = gate_lanes(g1)
    glanes, _, _ = ordered_lanes(g1, gin)
    rlanes, _, _ = ordered_lanes(r2, rin)
    paired = [(int(a), int(b)) for name, word in gout.items() for a, b in zip(word, rout[name], strict=True)]
    packed = packed_lanes(glanes, named, (a for a, _ in paired), True)
    primary = {bit for word in gin.values() for bit in word}
    if len(primary) != 28 or len(samples) != 278:
        raise ValueError('expected the 28-bit input and 278-witness test09 case')

    cnf = Cnf()
    zero = cnf.new_var()
    cnf.set_const(zero, False)
    donors, taps, binary, table = _root_program(cnf, lanes, bits, named, 3)
    _restrict_family(cnf, 'unary', donors, taps, binary, table)
    sites = {}
    for bit, flags in taps.items():
        flag = sites[bit] = cnf.new_var()
        cnf.gate_or(flag, list(flags))
        # A same-phase cut reading its own driver can be removed.
        for index, choices in enumerate(donors):
            cnf.add([-choices[bit], -flags[2 * index]])
    for index, choices in enumerate(donors):
        cnf.set_const(choices['1'], False)
        cnf.add([flag for flags in taps.values() for flag in flags[2 * index:2 * index + 2]])
    for a, b in combinations(donors, 2):
        for bit in a:
            cnf.add([-a[bit], -b[bit]])
    allowed, partition = configure(cnf, zero, primary, lanes, bits, sites, donors, taps)

    affected = {out: cnf.new_var() for _, out, *_ in packed}
    touched = {bit: 1 << i for i, bit in enumerate(sites)}
    for op, out, left, right, _ in packed:
        pins = (left >> 1,) if op == 0 else (left >> 1, right >> 1)
        active = {flag for bit in pins for flag in (affected.get(bit, zero), sites.get(bit, zero))}
        active.discard(zero)
        cnf.gate_or(affected[out], sorted(active))
        for pin in pins:
            touched[out] = touched.get(out, 0) | touched.get(pin, 0)

    _require_live_cuts(cnf, lanes, bits, sites, donors, (a for a, _ in paired))
    bound = CardEnc.atleast(list(sites.values()), bound=5, top_id=cnf.nvars, encoding=EncType.seqcounter)
    cnf.nvars = bound.nv
    cnf.clauses.extend(bound.clauses)
    changed, implied = set(), set()
    operations = {out: (op, left, right, phase) for op, out, left, right, phase in packed}
    for sample in samples:
        _validate_sample(sample, gin)
        inputs = sample_inputs(gin, [sample], states=1)
        before = golden_values(glanes, inputs, 1)
        wanted = golden_values(rlanes, sample_inputs(rin, [sample], states=1), 1)
        expected = {a: wanted[b] for a, b in paired}
        _add_sample(cnf, zero, packed, sites, donors, taps, allowed, affected, inputs, before, expected)
        implied.update(_controlling_clauses(operations, sites, affected, before, expected))
        changed.update(bit for bit in expected if expected[bit] != before[bit])
    for bit, _ in paired:
        if bit in changed:
            mask = touched.get(bit, 0)
            cnf.add([flag for i, flag in enumerate(sites.values()) if mask & (1 << i)])
    report = {
        'case': 'test09', 'source_sha256': hashes, 'witness_receipt_sha256': witness_sha,
        'sample_count': len(samples),
        'minimum_cuts': 5, 'maximum_cuts': None, 'named_repair_sites': len(named),
        'compaction': compaction,
        **partition,
    }
    return cnf, implied, report, donors, taps


def restrict_donors(cnf, donors, allowed):
    for choices, candidates in zip(donors, allowed, strict=True):
        eligible = set(candidates)
        for bit, flag in choices.items():
            if bit not in eligible:
                cnf.set_const(flag, False)


def build(receipt_path, group):
    """Build the compact test09 query and report its admitted PI-pair partition."""
    if type(group) is not int or not 0 <= group < 6:
        raise ValueError('expected PI-pair group in 0..5')

    def configure(cnf, _zero, primary, _lanes, _bits, _sites, donors, _taps):
        for choices in donors:
            cnf.set_const(choices['0'], False)
        pairs = list(combinations(sorted(primary), 2))
        admitted = pairs[group * 63:(group + 1) * 63]
        allowed = (sorted({a for a, _ in admitted}), sorted({b for _, b in admitted}),
                   [bit for bit in donors[0] if type(bit) is int and bit not in primary])
        permitted = set(admitted)
        for a, b in pairs:
            if (a, b) not in permitted:
                cnf.add([-donors[0][a], -donors[1][b]])
        restrict_donors(cnf, donors, allowed)
        # Preserve the archived query's clause order.
        external = [bit for bit in donors[0] if bit in primary or bit == '0']
        for index, a in enumerate(external):
            for b in external[:index + 1]:
                cnf.add([-donors[0][a], -donors[1][b]])
        return allowed, {
            'pi_pair_group': group, 'pi_pairs': admitted,
            'material_basis': ['two distinct primary inputs', 'one original internal old driver'],
        }

    cnf, implied, report, _, _ = build_signed_copy(receipt_path, configure)
    return cnf, implied, report


def fingerprint(cnf):
    digest = sha256(f'p cnf {cnf.nvars} {len(cnf.clauses)}\n'.encode())
    for clause in cnf.clauses:
        digest.update((' '.join(map(str, clause)) + ' 0\n').encode())
    return digest.hexdigest()


def strengthen(cnf, implied, solver):
    """Only add clauses implied by unit propagation on the exact query."""
    proved = 0
    for clause in sorted(implied, key=lambda row: (len(row), row)):
        consistent, _ = solver.propagate(assumptions=[-lit for lit in clause])
        if not consistent:
            solver.add_clause(list(clause))
            cnf.add(list(clause))
            proved += 1
    return proved


def check(receipt_path, group):
    cnf, implied, report = build(receipt_path, group)
    begin = monotonic()
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        strength = strengthen(cnf, implied, solver)
        report.update(solver='Cadical300', variables=cnf.nvars, clauses=len(cnf.clauses),
                      cnf_sha256=fingerprint(cnf), entailed_clauses=strength)
        print(json.dumps(report), flush=True)
        satisfiable = solver.solve()
    return dict(report, satisfiable=satisfiable, seconds=monotonic() - begin,
                status='excluded' if satisfiable is False else 'open')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--group', type=int, choices=range(6), required=True)
    parser.add_argument('--receipt', type=Path, default=PUBLISHED)
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    report = check(args.receipt, args.group)
    encoded = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end='')
    return 0 if report['status'] == 'excluded' else 1


if __name__ == '__main__':
    raise SystemExit(main())
