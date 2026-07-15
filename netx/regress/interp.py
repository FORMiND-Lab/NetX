"""Exact sparse word-level polynomial interpolation (NetX PoC `derive` op).

Deterministically recovers Y = P(X1..Xn) with integer coefficients:
  1. probe per-word degrees on small-domain samples (finite differences);
  2. build the monomial basis {prod Xi^ei | ei <= di, total degree <= cap};
  3. solve the coefficient system exactly over Q on small-domain samples
     (centered mod-2^l lift so negative-coefficient functions stay exact);
  4. integer-check, then confirm on full-domain random samples mod 2^l.

Small domains keep magnitudes below 2^(l-1) so truncation never wraps during
fitting; the caller's CEC provides soundness on the full domain.
"""

from __future__ import annotations

import itertools
import random

from ..expr.ast import Add, Const, Expr, Mul, Pow, Var, evaluate
from .lcf import _solve_exact


def _centered(t: int, mod: int | None) -> int:
    if mod is None:
        return t
    t %= mod
    return t - mod if t >= mod // 2 else t


def _mono_expr(mono: dict[str, int]) -> Expr:
    e: Expr | None = None
    for n, p in sorted(mono.items()):
        f: Expr = Var(n) if p == 1 else Pow(Var(n), p)
        e = f if e is None else Mul(e, f)
    return e if e is not None else Const(1)


def _mono_val(mono: dict[str, int], env: dict[str, int]) -> int:
    v = 1
    for n, p in mono.items():
        v *= env[n] ** p
    return v


def word_interpolate(fun, names: list[str], widths: dict[str, int],
                     mod: int | None, rng: random.Random,
                     signed_views: set[str] | None = None,
                     max_deg: int = 3, total_deg: int = 4,
                     max_terms: int = 140) -> Expr | None:
    """fun(envs: list[dict]) -> list[int] raw PO values (mod 2^l).

    Returned expression evaluates over the *viewed* (signed-adjusted) values;
    envs passed to `fun` always contain raw unsigned word values.

    Sampling uses small-magnitude values so truncated outputs do not wrap
    during fitting; several sample bounds are tried since the safe bound
    depends on the (unknown) coefficient magnitudes.
    """
    for bound_bits in (4, 3, 6):
        e = _interpolate_at(fun, names, widths, mod, rng, signed_views or set(),
                            max_deg, total_deg, max_terms, bound_bits)
        if e is not None:
            return e
    return None


def _interpolate_at(fun, names, widths, mod, rng, signed_views,
                    max_deg, total_deg, max_terms, bound_bits) -> Expr | None:
    def small(nm: str) -> int:
        # small-magnitude raw value; for signed views also small negatives
        w = widths[nm]
        bound = min(w, bound_bits)
        v = rng.getrandbits(bound)
        if nm in signed_views and w > 1 and rng.random() < 0.5:
            return (-v) % (1 << w)     # small negative in raw form
        return v

    def view(nm: str, raw: int) -> int:
        w = widths[nm]
        if nm in signed_views and w > 1 and raw >> (w - 1):
            return raw - (1 << w)
        return raw

    # ---- 1. degree probing -------------------------------------------------
    degs: dict[str, int] = {}
    for nm in names:
        # evaluate along nm at max_deg+2 points, twice with different contexts
        deg = 0
        for _trial in range(2):
            ctx = {k: small(k) for k in names}
            # never probe outside the word's raw domain
            pts = list(range(min(max_deg + 2, 1 << widths[nm])))
            envs = []
            for t in pts:
                e = dict(ctx)
                e[nm] = t
                envs.append(e)
            ys = [_centered(v, mod) for v in fun(envs)]
            # finite differences
            d, cur = 0, ys
            while len(cur) > 1 and any(x != cur[0] for x in cur):
                cur = [b - a for a, b in zip(cur, cur[1:])]
                d += 1
            if d > max_deg:
                return None            # not polynomial in this word (e.g. shift)
            deg = max(deg, d)
        degs[nm] = deg
    active = [nm for nm in names if degs[nm] > 0]
    if not active:
        pass  # constant function; basis will be just {1}

    # ---- 2. basis ----------------------------------------------------------
    ranges = [range(degs[nm] + 1) for nm in active]
    basis: list[dict[str, int]] = []
    for combo in itertools.product(*ranges):
        if sum(combo) <= total_deg:
            basis.append({nm: p for nm, p in zip(active, combo) if p})
    if len(basis) > max_terms:
        basis = [b for b in basis if sum(b.values()) <= 2]
        if len(basis) > max_terms:
            return None

    # ---- 3. exact solve on small domain -------------------------------------
    n_samp = len(basis) + max(8, len(basis) // 2)
    envs_raw = [{nm: small(nm) for nm in names} for _ in range(n_samp)]
    ys = [_centered(v, mod) for v in fun(envs_raw)]
    envs_v = [{nm: view(nm, e[nm]) for nm in names} for e in envs_raw]
    A = [[_mono_val(m, ev) for m in basis] for ev in envs_v]
    x = _solve_exact(A, ys)
    if x is None or any(v.denominator != 1 for v in x):
        return None
    coeffs = [int(v) for v in x]

    e: Expr | None = None
    for c, m in zip(coeffs, basis):
        if c == 0:
            continue
        me = _mono_expr(m)
        if not m:
            part: Expr = Const(c)
        elif c == 1:
            part = me
        else:
            part = Mul(Const(c), me)
        e = part if e is None else Add(e, part)
    if e is None:
        e = Const(0)

    # ---- 4. full-domain confirmation ----------------------------------------
    envs_raw = [{nm: rng.getrandbits(widths[nm]) for nm in names}
                for _ in range(64)]
    ys = fun(envs_raw)
    for er, y in zip(envs_raw, ys):
        ev = {nm: view(nm, er[nm]) for nm in names}
        v = evaluate(e, ev)
        if mod is not None:
            if (v - y) % mod:
                return None
        elif v != y:
            return None
    return e
