"""Replay the finite single-event ECO search on ICCAD 2021 A test11 and test12."""
from __future__ import annotations

import argparse
from collections import defaultdict
from graphlib import CycleError, TopologicalSorter
from importlib.metadata import version
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import numpy as np
from pysat.solvers import Cadical300, Kissat404

from benchmarks.eco_cut_cap import load_originals
from benchmarks.public_artifacts import FRAMEWORK, read_exact
from netx.circuit.sim import simulate
from netx.eco.constant_repair import _atmost
from netx.eco.cut_dag import Library, emit, totalizer
from netx.eco.incumbent_resubstitution import _packed_signature
from netx.eco.incumbent_resynthesis import Program, Ref
from netx.eco.joint_resubstitution import _gate
from netx.eco.npn_rewire import _probe_all
from netx.eco.patch_artifact import logical
from netx.eco.word_rewire import _binary_signature_matches
from netx.sat.engine import Cnf, dimacs_sha256
from netx.verify.raw_eco import named_scalar_graph, scalar_graph
from netx.verify.source_patch import verify


FIXED = {
    'test11': (),
    'test12': ('sel_prim[18]', 'prim_out[29]'),
}
ELIDED = {'test12': ('prim_out[30]',)}


def _input_patterns(inputs):
    width = len(inputs)
    if not 6 <= width <= 19:
        raise ValueError('exhaustive input width outside the benchmark limit')
    lanes = 1 << (width - 6)
    indices = np.arange(lanes, dtype=np.uint64)
    patterns = []
    for index in range(width):
        if index < 6:
            lane = sum(1 << value for value in range(64) if value >> index & 1)
            patterns.append(np.full(lanes, lane, dtype=np.uint64))
        else:
            patterns.append(np.uint64(0) - ((indices >> (index - 6)) & 1))
    return lanes, dict(zip(inputs, patterns, strict=True))


def _baseline_signatures(original, physical, revised, support):
    inputs = [pin for word in original.in_words for pin in word.bits]
    revised_inputs = {w.name: w for w in revised.in_words}
    revised_inputs = [pin for word in original.in_words for pin in revised_inputs[word.name].bits]
    lanes, samples = _input_patterns(inputs)
    original_values = simulate(_probe_all(physical), samples, lanes)
    revised_values = simulate(revised, dict(zip(revised_inputs, samples.values(), strict=True)), lanes)
    values = {pin: _packed_signature(original_values[pin]) for pin in support}
    revised_outputs = {w.name: w.bits for w in revised.out_words}
    physical_outputs = {w.name: w.bits for w in physical.out_words}
    outputs = {}
    for word in original.out_words:
        pins = zip(word.bits, physical_outputs[word.name], revised_outputs[word.name], strict=True)
        for pin, base, expected in pins:
            outputs[pin] = (_packed_signature(original_values[base]), _packed_signature(revised_values[expected]))
    changes = {pin: before ^ after for pin, (before, after) in outputs.items() if before != after}
    event_mask, = set(changes.values())
    if event_mask.bit_count() != 1:
        raise ValueError('residual corrections do not share one input assignment')
    event = event_mask.bit_length() - 1
    return inputs, event, values, {pin: bool(after >> event & 1) for pin, (_, after) in outputs.items()}, sorted(changes)


def _patch_roots(program, targets, library):
    cache = {}
    nodes = {}

    def material(ref):
        if ref not in cache:
            if ref.space == 'old':
                cache[ref] = ('old', ref.net)
            elif ref.space == 'constant':
                cache[ref] = ('const', ref.net)
            else:
                if ref.space == 'new' and ref.net not in targets:
                    raise ValueError('retained logic depends on a detached patch target')
                gate = program.patch_nodes[ref]
                nodes[ref] = gate
                cache[ref] = library.gate(gate.kind, [material(r) for r in gate.inputs])
        return cache[ref]

    return {pin: material(Ref('new', pin)) for pin in targets}, nodes


def _library(library, fixed, signatures, outside):
    sites = sorted(set(signatures) - set(fixed))
    by_table = defaultdict(list)
    for pin in sites:
        by_table[signatures[pin]].append(pin)
    groups = {pin: {} for pin in sites}

    def add(pin, root):
        if root != ('old', pin) and root not in groups[pin]:
            groups[pin][root] = library.describe(pin, root)

    for root, table in [(('const', 0), 0), (('const', 1), outside)]:
        for pin in by_table.get(table, ()):
            add(pin, root)
    for donor, table in signatures.items():
        for pin in by_table.get(table, ()):
            add(pin, ('old', donor))
        for pin in by_table.get(table ^ outside, ()):
            add(pin, library.invert(('old', donor)))
    unary_count = sum(map(len, groups.values()))
    for table, (_, kind, a, b, negate_a, negate_b) in _binary_signature_matches(
            list(signatures), signatures, list(by_table), outside, lambda: None):
        atoms = [('old', a), ('old', b)]
        atoms = [library.invert(ref) if negate else ref for ref, negate in zip(atoms, (negate_a, negate_b), strict=True)]
        root = library.gate(kind, atoms)
        for pin in by_table[table]:
            add(pin, root)

    return groups, unary_count


