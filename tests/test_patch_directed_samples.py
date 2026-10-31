from types import SimpleNamespace
import pytest
from netx.circuit.verilog import parse_verilog_netlist
from netx.providers.patch_inputs import samples


def case(text):
    nl=parse_verilog_netlist(text)
    return SimpleNamespace(g1=nl,r2=parse_verilog_netlist(text))


@pytest.mark.parametrize('gate,constant',[('and',0),('or',1)])
def test_boundary_patterns_reject_rare_enable_corruption(gate,constant):
    ins=','.join(f'a[{i}]' for i in range(32))
    c=case(f'module top(a,y);input [31:0] a;output y;{gate} g(y,{ins});endmodule')
    patch=f"module top_eco(y);output y;buf g(y,1'b{constant});endmodule"
    assert not samples(c)(patch)


@pytest.mark.parametrize('gate',['and','or'])
def test_walking_patterns_reject_missing_late_input(gate):
    ins=','.join(f'a[{i}]' for i in range(32))
    c=case(f'module top(a,y);input [31:0] a;output y;{gate} g(y,{ins});endmodule')
    # Boundary-only tests agree, but a late isolated input is observable.
    ports=[f'\\a[{i}] ' for i in range(31)]
    patch='module top_eco(y,'+','.join(ports)+');output y;'
    patch+=''.join('input '+p+';' for p in ports)
    patch+=gate+' g(y,'+','.join(ports)+');endmodule'
    assert not samples(c)(patch)


def test_directed_sampling_keeps_word_correspondence_with_reordered_golden_ports():
    c=case('module top(a,b,y);input [1:0] a;input b;output y;xor g(y,a[1],b);endmodule')
    c.r2=parse_verilog_netlist('module top(b,a,y);input b;input [1:0] a;output y;xor g(y,a[1],b);endmodule')
    patch='module top_eco(y,\\a[1] ,b);output y;input \\a[1] ;input b;xor g(y,\\a[1] ,b);endmodule'
    assert samples(c)(patch)
    bad=patch.replace('xor g','xnor g')
    assert not samples(c)(bad)


@pytest.mark.parametrize('lanes',[0,-1,65,1.5,True])
def test_sample_pattern_budget_is_bounded(lanes):
    c=case('module top(a,y);input a;output y;buf g(y,a);endmodule')
    with pytest.raises(ValueError):samples(c,lanes=lanes)
