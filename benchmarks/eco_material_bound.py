"""Bound original-source ECO patch cost by partitioning the imported drivers."""

from __future__ import annotations

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from time import monotonic

from benchmarks.eco_compact_pi_pair_bound import fingerprint
from benchmarks.eco_counterexample_replay import _patched
from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_exact_five_bound import SOLVERS
from benchmarks.eco_unit_lower_bound import _validate_sample
from benchmarks.public_artifacts import FRAMEWORK, read_exact
from netx.circuit.sim import pack_word_values, simulate, sim_words
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.shared_program import decode, encode, materialize, selectors
from netx.sat.engine import Cnf
from netx.sat.equiv import sample_differences
from netx.verify.raw_eco import named_scalar_graph, port_bits, scalar_graph
from netx.verify.source_patch import _interface, verify


def material_family(cost, imports):
    if not 4 <= cost <= 6 or not 1 <= imports <= cost:
        raise ValueError('choose a cost in 4..6 and an import partition between one and that cost')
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


class _RepairSamples:
    def __init__(self, source, goal, named, cap, imports, max_cuts, ports):
        self.cnf = Cnf()
        self.source, self.goal, self.named, self.ports = source, goal, named, ports
        self.gates, self.cascade = material_family(cap, imports)
        self.program = selectors(self.cnf, source, named, named, imports, self.gates, cap,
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

    def add(self, sample):
        _validate_sample(sample, self.ports)
        key = tuple(sorted(sample.items()))
        if key in self.seen:
            return False
        self.seen.add(key)
        self.rows.append(sample)
        inputs = {bit: (-self.zero if sample[word.name] >> i & 1 else self.zero)
                  for word in self.source.in_words for i, bit in enumerate(word.bits)}
        repaired = encode(self.cnf, self.program, inputs, self.source, self.named, self.named)
        expected = sim_words(self.goal, {name: [value] for name, value in sample.items()})
        pending = []
        for word in self.source.out_words:
            for i, bit in enumerate(word.bits):
                value = bool(expected[word.name][0] >> i & 1)
                self.cnf.set_const(repaired[bit], value)
                pending.append((bit, value, 0))
        self._path_clauses(sample, pending)
        return True

    def _path_clauses(self, sample, pending):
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
                self.cnf.add([self.program['selected'][point] for point in self.named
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


def _seed(case, source, goal, archive, hashes):
    if archive['sources_sha256'] != hashes:
        raise ValueError('archived assignments use different source snapshots')
    if case == 'test10':
        bank = json.loads((FRAMEWORK / 'eco-test10-witnesses-248.json').read_bytes())
        if bank['source_sha256'] != hashes:
            raise ValueError('test10 witness sources differ')
        rows = list(bank['initial_samples'])
        rows.extend(w['inputs'] for r in bank['candidates'] for w in r['counterexamples'])
        if sha256(_json(rows).encode()).hexdigest() != bank['sample_bank_sha256']:
            raise ValueError('test10 witness order or content differs')
        return rows
    rows = list(archive['samples'])
    rng = Random(72893)
    rows.extend({w.name: rng.getrandbits(w.width) for w in source.in_words} for _ in range(16))
    rows.extend(w['inputs'] for w in sample_differences(source, goal)['witnesses'])
    return rows


def _json(data):
    return json.dumps(data, indent=2) + '\n'


def _save(path, data):
    pending = path.with_suffix(path.suffix + '.tmp')
    pending.write_text(_json(data))
    pending.replace(path)


def search(case, cap, imports, max_cuts, solver_name, iterations, out):
    original, hashes, raw = load_originals(case)
    source, mapping = named_scalar_graph(raw['g1.v'])
    goal, _ = scalar_graph(raw['r2.v'])
    if _interface(raw['g1.v']) != _interface(raw['r2.v']):
        raise ValueError('G1/R2 public interface mismatch')
    named = list(mapping.values())
    archive = json.loads((FRAMEWORK / 'eco-unit-cost-lower-bounds.json').read_bytes())
    prior = next(r for r in archive['cases'] if r['case'] == case)
    official = json.loads((FRAMEWORK / 'public-contest-results.json').read_bytes())['ICCAD2021-A']['rows']
    incumbent = next(r for r in official if r['case'] == case)
    patch_sha = incumbent['netx_patch_sha256']
    patch = read_exact(FRAMEWORK / f'artifacts/iccad2021-a/{case}.v', patch_sha)
    above = verify(original / 'g1.v', original / 'r2.v', patch, 120.)
    if (above['status'] != 'proved' or above['artifact_sha256'] != patch_sha or above['source_sha256'] != hashes
            or eco_patch_cost(patch)['cost'] != incumbent['netx_cost'] or incumbent['netx_cost'] <= cap):
        raise ValueError('expected a strictly higher, independently proved incumbent')
    query = _RepairSamples(source, goal, named, cap, imports, max_cuts, port_bits(raw['g1.v'], 'input'))
    for row in _seed(case, source, goal, prior, hashes):
        query.add(row)
    cnf = query.cnf
    report = {'case': case, 'source_sha256': hashes, 'incumbent_cost': incumbent['netx_cost'],
              'incumbent_sha256': patch_sha, 'incumbent_proof': above['status'], 'maximum_cost': cap,
              'original_named_sites': len(named), 'maximum_cuts': max_cuts,
              'imports': [0, 1] if imports == 1 else [imports], 'binary_root_slots': query.gates,
              'cascade': query.cascade, 'solver': solver_name}
    started = monotonic()
    rounds = []
    for step in range(1, iterations + 1):
        info = {'iteration': step, 'variables': cnf.nvars, 'clauses': len(cnf.clauses),
                'sample_count': len(query.rows), 'dimacs_sha256': fingerprint(cnf),
                'samples_sha256': sha256(_json(query.rows).encode()).hexdigest(),
                'controlling_path_clauses': len(query.required)}
        _save(out / 'query.json', dict(report, **info))
        _save(out / 'samples.json', query.rows)
        print(json.dumps(dict(report, **info)), flush=True)
        with SOLVERS[solver_name](bootstrap_with=cnf.clauses) as solver:
            verdict = solver.solve()
            values = set(solver.get_model()) if verdict is True else set()
        if verdict is False:
            return dict(report, **info, status='excluded', rounds=rounds, seconds=monotonic() - started)
        if verdict is not True:
            return dict(report, **info, status='unknown', rounds=rounds, seconds=monotonic() - started)
        decoded = decode(query.program, _Model(values), named)
        text, _, modeled, _, _ = materialize(source, decoded)
        cost = eco_patch_cost(text)['cost']
        if cost != modeled or not 0 < cost <= cap:
            raise ValueError('emitted scalar patch cost differs from the model')
        proof = verify(original / 'g1.v', original / 'r2.v', text, 120.)
        if proof['source_sha256'] != hashes or proof['artifact_sha256'] != sha256(text.encode()).hexdigest():
            raise ValueError('independent verifier used different source or patch bytes')
        (out / f'candidate-{step}.v').write_text(text)
        candidate = dict(info, cost=cost, cuts=len(decoded['repairs']), proof=proof, program=decoded)
        rounds.append(candidate)
        if proof['status'] == 'proved':
            return dict(report, status='proved_patch', selected=candidate, rounds=rounds, seconds=monotonic() - started)
        physical, _ = _patched(raw['g1.v'], text)
        witnesses = sample_differences(physical, goal)['witnesses']
        candidate['counterexamples'] = [w for w in witnesses if query.add(w['inputs'])]
        _save(out / f'round-{step}.json', candidate)
        if not candidate['counterexamples']:
            break
        _save(out / 'refined-samples.json', query.rows)
    return dict(report, status='unknown', rounds=rounds, seconds=monotonic() - started)


class _Model:
    def __init__(self, variables):
        self.variables = variables

    def value(self, flag):
        return flag in self.variables


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case', choices=[f'test{i:02d}' for i in range(1, 15)], required=True)
    parser.add_argument('--cost', type=int, choices=(4, 5, 6), required=True)
    parser.add_argument('--imports', type=int, required=True)
    parser.add_argument('--max-cuts', type=int)
    parser.add_argument('--solver', choices=SOLVERS, default='Kissat404')
    parser.add_argument('--iterations', type=int, default=16)
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.imports <= args.cost:
        parser.error('imports must be between one and the cost cap')
    if not 1 <= args.iterations <= 64:
        parser.error('iterations must be in 1..64')
    if args.max_cuts is not None and not 1 <= args.max_cuts <= 512:
        parser.error('maximum cuts must be in 1..512')
    args.out.mkdir(parents=True, exist_ok=True)
    result = search(args.case, args.cost, args.imports, args.max_cuts, args.solver, args.iterations, args.out)
    _save(args.out / 'result.json', result)
    print(json.dumps({k: v for k, v in result.items() if k != 'rounds'}), flush=True)
    return 0 if result['status'] in ('excluded', 'proved_patch') else 1


if __name__ == '__main__':
    raise SystemExit(main())
