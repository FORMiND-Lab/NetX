"""Text syntax for word-level expressions (round-trips with ast.to_string).

Grammar, loosest binding first:
    ternary   := cmp '?' ternary ':' ternary
    cmp       := shift (('<'|'<='|'>'|'>='|'=='|'!=') shift)?
    shift     := add (('<<'|'>>') add)*        # >> needs a constant rhs
    add       := mul (('+'|'-') mul)*
    mul       := unary (('*'|'%%') unary)*     # e %% 2^k == mod2k(e, k)
    unary     := '-' unary | atom
    atom      := INT | IDENT | '(' ternary ')' | 'mod2k' '(' ternary ',' INT ')'
"""

from __future__ import annotations

import re

from ..expr.ast import (Add, Cmp, Const, Eq, Expr, Ite, Mod2k, Mul, Ne, Neg,
                        Pow, Shl, Shr, Sub, Var)

_TOKEN = re.compile(
    r"\s*(?:(?P<num>\d+)|(?P<id>[A-Za-z_$][\w$.]*)"
    r"|(?P<op>\*\*|<<|>>|<=|>=|==|!=|%%|[-+*<>()?:,^]))")


class ParseError(ValueError):
    pass


def _tokenize(s: str) -> list[str]:
    toks, pos = [], 0
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            if s[pos:].strip() == "":
                break
            raise ParseError(f"bad token at: {s[pos:pos + 20]!r}")
        toks.append(m.group("num") or m.group("id") or m.group("op"))
        pos = m.end()
    return toks


class _P:
    def __init__(self, toks: list[str]):
        self.toks = toks
        self.i = 0

    def peek(self) -> str | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, want: str | None = None) -> str:
        t = self.peek()
        if t is None or (want is not None and t != want):
            raise ParseError(f"expected {want or 'token'}, got {t!r}")
        self.i += 1
        return t

    def ternary(self) -> Expr:
        c = self.cmp()
        if self.peek() == "?":
            self.take()
            t = self.ternary()
            self.take(":")
            f = self.ternary()
            return Ite(c, t, f)
        return c

    def cmp(self) -> Expr:
        a = self.shift()
        op = self.peek()
        if op in ("<", "<=", ">", ">="):
            self.take()
            return Cmp(op, a, self.shift())
        if op == "==":
            self.take()
            return Eq(a, self.shift())
        if op == "!=":
            self.take()
            return Ne(a, self.shift())
        return a

    def shift(self) -> Expr:
        a = self.add()
        while self.peek() in ("<<", ">>"):
            op = self.take()
            b = self.add()
            if op == "<<":
                a = Shl(a, b)
            else:
                if not isinstance(b, Const):
                    raise ParseError(">> needs a constant shift amount")
                a = Shr(a, b.val)
        return a

    def add(self) -> Expr:
        a = self.mul()
        while self.peek() in ("+", "-"):
            op = self.take()
            b = self.mul()
            a = Add(a, b) if op == "+" else Sub(a, b)
        return a

    def mul(self) -> Expr:
        a = self.power()
        while self.peek() in ("*", "%%"):
            op = self.take()
            if op == "*":
                a = Mul(a, self.power())
            else:
                # to_string emits Mod2k as `e %% 2^k`
                self.take("2")
                self.take("^")
                k = int(self.take())
                a = Mod2k(a, k)
        return a

    def power(self) -> Expr:
        a = self.unary()
        if self.peek() == "**":              # binds tighter than *
            self.take()
            k = self.unary()
            if not isinstance(k, Const):
                raise ParseError("** needs a constant exponent")
            return Pow(a, k.val)
        return a

    def unary(self) -> Expr:
        if self.peek() == "-":
            self.take()
            e = self.unary()
            return Const(-e.val) if isinstance(e, Const) else Neg(e)
        return self.atom()

    def atom(self) -> Expr:
        t = self.peek()
        if t is None:
            raise ParseError("unexpected end of expression")
        if t == "(":
            self.take()
            e = self.ternary()
            self.take(")")
            return e
        if t in ("mod2k", "smod2k"):
            self.take()
            self.take("(")
            e = self.ternary()
            self.take(",")
            k = int(self.take())
            self.take(")")
            return Mod2k(e, k, signed=(t == "smod2k"))
        if t.isdigit():
            self.take()
            return Const(int(t))
        if re.match(r"^[A-Za-z_$]", t):
            self.take()
            return Var(t)
        raise ParseError(f"unexpected token {t!r}")


def parse_expr(s: str) -> Expr:
    p = _P(_tokenize(s))
    e = p.ternary()
    if p.peek() is not None:
        raise ParseError(f"trailing tokens: {' '.join(p.toks[p.i:])}")
    return e
