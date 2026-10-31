import hashlib
from pathlib import Path
import pytest
from netx.domain.patch_cost import eco_patch_cost
from netx.circuit.verilog import parse_verilog_netlist
from netx.eco.iccad21 import Case2021
from netx.eco.patch_artifact import apply
from netx.providers.eco_proof import prove

OLD='module top(a,b,c,o);input a,b,c;output o;and g(o,a,b,c);endmodule'
NEW='module top(a,b,c,o);input a,b,c;output o;wire n;and g(n,b,c);or h(o,a,n);endmodule'
CLASSIC='module top_eco(a,b,c,o);input a,b,c;output o;wire n;and g(n,b,c);or h(o,a,n);endmodule'
ANSI='module top_eco(input wire a,b,c,output wire o);wire n;and g(n,b,c);or h(o,a,n);endmodule'


def test_ansi_scalar_patch_has_identical_cost_and_two_independent_actual_byte_proofs(tmp_path):
    for n,t in [('g1.v',OLD),('r1.v',OLD),('r2.v',NEW)]:(tmp_path/n).write_text(t)
    case=Case2021(str(tmp_path));original=eco_patch_cost(CLASSIC);changed=eco_patch_cost(ANSI)
    assert original['cost']==changed['cost']==5
    assert original['wire_count']==changed['wire_count'] and original['primitives']==changed['primitives']
    assert changed['port_declaration_style']=='ansi' and original['port_declaration_style']=='non-ansi'
    composed=apply(case.g1,ANSI);assert composed.pos and len(composed.in_words)==3
    proof=prove(case,ANSI,5.)
    assert proof['status']==proof['raw_source']['status']=='proved'
    assert proof['artifact_sha256']==proof['raw_source']['artifact_sha256']==hashlib.sha256(ANSI.encode()).hexdigest()


def test_ansi_vector_direction_and_range_inheritance_bridge_to_raw_original(tmp_path):
    from netx.application.service import Investigation
    gates=''.join(f'xor g{i}(y[{i}],a[{i}],b[{i}]);' for i in range(4))
    source='module top(input [3:0] a,b,output [3:0] y);'+gates+'endmodule'
    nl=parse_verilog_netlist(source);assert [(w.name,w.width) for w in nl.in_words]==[('a',4),('b',4)]
    assert [(w.name,w.width) for w in nl.out_words]==[('y',4)]
    p=tmp_path/'original.v';p.write_text(source);app=Investigation(tmp_path/'db');opened=app.open({'path':str(p)})
    assert opened['status']=='observed',opened
    r=app.call({'session_id':opened['session_id'],'operation':'check_artifact','arguments':{
        'verilog':'module top(input [3:0] a,b,output [3:0] y);assign y=a^b;endmodule','witnesses':{'y':'a^b'}},'timeout':30.})
    assert r['status']=='proved',r
    proof=r['result']['artifact_proof'];assert proof['status']=='proved' and all(o['status']=='proved' for o in proof['outputs'])


def test_ansi_escaped_ports_and_shared_constants_do_not_charge_keywords_as_wires():
    text=r"module top_eco(input wire a, \d[0] ,output wire \o[0] , \o[1] );and g(\o[0] ,a,\d[0] );buf h(\o[1] ,1'b1);endmodule"
    cost=eco_patch_cost(text);assert cost['wire_count']==4 and cost['constant_count']==1 and cost['cost']==4
    nl=parse_verilog_netlist(text);assert [w.name for w in nl.in_words]==['a','d[0]'] and [w.name for w in nl.out_words]==['o[0]','o[1]']


@pytest.mark.parametrize('text',[
 'module top_eco(a,output y);input a;buf g(y,a);endmodule',
 'module top_eco(input a,output a);buf g(a,a);endmodule',
 'module top_eco(input [1:0] a,output y);buf g(y,a);endmodule',
 'module top_eco(input signed a,output y);buf g(y,a);endmodule',
 'module top_eco(input a,output y,);buf g(y,a);endmodule',
])
def test_cost_audit_rejects_mixed_non_scalar_or_unsupported_ansi_syntax(text):
    with pytest.raises(ValueError):eco_patch_cost(text)


def test_a_metric_failure_preserves_completed_actual_functional_proof(tmp_path,monkeypatch):
    from benchmarks.agent_only import grade
    import netx.domain.patch_cost as metric
    import netx.verify.source_patch as verifier
    root=tmp_path/'anonymous';(root/'work').mkdir(parents=True);(root/'work/patch.v').write_text(ANSI)
    monkeypatch.setattr(verifier,'verify',lambda *a:{'status':'proved','artifact_sha256':hashlib.sha256(ANSI.encode()).hexdigest()})
    monkeypatch.setattr(metric,'eco_patch_cost',lambda text:(_ for _ in ()).throw(ValueError('metric dialect unsupported')))
    out=tmp_path/'out';out.mkdir();result=grade('eco2021',tmp_path,root,out)
    assert result['status']=='proved' and result['proof']['status']=='proved' and result['cost_audit']['status']=='unsupported'
