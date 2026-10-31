from pathlib import Path
from itertools import product
import pytest
from netx.eco import cli21,joint_resubstitution as engine
from netx.eco.iccad21 import Case2021
from netx.eco.patch_artifact import apply
from netx.circuit.verilog import parse_verilog_netlist
from netx.sat.engine import Cnf,SatSolver
from netx.domain.patch_cost import eco_patch_cost

OLD='module top(a,b,c,o);input a,b,c;output o;and g(o,a,b,c);endmodule'
NEW='module top(a,b,c,o);input a,b,c;output o;wire n;and g(n,b,c);or h(o,a,n);endmodule'


def files(tmp_path,old=OLD,new=NEW):
    for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/n).write_text(text)
    return Case2021(str(tmp_path))


def test_real_mcp_selected_joint_old_values_and_cost_bounds(tmp_path):
    import asyncio,os,sys,json,hashlib
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.domain.identity import digest
    from netx.application.registry import validate
    case=files(tmp_path);names={v:k for k,v in case.g1.net_names.items()};before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.glob('*.v')}
    validate('eco2021','search_patch',{'max_cost':3,'support_cap':4,'family':'binary'})
    async def main():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db'),PYTHONPATH=str(Path(__file__).parents[1])))
        def val(r):
            assert not r.isError
            return r.structuredContent or json.loads(r.content[0].text)
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as c:
                await c.initialize();opened=val(await c.call_tool('open_target',{'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')}));sid=opened['session_id']
                async def call(op,args):return val(await c.call_tool('invoke',{'session_id':sid,'operation':op,'arguments':args,'timeout':30}))
                assert (await call('select_targets',{'g1_bits':[names['a'],names['o']]}))['status']=='candidate'
                result=await call('search_patch',{'max_cost':3,'support_cap':4,'budget_s':5});assert result['status']=='candidate',result
                q=result['result'];assert q['ok'] and q['cost']==3 and q['exhausted_cost_bounds']==[1,2] and q['pool_mode']=='selected-subsets'
                assert q['staged_artifact']['status']=='candidate' and 'a_in' in q['patch_verilog'] and 'o_in' in q['patch_verilog']
                record=val(await c.call_tool('inspect_evidence',{'evidence_id':result['evidence_id']}));assert digest({k:v for k,v in record.items() if k!='evidence_id'})==record['evidence_id']
                final=await call('combine',{'abc_timeout':5});assert final['status']=='proved',final
                assert final['result']['artifact_application']['raw_source']['status']=='proved' and final['result']['patch_cost_audit']['cost']==3
    asyncio.run(main());assert before=={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.glob('*.v')}


def test_program_cnf_is_exact_for_each_boolean_function_and_old_driver_fanins():
    nl=parse_verilog_netlist(OLD);names={v:k for k,v in nl.net_names.items()};a,b,c,o=[names[n] for n in ['a','b','c','o']]
    variants=[{'target':o,'kind':k,'inputs':[a,b],'inverted':[x,y]} for k,x,y in engine._FAMILY]
    variants.append({'target':o,'kind':'xor','inputs':[o,a],'inverted':[False,False]})
    for option in variants:
        choices=[{'target':a,'kind':'not','inputs':[a],'inverted':[False]},option];targets=[a,o]
        text,applied,cost=engine._patch(nl,choices);assert eco_patch_cost(text)['cost']==cost
        cnf=Cnf();cv,selected,_=engine._settings(cnf,targets,choices);pi={n:cnf.new_var() for n in nl.pis};out=engine._encode(cnf,nl,targets,choices,cv,selected,pi);solver=SatSolver(cnf)
        for values in product([0,1],repeat=3):
            inputs=dict(zip(['a','b','c'],values));assumptions=list(cv)+[pi[n] if bit else -pi[n] for n,bit in zip([a,b,c],values)]
            expected=engine._values(applied,inputs)['o'][0];assert solver.solve(assumptions) is True
            assert solver.solve(assumptions+[-out[o] if expected else out[o]]) is False


def test_cycle_clause_preserves_a_cut_that_breaks_original_fanout_cycle():
    nl=parse_verilog_netlist('module top(a,y);input a;output y;wire t,u;buf f(t,a);buf g(u,t);buf h(y,u);endmodule');ids={v:k for k,v in nl.net_names.items()};a,t,u=[ids[n] for n in ['a','t','u']]
    bad={'target':a,'kind':'buf','inputs':[u],'inverted':[False]};flags={a:201,t:202,u:203}
    clause,cycle=engine._cycle_clause(nl,[bad],[101],flags);assert set(clause)=={-101,202} and cycle
    with pytest.raises(ValueError,match='cyclic'):engine._patch(nl,[bad])
    # Cutting t redirects an ORIGINAL edge and breaks the cycle. Cutting u
    # cannot break a PATCH read of u_in: that read still sees the old driver.
    engine._patch(nl,[bad,{'target':t,'kind':'const','inputs':[],'inverted':[],'value':0}])
    with pytest.raises(ValueError,match='cyclic'):engine._patch(nl,[bad,{'target':u,'kind':'const','inputs':[],'inverted':[],'value':0}])


