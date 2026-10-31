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


PI_IMPL='module top(a,b,c,y,z);input a,b,c;output y,z;and gy(y,a,b);xor gz(z,a,c);endmodule'
PI_GOLD='module top(a,b,c,y,z);input a,b,c;output y,z;wire na;not inv(na,a);and gy(y,na,b);xor gz(z,na,c);endmodule'


def test_input_repair_forces_only_implementation_and_retains_original_value():
    case=SimpleNamespace(g1=parse_verilog_netlist(PI_IMPL),r2=parse_verilog_netlist(PI_GOLD))
    assert rank(case,patterns=128)['targets']==[]
    result=rank(case,patterns=128,include_inputs=True)
    assert result['status']=='candidate' and result['input_targets_included']
    row=next(r for r in result['targets'] if r['name']=='a')
    assert row['is_input'] and row['sample_feasible'] and row['unrepairable_patterns']==0
    assert {'signal':'a_in','inverted':True,'old_input_value':True} in row['reuse_hypotheses']
    assert row['constant_hypothesis'] is None


def test_input_target_ranking_has_typed_schema_and_no_fake_joint_feasibility():
    import pytest
    from jsonschema import ValidationError
    from netx.application.registry import validate
    validate('eco2021','rank_targets',{'include_inputs':True})
    with pytest.raises(ValidationError):validate('eco2021','rank_targets',{'include_inputs':'yes'})
    case=SimpleNamespace(g1=parse_verilog_netlist('module top(a,b,y,z);input a,b;output y,z;buf g(y,a);buf h(z,b);endmodule'),
                         r2=parse_verilog_netlist('module top(a,b,y,z);input a,b;output y,z;not g(y,a);not h(z,b);endmodule'))
    assert rank(case,patterns=128,include_inputs=True)['targets']==[]
    with pytest.raises(ValueError):rank(case,include_inputs=1)


def test_real_mcp_primary_input_old_value_patch_proves_all_outputs(tmp_path):
    import asyncio,json,os,sys
    from pathlib import Path
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.domain.identity import digest
    for n,text in [('g1.v',PI_IMPL),('r1.v',PI_IMPL),('r2.v',PI_GOLD)]: (tmp_path/n).write_text(text)
    def value(r):
        assert not r.isError
        return r.structuredContent or json.loads(r.content[0].text)
    async def exercise():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db'),PYTHONPATH=str(Path(__file__).parents[1])))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as c:
                await c.initialize()
                opened=value(await c.call_tool('open_target',{'path':str(tmp_path/'g1.v'),'task':'eco2021','golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')}));sid=opened['session_id']
                async def invoke(op,args):return value(await c.call_tool('invoke',{'session_id':sid,'operation':op,'arguments':args,'timeout':30}))
                ranked=await invoke('rank_targets',{'patterns':128,'include_inputs':True})
                assert ranked['status']=='candidate'
                record=value(await c.call_tool('inspect_evidence',{'evidence_id':ranked['evidence_id']}));assert digest({k:v for k,v in record.items() if k!='evidence_id'})==ranked['evidence_id']
                row=next(r for r in ranked['result']['targets'] if r['name']=='a');assert row['is_input']
                patch='module top_eco(a_in,a);input a_in;output a;not fix(a,a_in);endmodule'
                assert (await invoke('propose_patch',{'verilog':patch}))['status']=='candidate'
                result=await invoke('combine',{'abc_timeout':5})
                assert result['status']=='proved' and result['result']['artifact_application']['raw_source']['status']=='proved'
                wrong='module top_eco(a_in,a);input a_in;output a;assign a=a_in;endmodule'
                assert (await invoke('propose_patch',{'verilog':wrong}))['status']=='candidate'
                assert (await invoke('combine',{'abc_timeout':5}))['status']=='refuted'
    asyncio.run(exercise())


