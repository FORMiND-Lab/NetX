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
import hashlib
import re

from netx.circuit.netlist import ordered_port_names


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


@dataclass(frozen=True)
class BitAnd(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class BitOr(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class BitXor(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True)
class BitNot(Expr):
    """~a over unbounded two's complement (-a - 1); truncation commutes with it."""
    a: Expr


@dataclass(frozen=True)
class Slice(Expr):
    """Bits hi..lo of the exact value of `a` (Verilog a[hi:lo])."""
    a: Expr
    hi: int
    lo: int


@dataclass(frozen=True)
class Concat(Expr):
    """{p0, p1, ...}: each part truncated to its explicit width, p0 most significant."""
    parts: tuple  # ((Expr, width), ...)


BITWISE = (BitAnd, BitOr, BitXor, BitNot, Slice, Concat)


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
    if isinstance(e, BitAnd):
        return evaluate(e.a, env) & evaluate(e.b, env)
    if isinstance(e, BitOr):
        return evaluate(e.a, env) | evaluate(e.b, env)
    if isinstance(e, BitXor):
        return evaluate(e.a, env) ^ evaluate(e.b, env)
    if isinstance(e, BitNot):
        return ~evaluate(e.a, env)
    if isinstance(e, Slice):
        return (evaluate(e.a, env) >> e.lo) & ((1 << (e.hi - e.lo + 1)) - 1)
    if isinstance(e, Concat):
        v = 0
        for part, width in e.parts:
            v = (v << width) | (evaluate(part, env) & ((1 << width) - 1))
        return v
    raise TypeError(e)


def width(e: Expr) -> int | None:
    """Self-determined width when the node fixes one (slice, concat), else None."""
    if isinstance(e, Slice):
        return e.hi - e.lo + 1
    if isinstance(e, Concat):
        return sum(w for _p, w in e.parts)
    return None


def cost(e: Expr) -> int:
    total = 0
    stack: list[Expr] = [e]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (Var, Const)):
            continue
        if isinstance(cur, Neg):
            # -x is realized as 0 - x → one operator; -const folds for free
            if not isinstance(cur.a, Const):
                total += 1
                stack.append(cur.a)
        elif isinstance(cur, (Add, Sub, Mul, Shl, Cmp, Eq, Ne, BitAnd, BitOr, BitXor)):
            total += 1
            stack.append(cur.a)
            stack.append(cur.b)
        elif isinstance(cur, (Shr, Pow, BitNot, Slice)):
            # x**k is a single Verilog `**` operator (contest counts it once)
            total += 1
            stack.append(cur.a)
        elif isinstance(cur, Ite):
            total += 1
            stack.append(cur.c)
            stack.append(cur.t)
            stack.append(cur.f)
        elif isinstance(cur, Mod2k):
            # narrow intermediate wire: free
            stack.append(cur.a)
        elif isinstance(cur, Concat):
            # wiring, not an operator
            for p, _w in cur.parts:
                stack.append(p)
        else:
            raise TypeError(cur)
    return total


def variables(e: Expr) -> set[str]:
    out: set[str] = set()
    stack: list[Expr] = [e]
    while stack:
        cur = stack.pop()
        if isinstance(cur, Var):
            out.add(cur.name)
        elif not isinstance(cur, Const):
            stack.extend(children(cur))
    return out


def children(e: Expr) -> list[Expr]:
    if isinstance(e, Concat):
        return [p for p, _w in e.parts]
    return [getattr(e, f) for f in e.__dataclass_fields__ if isinstance(getattr(e, f), Expr)]


def substitute(e: Expr, values: dict[str, Expr]) -> Expr:
    """`e` with each variable named in `values` replaced by its expression."""
    if isinstance(e, Var):
        return values.get(e.name, e)
    if isinstance(e, Concat):
        return Concat(tuple((substitute(p, values), w) for p, w in e.parts))
    fields = {f: getattr(e, f) for f in e.__dataclass_fields__}
    return type(e)(**{f: substitute(v, values) if isinstance(v, Expr) else v for f, v in fields.items()})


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
    if isinstance(e, BitAnd):
        return f"({_fmt(e.a)} & {_fmt(e.b)})"
    if isinstance(e, BitOr):
        return f"({_fmt(e.a)} | {_fmt(e.b)})"
    if isinstance(e, BitXor):
        return f"({_fmt(e.a)} ^ {_fmt(e.b)})"
    if isinstance(e, BitNot):
        return f"(~{_fmt(e.a)})"
    if isinstance(e, Slice):
        inner = _fmt(e.a)
        inner = inner if isinstance(e.a, Var) or inner[:1] in "({" else f"({inner})"
        return f"{inner}[{e.hi}:{e.lo}]" if e.hi != e.lo else f"{inner}[{e.hi}]"
    if isinstance(e, Concat):
        # Parts print with their widths so the text parses back on its own.
        def part(p, w):
            if width(p) == w:
                return _fmt(p)
            if isinstance(p, Const) and p.val >= 0:
                return f"{w}'d{p.val}"
            return f"({_fmt(p)})[{w - 1}:0]"
        return "{" + ", ".join(part(p, w) for p, w in e.parts) + "}"
    raise TypeError(e)


def to_string(e: Expr) -> str:
    return _fmt(e)


def verilog_name(name: str) -> str:
    """A legal identifier for a word name, stable and unique per name.

    Simple names are kept; others (state words such as `n12.next`) get a
    hashed prefix, which internal `netx_` wires never use.
    """
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) and not name.startswith("netx_"):
        return name
    digest = hashlib.sha1(name.encode()).hexdigest()[:8]
    return f"netx_w{digest}_" + re.sub(r"\W", "_", name)


