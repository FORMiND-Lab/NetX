"""Bounded ECO search for data-independent phase changes over a control word."""
from __future__ import annotations

import hashlib
import random
import time

import numpy as np

from .cut_dag import Library, emit, totalizer, truth_template
from .joint_resubstitution import _gate
from .partial_truth import reduce_variables
from .search_limits import validate_limits
from ..circuit.sim import pack_word_values, simulate
from ..domain.identity import digest
from ..sat.engine import Cnf, SatSolver


_LANE_MASK = np.uint64(0xffffffffffffffff)


def _profile(implementation, revised, control):
    """One packed lane per control value, with deterministic data probes."""
    data_words = [word for word in implementation.in_words if word.name != control.name]
    zeros = {word.name: 0 for word in data_words}
    probes = [zeros, {word.name: (1 << word.width) - 1 for word in data_words}]
    for word in data_words:
        probes.extend({**zeros, word.name: 1 << bit} for bit in range(word.width))
    rng = random.Random(1887)
    probes.extend({word.name: rng.getrandbits(word.width) for word in data_words}
                  for _ in range(64 - len(probes)))
    contexts = 1 << control.width
    vectors = {word.name: [probe[word.name] for probe in probes] * contexts for word in data_words}
    vectors[control.name] = [value for value in range(contexts) for _ in probes]
    before = _simulate_vectors(implementation, vectors, contexts)
    expected = _simulate_vectors(revised, vectors, contexts)
    revised_words = {word.name: word for word in revised.out_words}
    outputs = {bit: expected[other] for word in implementation.out_words
               for bit, other in zip(word.bits, revised_words[word.name].bits)}
    if len(outputs) != sum(word.width for word in implementation.out_words):
        return None
    phases = {}
    for bit, value in outputs.items():
        delta = before[bit] ^ value
        if np.any((delta != _LANE_MASK) & (delta != 0)):
            return None
        phases[bit] = sum(1 << index for index, lane in enumerate(delta) if lane == _LANE_MASK)
    return vectors, outputs, phases


def _simulate_vectors(netlist, vectors, contexts):
    packed = {bit: value for word in netlist.in_words
              for bit, value in pack_word_values(word, vectors[word.name], contexts).items()}
    return simulate(netlist, packed, contexts)


def _mismatches(applied, vectors, outputs, contexts):
    results = _simulate_vectors(applied, vectors, contexts)
    repaired = [bit for word in applied.out_words for bit in word.bits]
    mismatches = np.zeros(contexts, dtype=np.uint64)
    for bit, expected in zip(repaired, outputs.values(), strict=True):
        mismatches |= results[bit] ^ expected
    return mismatches


def _influence(gates, outputs):
    reach = {output: {output} for output in outputs}
    for gate in reversed(gates):
        for source in gate.ins:
            reach.setdefault(source, set()).update(reach.get(gate.out, ()))
    return reach


def _phase_root(library, controls, table):
    support, reduced = reduce_variables(controls, table)
    refs = [('old', bit) for bit in support]
    if len(refs) <= 4:
        return library.instantiate(truth_template(reduced, len(refs)), refs)
    lo = library.instantiate(truth_template(reduced & 0xffff, 4), refs[:4])
    hi = library.instantiate(truth_template(reduced >> 16, 4), refs[:4])
    return library.gate('or', [library.gate('and', [library.invert(refs[4]), lo]),
                               library.gate('and', [refs[4], hi])])


def _inline_driver(netlist, drivers, library, site, selected):
    """A small old driver can share raw imports with other patch functions."""
    pending = list(drivers[site].ins)
    internal = set()
    while pending:
        bit = pending.pop()
        if bit in selected:
            return ('old', site)
        if bit in drivers and bit not in internal:
            internal.add(bit)
            if len(internal) > 5:
                return ('old', site)
            pending.extend(drivers[bit].ins)
    pi_refs = {bit: ('old', bit) for bit in netlist.pis}
    return library.closed_copy(netlist, site, pi_refs, node_cap=6)


def _compile(netlist, program, controls):
    library = Library()
    drivers = netlist.driver_map()
    selected = {site for site, mask in program.items() if mask}
    if not selected:
        return None
    original, inlined = [], []
    for site in sorted(selected):
        delta = _phase_root(library, controls, program[site])
        ref = ('old', site)
        substitute = _inline_driver(netlist, drivers, library, site, selected) if site in drivers else ref
        original.append(library.describe(site, library.gate('xor', [ref, delta])))
        inlined.append(library.describe(site, library.gate('xor', [substitute, delta])))
    chosen = inlined if library.cost(inlined) <= library.cost(original) else original
    text, applied, cost = emit(netlist, chosen, library)
    candidate = {'status': 'candidate', 'whole_artifact_proved': False, 'patch_v': text,
                 'cost': cost, 'artifact_sha256': hashlib.sha256(text.encode()).hexdigest(),
                 'rewires': len(chosen)}
    return candidate, applied


