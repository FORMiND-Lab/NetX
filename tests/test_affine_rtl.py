"""Actual RTL certificates: exact semantics, counterexamples and fail-closed scope."""
import pytest
from netx.expr import ast
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.verify.affine_rtl import prove,_RTL,Unsupported
from netx.verify.cec import _to_aig,signed_env


def check(text,widths,expr,width=8,**kw):return prove(text,'top','y',width,widths,expr,**kw)


def assert_actual_counterexample(tmp_path,text,widths,expr,proof,signed=()):
    assert proof['status']=='refuted',proof
    p=tmp_path/'actual.v';p.write_text(text);a=tmp_path/'actual.aig';_to_aig(str(p),str(a),'top',30)
    nl=parse_aiger(str(a));cex=proof['counterexample'];actual=sim_words(nl,{n:[cex[n]] for n in widths})['y'][0]
    expected=ast.evaluate(expr,signed_env(cex,widths,set(signed)))% (1<<proof['width'])
    assert actual!=expected


@pytest.mark.parametrize('signed',[False,True])
def test_actual_constant_weighted_rtl_has_exact_affine_certificate(signed):
    widths={'a':5,'b':5};words=[Word('a',list(range(5)),True),Word('b',list(range(5,10)),True)]
    expr=ast.Add(ast.Mul(ast.Const(-37),ast.Mod2k(ast.Var('a'),5,True)),ast.Mul(ast.Const(53),ast.Var('b')))
    marked={'b'} if signed else set();text=ast.expr_to_verilog('top',words,{'y':(expr,13,False)},marked)
    proof=check(text,widths,expr,13,signed_inputs=marked)
    assert proof['status']=='proved',proof
    assert proof['input_bits']==10


def test_wrong_coefficient_is_refuted_by_reproducible_actual_input(tmp_path):
    text='module top(a,y);input [3:0] a;output [7:0] y;assign y=7*a+3;endmodule'
    expr=ast.Add(ast.Mul(ast.Const(6),ast.Var('a')),ast.Const(3));widths={'a':4}
    assert_actual_counterexample(tmp_path,text,widths,expr,check(text,widths,expr))


def test_wrong_native_signedness_is_refuted(tmp_path):
    text='module top(a,y);input [3:0] a;output [7:0] y;assign y=$signed(a);endmodule';expr=ast.Var('a')
    assert_actual_counterexample(tmp_path,text,{'a':4},expr,check(text,{'a':4},expr))


def test_mixed_operand_signedness_follows_yosys_binary_cell_semantics():
    text='module top(a,b,y);input signed [3:0] a;input [3:0] b;output [7:0] y;assign y=a+b;endmodule'
    expr=ast.Add(ast.Var('a'),ast.Var('b'))
    assert check(text,{'a':4,'b':4},expr)['status']=='proved'


def test_native_slices_concatenation_and_signed_widening_are_exact():
    text='module top(a,y);input [7:0] a;output [4:0] y;assign y={a[5:2],a[7]};endmodule'
    expr=ast.Concat(((ast.Slice(ast.Var('a'),5,2),4),(ast.Slice(ast.Var('a'),7,7),1)))
    assert check(text,{'a':8},expr,5)['status']=='proved'
    text='module top(a,y);input [3:0] a;output [7:0] y;wire signed [1:0] s=a;assign y=s;endmodule'
    expr=ast.Mod2k(ast.Mod2k(ast.Var('a'),2,True),8,False)
    assert check(text,{'a':4},expr)['status']=='proved'


def test_narrow_intermediate_wrap_is_not_promoted_to_linear_identity():
    text='module top(a,b,y);input [3:0] a,b;output [7:0] y;wire [3:0] t=a+b;assign y=t;endmodule'
    expr=ast.Add(ast.Var('a'),ast.Var('b'));result=check(text,{'a':4,'b':4},expr)
    assert result['status']=='unknown' and 'truncated' in result['reason']
    assert check(text,{'a':4,'b':4},ast.Mod2k(expr,4,False))['status']=='unknown'


@pytest.mark.parametrize('text',[
 "module top(a,y);input [3:0] a;output [7:0] y;assign y=8'bxxxxxxxx;endmodule",
 'module top(a,y);input [3:0] a;output reg [7:0] y;always @(posedge a[0]) y<=a;endmodule',
 "module top(a,y);input [3:0] a;output [7:0] y;wire loop;not g(loop,loop);assign y={7'b0,loop};endmodule",
 'module top(a,y);input [3:0] a;output [6:0] y;assign y=a;endmodule',
])
def test_unsupported_state_cycles_unknown_bits_and_interface_mismatch_fail_closed(text):
    assert check(text,{'a':4},ast.Var('a'))['status']=='unknown'


def test_nonlinear_or_invalid_specification_is_unsupported():
    text='module top(a,b,y);input [3:0] a,b;output [7:0] y;assign y=a*b;endmodule'
    assert check(text,{'a':4,'b':4},ast.Mul(ast.Var('a'),ast.Var('b')))['status']=='unknown'
    assert check(text,{'a':4,'b':4},ast.Slice(ast.Var('a'),1,3))['status']=='unknown'


def test_repeated_input_bit_ids_cannot_restrict_the_proof_domain():
    with pytest.raises(Unsupported,match='aliased'):_RTL({'ports':{'a':{'bits':[2,2]}},'cells':{}},{'a':2})


@pytest.mark.parametrize('a_signed,b_signed',[(False,False),(False,True),(True,False),(True,True)])
@pytest.mark.parametrize('operation',['+','-'])
@pytest.mark.parametrize('out_width',[2,8])
def test_cell_width_and_signedness_matrix_against_exhaustive_actual_gates(tmp_path,a_signed,b_signed,operation,out_width):
    from netx.verify.cec import check_expr
    text=f"module top(a,b,y);input {'signed ' if a_signed else ''}[3:0] a;input {'signed ' if b_signed else ''}[2:0] b;output [{out_width-1}:0] y;assign y=a {operation} b;endmodule"
    marked=a_signed and b_signed
    left=ast.Mod2k(ast.Var('a'),4,marked);right=ast.Mod2k(ast.Var('b'),3,marked)
    expr=ast.Add(left,right) if operation=='+' else ast.Sub(left,right)
    result=check(text,{'a':4,'b':3},expr,out_width);assert result['status']=='proved',result
    source=tmp_path/'actual.v';source.write_text(text);aig=tmp_path/'actual.aig'
    _to_aig(str(source),str(aig),'top',30);nl=parse_aiger(str(aig));independent=check_expr(nl,nl.out_words[0],expr)
    assert independent.status=='equiv' and independent.detail=='exhaustive'


@pytest.mark.parametrize('signed',[False,True])
@pytest.mark.parametrize('out_width',[3,8])
def test_negative_native_constant_product_matches_exhaustive_actual_gates(tmp_path,signed,out_width):
    from netx.verify.cec import check_expr
    text=f"module top(a,y);input {'signed ' if signed else ''}[3:0] a;output [{out_width-1}:0] y;wire signed [3:0] k=-3;assign y=a*k;endmodule"
    expr=ast.Mul(ast.Const(-3 if signed else 13),ast.Mod2k(ast.Var('a'),4,signed))
    result=check(text,{'a':4},expr,out_width);assert result['status']=='proved',result
    source=tmp_path/'actual.v';source.write_text(text);aig=tmp_path/'actual.aig'
    _to_aig(str(source),str(aig),'top',30);nl=parse_aiger(str(aig));independent=check_expr(nl,nl.out_words[0],expr)
    assert independent.status=='equiv' and independent.detail=='exhaustive'
