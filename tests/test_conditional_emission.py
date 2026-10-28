import itertools
from netx.expr import ast
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.verify.cec import _to_aig,signed_env
from exp.rtl_cost import source_cost


def test_conditional_truth_uses_native_nonzero_test_and_preserves_signed_cases(tmp_path):
    words=[Word('a',[0,1,2],True),Word('b',[3,4,5],True),Word('c',[6,7,8],True)]
    a,b,c=map(ast.Var,['a','b','c'])
    expressions=[ast.Ite(ast.Sub(a,b),a,b),ast.Ite(ast.Eq(a,b),a,b),
                 ast.Ite(c,ast.Ite(ast.Cmp('<',a,b),a,b),ast.Sub(b,a))]
    environments=[dict(zip(['a','b','c'],values)) for values in itertools.product(range(8),repeat=3)]
    inputs={name:[e[name] for e in environments] for name in ('a','b','c')}
    for index,expr in enumerate(expressions):
        text=ast.expr_to_verilog('top',words,{'y':(expr,5,False)},{'a','c'})
        path=tmp_path/f'candidate{index}.v';path.write_text(text)
        aig=tmp_path/f'candidate{index}.aig';_to_aig(str(path),str(aig),'top',30)
        values=sim_words(parse_aiger(str(aig)),inputs)['y']
        assert list(values)==[ast.evaluate(expr,signed_env(e,{'a':3,'b':3,'c':3},{'a','c'}))&31 for e in environments]
    simple=ast.expr_to_verilog('top',words,{'y':(expressions[1],5,False)})
    assert source_cost(simple,top='top')['cost']==2 # one equality, one conditional
