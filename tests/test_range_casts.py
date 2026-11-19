import itertools
import pytest
from netx.expr import ast
from netx.verify import sca
from netx.verify.range_casts import strip_proven_casts
from netx.verify.cec import signed_env

A=ast.Var('a');B=ast.Var('b')


@pytest.mark.parametrize('signed',[set(),{'a','b'},{'a'}])
@pytest.mark.parametrize('inner',[ast.Add(A,B),ast.Sub(A,B),ast.Mul(A,B),ast.Neg(A),ast.Pow(A,2),ast.Pow(ast.Sub(A,B),3)])
def test_cast_rewrites_exhaustively_preserve_integer_values(signed,inner):
    for k in range(1,9):
        for marked in [False,True]:
            expr=ast.Mod2k(inner,k,marked);normalized,count=strip_proven_casts(expr,{'a':3,'b':3},signed)
            for a,b in itertools.product(range(8),repeat=2):
                env=signed_env({'a':a,'b':b},{'a':3,'b':3},signed)
                assert ast.evaluate(expr,env)==ast.evaluate(normalized,env)


def test_shared_square_pair_cast_is_removable_but_one_less_bit_is_not():
    pair=ast.Add(ast.Mul(A,A),ast.Mul(B,B))
    good=ast.Mod2k(pair,23,False);bad=ast.Mod2k(pair,22,False)
    assert strip_proven_casts(good,{'a':11,'b':11})==(pair,1)
    assert strip_proven_casts(bad,{'a':11,'b':11})==(bad,0)
    assert ast.evaluate(bad,{'a':2047,'b':2047})!=ast.evaluate(pair,{'a':2047,'b':2047})
    assert sca.supports(good,24,{'a':11,'b':11})
    assert not sca.supports(bad,24,{'a':11,'b':11})


def test_signed_domain_and_explicit_one_bit_casts_are_not_interchanged():
    expr=ast.Mod2k(A,1,False)
    assert strip_proven_casts(expr,{'a':1},{'a'})==(A,1)
    negative=ast.Mod2k(A,1,True)
    assert strip_proven_casts(negative,{'a':1},{'a'})==(negative,0)
    cast=ast.Mod2k(A,4,False)
    assert strip_proven_casts(cast,{'a':3})==(A,1)
    assert strip_proven_casts(cast,{'a':3},{'a'})==(cast,0)


def test_nested_wrap_and_unknown_input_ranges_remain_explicit():
    inner=ast.Mod2k(ast.Add(A,B),3,False);outer=ast.Mod2k(inner,8,False)
    assert strip_proven_casts(outer,{'a':3,'b':3})==(inner,1)
    assert strip_proven_casts(ast.Mod2k(A,8,False),{})==(ast.Mod2k(A,8,False),0)


def test_constant_low_masks_admit_only_the_preserved_arithmetic_bits():
    widths={'a':4,'b':4}
    signed={'a','b'}
    arithmetic=ast.Add(ast.Mul(A,B),ast.Const(-7))
    mask=ast.Const(31)
    for expr in (ast.BitAnd(arithmetic,mask),ast.BitAnd(mask,arithmetic)):
        normalized,_=strip_proven_casts(expr,widths,signed)
        assert normalized==ast.Mod2k(arithmetic,5,False)
        assert sca.supports(expr,5,widths,signed)
        assert not sca.supports(expr,6,widths,signed)
        for a,b in itertools.product(range(16),repeat=2):
            env=signed_env({'a':a,'b':b},widths,signed)
            assert ast.evaluate(expr,env)==ast.evaluate(normalized,env)
    sparse=ast.BitAnd(arithmetic,ast.Const(23))
    assert strip_proven_casts(sparse,widths,signed)==(sparse,0)
    assert not sca.supports(sparse,5,widths,signed)


def test_caps_discard_partial_rewrites_and_large_powers_fail_closed():
    expr=ast.Add(ast.Mod2k(A,8,False),ast.Mod2k(B,8,False))
    assert strip_proven_casts(expr,{'a':3,'b':3},max_nodes=3)==(expr,0)
    assert strip_proven_casts(expr,{'a':3,'b':3},max_depth=1)==(expr,0)
    huge=ast.Mod2k(ast.Pow(A,100000000),8,False)
    assert strip_proven_casts(huge,{'a':3})==(huge,0)
    deep=A
    for _ in range(200):deep=ast.Add(deep,A)
    assert strip_proven_casts(deep,{'a':3})==(deep,0)


def test_exact_rewrite_is_not_an_arithmetic_proof(monkeypatch,tmp_path):
    from netx.circuit.verilog import parse_verilog_netlist
    nl=parse_verilog_netlist("module top(a,b,y);input [2:0] a,b;output [3:0] y;assign y=a;endmodule")
    expr=ast.Mod2k(ast.Add(A,B),4,False);calls=[]
    def unknown(*args,**kwargs):
        calls.append(args[1]);return {'status':'unknown','backend':'arisca'}
    monkeypatch.setattr(sca,'prove_aig',unknown)
    assert sca.prove(nl,nl.out_words[0],expr,set(),1,str(tmp_path)) is None
    assert len(calls)==1  # normalization still has to ask the bounded backend
    assert sca.split_polynomial(expr,8,{'a':3,'b':3}) is None