def _query(net, library, fixed_plan, fixed_nodes, groups, inputs, event, expected, upper):
    cnf = Cnf()
    old = {pin: cnf.new_var() for pin in range(net.n_nets)}
    for value, pin in enumerate((net.const0, net.const1)):
        cnf.set_const(old[pin], bool(value))
    live = {pin: cnf.new_var() for pin in groups}
    fixed_literals = {ref: cnf.new_var() for ref in fixed_nodes}
    live.update({ref.net: lit for ref, lit in fixed_literals.items() if ref.space == 'new'})
    actual = old | live
    constants = [old[net.const0], old[net.const1]]

    def fixed_input(ref):
        if ref.space == 'old':
            return old[ref.net]
        if ref.space == 'constant':
            return constants[ref.net]
        return fixed_literals[ref]

    for index, pin in enumerate(inputs):
        cnf.set_const(old[pin], bool(event >> index & 1))
    for gate in net.gates:
        _gate(cnf, gate.kind, old[gate.out], [actual[pin] for pin in gate.ins])
    for ref, node in fixed_nodes.items():
        _gate(cnf, node.kind, fixed_literals[ref], [fixed_input(r) for r in node.inputs])
    for pin, value in expected.items():
        cnf.set_const(actual[pin], value)

    node_lits = {}

    def value(root):
        kind, index = root
        if kind == 'old':
            return old[index]
        if kind == 'const':
            return constants[index]
        if index not in node_lits:
            gate, args = library.nodes[index]
            terms = [value(ref) for ref in args]
            if gate == 'not':
                node_lits[index] = -terms[0]
            else:
                lit = node_lits[index] = cnf.new_var()
                _gate(cnf, gate, lit, terms)
        return node_lits[index]

    fixed_keys = {key: weight for option in fixed_plan for key, weight in library.cost_keys(option)}
    material = defaultdict(list)
    dependencies = defaultdict(list)
    choices = {}
    for pin, options in groups.items():
        flags = []
        for root, option in options.items():
            flag = cnf.new_var()
            choices[flag] = pin, root
            flags.append(flag)
            uses = value(root)
            cnf.add([-flag, -actual[pin], uses])
            cnf.add([-flag, actual[pin], -uses])
            for key, weight in library.cost_keys(option):
                if key not in fixed_keys:
                    if weight != 1:
                        raise ValueError('unexpected multi-unit optional gate')
                    material[key].append(flag)
            for donor in option['old_inputs']:
                dependencies[pin, donor].append(flag)
        _atmost(cnf, flags, 1)
        enabled = cnf.new_var()
        cnf.gate_or(enabled, flags)
        cnf.add([enabled, -actual[pin], old[pin]])
        cnf.add([enabled, actual[pin], -old[pin]])
        dependencies[pin, pin].append(-enabled)

    def union(flags):
        if len(flags) == 1:
            return flags[0]
        lit = cnf.new_var()
        cnf.gate_or(lit, flags)
        return lit

    material_lits = [union(flags) for flags in material.values()]
    edges = {pair: union(flags) for pair, flags in dependencies.items()}
    count = totalizer(cnf, material_lits, upper - sum(fixed_keys.values()) + 1)
    return cnf, choices, edges, count


def _cycle(net, fixed, fixed_nodes, groups, selected):
    def fanout_value(pin):
        if pin in fixed:
            return Ref('new', pin)
        return Ref('live' if pin in groups else 'old', pin)

    graph = {Ref('old', g.out): tuple(fanout_value(pin) for pin in g.ins) for g in net.gates}
    graph.update({ref: node.inputs for ref, node in fixed_nodes.items()})
    for pin in groups:
        donors = groups[pin][selected[pin]]['old_inputs'] if pin in selected else [pin]
        graph[Ref('live', pin)] = tuple(Ref('old', donor) for donor in donors)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        nodes = error.args[1]
        return [(site.net, donor.net) for donor, site in zip(nodes, nodes[1:]) if site.space == 'live']
    return []


