"""Replay exact material synthesis for fixed phase frontiers on ICCAD2021 test14."""

import argparse
from itertools import combinations
import json
from pathlib import Path
from time import monotonic

import numpy as np
from pysat.card import CardEnc, EncType
from pysat.solvers import Cadical300, Kissat404

from benchmarks.eco_cut_cap import load_originals
from benchmarks.public_artifacts import FRAMEWORK, read_exact
from netx.circuit.sim import simulate
from netx.eco.control_phase import _phase_root
from netx.eco.cut_dag import Library, emit, totalizer, truth_template
from netx.eco.iccad21 import Case2021
from netx.eco.incumbent_resynthesis import Program
from netx.eco.npn_rewire import _probe_all
from netx.eco.patch_artifact import apply, logical
from netx.eco.shared_program import TRUTHS
from netx.sat.engine import Cnf, dimacs_sha256
from netx.sat.equiv import equivalent
from netx.verify.source_patch import verify


ROOTS = ('z[31]', 'n_120', 'netx_patch_83', 'netx_patch_84', 'netx_patch_85')
BASIS = ('shiftCnt[1]', 'shiftCnt[2]', 'shiftCnt[3]', 'shiftCnt[4]', 'a[31]')
CONTEXTS = 1 << len(BASIS)
FULL = (1 << CONTEXTS) - 1
INPUT_TABLES = {
    'z[31]': 0x00f2ff0d,
    'n_120': 0x0f0fffff,
    'n_136': 0xd0d0d0d0,
    'n_105': 0x88888888,
    'z[15]': 0xf200f200,
}
INPUT_DELTAS = ('n_136', 'n_105', 'z[15]', 'n_64')
SOLVERS = {'Cadical300': Cadical300, 'Kissat404': Kissat404}


def _closure(netlist, basis, cuts=()):
    """Collect closed values and mark old drivers downstream of rewritten fanouts."""
    closed = set(basis) | {netlist.const0, netlist.const1}
    changed = set(cuts)
    for gate in netlist.topo_gates():
        if all(pin in closed for pin in gate.ins):
            closed.add(gate.out)
        if any(pin in changed for pin in gate.ins):
            changed.add(gate.out)
    return closed, changed


def _tables(case, text, program):
    original = case.g1
    names = {logical(name): net for net, name in original.net_names.items()}
    basis = [names[name] for name in BASIS]
    composed, mapping = apply(original, text, return_mapping=True)
    patch_pins = {logical(name): net for net, name in program.patch.net_names.items()}
    roots = {name: patch_pins[name] for name in ROOTS}
    closed, changed = _closure(original, basis, program.targets)
    # A cut's old driver can be used when its fanins remain stable, including
    # when the cut itself is represented as the distinct new patch output.
    changed_drivers = {g.out for g in original.gates if any(pin in changed for pin in g.ins)}
    legal = [net for net in original.net_names if net in closed and net not in changed_drivers]
    composed_closed, _ = _closure(composed, basis)
    if any(mapping[pin] not in composed_closed for pin in roots.values()):
        raise ValueError('a selected original cone root depends on data outside the five-bit basis')
    composed.pos = list(dict.fromkeys([*composed.pos, *legal, *(mapping[p] for p in roots.values())]))
    if hasattr(composed, '_topo_cache'):
        del composed._topo_cache
    values = {bit: np.zeros(1, dtype=np.uint64) for bit in composed.pis}
    for index, bit in enumerate(basis):
        values[bit][0] = sum((context >> index & 1) << context for context in range(CONTEXTS))
    values = {net: int(row[0]) & FULL for net, row in simulate(composed, values, 1).items()}
    canonical = {}
    for bit in [*basis, *legal]:
        table = values[bit]
        if table not in (0, FULL):
            canonical.setdefault(min(table, FULL ^ table), bit)
    wanted = {program.patch_ref(pin): values[mapping[pin]] for pin in roots.values()}
    classes = {min(table, FULL ^ table) for table in wanted.values()}
    if (len(classes) != len(roots) or 0 in classes or classes & canonical.keys()
            or basis[0] not in canonical.values()):
        raise ValueError('the known minimum gate count or retained import no longer holds')
    return values, list(canonical.values()), basis[0], wanted


