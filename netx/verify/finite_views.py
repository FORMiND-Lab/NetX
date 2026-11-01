"""Exact integer specifications of finite views of independent input bits.

Concatenation truncates each part before packing it. Native signed inputs and
explicit signed casts have separate extension rules. These translations supply
only an untrusted specification; backend proof of the actual circuit is still
required. Computed arithmetic inside a finite view is deliberately excluded.
"""

from netx.expr import ast

MAX_BITS = 4096
MAX_NODES = 8192


def admissible(expr, widths):
    pending = [(expr, 0)]
    visited = 0
    while pending:
        node, depth = pending.pop()
        visited += 1
        if visited > MAX_NODES or depth > 128:
            return False
        if isinstance(node, ast.Var):
            if not 0 < widths.get(node.name, 0) <= MAX_BITS:
                return False
        elif isinstance(node, ast.Const):
            if abs(node.val).bit_length() > MAX_BITS:
                return False
        elif isinstance(node, ast.Slice):
            if not 0 <= node.lo <= node.hi < MAX_BITS:
                return False
            pending.append((node.a, depth + 1))
        elif isinstance(node, ast.Mod2k):
            if not 0 < node.k <= MAX_BITS:
                return False
            pending.append((node.a, depth + 1))
        elif isinstance(node, ast.Concat):
            if (
                not node.parts
                or any(not 0 < w <= MAX_BITS for _, w in node.parts)
                or sum(w for _, w in node.parts) > MAX_BITS
            ):
                return False
            pending.extend((p, depth + 1) for p, _ in node.parts)
        else:
            return False
    return True


def specification(expr, offsets, signed):
    """Arisca integer syntax for the exact unsigned value of a concatenation."""
    widths = {n: w for n, (_, w) in offsets.items()}
    if not isinstance(expr, ast.Concat) or not admissible(expr, widths):
        raise ValueError("unsupported finite input concatenation")
    visits = 0

    def plus(parts):
        return "(" + "+".join(parts) + ")" if parts else "(0)"

    def scale(value, shift):
        return "(" + value + "*" + str(1 << shift) + ")" if shift else value

    def bits(node, lo, width):
        nonlocal visits
        visits += 1
        if visits > MAX_NODES:
            raise ValueError("finite-view specification node bound")
        if width <= 0:
            return "(0)"
        if width > MAX_BITS or not 0 <= lo <= MAX_BITS:
            raise ValueError("finite-view bit bound")
        if isinstance(node, ast.Const):
            return "(" + str((node.val >> lo) & ((1 << width) - 1)) + ")"
        if isinstance(node, ast.Var):
            offset, native = offsets[node.name]
            take = max(0, min(width, native - lo))
            parts = [f"[{take}:{offset + lo}]"] if take else []
            # Native one-bit inputs follow NetX's signed_env 0/1 convention.
            if node.name in signed and native > 1 and width > take:
                mask = ((1 << width) - 1) ^ ((1 << take) - 1)
                parts.append(f"({mask}*[1:{offset + native - 1}])")
            return plus(parts)
        if isinstance(node, ast.Slice):
            take = min(width, max(0, node.hi - node.lo + 1 - lo))
            return bits(node.a, node.lo + lo, take)
        if isinstance(node, ast.Mod2k):
            take = max(0, min(width, node.k - lo))
            parts = [bits(node.a, lo, take)] if take else []
            if node.signed and width > take:
                mask = ((1 << width) - 1) ^ ((1 << take) - 1)
                parts.append("(" + str(mask) + "*" + bits(node.a, node.k - 1, 1) + ")")
            return plus(parts)
        if isinstance(node, ast.Concat):
            position = 0
            parts = []
            for part, part_width in reversed(node.parts):
                start = max(position, lo)
                end = min(position + part_width, lo + width)
                if start < end:
                    parts.append(scale(bits(part, start - position, end - start), start - lo))
                position += part_width
            return plus(parts)
        raise ValueError("unsupported finite input view")

    return bits(expr, 0, sum(w for _, w in expr.parts))
