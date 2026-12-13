"""SCA proofs of polynomial blocks of a netlist view.

An expression that is a polynomial over whole input words (+, -, *, powers,
constant left shifts), possibly complemented or XORed with a constant at the
top, is decided modulo 2^width by the SCA backends of `arith.prove_aig`:
Arisca for any such polynomial, AMulet2 also for an n x n product with a
2n-bit result. They rewrite the gate polynomials backward with adder
extraction, which avoids the blowup that plain rewriting and SAT meet on
multipliers and squarers. Only a reported success counts; a failure, timeout
or missing tool leaves the block to the next method.
"""

from __future__ import annotations

import tempfile
import math
from time import monotonic
from pathlib import Path

from ..circuit.netlist import Netlist, Word
from ..expr import ast
from ..expr.simplify import simplify
from .arith import binary as _arith_binary, prove_aig


def _transparent(e: ast.Expr, width: int) -> bool:
    """A truncation that keeps every bit below `width`, so it does not change
    a value modulo 2^width (signed or not)."""
    return ((isinstance(e, ast.Mod2k) and e.k >= width) or
            (isinstance(e, ast.Slice) and e.lo == 0 and e.hi + 1 >= width))


def _input_view(e: ast.Expr, widths: dict[str, int]) -> bool:
    """A cast, slice, low mask or right shift of a known input word.

    The operand may have a signed view: its low native bits are unchanged.
    General truncations of arithmetic expressions are deliberately excluded.
    """
    if not isinstance(e, (ast.Mod2k, ast.Slice, ast.Shr, ast.BitAnd)) or not isinstance(e.a, ast.Var):
        return False
    native = widths.get(e.a.name, 0)
    if isinstance(e, ast.Shr):
        return native > 0 and 0 <= e.k < native
    if isinstance(e, ast.BitAnd):
        mask = e.b.val if isinstance(e.b, ast.Const) else 0
        return mask > 0 and mask & (mask + 1) == 0 and mask.bit_length() <= native
    if isinstance(e, ast.Mod2k):
        return 0 < e.k <= native
    return 0 <= e.lo <= e.hi < native


def _boolean_value(e: ast.Expr, widths: dict[str, int]) -> bool:
    """Only expressions whose *integer value* is exactly zero or one."""
    if isinstance(e, ast.Var):
        return widths.get(e.name) == 1
    if not _input_view(e, widths):
        return False
    return ((isinstance(e, ast.Slice) and e.hi == e.lo) or
            (isinstance(e, ast.Mod2k) and e.k == 1 and not e.signed) or
            (isinstance(e, ast.BitAnd) and e.b.val == 1))


def _boolean_guard(e: ast.Expr, widths: dict[str, int]) -> ast.Expr | None:
    """Exact nonzero predicate, without treating a wide word as a Boolean bit."""
    if isinstance(e, ast.Const):
        return ast.Const(int(e.val != 0))
    if _boolean_value(e, widths):
        return e
    if isinstance(e, (ast.Eq, ast.Ne)):
        for bit, constant in ((e.a, e.b), (e.b, e.a)):
            if (_boolean_value(bit, widths) and isinstance(constant, ast.Const)
                    and constant.val in (0, 1)):
                positive = (constant.val == 1) == isinstance(e, ast.Eq)
                return bit if positive else ast.Sub(ast.Const(1), bit)
    return None


def _polynomial(e: ast.Expr, width: int, widths: dict[str, int] | None = None) -> bool:
    widths = widths or {}
    stack: list[ast.Expr] = [e]
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.Var, ast.Const)) or _input_view(cur, widths):
            continue
        if isinstance(cur, ast.Concat):
            from .finite_views import admissible
            if not admissible(cur, widths):
                return False
        elif isinstance(cur, ast.Ite):
            if _boolean_guard(cur.c, widths) is None:
                return False
            stack.append(cur.f)
            stack.append(cur.t)
        elif isinstance(cur, (ast.Add, ast.Sub, ast.Mul)):
            stack.append(cur.b)
            stack.append(cur.a)
        elif isinstance(cur, (ast.Neg, ast.Pow)):
            stack.append(cur.a)
        elif isinstance(cur, ast.Shl):
            if not (isinstance(cur.b, ast.Const) and cur.b.val >= 0):
                return False
            stack.append(cur.a)
        elif _transparent(cur, width):
            stack.append(cur.a)
        else:
            return False
    return True


