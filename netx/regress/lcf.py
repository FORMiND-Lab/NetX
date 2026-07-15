"""Linear coefficient fitting (WolFEx Sec. IV-E).

Targets restricted expression families whose unknowns are linear:
  linear:      Y = a0 + sum ai*Xi
  polynomial:  Y = sum over monomials X^t (degree <= 2 here) of a_t * X^t
  comparator:  Y = (X1 op f(X2..Xn)) with f fitted linearly via boundary search

Coefficients are solved exactly over the rationals (fractions + Gaussian
elimination) from simulated samples, then integer-checked and verified by
the caller's CEC.
"""

from __future__ import annotations

import itertools
import random
from fractions import Fraction

from ..expr.ast import Add, Cmp, Const, Expr, Mul, Sub, Var, evaluate


def _solve_exact(A: list[list[int]], b: list[int]) -> list[Fraction] | None:
    """Solve A x = b over Q (least-norm not needed: we require consistency)."""
    m, n = len(A), len(A[0])
    M = [[Fraction(v) for v in row] + [Fraction(t)] for row, t in zip(A, b)]
    row = 0
    piv_cols = []
    for col in range(n):
        p = next((r for r in range(row, m) if M[r][col] != 0), None)
        if p is None:
            continue
        M[row], M[p] = M[p], M[row]
        pr = M[row]
        inv = 1 / pr[col]
        M[row] = [v * inv for v in pr]
        for r in range(m):
            if r != row and M[r][col] != 0:
                f = M[r][col]
                M[r] = [a - f * bb for a, bb in zip(M[r], M[row])]
        piv_cols.append(col)
        row += 1
        if row == m:
            break
    # consistency
    for r in range(row, m):
        if M[r][n] != 0:
            return None
    x = [Fraction(0)] * n
    for r, c in enumerate(piv_cols):
        x[c] = M[r][n]
    return x


def _mono_exprs(names: list[str], degree: int) -> list[tuple[Expr, tuple]]:
    """Monomial expressions up to `degree` over the words (1 = constant)."""
    out: list[tuple[Expr, tuple]] = [(Const(1), ())]
    for n in names:
        out.append((Var(n), (n,)))
    if degree >= 2:
        for a, b in itertools.combinations_with_replacement(names, 2):
            out.append((Mul(Var(a), Var(b)), (a, b)))
    return out


def _mono_val(mono: tuple, env: dict[str, int]) -> int:
    v = 1
    for n in mono:
        v *= env[n]
    return v


def _linear_combine(coeffs: list[int], terms: list[tuple[Expr, tuple]]) -> Expr:
    e: Expr | None = None
    for c, (te, mono) in zip(coeffs, terms):
        if c == 0:
            continue
        if not mono:
            part: Expr = Const(c)
        elif c == 1:
            part = te
        elif c == -1:
            part = Mul(Const(-1), te)
        else:
            part = Mul(Const(c), te)
        e = part if e is None else Add(e, part)
    if e is None:
        return Const(0)
    # fold trailing negative constant into Sub for cost-free negation
    return e


_P = (1 << 61) - 1  # Mersenne prime for the fast modular solve


def _solve_modp(A: list[list[int]], b: list[int]) -> list[int] | None:
    """Gaussian elimination mod _P; returns centered integer solution."""
    m, n = len(A), len(A[0])
    M = [[v % _P for v in row] + [t % _P] for row, t in zip(A, b)]
    row = 0
    piv = []
    for col in range(n):
        p = next((r for r in range(row, m) if M[r][col]), None)
        if p is None:
            continue
        M[row], M[p] = M[p], M[row]
        inv = pow(M[row][col], _P - 2, _P)
        M[row] = [(v * inv) % _P for v in M[row]]
        for r in range(m):
            if r != row and M[r][col]:
                f = M[r][col]
                M[r] = [(a - f * bb) % _P for a, bb in zip(M[r], M[row])]
        piv.append(col)
        row += 1
        if row == m:
            break
    for r in range(row, m):
        if M[r][n]:
            return None
    x = [0] * n
    for r, c in enumerate(piv):
        v = M[r][n]
        x[c] = v - _P if v > _P // 2 else v
    return x


