"""Word-level expression AST.

Semantics: expressions evaluate over unbounded integers; a PO word of width l
matches expression E iff value(E) mod 2^l equals the PO bits (this is the
contest's truncation semantics; signedness only affects how we *report*).

Cost model (ICCAD'22 Problem A): every operator occurrence costs 1
(+, -, *, shifts, comparisons, ==, ?:, bit-select); constants/variables cost 0.
Unary minus on a constant is free (folded into the constant).
"""

from __future__ import annotations

from dataclasses import dataclass


class Expr:
    def __add__(self, o): return Add(self, _c(o))
    def __sub__(self, o): return Sub(self, _c(o))
    def __mul__(self, o): return Mul(self, _c(o))


def _c(x) -> "Expr":
    return Const(x) if isinstance(x, int) else x


@dataclass(frozen=True)
class Var(Expr):
    name: str


@dataclass(frozen=True)
class Const(Expr):
    val: int


@dataclass(frozen=True)
class Add(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class Sub(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class Neg(Expr):
    a: Expr


@dataclass(frozen=True)
class Mul(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class Pow(Expr):
    a: Expr
    k: int


@dataclass(frozen=True)
class Shl(Expr):
    a: Expr
    b: Expr  # a << b


@dataclass(frozen=True)
class Shr(Expr):
    a: Expr
    k: int   # a >> k (constant shift, floor semantics on non-negative values)


@dataclass(frozen=True)
class Cmp(Expr):
    op: str  # '<', '<=', '>', '>='
    a: Expr
    b: Expr


@dataclass(frozen=True)
class Eq(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class Ne(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class Ite(Expr):
    c: Expr
    t: Expr
    f: Expr


@dataclass(frozen=True)
class Mod2k(Expr):
    """Truncation to k bits: realized as a k-bit intermediate wire in
    Verilog, so it costs no operator (declarations are free).  `signed`
    reinterprets the k-bit window as two's-complement (a `wire signed
    [k-1:0]` — declaration, width and the `signed` keyword are all free in
    the contest cost model), so a signed narrow accumulator costs nothing
    beyond the arithmetic feeding it."""
    a: Expr
    k: int
    signed: bool = False


def evaluate(e: Expr, env: dict[str, int]) -> int:
    if isinstance(e, Var):
        return env[e.name]
    if isinstance(e, Const):
        return e.val
    if isinstance(e, Add):
        return evaluate(e.a, env) + evaluate(e.b, env)
    if isinstance(e, Sub):
        return evaluate(e.a, env) - evaluate(e.b, env)
    if isinstance(e, Neg):
        return -evaluate(e.a, env)
    if isinstance(e, Mul):
        return evaluate(e.a, env) * evaluate(e.b, env)
    if isinstance(e, Pow):
        return evaluate(e.a, env) ** e.k
    if isinstance(e, Shl):
        return evaluate(e.a, env) << evaluate(e.b, env)
    if isinstance(e, Shr):
        return evaluate(e.a, env) >> e.k
    if isinstance(e, Cmp):
        a, b = evaluate(e.a, env), evaluate(e.b, env)
        return int({"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[e.op])
    if isinstance(e, Eq):
        return int(evaluate(e.a, env) == evaluate(e.b, env))
    if isinstance(e, Ne):
        return int(evaluate(e.a, env) != evaluate(e.b, env))
    if isinstance(e, Ite):
        return evaluate(e.t, env) if evaluate(e.c, env) else evaluate(e.f, env)
    if isinstance(e, Mod2k):
        v = evaluate(e.a, env) & ((1 << e.k) - 1)
        if e.signed and e.k > 0 and v >> (e.k - 1):
            v -= 1 << e.k
        return v
    raise TypeError(e)


def cost(e: Expr) -> int:
    if isinstance(e, (Var, Const)):
        return 0
    if isinstance(e, Neg):
        # -x is realized as 0 - x → one operator; -const folds for free
        return 0 if isinstance(e.a, Const) else 1 + cost(e.a)
    if isinstance(e, (Add, Sub, Mul, Shl)):
        return 1 + cost(e.a) + cost(e.b)
    if isinstance(e, Shr):
        return 1 + cost(e.a)
    if isinstance(e, Pow):
        # x**k is a single Verilog `**` operator (the contest counts it once,
        # e.g. paper test11 in1**3 = cost 1, not two multiplications)
        return 1 + cost(e.a)
    if isinstance(e, (Cmp, Eq, Ne)):
        return 1 + cost(e.a) + cost(e.b)
    if isinstance(e, Ite):
        return 1 + cost(e.c) + cost(e.t) + cost(e.f)
    if isinstance(e, Mod2k):
        return cost(e.a)          # narrow intermediate wire: free
    raise TypeError(e)


def variables(e: Expr) -> set[str]:
    if isinstance(e, Var):
        return {e.name}
    if isinstance(e, Const):
        return set()
    out: set[str] = set()
    for f in e.__dataclass_fields__:
        v = getattr(e, f)
        if isinstance(v, Expr):
            out |= variables(v)
    return out


def _fmt(e: Expr) -> str:
    if isinstance(e, Var):
        return e.name
    if isinstance(e, Const):
        return str(e.val)
    if isinstance(e, Add):
        return f"({_fmt(e.a)} + {_fmt(e.b)})"
    if isinstance(e, Sub):
        return f"({_fmt(e.a)} - {_fmt(e.b)})"
    if isinstance(e, Neg):
        return f"(-{_fmt(e.a)})"
    if isinstance(e, Mul):
        return f"({_fmt(e.a)} * {_fmt(e.b)})"
    if isinstance(e, Pow):
        return f"({_fmt(e.a)} ** {e.k})"
    if isinstance(e, Shl):
        return f"({_fmt(e.a)} << {_fmt(e.b)})"
    if isinstance(e, Shr):
        return f"({_fmt(e.a)} >> {e.k})"
    if isinstance(e, Cmp):
        return f"({_fmt(e.a)} {e.op} {_fmt(e.b)})"
    if isinstance(e, Eq):
        return f"({_fmt(e.a)} == {_fmt(e.b)})"
    if isinstance(e, Ne):
        return f"({_fmt(e.a)} != {_fmt(e.b)})"
    if isinstance(e, Ite):
        return f"({_fmt(e.c)} ? {_fmt(e.t)} : {_fmt(e.f)})"
    if isinstance(e, Mod2k):
        if e.signed:
            return f"smod2k({_fmt(e.a)}, {e.k})"
        return f"({_fmt(e.a)} %% 2^{e.k})"
    raise TypeError(e)


def to_string(e: Expr) -> str:
    return _fmt(e)


def expr_to_verilog(module: str, in_words, out_exprs: dict[str, tuple[Expr, int, bool]],
                    signed_inputs: set[str] | None = None) -> str:
    """Emit a word-level Verilog module.

    out_exprs: PO name -> (expr, width, signed?). in_words: list of Word.
    Comparison/ite results are 1-bit; arithmetic is done at large width by
    letting Verilog self-determine (we cast via $signed on signed inputs).
    """
    # Pure modular expressions (+,-,*,<<,mod,const,var) are equivalent under
    # truncation, so the PO width suffices; comparisons/ite/>> need exact
    # values and get wide vectors. Narrow vectors keep yosys synthesis of
    # multiplier-heavy candidates tractable during CEC.
    def _pure_mod(e: Expr) -> bool:
        if isinstance(e, (Var, Const)):
            return True
        if isinstance(e, Mod2k) and e.signed:
            return False              # signed truncation breaks mod-equiv
        if isinstance(e, (Add, Sub, Mul, Neg, Shl, Mod2k)):
            return all(_pure_mod(getattr(e, f)) for f in e.__dataclass_fields__
                       if isinstance(getattr(e, f), Expr))
        if isinstance(e, Pow):
            return _pure_mod(e.a)
        return False

    def _max_modk(e: Expr) -> int:
        k = e.k if isinstance(e, Mod2k) else 0
        for f in getattr(e, "__dataclass_fields__", ()):
            v = getattr(e, f)
            if isinstance(v, Expr):
                k = max(k, _max_modk(v))
        return k

    max_w = max(w for _e, w, _s in out_exprs.values())
    if all(_pure_mod(e) for e, _w, _s in out_exprs.values()):
        W = max(max_w, max((w.width for w in in_words), default=1),
                max(_max_modk(e) for e, _w, _s in out_exprs.values())) + 1
    else:
        W = 128
    signed_inputs = signed_inputs or set()
    lines = [f"module {module}("]
    ports = [w.name for w in in_words] + list(out_exprs)
    lines.append("  " + ", ".join(ports) + ");")
    for w in in_words:
        rng = f"[{w.width - 1}:0] " if w.width > 1 else ""
        lines.append(f"  input {rng}{w.name};")
        if w.name in signed_inputs:
            lines.append(f"  wire signed [{W-1}:0] {w.name}$x = $signed({w.name});")
        else:
            lines.append(f"  wire signed [{W-1}:0] {w.name}$x = "
                         f"{{{{{W - w.width}{{1'b0}}}}, {w.name}}};")
    for name, (_e, width, _signed) in out_exprs.items():
        rng = f"[{width - 1}:0] " if width > 1 else ""
        lines.append(f"  output {rng}{name};")

    def fmt(e: Expr) -> str:
        if isinstance(e, Var):
            return f"{e.name}$x"
        if isinstance(e, Const):
            return f"-{W}'sd{-e.val}" if e.val < 0 else f"{W}'sd{e.val}"
        if isinstance(e, Add):
            return f"({fmt(e.a)} + {fmt(e.b)})"
        if isinstance(e, Sub):
            return f"({fmt(e.a)} - {fmt(e.b)})"
        if isinstance(e, Neg):
            return f"(-{fmt(e.a)})"
        if isinstance(e, Mul):
            return f"({fmt(e.a)} * {fmt(e.b)})"
        if isinstance(e, Pow):
            return "(" + " * ".join([fmt(e.a)] * e.k) + ")"
        if isinstance(e, Shl):
            return f"({fmt(e.a)} << {fmt(e.b)})"
        if isinstance(e, Shr):
            # >>> on a signed vector: arithmetic shift = floor, matching
            # Python's >> semantics on negatives
            return f"({fmt(e.a)} >>> {e.k})"
        if isinstance(e, Cmp):
            # both sides are W-bit signed → Verilog compares signed. 1-bit
            # result is zero-extended back to W bits by the $signed cast.
            return f"$signed({{{{{W-1}{{1'b0}}}}, {fmt(e.a)} {e.op} {fmt(e.b)}}})"
        if isinstance(e, Eq):
            return f"$signed({{{{{W-1}{{1'b0}}}}, {fmt(e.a)} == {fmt(e.b)}}})"
        if isinstance(e, Ne):
            return f"$signed({{{{{W-1}{{1'b0}}}}, {fmt(e.a)} != {fmt(e.b)}}})"
        if isinstance(e, Ite):
            return f"(({fmt(e.c)} != {W}'sd0) ? {fmt(e.t)} : {fmt(e.f)})"
        if isinstance(e, Mod2k):
            mask = (1 << e.k) - 1
            low = f"({fmt(e.a)} & {W}'sd{mask})"
            if e.signed and e.k > 0:
                sb = 1 << (e.k - 1)
                # sign-extend the k-bit window: (low ^ sb) - sb
                return f"(({low} ^ {W}'sd{sb}) - {W}'sd{sb})"
            return low
        raise TypeError(e)

    for name, (e, width, _s) in out_exprs.items():
        lines.append(f"  wire signed [{W-1}:0] {name}$full = {fmt(e)};")
        lines.append(f"  assign {name} = {name}$full[{width - 1}:0];")
    lines.append("endmodule")
    return "\n".join(lines)
