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


def _expr_children(node: "Expr") -> tuple["Expr", ...]:
    if isinstance(node, (Var, Const)):
        return ()
    if isinstance(node, Concat):
        return tuple(p for p, _ in node.parts)
    if isinstance(node, (Neg, Pow, Shr, Mod2k, BitNot, Slice)):
        return (node.a,)
    if isinstance(node, Ite):
        return (node.c, node.t, node.f)
    return (node.a, node.b)


def _expr_tag_and_scalars(node: "Expr"):
    if isinstance(node, Var):
        return (Var, node.name)
    if isinstance(node, Const):
        return (Const, node.val)
    if isinstance(node, Concat):
        return (Concat, tuple(w for _, w in node.parts))
    if isinstance(node, Pow):
        return (Pow, node.k)
    if isinstance(node, Shr):
        return (Shr, node.k)
    if isinstance(node, Cmp):
        return (Cmp, node.op)
    if isinstance(node, Mod2k):
        return (Mod2k, node.k, node.signed)
    if isinstance(node, Slice):
        return (Slice, node.hi, node.lo)
    return (type(node),)


class Expr:
    def __add__(self, o): return Add(self, _c(o))
    def __sub__(self, o): return Sub(self, _c(o))
    def __mul__(self, o): return Mul(self, _c(o))

    def __hash__(self) -> int:
        cached = self.__dict__.get("_cached_hash")
        if cached is not None:
            return cached
        stack: list[tuple[Expr, bool]] = [(self, False)]
        while stack:
            cur, done = stack.pop()
            if "_cached_hash" in cur.__dict__:
                continue
            if not done:
                kids = _expr_children(cur)
                if not kids:
                    h = hash(_expr_tag_and_scalars(cur))
                    object.__setattr__(cur, "_cached_hash", h)
                else:
                    stack.append((cur, True))
                    for k in reversed(kids):
                        if "_cached_hash" not in k.__dict__:
                            stack.append((k, False))
            else:
                kids = _expr_children(cur)
                h = hash((_expr_tag_and_scalars(cur), tuple(k.__dict__["_cached_hash"] for k in kids)))
                object.__setattr__(cur, "_cached_hash", h)
        return self.__dict__["_cached_hash"]

    def __eq__(self, other) -> bool:
        if self is other:
            return True
        if not isinstance(other, Expr):
            return NotImplemented
        if type(self) is not type(other):
            return False
        ha = self.__dict__.get("_cached_hash")
        hb = other.__dict__.get("_cached_hash")
        if ha is not None and hb is not None and ha != hb:
            return False
        stack: list[tuple[Expr, Expr]] = [(self, other)]
        while stack:
            x, y = stack.pop()
            if x is y:
                continue
            if type(x) is not type(y):
                return False
            hx = x.__dict__.get("_cached_hash")
            hy = y.__dict__.get("_cached_hash")
            if hx is not None and hy is not None and hx != hy:
                return False
            if _expr_tag_and_scalars(x) != _expr_tag_and_scalars(y):
                return False
            kx = _expr_children(x)
            ky = _expr_children(y)
            if len(kx) != len(ky):
                return False
            for cx, cy in zip(kx, ky):
                if cx is not cy:
                    stack.append((cx, cy))
        return True


def _c(x) -> "Expr":
    return Const(x) if isinstance(x, int) else x


@dataclass(frozen=True, eq=False)
class Var(Expr):
    name: str


@dataclass(frozen=True, eq=False)
class Const(Expr):
    val: int


