import pytest
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.sim import sim_words

@pytest.mark.parametrize('decl,connections,expected',[
 ('input [3:0] a;output [2:0] y;','assign y=a[3:1];',lambda a:a>>1),
 ('input [3:0] a;output [3:0] y;','assign y=a;',lambda a:a),
 ('input [3:0] a;output [1:0] y;','assign y=a;',lambda a:a%4),
 ('input [1:0] a;output [3:0] y;','assign y=a;',lambda a:a),
 ('input [1:0] a;output [3:0] y;','assign y[3:2]=a;assign y[1:0]=2\'b10;',lambda a:4*a+2),
 ('input [3:0] a;output [3:0] y;wire [7:4] n;','assign n=a;assign y=n;',lambda a:a),
 ('input a;output [0:0] y;','assign y=a;',lambda a:a),
 ('input [0:0] a;output y;','assign y=a[0];',lambda a:a),
 ('input a;output [3:0] y;','assign y=4\'hd;',lambda a:13),
])
def test_vector_connections_truth_table_and_raw_yosys_equivalence(tmp_path,decl,connections,expected):
    from netx.eco.iccad21 import emit_full
    from netx.verify.cec import _to_aig,_abc_cec
    text='module top(a,y);'+decl+connections+'endmodule';nl=parse_verilog_netlist(text)
    values=list(range(1<<nl.in_words[0].width))
    assert sim_words(nl,{'a':values})['y']==[expected(v) for v in values]
    original=tmp_path/'original.v';emitted=tmp_path/'emitted.v';original.write_text(text);emitted.write_text(emit_full(nl))
    ga=tmp_path/'gold.aig';ia=tmp_path/'impl.aig';_to_aig(str(original),str(ga),'top',10);_to_aig(str(emitted),str(ia),'top',10)
    assert _abc_cec(str(ga),str(ia),10)[0]=='equiv'

def test_declarations_after_assignment_and_literal_escaped_brackets():
    text='module top(\\a[3:1] ,y);assign y=\\a[3:1] ;input \\a[3:1] ;output y;endmodule'
    nl=parse_verilog_netlist(text)
    assert nl.in_words[0].name=='a[3:1]' and nl.in_words[0].width==1
    assert sim_words(nl,{'a[3:1]':[0,1]})['y']==[0,1]

@pytest.mark.parametrize('body',[
 'input a;output [2:0] y;assign y=a[3:1];',
 'input [3:0] a;output y;assign y=a+1;',
 'input [3:0] a;output y;assign y=a[4];',
 'input [3:0] a;output y;buf g(y,a);',
 'input a;output y;buf g(y,n);',
 'input a;output y;wire n;not g(n,y);not h(y,n);',
 'input a;output y;buf g(y,a);not h(y,a);',
 'input a;output y;buf g(a,y);',
 'input [0:3] a;output y;assign y=a[0];',
 'input a;output y;assign y=1\'bx;',
 'input a;output y;not g(y,a,a);',
 'input a;output [3:0] y;assign y[0]=a;',
])
def test_unsupported_or_non_closed_graph_is_rejected(body):
    with pytest.raises(ValueError):parse_verilog_netlist('module top(a,y);'+body+'endmodule')


def test_only_explicit_eco_holes_may_be_undriven_and_cycles_still_fail():
    text='module top(a,y);input a;output y;wire t;and g(y,a,t);endmodule'
    with pytest.raises(ValueError,match='undriven'):parse_verilog_netlist(text)
    nl=parse_verilog_netlist(text,allow_undriven=True)
    assert 't' in nl.net_names.values()
    loop='module top(a,y);input a;output y;wire n;not g(n,y);not h(y,n);endmodule'
    with pytest.raises(ValueError,match='cyclic'):parse_verilog_netlist(loop,allow_undriven=True)
