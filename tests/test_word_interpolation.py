"""Scalable candidate discovery, with independent full-domain confirmation."""
import itertools
import random
from netx.regress.interp import word_interpolate,_bounded_basis
from netx.expr.ast import evaluate


def test_sixty_one_input_linear_family_is_not_lost_to_a_higher_degree_basis():
    names=[f'x{i}' for i in range(61)];widths={n:16 for n in names};mod=1<<32
    coefficients={name:(i+1)*(-1 if i%2 else 1) for i,name in enumerate(names)}
    def value(env):return (17+sum(coefficients[n]*env[n] for n in names))%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(5))
    assert expr is not None
    rng=random.Random(23)
    for _ in range(128):
        env={n:rng.getrandbits(16) for n in names}
        assert evaluate(expr,env)%mod==value(env)
    assert _bounded_basis(dict.fromkeys(names,1),1,140) is not None
    assert _bounded_basis(dict.fromkeys(names,1),4,140) is None


def test_bounded_basis_covers_the_requested_family_without_duplicate_monomials():
    degs={'a':1,'b':3,'c':2}
    expected={tuple(sorted((n,p) for n,p in zip(degs,combo) if p))
              for combo in itertools.product(*(range(p+1) for p in degs.values())) if sum(combo)<=4}
    basis=_bounded_basis(degs,4,100)
    actual=[tuple(sorted(m.items())) for m in basis]
    assert set(actual)==expected and len(actual)==len(expected)
    assert _bounded_basis(degs,4,len(expected)) is not None
    assert _bounded_basis(degs,4,len(expected)-1) is None


def test_incremental_families_still_recover_cubic_mixed_arithmetic():
    names=['a','b'];widths=dict.fromkeys(names,4);mod=1<<16
    def value(env):return (2*env['a']**3-3*env['a']*env['b']+env['b']**2-7)%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(4))
    assert expr is not None
    for a,b in itertools.product(range(16),repeat=2):
        env={'a':a,'b':b};assert evaluate(expr,env)%mod==value(env)


def test_signed_modular_linear_expression_preserves_every_small_input():
    names=['a','b','c'];widths=dict.fromkeys(names,4);mod=1<<8
    def signed(x):return x-16 if x&8 else x
    def value(env):return (3*signed(env['a'])-2*signed(env['b'])+env['c']+5)%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(9),signed_views={'a','b'})
    assert expr is not None
    for a,b,c in itertools.product(range(16),repeat=3):
        assert evaluate(expr,{'a':signed(a),'b':signed(b),'c':c})%mod==value({'a':a,'b':b,'c':c})


def test_sparse_many_input_quadratic_is_recovered_without_a_dense_basis():
    names=[f'x{i}' for i in range(20)];widths=dict.fromkeys(names,8);mod=1<<24
    def value(env):return (sum((i+1)*env[names[2*i]]*env[names[2*i+1]] for i in range(10))+3*env['x0']-7)%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(12),max_terms=50)
    assert expr is not None
    rng=random.Random(131)
    for _ in range(256):
        env={n:rng.getrandbits(8) for n in names};assert evaluate(expr,env)%mod==value(env)


def test_sparse_quadratic_signed_words_and_pure_squares_keep_their_views():
    names=[f'x{i}' for i in range(12)];widths=dict.fromkeys(names,5);mod=1<<20
    def view(raw):return raw-32 if raw&16 else raw
    def value(raw):
        e={n:view(v) for n,v in raw.items()}
        return (e['x0']**2+sum((i+2)*e[names[2*i]]*e[names[2*i+1]] for i in range(6))-e['x11']+9)%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(21),signed_views=set(names),max_terms=25)
    assert expr is not None
    rng=random.Random(341)
    for _ in range(256):
        env={n:rng.getrandbits(5) for n in names}
        assert evaluate(expr,{n:view(v) for n,v in env.items()})%mod==value(env)


