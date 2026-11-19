"""Conservative integer ranges and exact normalization of finite bit views.

Only input domains and exact integer arithmetic are used. These rewrites are
proof preprocessing, never evidence that a netlist matches an expression.
No sampled values, reachable-cut assumptions or inferred coefficients enter
the range calculation. Resource exhaustion returns the original expression.
"""
from netx.expr import ast


def strip_proven_casts(expr, widths, signed=(), *, max_nodes=2048,
                       max_depth=128, max_bits=4096):
    """Return (equivalent integer AST, number of redundant casts removed).

Native one-bit inputs follow signed_env's unsigned 0/1 convention; explicit
signed one-bit casts retain their distinct -1/0 semantics. Unhandled nodes
are left intact with no inferred range. Nothing is simplified modulo a wider
consumer width: a cast is removed only when it is an integer identity.
"""
    nodes=removed=0
    class Limit(Exception):pass
    def bounded(bounds):
        return bounds if max(abs(x).bit_length() for x in bounds)<=max_bits else None
    def visit(e,depth=0):
        nonlocal nodes,removed
        nodes+=1
        if nodes>max_nodes or depth>max_depth:raise Limit
        if isinstance(e,ast.Var):
            w=widths.get(e.name,0)
            if not 0<w<=max_bits:return e,None
            return e,(-(1<<(w-1)),(1<<(w-1))-1) if e.name in signed and w>1 else (0,(1<<w)-1)
        if isinstance(e,ast.Const):return e,bounded((e.val,e.val))
        if isinstance(e,ast.BitAnd):
            a,mask=(e.b,e.a) if isinstance(e.a,ast.Const) else (e.a,e.b)
            if isinstance(mask,ast.Const) and 0<mask.val.bit_length()<=max_bits:
                bits=mask.val.bit_length()
                if mask.val==(1<<bits)-1:
                    # A contiguous low mask is the unsigned truncation of
                    # the same integer, including for negative operands.
                    return visit(ast.Mod2k(a,bits,False),depth+1)
        if isinstance(e,(ast.Add,ast.Sub,ast.Mul)):
            a,x=visit(e.a,depth+1);b,y=visit(e.b,depth+1);node=type(e)(a,b)
            if x is None or y is None:return node,None
            if isinstance(e,ast.Add):bounds=(x[0]+y[0],x[1]+y[1])
            elif isinstance(e,ast.Sub):bounds=(x[0]-y[1],x[1]-y[0])
            else:
                products=[a*b for a in x for b in y];bounds=(min(products),max(products))
            return node,bounded(bounds)
        if isinstance(e,ast.Neg):
            a,r=visit(e.a,depth+1)
            return ast.Neg(a),(-r[1],-r[0]) if r is not None else None
        if isinstance(e,ast.Pow):
            a,r=visit(e.a,depth+1);node=ast.Pow(a,e.k)
            if not 0<=e.k<=64 or r is None:return node,None
            if e.k==0:return node,(1,1)
            if max(abs(x).bit_length() for x in r)*e.k>max_bits:return node,None
            ends=[r[0]**e.k,r[1]**e.k]
            lo=0 if e.k%2==0 and r[0]<=0<=r[1] else min(ends)
            return node,(lo,max(ends))
        if isinstance(e,ast.Mod2k) and 0<e.k<=max_bits:
            a,r=visit(e.a,depth+1)
            lo,hi=(-(1<<(e.k-1)),(1<<(e.k-1))-1) if e.signed else (0,(1<<e.k)-1)
            if r is not None and lo<=r[0]<=r[1]<=hi:
                removed+=1;return a,r
            return ast.Mod2k(a,e.k,e.signed),(lo,hi)
        return e,None
    try:
        result,_=visit(expr)
        return result,removed
    except (Limit,RecursionError):
        return expr,0
