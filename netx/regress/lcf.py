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
import time
from fractions import Fraction

from ..expr.ast import Add, Cmp, Const, Expr, Ite, Mul, Sub, Var, evaluate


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


def _mono_from(m: tuple) -> Expr:
    e: Expr | None = None
    for n in m:
        e = Var(n) if e is None else Mul(e, Var(n))
    return e if e is not None else Const(1)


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


def _solve_mod2k(A: list[list[int]], b: list[int], k: int) -> list[int] | None:
    """One solution of A x = b (mod 2^k) by bitwise Hensel lifting: solve
    mod 2 with GF(2) elimination, subtract, halve, repeat.  Free variables
    take 0.  Needed because narrow-word samples are only correct mod 2^k;
    an exact-over-Z solve has nothing to work with there."""
    m, n = len(A), len(A[0])
    x = [0] * n
    Ai = [row[:] for row in A]
    bi = [t % (1 << k) for t in b]
    for bit in range(k):
        M = [[Ai[r][c] & 1 for c in range(n)] + [bi[r] & 1]
             for r in range(m)]
        row, piv = 0, []
        for col in range(n):
            p = next((r for r in range(row, m) if M[r][col]), None)
            if p is None:
                continue
            M[row], M[p] = M[p], M[row]
            for r in range(m):
                if r != row and M[r][col]:
                    M[r] = [a ^ bb for a, bb in zip(M[r], M[row])]
            piv.append(col)
            row += 1
            if row == m:
                break
        if any(M[r][n] for r in range(row, m)):
            return None
        y = [0] * n
        for r, c in enumerate(piv):
            y[c] = M[r][n]
        for c in range(n):
            if y[c]:
                x[c] |= 1 << bit
        bi = [(bi[r] - sum(Ai[r][c] * y[c] for c in range(n))) >> 1
              for r in range(m)]
    mod = 1 << k
    return [v - mod if (v % mod) >= mod // 2 else v % mod for v in x]


def _center_val(t: int, mod: int | None) -> int:
    if mod is None:
        return t
    t %= mod
    return t - mod if t >= mod // 2 else t


def fit_family(samples: list[tuple[dict[str, int], int]], names: list[str],
               degree: int, mod: int | None) -> Expr | None:
    terms = _mono_exprs(names, degree)
    A = [[_mono_val(m, env) for _e, m in terms] for env, _ in samples]
    # centered lift: wrap-free small-magnitude samples of possibly-negative
    # functions land on their true integer values
    b = [_center_val(t, mod) for _, t in samples]
    coeffs = None
    if len(terms) > 60:
        coeffs = _solve_modp(A, b)
    else:
        x = _solve_exact(A, b)
        if x is not None and all(v.denominator == 1 for v in x):
            coeffs = [int(v) for v in x]
    if coeffs is None and mod is not None and mod & (mod - 1) == 0:
        # exact-over-Z failed (samples wrapped: narrow words); the system
        # is still perfectly determined modulo 2^k
        coeffs = _solve_mod2k(A, [t for _, t in samples],
                              mod.bit_length() - 1)
    if coeffs is None:
        return None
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


def lcf_ctrl_quadratic(samples: list[tuple[dict[str, int], int]],
                       multi: list[str], ctrls: list[str],
                       mod: int | None, ctrl_deg: int = 1) -> Expr | None:
    """Fit Y = sum over datapath monomials (deg<=2 in multi) optionally
    gated by a product of up to `ctrl_deg` 1-bit controls.

    Covers `sel ? a*b : 0` lanes (ctrl_deg=1) and one level of nested muxes
    (ctrl_deg=2). Solved with numpy least squares on wrap-free samples,
    rounded and exactly re-verified on every sample.
    """
    import itertools
    import numpy as np

    base_terms = _mono_exprs(multi, 2)
    guards: list[tuple[str, ...]] = [()]
    guards += [(c,) for c in ctrls]
    if ctrl_deg >= 2:
        guards += [tuple(p) for p in itertools.combinations(ctrls, 2)]
    terms: list[tuple[Expr, tuple, tuple[str, ...]]] = []
    for g in guards:
        for te, m in base_terms:
            if not m and not g:
                e: Expr = te                     # the constant-1 monomial
            elif not m:
                e = Var(g[0])
                for c in g[1:]:
                    e = Mul(e, Var(c))
            else:
                e = te
                for c in g:
                    e = Mul(Var(c), e)
            terms.append((e, m, g))
    if len(samples) < len(terms) + 8:
        return None

    def gval(g, env):
        v = 1
        for c in g:
            v *= env[c]
        return v

    A = np.array([[_mono_val(m, env) * gval(g, env)
                   for _te, m, g in terms] for env, _ in samples],
                 dtype=np.float64)
    b = np.array([_center_val(t, mod) for _, t in samples], dtype=np.float64)
    try:
        x, *_ = np.linalg.lstsq(A, b, rcond=None)
    except np.linalg.LinAlgError:
        return None
    coeffs = [int(round(v)) for v in x]
    by_key = {(m, g): cf for cf, (_te, m, g) in zip(coeffs, terms)}
    # pre-scan `p - c*p` pairs: emit as (c ? 0 : p), skip both raw terms
    paired: set = set()
    parts: list[Expr] = []
    for cf, (_te, m, g) in zip(coeffs, terms):
        if cf == 0 or not m or len(g) != 1:
            continue
        base_cf = by_key.get((m, ()), 0)
        if base_cf == -cf and (m, ()) not in paired:
            base: Expr = _mono_from(m)
            if base_cf != 1:
                base = Mul(Const(base_cf), base)
            parts.append(Ite(Var(g[0]), Const(0), base))
            paired.add((m, g))
            paired.add((m, ()))
    for cf, (te, m, g) in zip(coeffs, terms):
        if cf == 0 or (m, g) in paired:
            continue
        part: Expr = te if (m or g) else Const(cf)
        if (m or g) and cf != 1:
            part = Mul(Const(cf), part)
        parts.append(part)
    e: Expr | None = None
    for part in parts:
        e = part if e is None else Add(e, part)
    if e is None:
        e = Const(0)
    for env, t in samples:
        v = evaluate(e, env)
        if mod is not None:
            if (v - t) % mod:
                return None
        elif v != t:
            return None
    return e


def lcf_comparator(nl, po, names: list[str], widths: dict[str, int],
                   sample_fn, rng: random.Random,
                   signed_views: set[str] | None = None,
                   n_ctx: int = 24, batch_fn=None,
                   deadline_monotonic: float | None = None) -> Expr | None:
    """Fit Y = (X1 op f(rest)) by boundary binary search (Sec. IV-E).

    sample_fn(env) -> PO value (0/1) for a raw env of word values;
    batch_fn(envs) -> list of PO values (vectorized; falls back to sample_fn).
    All per-context binary searches advance in lockstep so each step costs
    one bit-parallel simulation batch instead of n_ctx sequential ones.
    """
    signed_views = signed_views or set()
    if batch_fn is None:
        def batch_fn(envs):
            return [sample_fn(e) for e in envs]

    def view(nm: str, raw: int) -> int:
        w = widths[nm]
        if nm in signed_views and w > 1 and raw >> (w - 1):
            return raw - (1 << w)
        return raw

    for x1 in names:
        if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
            return None
        w1 = widths[x1]
        if w1 > 128 or (w1 <= 1 and len(names) > 16):
            continue
        rest = [n for n in names if n != x1]
        n_dom = 1 << w1
        half = 1 << (w1 - 1)

        def dom_at(i: int) -> int:
            """i-th raw value when the domain is ordered by (viewed) value."""
            if x1 in signed_views and w1 > 1:
                return (half + i) % n_dom     # most negative first
            return i

        ctxs = [{n: rng.getrandbits(widths[n]) for n in rest}
                for _ in range(n_ctx)]

        def probe(idxs: list[int]) -> list[int]:
            envs = []
            for ctx, i in zip(ctxs, idxs):
                env = dict(ctx)
                env[x1] = dom_at(i)
                envs.append(env)
            return batch_fn(envs)

        y_lo = probe([0] * len(ctxs))
        y_hi = probe([n_dom - 1] * len(ctxs))
        y_mid = probe([n_dom // 2] * len(ctxs))
        active, direction, ok = [], None, True
        for j in range(len(ctxs)):
            if y_lo[j] == y_hi[j]:
                if y_mid[j] != y_lo[j]:
                    ok = False
                    break
                continue
            d = ">" if (y_lo[j], y_hi[j]) == (0, 1) else "<"
            if direction is None:
                direction = d
            elif direction != d:
                ok = False
                break
            active.append(j)
        if not ok or direction is None or \
                len(active) < min(4, len(ctxs)):
            continue
        # lockstep binary search: first index where the output flips
        lo = {j: 0 for j in active}
        hi = {j: n_dom - 1 for j in active}
        while any(lo[j] + 1 < hi[j] for j in active):
            if deadline_monotonic is not None and time.monotonic() >= deadline_monotonic:
                return None
            mids = {j: (lo[j] + hi[j]) // 2 for j in active}
            idxs = [mids.get(j, 0) for j in range(len(ctxs))]
            ys = probe(idxs)
            for j in active:
                if lo[j] + 1 < hi[j]:
                    if ys[j] == y_lo[j]:
                        lo[j] = mids[j]
                    else:
                        hi[j] = mids[j]
        rows = []
        for j in active:
            flip_val = view(x1, dom_at(hi[j]))
            env = {n: view(n, ctxs[j][n]) for n in rest}
            rows.append((env, flip_val))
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
