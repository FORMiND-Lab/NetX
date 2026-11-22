"""Move one incumbent repair into the original graph under full-output care."""
from __future__ import annotations

from copy import copy, deepcopy
from hashlib import sha256
from itertools import chain, combinations
from time import monotonic

from netx.circuit.netlist import Gate, Netlist, Word
from netx.circuit.sim import pack_word_values, simulate
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.sat.engine import SatSolver, Tseitin
from netx.sat.equiv import _shared_pi, sample_differences

from .functional import _forward_reachable
from .joint_resubstitution import _FAMILY, _gate
from .npn_rewire import _probe_all
from .patch_artifact import apply, logical
from .patch_projection import project
from .word_rewire import patterns


def _replace_fanouts(original, projected, site):
    """Separate the new consumer value from the old driver and patch imports."""
    graph = copy(projected)
    free = graph.new_net()
    for attribute in ('_driver_map', '_topo_cache'):
        if hasattr(graph, attribute):
            delattr(graph, attribute)

    def rewire(pin):
        return free if pin == site else pin

    split = len(original.gates)
    graph.gates = [Gate(g.kind, g.out, tuple(map(rewire, g.ins)))
                   for g in projected.gates[:split]]
    graph.gates.extend(projected.gates[split:])
    graph.add_gate('buf', free, (site,))
    graph.out_words = [Word(w.name, list(map(rewire, w.bits)), False)
                       for w in projected.out_words]
    graph.pos = [pin for w in graph.out_words for pin in w.bits]
    return graph, free


def _extend(patch, target, kind, names, phases, constant):
    candidate = deepcopy(patch)
    target_bit = candidate.new_net(target)
    candidate.out_words.append(Word(target, [target_bit], False))
    candidate.pos.append(target_bit)
    for word in candidate.in_words:
        if word.name == target:
            word.name = target + '_in'
    inputs = {word.name: word.bits[0] for word in candidate.in_words}
    if len(inputs) != len(candidate.in_words):
        raise ValueError('old-driver import name collides with another original signal')
    args = []
    for name, phase in zip(names, phases, strict=True):
        if name not in inputs:
            pin = candidate.new_net(name)
            candidate.in_words.append(Word(name, [pin], True))
            candidate.pis.append(pin)
            inputs[name] = pin
        pin = inputs[name]
        if phase:
            inverse = candidate.new_net()
            candidate.add_gate('not', inverse, (pin,))
            pin = inverse
        args.append(pin)
    if constant is not None:
        args.append(candidate.get_const(constant))
    candidate.add_gate(kind, target_bit, tuple(args))
    return project(candidate, candidate.pos)


def _packed(values):
    return sum(int(word) << (64 * index) for index, word in enumerate(values))


def _gate_value(kind, args, mask):
    if kind in ('and', 'nand'):
        value = args[0] & args[1]
    elif kind in ('or', 'nor'):
        value = args[0] | args[1]
    elif kind in ('xor', 'xnor'):
        value = args[0] ^ args[1]
    else:
        value = args[0]
    return value ^ mask if kind in ('not', 'nand', 'nor', 'xnor') else value


def _sample_options(pool, budget, required, care, constants, family, check):
    for value in (0, 1):
        if int(value not in constants) <= budget and (care if value else 0) == required:
            yield 'buf', (), (), value
    for name, cost, value in pool:
        if cost <= budget:
            if value == required:
                yield 'buf', (name,), (False,), None
            if value ^ care == required:
                yield 'not', (name,), (False,), None
    if family != 'binary' or budget < 1:
        return
    for index, ((x, xc, a), (y, yc, b)) in enumerate(combinations(pool, 2)):
        if index % 512 == 0:
            check()
        if xc + yc + 1 <= budget:
            for kind, ap, bp in _FAMILY:
                args = a ^ (care if ap else 0), b ^ (care if bp else 0)
                if _gate_value(kind, args, care) == required:
                    yield kind, (x, y), (ap, bp), None


