"""Raw-source lower bounds for ECO repair material."""

from collections import defaultdict
from contextlib import ExitStack
from hashlib import sha256
import json
from pathlib import Path
from random import Random
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from netx.circuit.sim import pack_word_values, simulate, sim_words
from netx.eco.shared_program import encode, selectors
from netx.sat import dimacs_replay
from netx.sat.engine import Cnf, SatSolver, Tseitin, dimacs_sha256
from netx.sat.equiv import _shared_pi
from netx.verify.raw_eco import named_scalar_graph, port_bits, raw_module, scalar_graph
from netx.verify.source_patch import _interface


def validate_sample(sample, ports):
    if set(sample) != set(ports) or any(
        type(value) is not int or not 0 <= value < 1 << len(ports[name])
        for name, value in sample.items()
    ):
        raise ValueError('invalid original PI sample')


def material_family(cost, imports):
    if not 1 <= cost <= 6 or not 1 <= imports <= cost:
        raise ValueError('choose a cost in 1..6 and an import partition between one and that cost')
    # With one old driver every Boolean gate can be folded into a signed
    # copy or literal. With two, price any used two-input truth table once.
    gates = 0 if imports == 1 else cost - imports
    return gates, imports >= 3 and gates >= 2


def _require_output_cones(cnf, source, named, program):
    consumers = defaultdict(set)
    old = {bit: cnf.new_var() for bit in (*source.pis, *source.driver_map())}
    live = {bit: cnf.new_var() for bit in old}
    imported = {bit: [row[i] for row in program['sources']] for i, bit in enumerate(named)}
    for gate in source.gates:
        for pin in gate.ins:
            consumers[pin].add(gate.out)
    cuts = program['selected']
    for bit in live:
        direct = live[bit]
        if bit in cuts:
            direct = cnf.new_var()
            cnf.gate_and(direct, [live[bit], -cuts[bit]])
            cnf.add([-cuts[bit], live[bit]])
            for flag, label in zip(program['local'][bit], program['labels'], strict=True):
                if label[0] == 'source' and label[2] == 0:
                    cnf.add([-flag, -imported[bit][label[1]]])
        cnf.gate_or(old[bit], [direct, *imported.get(bit, ())])
        if bit in source.pos:
            cnf.set_const(live[bit], True)
        else:
            cnf.gate_or(live[bit], [old[user] for user in sorted(consumers[bit])])


class MaterialQuery:
    """Shared exact CNF builder for benchmark and application readback."""

    def __init__(self, source, goal, named, cap, imports, max_cuts, ports, check=lambda: None):
        self.cnf = Cnf()
        self.check = check
        self.source, self.goal, self.named, self.ports = source, goal, named, ports
        self.gates, self.cascade = material_family(cap, imports)
        self.program = selectors(self.cnf, source, named, named, imports, self.gates, cap, check,
                                 max_repairs=max_cuts or len(named), cascade=self.cascade)
        if imports > 1:
            for active in self.program['source_enabled']:
                self.cnf.set_const(active, True)
        _require_output_cones(self.cnf, source, named, self.program)
        self.zero = self.cnf.new_var()
        self.cnf.set_const(self.zero, False)
        self.rows = []
        self.seen = set()
        self.required = set()
        self.drivers = source.driver_map()
        self.point = {bit: 1 << index for index, bit in enumerate(named)}
        self.cone = dict(self.point)
        for gate in source.topo_gates():
            reach = self.point.get(gate.out, 0)
            for pin in gate.ins:
                reach |= self.cone.get(pin, 0)
            self.cone[gate.out] = reach

    def add(self, sample, sink=None):
        self.check()
        validate_sample(sample, self.ports)
        key = tuple(sorted(sample.items()))
        if key in self.seen:
            return False
        cnf = self.cnf if sink is None else sink
        inputs = {bit: (-self.zero if sample[word.name] >> i & 1 else self.zero)
                  for word in self.source.in_words for i, bit in enumerate(word.bits)}
        repaired = encode(cnf, self.program, inputs, self.source, self.named, self.named, self.check)
        expected = sim_words(self.goal, {name: [value] for name, value in sample.items()})
        pending = []
        for word in self.source.out_words:
            for i, bit in enumerate(word.bits):
                value = bool(expected[word.name][0] >> i & 1)
                cnf.set_const(repaired[bit], value)
                pending.append((bit, value, 0))
        self._path_clauses(cnf, sample, pending)
        self.seen.add(key)
        self.rows.append(sample)
        return True

    def _path_clauses(self, cnf, sample, pending):
        """A differing output must change on each of its controlling paths."""
        inputs = {bit: value for word in self.source.in_words
                  for bit, value in pack_word_values(word, [sample[word.name]], 1).items()}
        original = simulate(self.source, inputs, 1)
        seen = set()
        while pending:
            bit, value, bypass = pending.pop()
            state = (bit, value, bypass)
            if state in seen or (int(original[bit][0]) & 1) == value:
                continue
            seen.add(state)
            eligible = self.cone.get(bit, 0) | bypass
            if eligible not in self.required:
                self.required.add(eligible)
                cnf.add([self.program['selected'][point] for point in self.named
                         if self.point[point] & eligible])
            gate = self.drivers.get(bit)
            if gate is None:
                continue
            kind = gate.kind
            if kind in ('nand', 'nor', 'not'):
                value = not value
            if kind in ('buf', 'not') or (kind in ('and', 'nand') and value) or (kind in ('or', 'nor') and not value):
                bypass |= self.point.get(bit, 0)
                pending.extend((pin, value, bypass) for pin in gate.ins)


