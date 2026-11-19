"""Exact sparse word-level polynomial interpolation (NetX PoC `derive` op).

Deterministically recovers Y = P(X1..Xn) with integer coefficients:
  1. probe per-word degrees on small-domain samples (finite differences);
  2. build the monomial basis {prod Xi^ei | ei <= di, total degree <= cap};
  3. solve the coefficient system exactly over Q on small-domain samples
     (centered mod-2^l lift so negative-coefficient functions stay exact);
  4. integer-check, then confirm on full-domain random samples mod 2^l.

Small domains keep magnitudes below 2^(l-1) so truncation never wraps during
fitting; the caller's CEC provides soundness on the full domain.
"""

from __future__ import annotations

import itertools
from collections import Counter
import random

from ..expr.ast import Add, Const, Expr, Mod2k, Mul, Pow, Shr, Slice, Sub, Var, evaluate, substitute
from .lcf import _solve_exact


def _centered(t: int, mod: int | None) -> int:
    if mod is None:
        return t
    t %= mod
    return t - mod if t >= mod // 2 else t


def _mono_expr(mono: dict[str, int]) -> Expr:
    e: Expr | None = None
    for n, p in sorted(mono.items()):
        f: Expr = Var(n) if p == 1 else Pow(Var(n), p)
        e = f if e is None else Mul(e, f)
    return e if e is not None else Const(1)


def _mono_val(mono: dict[str, int], env: dict[str, int]) -> int:
    v = 1
    for n, p in mono.items():
        v *= env[n] ** p
    return v


def _sum_terms(terms):
    """Balanced integer sum: keep large hypotheses serializable by the DSL."""
    if not terms:return Const(0)
    if len(terms)==1:return terms[0]
    split=len(terms)//2
    return Add(_sum_terms(terms[:split]),_sum_terms(terms[split:]))


def _linear_bit_refinement(fun,names,widths,mod,signed_views,basis,coeffs,expr,max_terms,max_probes=4096):
    """Propose bit-affine corrections to an otherwise word-linear fit.

    Boundary probes do not prove affinity. The caller must confirm samples,
    and complete circuit proof is still required for admission.
    """
    if any(sum(m.values())>1 for m in basis):return None
    if sum(widths[n] for n in names)>max_probes:return None
    zero=dict.fromkeys(names,0);envs=[zero];probes=[]
    for n in names:
        for bit in range(widths[n]):
            envs.append(dict(zero,**{n:1<<bit}));probes.append((n,bit))
    values=fun(envs)
    def viewed(raw):
        return {n:raw[n]-(1<<widths[n]) if n in signed_views and widths[n]>1 and raw[n]>>(widths[n]-1) else raw[n] for n in names}
    offset=_centered(values[0]-evaluate(expr,viewed(zero)),mod);corrections={}
    for raw,(n,bit),value in zip(envs[1:],probes,values[1:]):
        delta=_centered(value-evaluate(expr,viewed(raw))-offset,mod)
        if delta:corrections.setdefault(n,[]).append((bit,delta))
    coefficients={next(iter(m)):c for c,m in zip(coeffs,basis) if m}
    replacements={};terms=[]
    for n,changes in corrections.items():
        c=coefficients.get(n,0);native=widths[n]
        if len(changes)==1 and native>1 and changes[0][0]==native-1:
            is_signed=n in signed_views
            expected=c*(1<<native)*(1 if is_signed else -1)
            if changes[0][1]==_centered(expected,mod):
                replacements[n]=Mod2k(Var(n),native,not is_signed)
                continue
        terms.extend(Mul(Const(delta),Slice(Var(n),bit,bit)) for bit,delta in changes)
    if len(basis)+len(terms)+(offset!=0)>max_terms:return None
    result=substitute(expr,replacements)
    if offset:terms.append(Const(offset))
    return _sum_terms([result,*terms]) if corrections or offset else None