def split_polynomial(e: ast.Expr, width: int, widths: dict[str, int] | None = None) -> tuple[ast.Expr, int] | None:
    """(p, mask) with e == p ^ mask modulo 2^width and p a polynomial over at
    least one word, or None."""
    e = simplify(e)
    full, mask = (1 << width) - 1, 0
    while True:
        if isinstance(e, ast.BitNot):
            mask, e = mask ^ full, e.a
        elif isinstance(e, ast.BitXor) and isinstance(e.b, ast.Const):
            mask, e = mask ^ (e.b.val & full), e.a
        elif isinstance(e, ast.BitXor) and isinstance(e.a, ast.Const):
            mask, e = mask ^ (e.a.val & full), e.b
        elif _transparent(e, width):
            e = e.a
        else:
            break
    return (e, mask) if _polynomial(e, width, widths) and ast.variables(e) else None


def _spec(e: ast.Expr, offsets: dict[str, tuple[int, int]], signed: set[str]) -> str:
    """Arisca's spec syntax: [n:i] is the unsigned n-bit value of inputs
    i..i+n-1. Arisca's --signed applies to every word, so a signed word is
    written as its unsigned value minus 2^n times its sign bit."""
    widths_map = {name: bits for name, (_, bits) in offsets.items()}
    vals: list[str] = []
    stack: list[tuple[ast.Expr, bool]] = [(e, False)]
    while stack:
        cur, done = stack.pop()
        if not done:
            if isinstance(cur, ast.Var):
                offset, width = offsets[cur.name]
                if cur.name in signed and width > 1:
                    vals.append(f"([{width}:{offset}]-{1 << width}*[1:{offset + width - 1}])")
                else:
                    vals.append(f"[{width}:{offset}]")
            elif _input_view(cur, widths_map):
                offset, native = offsets[cur.a.name]
                if isinstance(cur, ast.Shr):
                    bits = native - cur.k
                    unsigned = f"[{bits}:{offset+cur.k}]"
                    vals.append(
                        f"({unsigned}-{1 << bits}*[1:{offset+native-1}])"
                        if cur.a.name in signed and native > 1 else unsigned
                    )
                elif isinstance(cur, ast.BitAnd):
                    vals.append(f"[{cur.b.val.bit_length()}:{offset}]")
                elif isinstance(cur, ast.Slice):
                    vals.append(f"[{cur.hi-cur.lo+1}:{offset+cur.lo}]")
                else:
                    unsigned = f"[{cur.k}:{offset}]"
                    vals.append(f"({unsigned}-{1 << cur.k}*[1:{offset+cur.k-1}])" if cur.signed else unsigned)
            elif isinstance(cur, ast.Concat):
                from .finite_views import specification
                vals.append(specification(cur, offsets, signed))
            elif isinstance(cur, ast.Const):
                vals.append(f"({cur.val})" if cur.val >= 0 else f"(-{-cur.val})")
            elif isinstance(cur, ast.Ite):
                guard = _boolean_guard(cur.c, widths_map)
                if guard is None:
                    raise ValueError('conditional guard is not a supported Boolean bit')
                stack.append((cur, True))
                stack.append((cur.f, False))
                stack.append((cur.t, False))
                stack.append((guard, False))
            elif isinstance(cur, (ast.Add, ast.Sub, ast.Mul)):
                stack.append((cur, True))
                stack.append((cur.b, False))
                stack.append((cur.a, False))
            elif isinstance(cur, (ast.Neg, ast.Pow, ast.Shl)):
                stack.append((cur, True))
                stack.append((cur.a, False))
            else:
                stack.append((cur.a, False))
        else:
            if isinstance(cur, ast.Ite):
                f_s, t_s, g_s = vals.pop(), vals.pop(), vals.pop()
                vals.append(f"(({g_s}*{t_s})+((1-{g_s})*{f_s}))")
            elif isinstance(cur, ast.Add):
                b, a = vals.pop(), vals.pop(); vals.append(f"({a}+{b})")
            elif isinstance(cur, ast.Sub):
                b, a = vals.pop(), vals.pop(); vals.append(f"({a}-{b})")
            elif isinstance(cur, ast.Mul):
                b, a = vals.pop(), vals.pop(); vals.append(f"({a}*{b})")
            elif isinstance(cur, ast.Neg):
                vals.append(f"(-{vals.pop()})")
            elif isinstance(cur, ast.Pow):
                a = vals.pop()
                vals.append("(" + "*".join([a] * cur.k) + ")" if cur.k else "(1)")
            elif isinstance(cur, ast.Shl):
                vals.append(f"({vals.pop()}*{1 << cur.b.val})")
    return vals[0]


