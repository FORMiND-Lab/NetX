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
from .arith import prove_aig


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
    if isinstance(e, (ast.Var, ast.Const)) or _input_view(e, widths):
        return True
    if isinstance(e, ast.Concat):
        from .finite_views import admissible
        return admissible(e, widths)
    if isinstance(e, ast.Ite):
        return (_boolean_guard(e.c, widths) is not None and
                _polynomial(e.t, width, widths) and _polynomial(e.f, width, widths))
    if isinstance(e, (ast.Add, ast.Sub, ast.Mul)):
        return _polynomial(e.a, width, widths) and _polynomial(e.b, width, widths)
    if isinstance(e, (ast.Neg, ast.Pow)):
        return _polynomial(e.a, width, widths)
    if isinstance(e, ast.Shl):
        return isinstance(e.b, ast.Const) and e.b.val >= 0 and _polynomial(e.a, width, widths)
    return _transparent(e, width) and _polynomial(e.a, width, widths)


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
    s = lambda x: _spec(x, offsets, signed)
    if isinstance(e, ast.Var):
        offset, width = offsets[e.name]
        if e.name in signed and width > 1:
            return f"([{width}:{offset}]-{1 << width}*[1:{offset + width - 1}])"
        return f"[{width}:{offset}]"
    if _input_view(e, {name: bits for name, (_, bits) in offsets.items()}):
        offset, native = offsets[e.a.name]
        if isinstance(e, ast.Shr):
            bits = native - e.k
            unsigned = f"[{bits}:{offset+e.k}]"
            return (f"({unsigned}-{1 << bits}*[1:{offset+native-1}])"
                    if e.a.name in signed and native > 1 else unsigned)
        if isinstance(e, ast.BitAnd):
            return f"[{e.b.val.bit_length()}:{offset}]"
        if isinstance(e, ast.Slice):
            return f"[{e.hi-e.lo+1}:{offset+e.lo}]"
        unsigned = f"[{e.k}:{offset}]"
        return f"({unsigned}-{1 << e.k}*[1:{offset+e.k-1}])" if e.signed else unsigned
    if isinstance(e, ast.Concat):
        from .finite_views import specification
        return specification(e, offsets, signed)
    if isinstance(e, ast.Const):
        return f"({e.val})" if e.val >= 0 else f"(-{-e.val})"
    if isinstance(e, ast.Ite):
        guard = _boolean_guard(e.c, {name: bits for name, (_, bits) in offsets.items()})
        if guard is None:
            raise ValueError('conditional guard is not a supported Boolean bit')
        # Keep each branch once: f + g*(t-f) would exponentially duplicate
        # nested false branches. This changes only the proof specification.
        g = s(guard)
        return f"(({g}*{s(e.t)})+((1-{g})*{s(e.f)}))"
    if isinstance(e, ast.Add):
        return f"({s(e.a)}+{s(e.b)})"
    if isinstance(e, ast.Sub):
        return f"({s(e.a)}-{s(e.b)})"
    if isinstance(e, ast.Mul):
        return f"({s(e.a)}*{s(e.b)})"
    if isinstance(e, ast.Neg):
        return f"(-{s(e.a)})"
    if isinstance(e, ast.Pow):
        return "(" + "*".join([s(e.a)] * e.k) + ")" if e.k else "(1)"
    if isinstance(e, ast.Shl):
        return f"({s(e.a)}*{1 << e.b.val})"
    return s(e.a)


def _aig_literals(nl: Netlist, inputs: list[Word], po: Word, mask: int):
    bits = [b for w in inputs for b in w.bits]
    lit = {b: 2 * (k + 1) for k, b in enumerate(bits)}
    ands: dict[int, tuple[int, int]] = {}

    def conj(a, b):
        out = 2 * (len(bits) + len(ands) + 1)
        ands[out] = (a, b)
        return out

    # Arisca ba259cd can leave the AIG constant node as symbolic x0 when
    # a PO directly references it. Encode the same Boolean constants with
    # x & ~x, whose gate polynomial reduces identically to zero. This is an
    # exact AIG rewrite, not a special interpretation of a failed proof.
    zero = conj(2, 3) if bits and (nl.const0 is not None or nl.const1 is not None) else 0
    if nl.const0 is not None:
        lit[nl.const0] = zero
    if nl.const1 is not None:
        lit[nl.const1] = zero ^ 1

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
            write_aag(nl, nl.in_words, po, mask, work / "block.aag")
            offsets, k = {}, 0
            for w in nl.in_words:
                offsets[w.name], k = (k, w.width), k + w.width
            spec, both_signed, backend = _spec(p, offsets, signed), False, "arisca"
        left = remaining()
        if left <= 0:
            return None
        result = prove_aig(work / "block.aag", spec, both_signed, work, left, backend)
    return result["backend"] if result["status"] == "equiv" and remaining() > 0 else None
