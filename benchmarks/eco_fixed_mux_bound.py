"""Reproduce the exact ICCAD 2021 test03 bound at the b[0] and b[1] cuts."""

import argparse
from importlib.metadata import version
from itertools import combinations
import json
from pathlib import Path
from time import monotonic

import numpy as np

from benchmarks.eco_control_basis_bound import CONTEXTS, FULL, SOLVERS, _decode, _query
from benchmarks.eco_cut_cap import load_originals
from benchmarks.public_artifacts import FRAMEWORK, read_exact
from netx.circuit.sim import pack_word_values, simulate
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.cut_dag import Library, emit
from netx.eco.incumbent_resubstitution import _packed_signature
from netx.eco.npn_rewire import _probe_all
from netx.sat.engine import dimacs_sha256
from netx.verify.raw_eco import named_scalar_graph, scalar_graph
from netx.verify.source_patch import verify


CASE = 'test03'
CUTS = ('b[0]', 'b[1]')
CAP = 10


def _word(values):
    return np.array([values], dtype=np.uint64)


def _witnesses(g1, r2, targets):
    # Enumerate clk, b[1:0], and b[7:6]. Hold the other inputs fixed.
    vectors = [
        {'a': 0, 'b': (i >> 1 & 3) | ((i >> 3 & 3) << 6), 'clk': i & 1, 'oe': 0, 'op': 1}
        for i in range(CONTEXTS)
    ]
    repairs = [v['b'] & 3 if v['clk'] else v['b'] >> 6 for v in vectors]
    wanted = {pin: sum((value >> index & 1) << i for i, value in enumerate(repairs))
              for index, pin in enumerate(targets)}

    def raw_inputs(graph):
        return {pin: value for word in graph.in_words
                for pin, value in pack_word_values(word, [v[word.name] for v in vectors], 1).items()}

    inputs = raw_inputs(g1)
    gold = simulate(r2, raw_inputs(r2), 1)
    ports = {word.name: word.bits for word in r2.out_words}
    output_pairs = [(left, right) for word in g1.out_words
                    for left, right in zip(word.bits, ports[word.name], strict=True)]
    for alternative in range(4):
        forced = {pin: _word(FULL if alternative >> i & 1 else 0) for i, pin in enumerate(targets)}
        actual = simulate(g1, inputs | forced, 1)
        mismatch = 0
        for left, right in output_pairs:
            mismatch |= int((actual[left] ^ gold[right])[0])
        expected_matches = sum((repair == alternative) << i for i, repair in enumerate(repairs))
        if FULL ^ (mismatch & FULL) != expected_matches:
            raise ValueError('raw G1/R2 did not uniquely determine the two repair values')
    if any((int(inputs[pin][0]) ^ value) & FULL == 0 for pin, value in wanted.items()):
        raise ValueError('the witness bank no longer forces both cuts')
    return vectors, inputs, wanted


def _old_drivers(g1, inputs, wanted):
    probed = _probe_all(g1)
    values = simulate(probed, inputs | {pin: _word(value) for pin, value in wanted.items()}, 1)
    dependencies = {pin: 0 for pin in (*g1.pis, g1.const0, g1.const1)}
    dependencies.update({pin: 1 << i for i, pin in enumerate(wanted)})
    for gate in probed.topo_gates():
        mask = 0
        for pin in gate.ins:
            mask |= dependencies[pin]
        dependencies[gate.out] = mask
    # A cut PI imported as *_in keeps its raw value. Its original fanouts
    # have already been marked as depending on the replacement.
    values.update({pin: inputs[pin] for pin in wanted})
    dependencies.update(dict.fromkeys(wanted, 0))
    tables = {pin: _packed_signature(values[pin]) & FULL for pin in g1.net_names}
    return tables, dependencies


def _phase(table):
    return min(table, FULL ^ table)


def _project(g1, tables, deps, early, late, wanted):
    # A late-cut dependency would close a cycle through either patch output.
    # Within a signed class, prefer the representative with fewer dependencies.
    old_inputs = set(g1.pis)
    ranked = sorted(tables, key=lambda pin: (deps[pin], pin not in old_inputs, g1.net_names[pin]))
    classes = {}
    for pin in ranked:
        if not deps[pin] & late and _phase(tables[pin]):
            classes.setdefault(_phase(tables[pin]), pin)
    donors = list(classes.values())

    def determines(selected, target):
        mapping = {}
        for i in range(CONTEXTS):
            key = tuple(tables[pin] >> i & 1 for pin in selected)
            value = wanted[target] >> i & 1
            if mapping.setdefault(key, value) != value:
                return False
        return True

    compatible = []
    for count in range(len(donors) + 1):
        for subset in combinations(donors, count):
            stable = [pin for pin in subset if not deps[pin]]
            if determines(stable, early) and all(determines(subset, pin) for pin in wanted):
                compatible.append(subset)
    if not compatible:
        raise ValueError('no donor subset determines both repairs on the selected inputs')
    mandatory = set.intersection(*(set(subset) for subset in compatible))
    return donors, compatible, [pin for pin in donors if pin in mandatory]