def _refine(netlist, control, profile, max_targets, max_iterations, conflicts, check):
    vectors, outputs, phases = profile
    contexts = 1 << control.width
    full = (1 << contexts) - 1
    dynamic = {bit for bit, mask in phases.items() if mask not in (0, full)}
    if not dynamic:
        return None, {'queries': 0, 'reason': 'only fixed output phases found'}
    gates = netlist.topo_gates()
    reach = _influence(gates, outputs)
    sites = [gate.out for gate in gates
             if gate.out not in outputs and len(reach.get(gate.out, ())) > 1]
    sites.extend(bit for bit in outputs if bit in dynamic)
    cap = min(max_targets, len(sites))
    base = {bit: bool(mask & 1) for bit, mask in phases.items()}
    cnf = Cnf()
    one = cnf.new_var()
    cnf.set_const(one, True)
    toggles = [{site: cnf.new_var() for site in sites} for _ in range(contexts)]
    used = [cnf.new_var() for _ in sites]
    for site, flag in zip(sites, used):
        cnf.gate_or(flag, [row[site] for row in toggles])
    bounds = totalizer(cnf, used, cap + 1, check=check)
    trace = {'queries': 0, 'sites': len(sites), 'samples_added': 0, 'selected_sites': 0}
    seen = set()
    solver = SatSolver(cnf)

    def constrain(context, lane):
        check()
        if len(cnf.clauses) > 1_500_000:
            raise ValueError('phase search CNF clause bound')
        if (context, lane) in seen:
            raise ValueError('phase model disagrees with an encoded sample')
        seen.add((context, lane))
        sample = context * 64 + lane
        actual = {netlist.const0: -one, netlist.const1: one}
        for word in netlist.in_words:
            value = vectors[word.name][sample]
            actual.update({bit: one if value >> i & 1 else -one for i, bit in enumerate(word.bits)})
        for gate in gates:
            driver = solver.new_var()
            _gate(solver, gate.kind, driver, [actual[bit] for bit in gate.ins])
            if gate.out in toggles[context]:
                actual[gate.out] = solver.new_var()
                solver.gate_xor2(actual[gate.out], driver, toggles[context][gate.out])
            else:
                actual[gate.out] = driver
        for out, expected in outputs.items():
            solver.set_const(actual[out], bool(int(expected[context]) >> lane & 1) ^ base[out])
        trace['samples_added'] = len(seen)

    try:
        for context in range(contexts):
            for lane in (0, 1, 63):
                constrain(context, lane)
        bound = min(4, cap)
        while bound <= cap and trace['queries'] < max_iterations:
            check()
            if len(cnf.clauses) > 1_500_000:
                trace['reason'] = 'CNF clause bound reached'
                return None, trace
            trace['queries'] += 1
            result = solver.solve([-bounds[bound]] if bound < len(sites) else [], conflicts=conflicts)
            if result is False:
                bound += 1
                continue
            if result is None:
                continue
            masks = {site: sum(1 << i for i, row in enumerate(toggles) if solver.value(row[site]))
                     for site in sites}
            trace['selected_sites'] = sum(bool(mask) for mask in masks.values())
            for bit, inverted in base.items():
                if inverted:
                    masks[bit] = masks.get(bit, 0) ^ full
            compiled = _compile(netlist, masks, control.bits)
            if compiled is None:
                return None, trace
            candidate, applied = compiled
            mismatches = _mismatches(applied, vectors, outputs, contexts)
            if not np.any(mismatches):
                return candidate, trace
            for context, faults in enumerate(mismatches):
                if faults:
                    bits = int(faults)
                    constrain(context, (bits & -bits).bit_length() - 1)
        trace['reason'] = 'bounded phase search exhausted'
        return None, trace
    finally:
        solver.close()


def propose(case, *, budget_s=30., max_targets=12, max_iterations=64,
            max_candidates=4, conflicts=30_000):
    validate_limits('propose_control_phase', locals())
    deadline = time.monotonic() + budget_s
    old, revised = case.g1, case.r2
    candidates = {}
    traces = []
    scope = 'Complete control contexts with sampled data inputs, original G1/R2 only. Whole-source equivalence remains to be proved.'
    method = 'word-conditioned phase tables and shared internal phase cuts'

    def check():
        if time.monotonic() >= deadline:
            raise TimeoutError('control phase deadline')

    def add_candidate(item, control, stage, profile_id):
        item.update(control_word=control.name, control_width=control.width, search_stage=stage,
                    probe_digest=profile_id)
        candidates[item['artifact_sha256']] = item

    reason = None
    try:
        for field in ('in_words', 'out_words'):
            if {(w.name, w.width) for w in getattr(old, field)} != {(w.name, w.width) for w in getattr(revised, field)}:
                raise ValueError('control phase interface mismatch')
        if max(len(old.gates), len(revised.gates)) > 2000 or len(old.pos) > 128:
            raise ValueError('control phase circuit bound')
        input_width = sum(word.width for word in old.in_words)
        controls = [word for word in old.in_words
                    if 1 <= word.width <= 5 and 1 <= input_width - word.width <= 61]
        for control in sorted(controls, key=lambda word: -word.width)[:8]:
            check()
            profile = _profile(old, revised, control)
            if profile is None:
                continue
            vectors, outputs, phases = profile
            contexts = 1 << control.width
            profile_id = digest(vectors)
            direct = _compile(old, phases, control.bits)
            if direct is not None:
                item, applied = direct
                if not np.any(_mismatches(applied, vectors, outputs, contexts)):
                    add_candidate(item, control, 'public-output phases', profile_id)
            if SatSolver.supports_conflict_budget():
                candidate, info = _refine(old, control, profile, max_targets, max_iterations, conflicts, check)
                traces.append({'control_word': control.name, 'contexts': contexts, **info})
                if candidate is not None:
                    add_candidate(candidate, control, 'shared internal phases', profile_id)
    except (ValueError, TimeoutError) as error:
        reason = str(error)
    ranked = sorted(candidates.values(), key=lambda item: (item['cost'], item['artifact_sha256']))[:max_candidates]
    return {'status': 'candidate' if ranked else 'unknown', 'candidates': ranked, 'method': method,
            'scope': scope, 'proof_admission': False, 'traces': traces, 'reason': reason}