def run(case, *, max_cycles=512):
    started = monotonic()
    folder, source_hashes, modules = load_originals(case)
    original, names = named_scalar_graph(modules['g1.v'])
    revised, _ = scalar_graph(modules['r2.v'])
    in_names = {logical(name): pin for pin, name in original.net_names.items()}
    fixed = tuple(in_names[name] for name in FIXED[case])
    expected = json.loads((FRAMEWORK / 'public-contest-results.json').read_text())['ICCAD2021-A']['rows']
    released = next(row for row in expected if row['case'] == case)
    text = read_exact(FRAMEWORK / 'artifacts/iccad2021-a' / f'{case}.v', released['netx_patch_sha256'])
    upper = released['netx_cost']
    program = Program(SimpleNamespace(g1=original, r2=revised), text)
    library = Library()
    fixed_roots, fixed_nodes = _patch_roots(program, fixed, library)
    fixed_plan = [library.describe(pin, root) for pin, root in fixed_roots.items()]
    if fixed:
        _, base, base_cost = emit(original, fixed_plan, library)
    else:
        base, base_cost = original, 0

    inputs, event, values, output, changes = _baseline_signatures(original, base, revised, sorted(names.values()))
    guard = values[in_names['w0']]
    if guard != 1 << event:
        raise ValueError('the authenticated case does not have the expected one-event guard')
    outside = ((1 << (1 << len(inputs))) - 1) ^ guard
    signatures = {pin: val & outside for pin, val in values.items()}
    upper_targets = [pin for pin in program.targets if original.net_names[pin] not in ELIDED.get(case, ())]
    upper_roots, _ = _patch_roots(program, upper_targets, library)
    upper_roots = {pin: root for pin, root in upper_roots.items() if pin not in fixed}
    groups, unary_count = _library(library, fixed, signatures, outside)
    if not all(root in groups[pin] for pin, root in upper_roots.items()):
        raise ValueError('released corrections are outside the enumerated bounded library')
    cnf, choices, edges, order = _query(
        original, library, fixed_plan, fixed_nodes, groups, inputs, event, output, upper)
    upper_text, _, upper_cost = emit(original, fixed_plan + [groups[pin][root] for pin, root in upper_roots.items()], library)
    proof = verify(folder / 'g1.v', folder / 'r2.v', upper_text, 120.)
    if proof['status'] != 'proved' or proof['source_sha256'] != source_hashes or upper_cost != upper:
        raise ValueError('upper-bound control did not pass the independent raw-source proof')

    upper_flags = [flag if upper_roots.get(pin) == root else -flag for flag, (pin, root) in choices.items()]
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        if not solver.solve([*upper_flags, -order[upper - base_cost]]):
            raise ValueError('positive control does not satisfy the encoded material model')
    cnf.set_const(order[upper - base_cost - 1], False)
    before_cycles = dimacs_sha256(cnf)
    cycles = []
    built = monotonic()
    candidate = None
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        while len(cycles) < max_cycles:
            sat = solver.solve()
            if sat is False:
                break
            model = set(solver.get_model())
            selected = {pin: root for flag, (pin, root) in choices.items() if flag in model}
            cycle = _cycle(original, fixed, fixed_nodes, groups, selected)
            if not cycle:
                artifact, _, cost = emit(original, fixed_plan + [groups[p][r] for p, r in selected.items()], library)
                check = verify(folder / 'g1.v', folder / 'r2.v', artifact, 120.)
                if check['status'] != 'proved' or check['source_sha256'] != source_hashes or cost >= upper:
                    raise ValueError('acyclic candidate failed independent verification')
                candidate = {'cost': cost, 'proof': check, 'patch_v': artifact}
                break
            clause = list(dict.fromkeys(-edges[edge] for edge in cycle))
            if not clause or any(-lit not in model for lit in clause):
                raise ValueError('cycle block does not match the active dependency model')
            solver.add_clause(clause)
            cnf.add(clause)
            cycles.append([[original.net_names[a], original.net_names[b]] for a, b in cycle])
        else:
            sat = None
    primary_seconds = monotonic() - built
    second_started = monotonic()
    independent = None
    if sat is False:
        with Kissat404(bootstrap_with=cnf.clauses) as solver:
            independent = solver.solve()
        if independent is not False:
            raise ValueError('independent solver did not reproduce the exclusion')
    independent_seconds = monotonic() - second_started if independent is not None else None
    return {
        'case': case, 'source_sha256': source_hashes, 'released_patch_sha256': released['netx_patch_sha256'],
        'upper_bound': upper, 'positive_control_artifact_sha256': proof['artifact_sha256'],
        'fixed_cost': base_cost, 'fixed_targets': list(FIXED[case]), 'assignments': 1 << len(inputs),
        'event': event, 'differing_outputs': [original.net_names[pin] for pin in changes],
        'named_donors': len(signatures), 'eligible_sites': len(groups), 'unary_and_constant_options': unary_count,
        'binary_options': len(choices) - unary_count, 'queried_cost': upper - 1,
        'initial_dimacs_sha256': before_cycles, 'dimacs_sha256': dimacs_sha256(cnf),
        'variables': cnf.nvars, 'clauses': len(cnf.clauses), 'structural_cycle_blocks': cycles,
        'solvers': [
            {'solver': 'Cadical300', 'satisfiable': sat, 'seconds': primary_seconds},
            {'solver': 'Kissat404', 'satisfiable': independent, 'seconds': independent_seconds},
        ],
        'python_sat_version': version('python-sat'),
        'status': 'restricted_optimum' if sat is False else 'proved_patch' if candidate else 'unknown',
        'candidate': candidate, 'seconds': monotonic() - started,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=FIXED, required=True)
    parser.add_argument('--out', type=Path, help='save the exact result receipt')
    parser.add_argument('--max-cycles', type=int, default=512)
    args = parser.parse_args()
    if not 1 <= args.max_cycles <= 4096:
        parser.error('max-cycles must be between 1 and 4096')
    report = run(args.case, max_cycles=args.max_cycles)
    result = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(result)
    print(result, end='')
    return 1 if report['status'] == 'unknown' else 0


if __name__ == '__main__':
    raise SystemExit(main())