def _aig_literals(nl: Netlist, inputs: list[Word], po: Word, mask: int):
    bits = [b for w in inputs for b in w.bits]
    lit = {b: 2 * (k + 1) for k, b in enumerate(bits)}
    ands: dict[int, tuple[int, int]] = {}
    strash: dict[tuple[int, int], int] = {}

    def conj(a, b):
        if a == 0 or b == 0 or a == (b ^ 1):
            return 0
        if a == 1:
            return b
        if b == 1 or a == b:
            return a
        key = (a, b) if a <= b else (b, a)
        hit = strash.get(key)
        if hit is not None:
            return hit
        out = 2 * (len(bits) + len(ands) + 1)
        ands[out] = key
        strash[key] = out
        return out

    if nl.const0 is not None:
        lit[nl.const0] = 0
    if nl.const1 is not None:
        lit[nl.const1] = 1

    for g in nl.topo_gates():
        base = {"nand": "and", "nor": "or", "xnor": "xor", "not": "buf"}.get(g.kind, g.kind)
        if base not in ("and", "or", "xor", "buf"):
            raise ValueError(g.kind)
        v = lit[g.ins[0]]
        for i in g.ins[1:]:
            y = lit[i]
            v = (conj(v, y) if base == "and" else conj(v ^ 1, y ^ 1) ^ 1 if base == "or" else
                 conj(conj(v, y ^ 1) ^ 1, conj(v ^ 1, y) ^ 1) ^ 1)
        lit[g.out] = v ^ (g.kind in ("nand", "nor", "xnor", "not"))
    outs = [lit[b] ^ ((mask >> i) & 1) for i, b in enumerate(po.bits)]
    # Arisca ba259cd can leave the AIG constant node as symbolic x0 when
    # a PO directly references literal 0/1. Encode ONLY top-level constant POs
    # with x & ~x (after all internal constants are completely swept, preventing
    # Arisca's "Constant signal is not completely reduced" panic!).
    if bits and any(o in (0, 1) for o in outs):
        zero_out = 2 * (len(bits) + len(ands) + 1)
        ands[zero_out] = (2, 3)
        outs = [(zero_out ^ o) if o in (0, 1) else o for o in outs]
    return len(bits), outs, ands


def write_aag(nl: Netlist, inputs: list[Word], po: Word, mask: int, path: Path) -> tuple[list[int], dict]:
    """Write ASCII AIGER, keeping the specified PI order and output phases."""
    input_count, outs, ands = _aig_literals(nl, inputs, po, mask)
    lines = [f"aag {input_count + len(ands)} {input_count} 0 {len(outs)} {len(ands)}"]
    lines += [str(2 * (k + 1)) for k in range(input_count)] + [str(o) for o in outs]
    lines += [f"{out} {a} {b}" for out, (a, b) in ands.items()]
    path.write_text("\n".join(lines) + "\n")
    return outs, ands


