"""Propose word predicates from comparisons, boundaries and rare SAT witnesses."""
from itertools import chain, permutations, product
from random import Random
from time import monotonic

from netx.circuit.netlist import Netlist
from netx.circuit.sim import sim_words, to_signed
from netx.expr.ast import Add, Cmp, Const, Eq, Expr, Ite, Mod2k, Ne, Sub, Var, evaluate, substitute
from netx.expr.share import shared_cost
from netx.expr.simplify import simplify
from netx.regress.interp import modular_quadratic
from netx.regress.lcf import lcf_comparator
from netx.regress.threshold import _threshold
from netx.sat.engine import SatSolver, Tseitin


def _split_offset(expression):
    if isinstance(expression, Const):
        return Const(0), expression.val
    if isinstance(expression, (Add, Sub)):
        left, lo = _split_offset(expression.a)
        right, ro = _split_offset(expression.b)
        bias = lo + ro if isinstance(expression, Add) else lo - ro
        return simplify(type(expression)(left, right)), bias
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


def _cofactor_predicate(graph, word, data, widths, batch, probes, deadline):
    values = batch(probes)
    if all(value == values[0] for value in values):
        return Const(values[0])

    def cast(name, signed):
        value = Var(name)
        return Mod2k(value, widths[name], True) if signed else value

    for a, b in permutations(data, 2):
        for left, right in product((False, True), repeat=2):
            lhs, rhs = cast(a, left), cast(b, right)
            for predicate in (Eq(lhs, rhs), Ne(lhs, rhs), Cmp('<', lhs, rhs), Cmp('>=', lhs, rhs)):
                if all(evaluate(predicate, row) == value for row, value in zip(probes, values)):
                    return predicate

    for flags in product((False, True), repeat=len(data)):
        if monotonic() >= deadline:
            return None
        signed = {name for name, flag in zip(data, flags) if flag}
        fitted = lcf_comparator(graph, word, data, widths, None, Random(10), signed,
                                n_ctx=12, batch_fn=batch)
        if fitted is None:
            continue
        if fitted.op == '>=' and _split_offset(fitted.b)[1] == 1:
            fitted = Cmp('>', fitted.a, _offset(fitted.b, -1))
        explicit = simplify(substitute(fitted, {name: cast(name, True) for name in signed}))
        if all(evaluate(explicit, row) == value for row, value in zip(probes, values)):
            return explicit
    return None


def controlled_comparison_hypotheses(graph: Netlist) -> dict[str, Expr] | None:
    """Recover a small set of comparator cofactors over original input words."""
    inputs, outputs = graph.in_words, graph.out_words
    if not (3 <= len(inputs) <= 32 and 1 <= len(outputs) <= 8 and len(graph.gates) <= 4096):
        return None
    if any(word.width != 1 for word in outputs) or not any(word.width == 1 for word in inputs):
        return None
    widths = {word.name: word.width for word in inputs}
    if max(widths.values()) > 64:
        return None

    scopes = {}
    for word in outputs:
        cone = graph.support_pis(word.bits)
        names = [item.name for item in inputs if cone.intersection(item.bits)]
        controls = [name for name in names if widths[name] == 1]
        data = [name for name in names if widths[name] > 1]
        if len(controls) > 2 or not 2 <= len(data) <= 3:
            return None
        scopes[word.name] = (controls, data)
    if not any(controls for controls, _ in scopes.values()):
        return None

    deadline = monotonic() + 4.
    forms = {}
    rng = Random(755)
    for word in outputs:
        controls, data = scopes[word.name]
        probes = [{name: rng.getrandbits(widths[name]) for name in data} for _ in range(256)]
        # Equality and adjacency matter even when random wide inputs never tie.
        for a, b in permutations(data, 2):
            modulus = 1 << widths[b]
            probes.extend(dict(row, **{b: (row[a] + delta) % modulus})
                          for row in probes[:24] for delta in (-1, 0, 1))
        leaves = []
        for assignment in product(range(2), repeat=len(controls)):
            if monotonic() >= deadline:
                return None
            fixed = dict(zip(controls, assignment))

            def batch(rows):
                values = {name: [row.get(name, fixed.get(name, 0)) for row in rows] for name in widths}
                return sim_words(graph, values)[word.name]

            predicate = _cofactor_predicate(graph, word, data, widths, batch, probes, deadline)
            if predicate is None:
                return None
            leaves.append(predicate)
        for name in reversed(controls):
            leaves = [low if low == high else Ite(Var(name), high, low)
                      for low, high in zip(leaves[::2], leaves[1::2])]
        forms[word.name] = leaves[0]
    return forms