def fit_family(samples: list[tuple[dict[str, int], int]], names: list[str],
               degree: int, mod: int | None) -> Expr | None:
    terms = _mono_exprs(names, degree)
    A = [[_mono_val(m, env) for _e, m in terms] for env, _ in samples]
    b = [t for _, t in samples]
    if len(terms) > 60:
        coeffs = _solve_modp(A, b)
        if coeffs is None:
            return None
    else:
        x = _solve_exact(A, b)
        if x is None:
            return None
        if any(v.denominator != 1 for v in x):
            return None
        coeffs = [int(v) for v in x]
    e = _linear_combine(coeffs, terms)
    for env, t in samples:
        v = evaluate(e, env)
        if mod is not None:
            if (v - t) % mod:
                return None
        elif v != t:
            return None
    return e


def lcf_fit(samples: list[tuple[dict[str, int], int]], names: list[str],
            mod: int | None) -> Expr | None:
    """Try linear then degree-2 polynomial fitting on the given samples."""
    if len(samples) < len(names) + 2:
        return None
    e = fit_family(samples, names, 1, mod)
    if e is not None:
        return e
    need = 1 + len(names) + len(names) * (len(names) + 1) // 2 + 2
    if len(samples) >= need:
        return fit_family(samples, names, 2, mod)
    return None


def lcf_comparator(nl, po, names: list[str], widths: dict[str, int],
                   sample_fn, rng: random.Random,
                   signed_views: set[str] | None = None,
                   n_ctx: int = 24) -> Expr | None:
    """Fit Y = (X1 op f(rest)) by boundary binary search (Sec. IV-E).

    sample_fn(env) -> PO value (0/1) for a raw env of word values.
    Works on the *unsigned raw* domain of X1 and reports thresholds in the
    signed view when X1 is marked signed (caller passes evaluation views).
    """
    signed_views = signed_views or set()

    def view(nm: str, raw: int) -> int:
        w = widths[nm]
        if nm in signed_views and w > 1 and raw >> (w - 1):
            return raw - (1 << w)
        return raw

    for x1 in names:
        rest = [n for n in names if n != x1]
        w1 = widths[x1]
        n_dom = 1 << w1
        half = 1 << (w1 - 1)

        def dom_at(i: int) -> int:
            """i-th raw value when the domain is ordered by (viewed) value."""
            if x1 in signed_views and w1 > 1:
                return (half + i) % n_dom     # most negative first
            return i

        # sample contexts; find boundary(X1) per context by binary search
        ctxs = []
        for _ in range(n_ctx):
            ctxs.append({n: rng.getrandbits(widths[n]) for n in rest})
        rows: list[tuple[dict[str, int], int]] = []
        direction = None  # '>' style (1 for large x1) or '<' style
        ok = True
        for ctx in ctxs:
            def f(rawv: int) -> int:
                env = dict(ctx)
                env[x1] = rawv
                return sample_fn(env)

            y_lo, y_hi = f(dom_at(0)), f(dom_at(n_dom - 1))
            if y_lo == y_hi:
                # constant in this context; boundary outside range — usable
                # only if truly constant; sample a midpoint to confirm
                if f(dom_at(n_dom // 2)) != y_lo:
                    ok = False
                    break
                continue
            d = ">" if (y_lo, y_hi) == (0, 1) else "<"
            if direction is None:
                direction = d
            elif direction != d:
                ok = False
                break
            # binary search first index where value flips (monotone check light)
            lo, hi = 0, n_dom - 1
            while lo + 1 < hi:
                mid = (lo + hi) // 2
                if f(dom_at(mid)) == y_lo:
                    lo = mid
                else:
                    hi = mid
            flip_val = view(x1, dom_at(hi))   # first x1 value giving y_hi
            env = {n: view(n, ctx[n]) for n in rest}
            # for '>': Y=1 iff x1 >= flip_val  -> boundary f = flip_val - 1 with '>'
            rows.append((env, flip_val))
        if not ok or direction is None or len(rows) < min(4, len(ctxs)):
            continue
        # fit f(rest) linearly: threshold value per context
        thr = lcf_fit(rows, rest, None)
        if thr is None:
            continue
        if direction == ">":
            e: Expr = Cmp(">=", Var(x1), thr)
        else:
            e = Cmp("<", Var(x1), thr)
        return e
    return None
