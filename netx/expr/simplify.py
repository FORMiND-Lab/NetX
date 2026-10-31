"""Light peephole simplification standing in for WolFEx's egg+ILP stage.

Not equality saturation: just local, cost-monotone rewrites applied to a
fixed point (constant folding, negation folding into Sub, identity removal).
"""

from __future__ import annotations

from .ast import (BITWISE, Add, Cmp, Concat, Const, Eq, Expr, Ite, Mod2k, Mul, Ne, Neg, Pow, evaluate, variables,
                  Shl, Shr, Sub, Var, cost)


def _factor_pair(a: Expr, b: Expr) -> Expr | None:
    """p*x + q*x -> (p+q)*x for two-factor products sharing a factor."""
    if not (isinstance(a, Mul) and isinstance(b, Mul)):
        return None
    for x, p in ((a.a, a.b), (a.b, a.a)):
        for y, q in ((b.a, b.b), (b.b, b.a)):
            if x == y and not isinstance(x, Const):
                return Mul(_once(Add(p, q)), x)
    return None


def _factor_chain(e: Expr) -> Expr:
    """Factor common Mul operands across a whole Add chain:
    x*a + y + x*b + ... -> x*(a+b) + y + ...  (applied to a fixpoint)."""
    def flatten(t: Expr) -> list[Expr]:
        if isinstance(t, Add):
            return flatten(t.a) + flatten(t.b)
        return [t]

    terms = flatten(e)
    if len(terms) < 3:
        return e
    changed = True
    while changed:
        changed = False
        for i in range(len(terms)):
            for j in range(i + 1, len(terms)):
                f = _factor_pair(terms[i], terms[j])
                if f is not None:
                    terms[i] = f
                    del terms[j]
                    changed = True
                    break
            if changed:
                break
    # Integer addition is associative. Preserve logarithmic AST depth so
    # a large recovered datapath survives the public expression parser.
    def balanced(items):
        if len(items)==1:return items[0]
        middle=len(items)//2
        return Add(balanced(items[:middle]),balanced(items[middle:]))
    return balanced(terms)