def expr_to_verilog(module: str, in_words, out_exprs: dict[str, tuple[Expr, int, bool]],
                    signed_inputs: set[str] | None = None, *,
                    fixed_width_negative_literals: bool = False,
                    narrow_unsigned_squares: bool = False,
                    port_order: tuple[str, ...] = ()) -> str:
    """Emit a word-level Verilog module.

    out_exprs: PO name -> (expr, width, signed?). in_words: list of Word.
    Comparison/ite results are 1-bit; arithmetic is done at large width by
    letting Verilog self-determine (we cast via $signed on signed inputs).
    """
    def normalize(e: Expr) -> Expr:
        if isinstance(e, (Var, Const)):return e
        if isinstance(e, Concat):
            return Concat(tuple((normalize(part),bits) for part,bits in e.parts))
        fields={name:getattr(e,name) for name in e.__dataclass_fields__}
        node=type(e)(**{name:normalize(value) if isinstance(value,Expr) else value for name,value in fields.items()})
        # x & (2**k-1) is exactly the unsigned low-k-bit view, including
        # negative x. Emit a width conversion rather than a W-bit mask whose
        # source cost grows with unrelated comparisons in the same module.
        if isinstance(node, BitAnd):
            for value, mask in ((node.a,node.b),(node.b,node.a)):
                if isinstance(mask,Const) and mask.val >= 0 and (mask.val & (mask.val+1)) == 0:
                    return Const(0) if mask.val == 0 else Mod2k(value,mask.val.bit_length(),False)
        # Ring identities expose common sums without crossing an explicit
        # truncation/cast boundary. All arithmetic remains at emission width.
        if isinstance(node, Sub) and isinstance(node.a, Sub):
            node=Sub(node.a.a,normalize(Add(node.a.b,node.b)))
        # Multiplication by a negative literal can synthesize a long signed
        # partial-product network. Keep the same integer function as a
        # positive constant multiply followed by negation. This ring
        # identity also holds at every finite emission width, and stays
        # inside surrounding casts, comparisons and right shifts.
        negative = False
        if isinstance(node, Mul):
            a, b = node.a, node.b
            if isinstance(a, Const) and a.val < 0:
                a, negative = Const(-a.val), not negative
            if isinstance(b, Const) and b.val < 0:
                b, negative = Const(-b.val), not negative
            node = Mul(a, b)
        if isinstance(node,(Add,Mul)) and to_string(node.a)>to_string(node.b):
            node=type(node)(node.b,node.a)
        if negative:
            node = Neg(node)
        return node

    out_exprs={name:(normalize(expr),bits,signed) for name,(expr,bits,signed) in out_exprs.items()}

    # Pure modular expressions (+,-,*,<<,mod,const,var) are equivalent under
    # truncation, so the PO width suffices; comparisons/ite/>> need exact
    # values and get wide vectors. Narrow vectors keep yosys synthesis of
    # multiplier-heavy candidates tractable during CEC.
    def _pure_mod(e: Expr) -> bool:
        if isinstance(e, (Var, Const)):
            return True
        # Signed casts also preserve low target bits when the emission
        # width covers the cast width. words_w includes every nested cast,
        # so its sign bit is preserved before explicit sign extension.
        if isinstance(e, (Add, Sub, Mul, Neg, Shl, Mod2k, BitAnd, BitOr, BitXor, BitNot)):
            # Bitwise operators commute with truncation like ring operators do.
            return all(_pure_mod(c) for c in children(e))
        if isinstance(e, Pow):
            return _pure_mod(e.a)
        return False

    def _max_modk(e: Expr) -> int:
        k = e.k if isinstance(e, Mod2k) else (e.hi + 1 if isinstance(e, Slice) else width(e) or 0)
        for v in children(e):
            k = max(k, _max_modk(v))
        return k

    max_w = max(w for _e, w, _s in out_exprs.values())
    words_w = max(max_w, max((w.width for w in in_words), default=1),
                  max(_max_modk(e) for e, _w, _s in out_exprs.values()))
    if all(_pure_mod(e) for e, _w, _s in out_exprs.values()):
        W = words_w + 1
    else:
        # Exact values of comparisons, slices and >> need room for products of
        # the widest words; a fixed 128 truncated wider inputs.
        from .ranges import required_signed_width
        precision = required_signed_width([e for e, _w, _s in out_exprs.values()],
                                          {w.name:w.width for w in in_words}, signed_inputs or set())
        W = max(words_w + 1, precision) if precision is not None else max(128, 2 * words_w + 2)
    signed_inputs = signed_inputs or set()
    unsigned_widths = {w.name: w.width for w in in_words if w.name not in signed_inputs}
    lines = [f"module {module}("]
    ports = ordered_port_names([w.name for w in in_words] + list(out_exprs), port_order)
    lines.append("  " + ", ".join(verilog_name(n) for n in ports) + ");")
    for w in in_words:
        rng = f"[{w.width - 1}:0] " if w.width > 1 else ""
        v = verilog_name(w.name)
        lines.append(f"  input {rng}{v};")
        if w.name in signed_inputs and w.width > 1:
            lines.append(f"  wire signed [{w.width-1}:0] {v}$s = {v};")
            lines.append(f"  wire signed [{W-1}:0] {v}$x = {v}$s;")
        else:
            # Assignment extends according to RHS signedness. Declarations
            # express widening without chargeable concatenation operators.
            lines.append(f"  wire signed [{W-1}:0] {v}$x = {v};")
    for name, (_e, out_width, _signed) in out_exprs.items():
        rng = f"[{out_width - 1}:0] " if out_width > 1 else ""
        lines.append(f"  output {rng}{verilog_name(name)};")

    aux: list[str] = []
    temporaries = [0]

    def wire(text: str, bits: int = W, signed: bool = True) -> str:
        name = f"netx_t{temporaries[0]}"
        temporaries[0] += 1
        aux.append(f"  wire {'signed ' if signed else ''}[{bits-1}:0] {name} = {text};")
        return name

    # Structural identity includes explicit width/signed casts. All emitted
    # arithmetic operands already use W-bit signed values, so a shared W-bit
    # intermediate preserves their existing contextual evaluation.
    from collections import Counter
    occurrences = Counter()
    pending = [e for e, _width, _signed in out_exprs.values()]
    while pending:
        node = pending.pop()
        occurrences[node] += 1
        pending.extend(children(node))
    shared = {}

    def fmt(e: Expr) -> str:
        if e in shared:return shared[e]
        text = fmt_node(e)
        if occurrences[e] > 1 and not isinstance(e, (Var, Const)):
            shared[e] = wire(text)
            return shared[e]
        return text

    def fmt_node(e: Expr) -> str:
        if isinstance(e, Var):
            return f"{verilog_name(e.name)}$x"
        if isinstance(e, BitAnd):
            return f"({fmt(e.a)} & {fmt(e.b)})"
        if isinstance(e, BitOr):
            return f"({fmt(e.a)} | {fmt(e.b)})"
        if isinstance(e, BitXor):
            return f"({fmt(e.a)} ^ {fmt(e.b)})"
        if isinstance(e, BitNot):
            return f"(~{fmt(e.a)})"
        if isinstance(e, Slice):
            bits = e.hi - e.lo + 1
            operand = wire(fmt(e.a))
            # The narrow unsigned assignment retains the low bits. Capture
            # the operand at full precision before changing its width.
            view = operand if e.lo == 0 else f"{operand}[{e.hi}:{e.lo}]"
            return wire(wire(view, bits, False))
        if isinstance(e, Concat):
            parts = ", ".join(wire(fmt(p),w,False) for p,w in e.parts)
            return wire("{" + parts + "}")
        if isinstance(e, Const):
            if e.val < 0 and fixed_width_negative_literals:
                return f"{W}'sh{e.val % (1 << W):x}"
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
            if e.k < 0:raise ValueError('negative integer exponents are unsupported')
            if e.k == 0:return f"{W}'sd1"
            if e.k == 1:return fmt(e.a)
            if (narrow_unsigned_squares and e.k == 2 and isinstance(e.a, Var)
                    and e.a.name in unsigned_widths):
                # Preserve the arithmetic carrier's width and signedness
                # while exposing the original unsigned operand to synthesis.
                name = verilog_name(e.a.name)
                product = wire(f"{name} * {name}", min(W, 2 * unsigned_widths[e.a.name]), False)
                return wire(product)
            return f"({fmt(e.a)} ** {e.k})"
        if isinstance(e, Shl):
            return f"({fmt(e.a)} << {fmt(e.b)})"
        if isinstance(e, Shr):
            # >>> on a signed vector: arithmetic shift = floor, matching
            # Python's >> semantics on negatives
            return f"({fmt(e.a)} >>> {e.k})"
        if isinstance(e, Cmp):
            # Comparisons produce an unsigned bit. Assignment zero extends it
            # into a signed integer used by enclosing arithmetic expressions.
            return wire(f"({fmt(e.a)} {e.op} {fmt(e.b)})")
        if isinstance(e, Eq):
            return wire(f"({fmt(e.a)} == {fmt(e.b)})")
        if isinstance(e, Ne):
            return wire(f"({fmt(e.a)} != {fmt(e.b)})")
        if isinstance(e, Ite):
            # A Verilog conditional already tests whether its two-state
            # condition is nonzero. An explicit != 0 adds a priced operator.
            return f"({fmt(e.c)} ? {fmt(e.t)} : {fmt(e.f)})"
        if isinstance(e, Mod2k):
            if e.k <= 0:return f"{W}'sd0"
            # Narrowing then widening preserves the exact bit-vector cast.
            # A mask/xor implementation would be charged per artificial W bit.
            return wire(wire(fmt(e.a),e.k,e.signed))
        raise TypeError(e)

    for name, (e, out_width, _s) in out_exprs.items():
        text = fmt(e)
        lines += aux
        aux.clear()
        v = verilog_name(name)
        lines.append(f"  wire signed [{W-1}:0] {v}$full = {text};")
        lines.append(f"  assign {v} = {v}$full;")
    lines.append("endmodule")
    return "\n".join(lines)
