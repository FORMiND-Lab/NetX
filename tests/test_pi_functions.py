import pytest
from netx.eco.pi_functions import propose
from netx.eco.cut_dag import Library,emit
from netx.eco.constant_repair import _values
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case


def guarded_case(tmp_path):
    old='module top(payload,token,select,y,z,mirror);input [3:0] payload;input [1:0] token;input select;output y,z,mirror;wire dead0,dead1;xor(dead0,payload[0],payload[2]);and(dead1,payload[1],payload[3]);xor(y,token[0],payload[0]);and(z,token[1],payload[1]);xor(mirror,payload[2],payload[3]);endmodule'
    new=old.replace('wire dead0,dead1;','wire dead0,dead1,ns,m0,m1,a0,b0,a1,b1;not(ns,select);and(a0,select,token[0]);and(b0,ns,dead0);or(m0,a0,b0);and(a1,select,token[1]);and(b1,ns,dead1);or(m1,a1,b1);')
    new=new.replace('xor(y,token[0],payload[0]);and(z,token[1],payload[1]);','xor(y,m0,payload[0]);and(z,m1,payload[1]);')
    return case(tmp_path,old,new)


def rebuild(candidate):
    lib=Library();lib.nodes=[None]*(max(map(int,candidate['nodes']),default=-1)+1)
    for n,(kind,args) in candidate['nodes'].items():lib.nodes[int(n)]=(kind,tuple(tuple(v) for v in args))
    return lib


def test_pair_three_leaf_functions_recover_guarded_controls_and_old_pi_values(tmp_path):
    c=guarded_case(tmp_path);r=propose(c,budget_s=15.,pi_cap=3,patterns_count=256)
    good=[p for p in r['candidates'] if prove(c,p['patch_v'],5.)['status']=='proved'];assert good,r
    target=next(w for w in c.g1.in_words if w.name=='token')
    assert any(set(p['targets'])==set(target.bits) and p['cost']<=11 for p in good)
    assert not r['proof_admission'] and all(not p['whole_artifact_proved'] for p in good)
    for p in good:
        text,actual,cost=emit(c.g1,p['repairs'],rebuild(p));assert text==p['patch_v'] and cost==p['cost']
        assert all(_values(actual,v)==_values(c.r2,v) for v in r['counterexamples'])


def test_unknown_parsed_queries_never_admit_raw_artifacts(tmp_path,monkeypatch):
    c=guarded_case(tmp_path)
    monkeypatch.setattr('netx.eco.pi_functions.graph_probe',lambda *args,**kwargs:{'status':'unknown','proof_admission':False,'counterexample':None})
    r=propose(c,budget_s=10.,pi_cap=3,patterns_count=128)
    assert r['candidates'] and all(p['parsed_graph_check']['status']=='unknown' and not p['whole_artifact_proved'] for p in r['candidates'])
    assert not r['proof_admission']


def test_actual_counterexamples_refine_weak_samples_without_returning_known_false_patches(tmp_path,monkeypatch):
    from netx.domain.identity import digest
    old='module top(a,b,y);input a,b;output y;and(y,a,b);endmodule';c=case(tmp_path,old,old.replace('and(','xor('))
    def weak(words,count,seed=48071):
        rows=[{w.name:0 for w in words} for _ in range(count)];return rows,{'patterns':count,'assignments_sha256':digest(rows)}
    monkeypatch.setattr('netx.eco.pi_functions.patterns',weak)
    monkeypatch.setattr('netx.eco.pi_functions.differences',lambda *args,**kwargs:{'witnesses':[],'queries':[],'proof_admission':False,'status':'observed'})
    r=propose(c,budget_s=15.,pi_cap=2,patterns_count=128,max_refinements=4,function_cap=64,max_candidates=4)
    assert r['counterexamples'] and any(p['status']=='refuted' for p in r['graph_checks']),r
    assert r['candidates'] and any(prove(c,p['patch_v'],5.)['status']=='proved' for p in r['candidates']),r
    for p in r['candidates']:
        _,actual,_=emit(c.g1,p['repairs'],rebuild(p))
        assert all(_values(actual,v)==_values(c.r2,v) for v in r['counterexamples'])


def test_cli_and_live_mcp_select_exact_pi_function_artifact_then_prove(tmp_path):
    import asyncio,copy,hashlib,json,os,subprocess,sys
    from pathlib import Path
    from netx.application.service import Investigation
    c=guarded_case(tmp_path);root=Path(__file__).resolve().parents[1]
    app=Investigation(tmp_path/'workspace');sid=app.open({'path':str(tmp_path/'g1.v'),'task':'eco2021','golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')})['session_id'];before=copy.deepcopy(app.ledger.get(sid)[2])
    env=dict(os.environ,PYTHONPATH=str(root));args={'budget_s':10.,'pi_cap':3,'patterns':128,'max_candidates':2}
    call=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_pi_functions','--args',json.dumps(args),'--timeout','30'],cwd=root,env=env,text=True,capture_output=True,check=True)
    cli=json.loads(call.stdout);assert cli['status']=='candidate' and app.ledger.get(sid)[2]==before
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        def unpack(v):return v.structuredContent or json.loads(v.content[0].text)
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize();response=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'propose_pi_functions','arguments':args,'timeout':30.}));assert response['status']=='candidate'
                text=unpack(await client.call_tool('inspect_evidence',{'evidence_id':response['evidence_id'],'field':'/candidates/0/patch_v'}))['text']
                assert app.ledger.get(sid)[2]==before
                await client.call_tool('invoke',{'session_id':sid,'operation':'propose_patch','arguments':{'verilog':text},'timeout':30.})
                checked=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.}));return response,checked,text
    response,checked,text=asyncio.run(run());assert checked['status']=='proved'
    a=app.ledger.evidence(cli['evidence_id']);b=app.ledger.evidence(response['evidence_id'])
    assert a['result']['candidates'][0]['artifact_sha256']==b['result']['candidates'][0]['artifact_sha256']==hashlib.sha256(text.encode()).hexdigest()
    assert b['status']=='candidate' and not b['result']['proof_admission']
    assert app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']['raw_source']['status']=='proved'


@pytest.mark.parametrize('kwargs',[{'pi_cap':1},{'pair_cap':True},{'source_cap':7},{'completion_cap':0},{'max_refinements':17},{'budget_s':float('inf')}])
def test_pi_function_limits_are_checked_before_graph_access(kwargs):
    with pytest.raises(ValueError):propose(None,**kwargs)