def binary_aig(nl: Netlist, inputs: list[Word], po: Word, mask: int) -> bytes:
    """Encode the same ordered, zero-latch graph in binary AIGER."""
    input_count, outs, ands = _aig_literals(nl, inputs, po, mask)
    # Emit only reachable ANDs in output-rooted, fanin-first order. ABC's
    # BDD construction can have different peak sizes for equivalent orders.
    renumbered = {2 * index: 2 * index for index in range(input_count + 1)}
    reachable = []

    def remap(literal):
        return renumbered[literal & ~1] ^ (literal & 1)

    for output in outs:
        pending = [(output & ~1, False)]
        while pending:
            node, ready = pending.pop()
            if node in renumbered:
                continue
            left, right = ands[node]
            if ready:
                destination = 2 * (input_count + len(reachable) + 1)
                renumbered[node] = destination
                reachable.append((destination, remap(left), remap(right)))
            else:
                pending.extend(((node, True), (right & ~1, False), (left & ~1, False)))

    header = f"aig {input_count + len(reachable)} {input_count} 0 {len(outs)} {len(reachable)}\n"
    encoded = bytearray(header.encode("ascii"))
    for literal in outs:
        encoded.extend(f"{remap(literal)}\n".encode("ascii"))

    def write_delta(value):
        while value >= 128:
            encoded.append((value & 127) | 128)
            value >>= 7
        encoded.append(value)

    for output, a, b in reachable:
        high, low = (a, b) if a >= b else (b, a)
        write_delta(output - high)
        write_delta(high - low)
    return bytes(encoded)


def aag_to_binary_aig(aag_path: Path) -> bytes:
    """Pure-Python ASCII AIGER (.aag) -> binary AIGER (.aig) conversion (zero Yosys overhead)."""
    lines = aag_path.read_text().splitlines()
    hdr = lines[0].split()
    if len(hdr) < 6 or hdr[0] != "aag":
        raise ValueError(f"not an ASCII AIGER file: {aag_path}")
    _, m_s, i_s, l_s, o_s, a_s = hdr[:6]
    n_in, n_latch, n_out, n_and = int(i_s), int(l_s), int(o_s), int(a_s)
    if n_latch != 0:
        raise ValueError("binary conversion requires combinational (0-latch) AIGER")
    pos = 1
    in_lits = [int(lines[pos + k]) for k in range(n_in)]
    pos += n_in
    out_lits = [int(lines[pos + k]) for k in range(n_out)]
    pos += n_out
    ands: dict[int, tuple[int, int]] = {}
    for k in range(n_and):
        lhs, r0, r1 = map(int, lines[pos + k].split())
        ands[lhs] = (r0, r1)
    renumbered = {0: 0}
    for idx, lit in enumerate(in_lits):
        renumbered[lit] = 2 * (idx + 1)
    reachable = []

    def remap(lit: int) -> int:
        return renumbered[lit & ~1] ^ (lit & 1)

    for o in out_lits:
        pending = [(o & ~1, False)]
        while pending:
            node, ready = pending.pop()
            if node in renumbered:
                continue
            r0, r1 = ands[node]
            if ready:
                dst = 2 * (n_in + len(reachable) + 1)
                renumbered[node] = dst
                reachable.append((dst, remap(r0), remap(r1)))
            else:
                pending.extend(((node, True), (r1 & ~1, False), (r0 & ~1, False)))

    encoded = bytearray(f"aig {n_in + len(reachable)} {n_in} 0 {n_out} {len(reachable)}\n".encode("ascii"))
    for o in out_lits:
        encoded.extend(f"{remap(o)}\n".encode("ascii"))

    def write_delta(v: int) -> None:
        while v >= 128:
            encoded.append((v & 127) | 128)
            v >>= 7
        encoded.append(v)

    for dst, a, b in reachable:
        hi, lo = (a, b) if a >= b else (b, a)
        write_delta(dst - hi)
        write_delta(hi - lo)
    return bytes(encoded)


