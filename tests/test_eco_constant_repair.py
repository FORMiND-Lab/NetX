from pathlib import Path
from itertools import product
import pytest
from netx.eco import cli21
from netx.eco import constant_repair as engine
from netx.eco.iccad21 import Case2021
from netx.circuit.sim import sim_words
from netx.circuit.verilog import parse_verilog_netlist
from netx.eco.patch_artifact import apply

OLD='module top(a,b,y,z);input a,b;output y,z;buf g(y,a);buf h(z,b);endmodule'
NEW="module top(a,b,y,z);input a,b;output y,z;buf g(y,1'b1);buf h(z,1'b1);endmodule"


def files(tmp_path,old=OLD,new=NEW):
    for n,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/n).write_text(text)
    return Case2021(str(tmp_path))


def test_real_mcp_joint_constant_inputs_remain_candidate_until_raw_artifact_proof(tmp_path):
    import asyncio,os,sys,json,hashlib
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.domain.identity import digest
    from netx.application.registry import validate
    files(tmp_path);before={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.glob('*.v')}
    validate('eco2021','constant_repair',{'max_iterations':16,'pool_cap':2,'max_targets':2,'mode':'one'})
    async def main():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db'),PYTHONPATH=str(Path(__file__).parents[1])))
        def val(r):
            assert not r.isError
            return r.structuredContent or json.loads(r.content[0].text)
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as c:
                await c.initialize();opened=val(await c.call_tool('open_target',{'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')}));sid=opened['session_id']
                async def call(op,args):return val(await c.call_tool('invoke',{'session_id':sid,'operation':op,'arguments':args,'timeout':30}))
                result=await call('constant_repair',{'mode':'one','pool_cap':2,'max_targets':2,'budget_s':5});assert result['status']=='candidate',result
                q=result['result'];assert q['ok'] and {t['name'] for t in q['targets']}=={'a','b'} and all(t['constant']==1 for t in q['targets'])
                assert q['staged_artifact']['status']=='candidate' and q['staged_artifact']['cost']==1
                rec=val(await c.call_tool('inspect_evidence',{'evidence_id':result['evidence_id']}));assert digest({k:v for k,v in rec.items() if k!='evidence_id'})==rec['evidence_id']
                final=await call('combine',{'abc_timeout':5});assert final['status']=='proved',final
                assert final['result']['artifact_application']['raw_source']['status']=='proved' and final['result']['patch_cost_audit']['cost']==1
    asyncio.run(main());assert before=={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.glob('*.v')}


def test_programmed_joint_cuts_match_independently_applied_artifacts():
    text='module top(a,b,c,y,z,direct);input a,b,c;output y,z,direct;wire t,u;and g(t,a,b);xor h(u,t,c);buf j(y,u);and k(z,t,a);buf d(direct,a);endmodule'
    nl=parse_verilog_netlist(text);byname={v:k for k,v in nl.net_names.items()};targets=[byname[n] for n in ['a','t','u']]
    programmed,controls=engine._program(nl,targets)
    inputs={w.name:[(v>>i)&1 for v in range(8)] for i,w in enumerate(nl.in_words)}
    for states in product([None,0,1],repeat=3):
        chosen=[(n,v) for n,v in zip(targets,states) if v is not None]
        concrete=apply(nl,engine._patch(nl,chosen)) if chosen else nl
        stimulus=dict(inputs)
        for (_,s,v),state in zip(controls,states):
            stimulus[programmed.net_names[s]]=[int(state is not None)]*8
            stimulus[programmed.net_names[v]]=[0 if state is None else state]*8
        assert sim_words(programmed,stimulus)==sim_words(concrete,inputs)


def test_bounds_modes_and_identical_design_do_not_claim_global_infeasibility(tmp_path):
    case=files(tmp_path)
    for options in [{'max_targets':1},{'mode':'zero'}]:
        r=engine.search(case,pool_cap=2,budget_s=5,**options);assert not r['ok'] and r['status']=='unknown' and 'patch_verilog' not in r
    for options in [{'pool_cap':True},{'pool_cap':513},{'max_targets':0},{'max_targets':9},{'max_iterations':257},{'max_iterations':False},{'mode':'wrong'},{'budget_s':True},{'budget_s':float('nan')}]:
        with pytest.raises(ValueError):engine.search(case,**options)
    files(tmp_path,new=OLD);r=engine.search(Case2021(str(tmp_path)));assert r['status']=='unknown' and not r['ok'] and 'patch_verilog' not in r


def test_unknown_search_preserves_existing_staged_candidate(tmp_path,monkeypatch):
    files(tmp_path);st=cli21._St(str(tmp_path));existing="module top_eco(y);output y;buf (y,1'b0);endmodule"
    cli21.propose_patch(st,existing)
    class Unknown(engine.SatSolver):
        def solve(self,assumptions=None):return None
    monkeypatch.setattr(engine,'SatSolver',Unknown)
    r=cli21.constant_repair(st,mode='one',pool_cap=2,budget_s=5)
    assert r['status']=='unknown' and not r['ok'] and st.artifact_candidate==existing


def test_wrong_lowering_cannot_promote_programmed_sat_result(tmp_path,monkeypatch):
    old='module top(a,y);input a;output y;buf g(y,a);endmodule'
    new="module top(a,y);input a;output y;buf g(y,1'b1);endmodule"
    files(tmp_path,old,new);st=cli21._St(str(tmp_path))
    monkeypatch.setattr(engine,'_patch',lambda *_:"module top_eco(a);output a;buf (a,1'b0);endmodule")
    r=cli21.constant_repair(st,mode='one',pool_cap=1,max_targets=1,budget_s=5)
    assert r['ok'] and r['status']=='candidate' and r['staged_artifact']['status']=='candidate'
    actual=cli21.combine(st,abc_timeout=5);assert actual['status']=='refuted',actual


def test_constant_design_without_primary_inputs_still_requires_actual_artifact_proof(tmp_path):
    old="module top(y);output y;buf g(y,1'b0);endmodule"
    new="module top(y);output y;buf g(y,1'b1);endmodule"
    files(tmp_path,old,new);st=cli21._St(str(tmp_path))
    result=cli21.constant_repair(st,mode='one',budget_s=5)
    assert result['status']=='candidate' and result['ok'] and result['witnesses'][0]['inputs']=={}
    final=cli21.combine(st,abc_timeout=5);assert final['status']=='proved',final
