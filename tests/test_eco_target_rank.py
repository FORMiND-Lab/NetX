from types import SimpleNamespace
from netx.circuit.verilog import parse_verilog_netlist
from netx.eco.target_rank import rank


def test_shared_internal_repair_is_ranked_without_promoting_samples():
    implementation='module top(a,b,c,y,z);input a,b,c;output y,z;wire t;and g(t,a,b);xor h(y,t,c);and j(z,t,c);endmodule'
    reference='module top(a,b,c,y,z);input a,b,c;output y,z;wire t;or g(t,a,b);xor h(y,t,c);and j(z,t,c);endmodule'
    a=parse_verilog_netlist(implementation);case=SimpleNamespace(g1=a,r2=parse_verilog_netlist(reference))
    result=rank(case,patterns=128)
    assert result['status']=='candidate' and result['failing_patterns']>0
    assert result['eligible_single_targets']==1
    row=result['targets'][0]
    assert row['name']=='t' and row['sample_feasible'] and row['unrepairable_patterns']==0
    assert not row['is_output']


def test_incompatible_multi_target_changes_do_not_become_single_target_proofs():
    implementation='module top(a,b,y,z);input a,b;output y,z;buf g(y,a);buf h(z,b);endmodule'
    reference='module top(a,b,y,z);input a,b;output y,z;not g(y,a);not h(z,b);endmodule'
    case=SimpleNamespace(g1=parse_verilog_netlist(implementation),r2=parse_verilog_netlist(reference))
    result=rank(case,patterns=64)
    assert result['status']=='candidate' and result['failing_patterns']==64
    assert result['eligible_single_targets']==0 and result['targets']==[]


def test_identical_samples_remain_uninformative_and_schema_is_typed():
    from netx.application.registry import validate
    a=parse_verilog_netlist('module top(a,y);input a;output y;buf g(y,a);endmodule')
    result=rank(SimpleNamespace(g1=a,r2=a),patterns=65)
    assert result['status']=='candidate' and result['failing_patterns']==0
    assert result['targets']==[]
    validate('eco2021','rank_targets',{'patterns':65,'max_targets':10,'limit':2})
