import asyncio,copy,hashlib,json,os,subprocess,sys
from pathlib import Path
import pytest
from netx.eco.npn_joint import propose,_copy_option
from netx.eco.iccad21 import Case2021
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case,MUX_A,MUX_B,open_app


def test_global_npn_joins_more_than_eight_independent_repairs(tmp_path):
    old='module top(a,y);input [11:0] a;output [11:0] y;'+''.join(f'buf(y[{i}],a[{i}]);' for i in range(12))+'endmodule'
    new=old.replace('buf(','not(');c=case(tmp_path,old,new)
    r=propose(c,budget_s=20.,max_targets=12,max_cost=12,max_iterations=64,donor_cap=0)
    assert r['status']=='candidate',r
    p=r['candidates'][0];assert p['rewires']==12 and p['cost']==12 and not r['proof_admission'] and not p['whole_artifact_proved']
    assert prove(c,p['patch_v'],5.)['status']=='proved'
    bounded=propose(c,budget_s=20.,max_targets=8,max_cost=12,max_iterations=64,donor_cap=0)
    assert bounded['status']=='unknown' and not bounded['candidates']


def test_real_npn_library_joint_mux_proves_actual_scalar_patch(tmp_path):
    c=case(tmp_path,MUX_A,MUX_B);r=propose(c,budget_s=20.,max_cost=8,max_iterations=96)
    assert r['status']=='candidate',r
    p=r['candidates'][0];assert p['cost']<=2 and hashlib.sha256(p['patch_v'].encode()).hexdigest()==p['artifact_sha256']
    assert prove(c,p['patch_v'],5.)['status']=='proved'


def fake_library(monkeypatch,entries):
    def fake(case,**kwargs):
        names={v:k for k,v in case.g1.net_names.items()}
        for target,source,inv in entries:kwargs['_collect'](names[target],0,0,[('old',names[source],inv)],{})
        return {'status':'unknown','reason':'test supplies finite options','statistics':{}}
    monkeypatch.setattr('netx.eco.npn_joint.structural',fake)


def test_global_verifier_does_not_treat_repaired_old_drivers_as_raw_invariants(tmp_path,monkeypatch):
    old='module top(a,b,y,q);input a,b;output y,q;wire x;and(x,a,b);buf(y,x);buf(q,a);endmodule'
    new='module top(a,b,y,q);input a,b;output y,q;wire x;and(x,a,b);not(y,x);buf(q,a);endmodule'
    c=case(tmp_path,old,new)
    # Inverting a seems useful for y in raw G1 but also changes x and q. No
    # combination of this lone option satisfies the actual all-output circuit.
    fake_library(monkeypatch,[('a','a',1)])
    r=propose(c,budget_s=5.,max_cost=2)
    assert r['status']=='unknown' and not r['candidates']
    fake_library(monkeypatch,[('a','a',1),('y','x',1)])
    r=propose(c,budget_s=5.,max_cost=2)
    assert r['status']=='candidate' and prove(c,r['candidates'][0]['patch_v'],5.)['status']=='proved'
    assert r['candidates'][0]['repairs']==[{'target':next(n for n,v in c.g1.net_names.items() if v=='y'),'kind':'not','inputs':[next(n for n,v in c.g1.net_names.items() if v=='x')],'inverted':[False]}]


def test_cyclic_old_driver_option_is_rejected_before_programmed_unsat(tmp_path,monkeypatch):
    old='module top(a,y);input a;output y;wire x;buf(x,a);buf(y,x);endmodule'
    new='module top(a,y);input a;output y;not(y,a);endmodule';c=case(tmp_path,old,new)
    fake_library(monkeypatch,[('a','x',0)])
    blocked=propose(c,budget_s=5.,max_cost=1)
    assert blocked['status']=='unknown' and blocked['statistics']['invalid_selected_graphs']>0
    fake_library(monkeypatch,[('a','x',0),('y','a',1)])
    r=propose(c,budget_s=5.,max_cost=1)
    assert r['status']=='candidate' and prove(c,r['candidates'][0]['patch_v'],5.)['status']=='proved'
    assert all(p['kind']!='buf' for p in r['candidates'][0]['repairs'])


