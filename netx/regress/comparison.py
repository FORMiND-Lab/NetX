"""Propose wide two-word predicates using boundaries and rare SAT witnesses."""
from itertools import chain, product
from random import Random
from time import monotonic

from netx.circuit.netlist import Netlist
from netx.circuit.sim import sim_words, to_signed
from netx.expr.ast import Add, Cmp, Const, Eq, Expr, Mod2k, Ne, Sub, Var, evaluate, substitute
from netx.expr.share import shared_cost
from netx.expr.simplify import simplify
from netx.regress.interp import modular_quadratic
from netx.regress.lcf import lcf_comparator
from netx.regress.threshold import _threshold
from netx.sat.engine import SatSolver, Tseitin


def _split_offset(expression):
    if isinstance(expression, Add):
        for constant, base in ((expression.a, expression.b), (expression.b, expression.a)):
            if isinstance(constant, Const):
                return base, constant.val
    if isinstance(expression, Sub) and isinstance(expression.b, Const):
        return expression.a, -expression.b.val
    return expression, 0


def _offset(expression, delta):
    base, bias = _split_offset(expression)
    return simplify(Add(base, Const(bias + delta)))


def _translate(predicate):
    base, bias = _split_offset(predicate.b)
    if not bias:
        return predicate
    lhs = _offset(predicate.a, -bias)
    return Cmp(predicate.op, lhs, base) if isinstance(predicate, Cmp) else type(predicate)(lhs, base)


def _rare_witnesses(graph, word, names, bits, common):
    if not SatSolver.supports_conflict_budget():
        return None
    encoder = Tseitin()
    literals = encoder.encode(graph, {bit: encoder.cnf.new_var() for bit in graph.pis})
    solver = SatSolver(encoder.cnf)
    wanted = literals[word.bits[0]] * (-1 if common else 1)
    rows = []
    sign_bits = [literals[bits[name][-1]] for name in names]
    try:
        # Cover sign regions explicitly so a rare wrap cannot make a signed
        # equality look unsigned just because of the solver's model order.
        for phases in product((-1, 1), repeat=2):
            restrictions = [bit * phase for bit, phase in zip(sign_bits, phases)]
            status = solver.solve([wanted, *restrictions], conflicts=1500)
            if status is None:
                return None
            if status:
                rows.append({name: sum(1 << i for i, bit in enumerate(bits[name]) if solver.value(literals[bit]))
                             for name in names})
    finally:
        solver.close()
    return rows


def _predicate_forms(graph, word, names, widths, bits, batch, anchors, deadline):
    rng = Random(0)
    samples = [{name: rng.getrandbits(widths[name]) for name in names} for _ in range(96)]
    values = batch(samples)
    common = values[0]
    variants = [dict(zip(names, flags)) for flags in product((False, True), repeat=2)]
    rare = None
    if all(value == common for value in values):
        rare = _rare_witnesses(graph, word, names, bits, common)
        if rare == []:
            return [Const(common)]
        if rare is None:
            return []
        samples += rare
        values += [1 - common] * len(rare)

    candidates = []
    for signed in variants:
        if monotonic() >= deadline:
            break

        def viewed(row):
            return {n: to_signed(row[n], widths[n]) if signed[n] else row[n] for n in names}

        def explicit(expr):
            return substitute(expr, {n: Mod2k(Var(n), widths[n], True) for n in names if signed[n]})

        if rare:
            a, b = names
            offsets = {viewed(row)[a] - viewed(row)[b] for row in rare}
            if len(offsets) == 1:
                relation = Ne if common else Eq
                direct = explicit(relation(Var(a), _offset(Var(b), offsets.pop())))
                if all(evaluate(direct, row) == value for row, value in zip(samples, values)):
                    candidates.append(direct)
            continue

        fitted = lcf_comparator(graph, word, names, widths, None, Random(0),
                                {n for n in names if signed[n]}, n_ctx=16, batch_fn=batch)
        if fitted is None:
            continue
        direct = explicit(fitted)
        if any(evaluate(direct, row) != value for row, value in zip(samples, values)):
            continue
        candidates.append(direct)
        shifted = Cmp('>' if fitted.op == '>=' else '<=', fitted.a, _offset(fitted.b, -1))
        candidates.append(explicit(shifted))
        if not anchors:
            continue

        # Probe neighboring raw points around the fitted boundary so a
        # comparison on a shared datapath gets the precise integer cutoff.
        lhs = fitted.a.name
        modulus = 1 << widths[lhs]
        low = -modulus // 2 if signed[lhs] else 0
        neighbors = []
        for sample in samples[:16]:
            pivot = evaluate(fitted.b, viewed(sample))
            neighbors.extend(dict(sample, **{lhs: n % modulus}) for n in (pivot - 1, pivot)
                             if low <= n < low + modulus)
        observations = samples + neighbors
        states = values + (batch(neighbors) if neighbors else [])
        for anchor in anchors:
            threshold = _threshold(anchor, [evaluate(anchor, row) for row in observations], states)
            if threshold is not None:
                candidates.append(threshold)
    return list(dict.fromkeys(chain.from_iterable((expr, _translate(expr)) for expr in candidates)))


def wide_comparison_hypotheses(graph: Netlist) -> dict[str, Expr] | None:
    """Fit one complete wide comparison family for strict source CEC."""
    inputs, outputs = graph.in_words, graph.out_words
    scalar = [word for word in outputs if word.width == 1]
    if not (2 <= len(inputs) <= 12 and 2 <= len(scalar) and len(outputs) <= 12 and len(graph.gates) <= 4096):
        return None
    widths = {word.name: word.width for word in inputs}
    if max(widths.values()) > 64 or sum(widths.values()) <= 12 or any(w.width > 128 for w in outputs):
        return None
    bits = {word.name: word.bits for word in inputs}
    supports = {}
    for word in outputs:
        support = graph.support_pis(word.bits)
        names = tuple(name for name in bits if support.intersection(bits[name]))
        if len(names) != 2 or any(widths[name] < 2 for name in names):
            return None
        supports[word.name] = names
    deadline = monotonic() + 3.
    forms = {}

    def sampler(word):
        def batch(rows):
            return sim_words(graph, {name: [row.get(name, 0) for row in rows] for name in bits})[word.name]
        return batch

    wide = {}
    for word in outputs:
        if word.width == 1:
            continue
        names = supports[word.name]
        candidate = modular_quadratic(sampler(word), names, widths, 1 << word.width, Random(0))
        if candidate is None:
            return None
        forms[word.name] = simplify(candidate)
        wide.setdefault(names, []).append(forms[word.name])

    options = {}
    for word in scalar:
        names = supports[word.name]
        candidates = _predicate_forms(graph, word, names, widths, bits, sampler(word), wide.get(names, []), deadline)
        if not candidates:
            return None
        options[word.name] = candidates
    # Keep alternatives with shared offset expressions across the outputs.
    selections = [forms]
    for name in sorted(options, key=lambda key: len(options[key])):
        if monotonic() >= deadline:
            return None
        proposals = [previous | {name: expr} for previous in selections for expr in options[name]]
        selections = sorted(proposals, key=shared_cost)[:16]
    best = selections[0]
    return {word.name: best[word.name] for word in outputs}
