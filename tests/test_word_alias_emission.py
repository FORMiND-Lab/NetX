from pathlib import Path
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.verify.cec import netlist_to_verilog, _to_aig
from netx.api.session import Session
from netx.providers.mixed import compose_public,finalize_public
from exp.rtl_cost import source_cost


def emitted(tmp_path,nl,outs):
    text=netlist_to_verilog(nl,outs,'top');p=tmp_path/'candidate.v';p.write_text(text)
    aig=tmp_path/'candidate.aig';_to_aig(str(p),str(aig),'top',10)
    return text,parse_aiger(str(aig))


def test_whole_word_alias_has_no_scalar_selection_cost(tmp_path):
    nl=parse_verilog_netlist('module top(a,y);input [3:0] a;output [3:0] y;assign y=a;endmodule')
    alias=Word('copy',list(nl.in_words[0].bits),False)
    text,actual=emitted(tmp_path,nl,[alias])
    assert 'assign copy = a;' in text and source_cost(text,top='top')['cost']==0
    assert list(sim_words(actual,{'a':list(range(16))})['copy'])==list(range(16))


def test_alias_keeps_shared_scalar_cones_and_bit_order(tmp_path):
    nl=parse_verilog_netlist('module top(a,z);input [3:0] a;output z;xor g(z,a[0],a[3]);endmodule')
    bits=nl.in_words[0].bits
    outs=[Word('copy',list(bits),False),Word('reversed_bits',list(reversed(bits)),False),*nl.out_words]
    text,actual=emitted(tmp_path,nl,outs);values=list(range(16));out=sim_words(actual,{'a':values})
    assert 'assign copy = a;' in text and 'assign reversed_bits = a;' not in text
    assert list(out['copy'])==values
    assert list(out['reversed_bits'])==[int(f'{v:04b}'[::-1],2) for v in values]
    assert list(out['z'])==[(v&1)^((v>>3)&1) for v in values]


def test_mixed_full_word_avoids_bitwise_adapter_cost(tmp_path):
    p=tmp_path/'original.v';p.write_text('module top(a,b,y);input [1:0] a,b;output [1:0] y;xor g(y[0],a[0],b[0]);xor h(y[1],a[1],b[1]);endmodule')
    s=Session(str(p));assert s.replace('word_y',['y[0]','y[1]'],'a ^ b')['status']=='equiv'
    text=compose_public(s);assert 'netx_public_bits[' not in text
    audit=source_cost(text,top='top')
    assert audit['cost']==3 and 'select' not in audit['cost_by_operator']
    result=finalize_public(s);assert result['status']=='proved' and result['rtl_cost_audit']['candidate_cost']==3