def test_many_input_candidate_can_roundtrip_the_public_expression_parser():
    from netx.api.exprparse import parse_expr
    from netx.expr.ast import to_string
    names=[f'x{i}' for i in range(61)];widths=dict.fromkeys(names,16);mod=1<<32
    def value(e):return sum((i+1)*e[n] for i,n in enumerate(names))%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(5))
    from netx.expr.simplify import simplify
    parsed=parse_expr(to_string(simplify(expr)),widths)
    env={n:65535-i for i,n in enumerate(names)}
    assert evaluate(parsed,env)%mod==value(env)


def test_linear_bit_refinement_handles_mixed_views_and_nonstandard_input_weights():
    names=[f'x{i}' for i in range(12)];widths=dict.fromkeys(names,8);mod=1<<24
    def value(e):
        result=3
        for i,n in enumerate(names):
            raw=e[n];sign=raw>>7
            viewed=raw-256*sign if i%3==0 else raw+256*sign if i%3==1 else raw
            result+=(i+1)*viewed
        return (result+11*((e['x11']>>5)&1))%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(14))
    assert expr is not None
    rng=random.Random(13)
    for _ in range(256):
        env={n:rng.getrandbits(8) for n in names};assert evaluate(expr,env)%mod==value(env)


def test_one_bit_probes_never_substitute_for_full_candidate_confirmation():
    names=['a','b'];widths=dict.fromkeys(names,8);mod=1<<20
    def value(e):return e['a']+e['b']+3*(e['a']>>7)*(e['b']>>7)
    assert word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(31)) is None


def test_many_independent_native_carries_are_recovered_together():
    names=[f'x{i}' for i in range(20)];widths=dict.fromkeys(names,8);mod=1<<24
    def value(e):
        # Pair wraps, mixed native signs, and high input-bit corrections.
        result=7
        for i in range(10):
            a,b=e[names[2*i]],e[names[2*i+1]]
            result+=(i+1)*((a+b)%256)+13*(a>>7)-17*(b>>7)
        return result%mod
    expr=word_interpolate(lambda envs:[value(e) for e in envs],names,widths,mod,random.Random(42))
    assert expr is not None
    from netx.expr.simplify import simplify
    from netx.expr.ast import to_string
    from netx.api.exprparse import parse_expr
    expr=parse_expr(to_string(simplify(expr)),widths)
    rng=random.Random(51)
    for _ in range(512):
        env={n:rng.getrandbits(8) for n in names}
        assert evaluate(expr,env)%mod==value(env)


def test_carry_refinement_keeps_signed_input_views_and_unequal_widths():
    from netx.regress.interp import _pair_carry_refinement
    from netx.expr.ast import Add,Const,Mul,Var
    names=['a','b'];widths={'a':5,'b':2};mod=1<<12
    base=Add(Mul(Const(3),Var('a')),Var('b'))
    def raw_value(e):
        a,b=e['a'],e['b'];signed_a=a-32 if a&16 else a
        return (3*signed_a+b+23*(((a+b)>>5)-(a>>5)-(b>>5))-11*(((a+b)>>2)-(a>>2)-(b>>2)))%mod
    expr=_pair_carry_refinement(lambda envs:[raw_value(e) for e in envs],names,widths,mod,base,20)
    assert expr is not None
    for a,b in itertools.product(range(32),range(4)):
        assert evaluate(expr,{'a':a-32 if a&16 else a,'b':b})%mod==raw_value({'a':a,'b':b})


def test_carry_probe_cap_is_checked_before_oracle_calls():
    from netx.regress.interp import _pair_carry_refinement
    from netx.expr.ast import Const
    def forbidden(_):raise AssertionError('oversized probe family reached oracle')
    names=[f'x{i}' for i in range(100)]
    assert _pair_carry_refinement(forbidden,names,dict.fromkeys(names,64),1<<64,Const(0),140) is None
