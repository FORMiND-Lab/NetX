"""Backward polynomial rewriting (function extraction) over a netlist.

Starting from the word polynomial of a PO word (sum of 2^i * y_i), substitute
gate outputs by the algebraic models of their fanins in reverse topological
order until only PI variables remain.

Gate models (Boolean -> Z):
  not a        -> 1 - a
  and(a,b,...) -> a*b*...
  or(a,b)      -> a + b - ab            (n-ary by folding)
  xor(a,b)     -> a + b - 2ab           (n-ary by folding)
  nand/nor/xnor = 1 - (and/or/xor)

`mod_bits` enables truncation-aware coefficient reduction (WolFEx Sec. V-A).
`max_terms` aborts on blowup (raise RewriteBlowup) so callers can fall back.

The inner loop keeps a variable -> monomial index so each substitution only
touches the terms that actually contain the substituted gate output.
"""

from __future__ import annotations

from collections import defaultdict

from ..circuit.netlist import Gate, Netlist
from .poly import Poly


class RewriteBlowup(Exception):
    pass


def _gate_poly(g: Gate, mod_bits: int | None, var_poly) -> Poly:
    ins = [var_poly(i) for i in g.ins]

    def AND(ps):
        p = ps[0]
        for q in ps[1:]:
            p = p * q
        return p

    def OR(ps):
        p = ps[0]
        for q in ps[1:]:
            p = p + q - p * q
        return p

    def XOR(ps):
        p = ps[0]
        for q in ps[1:]:
            pq = p * q
            p = p + q - pq.scale(2)
        return p

    k = g.kind
    if k == "buf":
        return ins[0]
    if k == "not":
        return Poly.const(1, mod_bits) - ins[0]
    if k == "and":
        return AND(ins)
    if k == "nand":
        return Poly.const(1, mod_bits) - AND(ins)
    if k == "or":
        return OR(ins)
    if k == "nor":
        return Poly.const(1, mod_bits) - OR(ins)
    if k == "xor":
        return XOR(ins)
    if k == "xnor":
        return Poly.const(1, mod_bits) - XOR(ins)
    raise ValueError(k)


class _IndexedPoly:
    """Mutable term store with a var -> monomials index for fast substitution."""

    def __init__(self, p: Poly):
        self.mod_bits = p.mod_bits
        self.t: dict[frozenset, int] = dict(p.t)
        self.ix: dict[int, set[frozenset]] = defaultdict(set)
        for k in self.t:
            for v in k:
                self.ix[v].add(k)

    def _red(self, c: int) -> int:
        if self.mod_bits is None:
            return c
        m = 1 << self.mod_bits
        c &= m - 1
        return c - m if c >= (m >> 1) else c

    def add_term(self, k: frozenset, c: int) -> None:
        nc = self._red(self.t.get(k, 0) + c)
        if nc:
            if k not in self.t:
                for v in k:
                    self.ix[v].add(k)
            self.t[k] = nc
        elif k in self.t:
            del self.t[k]
            for v in k:
                self.ix[v].discard(k)

    def substitute(self, var: int, q: Poly) -> None:
        affected = list(self.ix.get(var, ()))
        if not affected:
            return
        for k in affected:
            c = self.t.pop(k)
            for v in k:
                self.ix[v].discard(k)
            base = k - {var}
            for qk, qc in q.t.items():
                self.add_term(base | qk, c * qc)
        self.ix.pop(var, None)

    def has_var(self, var: int) -> bool:
        return bool(self.ix.get(var))

    def to_poly(self) -> Poly:
        return Poly(dict(self.t), self.mod_bits)


def backward_rewrite(nl: Netlist, po_bits: list[int], signed: bool = False,
                     mod_bits: int | None = None,
                     max_terms: int = 500_000) -> Poly:
    """Rewrite the word polynomial of `po_bits` (LSB first) down to PIs.

    Pass mod_bits=len(po_bits) for truncation-aware reduction (recommended),
    or None for exact integer rewriting.
    """
    _, cone = nl.fanin_cone(po_bits)
    P = _IndexedPoly(Poly.word(po_bits, signed=signed, mod_bits=mod_bits))

    def var_poly(net: int) -> Poly:
        if net == nl.const0:
            return Poly.const(0, mod_bits)
        if net == nl.const1:
            return Poly.const(1, mod_bits)
        return Poly.var(net, mod_bits)

    for g in reversed(cone):  # reverse topological: PO side first
        if not P.has_var(g.out):
            continue
        Q = _gate_poly(g, mod_bits, var_poly)
        P.substitute(g.out, Q)
        if len(P.t) > max_terms:
            raise RewriteBlowup(f"{len(P.t)} terms while rewriting")
    return P.to_poly()
