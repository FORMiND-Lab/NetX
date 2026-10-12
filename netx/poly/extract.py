"""Word-level subexpression extraction from a PI polynomial (WolFEx Alg. 1).

Given multilinear P over PI bit variables and the PI word table, recursively
find P = PQ * PD + PR where PD is the polynomial of a single-word
subexpression X^k, k^X, or (X==k), and PQ, PR are free of X's bits.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..expr.ast import (Add, Const, Eq, Expr, Mul, Pow, Shl, Var)
from .poly import EMPTY, Poly


@dataclass
class WordVars:
    name: str
    bits: list[int]          # poly var ids, LSB first
    signed: bool = False     # interpretation used when matching X^k


class ExtractFail(Exception):
    pass


def _mul(a: Expr, b: Expr) -> Expr:
    if isinstance(a, Const) and a.val == 1:
        return b
    if isinstance(b, Const) and b.val == 1:
        return a
    return Mul(a, b)


def _add(a: Expr, b: Expr) -> Expr:
    if isinstance(a, Const) and a.val == 0:
        return b
    if isinstance(b, Const) and b.val == 0:
        return a
    return Add(a, b)


def _word_pow_poly(w: WordVars, k: int, signed: bool, mod_bits) -> Poly:
    return Poly.word(w.bits, signed=signed, mod_bits=mod_bits).pow(k)


def _exp2_poly(w: WordVars, mod_bits) -> Poly | None:
    """Polynomial of 2**X = prod_i (1 + (2^(2^i) - 1) x_i); None if too wide."""
    if len(w.bits) > 16:
        return None
    p = Poly.const(1, mod_bits)
    for i, b in enumerate(w.bits):
        f = Poly.const(1, mod_bits)
        f.add_inplace(Poly.var(b, mod_bits), (1 << (1 << i)) - 1)
        p = p * f
        if len(p) > 200_000:
            return None
    return p


def _try_divisor(P: Poly, w: WordVars, PD: Poly, lead_coeff: int,
                 xbits: set[int]) -> tuple[Poly, Poly] | None:
    """Try P = PQ*PD + PR with PQ, PR free of w's bits.

    lead_coeff is the coefficient of the pure {x0} monomial in PD, so
    PQ = (P/x0 restricted to X-free monomials) / lead_coeff.
    """
    x0 = w.bits[0]
    PQ = P.quotient(x0).remainder_wrt(xbits - {x0})
    if not PQ.t:
        return None
    if lead_coeff != 1:
        if any(c % lead_coeff for c in PQ.t.values()):
            return None
        PQ = Poly({k: c // lead_coeff for k, c in PQ.t.items()}, P.mod_bits)
    PR = P - PQ * PD
    if PR.variables() & xbits:
        return None
    return PQ, PR


def poly_extract(P: Poly, words: list[WordVars], depth: int = 0,
                 exp_base: int = 2, max_depth: int = 40) -> Expr:
    """Algorithm 1 (POLY-EXTRACT). Raises ExtractFail when stuck."""
    if P.is_const():
        return Const(P.const_val())
    if depth > max_depth:
        raise ExtractFail("depth")
    pvars = P.variables()
    mod_bits = P.mod_bits

    for w in words:
        xbits = set(w.bits)
        if w.bits[0] not in pvars:
            # Alg.1 keys on the LSB; if only upper bits appear we skip (they
            # can still be handled by the caller's bit-level fallback).
            continue
        # --- X^k, largest k first (Sec. IV-B) --------------------------------
        kmax = max((len(k & xbits) for k in P.t), default=0)
        for k in range(kmax, 0, -1):
            for signed in ((False,) if len(w.bits) == 1 else (False, True)):
                PD = _word_pow_poly(w, k, signed, mod_bits)
                got = _try_divisor(P, w, PD, 1, xbits)
                if got is None:
                    continue
                PQ, PR = got
                EQ = poly_extract(PQ, words, depth + 1, exp_base, max_depth)
                ER = poly_extract(PR, words, depth + 1, exp_base, max_depth)
                base: Expr = Var(w.name)
                ED: Expr = base if k == 1 else Pow(base, k)
                if signed:
                    w.signed = True
                return _add(_mul(EQ, ED), ER)
        # --- k^X (k=2: shift) -------------------------------------------------
        PD = _exp2_poly(w, mod_bits)
        if PD is not None:
            got = _try_divisor(P, w, PD, (1 << 1) - 1, xbits)
            if got is not None:
                PQ, PR = got
                EQ = poly_extract(PQ, words, depth + 1, exp_base, max_depth)
                ER = poly_extract(PR, words, depth + 1, exp_base, max_depth)
                # EQ * 2**X == EQ << X
                return _add(Shl(EQ, Var(w.name)), ER)
        # --- (X == k) ----------------------------------------------------------
        if len(w.bits) <= 10:
            n = 1 << len(w.bits)
            evals = [P.assign({b: (j >> i) & 1 for i, b in enumerate(w.bits)})
                     for j in range(n)]
            base_p = None
            special = None
            for j in range(n):
                # try j as the special value: all others must agree
                others = [evals[i] for i in range(n) if i != j]
                if all(o == others[0] for o in others) and evals[j] != others[0]:
                    special, base_p = j, others[0]
                    break
            if special is not None and base_p is not None:
                from ..expr.ast import Ite, cost as _cost
                PQ = evals[special] - base_p
                EQ = poly_extract(PQ, words, depth + 1, exp_base, max_depth)
                ER = poly_extract(base_p, words, depth + 1, exp_base, max_depth)
                guard = Eq(Var(w.name), Const(special))
                e_mul = _add(_mul(EQ, guard), ER)
                try:
                    # alternative: if-then-else on the branch polynomials
                    ET = poly_extract(evals[special], words, depth + 1,
                                      exp_base, max_depth)
                    e_ite = Ite(guard, ET, ER)
                    return e_ite if _cost(e_ite) < _cost(e_mul) else e_mul
                except ExtractFail:
                    return e_mul
    # --- single-word affine-mod fallback: matches (a + b*X) mod 2^k ---------
    # (arises from narrow intermediate wires in the original RTL, e.g.
    #  `wire [2:0] t = 1 - in1;` used in a wider context)
    for w in words:
        xbits = set(w.bits)
        if pvars and pvars <= xbits and len(w.bits) <= 10:
            n = 1 << len(w.bits)
            f = []
            for v in range(n):
                pv = P.assign({b: (v >> i) & 1 for i, b in enumerate(w.bits)})
                if not pv.is_const():
                    break
                f.append(pv.const_val())
            if len(f) == n:
                # bit-select: f(v) == (v >> j) & 1 (or complement), cost 1
                from ..expr.ast import Mod2k, Shr
                for j in range(len(w.bits)):
                    sel = [(v >> j) & 1 for v in range(n)]
                    if f == sel:
                        return Mod2k(Shr(Var(w.name), j), 1) if j else \
                            Mod2k(Var(w.name), 1)
                    if f == [1 - s for s in sel]:
                        inner = Mod2k(Shr(Var(w.name), j), 1) if j else \
                            Mod2k(Var(w.name), 1)
                        return _add(Const(1), _mul(Const(-1), inner))
                lo = min(f)
                span = max(f) - lo
                k0 = 1
                while (1 << k0) <= span:
                    k0 += 1
                for k, signed in ((k, s) for k in (k0, k0 + 1)
                                  for s in (False, True)):
                    m = 1 << k
                    def vv(v: int) -> int:
                        if signed and v >> (len(w.bits) - 1):
                            return v - n
                        return v
                    a = f[0] - lo
                    b = (f[1] - lo - a) if n > 1 else 0
                    if all((a + b * vv(v)) % m == (f[v] - lo) % m
                           for v in range(n)):
                        from ..expr.ast import Mod2k
                        inner: Expr = Const(a)
                        if b == 1:
                            inner = _add(Var(w.name), Const(a))
                        elif b != 0:
                            inner = _add(_mul(Const(b), Var(w.name)), Const(a))
                        if signed:
                            w.signed = True
                        return _add(Mod2k(inner, k), Const(lo))
    # --- small-word case split: nested (X==j) ? Ej : ... over X's domain -----
    # (multiplexers selected by a small multi-bit word, e.g. test07)
    if depth < max_depth - 8:
        cands = [w for w in words
                 if 2 <= len(w.bits) <= 3 and set(w.bits) & pvars]
        if cands:
            w = min(cands, key=lambda w: len(w.bits))
            from ..expr.ast import Ite
            n = 1 << len(w.bits)
            branches = []
            try:
                for j in range(n):
                    Pj = P.assign({b: (j >> i) & 1
                                   for i, b in enumerate(w.bits)})
                    branches.append(
                        poly_extract(Pj, [x for x in words if x is not w],
                                     depth + 8, exp_base, max_depth))
            except ExtractFail:
                branches = None
            if branches is not None:
                e = branches[-1]
                for j in range(n - 2, -1, -1):
                    if branches[j] == e:
                        continue
                    e = Ite(Eq(Var(w.name), Const(j)), branches[j], e)
                return e
    # --- bit-level fallback: 1-bit words can appear as plain variables -------
    bit_words = {w.bits[0]: w.name for w in words if len(w.bits) == 1}
    if pvars <= set(bit_words):
        e: Expr = Const(P.const_val())
        for mono, c in P.t.items():
            if mono == EMPTY:
                continue
            m: Expr = Const(c)
            for v in sorted(mono):
                m = _mul(m, Var(bit_words[v]))
            e = _add(e, m)
        return e
    raise ExtractFail(f"no divisor found ({len(P)} terms)")