def _solve(engine, cnf):
    started = monotonic()
    with SOLVERS[engine](bootstrap_with=cnf.clauses) as solver:
        sat = solver.solve()
        model = set(solver.get_model()) if sat else None
    receipt = {'dimacs_sha256': dimacs_sha256(cnf), 'variables': cnf.nvars, 'clauses': len(cnf.clauses),
               'satisfiable': sat, 'seconds': monotonic() - started}
    return receipt, model


def run(engine, patch_path=None):
    folder, hashes, raw = load_originals(CASE)
    g1, _ = named_scalar_graph(raw['g1.v'])
    r2, _ = scalar_graph(raw['r2.v'])
    pins = {name: pin for pin, name in g1.net_names.items()}
    targets = tuple(pins[name] for name in CUTS)
    vectors, inputs, wanted = _witnesses(g1, r2, targets)
    tables, deps = _old_drivers(g1, inputs, wanted)

    def port(pin):
        return g1.net_names[pin] + ('_in' if pin in targets else '')

    signed_outputs = {_phase(value) for value in wanted.values()}
    if len(signed_outputs) != 2 or 0 in signed_outputs:
        raise ValueError('both target classes must require different gate outputs')

    orders = []
    for first, early in enumerate(targets):
        late = targets[1 - first]
        donors, compatible, mandatory = _project(g1, tables, deps, early, 1 << (1 - first), wanted)
        stable_classes = {_phase(tables[pin]) for pin in donors if not deps[pin]}
        all_classes = {_phase(tables[pin]) for pin in donors}
        if _phase(wanted[early]) in stable_classes or _phase(wanted[late]) in all_classes:
            raise ValueError('an acyclic output can now copy an old driver up to phase')
        floor = min(map(len, compatible))
        queries = []
        for gates in range(2, CAP - floor + 1):
            possible = [subset for subset in compatible if len(subset) <= CAP - gates]
            available = set().union(*possible)
            allowed = [pin for pin in donors if pin in available]
            # The donor subset check enforces the structural early-output
            # constraint. Omitting it inside SAT admits a superset of DAGs.
            cnf, _, _ = _query(gates, CAP, tables, allowed, mandatory, wanted)
            result, _ = _solve(engine, cnf)
            queries.append({'gates': gates, 'available': [port(pin) for pin in allowed], **result})
        orders.append({
            'first_cut': g1.net_names[early],
            'projected_donors': [{'port': port(pin), 'table': f'{tables[pin]:08x}',
                                  'depends_on_first_cut': bool(deps[pin])} for pin in donors],
            'compatible_subsets': [[port(pin) for pin in subset] for subset in compatible],
            'mandatory_donors': [port(pin) for pin in mandatory],
            'minimum_imports': floor,
            'queries': queries,
        })

    donors = [pin for pin in tables if port(pin) in orders[0]['mandatory_donors']]
    if len(donors) != 5 or any(deps[pin] for pin in donors):
        raise ValueError('the witness requires five stable original drivers')
    cnf, gates, outputs = _query(6, CAP + 1, tables, donors, donors, wanted)
    positive, model = _solve(engine, cnf)
    if model is None:
        raise ValueError('the positive control must be satisfiable')
    library = Library()
    roots = _decode(library, donors, gates, outputs, model)
    text, _, cost = emit(g1, [library.describe(pin, root) for pin, root in roots.items()], library)

    def prove(patch, patch_cost):
        proof = verify(folder / 'g1.v', folder / 'r2.v', patch, 120.)
        if proof['status'] != 'proved' or proof['source_sha256'] != hashes or patch_cost != CAP + 1:
            raise ValueError('cost-11 patch failed independent original-source proof')
        return {'cost': patch_cost, 'proof': proof}

    positive.update(prove(text, cost))
    report = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())
    incumbent = next(row for row in report['ICCAD2021-A']['rows'] if row['case'] == CASE)
    released = read_exact(FRAMEWORK / 'artifacts/iccad2021-a/test03.v', incumbent['netx_patch_sha256'])
    published = prove(released, eco_patch_cost(released)['cost'])
    if patch_path:
        patch_path.write_text(text)
    excluded = all(row['satisfiable'] is False for order in orders for row in order['queries'])
    return {'schema': 'netx.eco.fixed-cut-mux-bound.v1', 'case': CASE, 'cuts': list(CUTS),
            'max_cost': CAP, 'minimum_cost': CAP + 1 if excluded else None,
            'source_sha256': hashes, 'solver': engine, 'python_sat_version': version('python-sat'),
            'witnesses': vectors, 'target_tables': {g1.net_names[p]: f'{v:08x}' for p, v in wanted.items()},
            'named_original_drivers': len(tables), 'minimum_gate_slots': len(signed_outputs),
            'orders': orders, 'positive_control': positive, 'released_patch': published}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--solver', choices=SOLVERS, default='Cadical300')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--patch', type=Path, help='write the independently proved cost-11 control')
    args = parser.parse_args()
    report = run(args.solver, args.patch)
    encoded = json.dumps(report, indent=2) + '\n'
    if args.out:
        args.out.write_text(encoded)
    else:
        print(encoded, end='')
    return 0 if report['minimum_cost'] == CAP + 1 else 1


if __name__ == '__main__':
    raise SystemExit(main())
