from netx.application.service import Investigation
from netx.circuit.verilog import parse_verilog_netlist


def test_selected_internal_targets_share_support_and_actual_patch_is_checked(tmp_path):
    old='module top(a,b,c,d,y,z,u,v);input a,b,c,d;output y,z,u,v;wire t0,t1;and g(t0,a,b);and h(t1,c,d);xor j(y,t0,t1);and k(z,t0,t1);buf m(u,t0);buf n(v,t1);endmodule'
    new=old.replace('and g(t0,a,b)','or g(t0,a,b)').replace('and h(t1,c,d)','xor h(t1,c,d)')
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/name).write_text(text)
    nl=parse_verilog_netlist(old);targets=[n for n,name in nl.net_names.items() if name in ('t0','t1')]
    app=Investigation(tmp_path/'workspace');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
    selected=call('select_targets',{'g1_bits':targets});assert selected['status']=='candidate',selected
    candidates=call('joint_candidates',{})['result']['candidates']
    assert {r['signal'] for r in candidates}=={'a','b','c','d'}
    bad=call('joint_validate',{'support':['a']})
    assert bad['result']['valid'] is False
    good=call('joint_validate',{'support':['a','b','c','d']})
    assert good['result']['valid'] is True
    staged=call('joint_synthesize',{'support':['a','b','c','d']})
    assert staged['result']['ok'] and staged['status']!='proved',staged
    combined=call('combine',{})
    assert combined['status']=='proved',combined
    assert combined['result']['artifact_application']['status']=='proved'
    _,_,snapshot=app.ledger.get(sid)
    assert snapshot['solution']['artifact_sha256']==combined['result']['artifact_application']['artifact_sha256']
    assert 'patch_v' not in snapshot['solution'] and 'patched_verilog' not in snapshot['solution']
    assert call('status',{})['result']['selected_joint_targets']==targets
    invalid=call('select_targets',{'g1_bits':[targets[0],targets[0]]})
    assert invalid['status']=='error'
    assert call('status',{})['result']['rectified_bits']==2
    assert call('select_targets',{'g1_bits':[targets[0]]})['status']=='candidate'
    assert call('status',{})['result']['rectified_bits']==0


def test_joint_constant_patch_accepts_empty_support(tmp_path):
    old='module top(a,y,z);input a;output y,z;buf g(y,a);not h(z,a);endmodule'
    new="module top(a,y,z);input a;output y,z;assign y=1'b1;assign z=1'b0;endmodule"
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/name).write_text(text)
    nl=parse_verilog_netlist(old)
    app=Investigation(tmp_path/'workspace');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
    assert call('select_targets',{'g1_bits':list(nl.pos)})['status']=='candidate'
    assert call('joint_validate',{'support':[]})['result']['valid'] is True
    staged=call('joint_synthesize',{'support':[]})
    assert staged['result']['ok'] and staged['status']!='proved',staged
    result=call('combine',{})
    assert result['status']=='proved',result
    assert result['result']['artifact_application']['status']=='proved'


def test_eco_source_pages_are_bounded_and_not_available_to_reverse(tmp_path):
    import pytest
    from netx.eco import cli21
    from netx.application.registry import operations,validate
    st=cli21._St(str(tmp_path))
    for name in ('g1','r1','r2'):(tmp_path/(name+'.v')).write_text(name+'-circuit-data')
    page=cli21.read_circuit(st,'r2',3,7)
    assert page['text']=='circuit' and page['next_offset']==10
    assert cli21.read_circuit(st,'r2',10,7)['next_offset'] is None
    assert cli21.read_circuit(st,'g1')['text'].startswith('g1-')
    with pytest.raises(ValueError):cli21.read_circuit(st,'../secrets')
    with pytest.raises(ValueError):cli21.read_circuit(st,limit=50001)
    validate('eco2021','read_circuit',{'circuit':'r1','offset':0,'limit':10})
    assert 'read_circuit' not in operations('reverse')