def _query(slots, cap, values, donors, mandatory, wanted):
    mandatory = {mandatory} if isinstance(mandatory, int) else set(mandatory)
    cnf = Cnf()
    one = cnf.new_var()
    cnf.set_const(one, True)
    inputs = [[one if values[bit] >> lane & 1 else -one for lane in range(CONTEXTS)] for bit in donors]
    gates = [[cnf.new_var() for _ in range(CONTEXTS)] for _ in range(slots)]
    operands = inputs + gates
    uses = [[] for _ in operands]
    choices, outputs = [], {}

    def exactly_one(flags):
        encoded = CardEnc.equals(flags, 1, top_id=cnf.nvars, encoding=EncType.seqcounter)
        cnf.nvars = encoded.nv
        cnf.clauses.extend(encoded.clauses)

    for index, output in enumerate(gates):
        row = []
        for left, right in combinations(range(len(donors) + index), 2):
            for table in TRUTHS:
                flag = cnf.new_var()
                row.append((flag, left, right, table))
                uses[left].append(flag)
                uses[right].append(flag)
                pins = zip(operands[left], operands[right], output, strict=True)
                for a, b, z in pins:
                    for pattern in range(4):
                        cnf.add([-flag, -a if pattern & 1 else a, -b if pattern & 2 else b,
                                 z if table >> pattern & 1 else -z])
        exactly_one([option[0] for option in row])
        choices.append(row)

    for root, table in wanted.items():
        options = []
        for index, signals in enumerate(gates):
            for negated in (False, True):
                flag = cnf.new_var()
                options.append((flag, len(donors) + index, negated))
                uses[len(donors) + index].append(flag)
                for lane, value in enumerate(signals):
                    cnf.add([-flag, value if bool(table >> lane & 1) ^ negated else -value])
        exactly_one([option[0] for option in options])
        outputs[root] = options

    for seen in uses[len(donors):]:
        cnf.add(seen)
    used = []
    for donor, seen in zip(donors, uses[:len(donors)], strict=True):
        flag = cnf.new_var()
        if donor in mandatory:
            cnf.set_const(flag, True)
        else:
            cnf.gate_or(flag, seen)
        used.append(flag)
    bound = cap - slots
    counts = totalizer(cnf, used, bound + 1)
    if bound < len(counts):
        cnf.set_const(counts[bound], False)
    return cnf, choices, outputs


def _decode(library, donors, choices, outputs, model):
    refs = [('old', bit) for bit in donors]
    for row in choices:
        _, left, right, table = next(option for option in row if option[0] in model)
        refs.append(library.instantiate(truth_template(table, 2), [refs[left], refs[right]]))
    roots = {}
    for root, options in outputs.items():
        _, index, negated = next(option for option in options if option[0] in model)
        roots[root] = library.invert(refs[index]) if negated else refs[index]

    return roots


def _rewrite(case, program, donors, choices, outputs, model):
    library = Library()
    roots = _decode(library, donors, choices, outputs, model)

    def build(ref):
        if ref in roots:
            return roots[ref]
        if ref.space == 'old':
            return ('old', ref.net)
        if ref.space == 'constant':
            return ('const', ref.net)
        node = program.patch_nodes[ref]
        return library.gate(node.kind, [build(arg) for arg in node.inputs])

    patch = [library.describe(target, build(program.patch_ref(pin)))
             for pin, target in program.outputs.items()]
    return emit(case.g1, patch, library)


def _input_tables(case, names, basis):
    # The old sign driver is complemented before the optional control roots.
    # Old named drivers with incoming paths from those roots are inadmissible.
    g1 = case.g1
    dynamic = {names[n] for n in (*INPUT_TABLES, 'n_64')}
    closed, changed = _closure(g1, basis, dynamic)
    changed_drivers = {gate.out for gate in g1.gates if any(pin in changed for pin in gate.ins)}
    legal = [pin for pin in g1.net_names if pin in closed and pin not in changed_drivers]
    library = Library()
    sign = library.describe(basis[-1], library.invert(('old', basis[-1])))
    _, graph, _ = emit(g1, [sign], library)
    physical_closed, _ = _closure(graph, basis)
    if not set(legal) <= physical_closed:
        raise ValueError('a selected donor is data-dependent after the retained sign repair')
    inputs = {pin: np.zeros(1, dtype=np.uint64) for pin in graph.pis}
    for index, pin in enumerate(basis):
        inputs[pin][0] = sum((context >> index & 1) << context for context in range(CONTEXTS))
    values = {pin: int(row[0]) & FULL for pin, row in simulate(_probe_all(graph), inputs, 1).items()}
    canonical = {}
    for pin in [*basis, *legal]:
        table = values[pin]
        if table not in (0, FULL):
            canonical.setdefault(min(table, FULL ^ table), pin)
    mandatory = (basis[0], basis[-1])
    classes = {min(table, FULL ^ table) for table in INPUT_TABLES.values()}
    if (len(classes) != len(INPUT_TABLES) or 0 in classes or classes & canonical.keys()
            or not set(mandatory) <= set(canonical.values())
            or {names[name] for name in INPUT_DELTAS} & set(canonical.values())):
        raise ValueError('the input frontier cost or minimum gate count no longer holds')
    return values, list(canonical.values()), mandatory, INPUT_TABLES


def _input_rewrite(case, names, basis, library, roots):
    graph = case.g1
    data = next(word for word in graph.in_words if word.name == 'a')
    patch = [library.describe(pin, library.invert(('old', pin))) for pin in data.bits]
    repairs = {**roots, 'n_64': ('old', basis[0])}
    for name in INPUT_DELTAS:
        repairs[name] = library.gate('xor', [('old', names[name]), repairs[name]])
    patch.extend(library.describe(names[name], root) for name, root in repairs.items())
    # The 32 imports and four independent old-driver XORs cost 40.
    # Source a[31] is already charged in the local material query.
    outside_cost = len(data.bits) + 2 * len(INPUT_DELTAS) - 1
    return emit(graph, patch, library), outside_cost