def _exact_options(graph, free, golden, options, donors, query):
    """Reuse a symbolic intervention and counterexamples at one physical cut."""
    enc = Tseitin()
    _, pi, gold_pi = _shared_pi(enc, graph, golden)
    value = enc.cnf.new_var()
    live = enc.encode(graph, pi, forced={free: value})
    toggled = enc.encode(graph, pi, forced={free: -value})
    expected = enc.encode(golden, gold_pi)
    reference = {word.name: word for word in golden.out_words}
    expected_pins = [pin for word in graph.out_words for pin in reference[word.name].bits]

    def difference(actual):
        differences = []
        for left, right in zip(graph.pos, expected_pins, strict=True):
            bit = enc.cnf.new_var()
            enc.cnf.gate_xor2(bit, actual[left], expected[right])
            differences.append(bit)
        result = enc.cnf.new_var()
        enc.cnf.gate_or(result, differences)
        return result

    wrong, wrong_toggled = difference(live), difference(toggled)
    solver = SatSolver(enc.cnf)
    try:
        # A witness on both interventions refutes every possible function here.
        if query(solver, [wrong, wrong_toggled], 'site') is True:
            return
        model_values = dict.fromkeys(donors, 0)
        required = mask = 0
        for kind, names, phases, constant in options:
            if constant is None:
                args = [model_values[name] ^ (mask if phase else 0)
                        for name, phase in zip(names, phases, strict=True)]
                if _gate_value(kind, args, mask) != required:
                    continue
                pins = [(-1 if phase else 1) * live[donors[name]]
                        for name, phase in zip(names, phases, strict=True)]
                result = solver.new_var()
                _gate(solver, kind, result, pins)
                unequal = solver.new_var()
                solver.gate_xor2(unequal, value, result)
                assumption = -unequal
            else:
                if (mask if constant else 0) != required:
                    continue
                assumption = value if constant else -value
            status = query(solver, [wrong, assumption], 'candidate')
            if status is False:
                yield kind, names, phases, constant
            elif status is True:
                bit = mask + 1
                mask |= bit
                if not solver.value(value):
                    required |= bit
                for name, pin in donors.items():
                    if solver.value(live[pin]):
                        model_values[name] |= bit
    finally:
        solver.close()