def write_named_aig(nl: Netlist, in_words: list[Word], out_words: list[Word], path: Path) -> None:
    """Directly emit binary AIGER with input/output symbol names for ABC `cec` (zero Yosys call)."""
    all_out_bits = [b for w in out_words for b in w.bits]
    _, cone = nl.fanin_cone(all_out_bits)
    sub = Netlist(
        nl.name, nl.n_nets, nl.net_names, cone,
        [b for w in in_words for b in w.bits], all_out_bits,
        list(in_words), [Word("out", all_out_bits, False)],
        nl.const0, nl.const1,
    )
    raw = binary_aig(sub, in_words, sub.out_words[0], 0)
    syms = []
    idx = 0
    for w in in_words:
        for i in range(w.width):
            syms.append(f"i{idx} {w.name}[{i}]" if w.width > 1 else f"i{idx} {w.name}")
            idx += 1
    oidx = 0
    for w in out_words:
        for i in range(w.width):
            syms.append(f"o{oidx} {w.name}[{i}]" if w.width > 1 else f"o{oidx} {w.name}")
            oidx += 1
    path.write_bytes(raw + ("\n".join(syms) + "\n").encode("ascii"))


def _product(p: ast.Expr, in_words: list[Word], width: int, signed: set[str]):
    """(a, b, signed) when p is a*b of two equal-width words, signed alike,
    that are the only inputs, with a 2n-bit result: AMulet2's one shape."""
    if not (isinstance(p, ast.Mul) and isinstance(p.a, ast.Var) and isinstance(p.b, ast.Var)):
        return None
    words = {w.name: w for w in in_words}
    if p.a.name == p.b.name or set(words) != {p.a.name, p.b.name}:
        return None
    a, b = words[p.a.name], words[p.b.name]
    kinds = {w.name in signed and w.width > 1 for w in (a, b)}
    if a.width != b.width or width != 2 * a.width or len(kinds) != 1:
        return None
    return a, b, kinds.pop()


def supports(expr: ast.Expr, width: int, widths: dict[str, int], signed: set[str] | None = None) -> bool:
    """Admissible arithmetic proof shape; backend success is still required."""
    from .shifted import supports as shifted_supports
    from .range_casts import strip_proven_casts
    expr,_ = strip_proven_casts(expr,widths,signed or set())
    return split_polynomial(expr,width,widths) is not None or shifted_supports(expr,width,widths)


def _poly_bounds(e: ast.Expr, widths: dict[str, int], signed: set[str]) -> tuple[int, int] | None:
    """Exact conservative integer range [lo, hi] of polynomial AST `e` over universal inputs."""
    if isinstance(e, ast.Const):
        return (e.val, e.val)
    if isinstance(e, ast.Var):
        w = widths.get(e.name)
        if w is None or w <= 0:
            return None
        if e.name in signed and w > 1:
            return (-(1 << (w - 1)), (1 << (w - 1)) - 1)
        return (0, (1 << w) - 1)
    if _input_view(e, widths):
        native = widths[e.a.name]
        if isinstance(e, ast.Shr):
            bits = native - e.k
            if e.a.name in signed and native > 1:
                return (-(1 << (bits - 1)), (1 << (bits - 1)) - 1)
            return (0, (1 << bits) - 1)
        if isinstance(e, ast.BitAnd):
            return (0, e.b.val)
        if isinstance(e, ast.Slice):
            return (0, (1 << (e.hi - e.lo + 1)) - 1)
        if isinstance(e, ast.Mod2k):
            if e.signed and e.k > 1:
                return (-(1 << (e.k - 1)), (1 << (e.k - 1)) - 1)
            return (0, (1 << e.k) - 1)
        return None
    if isinstance(e, ast.Neg):
        b = _poly_bounds(e.a, widths, signed)
        return None if b is None else (-b[1], -b[0])
    if isinstance(e, ast.Add):
        a, b = _poly_bounds(e.a, widths, signed), _poly_bounds(e.b, widths, signed)
        return None if a is None or b is None else (a[0] + b[0], a[1] + b[1])
    if isinstance(e, ast.Sub):
        a, b = _poly_bounds(e.a, widths, signed), _poly_bounds(e.b, widths, signed)
        return None if a is None or b is None else (a[0] - b[1], a[1] - b[0])
    if isinstance(e, ast.Mul):
        a, b = _poly_bounds(e.a, widths, signed), _poly_bounds(e.b, widths, signed)
        if a is None or b is None:
            return None
        prods = (a[0] * b[0], a[0] * b[1], a[1] * b[0], a[1] * b[1])
        return (min(prods), max(prods))
    if isinstance(e, ast.Shl) and isinstance(e.b, ast.Const) and 0 <= e.b.val <= 256:
        a = _poly_bounds(e.a, widths, signed)
        return None if a is None else (a[0] << e.b.val, a[1] << e.b.val)
    if isinstance(e, ast.Pow) and 0 <= e.k <= 8:
        a = _poly_bounds(e.a, widths, signed)
        if a is None:
            return None
        if e.k == 0:
            return (1, 1)
        lo_p, hi_p = a[0] ** e.k, a[1] ** e.k
        if e.k % 2 == 0 and a[0] <= 0 <= a[1]:
            return (0, max(lo_p, hi_p))
        return (min(lo_p, hi_p), max(lo_p, hi_p))
    if isinstance(e, ast.Ite):
        t, f = _poly_bounds(e.t, widths, signed), _poly_bounds(e.f, widths, signed)
        return None if t is None or f is None else (min(t[0], f[0]), max(t[1], f[1]))
    return None