def rare_case():
    implementation="module top(x,y); input [19:0] x; output y; buf z(y,1'b0); endmodule"
    terms=[];gates=[]
    for i in range(20):
        if i%2:
            gates.append(f'not i{i}(n{i},x[{i}]);');terms.append(f'n{i}')
        else:terms.append(f'x[{i}]')
    reference='module top(x,y); input [19:0] x; output y; wire '+','.join(f'n{i}' for i in range(1,20,2))+';'+''.join(gates)+'and g(y,'+','.join(terms)+');endmodule'
    return SimpleNamespace(g1=parse_verilog_netlist(implementation),r2=parse_verilog_netlist(reference)),implementation,reference


def test_sat_seed_recovers_a_rare_difference_without_proving_a_repair():
    case,_,_=rare_case()
    assert rank(case,patterns=512)['failing_patterns']==0
    result=rank(case,patterns=512,symbolic_seeds=True)
    assert result['status']=='candidate' and result['failing_patterns']>0
    seed=result['symbolic_sampling'];assert seed['checked_output_bits']==1 and seed['resimulation_checked']
    assert seed['witnesses'][0]['inputs']=={'x':0x55555}
    assert result['targets'][0]['name']=='y' and result['targets'][0]['sample_feasible']
    assert result['targets'][0]['constant_hypothesis'] is None


def test_sat_seed_limits_unknowns_and_bad_model_never_create_a_proof(monkeypatch):
    import pytest
    from netx.sat import equiv
    case,_,_=rare_case()
    with monkeypatch.context() as m:
        m.setattr(equiv.SatSolver,'solve',lambda *a:None)
        result=equiv.sample_differences(case.g1,case.r2)
        assert result['status']=='candidate' and result['unknown_checks']==1 and not result['witnesses']
    with monkeypatch.context() as m:
        m.setattr(equiv.SatSolver,'value',lambda *a:False)
        with pytest.raises(ValueError,match='independent simulation'):equiv.sample_differences(case.g1,case.r2)
    same=parse_verilog_netlist('module top(a,y,z);input a;output y,z;buf g(y,a);buf h(z,a);endmodule')
    result=equiv.sample_differences(same,same,max_checks=1)
    assert result['status']=='candidate' and result['truncated'] and result['checked_output_bits']==1
    with pytest.raises(ValueError):equiv.sample_differences(same,same,max_witnesses=True)
    with pytest.raises(ValueError):rank(case,symbolic_seeds=1)


def test_real_mcp_sat_seed_is_candidate_and_wrong_rare_patch_is_refuted(tmp_path):
    import asyncio,json,os,sys
    from pathlib import Path
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.application.registry import validate
    from netx.domain.identity import digest
    _,implementation,reference=rare_case()
    for n,text in [('g1.v',implementation),('r1.v',implementation),('r2.v',reference)]: (tmp_path/n).write_text(text)
    validate('eco2021','rank_targets',{'symbolic_seeds':True})
    def value(r):
        assert not r.isError
        return r.structuredContent or json.loads(r.content[0].text)
    async def exercise():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db'),PYTHONPATH=str(Path(__file__).parents[1])))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as c:
                await c.initialize()
                sid=value(await c.call_tool('open_target',{'path':str(tmp_path/'g1.v'),'task':'eco2021','golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')}))['session_id']
                async def invoke(op,args):return value(await c.call_tool('invoke',{'session_id':sid,'operation':op,'arguments':args,'timeout':30}))
                result=await invoke('rank_targets',{'patterns':512,'symbolic_seeds':True})
                assert result['status']=='candidate' and result['result']['failing_patterns']>0
                record=value(await c.call_tool('inspect_evidence',{'evidence_id':result['evidence_id']}));assert digest({k:v for k,v in record.items() if k!='evidence_id'})==record['evidence_id']
                patch="module top_eco(y);output y;assign y=1'b0;endmodule"
                assert (await invoke('propose_patch',{'verilog':patch}))['status']=='candidate'
                assert (await invoke('combine',{'abc_timeout':5}))['status']=='refuted'
    asyncio.run(exercise())
