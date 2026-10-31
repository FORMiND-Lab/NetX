"""Conservative precision for exact integer evaluation of an expression DAG.

This is a compiler bound, not a circuit proof. Every intermediate must fit a
signed vector; resource limits or unsupported semantics retain the old emitter.
"""
from . import ast


def required_signed_width(expressions, widths, signed=(), *, max_nodes=2048,
                          max_depth=128, max_bits=4096):
    nodes = 0
    needed = 1
    cache = {}
    class Unbounded(Exception):
        pass

    def record(bounds):
        nonlocal needed
        lo, hi = bounds
        bits = max((~lo).bit_length() + 1 if lo < 0 else lo.bit_length() + 1,
                   (~hi).bit_length() + 1 if hi < 0 else hi.bit_length() + 1)
        if bits > max_bits:
            raise Unbounded
        needed = max(needed, bits)
        return bounds

    def visit(e, depth=0):
        nonlocal nodes
        if depth > max_depth:
            raise Unbounded
        if id(e) in cache:
            return cache[id(e)][1]
        nodes += 1
        if nodes > max_nodes:
            raise Unbounded
        if isinstance(e, ast.Var):
            w = widths.get(e.name, 0)
            if not 0 < w <= max_bits:
                raise Unbounded
            bounds = (-(1 << (w-1)), (1 << (w-1))-1) if e.name in signed and w > 1 else (0, (1 << w)-1)
        elif isinstance(e, ast.Const):
            bounds = (e.val, e.val)
        else:
            args = [visit(c, depth+1) for c in ast.children(e)]
            if isinstance(e, (ast.Add, ast.Sub, ast.Mul)):
                x, y = args
                if isinstance(e, ast.Add): bounds = (x[0]+y[0], x[1]+y[1])
                elif isinstance(e, ast.Sub): bounds = (x[0]-y[1], x[1]-y[0])
                else:
                    values = [a*b for a in x for b in y]
                    bounds = (min(values), max(values))
            elif isinstance(e, ast.Neg):
                bounds = (-args[0][1], -args[0][0])
            elif isinstance(e, ast.BitNot):
                bounds = (~args[0][1], ~args[0][0])
            elif isinstance(e, (ast.BitAnd, ast.BitOr, ast.BitXor)):
                x, y = args
                n = max(max((~v).bit_length()+1 if v < 0 else v.bit_length()+1 for v in r) for r in args)
                bounds = (-(1 << (n-1)), (1 << (n-1))-1)
                if isinstance(e, ast.BitAnd) and (x[0] >= 0 or y[0] >= 0):
                    bounds = (0, min(r[1] for r in args if r[0] >= 0))
                elif x[0] >= 0 and y[0] >= 0:
                    bounds = (0, (1 << (n-1))-1)
            elif isinstance(e, ast.Pow):
                x = args[0]
                if not 0 <= e.k <= 64 or max(abs(v).bit_length() for v in x)*e.k > max_bits:
                    raise Unbounded
                values = [v**e.k for v in x]
                lo = 0 if e.k and e.k%2 == 0 and x[0] <= 0 <= x[1] else min(values)
                bounds = (lo, max(values))
            elif isinstance(e, ast.Shl):
                x, y = args
                if y[0] < 0 or y[1] > max_bits or max(abs(v).bit_length() for v in x)+y[1] > max_bits:
                    raise Unbounded
                values = [a << b for a in x for b in y]
                bounds = (min(values), max(values))
            elif isinstance(e, ast.Shr):
                if e.k < 0: raise Unbounded
                bounds = (args[0][0] >> e.k, args[0][1] >> e.k)
            elif isinstance(e, (ast.Cmp, ast.Eq, ast.Ne)):
                bounds = (0, 1)
            elif isinstance(e, ast.Ite):
                bounds = (min(args[1][0], args[2][0]), max(args[1][1], args[2][1]))
            elif isinstance(e, ast.Mod2k):
                if not 0 < e.k < max_bits: raise Unbounded
                bounds = (-(1 << (e.k-1)), (1 << (e.k-1))-1) if e.signed else (0, (1 << e.k)-1)
            elif isinstance(e, ast.Slice):
                if not 0 <= e.lo <= e.hi < max_bits: raise Unbounded
                bounds = (0, (1 << (e.hi-e.lo+1))-1)
            elif isinstance(e, ast.Concat):
                bits = sum(w for _, w in e.parts)
                if not 0 < bits < max_bits or any(w < 1 for _, w in e.parts): raise Unbounded
                bounds = (0, (1 << bits)-1)
            else:
                raise Unbounded
        # Keep the node alive when expressions is a generator: object ids
        # must not be recycled while an earlier range is cached.
        cache[id(e)] = (e, record(bounds))
        return bounds

    try:
        for e in expressions:
            visit(e)
        return needed
    except (Unbounded, RecursionError):
        return None
