"""Bounded directed interpolation of floor(quadratic / 2**shift).

Every return value is a sampled hypothesis, never a proof. Output wraps modulo
2**output_width. Small centered coefficients are a search bias, not a bound on
possible target behavior. Validation observes omitted input words too.
"""
import itertools
from netx.expr import ast
from netx.expr.simplify import simplify


def fit(oracle,widths,output_width,names,validation,*,signed=(),max_shift=16,coefficient_bound=64,max_probes=32768):
    if not 2<=output_width<=4096:raise ValueError('output width must be 2..4096')
    if not 0<=max_shift<=32 or not 1<=coefficient_bound<=65536 or not 1<=max_probes<=32768:raise ValueError('invalid search bounds')
    if not 1<=len(names)<=32 or len(set(names))!=len(names) or any(n not in widths for n in names):raise ValueError('expected 1..32 distinct known words')
    if set(signed)-set(names):raise ValueError('signed views must be selected words')
    if not 1<=len(validation)<=1024:raise ValueError('expected 1..1024 validation vectors')
    if any(not isinstance(w,int) or not 1<=w<=4096 for w in widths.values()):raise ValueError('invalid input width')
    if any(any(n not in e or not isinstance(e[n],int) or not 0<=e[n]<(1<<widths[n]) for n in names) for e in validation):raise ValueError('invalid validation input word')
    signed=set(signed);mod=1<<output_width
    center=lambda v,m:(v+m//2)%m-m//2
    shifts=[s for s in range(min(max_shift,output_width-2)+1) if all(widths[n]>=s+2+(n in signed) for n in names)]
    pairs=list(itertools.combinations(names,2));vectors=[{}];indices=[]
    # All finite differences use a multiple of the hypothesized divisor, so
    # the unknown constant's low remainder cancels exactly in the probe grid.
    for s in shifts:
        t=1<<s;idx={}
        for n in names:
            idx[n]=(len(vectors),len(vectors)+1);vectors.extend([{n:t},{n:2*t}])
        for a,b in pairs:idx[(a,b)]=len(vectors);vectors.append({a:t,b:t})
        indices.append(idx)
    probes=len(vectors)+len(validation)
    if probes>max_probes:raise ValueError('probe budget exceeded before oracle invocation')
    observed=list(oracle(vectors+validation))
    if len(observed)!=probes:raise ValueError('oracle length mismatch')
    if any(not isinstance(x,int) or not 0<=x<mod for x in observed):raise ValueError('oracle returned invalid output word')
    base=observed[0];checks=observed[len(vectors):];candidates=[]
    for s,idx in zip(shifts,indices):
        t=1<<s;linear={};quadratic={};rejected=False
        for n in names:
            i,j=idx[n];d1=(observed[i]-base)%mod;d2=(observed[j]-base)%mod;second=(d2-2*d1)%mod
            if second%(2*t):rejected=True;break
            q=center(second//(2*t),mod//(2*t));l=center(d1-q*t,mod)
            if abs(q)>coefficient_bound or abs(l)>coefficient_bound:rejected=True;break
            linear[n]=l;quadratic[(n,n)]=q
        if rejected:continue
        for a,b in pairs:
            delta=(observed[idx[(a,b)]]-observed[idx[a][0]]-observed[idx[b][0]]+base)%mod
            if delta%t:rejected=True;break
            q=center(delta//t,mod//t)
            if abs(q)>coefficient_bound:rejected=True;break
            quadratic[(a,b)]=q
        if rejected:continue
        constant=center(base,mod)*t;lo,hi=0,t-1
        for env,y in zip(validation,checks):
            values={n:env.get(n,0) for n in names}
            for n in signed:
                if values[n]&(1<<(widths[n]-1)):values[n]-=1<<widths[n]
            p=constant+sum(c*values[n] for n,c in linear.items())+sum(c*values[a]*values[b] for (a,b),c in quadratic.items())
            quotient,remainder=divmod(p,t);q=quotient%mod
            if y==q:hi=min(hi,t-1-remainder)
            elif y==(q+1)%mod:lo=max(lo,t-remainder)
            else:rejected=True;break
            if lo>hi:rejected=True;break
        if rejected:continue
        refs={n:ast.Mod2k(ast.Var(n),widths[n],n in signed) for n in names}
        terms=[]
        for n,c in linear.items():
            if c:terms.append(ast.Mul(ast.Const(c),refs[n]))
        for (a,b),c in quadratic.items():
            if c:terms.append(ast.Mul(ast.Const(c),ast.Mul(refs[a],refs[b])))
        if constant+lo:terms.append(ast.Const(constant+lo))
        def balanced(ts):
            if not ts:return ast.Const(0)
            if len(ts)==1:return ts[0]
            m=len(ts)//2;return ast.Add(balanced(ts[:m]),balanced(ts[m:]))
        e=simplify(balanced(terms));e=ast.Shr(e,s) if s else e
        # Independent expression evaluator also checks the serialized candidate
        # construction, including signed interpretation and floor semantics.
        if any(ast.evaluate(e,env)%mod!=y for env,y in zip(validation,checks)):raise AssertionError('candidate reconstruction disagrees with fitted arithmetic')
        candidates.append({'expr':ast.to_string(e),'cost':ast.cost(e),'shift':s,'linear':{n:c for n,c in linear.items() if c},
                           'quadratic':[{'a':a,'b':b,'coefficient':c} for (a,b),c in quadratic.items() if c],
                           'constant':constant+lo,'constant_remainder_interval':[lo,hi],'samples_checked':len(validation)})
    candidates.sort(key=lambda r:(r['cost'],r['shift'],r['expr']))
    matches=len(candidates)
    candidates=candidates[:8]
    return {'status':'candidate' if candidates else 'unknown','candidates':candidates,'probes':probes,'shifts_considered':shifts,'matching_hypotheses':matches,'returned_candidate_limit':8,
            'coefficient_bound':coefficient_bound,'scope':'sampled shifted quadratic hypotheses, not equivalence or optimality proofs'}


def full_input_shifted_hypothesis(netlist):
    """Find a genuine positive shift of a small full-input polynomial."""
    from random import Random

    from netx.api.exprparse import parse_expr
    from netx.circuit.sim import sim_words

    widths = {word.name: word.width for word in netlist.in_words}
    if not 2 <= len(widths) <= 4 or any(not 16 <= width <= 64 for width in widths.values()):
        return None
    if len(netlist.out_words) != 1 or len(netlist.gates) > 16000:
        return None
    output = netlist.out_words[0]
    if not 24 <= output.width <= 128:
        return None
    names = list(widths)
    rng = Random(71)
    validation = [{name: rng.getrandbits(width) for name, width in widths.items()} for _ in range(128)]
    validation.extend({name: rng.getrandbits(8) for name in names} for _ in range(128))

    def oracle(rows):
        return sim_words(netlist, {name: [row.get(name, 0) for row in rows] for name in names})[output.name]

    for count in range(len(names) + 1):
        for signed in itertools.combinations(names, count):
            result = fit(oracle, widths, output.width, names, validation, signed=signed,
                         max_shift=16, coefficient_bound=128)
            if result['candidates']:
                candidate = result['candidates'][0]
                if candidate['shift'] == 0:
                    return None
                return parse_expr(candidate['expr'], widths)
    return None
