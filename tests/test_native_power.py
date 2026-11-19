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


def test_recovered_unsigned_square_exposes_narrow_product_without_changing_signed_comparison(tmp_path):
    a, b = ast.Var('a'), ast.Var('b')
    words = [Word('a', [0, 1, 2], True), Word('b', list(range(3, 11)), True)]
    expr = ast.Cmp('>', ast.Pow(a, 2), b)
    text = ast.expr_to_verilog('top', words, {'y': (expr, 1, False)}, {'b'},
                              narrow_unsigned_squares=True)
    operations = source_cost(text, top='top')['operations']
    product, = [op for op in operations if op['operator'] == '*']
    assert product['width'] == 6 and product['signed'] is False
    path = tmp_path / 'square.v'
    aig = tmp_path / 'square.aig'
    path.write_text(text)
    _to_aig(str(path), str(aig), 'top', 10.)
    inputs = [(x, y) for x in range(8) for y in (0, 4, 49, 50, 128, 255)]
    actual = sim_words(parse_aiger(str(aig)), {'a': [x for x, _ in inputs], 'b': [y for _, y in inputs]})
    assert actual['y'] == [int(x * x > (y if y < 128 else y - 256)) for x, y in inputs]


def test_typed_emission_certificate_checks_exact_unsigned_square_bytes():
    from netx.circuit.netlist import Netlist
    from netx.verify.artifact import verify_polynomial_export

    a = Word('a', [0, 1, 2], True)
    y = Word('y', list(range(3, 9)), False)
    target = Netlist(in_words=[a], out_words=[y])
    specs = {'y': (ast.Pow(ast.Var('a'), 2), 6, False)}
    text = ast.expr_to_verilog('top', [a], specs, narrow_unsigned_squares=True)
    proof = verify_polynomial_export(target, text, specs, set(), 5.)
    assert proof['status'] == 'proved'
    assert verify_polynomial_export(target, text.replace('a * a', 'a + a'), specs, set(), 5.) is None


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