def propose(case, text, *, pool_cap, max_drops, max_iterations, family, budget_s):
    """Bounded relocation proposal. The caller proves any emitted artifact."""
    start = monotonic()
    deadline = start + budget_s
    old_cost = eco_patch_cost(text)['cost']
    original, golden = case.g1, case.r2
    graph = apply(original, text)
    patch = parse_verilog_netlist(text)
    original_drivers = original.driver_map()
    known = set(original.pis) | original_drivers.keys()
    names = {logical(name): pin for pin, name in original.net_names.items()
             if pin in known}
    reverse_names = {pin: name for name, pin in names.items()}
    output_names = {w.bits[0]: w.name for w in patch.out_words}
    candidates = {}
    stats = dict(subsets=0, skipped_projections=0, sites=0, site_queries=0,
                 candidate_queries=0, unknown_queries=0)

    def check():
        if monotonic() >= deadline:
            raise TimeoutError('relocation deadline')

    def query(solver, assumptions, purpose):
        check()
        if stats['site_queries'] + stats['candidate_queries'] >= max_iterations:
            raise TimeoutError('relocation SAT query cap')
        stats[purpose + '_queries'] += 1
        verdict = solver.solve(assumptions, conflicts=50_000)
        if verdict is None:
            stats['unknown_queries'] += 1
        return verdict

    def finish(reason):
        return {
            'ok': bool(candidates), 'status': 'candidate' if candidates else 'unknown',
            'candidates': sorted(candidates.values(), key=lambda x: (x['cost'], x['artifact_sha256'])),
            'incumbent_cost': old_cost, 'pool_cap': pool_cap,
            'original_target_count': len(output_names), 'seconds': monotonic() - start,
            'reason': reason, 'search': stats,
            'scope': 'one replacement cut with up to two acyclic old drivers; raw-source proof pending',
        }

    reason = 'bounded relocation search exhausted'
    try:
        # Order sites from the removed physical cuts before scanning other
        # visible original drivers. The bound is reported with every result.
        uses = {}
        for gate in original.gates:
            for pin in gate.ins:
                uses.setdefault(pin, []).append(gate.out)
        ordered_outputs = sorted(patch.pos,
                                 key=lambda p: -len(patch.fanin_cone([p])[1]))
        subset_roots = ordered_outputs[:8]
        subsets = chain(((p,) for p in ordered_outputs),
                        *(combinations(subset_roots, k)
                          for k in range(2, min(3, max_drops, len(subset_roots)) + 1)))
        initial, _ = patterns(original.in_words, 128)
        for dropped in subsets:
            check()
            stats['subsets'] += 1
            kept = [p for p in patch.pos if p not in dropped]
            projected = project(patch, kept) if kept else None
            partial_patch = parse_verilog_netlist(projected) if projected else Netlist(name='top_eco')
            try:
                partial = apply(original, projected) if projected else original
            except ValueError:
                stats['skipped_projections'] += 1
                continue
            partial_cost = eco_patch_cost(projected)['cost'] if projected else 0
            cap = old_cost - partial_cost - 1
            if cap < 0:
                continue
            report = sample_differences(partial, golden, max_witnesses=16)
            samples = initial + [w['inputs'] for w in report['witnesses']]
            mask = (1 << len(samples)) - 1
            lanes = (len(samples) + 63) // 64
            packed = {}
            for word in original.in_words:
                packed.update(pack_word_values(word, [s[word.name] for s in samples], lanes))
            expected = simulate(graph, packed, lanes)
            expected_bits = [_packed(expected[p]) for p in graph.pos]
            base = simulate(_probe_all(partial), packed, lanes)
            closed = {w.name for w in partial_patch.out_words}
            imports = {w.name for w in partial_patch.in_words}
            constants = {i for i, pin in enumerate((partial_patch.const0, partial_patch.const1))
                         if pin is not None}
            zero = next(iter(packed.values())).copy()
            zero[:] = 0
            sites = [names[output_names[p]] for p in dropped]
            for pin in tuple(sites):
                sites.extend(uses.get(pin, ()))
                if pin in original_drivers:
                    sites.extend(original_drivers[pin].ins)
            distinct_sites = [pin for pin in dict.fromkeys(sites + list(names.values()))
                              if pin in reverse_names and reverse_names[pin] not in closed]
            for site in distinct_sites[:pool_cap]:
                check()
                stats['sites'] += 1
                target = reverse_names[site]
                if target + '_in' in imports:
                    # This port currently names a distinct original signal.
                    # The new target would change its physical binding.
                    continue
                graph_at_site, free = _replace_fanouts(original, partial, site)

                def mismatches(forced):
                    actual = simulate(graph_at_site, packed, lanes, forced={free: forced})
                    diff = 0
                    for pin, value in zip(graph_at_site.pos, expected_bits, strict=True):
                        diff |= _packed(actual[pin]) ^ value
                    return diff & mask

                need_one, need_zero = mismatches(zero), mismatches(~zero)
                if need_one & need_zero:
                    continue
                care = need_one | need_zero
                blocked = _forward_reachable(graph_at_site, {free})
                active = closed | {target}
                donors = {}
                for name, pin in names.items():
                    if pin in blocked:
                        continue
                    if name in active:
                        donors[name + '_in'] = pin
                    elif not (name.endswith('_in') and name[:-3] in active):
                        donors[name] = pin
                pool = [(n, int((target if p == site else n) not in imports), _packed(base[p]) & care)
                        for n, p in donors.items()]
                choices = _sample_options(pool, cap, need_one, care, constants, family, check)
                first = next(choices, None)
                if first is None:
                    continue
                with_options = _exact_options(graph_at_site, free, golden,
                                              chain((first,), choices), donors, query)
                try:
                    for kind, inputs, phases, constant in with_options:
                        try:
                            alternative = _extend(partial_patch, target, kind, inputs, phases, constant)
                            apply(original, alternative)
                            cost = eco_patch_cost(alternative)['cost']
                        except ValueError:
                            continue
                        if cost >= old_cost:
                            continue
                        digest = sha256(alternative.encode()).hexdigest()
                        candidates[digest] = {
                            'patch_verilog': alternative, 'artifact_sha256': digest, 'cost': cost,
                            'dropped': [output_names[p] for p in dropped], 'target': target,
                            'node_check': 'parsed whole-output SAT mismatch is UNSAT',
                        }
                        if cost <= 1 or len(candidates) >= 8:
                            return finish('relocation candidate limit reached')
                finally:
                    with_options.close()
    except TimeoutError as exc:
        reason = str(exc)
    return finish(reason)
