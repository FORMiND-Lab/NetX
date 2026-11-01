from pathlib import Path
from itertools import product
import asyncio,copy,hashlib,json,os,subprocess,sys
import pytest
from netx.eco.cut_joint import propose
from netx.eco.iccad21 import Case2021
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case,MUX_A,MUX_B,open_app


def test_multilevel_cut_functions_can_use_the_retained_original_output_driver(tmp_path):
    old='module top(a,b,c,y);input a,b,c;output y;and(y,a,b);endmodule';c=case(tmp_path,old,MUX_A)
    r=propose(c,budget_s=10.,max_cost=8,max_iterations=96,donor_cap=0)
    assert r['status']=='candidate' and not r['proof_admission'],r
    good=[p for p in r['candidates'] if prove(c,p['patch_v'],5.)['status']=='proved']
    assert good and min(p['cost'] for p in good)<=5,r
    assert any(len(o['nodes'])>=2 for o in r['library'])
    assert all(not p['whole_artifact_proved'] for p in r['candidates'])


def test_cut_joint_keeps_initially_equal_public_outputs_in_the_miter(tmp_path):
    old=MUX_A.replace('c,y);','c,y,q);').replace('output y;','output y,q;buf(q,a);')
    new=MUX_B.replace('c,y);','c,y,q);').replace('output y;','output y,q;buf(q,a);');c=case(tmp_path,old,new)
    r=propose(c,budget_s=10.,max_cost=8,max_iterations=128)
    assert r['status']=='candidate',r
    assert all(prove(c,p['patch_v'],5.)['status']=='proved' for p in r['candidates'])


def test_more_than_eight_global_repairs_with_truth_dag_and_fair_root_slices(tmp_path):
    old='module top(a,y);input [11:0] a;output [11:0] y;'+''.join(f'buf(y[{i}],a[{i}]);' for i in range(12))+'endmodule';c=case(tmp_path,old,old.replace('buf(','not('))
    r=propose(c,budget_s=15.,max_targets=12,max_cost=16,max_iterations=96,donor_cap=0,max_pairs=120)
    assert r['status']=='candidate',r
    p=r['candidates'][0];assert p['cost']==12 and p['rewires']==12 and prove(c,p['patch_v'],5.)['status']=='proved'
    stats=r['statistics']['discovery']['statistics'];assert stats['fair_root_allocation'] and len(stats['root_pair_limits'])==12 and stats['pairs_expanded']<=120


def test_unknown_native_queries_do_not_establish_lower_bounds_or_candidates(tmp_path,monkeypatch):
    c=case(tmp_path,MUX_A,MUX_B)
    monkeypatch.setattr('netx.eco.cut_joint.SatSolver.solve',lambda self,*a,**kw:None)
    r=propose(c,budget_s=10.,max_cost=8)
    assert r['status']=='unknown' and not r['candidates'] and r['statistics']['proved_sampled_lower_bound']==0
    assert r['statistics']['unresolved_cost_bounds']==[1,2,4,8]


@pytest.mark.parametrize('changes',[{'max_targets':0},{'max_cost':129},{'max_iterations':513},{'budget_s':float('nan')},{'budget_s':True},{'conflicts':0},{'fair_roots':1},{'cut_cap':1},{'max_pairs':0},{'max_candidates':9},{'new_refs':1},{'path_clauses':'yes'}])
def test_invalid_cut_joint_bounds_rejected(tmp_path,changes):
    c=case(tmp_path,MUX_A,MUX_B)
    with pytest.raises(ValueError):propose(c,**changes)


def test_cut_application_keeps_candidate_record_and_solution_separate(tmp_path):
    app,sid=open_app(tmp_path);before=copy.deepcopy(app.ledger.get(sid)[2]);args={'budget_s':10.,'max_cost':8,'fair_roots':True}
    result=app.call({'session_id':sid,'operation':'propose_cut_joint','arguments':args,'timeout':30.});assert result['status']=='candidate'
    record=app.ledger.evidence(result['evidence_id']);assert not record['result']['proof_admission'] and app.ledger.get(sid)[2]==before
    chosen=record['result']['candidates'][0]
    app.call({'session_id':sid,'operation':'propose_patch','arguments':{'verilog':chosen['patch_v']},'timeout':30.})
    checked=app.call({'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.})
    assert checked['status']=='proved'
    assert app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']['raw_source']['status']=='proved'
    assert app.ledger.evidence(result['evidence_id'])==record


def test_cut_cli_and_live_mcp_share_candidate_identity_and_do_not_stage(tmp_path):
    app,sid=open_app(tmp_path);root=Path(__file__).resolve().parents[1];env=dict(os.environ,PYTHONPATH=str(root));before=copy.deepcopy(app.ledger.get(sid)[2]);args={'budget_s':10.,'max_cost':8,'fair_roots':True}
    r=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_cut_joint','--args',json.dumps(args),'--timeout','30'],cwd=root,env=env,text=True,capture_output=True,check=True);cli=json.loads(r.stdout);assert cli['status']=='candidate'
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                value=await client.call_tool('invoke',{'session_id':sid,'operation':'propose_cut_joint','arguments':args,'timeout':30.})
                return value.structuredContent or json.loads(value.content[0].text)
    mcp=asyncio.run(run());assert mcp['status']=='candidate'
    a=app.ledger.evidence(cli['evidence_id']);b=app.ledger.evidence(mcp['evidence_id'])
    assert [p['artifact_sha256'] for p in a['result']['candidates']]==[p['artifact_sha256'] for p in b['result']['candidates']]
    assert app.ledger.get(sid)[2]==before


def test_explicit_old_only_and_new_reference_modes_both_return_provable_candidates(tmp_path):
    old='module top(a,b,c,y);input a,b,c;output y;and(y,a,b);endmodule';c=case(tmp_path,old,MUX_A)
    for enabled in [False,True]:
        r=propose(c,budget_s=10.,max_cost=8,max_iterations=128,new_refs=enabled,path_clauses=True)
        assert r['status']=='candidate',r
        assert prove(c,r['candidates'][0]['patch_v'],5.)['status']=='proved'
        assert r['limits']['new_refs'] is enabled
        if not enabled:assert all(not o['new_inputs'] for o in r['library'])
