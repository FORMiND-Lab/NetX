"""Refine a word rewire by sharing already imported primary inputs."""

from contextlib import closing
import time

from .constant_repair import _values
from .cut_dag import emit, encode, settings
from .word_graph_probe import probe
from ..circuit.sim import simulate
from ..sat.engine import Cnf, SatSolver


def refine(a, b, library, fixed, raw, lanes, assignments, signature, desired,
           cost_limit, budget, conflicts):
    """Find a cheaper completion of fixed word and output-phase repairs."""
    if not SatSolver.supports_conflict_budget():
        return None
    deadline = time.monotonic() + budget

    def check():
        if time.monotonic() >= deadline:
            raise TimeoutError("word import reuse deadline")

    try:
        fixed_options = list(fixed.values())
        if not 1 <= cost_limit <= 64 or library.cost(fixed_options) > cost_limit:
            return None
        imports = {bit for o in fixed_options for bit in o["old_inputs"]} & set(a.pis)
        if not imports or len(imports) > 64:
            return None
        _, composed, _ = emit(a, fixed_options, library)
        signals = simulate(composed, raw, lanes)
        residual = {}
        for original, patched in zip(a.out_words, composed.out_words, strict=True):
            for bit, patched_bit in zip(original.bits, patched.bits, strict=True):
                delta = signature(signals[patched_bit]) ^ desired[bit]
                if delta:
                    residual[bit] = delta
        failures = 0
        for delta in residual.values():
            failures |= delta
        if not failures or failures.bit_count() * 16 > len(assignments):
            return None

        _, cone = a.fanin_cone(list(residual))
        cuts = {gate.out for gate in cone}
        # A direct unary consumer can retain the old driver while other
        # fanouts of the same original signal receive a repaired value.
        taps = [gate for gate in a.topo_gates()
                if gate.kind in ("not", "buf") and gate.out not in cuts and gate.ins[0] in cuts]
        if len(cuts) + len(taps) > 128:
            return None
        options = list(fixed_options)
        for gate in [*cone, *taps]:
            check()
            if gate.out in fixed:
                continue
            fanins = {bit for bit in gate.ins
                      if bit in a.net_names and bit not in (a.const0, a.const1)}
            for bit in sorted(fanins | imports):
                ref = ("old", bit)
                options.append(library.describe(gate.out, ref))
                options.append(library.describe(gate.out, library.invert(ref)))
            if len(options) > 8192:
                return None
        targets = sorted({option["target"] for option in options})
        cnf = Cnf()
        choices, selected, bounds = settings(
            cnf, targets, options, library, len(fixed) + 8, cost_limit, check=check)
        for var in choices[:len(fixed)]:
            cnf.set_const(var, True)
        if bounds[cost_limit] is not None:
            cnf.set_const(bounds[cost_limit], True)

        with closing(SatSolver(cnf)) as solver:
            seen = set()

            def add(inputs):
                check()
                key = tuple(sorted(inputs.items()))
                if key in seen:
                    return False
                seen.add(key)
                pi = {}
                for word in a.in_words:
                    for i, bit in enumerate(word.bits):
                        var = solver.new_var()
                        solver.set_const(var, bool(inputs[word.name] >> i & 1))
                        pi[bit] = var
                actual = encode(solver, a, targets, options, library, choices, selected, pi, check=check)
                expected = _values(b, inputs)
                for word in a.out_words:
                    for i, bit in enumerate(word.bits):
                        solver.set_const(actual[bit], bool(expected[word.name][0] >> i & 1))
                return len(cnf.clauses) <= 2_000_000

            bad = []
            for _ in range(min(4, failures.bit_count())):
                index = (failures & -failures).bit_length() - 1
                bad.append(assignments[index])
                failures &= failures - 1
            anchors = dict.fromkeys(tuple(sorted(row.items())) for row in
                                    [*bad, *assignments[:18],
                                     *assignments[::max(1, len(assignments) // 24)], assignments[-1]])
            for key in anchors:
                if not add(dict(key)):
                    return None
            for _ in range(64):
                check()
                if solver.solve(conflicts=conflicts) is not True:
                    return None
                chosen = [option for option, var in zip(options, choices) if solver.value(var)]
                _, patched, cost = emit(a, chosen, library)
                if cost > cost_limit:
                    raise ValueError("word import reuse cost encoding disagrees with emitted RTL")
                result = probe(patched, b, conflicts)
                check()
                if result["status"] == "proved":
                    return {option["target"]: option for option in chosen}
                if result["status"] != "refuted" or not add(result["counterexample"]):
                    return None
    except TimeoutError:
        return None
    return None