def _miter(query, cost, imports):
    source, goal, named = query.source, query.goal, query.named
    enc = Tseitin()
    primary, old, new = _shared_pi(enc, source, goal)
    program = selectors(enc.cnf, source, named, named, imports, query.gates, cost,
                        query.check, max_repairs=len(named), cascade=query.cascade)
    repaired = encode(enc.cnf, program, old, source, named, named, query.check)
    expected = enc.encode(goal, new)
    outputs = {word.name: word.bits for word in goal.out_words}
    differences = []
    for word in source.out_words:
        for left, right in zip(word.bits, outputs[word.name], strict=True):
            flag = enc.cnf.new_var()
            enc.cnf.gate_xor2(flag, repaired[left], expected[right])
            differences.append(flag)
    enc.cnf.add(differences)
    return SatSolver(enc.cnf), program['choices'], primary


def _exclude(query, cost, imports):
    with ExitStack() as cleanup:
        learner = SatSolver(query.cnf)
        cleanup.callback(learner.close)
        checker = None
        conflicts = 12_000
        for _ in range(64):
            query.check()
            fitted = learner.solve(conflicts=conflicts)
            query.check()
            if fitted is False:
                return 'excluded', None
            if fitted is None:
                conflicts = min(4 * conflicts, 192_000)
                continue
            if len(query.rows) >= 256:
                return 'unknown', 'input sample limit'
            if checker is None:
                checker, choices, primary = _miter(query, cost, imports)
                cleanup.callback(checker.close)
            fixed = [flag if learner.value(sample_flag) else -flag
                     for flag, sample_flag in zip(choices, query.program['choices'], strict=True)]
            different = checker.solve(fixed, conflicts=conflicts)
            query.check()
            if different is False:
                return 'unknown', 'this material partition contains a program that satisfies the symbolic miter'
            if different is None:
                conflicts = min(4 * conflicts, 192_000)
                continue
            witness = {word.name: sum(int(checker.value(primary[word.name, lane])) << lane
                                      for lane in range(word.width))
                       for word in query.source.in_words}
            if not query.add(witness, sink=learner):
                return 'unknown', 'symbolic miter repeated an existing input'
    return 'unknown', 'SAT refinement limit'


def _seed(source):
    rng = Random(72893)
    yield {word.name: 0 for word in source.in_words}
    yield {word.name: (1 << word.width) - 1 for word in source.in_words}
    for _ in range(16):
        yield {word.name: rng.getrandbits(word.width) for word in source.in_words}


def _replay_fields(query, fingerprint=None):
    samples = json.dumps(query.rows, sort_keys=True, separators=(',', ':')).encode()
    return {
        'sample_count': len(query.rows),
        'samples_sha256': sha256(samples).hexdigest(),
        'dimacs_sha256': dimacs_sha256(query.cnf) if fingerprint is None else fingerprint,
        'variables': query.cnf.nvars,
        'clauses': len(query.cnf.clauses),
    }


