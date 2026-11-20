"""Range-selected RTL precision must preserve actual integer/bit semantics."""
import itertools
import pytest
from netx.expr import ast
from netx.expr.ranges import required_signed_width
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.verify.cec import _to_aig, check_expr, signed_env
from exp.rtl_cost import source_cost

A=ast.Var('a');B=ast.Var('b');C=ast.Var('one')
FORMS=[ast.Add(A,B),ast.Sub(A,B),ast.Mul(A,B),ast.Neg(A),
       ast.Pow(ast.Sub(A,B),3),ast.Pow(ast.Sub(A,B),2),ast.Pow(A,0),ast.Shl(A,ast.Mod2k(B,2,False)),
       ast.Shr(ast.BitNot(A),2),ast.BitAnd(A,ast.Const(10)),
       ast.BitOr(A,ast.Neg(B)),ast.BitXor(ast.BitNot(A),B),
       ast.Mod2k(ast.Sub(A,B),3,True),ast.Slice(A,3,1),
       ast.Concat(((ast.Sub(A,B),4),(ast.BitNot(A),3))),
       ast.Ite(ast.Cmp('<',A,B),ast.Neg(A),ast.Add(B,ast.Const(7))),
       ast.Eq(A,B),ast.Ne(A,B),ast.Cmp('>',ast.Add(A,B),ast.Const(5))]


@pytest.mark.parametrize('signed',[set(),{'a'},{'b'},{'a','b'}])
def test_every_intermediate_fits_conservative_precision(signed):
    widths={'a':3,'b':2}
    for expr in FORMS:
        n=required_signed_width([expr],widths,signed)
        assert n is not None
        pending=[expr]
        while pending:
            node=pending.pop();pending.extend(ast.children(node))
            for a,b in itertools.product(range(8),range(4)):
                value=ast.evaluate(node,signed_env({'a':a,'b':b},widths,signed))
                assert -(1<<(n-1)) <= value < (1<<(n-1))


@pytest.mark.parametrize('signed',[set(),{'a'},{'b'},{'a','b','one'}])
def test_actual_emission_for_mixed_operators_and_signed_views(tmp_path,signed):
    words=[Word('a',[0,1,2],True),Word('b',[3,4],True),Word('one',[5],True)]
    forms=FORMS+[C,ast.Mod2k(C,1,True),ast.Shr(ast.Sub(C,ast.Const(1)),1)]
    outputs={f'y{i}':(expr,9,False) for i,expr in enumerate(forms)}
    text=ast.expr_to_verilog('top',words,outputs,signed)
    source=tmp_path/'actual.v';source.write_text(text);aig=tmp_path/'actual.aig'
    _to_aig(str(source),str(aig),'top',30);nl=parse_aiger(str(aig))
    from netx.circuit.sim import sim_words
    patterns=[{'a':a,'b':b,'one':c} for a,b,c in itertools.product(range(8),range(4),range(2))]
    actual=sim_words(nl,{name:[p[name] for p in patterns] for name in ['a','b','one']})
    for output in nl.out_words:
        expr=outputs[output.name][0]
        expected=[ast.evaluate(expr,signed_env(p,{'a':3,'b':2,'one':1},signed)) & 511 for p in patterns]
        assert actual[output.name]==expected


def test_comparison_intermediate_larger_than_128_bits_is_not_truncated(tmp_path):
    expr=ast.Cmp('>',ast.Mul(A,ast.Const(1<<200)),ast.Const(1<<201))
    words=[Word('a',[0,1,2,3],True)];text=ast.expr_to_verilog('top',words,{'y':(expr,1,False)})
    source=tmp_path/'large.v';source.write_text(text);aig=tmp_path/'large.aig'
    _to_aig(str(source),str(aig),'top',30);nl=parse_aiger(str(aig))
    # Enumerate the entire actual input domain against Python's unbounded
    # integers; this does not depend on a verifier's choice of proof backend.
    from netx.circuit.sim import sim_words
    values=list(range(16))
    assert sim_words(nl,{'a':values})['y']==[ast.evaluate(expr,{'a':v}) for v in values]


def test_shifted_bitwise_rtl_uses_proved_width_not_128_bit_carrier(tmp_path):
    expr=ast.Shr(ast.BitNot(A),1);words=[Word('a',list(range(8)),True)]
    text=ast.expr_to_verilog('top',words,{'y':(expr,8,False)})
    cost=source_cost(text,top='top')
    assert cost['cost_by_operator']['~']==9
    source=tmp_path/'small.v';source.write_text(text);aig=tmp_path/'small.aig'
    _to_aig(str(source),str(aig),'top',30);nl=parse_aiger(str(aig))
    assert check_expr(nl,nl.out_words[0],expr).status=='equiv'


def test_low_slice_uses_unsigned_assignment_after_full_width_shift(tmp_path):
    shifted = ast.Shr(ast.Sub(A, ast.Const(2)), 1)
    outputs = {"low": (ast.Slice(shifted, 1, 0), 5, False),
               "higher": (ast.Slice(shifted, 2, 1), 5, False)}
    words = [Word("a", list(range(4)), True)]
    text = ast.expr_to_verilog("top", words, outputs, {"a"})
    assert source_cost(text, top="top")["cost_by_operator"]["select"] == 1

    source = tmp_path / "slices.v"
    aig = tmp_path / "slices.aig"
    source.write_text(text)
    _to_aig(str(source), str(aig), "top", 30)
    from netx.circuit.sim import sim_words
    inputs = list(range(16))
    actual = sim_words(parse_aiger(str(aig)), {"a": inputs})
    for name, (expr, _, _) in outputs.items():
        assert actual[name] == [
            ast.evaluate(expr, signed_env({"a": a}, {"a": 4}, {"a"})) for a in inputs
        ]


def test_range_resource_limits_never_return_partial_precision():
    expr=ast.Add(A,ast.Mul(B,B))
    assert required_signed_width([expr],{'a':3,'b':3},max_nodes=2) is None
    assert required_signed_width([expr],{'a':3,'b':3},max_depth=1) is None
    assert required_signed_width([expr],{'a':3,'b':3},max_bits=4) is None
    assert required_signed_width([ast.Pow(A,10**9)],{'a':3}) is None
    assert required_signed_width([A],{}) is None
    assert required_signed_width([ast.Shr(A,-1)],{'a':3}) is None
    assert required_signed_width([ast.Shl(A,B)],{'a':3,'b':16}) is None


def test_generated_expression_nodes_keep_distinct_cached_ranges():
    assert required_signed_width((ast.Const(1<<i) for i in range(100)),{})==101
