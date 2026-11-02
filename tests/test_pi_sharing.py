import pytest
from netx.eco.pi_sharing import propose
from netx.providers.eco_proof import prove
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.patch_artifact import apply
from netx.eco.constant_repair import _values
from tests.test_npn_rewire import case


def many_cuts(tmp_path):
    old='module top(u,v,p,y,guard);input u,v;input [4:0] p;output [4:0] y;output guard;buf(y[0],p[0]);buf(y[1],p[1]);buf(y[2],p[2]);buf(y[3],p[3]);buf(y[4],p[4]);xor(guard,u,v);endmodule'
    new=old.replace('buf(y[0],p[0]);buf(y[1],p[1]);buf(y[2],p[2]);buf(y[3],p[3]);buf(y[4],p[4]);','buf(y[0],u);not(y[1],v);not(y[2],u);buf(y[3],v);not(y[4],u);')
    return case(tmp_path,old,new)


def test_at_least_five_sites_share_two_raw_imports_in_both_phases(tmp_path):
    c=many_cuts(tmp_path);r=propose(c,budget_s=15.)
    assert r['status']=='candidate',r
    p=r['candidates'][0];assert p['cost']==2 and p['rewires']>=5
    assert {o['kind'] for o in p['repairs']} >= {'buf','not'}
    assert len({n for o in p['repairs'] for n in o['inputs']})==2
    assert r['sampled_lower_bound']==1
    assert eco_patch_cost(p['patch_v'])['cost']==2
    assert prove(c,p['patch_v'],5.)['status']=='proved'
    assert not r['proof_admission'] and not p['whole_artifact_proved']


def test_joint_pi_swap_preserves_raw_old_pi_namespace_and_equal_output(tmp_path):
    old='module top(u,v,c,d,y,z,guard);input u,v,c,d;output y,z,guard;and(y,u,c);or(z,v,d);xor(guard,c,d);endmodule'
    new=old.replace('and(y,u,c);or(z,v,d);','and(y,v,c);or(z,u,d);')
    c=case(tmp_path,old,new);r=propose(c,budget_s=15.);assert r['status']=='candidate',r
    p=r['candidates'][0];assert p['cost']==2
    assert prove(c,p['patch_v'],5.)['status']=='proved'
    actual=apply(c.g1,p['patch_v'])
    for v in range(16):
        inputs={w.name:v>>i&1 for i,w in enumerate(c.g1.in_words)}
        assert _values(actual,inputs)==_values(c.r2,inputs)


def test_no_complement_control_exhausts_same_finite_raw_pi_family(tmp_path):
    c=many_cuts(tmp_path);r=propose(c,budget_s=15.,complements=False)
    assert r['status']=='unknown' and not r['candidates'],r
    assert r['sampled_lower_bound']==2 and not r['proof_admission']


def test_unknown_native_queries_do_not_establish_lower_bounds_and_close(tmp_path,monkeypatch):
    from netx.eco import pi_sharing as engine
    native=engine.SatSolver;created=[]
    class Unknown:
        def __init__(self,*args,**kwargs):self.s=native(*args,**kwargs);self.closed=False;created.append(self)
        def __getattr__(self,n):return getattr(self.s,n)
        def solve(self,*args,**kwargs):return None
        def close(self):self.closed=True;self.s.close()
    monkeypatch.setattr(engine,'SatSolver',Unknown)
    r=propose(many_cuts(tmp_path),budget_s=15.,seed_checks=0)
    assert r['status']=='unknown' and r['sampled_lower_bound']==0
    assert r['unresolved_cost_bounds']==[1,2] and all(s.closed for s in created)


@pytest.mark.parametrize('kwargs',[{'target_cap':0},{'source_cap':257},{'max_cost':3},{'max_iterations':True},{'seed_checks':33},{'complements':1},{'budget_s':float('nan')}])
def test_limits_are_checked_before_graph_access(kwargs):
    with pytest.raises(ValueError):propose(None,**kwargs)


def test_cli_and_live_mcp_select_exact_shared_pi_artifact_then_prove(tmp_path):
    import asyncio,copy,hashlib,json,os,subprocess,sys
    from pathlib import Path
    from netx.application.service import Investigation
    c=many_cuts(tmp_path);root=Path(__file__).resolve().parents[1]
    app=Investigation(tmp_path/'workspace');sid=app.open({'path':str(tmp_path/'g1.v'),'task':'eco2021','golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')})['session_id'];before=copy.deepcopy(app.ledger.get(sid)[2])
    env=dict(os.environ,PYTHONPATH=str(root));args={'budget_s':10.,'source_cap':7}
    call=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_pi_sharing','--args',json.dumps(args),'--timeout','30'],cwd=root,env=env,text=True,capture_output=True,check=True)
    cli=json.loads(call.stdout);assert cli['status']=='candidate' and app.ledger.get(sid)[2]==before
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        def unpack(v):return v.structuredContent or json.loads(v.content[0].text)
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize();response=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'propose_pi_sharing','arguments':args,'timeout':30.}));assert response['status']=='candidate'
                text=unpack(await client.call_tool('inspect_evidence',{'evidence_id':response['evidence_id'],'field':'/candidates/0/patch_v'}))['text']
                assert app.ledger.get(sid)[2]==before
                await client.call_tool('invoke',{'session_id':sid,'operation':'propose_patch','arguments':{'verilog':text},'timeout':30.})
                checked=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.}));return response,checked,text
    response,checked,text=asyncio.run(run());assert checked['status']=='proved'
    a=app.ledger.evidence(cli['evidence_id']);b=app.ledger.evidence(response['evidence_id'])
    assert a['result']['candidates'][0]['artifact_sha256']==b['result']['candidates'][0]['artifact_sha256']==hashlib.sha256(text.encode()).hexdigest()
    assert b['status']=='candidate' and not b['result']['proof_admission']
    assert app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']['raw_source']['status']=='proved'



def test_no_input_opposite_constants_share_one_physical_literal(tmp_path):
    old="module top(y,z);output y,z;buf(y,1'b0);buf(z,1'b0);endmodule"
    c=case(tmp_path,old,old.replace("buf(z,1'b0)","buf(z,1'b1)"))
    r=propose(c,budget_s=10.,max_cost=1);assert r['status']=='candidate',r
    p=r['candidates'][0];assert p['cost']==1 and prove(c,p['patch_v'],5.)['status']=='proved'
    assert r['sources']==[] and not r['proof_admission']
