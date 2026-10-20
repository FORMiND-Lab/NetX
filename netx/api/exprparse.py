"""Text syntax for word-level expressions (round-trips with ast.to_string).

Grammar, loosest binding first (Verilog precedence for the bitwise levels):
    ternary   := lor '?' ternary ':' ternary
    lor, land := '||' and '&&' over 1-bit truth values (sugar for != 0)
    bor, bxor, band := '|', '^', '&' bitwise
    eq        := rel (('=='|'!=') rel)?
    rel       := shift (('<'|'<='|'>'|'>=') shift)?
    shift     := add (('<<'|'>>') add)*        # >> needs a constant rhs
    add       := mul (('+'|'-') mul)*
    mul       := power (('*'|'%%') power)*     # e %% 2^k == mod2k(e, k)
    unary     := ('-'|'~'|'!') unary | postfix
    postfix   := atom ('[' INT (':' INT)? ']')*
    atom      := INT | SIZED | IDENT | '(' ternary ')' | 'mod2k' '(' ternary ',' INT ')'
               | '{' part (',' part)* '}' | '{' INT '{' part (',' part)* '}' '}'
Concatenation parts need a width: a slice, a sized literal (8'hff), another
concatenation, or a word whose width the caller supplies.
"""

from __future__ import annotations

import re

from ..expr.ast import (Add, BitAnd, BitNot, BitOr, BitXor, Cmp, Concat, Const, Eq, Expr, Ite, Mod2k, Mul,
                        Ne, Neg, Pow, Shl, Shr, Slice, Sub, Var, width)

_TOKEN = re.compile(
    r"\s*(?:(?P<sized>\d+'[bBhHdD][0-9a-fA-F_]+)|(?P<num>\d+)|(?P<id>[A-Za-z_$][\w$.]*)"
    r"|(?P<op>\*\*|<<|>>|<=|>=|==|!=|&&|\|\||%%|[-+*<>()?:,^&|~!\[\]{}]))")


class ParseError(ValueError):
    pass


def _sized(token: str) -> tuple[int, int]:
    size, rest = token.split("'")
    base = {"b": 2, "h": 16, "d": 10}[rest[0].lower()]
    value = int(rest[1:].replace("_", ""), base)
    if value >> int(size):
        raise ParseError(f"literal {token} does not fit its width")
    return value, int(size)


def _tokenize(s: str) -> list[str]:
    toks, pos = [], 0
    while pos < len(s):
        m = _TOKEN.match(s, pos)
        if not m or m.end() == pos:
            if s[pos:].strip() == "":
                break
            raise ParseError(f"bad token at: {s[pos:pos + 20]!r}")
        toks.append(m.group("sized") or m.group("num") or m.group("id") or m.group("op"))
        pos = m.end()
    return toks


class _P:
    def __init__(self, toks: list[str], widths: dict[str, int] | None = None):
        self.toks = toks
        self.i = 0
        self.widths = widths or {}

    def peek(self) -> str | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, want: str | None = None) -> str:
        t = self.peek()
        if t is None or (want is not None and t != want):
            raise ParseError(f"expected {want or 'token'}, got {t!r}")
        self.i += 1
        return t

    def ternary(self) -> Expr:
        c = self.lor()
        if self.peek() == "?":
            self.take()
            t = self.ternary()
            self.take(":")
            f = self.ternary()
            return Ite(c, t, f)
        return c

    def _left(self, ops, sub, make) -> Expr:
        a = sub()
        while self.peek() in ops:
            op = self.take()
            a = make(op, a, sub())
        return a

    def lor(self) -> Expr:
        return self._left(("||",), self.land, lambda _o, a, b: BitOr(Ne(a, Const(0)), Ne(b, Const(0))))

    def land(self) -> Expr:
        return self._left(("&&",), self.bor, lambda _o, a, b: BitAnd(Ne(a, Const(0)), Ne(b, Const(0))))

    def bor(self) -> Expr:
        return self._left(("|",), self.bxor, lambda _o, a, b: BitOr(a, b))

    def bxor(self) -> Expr:
        return self._left(("^",), self.band, lambda _o, a, b: BitXor(a, b))

    def band(self) -> Expr:
        return self._left(("&",), self.eq, lambda _o, a, b: BitAnd(a, b))

    def eq(self) -> Expr:
        a = self.cmp()
        op = self.peek()
        if op == "==":
            self.take()
            return Eq(a, self.cmp())
        if op == "!=":
            self.take()
            return Ne(a, self.cmp())
        return a

    def cmp(self) -> Expr:
        a = self.shift()
        op = self.peek()
        if op in ("<", "<=", ">", ">="):
            self.take()
            return Cmp(op, a, self.shift())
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
        if self.peek() == "~":
            self.take()
            return BitNot(self.unary())
        if self.peek() == "!":
            self.take()
            return Eq(self.unary(), Const(0))
        return self.postfix()

    def postfix(self) -> Expr:
        e = self.atom()
        while self.peek() == "[":
            self.take()
            hi = int(self.take())
            lo = hi
            if self.peek() == ":":
                self.take()
                lo = int(self.take())
            self.take("]")
            if hi < lo:
                raise ParseError("slices are [hi:lo] with hi >= lo")
            e = Slice(e, hi, lo)
        return e

    def part(self) -> tuple[Expr, int]:
        if self.peek() and "'" in self.peek():
            value, size = _sized(self.take())
            return Const(value), size
        e = self.ternary()
        if isinstance(e, Var) and e.name in self.widths:
            # A whole word: store it as its full slice so the text round-trips.
            return Slice(e, self.widths[e.name] - 1, 0), self.widths[e.name]
        if width(e) is None:
            raise ParseError("concatenation part needs a width: slice it, size the literal, or name a word")
        return e, width(e)

    def concat(self) -> Expr:
        self.take("{")
        if self.peek() and self.peek().isdigit() and self.toks[self.i + 1:self.i + 2] == ["{"]:
            count = int(self.take())
            self.take("{")
            parts = [self.part()]
            while self.peek() == ",":
                self.take()
                parts.append(self.part())
            self.take("}")
            self.take("}")
            return Concat(tuple(parts) * count)
        parts = [self.part()]
        while self.peek() == ",":
            self.take()
            parts.append(self.part())
        self.take("}")
        return Concat(tuple(parts))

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
        if t == "{":
            return self.concat()
        if "'" in t:
            self.take()
            return Const(_sized(t)[0])
        if t.isdigit():
            self.take()
            return Const(int(t))
        if re.match(r"^[A-Za-z_$]", t):
            self.take()
            return Var(t)
        raise ParseError(f"unexpected token {t!r}")


def parse_expr(s: str, widths: dict[str, int] | None = None) -> Expr:
    p = _P(_tokenize(s), widths)
    e = p.ternary()
    if p.peek() is not None:
        raise ParseError(f"trailing tokens: {' '.join(p.toks[p.i:])}")
    return e