@dataclass(frozen=True, eq=False)
class Add(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class Sub(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class Neg(Expr):
    a: Expr


@dataclass(frozen=True, eq=False)
class Mul(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class Pow(Expr):
    a: Expr
    k: int


@dataclass(frozen=True, eq=False)
class Shl(Expr):
    a: Expr
    b: Expr  # a << b


@dataclass(frozen=True, eq=False)
class Shr(Expr):
    a: Expr
    k: int   # a >> k (constant shift, floor semantics on non-negative values)


@dataclass(frozen=True, eq=False)
class Cmp(Expr):
    op: str  # '<', '<=', '>', '>='
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class Eq(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class Ne(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class Ite(Expr):
    c: Expr
    t: Expr
    f: Expr


@dataclass(frozen=True, eq=False)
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


@dataclass(frozen=True, eq=False)
class BitAnd(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class BitOr(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class BitXor(Expr):
    a: Expr
    b: Expr


@dataclass(frozen=True, eq=False)
class BitNot(Expr):
    """~a over unbounded two's complement (-a - 1); truncation commutes with it."""
    a: Expr


@dataclass(frozen=True, eq=False)
class Slice(Expr):
    """Bits hi..lo of the exact value of `a` (Verilog a[hi:lo])."""
    a: Expr
    hi: int
    lo: int


@dataclass(frozen=True, eq=False)
class Concat(Expr):
    """{p0, p1, ...}: each part truncated to its explicit width, p0 most significant."""
    parts: tuple  # ((Expr, width), ...)


BITWISE = (BitAnd, BitOr, BitXor, BitNot, Slice, Concat)


def evaluate(e: Expr, env: dict[str, int]) -> int:
    # Iterative post-order evaluator preserving short-circuit Ite semantics.
    vals: list[int] = []
    # Frame: (node, stage): stage=0 unvisited, stage=1 post-children, stage=2 Ite-cond-done
    stack: list[tuple[Expr, int]] = [(e, 0)]
    while stack:
        cur, stage = stack.pop()
        if stage == 0:
            if isinstance(cur, Var):
                vals.append(env[cur.name])
            elif isinstance(cur, Const):
                vals.append(cur.val)
            elif isinstance(cur, Ite):
                stack.append((cur, 2))
                stack.append((cur.c, 0))
            elif isinstance(cur, Concat):
                stack.append((cur, 1))
                for part, _w in reversed(cur.parts):
                    stack.append((part, 0))
            elif isinstance(cur, (Add, Sub, Mul, Shl, Cmp, Eq, Ne, BitAnd, BitOr, BitXor)):
                stack.append((cur, 1))
                stack.append((cur.b, 0))
                stack.append((cur.a, 0))
            elif isinstance(cur, (Neg, Pow, Shr, Mod2k, BitNot, Slice)):
                stack.append((cur, 1))
                stack.append((cur.a, 0))
            else:
                raise TypeError(cur)
        elif stage == 2:
            cond = vals.pop()
            stack.append((cur.t if cond else cur.f, 0))
        else:
            if isinstance(cur, Add):
                b, a = vals.pop(), vals.pop()
                vals.append(a + b)
            elif isinstance(cur, Sub):
                b, a = vals.pop(), vals.pop()
                vals.append(a - b)
            elif isinstance(cur, Neg):
                vals.append(-vals.pop())
            elif isinstance(cur, Mul):
                b, a = vals.pop(), vals.pop()
                vals.append(a * b)
            elif isinstance(cur, Pow):
                vals.append(vals.pop() ** cur.k)
            elif isinstance(cur, Shl):
                b, a = vals.pop(), vals.pop()
                vals.append(a << b)
            elif isinstance(cur, Shr):
                vals.append(vals.pop() >> cur.k)
            elif isinstance(cur, Cmp):
                b, a = vals.pop(), vals.pop()
                vals.append(int({"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[cur.op]))
            elif isinstance(cur, Eq):
                b, a = vals.pop(), vals.pop()
                vals.append(int(a == b))
            elif isinstance(cur, Ne):
                b, a = vals.pop(), vals.pop()
                vals.append(int(a != b))
            elif isinstance(cur, Mod2k):
                v = vals.pop() & ((1 << cur.k) - 1)
                if cur.signed and cur.k > 0 and v >> (cur.k - 1):
                    v -= 1 << cur.k
                vals.append(v)
            elif isinstance(cur, BitAnd):
                b, a = vals.pop(), vals.pop()
                vals.append(a & b)
            elif isinstance(cur, BitOr):
                b, a = vals.pop(), vals.pop()
                vals.append(a | b)
            elif isinstance(cur, BitXor):
                b, a = vals.pop(), vals.pop()
                vals.append(a ^ b)
            elif isinstance(cur, BitNot):
                vals.append(~vals.pop())
            elif isinstance(cur, Slice):
                vals.append((vals.pop() >> cur.lo) & ((1 << (cur.hi - cur.lo + 1)) - 1))
            elif isinstance(cur, Concat):
                n = len(cur.parts)
                part_vals = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                v = 0
                for pv, (_p, w) in zip(part_vals, cur.parts):
                    v = (v << w) | (pv & ((1 << w) - 1))
                vals.append(v)
            else:
                raise TypeError(cur)
    return vals[0]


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
    vals: list[Expr] = []
    stack: list[tuple[Expr, bool]] = [(e, False)]
    while stack:
        cur, done = stack.pop()
        if not done:
            if isinstance(cur, Var):
                vals.append(values.get(cur.name, cur))
            elif isinstance(cur, Const):
                vals.append(cur)
            elif isinstance(cur, Concat):
                stack.append((cur, True))
                for p, _w in reversed(cur.parts):
                    stack.append((p, False))
            else:
                kids = [getattr(cur, f) for f in cur.__dataclass_fields__ if isinstance(getattr(cur, f), Expr)]
                stack.append((cur, True))
                for k in reversed(kids):
                    stack.append((k, False))
        else:
            if isinstance(cur, Concat):
                n = len(cur.parts)
                sub_parts = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                vals.append(Concat(tuple((sp, w) for sp, (_p, w) in zip(sub_parts, cur.parts))))
            else:
                fields = {f: getattr(cur, f) for f in cur.__dataclass_fields__}
                expr_keys = [f for f, v in fields.items() if isinstance(v, Expr)]
                n = len(expr_keys)
                sub_vals = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                for f, sv in zip(expr_keys, sub_vals):
                    fields[f] = sv
                vals.append(type(cur)(**fields))
    return vals[0]


def _fmt(e: Expr) -> str:
    vals: list[str] = []
    stack: list[tuple[Expr, bool]] = [(e, False)]
    while stack:
        cur, done = stack.pop()
        if not done:
            if isinstance(cur, Var):
                vals.append(cur.name)
            elif isinstance(cur, Const):
                vals.append(str(cur.val))
            elif isinstance(cur, Concat):
                stack.append((cur, True))
                for p, _w in reversed(cur.parts):
                    stack.append((p, False))
            else:
                kids = children(cur)
                stack.append((cur, True))
                for k in reversed(kids):
                    stack.append((k, False))
        else:
            if isinstance(cur, Add):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} + {b})")
            elif isinstance(cur, Sub):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} - {b})")
            elif isinstance(cur, Neg):
                vals.append(f"(-{vals.pop()})")
            elif isinstance(cur, Mul):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} * {b})")
            elif isinstance(cur, Pow):
                vals.append(f"({vals.pop()} ** {cur.k})")
            elif isinstance(cur, Shl):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} << {b})")
            elif isinstance(cur, Shr):
                vals.append(f"({vals.pop()} >> {cur.k})")
            elif isinstance(cur, Cmp):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} {cur.op} {b})")
            elif isinstance(cur, Eq):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} == {b})")
            elif isinstance(cur, Ne):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} != {b})")
            elif isinstance(cur, Ite):
                f_s, t_s, c_s = vals.pop(), vals.pop(), vals.pop()
                vals.append(f"({c_s} ? {t_s} : {f_s})")
            elif isinstance(cur, Mod2k):
                a = vals.pop()
                vals.append(f"smod2k({a}, {cur.k})" if cur.signed else f"({a} %% 2^{cur.k})")
            elif isinstance(cur, BitAnd):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} & {b})")
            elif isinstance(cur, BitOr):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} | {b})")
            elif isinstance(cur, BitXor):
                b, a = vals.pop(), vals.pop()
                vals.append(f"({a} ^ {b})")
            elif isinstance(cur, BitNot):
                vals.append(f"(~{vals.pop()})")
            elif isinstance(cur, Slice):
                inner = vals.pop()
                inner = inner if isinstance(cur.a, Var) or inner[:1] in "({" else f"({inner})"
                vals.append(f"{inner}[{cur.hi}:{cur.lo}]" if cur.hi != cur.lo else f"{inner}[{cur.hi}]")
            elif isinstance(cur, Concat):
                n = len(cur.parts)
                p_strs = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                rendered = []
                for ps, (p, w) in zip(p_strs, cur.parts):
                    if width(p) == w:
                        rendered.append(ps)
                    elif isinstance(p, Const) and p.val >= 0:
                        rendered.append(f"{w}'d{p.val}")
                    else:
                        rendered.append(f"({ps})[{w - 1}:0]")
                vals.append("{" + ", ".join(rendered) + "}")
            else:
                raise TypeError(cur)
    return vals[0]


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
    def _norm_local(node: Expr, sz_a: int = 0, sz_b: int = 0) -> Expr:
        # x & (2**k-1) is exactly the unsigned low-k-bit view, including
        # negative x. Emit a width conversion rather than a W-bit mask whose
        # source cost grows with unrelated comparisons in the same module.
        if isinstance(node, BitAnd):
            for value, mask in ((node.a, node.b), (node.b, node.a)):
                if isinstance(mask, Const) and mask.val >= 0 and (mask.val & (mask.val + 1)) == 0:
                    return Const(0) if mask.val == 0 else Mod2k(value, mask.val.bit_length(), False)
        # Ring identities expose common sums without crossing an explicit
        # truncation/cast boundary. All arithmetic remains at emission width.
        if isinstance(node, Sub) and isinstance(node.a, Sub):
            node = Sub(node.a.a, _norm_local(Add(node.a.b, node.b), sz_a, sz_b))
        # Multiplication by a negative literal can synthesize a long signed
        # partial-product network. Keep the same integer function as a
        # positive constant multiply followed by negation.
        negative = False
        if isinstance(node, Mul):
            a, b = node.a, node.b
            if isinstance(a, Const) and a.val < 0:
                a, negative = Const(-a.val), not negative
            if isinstance(b, Const) and b.val < 0:
                b, negative = Const(-b.val), not negative
            node = Mul(a, b)
        if isinstance(node, (Add, Mul)):
            if sz_a <= 64 and sz_b <= 64:
                swap = to_string(node.a) > to_string(node.b)
            else:
                swap = (sz_a, hash(node.a)) > (sz_b, hash(node.b))
            if swap:
                node = type(node)(node.b, node.a)
        if negative:
            node = Neg(node)
        return node

    def normalize(root: Expr) -> Expr:
        vals: list[Expr] = []
        sizes: list[int] = []
        stack: list[tuple[Expr, bool]] = [(root, False)]
        while stack:
            cur, done = stack.pop()
            if not done:
                if isinstance(cur, (Var, Const)):
                    vals.append(cur)
                    sizes.append(1)
                elif isinstance(cur, Concat):
                    stack.append((cur, True))
                    for part, _bits in reversed(cur.parts):
                        stack.append((part, False))
                else:
                    kids = [getattr(cur, f) for f in cur.__dataclass_fields__ if isinstance(getattr(cur, f), Expr)]
                    stack.append((cur, True))
                    for k in reversed(kids):
                        stack.append((k, False))
            else:
                if isinstance(cur, Concat):
                    n = len(cur.parts)
                    sub_parts = vals[-n:] if n else []
                    sub_sz = sizes[-n:] if n else []
                    if n:
                        del vals[-n:]
                        del sizes[-n:]
                    node = Concat(tuple((sp, bits) for sp, (_p, bits) in zip(sub_parts, cur.parts)))
                    vals.append(_norm_local(node))
                    sizes.append(1 + sum(sub_sz))
                else:
                    fields = {name: getattr(cur, name) for name in cur.__dataclass_fields__}
                    ekeys = [name for name, val in fields.items() if isinstance(val, Expr)]
                    n = len(ekeys)
                    svals = vals[-n:] if n else []
                    sub_sz = sizes[-n:] if n else []
                    if n:
                        del vals[-n:]
                        del sizes[-n:]
                    for name, sv in zip(ekeys, svals):
                        fields[name] = sv
                    node = type(cur)(**fields)
                    sz_a = sub_sz[0] if len(sub_sz) >= 1 else 0
                    sz_b = sub_sz[1] if len(sub_sz) >= 2 else 0
                    vals.append(_norm_local(node, sz_a, sz_b))
                    sizes.append(1 + sum(sub_sz))
        return vals[0]

    out_exprs = {name: (normalize(expr), bits, signed) for name, (expr, bits, signed) in out_exprs.items()}

    # Pure modular expressions (+,-,*,<<,mod,const,var) are equivalent under
    # truncation, so the PO width suffices; comparisons/ite/>> need exact
    # values and get wide vectors. Narrow vectors keep yosys synthesis of
    # multiplier-heavy candidates tractable during CEC.
    def _pure_mod(root: Expr) -> bool:
        stack = [root]
        while stack:
            cur = stack.pop()
            if isinstance(cur, (Var, Const)):
                continue
            if isinstance(cur, (Add, Sub, Mul, Neg, Shl, Mod2k, BitAnd, BitOr, BitXor, BitNot)):
                stack.extend(children(cur))
            elif isinstance(cur, Pow):
                stack.append(cur.a)
            else:
                return False
        return True

    def _max_modk(root: Expr) -> int:
        best_k = 0
        stack = [root]
        while stack:
            cur = stack.pop()
            k = cur.k if isinstance(cur, Mod2k) else (cur.hi + 1 if isinstance(cur, Slice) else width(cur) or 0)
            if k > best_k:
                best_k = k
            stack.extend(children(cur))
        return best_k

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

    def fmt(root: Expr) -> str:
        vals: list[str] = []
        stack: list[tuple[Expr, bool]] = [(root, False)]
        while stack:
            cur, done = stack.pop()
            if not done:
                if cur in shared:
                    vals.append(shared[cur])
                    continue
                if isinstance(cur, Var):
                    vals.append(f"{verilog_name(cur.name)}$x")
                    continue
                if isinstance(cur, Const):
                    if cur.val < 0 and fixed_width_negative_literals:
                        vals.append(f"{W}'sh{cur.val % (1 << W):x}")
                    else:
                        vals.append(f"-{W}'sd{-cur.val}" if cur.val < 0 else f"{W}'sd{cur.val}")
                    continue
                if isinstance(cur, Pow):
                    if cur.k < 0:
                        raise ValueError('negative integer exponents are unsupported')
                    if cur.k == 0:
                        vals.append(f"{W}'sd1")
                        continue
                    if (narrow_unsigned_squares and cur.k == 2 and isinstance(cur.a, Var)
                            and cur.a.name in unsigned_widths):
                        vnm = verilog_name(cur.a.name)
                        product = wire(f"{vnm} * {vnm}", min(W, 2 * unsigned_widths[cur.a.name]), False)
                        res_s = wire(product)
                        if occurrences[cur] > 1:
                            shared[cur] = wire(res_s)
                            vals.append(shared[cur])
                        else:
                            vals.append(res_s)
                        continue
                if isinstance(cur, Mod2k) and cur.k <= 0:
                    vals.append(f"{W}'sd0")
                    continue
                stack.append((cur, True))
                kids = [p for p, _w in cur.parts] if isinstance(cur, Concat) else children(cur)
                for k in reversed(kids):
                    stack.append((k, False))
            else:
                if cur in shared:
                    n = len(cur.parts) if isinstance(cur, Concat) else len(children(cur))
                    if n:
                        del vals[-n:]
                    vals.append(shared[cur])
                    continue
                if isinstance(cur, BitAnd):
                    b, a = vals.pop(), vals.pop(); text = f"({a} & {b})"
                elif isinstance(cur, BitOr):
                    b, a = vals.pop(), vals.pop(); text = f"({a} | {b})"
                elif isinstance(cur, BitXor):
                    b, a = vals.pop(), vals.pop(); text = f"({a} ^ {b})"
                elif isinstance(cur, BitNot):
                    text = f"(~{vals.pop()})"
                elif isinstance(cur, Slice):
                    bits = cur.hi - cur.lo + 1
                    operand = wire(vals.pop())
                    view = operand if cur.lo == 0 else f"{operand}[{cur.hi}:{cur.lo}]"
                    text = wire(wire(view, bits, False))
                elif isinstance(cur, Concat):
                    n = len(cur.parts)
                    p_strs = vals[-n:] if n else []
                    if n:
                        del vals[-n:]
                    parts = ", ".join(wire(ps, w, False) for ps, (_p, w) in zip(p_strs, cur.parts))
                    text = wire("{" + parts + "}")
                elif isinstance(cur, Add):
                    b, a = vals.pop(), vals.pop(); text = f"({a} + {b})"
                elif isinstance(cur, Sub):
                    b, a = vals.pop(), vals.pop(); text = f"({a} - {b})"
                elif isinstance(cur, Neg):
                    text = f"(-{vals.pop()})"
                elif isinstance(cur, Mul):
                    b, a = vals.pop(), vals.pop(); text = f"({a} * {b})"
                elif isinstance(cur, Pow):
                    a = vals.pop()
                    text = a if cur.k == 1 else f"({a} ** {cur.k})"
                elif isinstance(cur, Shl):
                    b, a = vals.pop(), vals.pop(); text = f"({a} << {b})"
                elif isinstance(cur, Shr):
                    text = f"({vals.pop()} >>> {cur.k})"
                elif isinstance(cur, Cmp):
                    b, a = vals.pop(), vals.pop(); text = wire(f"({a} {cur.op} {b})")
                elif isinstance(cur, Eq):
                    b, a = vals.pop(), vals.pop(); text = wire(f"({a} == {b})")
                elif isinstance(cur, Ne):
                    b, a = vals.pop(), vals.pop(); text = wire(f"({a} != {b})")
                elif isinstance(cur, Ite):
                    f_s, t_s, c_s = vals.pop(), vals.pop(), vals.pop()
                    text = f"({c_s} ? {t_s} : {f_s})"
                elif isinstance(cur, Mod2k):
                    text = wire(wire(vals.pop(), cur.k, cur.signed))
                else:
                    raise TypeError(cur)
                if occurrences[cur] > 1 and not isinstance(cur, (Var, Const)):
                    shared[cur] = wire(text)
                    vals.append(shared[cur])
                else:
                    vals.append(text)
        return vals[0]

    for name, (e, out_width, _s) in out_exprs.items():
        text = fmt(e)
        lines += aux
        aux.clear()
        v = verilog_name(name)
        lines.append(f"  wire signed [{W-1}:0] {v}$full = {text};")
        lines.append(f"  assign {v} = {v}$full;")
    lines.append("endmodule")
    return "\n".join(lines)
