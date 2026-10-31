import itertools
import re
import pytest
from netx.expr import ast
from netx.verify import sca
from netx.verify.cec import signed_env


def numeric_spec(spec, raw, widths):
    packed=0;offset=0
    for name,width in widths.items():
        packed|=raw[name]<<offset;offset+=width
    text=re.sub(r'\[(\d+):(\d+)\]',lambda m:str((packed>>int(m[2]))&((1<<int(m[1]))-1)),spec)
    assert re.fullmatch(r'[0-9()+*\-]+',text)
    return eval(text,{'__builtins__':{}},{})


GUARDS=[ast.Var('c'),ast.Slice(ast.Var('x'),1,1),ast.Mod2k(ast.Var('x'),1,False),
        ast.BitAnd(ast.Var('x'),ast.Const(1)),ast.Eq(ast.Var('c'),ast.Const(0)),
        ast.Ne(ast.Const(1),ast.Var('c')),ast.Const(-7),ast.Const(0)]


@pytest.mark.parametrize('guard',GUARDS)
@pytest.mark.parametrize('signed',[set(),{'a','x'}])
def test_boolean_proof_spec_exhaustively_matches_original_conditional(guard,signed):
    widths={'a':3,'b':3,'c':1,'x':2};offsets={};offset=0
    for name,width in widths.items():offsets[name]=(offset,width);offset+=width
    expr=ast.Ite(guard,ast.Mul(ast.Var('a'),ast.Var('b')),ast.Sub(ast.Var('a'),ast.Const(3)))
    split=sca.split_polynomial(expr,8,widths);assert split is not None
    polynomial,mask=split;spec=sca._spec(polynomial,offsets,signed)
    for values in itertools.product(*(range(1<<w) for w in widths.values())):
        raw=dict(zip(widths,values));expected=ast.evaluate(expr,signed_env(raw,widths,signed))&255
        assert ((numeric_spec(spec,raw,widths)^mask)&255)==expected


@pytest.mark.parametrize('guard',[
    ast.Var('x'),ast.Mod2k(ast.Var('x'),1,True),
    ast.Eq(ast.Mod2k(ast.Var('x'),1,True),ast.Const(1)),
    ast.Eq(ast.Var('c'),ast.Const(2)),ast.Cmp('<',ast.Var('x'),ast.Const(2)),
    ast.BitNot(ast.Var('c')),
])
def test_non_boolean_or_unsupported_predicates_are_not_polynomialized(guard):
    expr=ast.Ite(guard,ast.Var('a'),ast.Var('b'))
    assert sca.split_polynomial(expr,8,{'a':8,'b':8,'c':1,'x':4}) is None


def test_narrow_branch_truncation_is_not_dropped():
    truncated=ast.Mod2k(ast.Add(ast.Var('a'),ast.Var('b')),4,False)
    expr=ast.Ite(ast.Var('c'),truncated,ast.Var('a'))
    assert sca.split_polynomial(expr,8,{'a':8,'b':8,'c':1}) is None


def test_many_controls_need_no_exhaustive_assignment_expansion():
    widths={'a':16,'b':16,**{f'c{i}':1 for i in range(6)}}
    expr=ast.Const(0)
    for i in range(6):expr=ast.Add(expr,ast.Ite(ast.Var(f'c{i}'),ast.Const(0),ast.Mul(ast.Var('a'),ast.Var('b'))))
    split=sca.split_polynomial(expr,32,widths);assert split is not None
    assert sum(widths[n] for n in ast.variables(expr) if n.startswith('c'))>4
    assert ast.to_string(expr).count('?')==6


def test_nested_false_branches_have_linear_spec_size():
    widths={'a':16,'b':16,'c':1};offsets={'a':(0,16),'b':(16,16),'c':(32,1)}
    def spec(depth):
        expr=ast.Var('b')
        for i in range(depth):expr=ast.Ite(ast.Var('c'),ast.Var('a'),expr)
        assert sca._polynomial(expr,16,widths)
        return sca._spec(expr,offsets,set())
    assert len(spec(32))<3*len(spec(16))<10000
