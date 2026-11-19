"""Discover scalar comparisons over a shared recovered affine word."""
from itertools import product

from netx.circuit.netlist import Netlist
from netx.circuit.sim import sim_words, to_signed
from netx.expr.ast import Add, Cmp, Const, Expr, Mul, Var, evaluate
from netx.expr.simplify import simplify


def _threshold(expression, scores, values):
    by_score = {}
    for score, value in zip(scores, values):
        if by_score.setdefault(score, value) != value:
            return None
    ordered = sorted(by_score.items())
    transitions = [(score, high) for (_, low), (score, high) in zip(ordered, ordered[1:])
                   if high != low]
    if len(transitions) != 1:
        return None
    boundary, high = transitions[0]
    return Cmp('>=' if high else '<', expression, Const(boundary))


def affine_threshold_hypotheses(netlist: Netlist) -> dict[str, Expr] | None:
    """Recognize affine outputs and predicates that depend on those scores.

    Enumerate a small independent raw-input domain. Zero and the unit
    vectors give the affine coefficients modulo each output width. Check
    all raw assignments before testing scalar threshold dependencies.
    A source verifier must still admit the exact emitted RTL.
    """
    inputs, outputs = netlist.in_words, netlist.out_words
    scalar = [word for word in outputs if word.width == 1]
    wide = [word for word in outputs if word.width > 1]
    input_bits = sum(word.width for word in inputs)
    if not (0 < input_bits <= 12 and 1 <= len(wide) <= 4 and scalar):
        return None
    if len(outputs) > 128 or any(word.width > 64 for word in wide) or len(netlist.gates) > 8192:
        return None

    assignments = list(product(*(range(1 << word.width) for word in inputs)))
    names = [word.name for word in inputs]
    simulated = sim_words(netlist, dict(zip(names, zip(*assignments))))
    unit = []
    stride = 1
    for word in reversed(inputs):
        unit.append(stride)
        stride <<= word.width
    unit.reverse()

    forms = {}
    anchors = []
    for word in wide:
        values = simulated[word.name]
        mask = (1 << word.width) - 1
        bias = to_signed(values[0], word.width)
        coefficients = [to_signed((values[index] - bias) & mask, word.width) for index in unit]
        expression = Const(bias)
        for name, coefficient in zip(names, coefficients):
            if coefficient:
                expression = Add(expression, Mul(Const(coefficient), Var(name)))
        expression = simplify(expression)
        scores = [evaluate(expression, dict(zip(names, row))) for row in assignments]
        if any(score & mask != value for score, value in zip(scores, values)):
            return None
        forms[word.name] = expression
        if any(coefficients):
            anchors.append((expression, scores))

    used_threshold = False
    for word in scalar:
        values = simulated[word.name]
        if all(value == values[0] for value in values):
            forms[word.name] = Const(values[0])
            continue
        for expression, scores in anchors:
            threshold = _threshold(expression, scores, values)
            if threshold is not None:
                forms[word.name] = threshold
                used_threshold = True
                break
        else:
            return None
    return {word.name: forms[word.name] for word in outputs} if used_threshold else None
