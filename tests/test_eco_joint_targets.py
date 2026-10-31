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


def test_joint_primary_inputs_keep_old_values_and_repair_all_fanouts(tmp_path):
    import hashlib
    fixtures=[('scalar','module top(a,b,y,z);input a,b;output y,z;buf g(y,a);buf h(z,b);endmodule',
               'module top(a,b,y,z);input a,b;output y,z;not g(y,a);not h(z,b);endmodule'),
              ('bus','module top(a,y);input [1:0] a;output [1:0] y;buf g(y[0],a[0]);buf h(y[1],a[1]);endmodule',
               'module top(a,y);input [1:0] a;output [1:0] y;not g(y[0],a[0]);not h(y[1],a[1]);endmodule')]
    for label,old,new in fixtures:
        root=tmp_path/label;root.mkdir()
        for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (root/n).write_text(text)
        hashes={n:hashlib.sha256((root/n).read_bytes()).hexdigest() for n in ['g1.v','r1.v','r2.v']}
        nl=parse_verilog_netlist(old);targets=list(nl.pis);supports=[nl.net_names[n] for n in targets]
        app=Investigation(root/'db');sid=app.open({'task':'eco2021','path':str(root/'g1.v'),'old_spec':str(root/'r1.v'),'golden':str(root/'r2.v')})['session_id']
        def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
        overview=call('overview',{})['result'];assert {r['g1_bit'] for r in overview['differing_targets']}==set(nl.pos)
        selection=call('select_targets',{'g1_bits':targets});assert selection['status']=='candidate' and all(r['is_input'] for r in selection['result']['targets'])
        assert {r['signal'] for r in call('joint_candidates',{})['result']['candidates']}==set(supports)
        assert call('joint_validate',{'support':[]})['result']['valid'] is False
        assert call('joint_validate',{'support':supports})['result']['valid'] is True
        searched=call('joint_support',{'budget_s':5});assert searched['result']['ok'] and set(searched['result']['support'])==set(supports)
        staged=call('joint_synthesize',{'support':supports,'budget_s':5});assert staged['result']['ok'] and staged['status']!='proved',staged
        result=call('combine',{'abc_timeout':5});assert result['status']=='proved',result
        assert result['result']['artifact_application']['raw_source']['status']=='proved'
        assert all(name+'_in' in result['result']['patch_v'] for name in supports)
        assert hashes=={n:hashlib.sha256((root/n).read_bytes()).hexdigest() for n in hashes}


def test_mixed_input_internal_cut_and_single_input_rectification(tmp_path):
    old='module top(a,b,y,z);input a,b;output y,z;and g(y,a,b);or h(z,a,b);endmodule'
    new="module top(a,b,y,z);input a,b;output y,z;wire na;not n(na,a);and g(y,na,b);buf h(z,1'b0);endmodule"
    for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/n).write_text(text)
    nl=parse_verilog_netlist(old);names={name:n for n,name in nl.net_names.items()}
    app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
    selected=call('select_targets',{'g1_bits':[names['a'],names['z']]});assert selected['status']=='candidate'
    assert [r['is_input'] for r in selected['result']['targets']]==[True,False]
    assert call('joint_validate',{'support':['a']})['result']['valid'] is True
    assert call('joint_synthesize',{'support':['a'],'budget_s':5})['result']['ok']
    assert call('combine',{'abc_timeout':5})['status']=='proved'
    assert call('select_targets',{'g1_bits':[-1]})['status']=='error'
    assert call('select_targets',{'g1_bits':[names['a'],names['a']]})['status']=='error'


def test_real_mcp_joint_input_synthesis_and_crosswired_patch_rejection(tmp_path):
    import asyncio,json,os,sys
    from pathlib import Path
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    old='module top(a,b,y,z);input a,b;output y,z;buf g(y,a);buf h(z,b);endmodule'
    new='module top(a,b,y,z);input a,b;output y,z;not g(y,a);not h(z,b);endmodule'
    for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/n).write_text(text)
    targets=list(parse_verilog_netlist(old).pis)
    def value(r):
        assert not r.isError
        return r.structuredContent or json.loads(r.content[0].text)
    async def exercise():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db'),PYTHONPATH=str(Path(__file__).parents[1])))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as c:
                await c.initialize()
                sid=value(await c.call_tool('open_target',{'path':str(tmp_path/'g1.v'),'task':'eco2021','golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')}))['session_id']
                async def call(op,args):return value(await c.call_tool('invoke',{'session_id':sid,'operation':op,'arguments':args,'timeout':30}))
                assert (await call('select_targets',{'g1_bits':targets}))['status']=='candidate'
                assert (await call('joint_synthesize',{'support':['a','b'],'budget_s':5}))['result']['ok']
                result=await call('combine',{'abc_timeout':5});assert result['status']=='proved'
                bad='module top_eco(a,b,a_in,b_in);input a_in,b_in;output a,b;not p(a,b_in);not q(b,a_in);endmodule'
                assert (await call('propose_patch',{'verilog':bad}))['status']=='candidate'
                assert (await call('combine',{'abc_timeout':5}))['status']=='refuted'
    asyncio.run(exercise())


def test_single_primary_input_rectification_uses_the_actual_cut_graph(tmp_path):
    old='module top(a,b,y,z);input a,b;output y,z;and g(y,a,b);xor h(z,a,b);endmodule'
    new='module top(a,b,y,z);input a,b;output y,z;wire na;not i(na,a);and g(y,na,b);xor h(z,na,b);endmodule'
    for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/n).write_text(text)
    nl=parse_verilog_netlist(old);target=next(n for n,name in nl.net_names.items() if name=='a')
    app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
    staged=call('rectify_target',{'g1_bit':target,'budget_s':5})
    assert staged['result']['ok'] and staged['status']!='proved',staged
    result=call('combine',{'abc_timeout':5});assert result['status']=='proved',result
    assert result['result']['artifact_application']['raw_source']['status']=='proved'


def test_native_unchanged_output_is_one_original_support_and_replays_patch(tmp_path):
    old='module top(a,b,y,tap);input a,b;output y,tap;buf g(y,a);xor h(tap,a,b);endmodule'
    new='module top(a,b,y,tap);input a,b;output y,tap;xor g(y,a,b);xor h(tap,a,b);endmodule'
    for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/n).write_text(text)
    nl=parse_verilog_netlist(old);target=next(n for n,name in nl.net_names.items() if name=='y')
    app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30})
    assert call('select_targets',{'g1_bits':[target]})['status']=='candidate'
    candidates=call('joint_candidates',{})['result']['candidates']
    assert [r['signal'] for r in candidates].count('tap')==1
    assert call('joint_validate',{'support':['tap']})['result']['valid'] is True
    assert call('joint_validate',{'support':['not_a_g1_signal']})['status']=='error'
    assert call('joint_synthesize',{'support':['tap'],'budget_s':5})['result']['ok']
    result=call('combine',{'abc_timeout':5});assert result['status']=='proved',result
    assert result['result']['artifact_application']['raw_source']['status']=='proved'