def test_original_in_suffix_collision_is_rejected_and_can_be_resolved_by_another_cut():
    nl=parse_verilog_netlist('module top(a,a_in,y);input a,a_in;output y;buf g(y,a_in);endmodule');ids={v:k for k,v in nl.net_names.items()}
    chosen=[{'target':ids['a'],'kind':'const','inputs':[],'inverted':[],'value':0}, {'target':ids['y'],'kind':'buf','inputs':[ids['a_in']],'inverted':[False]}]
    with pytest.raises(ValueError,match='mapping mismatch'):engine._patch(nl,chosen)
    text,composed,cost=engine._patch(nl,chosen+[{'target':ids['a_in'],'kind':'const','inputs':[],'inverted':[],'value':1}]);assert 'a_in_in' in text and cost==3
    assert engine._values(composed,{'a':0,'a_in':1})['y']==[1]


def test_shared_constants_are_charged_once_and_bounds_never_claim_global_infeasibility(tmp_path):
    old='module top(a,b,y,z);input a,b;output y,z;buf g(y,a);buf h(z,b);endmodule';new="module top(a,b,y,z);input a,b;output y,z;buf g(y,1'b1);buf h(z,1'b1);endmodule";case=files(tmp_path,old,new);ids={v:k for k,v in case.g1.net_names.items()}
    r=engine.search(case,target_bits=[ids['a'],ids['b']],family='unary',max_cost=1,max_targets=2,budget_s=5);assert r['status']=='candidate' and r['cost']==1 and len(r['repairs'])==2
    r=engine.search(case,target_bits=[ids['a'],ids['b']],family='unary',max_cost=1,max_targets=1,budget_s=5);assert r['status']=='unknown' and not r['ok'] and 'patch_verilog' not in r
    for options in [{'pool_cap':True},{'pool_cap':129},{'support_cap':17},{'max_cost':0},{'max_cost':33},{'max_targets':9},{'max_iterations':False},{'family':'unsupported'},{'budget_s':float('inf')},{'target_bits':[True]},{'target_bits':[ids['a'],ids['a']]}]:
        with pytest.raises(ValueError):engine.search(case,**options)


def test_unknown_search_preserves_staged_candidate(tmp_path,monkeypatch):
    files(tmp_path);st=cli21._St(str(tmp_path));text="module top_eco(o);output o;buf(o,1'b0);endmodule";cli21.propose_patch(st,text)
    class Unknown(engine.SatSolver):
        def solve(self,assumptions=None):return None
    monkeypatch.setattr(engine,'SatSolver',Unknown);r=cli21.search_patch(st,budget_s=5)
    assert r['status']=='unknown' and not r['ok'] and st.artifact_candidate==text


def test_wrong_lowering_after_program_sat_remains_unproved_and_is_refuted(tmp_path,monkeypatch):
    old='module top(a,y);input a;output y;buf g(y,a);endmodule';new="module top(a,y);input a;output y;buf g(y,1'b1);endmodule";case=files(tmp_path,old,new);st=cli21._St(str(tmp_path));ids={v:k for k,v in case.g1.net_names.items()};cli21.select_targets(st,[ids['a']])
    wrong="module top_eco(a);output a;buf(a,1'b0);endmodule"
    monkeypatch.setattr(engine,'_patch',lambda nl,chosen:(wrong,apply(nl,wrong),1))
    r=cli21.search_patch(st,family='unary',max_cost=1,budget_s=5);assert r['status']=='candidate' and r['ok']
    actual=cli21.combine(st,abc_timeout=5);assert actual['status']=='refuted'


def test_zero_primary_inputs_and_identical_designs_have_explicit_outcomes(tmp_path):
    old="module top(y);output y;buf g(y,1'b0);endmodule";new="module top(y);output y;buf g(y,1'b1);endmodule";files(tmp_path,old,new);st=cli21._St(str(tmp_path));r=cli21.search_patch(st,max_cost=1,family='unary',budget_s=5);assert r['ok'] and r['status']=='candidate' and r['witnesses'][0]['inputs']=={}
    assert cli21.combine(st,abc_timeout=5)['status']=='proved'
    files(tmp_path,old,old);r=engine.search(Case2021(str(tmp_path)));assert r['status']=='unknown' and not r['ok'] and 'patch_verilog' not in r