def _once(e: Expr) -> Expr:
    if isinstance(e, (Var, Const)):
        return e
    if isinstance(e, Add):
        a, b = _once(e.a), _once(e.b)
        if isinstance(a, Const) and isinstance(b, Const):
            return Const(a.val + b.val)
        if isinstance(a, Const) and a.val == 0:
            return b
        if isinstance(b, Const) and b.val == 0:
            return a
        if isinstance(b, Const) and b.val < 0:
            return Sub(a, Const(-b.val))
        if isinstance(a, Const) and a.val < 0:
            return Sub(b, Const(-a.val))
        if isinstance(b, Mul) and isinstance(b.a, Const) and b.a.val < 0:
            inner = b.b if b.a.val == -1 else Mul(Const(-b.a.val), b.b)
            return Sub(a, inner)
        if isinstance(a, Mul) and isinstance(a.a, Const) and a.a.val < 0:
            inner = a.b if a.a.val == -1 else Mul(Const(-a.a.val), a.b)
            return Sub(b, inner)
        if isinstance(a, Neg):
            return Sub(b, a.a)
        if isinstance(b, Neg):
            return Sub(a, b.a)
        f = _factor_pair(a, b)
        if f is not None:
            return f
        # a*x + (b*x + rest) -> (a+b)*x + rest
        if isinstance(b, Add):
            f = _factor_pair(a, b.a)
            if f is not None:
                return Add(f, b.b)
            f = _factor_pair(a, b.b)
            if f is not None:
                return Add(f, b.a)
        return _factor_chain(Add(a, b))
    if isinstance(e, Sub):
        a, b = _once(e.a), _once(e.b)
        if isinstance(a, Const) and isinstance(b, Const):
            return Const(a.val - b.val)
        if isinstance(b, Const) and b.val == 0:
            return a
        if isinstance(b, Const) and b.val < 0:
            return Add(a, Const(-b.val))
        if isinstance(a, Const) and a.val == 0:
            return Neg(b) if not isinstance(b, Const) else Const(-b.val)
        return Sub(a, b)
    if isinstance(e, Mul):
        a, b = _once(e.a), _once(e.b)
        if isinstance(a, Const) and isinstance(b, Const):
            return Const(a.val * b.val)
        for x, y in ((a, b), (b, a)):
            if isinstance(x, Const):
                if x.val == 1:
                    return y
                if x.val == 0:
                    return Const(0)
        # (1 << x) * y  ->  y << x
        for x, y in ((a, b), (b, a)):
            if isinstance(x, Shl) and isinstance(x.a, Const) and x.a.val == 1:
                return Shl(y, x.b)
        # fold repeated multiplication into a power (one `**` operator):
        # x*x -> x^2, x^k*x -> x^(k+1), x^j*x^k -> x^(j+k)
        def _pow_of(z):
            return (z.a, z.k) if isinstance(z, Pow) else (z, 1)
        ba, ka = _pow_of(a)
        bb, kb = _pow_of(b)
        if not isinstance(ba, Const) and ba == bb:
            return Pow(ba, ka + kb)
        # canonical: constant on the left
        if isinstance(b, Const):
            a, b = b, a
        return Mul(a, b)
    if isinstance(e, Neg):
        a = _once(e.a)
        if isinstance(a, Const):
            return Const(-a.val)
        if isinstance(a, Neg):
            return a.a
        return Neg(a)
    if isinstance(e, Pow):
        a = _once(e.a)
        if e.k == 1:
            return a
        return Pow(a, e.k)
    if isinstance(e, Shl):
        return Shl(_once(e.a), _once(e.b))
    if isinstance(e, Shr):
        return Shr(_once(e.a), e.k)
    if isinstance(e, Cmp):
        a, b = _once(e.a), _once(e.b)
        # (x - y) op 0  ->  x op y (exact over unbounded integers)
        if isinstance(a, Sub) and isinstance(b, Const) and b.val == 0:
            return Cmp(e.op, a.a, a.b)
        if isinstance(a, Sub) and isinstance(b, Const):
            # (x - y) op c -> x op (y + c): same cost, but Sub of two vars
            # often turns into a var-vs-expr compare that shares better
            return Cmp(e.op, a.a, _once(Add(a.b, b)))
        return Cmp(e.op, a, b)
    if isinstance(e, Eq):
        return Eq(_once(e.a), _once(e.b))
    if isinstance(e, Ne):
        return Ne(_once(e.a), _once(e.b))
    if isinstance(e, Ite):
        c, t, f = _once(e.c), _once(e.t), _once(e.f)
        if isinstance(c, Const):
            return t if c.val else f
        if t == f:
            return t
        return Ite(c, t, f)
    if isinstance(e, Mod2k):
        a = _once(e.a)
        # Reinterpreting the same or fewer low bits discards the inner
        # signedness. Widening an inner signed value cannot use this rule.
        if isinstance(a, Mod2k) and 0 < e.k <= a.k:
            return _once(Mod2k(a.a, e.k, e.signed))
        if isinstance(a, Const):
            v = a.val & ((1 << e.k) - 1)
            if e.signed and e.k > 0 and v >> (e.k - 1):
                v -= 1 << e.k
            return Const(v)
        return Mod2k(a, e.k, e.signed)
    if isinstance(e, BITWISE):
        # Children only; constants fold exactly through evaluate().
        if isinstance(e, Concat):
            rebuilt = Concat(tuple((_once(c), w) for c, w in e.parts))
        else:
            rebuilt = type(e)(*[_once(v) if isinstance(v, Expr) else v
                                for v in (getattr(e, f) for f in e.__dataclass_fields__)])
        return Const(evaluate(rebuilt, {})) if not variables(rebuilt) else rebuilt
    raise TypeError(e)


def simplify(e: Expr, rounds: int = 8) -> Expr:
    best = e
    for _ in range(rounds):
        nxt = _once(best)
        if nxt == best:
            break
        if cost(nxt) <= cost(best):
            best = nxt
        else:
            break
    return best