def run(slots, cap, output, *, frontier='outputs', solver_name='Cadical300'):
    source, hashes, _ = load_originals('test14')
    report = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())
    incumbent = next(r for r in report['ICCAD2021-A']['rows'] if r['case'] == 'test14')
    stamp = incumbent['netx_patch_sha256']
    text = read_exact(FRAMEWORK / 'artifacts/iccad2021-a/test14.v', stamp)
    case = Case2021(str(source))
    if frontier == 'inputs':
        names = {logical(name): pin for pin, name in case.g1.net_names.items()}
        basis = [names[name] for name in BASIS]
        values, donors, mandatory, wanted = _input_tables(case, names, basis)
        seed_lib = Library()
        expressions = {name: _phase_root(seed_lib, basis, table) for name, table in wanted.items()}
        (seed, _, seed_cost), outside_cost = _input_rewrite(case, names, basis, seed_lib, expressions)
        seed_raw = verify(source / 'g1.v', source / 'r2.v', seed, 120.)
        if seed_raw['status'] != 'proved' or seed_raw['source_sha256'] != hashes:
            raise ValueError('the installed input-frontier seed did not match original G1/R2')
    else:
        program = Program(case, text)
        values, donors, mandatory, wanted = _tables(case, text, program)
    cnf, choices, outputs = _query(slots, cap, values, donors, mandatory, wanted)
    started = monotonic()
    with SOLVERS[solver_name](bootstrap_with=cnf.clauses) as solver:
        if solver_name == 'Cadical300':
            solver.conf_budget(1_250_000 if frontier == 'inputs' else 750_000)
            verdict = solver.solve_limited()
        else:
            verdict = solver.solve()
        model = set(solver.get_model()) if verdict is True else set()
    result = {
        'case': 'test14', 'source_sha256': hashes, 'incumbent_sha256': stamp,
        'scope': 'fixed patch cuts and fixed functions at the named control/sign roots',
        'roots': list(ROOTS), 'basis': list(BASIS),
        'donors': [case.g1.net_names[bit] for bit in donors], 'truth_tables': list(wanted.values()),
        'scope_material_cap': cap, 'binary_slots': slots, 'dimacs_sha256': dimacs_sha256(cnf),
        'variables': cnf.nvars, 'clauses': len(cnf.clauses), 'solver': solver_name,
        'status': 'sat' if verdict is True else 'excluded' if verdict is False else 'unknown',
        'seconds': monotonic() - started,
    }
    if frontier == 'inputs':
        result.update(frontier=frontier, roots=list(INPUT_TABLES),
                      scope='fixed complement of all 32 data inputs and fixed control/sign functions',
                      retained_imports=[case.g1.net_names[pin] for pin in mandatory],
                      outside_material_cost=outside_cost, complete_cost_cap=outside_cost + cap,
                      verified_seed_cost=seed_cost, verified_seed_sha256=seed_raw['artifact_sha256'])
    else:
        result['retained_import'] = case.g1.net_names[mandatory]
    if verdict is True:
        if frontier == 'inputs':
            library = Library()
            roots = _decode(library, donors, choices, outputs, model)
            (candidate, applied, cost), _ = _input_rewrite(case, names, basis, library, roots)
            if cost > outside_cost + cap:
                raise ValueError('input-frontier cost differs from the encoded cap')
        else:
            candidate, applied, cost = _rewrite(case, program, donors, choices, outputs, model)
        raw = verify(source / 'g1.v', source / 'r2.v', candidate, 120.)
        if raw['status'] != 'proved' or raw['source_sha256'] != hashes or not equivalent(applied, case.r2):
            raise ValueError('independent whole-source proof failed for the synthesized cone')
        (output / 'candidate.v').write_text(candidate)
        result.update(candidate_cost=cost, candidate_sha256=raw['artifact_sha256'], raw_status=raw['status'])
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--slots', type=int, choices=range(5, 13), required=True)
    parser.add_argument('--cost', type=int, choices=(12, 13), required=True)
    parser.add_argument('--frontier', choices=('outputs', 'inputs'), default='outputs')
    parser.add_argument('--solver', choices=SOLVERS, default='Cadical300')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    retained = 2 if args.frontier == 'inputs' else 1
    if args.slots + retained > args.cost:
        parser.error('the scope cap must cover the binary slots and retained imports')
    args.out.mkdir(parents=True, exist_ok=True)
    result = run(args.slots, args.cost, args.out, frontier=args.frontier, solver_name=args.solver)
    report = json.dumps(result, indent=2) + '\n'
    (args.out / 'result.json').write_text(report)
    print(report, end='')
    return int(result['status'] == 'unknown')


if __name__ == '__main__':
    raise SystemExit(main())
