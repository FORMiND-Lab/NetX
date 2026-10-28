import itertools
from netx.expr import ast
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.verify.cec import _to_aig,signed_env
from exp.rtl_cost import source_cost


def test_native_power_preserves_signed_modular_results_and_cost(tmp_path):
    a,b=ast.Var('a'),ast.Var('b');words=[Word('a',[0,1,2],True),Word('b',[3,4,5],True)]
    exponents=[0,1,2,3,5]
    for signed in (set(),{'a'}):
        specs={f'y{k}':(ast.Pow(ast.Add(a,b),k),8,False) for k in exponents}
        text=ast.expr_to_verilog('top',words,specs,signed)
        path=tmp_path/'candidate.v';path.write_text(text);aig=tmp_path/'candidate.aig'
        _to_aig(str(path),str(aig),'top',30)
        envs=[{'a':x,'b':y} for x,y in itertools.product(range(8),repeat=2)]
        values=sim_words(parse_aiger(str(aig)),{name:[e[name] for e in envs] for name in ('a','b')})
        for name,(expr,width,_s) in specs.items():
            assert list(values[name])==[ast.evaluate(expr,signed_env(e,{'a':3,'b':3},signed))&255 for e in envs]
        assert source_cost(text,top='top')['cost']==4 # shared sum plus **2, **3, **5


def test_single_cube_is_one_source_operator():
    text=ast.expr_to_verilog('top',[Word('a',[0,1,2],True)],{'y':(ast.Pow(ast.Var('a'),3),9,False)})
    assert source_cost(text,top='top')['cost']==1


def test_dynamic_power_is_left_unsupported(tmp_path):
    import pytest,subprocess
    path=tmp_path/'dynamic.v';path.write_text('module top(a,b,y);input [2:0] a,b;output [7:0] y;assign y=a**b;endmodule')
    with pytest.raises(subprocess.CalledProcessError):
        _to_aig(str(path),str(tmp_path/'dynamic.aig'),'top',30)


def test_raw_signed_power_source_uses_twos_complement_result(tmp_path):
    path=tmp_path/'signed.v';path.write_text('module top(a,y);input signed [2:0] a;output [7:0] y;assign y=a**3;endmodule')
    aig=tmp_path/'signed.aig';_to_aig(str(path),str(aig),'top',30)
    values=sim_words(parse_aiger(str(aig)),{'a':list(range(8))})['y']
    assert list(values)==[(x if x<4 else x-8)**3&255 for x in range(8)]
