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
    terms: list[Expr] = []
    stack: list[Expr] = [e]
    while stack:
        cur = stack.pop()
        if isinstance(cur, Add):
            stack.append(cur.b)
            stack.append(cur.a)
        else:
            terms.append(cur)
    if len(terms) < 3:
        return e
    if any(isinstance(t, Mul) for t in terms):
        changed = True
        while changed:
            changed = False
            for i in range(len(terms)):
                if not isinstance(terms[i], Mul):
                    continue
                for j in range(i + 1, len(terms)):
                    if not isinstance(terms[j], Mul):
                        continue
                    f = _factor_pair(terms[i], terms[j])
                    if f is not None:
                        terms[i] = f
                        del terms[j]
                        changed = True
                        break
                if changed:
                    break
    # Integer addition is associative. Preserve logarithmic AST depth iteratively
    # so a large recovered datapath survives the public expression parser.
    layer = terms
    while len(layer) > 1:
        nxt: list[Expr] = []
        i = 0
        n = len(layer)
        while i + 1 < n:
            nxt.append(Add(layer[i], layer[i + 1]))
            i += 2
        if i < n:
            nxt.append(layer[i])
        layer = nxt
    return layer[0]


def _simplify_add(a: Expr, b: Expr, *, run_chain: bool = True) -> Expr:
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
    return _factor_chain(Add(a, b)) if run_chain else Add(a, b)


def _once(e: Expr) -> Expr:
    from .ast import children

    vals: list[Expr] = []
    # (node, done, parent_is_add)
    stack: list[tuple[Expr, bool, bool]] = [(e, False, False)]
    while stack:
        cur, done, parent_is_add = stack.pop()
        if not done:
            if isinstance(cur, (Var, Const)):
                vals.append(cur)
                continue
            stack.append((cur, True, parent_is_add))
            is_add = isinstance(cur, Add)
            kids = [p for p, _w in cur.parts] if isinstance(cur, Concat) else children(cur)
            for k in reversed(kids):
                stack.append((k, False, is_add))
            continue

        if isinstance(cur, Add):
            b, a = vals.pop(), vals.pop()
            vals.append(_simplify_add(a, b, run_chain=not parent_is_add))
        elif isinstance(cur, Sub):
            b, a = vals.pop(), vals.pop()
            if isinstance(a, Const) and isinstance(b, Const):
                vals.append(Const(a.val - b.val))
            elif isinstance(b, Const) and b.val == 0:
                vals.append(a)
            elif isinstance(b, Const) and b.val < 0:
                vals.append(Add(a, Const(-b.val)))
            elif isinstance(a, Const) and a.val == 0:
                vals.append(Neg(b) if not isinstance(b, Const) else Const(-b.val))
            else:
                vals.append(Sub(a, b))
        elif isinstance(cur, Mul):
            b, a = vals.pop(), vals.pop()
            if isinstance(a, Const) and isinstance(b, Const):
                vals.append(Const(a.val * b.val))
                continue
            folded = None
            for x, y in ((a, b), (b, a)):
                if isinstance(x, Const):
                    if x.val == 1:
                        folded = y; break
                    if x.val == 0:
                        folded = Const(0); break
            if folded is not None:
                vals.append(folded)
                continue
            for x, y in ((a, b), (b, a)):
                if isinstance(x, Shl) and isinstance(x.a, Const) and x.a.val == 1:
                    folded = Shl(y, x.b); break
            if folded is not None:
                vals.append(folded)
                continue
            ba, ka = (a.a, a.k) if isinstance(a, Pow) else (a, 1)
            bb, kb = (b.a, b.k) if isinstance(b, Pow) else (b, 1)
            if not isinstance(ba, Const) and ba == bb:
                vals.append(Pow(ba, ka + kb))
                continue
            if isinstance(b, Const):
                a, b = b, a
            vals.append(Mul(a, b))
        elif isinstance(cur, Neg):
            a = vals.pop()
            if isinstance(a, Const):
                vals.append(Const(-a.val))
            elif isinstance(a, Neg):
                vals.append(a.a)
            else:
                vals.append(Neg(a))
        elif isinstance(cur, Pow):
            a = vals.pop()
            vals.append(a if cur.k == 1 else Pow(a, cur.k))
        elif isinstance(cur, Shl):
            b, a = vals.pop(), vals.pop()
            vals.append(Shl(a, b))
        elif isinstance(cur, Shr):
            vals.append(Shr(vals.pop(), cur.k))
        elif isinstance(cur, Cmp):
            b, a = vals.pop(), vals.pop()
            if isinstance(a, Sub) and isinstance(b, Const) and b.val == 0:
                vals.append(Cmp(cur.op, a.a, a.b))
            elif isinstance(a, Sub) and isinstance(b, Const):
                vals.append(Cmp(cur.op, a.a, _simplify_add(a.b, b, run_chain=True)))
            else:
                vals.append(Cmp(cur.op, a, b))
        elif isinstance(cur, Eq):
            b, a = vals.pop(), vals.pop()
            vals.append(Eq(a, b))
        elif isinstance(cur, Ne):
            b, a = vals.pop(), vals.pop()
            vals.append(Ne(a, b))
        elif isinstance(cur, Ite):
            f_e, t_e, c_e = vals.pop(), vals.pop(), vals.pop()
            if isinstance(c_e, Const):
                vals.append(t_e if c_e.val else f_e)
            elif t_e == f_e:
                vals.append(t_e)
            else:
                vals.append(Ite(c_e, t_e, f_e))
        elif isinstance(cur, Mod2k):
            a = vals.pop()
            k, signed = cur.k, cur.signed
            while isinstance(a, Mod2k) and 0 < k <= a.k:
                a = a.a
            if isinstance(a, Const):
                v = a.val & ((1 << k) - 1)
                if signed and k > 0 and v >> (k - 1):
                    v -= 1 << k
                vals.append(Const(v))
            else:
                vals.append(Mod2k(a, k, signed))
        elif isinstance(cur, BITWISE):
            if isinstance(cur, Concat):
                n = len(cur.parts)
                sp = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                rebuilt = Concat(tuple((c_e, w) for c_e, (_p, w) in zip(sp, cur.parts)))
            else:
                fields = [getattr(cur, f) for f in cur.__dataclass_fields__]
                n_expr = sum(isinstance(v, Expr) for v in fields)
                svals = vals[-n_expr:] if n_expr else []
                if n_expr:
                    del vals[-n_expr:]
                it = iter(svals)
                rebuilt = type(cur)(*[next(it) if isinstance(v, Expr) else v for v in fields])
            vals.append(Const(evaluate(rebuilt, {})) if not variables(rebuilt) else rebuilt)
        else:
            raise TypeError(cur)
    return vals[0]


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