def _effective_poly_width(
    p: ast.Expr, mask: int, width: int, widths: dict[str, int], signed: set[str]
) -> tuple[int, str] | None:
    """Return `(k, 'const'|'signext')` when `p` provably fits in `k < width` active bits."""
    if width <= 1:
        return None
    bounds = _poly_bounds(p, widths, signed)
    if bounds is None:
        return None
    lo, hi = bounds
    if lo >= 0:
        k = max(1, hi.bit_length())
        if k < width and hi < (1 << k):
            return (k, "const")
    elif mask == 0:
        k = max(1, max((-lo - 1).bit_length(), hi.bit_length()) + 1)
        if k < width and -(1 << (k - 1)) <= lo and hi < (1 << (k - 1)):
            return (k, "signext")
    return None


def _prove_high_slice_bits(
    nl: Netlist,
    po: Word,
    eff_k: int,
    mode: str,
    mask: int,
    work: Path,
    timeout: float,
) -> str:
    """Formally prove high bits `po.bits[eff_k:]` equal constant `(mask >> eff_k)` or sign-bit `po.bits[eff_k-1]`."""
    from .cec import _abc_cec

    hi_bits = list(po.bits[eff_k:])
    if not hi_bits or timeout <= 0.1:
        return "unknown"
    hi_word = Word(f"{po.name}_hi", hi_bits, False)
    oa = work / "hi_orig.aig"
    ra = work / "hi_ref.aig"
    write_named_aig(nl, nl.in_words, [hi_word], oa)
    if mode == "const":
        c0 = nl.const0 if nl.const0 is not None else nl.n_nets
        c1 = nl.const1 if nl.const1 is not None else (c0 + 1 if nl.const0 is None else nl.n_nets)
        n_nets = max(nl.n_nets, c0 + 1, c1 + 1)
        ref_bits = [c1 if ((mask >> (eff_k + i)) & 1) else c0 for i in range(len(hi_bits))]
        ref_word = Word(f"{po.name}_hi", ref_bits, False)
        ref_nl = Netlist(
            nl.name, n_nets, dict(nl.net_names), [],
            [b for iw in nl.in_words for b in iw.bits], ref_bits,
            list(nl.in_words), [ref_word], c0, c1,
        )
        write_named_aig(ref_nl, ref_nl.in_words, [ref_word], ra)
    else:
        sign_bit = po.bits[eff_k - 1]
        ref_word = Word(f"{po.name}_hi", [sign_bit] * len(hi_bits), False)
        write_named_aig(nl, nl.in_words, [ref_word], ra)
    st, _det = _abc_cec(str(oa), str(ra), timeout)
    return st


