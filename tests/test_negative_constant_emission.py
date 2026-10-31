"""Validate generated RTL against the original integer AST, not its rewrite."""
import itertools
import pytest
from netx.expr import ast
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.verify.cec import _to_aig, signed_env
from exp.rtl_cost import source_cost


@pytest.mark.parametrize('signed',[set(),{'a'},{'a','one'}])
def test_negative_products_preserve_modular_shift_cast_and_predicate_semantics(tmp_path,signed):
    a,one=ast.Var('a'),ast.Var('one')
    product=ast.Mul(ast.Const(-6),a)
    forms=[product,ast.Mul(a,ast.Const(-6)),ast.Shr(product,2),
           ast.Mod2k(product,3,True),ast.Mul(ast.Const(-6),ast.Mod2k(a,3,True)),
           ast.Shr(ast.Mul(ast.Const(-8),a),3),ast.Cmp('<',product,ast.Const(-12)),
           ast.Ite(ast.Cmp('<',product,ast.Const(0)),ast.Neg(product),product),
           ast.Mul(ast.Const(-1),one),ast.Mul(ast.Const(-6),ast.Const(-3)),
           ast.Shr(ast.Mul(ast.Const(-6),ast.Mul(ast.Const(-3),a)),2),
           ast.Slice(product,5,1),ast.BitXor(product,ast.Const(5)),
           ast.Shr(ast.Mul(ast.Const(-(1<<200)),a),199)]
    words=[Word('a',list(range(4)),True),Word('one',[4],True)]
    specs={f'y{i}':(expr,9,False) for i,expr in enumerate(forms)}
    text=ast.expr_to_verilog('top',words,specs,signed)
    source=tmp_path/'candidate.v';source.write_text(text);aig=tmp_path/'candidate.aig'
    _to_aig(str(source),str(aig),'top',30)
    patterns=[dict(zip(('a','one'),x)) for x in itertools.product(range(16),range(2))]
    actual=sim_words(parse_aiger(str(aig)),{n:[e[n] for e in patterns] for n in ('a','one')})
    for name,(expr,width,_) in specs.items():
        expected=[ast.evaluate(expr,signed_env(e,{'a':4,'one':1},signed))&((1<<width)-1) for e in patterns]
        assert actual[name]==expected


def test_pure_modular_negative_product_and_shared_positive_product(tmp_path):
    a=ast.Var('a');positive=ast.Mul(ast.Const(6),a);negative=ast.Mul(a,ast.Const(-6))
    words=[Word('a',list(range(4)),True)]
    specs={'positive':(positive,3,False),'negative':(negative,3,False)}
    text=ast.expr_to_verilog('top',words,specs,{'a'})
    # The shared positive multiplier is paid once; negation has its own cost.
    counts=source_cost(text,top='top')['cost_by_operator']
    assert counts['*']==1 and counts['unary-']==1
    source=tmp_path/'candidate.v';source.write_text(text);aig=tmp_path/'candidate.aig'
    _to_aig(str(source),str(aig),'top',30)
    actual=sim_words(parse_aiger(str(aig)),{'a':list(range(16))})
    for name,(expr,width,_) in specs.items():
        assert actual[name]==[ast.evaluate(expr,{'a':a-16 if a&8 else a})&7 for a in range(16)]