def test_revised_binary_with_input_and_output_phase_uses_exact_old_sources(tmp_path):
    old='module top(a,b,y);input a,b;output y;and(y,a,b);endmodule'
    new='module top(a,b,y);input a,b;output y;wire x;not(x,a);and(y,x,b);endmodule';c=case(tmp_path,old,new)
    an={v:k for k,v in c.g1.net_names.items()};bn={v:k for k,v in c.r2.net_names.items()}
    opt=_copy_option(an['y'],bn['y'],1,{bn['x']:(an['a'],True),bn['b']:(an['b'],False)},c.r2)
    assert opt=={'target':an['y'],'kind':'nand','inputs':[an['a'],an['b']],'inverted':[True,False]}
    from netx.eco.joint_resubstitution import _patch
    target=case(tmp_path,old,new.replace('and(y,','nand(y,'))
    assert prove(target,_patch(c.g1,[opt])[0],5.)['status']=='proved'
    assert _copy_option(an['y'],bn['y'],0,{},c.r2) is None


@pytest.mark.parametrize('changes',[{'max_targets':0},{'max_targets':257},{'max_cost':129},{'max_iterations':513},{'budget_s':float('nan')},{'budget_s':True}])
def test_invalid_joint_limits_rejected(tmp_path,changes):
    c=case(tmp_path,MUX_A,MUX_B)
    with pytest.raises(ValueError):propose(c,**changes)


def test_raw_constant_frontier_is_encoded_as_a_literal_not_an_import(tmp_path):
    old="module top(a,y);input a;output y;wire c;buf(c,1'b0);buf(y,a);endmodule"
    new="module top(a,y);input a;output y;wire c;buf(c,1'b0);or(y,a,c);endmodule"
    c=case(tmp_path,old,new);r=propose(c,budget_s=5.,max_cost=2)
    assert r['status'] in ('unknown','candidate')
    if r['candidates']:assert prove(c,r['candidates'][0]['patch_v'],5.)['status']=='proved'
    assert all(n in set(c.g1.pis)|set(c.g1.driver_map()) for o in r['library'] for n in o['inputs'])


def test_joint_application_candidate_is_immutable_then_explicitly_proved(tmp_path):
    app,sid=open_app(tmp_path);before=copy.deepcopy(app.ledger.get(sid)[2])
    response=app.call({'session_id':sid,'operation':'propose_npn_joint','arguments':{'budget_s':10.,'max_cost':8},'timeout':30.})
    assert response['status']=='candidate' and app.ledger.get(sid)[2]==before
    record=app.ledger.evidence(response['evidence_id']);assert not record['result']['proof_admission']
    p=record['result']['candidates'][0];assert not p['whole_artifact_proved']
    app.call({'session_id':sid,'operation':'propose_patch','arguments':{'verilog':p['patch_v']},'timeout':30.})
    checked=app.call({'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.})
    assert checked['status']=='proved'
    assert app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']['raw_source']['status']=='proved'
    assert app.ledger.evidence(response['evidence_id'])==record


def test_joint_cli_and_live_mcp_return_same_unadmitted_artifact(tmp_path):
    app,sid=open_app(tmp_path);root=Path(__file__).resolve().parents[1];env=dict(os.environ,PYTHONPATH=str(root));before=copy.deepcopy(app.ledger.get(sid)[2]);args={'budget_s':10.,'max_cost':8}
    r=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_npn_joint','--args',json.dumps(args),'--timeout','30'],cwd=root,env=env,text=True,capture_output=True,check=True)
    cli=json.loads(r.stdout);assert cli['status']=='candidate'
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                value=await client.call_tool('invoke',{'session_id':sid,'operation':'propose_npn_joint','arguments':args,'timeout':30.})
                return value.structuredContent or json.loads(value.content[0].text)
    mcp=asyncio.run(run());assert mcp['status']=='candidate'
    a=app.ledger.evidence(cli['evidence_id']);b=app.ledger.evidence(mcp['evidence_id'])
    assert a['result']['candidates'][0]['artifact_sha256']==b['result']['candidates'][0]['artifact_sha256']
    assert app.ledger.get(sid)[2]==before
