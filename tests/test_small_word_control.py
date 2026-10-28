import itertools
from netx.circuit.verilog import parse_verilog_netlist
from netx.flow.netxflow import NetxFlow
from netx.expr.ast import evaluate
from netx.verify.cec import signed_env


def fixture():
    body=['module top(a,b,c,y);input [4:0] a,b;input [1:0] c;output [4:0] y;',
          'wire n0,n1,t0,t1,t2;not n(n0,c[0]);not m(n1,c[1]);and p(t0,n0,n1);and q(t1,c[0],n1);and r(t2,n0,c[1]);']
    carry="1'b0"
    for i in range(5):
        body += [f'wire x{i},s{i},u{i},v{i},k{i},pa{i},pb{i},ps{i};',
                 f'xor xg{i}(x{i},a[{i}],b[{i}]);xor sg{i}(s{i},x{i},{carry});',
                 f'and ug{i}(u{i},a[{i}],b[{i}]);and vg{i}(v{i},x{i},{carry});or kg{i}(k{i},u{i},v{i});',
                 f'and ag{i}(pa{i},a[{i}],t0);and bg{i}(pb{i},b[{i}],t1);and cg{i}(ps{i},s{i},t2);or yg{i}(y[{i}],pa{i},pb{i},ps{i});']
        carry=f'k{i}'
    return parse_verilog_netlist('\n'.join(body+['endmodule']))


def test_two_bit_control_is_recovered_and_verified():
    result=NetxFlow(fixture(),abc_timeout=5,use_egraph=False).run()
    row=result.pos[0]
    assert row.expr is not None and row.status=='verified'
    for a,b,c in itertools.product(range(32),range(32),range(4)):
        expected=[a,b,(a+b)&31,0][c]
        assert evaluate(row.expr,{'a':a,'b':b,'c':c})&31==expected


def test_signed_control_branches_use_interpreted_comparison_values():
    nl=fixture();flow=NetxFlow(nl,use_egraph=False)
    expr=flow._solve_rec(nl.out_words[0],{},['c'],['a','b'],{'c'},None,{},0)
    assert expr is not None
    for a,b,c in itertools.product(range(8),range(8),range(4)):
        env=signed_env({'a':a,'b':b,'c':c},flow.widths,{'c'})
        assert evaluate(expr,env)&31==[a,b,a+b,0][c]