def prove(folder: Path, deadline: float, *, max_cost: int, imports=None, samples=None, solver='cegis'):
    """Exclude normalized scalar repairs from the exact original G1/R2 snapshots."""
    material_family(max_cost, 1 if imports is None else imports)
    groups = list(range(1, max_cost + 1)) if imports is None else [imports]
    report = {
        'status': 'unknown',
        'proof_kind': 'eco_material_cost_exclusion',
        'scope': 'complete_import_partition' if imports is None else 'single_import_partition',
        'patch_model': 'acyclic scalar primitive patches; two-state combinational semantics',
        'maximum_cost': max_cost,
        'partitions': [],
    }
    if solver == 'cegis':
        if not SatSolver.supports_conflict_budget():
            return dict(report, reason='bounded SAT solver unavailable; install netx[sat]')
        report['solver'] = 'CaDiCaL 1.9.5'
    else:
        report.update(solver=solver, sample_policy='fixed')
        if not dimacs_replay.available(solver):
            return dict(report, reason=f'{solver} is unavailable in the installed python-sat package')

    def time_left(stop=deadline):
        remaining = stop - monotonic()
        if remaining <= 0:
            raise TimeoutError('material-cost proof deadline')
        return remaining

    try:
        sources = {name: sha256((folder / name).read_bytes()).hexdigest()
                   for name in ('g1.v', 'r2.v')}
        report['source_sha256'] = sources
        with TemporaryDirectory(prefix='netx-eco-material-bound-') as work:
            modules = []
            for name in sources:
                scratch = Path(work) / name
                scratch.mkdir()
                modules.append(raw_module(folder / name, scratch, time_left)[0])
        left, right = modules
        if _interface(left) != _interface(right):
            raise ValueError('raw G1/R2 interface mismatch')
        source, named_map = named_scalar_graph(left)
        goal, _ = scalar_graph(right)
        named = list(named_map.values())
        ports = port_bits(left, 'input')
        if (not source.in_words or not source.out_words or not 1 <= len(named) <= 512
                or set(named) - (set(source.pis) | set(source.driver_map()))
                or max(len(source.gates), len(goal.gates)) > 4096):
            raise ValueError('outside the bounded complete material-cost model')

        report['original_named_sites'] = len(named)
        bank = list(_seed(source) if samples is None else samples)
        for row in bank:
            validate_sample(row, ports)
        for index, group in enumerate(groups):
            started = monotonic()
            stop = started + time_left() / (len(groups) - index)
            gates, cascade = material_family(max_cost, group)
            part = {
                'imports': [0, 1] if group == 1 else [group],
                'binary_root_slots': gates,
                'cascade': cascade,
                'status': 'unknown',
            }
            report['partitions'].append(part)
            try:
                query = MaterialQuery(source, goal, named, max_cost, group, None, ports,
                                      check=lambda: time_left(stop))
                for row in bank:
                    query.add(row)
                fingerprint = None
                if solver == 'cegis':
                    verdict, reason = _exclude(query, max_cost, group)
                else:
                    satisfiable, fingerprint, reason = dimacs_replay.replay(query.cnf, solver, query.check)
                    verdict = 'excluded' if satisfiable is False else 'unknown'
                    if satisfiable is True:
                        reason = 'the fixed sample bank admits a modeled program'
                bank = query.rows
                part.update(_replay_fields(query, fingerprint), status=verdict)
                if reason is not None:
                    part['reason'] = reason
            except TimeoutError as error:
                part['reason'] = str(error)
            part['seconds'] = monotonic() - started
        report['samples'] = bank
        if any(sha256((folder / name).read_bytes()).hexdigest() != stamp for name, stamp in sources.items()):
            return dict(report, partitions=[], reason='original inputs changed during the proof')
        if all(p['status'] == 'excluded' for p in report['partitions']):
            report['status'] = 'proved'
            if imports is None:
                report.update(excluded_max_cost=max_cost, lower_bound=max_cost + 1)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        report['reason'] = f'{type(error).__name__}: {error}'[:400]
    return report