def prove(nl: Netlist, po: Word, expr: ast.Expr, signed: set[str], timeout: float,
          workdir: str | None = None) -> str | None:
    """Prove po == expr modulo 2^width for every input, or return None.

    Scoped proof, lowering and fallback backends share one cooperative deadline.
    A result observed at/after it is unknown; the caller owns the hard worker.
    """
    from .range_casts import strip_proven_casts
    from .diagnostics import emit
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        emit('budget', stage='sca', status='unknown', reason='invalid SCA proof budget')
        return None
    deadline = monotonic() + timeout

    def remaining():
        left = deadline - monotonic()
        if left <= 0:
            emit('budget', stage='sca', status='unknown', reason='SCA proof deadline exhausted')
        return left

    widths = {w.name: w.width for w in nl.in_words}
    expr, removed = strip_proven_casts(expr, widths, signed)
    if removed:
        emit('exact-rewrite', stage='range-cast-normalization', status='normalized',
             removed_casts=removed, scope_basis='universal native input ranges; no sampled or reachable-cut assumptions')
    # A fresh symbolic proof of the exact independent-input view can discharge
    # word cuts without an external arithmetic executable. Unknown falls through.
    from .scoped_polynomial import prove as scoped_prove
    from .diagnostics import stage

    # On large (>10k gate) Arisca-compatible polynomial cones, skip slow Python
    # sparse polynomial reduction so Arisca gets the full cut budget immediately.
    split: tuple[ast.Expr, int] | None = None
    split_computed = False
    skip_scoped = False
    if len(nl.gates) > 10_000 and _arith_binary("arisca") is not None:
        split = split_polynomial(expr, po.width, widths)
        split_computed = True
        skip_scoped = split is not None
    if not skip_scoped:
        left = remaining()
        if left <= 0:
            return None
        scoped_budget = min(left, 10.0)
        with stage("scoped-polynomial", scoped_budget) as observation:
            certificate = scoped_prove(nl, po, expr, signed, scoped_budget)
            observation.update(certificate)
        left = remaining()
        if left <= 0:
            return None
        if certificate["status"] == "proved":
            return (
                "scoped-certified-adder-polynomial(view="
                + certificate["view_digest"]
                + "; polynomial="
                + certificate["polynomial_digest"]
                + ")"
            )
    if not split_computed:
        split = split_polynomial(expr, po.width, widths)
    if split is None:
        from .shifted import prove as prove_shifted
        left = remaining()
        if left <= 0:
            return None
        method = prove_shifted(nl,po,expr,signed,left,workdir)
        return method if remaining() > 0 else None
    p, mask = split
    product = _product(p, nl.in_words, po.width, signed)
    with tempfile.TemporaryDirectory(prefix="netx-sca-", dir=workdir) as tmp:
        work = Path(tmp)
        if product:
            a, b, both_signed = product
            outs, ands = write_aag(nl, [a, b], po, mask, work / "block.aag")
            spec = f"[{a.width}]*[{b.width}]"
            # AMulet2 takes the inputs as interleaved a/b bits when output 0
            # is the AND of inputs 0 and 1; here they are a's bits, then b's.
            backend = "arisca" if a.width > 1 and set(ands.get(outs[0] & ~1, ())) == {2, 4} else "auto"
        else:
            offsets, k = {}, 0
            for w in nl.in_words:
                offsets[w.name], k = (k, w.width), k + w.width
            spec, both_signed, backend = _spec(p, offsets, signed), False, "arisca"
            eff = _effective_poly_width(p, mask, po.width, widths, signed)
            if eff is not None:
                eff_k, eff_mode = eff
                hi_left = min(5.0, max(0.0, remaining() * 0.35))
                hi_st = _prove_high_slice_bits(nl, po, eff_k, eff_mode, mask, work, hi_left)
                if hi_st == "cex":
                    return None
                if hi_st == "equiv":
                    lo_po = Word(po.name, list(po.bits[:eff_k]), False)
                    lo_mask = mask & ((1 << eff_k) - 1)
                    write_aag(nl, nl.in_words, lo_po, lo_mask, work / "block_low.aag")
                    left = remaining()
                    if left <= 0:
                        return None
                    lo_res = prove_aig(work / "block_low.aag", spec, both_signed, work, left, backend)
                    if lo_res["status"] == "equiv" and remaining() > 0:
                        return f"{lo_res['backend']}-effwidth({eff_k}/{po.width})"
                    return None
            write_aag(nl, nl.in_words, po, mask, work / "block.aag")
        left = remaining()
        if left <= 0:
            return None
        result = prove_aig(work / "block.aag", spec, both_signed, work, left, backend)
    return result["backend"] if result["status"] == "equiv" and remaining() > 0 else None