def _pair_carry_refinement(fun, names, widths, mod, expr, max_terms,
                           max_probes=32768):
    """Propose normalized pair-carry corrections using directed differences.

    For h_k(a,b) = ((a+b)>>k) - (a>>k) - (b>>k), probing
    (a,b)=(2**k-1,1) activates precisely h_1 through h_k. Subtracting
    the isolated-input outputs removes arbitrary one-word bit weights;
    successive differences then recover the carry coefficients. These
    probes only select a hypothesis; full-domain confirmation and CEC
    remain mandatory. Both words are explicitly read as raw unsigned bits.
    """
    def term_count(e):
        return term_count(e.a)+term_count(e.b) if isinstance(e,Add) else 1
    remaining=max_terms-term_count(expr)
    if remaining<=0:return None
    pairs=[];count=0
    for a,b in itertools.combinations(names,2):
        if widths[a]<widths[b]:a,b=b,a
        count+=widths[a]
        if count>max_probes:return None
        pairs.append((a,b))
    if not pairs:return None
    zero=dict.fromkeys(names,0)
    isolated={(b,1) for _,b in pairs}
    isolated.update((a,(1<<k)-1) for a,b in pairs for k in range(1,widths[a]+1))
    isolated=sorted(isolated)
    def batch(rows):
        values=[]
        for i in range(0,len(rows),2048):values.extend(fun(rows[i:i+2048]))
        return values
    single_values=batch([zero,*[dict(zero,**{n:v}) for n,v in isolated]])
    offset=single_values[0];single=dict(zip(isolated,single_values[1:]))
    keys=[(a,b,k) for a,b in pairs for k in range(1,widths[a]+1)]
    values=batch([dict(zero,**{a:(1<<k)-1,b:1}) for a,b,k in keys])
    terms=[];previous={}
    for (a,b,k),value in zip(keys,values):
        delta=_centered(value-single[a,(1<<k)-1]-single[b,1]+offset,mod)
        coefficient=_centered(delta-previous.get((a,b),0),mod)
        previous[a,b]=delta
        if not coefficient:continue
        if len(terms)>=remaining:return None
        av=Mod2k(Var(a),widths[a],False);bv=Mod2k(Var(b),widths[b],False)
        carry=Sub(Sub(Shr(Add(av,bv),k),Shr(av,k)),Shr(bv,k))
        terms.append(Mul(Const(coefficient),carry))
    return _sum_terms([expr,*terms]) if terms else None


def _bounded_basis(degs: dict[str, int], degree: int, max_terms: int):
    """Monomials up to a total degree, or None BEFORE exceeding the cap.

    Enumerate by total degree, avoiding the Cartesian product of per-variable
    degrees (exponential even when the requested family is linear).
    """
    if max_terms < 1:return None
    active=[name for name,power in degs.items() if power>0]
    basis=[{}]
    for total in range(1,min(degree,sum(degs.values()))+1):
        for factors in itertools.combinations_with_replacement(active,total):
            monomial=dict(Counter(factors))
            if any(power>degs[name] for name,power in monomial.items()):continue
            if len(basis)>=max_terms:return None
            basis.append(monomial)
    return basis


def _sparse_quadratic_basis(fun,names,widths,degs,small,mod,max_terms,max_pairs=4096):
    """Propose sparse cross terms from bounded mixed finite differences.

    This is hypothesis selection, not a proof that higher interactions vanish.
    Every fitted candidate still needs random confirmation and external CEC.
    """
    active=[n for n in names if degs[n]>0]
    if any(degs[n]>2 for n in active) or len(active)*(len(active)-1)//2>max_pairs:return None
    basis=_bounded_basis(degs,1,max_terms)
    if basis is None:return None
    basis += [{n:2} for n in active if degs[n]>=2]
    if len(basis)>max_terms:return None
    pairs=list(itertools.combinations(active,2));selected=set()
    # Two contexts also expose some nonquadratic/nonpolynomial false fits;
    # no complete-domain equivalence is inferred from these probes.
    for context in ({n:0 for n in names},{n:small(n) for n in names}):
        envs=[context]
        for n in active:envs.append(dict(context,**{n:(context[n]+1)%(1<<widths[n])}))
        for a,b in pairs:
            envs.append(dict(context,**{a:(context[a]+1)%(1<<widths[a]),b:(context[b]+1)%(1<<widths[b])}))
        values=fun(envs);singles=dict(zip(active,values[1:1+len(active)]))
        for (a,b),value in zip(pairs,values[1+len(active):]):
            delta=value-singles[a]-singles[b]+values[0]
            if (delta%mod if mod is not None else delta)!=0:selected.add((a,b))
            if len(basis)+len(selected)>max_terms:return None
    basis += [{a:1,b:1} for a,b in pairs if (a,b) in selected]
    return basis


def modular_quadratic(fun, names, widths, modulus, rng):
    """Propose a degree-two multilinear expression over unsigned input bits.

    Mixed differences at 0/1 recover coefficients directly modulo the
    output width. Full-width probes reject many other functions with the
    same small-domain values. A circuit checker must still prove the result.
    """
    if not 1 <= len(names) <= 16:
        return None
    zero = dict.fromkeys(names, 0)
    pairs = list(itertools.combinations(names, 2))
    singles = [dict(zero, **{name: 1}) for name in names]
    mixed = [dict(zero, **{a: 1, b: 1}) for a, b in pairs]
    offset, *values = fun([zero, *singles, *mixed])
    first = dict(zip(names, values[:len(names)]))
    terms = [Const(_centered(offset, modulus))]
    coefficients = [((name,), value - offset) for name, value in first.items()]
    coefficients.extend(((a, b), value - first[a] - first[b] + offset)
                        for (a, b), value in zip(pairs, values[len(names):]))
    for factors, value in coefficients:
        coefficient = _centered(value, modulus)
        if coefficient:
            mono = _mono_expr(dict.fromkeys(factors, 1))
            terms.append(mono if coefficient == 1 else Mul(Const(coefficient), mono))
    expr = _sum_terms(terms)
    patterns = [{name: rng.getrandbits(widths[name]) for name in names} for _ in range(64)]
    if any((evaluate(expr, pattern) - value) % modulus
           for pattern, value in zip(patterns, fun(patterns))):
        return None
    return expr

