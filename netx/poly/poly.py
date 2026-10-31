"""Multilinear pseudo-Boolean polynomials over Z (optionally Z/2^m).

A polynomial is a dict {frozenset(var_ids): int coeff}; the empty frozenset is
the constant term. Variables are Boolean, so x^2 = x (monomials are sets).

When `mod_bits` m is set, coefficients are reduced mod 2^m into the centered
residue range [-2^(m-1), 2^(m-1)) — the modular coefficient correction of
Konrad et al. / WolFEx Sec. V-A that keeps truncated arithmetic polynomials
small.
"""

from __future__ import annotations

EMPTY = frozenset()


class Poly:
    __slots__ = ("t", "mod_bits")

    def __init__(self, terms: dict[frozenset, int] | None = None,
                 mod_bits: int | None = None):
        self.t = terms or {}
        self.mod_bits = mod_bits

    # ---- construction ----------------------------------------------------
    @staticmethod
    def const(c: int, mod_bits: int | None = None) -> "Poly":
        p = Poly({EMPTY: c} if c else {}, mod_bits)
        return p._norm()

    @staticmethod
    def var(v: int, mod_bits: int | None = None) -> "Poly":
        return Poly({frozenset((v,)): 1}, mod_bits)

    @staticmethod
    def word(bits: list[int], signed: bool = False,
             mod_bits: int | None = None) -> "Poly":
        t: dict[frozenset, int] = {}
        for i, b in enumerate(bits):
            c = 1 << i
            if signed and i == len(bits) - 1:
                c = -c
            # Aliased bits (e.g. sign extension) retain each position's weight.
            key = frozenset((b,))
            t[key] = t.get(key, 0) + c
        return Poly(t, mod_bits)._norm()

    # ---- helpers -----------------------------------------------------------
    def _red(self, c: int) -> int:
        if self.mod_bits is None:
            return c
        m = 1 << self.mod_bits
        c &= m - 1
        return c - m if c >= (m >> 1) else c

    def _norm(self) -> "Poly":
        if self.mod_bits is not None:
            t = {}
            for k, c in self.t.items():
                c = self._red(c)
                if c:
                    t[k] = c
            self.t = t
        return self

    def copy(self) -> "Poly":
        return Poly(dict(self.t), self.mod_bits)

    def is_const(self) -> bool:
        return not self.t or (len(self.t) == 1 and EMPTY in self.t)

    def const_val(self) -> int:
        return self.t.get(EMPTY, 0)

    def __len__(self) -> int:
        return len(self.t)

    def __eq__(self, o) -> bool:
        return isinstance(o, Poly) and self.t == o.t

    def variables(self) -> set[int]:
        s: set[int] = set()
        for k in self.t:
            s |= k
        return s

    # ---- arithmetic --------------------------------------------------------
    def add_inplace(self, other: "Poly", scale: int = 1) -> None:
        t = self.t
        for k, c in other.t.items():
            nc = self._red(t.get(k, 0) + scale * c)
            if nc:
                t[k] = nc
            else:
                t.pop(k, None)

    def __add__(self, other: "Poly") -> "Poly":
        p = self.copy()
        p.add_inplace(other)
        return p

    def __sub__(self, other: "Poly") -> "Poly":
        p = self.copy()
        p.add_inplace(other, -1)
        return p

    def scale(self, c: int) -> "Poly":
        if c == 0:
            return Poly({}, self.mod_bits)
        return Poly({k: self._red(v * c) for k, v in self.t.items()
                     if self._red(v * c)}, self.mod_bits)

    def __mul__(self, other: "Poly") -> "Poly":
        out: dict[frozenset, int] = {}
        red = self._red
        for k1, c1 in self.t.items():
            for k2, c2 in other.t.items():
                k = k1 | k2
                nc = red(out.get(k, 0) + c1 * c2)
                if nc:
                    out[k] = nc
                else:
                    out.pop(k, None)
        return Poly(out, self.mod_bits)

    def pow(self, k: int) -> "Poly":
        p = Poly.const(1, self.mod_bits)
        for _ in range(k):
            p = p * self
        return p

    # ---- substitution / evaluation ------------------------------------------
    def substitute(self, var: int, q: "Poly") -> "Poly":
        """Replace Boolean variable `var` with polynomial q (multilinear)."""
        stay: dict[frozenset, int] = {}
        factored: dict[frozenset, int] = {}
        for k, c in self.t.items():
            if var in k:
                factored[k - {var}] = c
            else:
                stay[k] = c
        if not factored:
            return self
        rest = Poly(factored, self.mod_bits)
        out = Poly(stay, self.mod_bits)
        out.add_inplace(rest * q)
        return out

    def assign(self, assignment: dict[int, int]) -> "Poly":
        """Partially assign Boolean values to variables."""
        out: dict[frozenset, int] = {}
        red = self._red
        for k, c in self.t.items():
            drop = False
            nk = []
            for v in k:
                if v in assignment:
                    if assignment[v] == 0:
                        drop = True
                        break
                else:
                    nk.append(v)
            if drop:
                continue
            key = frozenset(nk)
            nc = red(out.get(key, 0) + c)
            if nc:
                out[key] = nc
            else:
                out.pop(key, None)
        return Poly(out, self.mod_bits)

    def quotient(self, var: int) -> "Poly":
        """P/var: monomials containing var, with var removed."""
        return Poly({k - {var}: c for k, c in self.t.items() if var in k},
                    self.mod_bits)

    def remainder_wrt(self, varset: set[int]) -> "Poly":
        """Terms containing none of `varset`."""
        return Poly({k: c for k, c in self.t.items() if not (k & varset)},
                    self.mod_bits)

    def __repr__(self) -> str:
        if not self.t:
            return "0"
        parts = []
        for k in sorted(self.t, key=lambda k: (len(k), sorted(k))):
            c = self.t[k]
            mono = "*".join(f"x{v}" for v in sorted(k)) or "1"
            parts.append(f"{'+' if c >= 0 else '-'} {abs(c)}*{mono}")
        s = " ".join(parts)
        return s[2:] if s.startswith("+ ") else s
