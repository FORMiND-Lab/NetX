"""Cross-PO common-subexpression sharing (poor man's egg+ILP stage).

Contest cost = operator occurrences in the emitted Verilog. Since wire
declarations are free, ANY subexpression can be materialized once and
reused, so the shared cost of a set of PO expressions is simply the number
of operator nodes in the union DAG of their canonicalized ASTs.

Canonicalization flattens and sorts commutative chains (Add, Mul) so that
syntactically different but identical-by-commutativity subtrees unify.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from itertools import product

from .ast import (Add, BitAnd, BitNot, BitOr, BitXor, Cmp, Concat, Const, Eq, Expr, Ite, Mod2k, Mul, Ne, Neg,
                  Pow, Shl, Shr, Slice, Sub, Var, to_string)


def _flatten(e: Expr, cls) -> list[Expr]:
    if isinstance(e, cls):
        return _flatten(e.a, cls) + _flatten(e.b, cls)
    return [e]


def normalize(e: Expr, freq: dict | None = None) -> Expr:
    """Deterministic form: commutative chains flattened, sorted, left-folded.

    When `freq` (term -> occurrence count across all POs) is given, terms
    that appear in more expressions sort first, so common prefixes of Add/Mul
    chains coincide across POs and the union DAG shares them.
    """
    if isinstance(e, (Var, Const)):
        return e
    if isinstance(e, (Add, Mul)):
        cls = type(e)
        terms = [normalize(t, freq) for t in _flatten(e, cls)]
        # constants folded to the front
        const = 0 if cls is Add else 1
        rest = []
        for t in terms:
            if isinstance(t, Const):
                const = const + t.val if cls is Add else const * t.val
            else:
                rest.append(t)
        if freq:
            rest.sort(key=lambda t: (-freq.get(t, 0), to_string(t)))
        else:
            rest.sort(key=to_string)
        if not rest:
            return Const(const)
        out = rest[0]
        for t in rest[1:]:
            out = cls(out, t)
        identity = 0 if cls is Add else 1
        if const != identity:
            out = cls(out, Const(const)) if cls is Add else cls(Const(const), out)
        return out
    if isinstance(e, Ite):
        c = normalize(e.c, freq)
        t = normalize(e.t, freq)
        f = normalize(e.f, freq)
        # mux common-base sharing: if one branch's Add-terms contain the
        # other's, rebuild the larger as `smaller + extra` so `smaller` is a
        # literal shared subtree (base once, base+extra once, ite once).
        t, f = _align_ite_branches(t, f, freq)
        return Ite(c, t, f)
    kw = {}
    for f in e.__dataclass_fields__:
        v = getattr(e, f)
        kw[f] = normalize(v, freq) if isinstance(v, Expr) else v
    return type(e)(**kw)


def _fold_add(terms: list[Expr]) -> Expr:
    out = terms[0]
    for t in terms[1:]:
        out = Add(out, t)
    return out


def _align_ite_branches(t: Expr, f: Expr, freq):
    """If the Add-terms of one branch are a sub-multiset of the other's,
    rewrite the larger branch as `smaller + extra` so the smaller (the shared
    mux base) is a literal subtree of both branches — the union DAG then
    counts the base once."""
    tt = _flatten(t, Add)
    ff = _flatten(f, Add)
    if len(tt) <= 1 and len(ff) <= 1:
        return t, f
    big, small, swap = (tt, ff, False) if len(tt) >= len(ff) else (ff, tt, True)
    rem = list(big)
    for m in small:
        if m in rem:
            rem.remove(m)
        else:
            return t, f                      # not a sub-multiset: leave as is
    if not rem:
        return t, f                          # identical branches
    base = f if not swap else t              # the smaller branch, as normalized
    larger = Add(base, _fold_add(rem))
    return (larger, f) if not swap else (t, larger)


def _term_freq(exprs: list[Expr]) -> dict:
    """How many POs each (normalized) Add/Mul chain member appears in."""
    freq: dict = {}
    for e in exprs:
        seen: set = set()
        stack = [normalize(e)]
        while stack:
            t = stack.pop()
            if isinstance(t, (Add, Mul)):
                for m in _flatten(t, type(t)):
                    if not isinstance(m, (Add, Mul)):
                        seen.add(m)
                    else:
                        stack.append(m)
            else:
                for f in getattr(t, "__dataclass_fields__", ()):
                    v = getattr(t, f)
                    if isinstance(v, Expr):
                        stack.append(v)
        for m in seen:
            freq[m] = freq.get(m, 0) + 1
    return freq


def _op_cost(e: Expr) -> int:
    if isinstance(e, (Var, Const, Mod2k)):
        return 0
    if isinstance(e, Neg):
        return 0 if isinstance(e.a, Const) else 1
    if isinstance(e, Pow):
        return 1                         # single `**` operator
    if isinstance(e, (Add, Sub, Mul, Shl, Shr, Cmp, Eq, Ne, Ite, BitAnd, BitOr, BitXor, BitNot, Slice)):
        return 1
    if isinstance(e, Concat):
        return 0                         # wiring, as in ast.cost
    raise TypeError(e)


def shared_cost(exprs: dict[str, Expr]) -> int:
    """Total operator count of the union DAG (each distinct subtree once)."""
    freq = _term_freq(list(exprs.values()))
    seen: set[Expr] = set()
    total = 0
    stack = [normalize(e, freq) for e in exprs.values()]
    while stack:
        e = stack.pop()
        if isinstance(e, (Var, Const)) or e in seen:
            continue
        seen.add(e)
        total += _op_cost(e)
        for f in e.__dataclass_fields__:
            v = getattr(e, f)
            if isinstance(v, Expr):
                stack.append(v)
    return total


def share_boolean_products(exprs: dict[str, Expr], bit_inputs: set[str]) -> dict[str, Expr]:
    """Hoist Boolean-gated products into muxes that can share arithmetic branches."""
    muxes = {}
    for name, expr in exprs.items():
        terms = _flatten(expr, Add)
        for term in terms:
            factors = _flatten(term, Mul)
            if len(factors) < 2:
                continue
            selector = next((x for x in factors if isinstance(x, Var) and x.name in bit_inputs), None)
            if selector is None:
                continue
            factors.remove(selector)
            operand = factors[0]
            for factor in factors[1:]:
                operand = Mul(operand, factor)
            base = list(terms)
            base.remove(term)
            muxes[name] = (selector, operand, tuple(sorted(base, key=to_string)))
            break
    if not muxes:
        return exprs

    bases = {base: _fold_add(list(base)) if base else Const(0) for _, _, base in muxes.values()}
    rewritten = dict(bases)
    for base in bases:
        for term in base:
            if not isinstance(term, Mul) or not isinstance(term.a, Const):
                continue
            scale = term.a.val
            if scale <= 0 or scale % 2:
                continue
            half = Mul(Const(scale // 2), term.b)
            other = list(base)
            other.remove(term)
            other.append(half)
            smaller = tuple(sorted(other, key=to_string))
            if smaller in bases:
                rewritten[base] = Add(bases[smaller], half)
                break

    candidate = dict(exprs)
    for name, (selector, operand, base) in muxes.items():
        body = rewritten[base]
        candidate[name] = Ite(selector, Add(body, operand), body)
    return candidate if shared_cost(candidate) < shared_cost(exprs) else exprs


def lower_guarded_products(expr: Expr, bit_inputs: set[str]) -> Expr:
    """Use raw Boolean operands as selectors and merge complementary products."""
    def guarded(term):
        factors = _flatten(term, Mul)
        if len(factors) < 2:
            return None
        for factor in factors:
            inverted = isinstance(factor, Sub) and factor.a == Const(1)
            gate = factor.b if inverted else factor
            if isinstance(gate, Var) and gate.name in bit_inputs:
                factors.remove(factor)
                value = factors[0]
                for other in factors[1:]:
                    value = Mul(value, other)
                return gate, inverted, value
        return None

    def lower(node):
        if isinstance(node, Add):
            terms = _flatten(node, Add)
            waiting = {}
            paired = set()
            merged = []
            for index, term in enumerate(terms):
                guard = guarded(term)
                if guard is None:
                    continue
                gate, inverted, body = guard
                complement = waiting.pop((gate, not inverted), None)
                if complement is None:
                    waiting.setdefault((gate, inverted), (index, body))
                    continue
                other_index, other = complement
                yes, no = (other, body) if inverted else (body, other)
                paired.update((index, other_index))
                merged.append(Ite(gate, lower(yes), lower(no)))
            merged.extend(lower(term) for index, term in enumerate(terms) if index not in paired)
            return node if merged == terms else _fold_add(merged)
        if isinstance(node, Mul):
            guard = guarded(node)
            if guard is not None:
                gate, inverted, body = guard
                value = lower(body)
                return Ite(gate, Const(0), value) if inverted else Ite(gate, value, Const(0))
        if isinstance(node, Concat):
            return Concat(tuple((lower(part), width) for part, width in node.parts))
        return replace(node, **{name: lower(value)
                                for name in node.__dataclass_fields__
                                if isinstance(value := getattr(node, name), Expr)})

    return lower(expr) if bit_inputs else expr


def factor_scaled_addends(expr: Expr) -> Expr:
    """Collect equal literal factors in the outer additive region."""
    if not isinstance(expr, Add):
        return expr

    groups: dict[int, list[Expr]] = {}
    plain = []
    for term in _flatten(expr, Add):
        if isinstance(term, Mul):
            if isinstance(term.a, Const):
                groups.setdefault(term.a.val, []).append(term.b)
                continue
            if isinstance(term.b, Const):
                groups.setdefault(term.b.val, []).append(term.a)
                continue
        plain.append(term)
    if all(len(addends) == 1 for addends in groups.values()):
        return expr
    return _fold_add(plain + [Mul(Const(scale), _fold_add(addends))
                              for scale, addends in groups.items()])


def share_mux_addends(exprs: dict[str, Expr]) -> dict[str, Expr]:
    """Move unconditional addends outside muxes and expose shared output sums."""
    def addends(expr):
        return Counter(map(normalize, _flatten(expr, Add)))

    def hoist(expr):
        if not isinstance(expr, Ite):
            return expr
        yes, no = hoist(expr.t), hoist(expr.f)
        left, right = addends(yes), addends(no)
        common = left & right
        if not common:
            return Ite(expr.c, yes, no)
        t = _fold_add(list((left - common).elements()) or [Const(0)])
        f = _fold_add(list((right - common).elements()) or [Const(0)])
        return Add(_fold_add(list(common.elements())), Ite(expr.c, t, f))

    def regroup(expr, known):
        if isinstance(expr, Ite):
            return Ite(expr.c, regroup(expr.t, known), regroup(expr.f, known))
        if not isinstance(expr, Add):
            return expr
        terms = addends(expr)
        for other, required in reversed(known):
            if required <= terms:
                residual = [regroup(term, known) for term in (terms - required).elements()]
                return _fold_add([other] + residual)
        return _fold_add([regroup(term, known) for term in terms.elements()])

    hoisted = {name: hoist(expr) for name, expr in exprs.items()}
    if hoisted == exprs:
        return exprs
    known = []
    shared = dict(exprs)
    for name in sorted(exprs, key=lambda name: shared_cost({name: hoisted[name]})):
        expr = regroup(hoisted[name], known)
        if isinstance(expr, Add):
            known.append((expr, addends(expr)))
        shared[name] = expr
    return shared


def factor_mux_products(expr: Expr, widths: dict[str, int], signed: set[str]) -> Expr:
    """Factor a two-bit selection of products into independently selected operands."""
    if (not isinstance(expr, Ite) or not isinstance(expr.c, Eq)
            or not isinstance(expr.c.a, Var) or widths.get(expr.c.a.name) != 2):
        return expr
    control = expr.c.a
    zero = Const(0)
    leaves = []
    for raw in range(4):
        value = raw - 4 if control.name in signed and raw >= 2 else raw
        leaf = expr
        while isinstance(leaf, Ite):
            c = leaf.c
            if not isinstance(c, Eq) or c.a != control or not isinstance(c.b, Const):
                return expr
            leaf = leaf.t if c.b.val == value else leaf.f
        if not isinstance(leaf, Mul) and leaf != zero:
            return expr
        leaves.append(leaf)

    factors = sorted({factor for leaf in leaves if isinstance(leaf, Mul)
                      for factor in (leaf.a, leaf.b)}, key=to_string)
    zero_factors = [(zero, zero)] + [pair for factor in factors
                                     for pair in ((zero, factor), (factor, zero))]
    choices = [((leaf.a, leaf.b), (leaf.b, leaf.a)) if isinstance(leaf, Mul)
               else zero_factors for leaf in leaves]
    selectors = [Slice(control, bit, bit) for bit in range(2)]

    def mux(bit, yes, no):
        return yes if yes == no else Ite(selectors[bit], yes, no)

    def select(bit, terms):
        inner = 1 - bit
        return mux(bit, mux(inner, terms[3], terms[1 << bit]),
                   mux(inner, terms[1 << inner], terms[0]))

    best = expr
    best_cost = shared_cost({"output": expr})
    seen = set()
    for orientations in product(*choices):
        left, right = zip(*orientations)
        for bit in range(2):
            candidate = Mul(select(bit, left), select(bit, right))
            if candidate in seen:
                continue
            seen.add(candidate)
            cost = shared_cost({"output": candidate})
            if cost < best_cost:
                best, best_cost = candidate, cost
    return best


def compact_priority_arithmetic(expr: Expr, check) -> Expr:
    """Propose cheaper priority muxes and signed offset selections.

    The caller checks typed RTL cost and equivalence after lowering. Rewrites
    descend through sums and selections, keeping casts and slices
    as operands with their existing widths.
    """

    def add(a, b):
        if a == Const(0):
            return b
        return a if b == Const(0) else Add(a, b)

    def subtract(expr, term):
        terms = _flatten(expr, Add)
        if term in terms:
            terms.remove(term)
            return _fold_add(terms) if terms else Const(0)
        return Sub(expr, term)

    def mux(condition, yes, no):
        return yes if yes == no else Ite(condition, yes, no)

    def shift(expr, term):
        check()
        plain = subtract(expr, term)
        if not isinstance(expr, Ite):
            return plain
        distributed = mux(expr.c, shift(expr.t, term), shift(expr.f, term))
        return cheaper(plain, distributed)

    def cheaper(first, second):
        return second if shared_cost({"out": second}) < shared_cost({"out": first}) else first

    def compact(node):
        check()
        if isinstance(node, Ite):
            # Delay optimizing the spine until all its priority cases are
            # visible. Factoring a term seen on three cases can pay for a
            # subtraction in the default case.
            cases = []
            tail = node
            while isinstance(tail, Ite):
                cases.append((tail.c, compact(tail.t)))
                tail = tail.f
            default = compact(tail)

            def rebuild(cases, default):
                for control, value in reversed(cases):
                    default = mux(control, value, default)
                return default

            best = rebuild(cases, default)
            for first in range(len(cases)-2):
                suffix = cases[first:]
                counts = Counter(t for _, value in suffix for t in set(_flatten(value, Add)))
                for term in sorted((t for t, n in counts.items() if n >= 3), key=to_string):
                    check()
                    residual = [(control, subtract(value, term)) for control, value in suffix]
                    factored = add(term, rebuild(residual, subtract(default, term)))
                    best = cheaper(best, rebuild(cases[:first], factored))
            return best
        if not isinstance(node, Add):
            return node
        a, b = compact(node.a), compact(node.b)
        chosen = add(a, b)
        if not isinstance(a, Ite) or not isinstance(b, Ite) or a.c != b.c:
            return chosen
        route, phase = (b, a) if isinstance(a.t, Neg) or isinstance(a.f, Neg) else (a, b)
        negated = isinstance(phase.t, Neg) and phase.t.a == phase.f
        if not negated and not (isinstance(phase.f, Neg) and phase.f.a == phase.t):
            return chosen
        value = compact(phase.f if negated else phase.t)
        minus, plus = (route.t, route.f) if negated else (route.f, route.t)

        def combine(minus, plus, value):
            negative, positive = Sub(minus, value), add(plus, value)
            return mux(a.c, negative, positive) if negated else mux(a.c, positive, negative)

        chosen = cheaper(chosen, combine(minus, plus, value))
        for term in _flatten(minus, Add)[:8]:
            chosen = cheaper(chosen, combine(subtract(minus, term), add(plus, term), shift(value, term)))
        return chosen

    return compact(expr)