def word_interpolate(fun, names: list[str], widths: dict[str, int],
                     mod: int | None, rng: random.Random,
                     signed_views: set[str] | None = None,
                     max_deg: int = 3, total_deg: int = 4,
                     max_terms: int = 140) -> Expr | None:
    """fun(envs: list[dict]) -> list[int] raw PO values (mod 2^l).

    Returned expression evaluates over the *viewed* (signed-adjusted) values;
    envs passed to `fun` always contain raw unsigned word values.

    Sampling uses small-magnitude values so truncated outputs do not wrap
    during fitting; several sample bounds are tried since the safe bound
    depends on the (unknown) coefficient magnitudes.
    """
    for bound_bits in (4, 3, 6):
        e = _interpolate_at(fun, names, widths, mod, rng, signed_views or set(),
                            max_deg, total_deg, max_terms, bound_bits)
        if e is not None:
            return e
    return None


def _interpolate_at(fun, names, widths, mod, rng, signed_views,
                    max_deg, total_deg, max_terms, bound_bits) -> Expr | None:
    def small(nm: str) -> int:
        # small-magnitude raw value; for signed views also small negatives
        w = widths[nm]
        bound = min(w, bound_bits)
        v = rng.getrandbits(bound)
        if nm in signed_views and w > 1 and rng.random() < 0.5:
            return (-v) % (1 << w)     # small negative in raw form
        return v

    def view(nm: str, raw: int) -> int:
        w = widths[nm]
        if nm in signed_views and w > 1 and raw >> (w - 1):
            return raw - (1 << w)
        return raw

    # ---- 1. degree probing -------------------------------------------------
    degs: dict[str, int] = {}
    for nm in names:
        # evaluate along nm at max_deg+2 points, twice with different contexts
        deg = 0
        for _trial in range(2):
            ctx = {k: small(k) for k in names}
            # never probe outside the word's raw domain
            pts = list(range(min(max_deg + 2, 1 << widths[nm])))
            envs = []
            for t in pts:
                e = dict(ctx)
                e[nm] = t
                envs.append(e)
            ys = [_centered(v, mod) for v in fun(envs)]
            # finite differences
            d, cur = 0, ys
            while len(cur) > 1 and any(x != cur[0] for x in cur):
                cur = [b - a for a, b in zip(cur, cur[1:])]
                d += 1
            if d > max_deg:
                return None            # not polynomial in this word (e.g. shift)
            deg = max(deg, d)
        degs[nm] = deg
    # Fit lower-degree families first. A large quadratic/cubic basis must
    # not prevent discovery of an affordable linear expression.
    def fit(basis):
        # ---- 3. exact solve on small domain -------------------------------------
        n_samp = len(basis) + max(8, len(basis) // 2)
        envs_raw = [{nm: small(nm) for nm in names} for _ in range(n_samp)]
        ys = [_centered(v, mod) for v in fun(envs_raw)]
        envs_v = [{nm: view(nm, e[nm]) for nm in names} for e in envs_raw]
        A = [[_mono_val(m, ev) for m in basis] for ev in envs_v]
        x = _solve_exact(A, ys)
        if x is None or any(v.denominator != 1 for v in x):
            return None
        coeffs = [int(v) for v in x]

        terms=[]
        for c, m in zip(coeffs, basis):
            if c == 0:
                continue
            me = _mono_expr(m)
            if not m:
                part: Expr = Const(c)
            elif c == 1:
                part = me
            else:
                part = Mul(Const(c), me)
            terms.append(part)
        e=_sum_terms(terms)

        # ---- 4. full-domain confirmation ----------------------------------------
        envs_raw = [{nm: rng.getrandbits(widths[nm]) for nm in names}
                    for _ in range(64)]
        ys = fun(envs_raw)
        def confirmed(candidate):
            for er,y in zip(envs_raw,ys):
                ev={nm:view(nm,er[nm]) for nm in names};delta=evaluate(candidate,ev)-y
                if (delta%mod if mod is not None else delta)!=0:return False
            return True
        if confirmed(e):return e
        refined=_linear_bit_refinement(fun,names,widths,mod,signed_views,basis,coeffs,e,max_terms)
        if refined is not None and confirmed(refined):return refined
        if any(sum(m.values())>1 for m in basis):return None
        carried=_pair_carry_refinement(fun,names,widths,mod,refined if refined is not None else e,max_terms)
        return carried if carried is not None and confirmed(carried) else None

    maximum=min(total_deg,sum(degs.values()))
    for degree in range(1,maximum+1) if maximum>0 else (0,):
        basis=_bounded_basis(degs,degree,max_terms)
        if basis is None:
            if degree==2:
                sparse=_sparse_quadratic_basis(fun,names,widths,degs,small,mod,max_terms)
                if sparse is not None:
                    candidate=fit(sparse)
                    if candidate is not None:return candidate
            break  # Higher dense families are at least as large.
        candidate=fit(basis)
        if candidate is not None:return candidate
    return None
