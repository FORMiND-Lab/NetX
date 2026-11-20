"""Audit cheaper projections of the released ICCAD 2021 A ECO patches."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
from random import Random
from time import monotonic

from pysat.card import CardEnc, EncType
from pysat.solvers import Cadical300, Kissat404

from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_unit_lower_bound import encode
from benchmarks.public_artifacts import FRAMEWORK
from netx.circuit.sim import sim_words
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.iccad21 import vid
from netx.sat.engine import Cnf, Tseitin
from netx.verify.raw_eco import gate_lanes, port_bits, scalar_graph
from netx.verify.source_patch import _interface, _resolve, verify


def project(patch, retained):
    """Keep the requested repairs and only the gate cones driving them."""
    outputs = {word.bits[0]: word.name for word in patch.out_words
               if word.bits[0] in retained}
    if not outputs or set(outputs) != set(retained):
        raise ValueError('projection must retain a nonempty subset of patch outputs')
    removed = {word.name for word in patch.out_words if word.bits[0] not in retained}
    needed, gates = patch.fanin_cone(list(outputs))
    inputs = {}
    for word in patch.in_words:
        bit = word.bits[0]
        if bit not in needed:
            continue
        name = word.name
        # Restore a bare original name when it is no longer a repair target.
        inputs[bit] = name[:-3] if name.endswith('_in') and name[:-3] in removed else name
    names = {**outputs, **inputs}
    reserved = set(names.values())
    if len(reserved) != len(names):
        raise ValueError('projected port names collide')
    ports = list(names.values())
    wires = []

    def ref(bit):
        if bit == patch.const0:
            return "1'b0"
        if bit == patch.const1:
            return "1'b1"
        if bit not in names:
            name = f'netx_project_{bit}'
            while name in reserved:
                name += '_'
            names[bit] = name
            reserved.add(name)
            wires.append(name)
        return vid(names[bit])

    # Unnamed instances avoid a name collision with any original identifier.
    body = [f'  {gate.kind} ({", ".join(map(ref, (gate.out, *gate.ins)))});'
            for gate in gates]
    lines = ['module top_eco(' + ', '.join(map(vid, ports)) + ');']
    lines += [f'  output {vid(name)};' for name in outputs.values()]
    lines += [f'  input {vid(name)};' for name in inputs.values()]
    lines += [f'  wire {vid(name)};' for name in wires]
    return '\n'.join([*lines, *body, 'endmodule', ''])


def sample_vectors(inputs):
    rng = Random(2021)
    names = sorted(inputs)
    zero = dict.fromkeys(names, 0)
    full = {name: (1 << len(inputs[name])) - 1 for name in names}
    rows = [zero, full]
    for name in names:
        for bit in range(len(inputs[name])):
            rows.extend(({**zero, name: 1 << bit},
                         {**full, name: full[name] ^ (1 << bit)}))
    rows.extend({name: rng.getrandbits(len(inputs[name])) for name in names}
                for _ in range(32))
    return [dict(row) for row in dict.fromkeys(tuple(row.items()) for row in rows)]


def projection_query(g1, r2, patch, samples):
    """Encode repaired fanouts and the old drivers read by patch imports."""
    if _interface(g1) != _interface(r2):
        raise ValueError('original public interfaces differ')
    lanes, bits, _ = gate_lanes(g1)
    outputs = port_bits(g1, 'output')
    inputs = port_bits(g1, 'input')
    targets = {word.name: _resolve(g1, word.name) for word in patch.out_words}
    if any(type(bit) is not int for bit in targets.values()) or len(set(targets.values())) != len(targets):
        raise ValueError('invalid or aliased repair targets')
    imports = {word.bits[0]: (targets[word.name[:-3]]
                              if word.name.endswith('_in') and word.name[:-3] in targets
                              else _resolve(g1, word.name)) for word in patch.in_words}
    patch_bits = {targets[word.name]: word.bits[0] for word in patch.out_words}
    cnf = Cnf()
    selected = {bit: cnf.new_var() for bit in patch.pos}
    cnf.add(list(selected.values()))
    # Cost of the emitted projection is one per used import or constant,
    # plus one wire and (arity - 2) for every retained-cone gate.
    cone, gates = patch.fanin_cone(patch.pos)
    needs = {bit: cnf.new_var() for bit in sorted(cone)}
    for bit, signal in selected.items():
        cnf.add([-signal, needs[bit]])
    units = [needs[bit] for bit in needs
             if bit in imports or bit in (patch.const0, patch.const1)]
    for gate in gates:
        for source in gate.ins:
            cnf.add([-needs[gate.out], needs[source]])
        for _ in range(len(gate.ins) - 1):
            unit = cnf.new_var()
            cnf.eq(unit, needs[gate.out])
            units.append(unit)

    gold = scalar_graph(r2)[0]
    vectors = {name: [sample[name] for sample in samples] for name in inputs}
    expected = sim_words(gold, vectors)
    for index, sample in enumerate(samples):
        old = {bit: cnf.new_var() for bit in ('0', '1', *bits)}
        cnf.set_const(old['0'], False)
        cnf.set_const(old['1'], True)
        for name, pins in inputs.items():
            for lane, bit in enumerate(pins):
                cnf.set_const(old[bit], bool(sample[name] & (1 << lane)))
        live = dict(old)
        for bit in patch_bits:
            live[bit] = cnf.new_var()
        encode(cnf, lanes, old, live)
        value = Tseitin(cnf).encode(patch, {pin: old[bit] for pin, bit in imports.items()})
        for bit, pin in patch_bits.items():
            switch, result = selected[pin], live[bit]
            for guard, operand in ((switch, old[bit]), (-switch, value[pin])):
                cnf.add([guard, -result, operand])
                cnf.add([guard, result, -operand])
        for name, pins in outputs.items():
            for lane, bit in enumerate(pins):
                cnf.set_const(live[bit], bool(expected[name][index] & (1 << lane)))
    return cnf, selected, units


def add_cost_cap(cnf, units, limit):
    budget = CardEnc.atmost(lits=units, bound=limit, top_id=cnf.nvars,
                            encoding=EncType.seqcounter)
    cnf.nvars = max(cnf.nvars, budget.nv)
    for clause in budget.clauses:
        cnf.add(clause)


def audit(case, output, timeout):
    started = monotonic()
    corpus, hashes, raw = load_originals(case)
    original = (FRAMEWORK / 'artifacts' / 'iccad2021-a' / f'{case}.v').read_text()
    source, golden = corpus / 'g1.v', corpus / 'r2.v'
    patch = parse_verilog_netlist(original)
    cost = eco_patch_cost(original)['cost']
    normalized = project(patch, patch.pos)
    baseline = verify(source, golden, normalized, timeout)
    if (baseline['status'] != 'proved' or baseline['source_sha256'] != hashes
            or baseline['artifact_sha256'] != sha256(normalized.encode()).hexdigest()):
        raise ValueError(f'projection identity failed for {case}: {baseline}')
    samples = sample_vectors(port_bits(raw['g1.v'], 'input'))
    cnf, selection, units = projection_query(raw['g1.v'], raw['r2.v'], patch, samples)
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        if not solver.solve(assumptions=list(selection.values())):
            raise ValueError(f'projection query excluded the independently verified full patch: {case}')
    add_cost_cap(cnf, units, cost - 1)
    fingerprint = cnf_fingerprint(cnf)
    row = {'case': case, 'source_sha256': hashes, 'incumbent_cost': cost,
           'incumbent_sha256': sha256(original.encode()).hexdigest(), 'cuts': len(selection),
           'full_projection_cost': eco_patch_cost(normalized)['cost'],
           'full_projection_proof': baseline, 'samples': len(samples),
           'cnf_variables': cnf.nvars, 'cnf_clauses': len(cnf.clauses),
           'dimacs_sha256': fingerprint, 'candidates': []}
    best = None
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        while solver.solve():
            model = set(solver.get_model())
            retained = [pin for pin, var in selection.items() if var in model]
            text = project(patch, retained)
            price = eco_patch_cost(text)['cost']
            if not price < cost:
                raise ValueError(f'projection cost encoding disagrees for {case}')
            proof = verify(source, golden, text, timeout)
            if proof.get('source_sha256') != hashes or proof['artifact_sha256'] != sha256(text.encode()).hexdigest():
                raise ValueError('candidate proof bound to different input')
            names = [patch.net_names[pin] for pin in retained]
            row['candidates'].append({'cost': price, 'retained': names, 'proof': proof})
            block = [-var if var in model else var for var in selection.values()]
            solver.add_clause(block)
            cnf.add(block)
            if proof['status'] == 'proved' and (best is None or price < best):
                output.mkdir(parents=True, exist_ok=True)
                (output / f'{case}.v').write_text(text)
                best = price
    with Kissat404(bootstrap_with=cnf.clauses) as second:
        if second.solve():
            raise ValueError(f'independent solver found an omitted projection for {case}')
    row['exhausted_dimacs_sha256'] = cnf_fingerprint(cnf)
    row['status'] = ('improved' if best is not None else
                     'unknown' if any(c['proof']['status'] != 'refuted' for c in row['candidates'])
                     else 'no_cheaper_projection')
    row['best_cost'] = cost if best is None else best
    row['seconds'] = monotonic() - started
    return row


def cnf_fingerprint(cnf):
    digest = sha256(f'p cnf {cnf.nvars} {len(cnf.clauses)}\n'.encode())
    for clause in cnf.clauses:
        digest.update((' '.join(map(str, clause)) + ' 0\n').encode())
    return digest.hexdigest()


def proof_signature(row):
    keys = ('case', 'source_sha256', 'incumbent_sha256', 'incumbent_cost',
            'cuts', 'samples', 'cnf_variables', 'cnf_clauses', 'dimacs_sha256',
            'exhausted_dimacs_sha256')
    signature = {key: row[key] for key in keys}
    signature['full_projection_sha256'] = row['full_projection_proof']['artifact_sha256']
    candidates = sorted((item['proof']['artifact_sha256'], item['cost'], item['retained'])
                        for item in row['candidates'])
    signature['candidate_count'] = len(candidates)
    signature['candidate_sha256'] = sha256(
        json.dumps(candidates, separators=(',', ':')).encode()).hexdigest()
    return signature


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cases = [f'test{index:02d}' for index in range(1, 15)]
    parser.add_argument('--case', choices=cases, action='append')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--proof-timeout', type=float, default=30.)
    parser.add_argument('--check-published', action='store_true',
                        help='check the fresh results against the published receipt')
    args = parser.parse_args()
    expected = None
    if args.check_published:
        receipt = FRAMEWORK / 'eco-cut-projection-results.json'
        document = json.loads(receipt.read_bytes())
        rows = document['cases']
        if (document['schema'] != 'netx.eco.cut-projection.v1'
                or [row['case'] for row in rows] != cases):
            raise ValueError('invalid published cut projection receipt')
        expected = {row['case']: row for row in rows}
    args.out.mkdir(parents=True, exist_ok=True)
    for case in args.case or cases:
        result = audit(case, args.out, args.proof_timeout)
        receipt = json.dumps(result, indent=2) + '\n'
        (args.out / f'{case}.json').write_text(receipt)
        if expected is not None and (result['status'] != 'no_cheaper_projection'
                or proof_signature(result) != expected[case]):
            raise ValueError(f'fresh cut projection proof differs for {case}')
        print(f"{case} {result['status']} cuts={result['cuts']} cost={result['best_cost']} "
              f"candidates={len(result['candidates'])} seconds={result['seconds']:.3f}", flush=True)


if __name__ == '__main__':
    main()