def factor_signed_comparison_muxes(forms: dict[str, Expr]) -> dict[str, Expr]:
    """Factor two independent sign controls out of affine comparator leaves.

    A strict comparator contributes the signed affine difference between
    its operands. A valid sign table has opposite differences across its
    diagonals. Adding and subtracting a row's differences recovers the two
    shared operands. Width-bearing casts stay atomic in the coefficient map.
    """
    from collections import defaultdict
    from functools import reduce
    from netx.expr.ast import Mul, Neg, to_string

    def delta(predicate):
        if not isinstance(predicate, Cmp) or predicate.op not in ('<', '>'):
            return None
        coeffs = defaultdict(int)
        direction = 1 if predicate.op == '<' else -1
        stack = [(predicate.a, direction), (predicate.b, -direction)]
        while stack:
            expr, sign = stack.pop()
            if isinstance(expr, (Add, Sub)):
                stack.extend(((expr.a, sign), (expr.b, -sign if isinstance(expr, Sub) else sign)))
            elif isinstance(expr, Neg):
                stack.append((expr.a, -sign))
            elif isinstance(expr, Mul) and isinstance(expr.a, Const):
                stack.append((expr.b, sign * expr.a.val))
            elif isinstance(expr, Mul) and isinstance(expr.b, Const):
                stack.append((expr.a, sign * expr.b.val))
            elif isinstance(expr, Const):
                coeffs[Const(1)] += sign * expr.val
            else:
                coeffs[expr] += sign
        return {expr: coeff for expr, coeff in coeffs.items() if coeff}

    def opposite(coeffs):
        return {expr: -coeff for expr, coeff in coeffs.items()}

    def affine_operand(first, second, direction):
        atoms = sorted(first.keys() | second.keys(), key=to_string)
        values = [(atom, first.get(atom, 0) + direction * second.get(atom, 0)) for atom in atoms]
        terms = [(atom, coeff // 2) for atom, coeff in values if coeff]
        if not terms or any(coeff % 2 for _, coeff in values):
            return None
        negative = terms[0][1] < 0
        positives, negatives = [], []
        for atom, coeff in terms:
            canonical = -coeff if negative else coeff
            magnitude = abs(canonical)
            term = (Const(magnitude) if atom == Const(1)
                    else atom if magnitude == 1 else Mul(Const(magnitude), atom))
            (positives if canonical > 0 else negatives).append(term)
        value = reduce(Add, positives)
        if negatives:
            value = Sub(value, reduce(Add, negatives))
        return value, negative

    def choices(expr):
        if (not isinstance(expr, Ite) or not isinstance(expr.t, Ite) or not isinstance(expr.f, Ite)
                or not isinstance(expr.c, Var) or not isinstance(expr.t.c, Var)
                or expr.t.c != expr.f.c or expr.c == expr.t.c):
            return
        d00, d01, d10, d11 = map(delta, (expr.f.f, expr.f.t, expr.t.f, expr.t.t))
        if not all((d00, d01, d10, d11)) or d11 != opposite(d00) or d10 != opposite(d01):
            return
        for second, lhs_control, rhs_control in ((d01, expr.c, expr.t.c), (d10, expr.t.c, expr.c)):
            lhs = affine_operand(d00, second, 1)
            rhs = affine_operand(second, d00, -1)
            if lhs is None or rhs is None:
                continue
            def controlled(control, operand):
                value, negative = operand
                return Ite(control, value, Neg(value)) if negative else Ite(control, Neg(value), value)
            yield Cmp('<', controlled(lhs_control, lhs), controlled(rhs_control, rhs))

    result = dict(forms)
    for name, expr in forms.items():
        attempts = [dict(result, **{name: candidate}) for candidate in choices(expr)]
        if attempts:
            result = min(attempts, key=shared_cost)
    return result if shared_cost(result) < shared_cost(forms) else forms
