from netx.eco.care_joint import propose
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case


def test_four_independent_cuts_can_share_two_imports_at_cost_two(tmp_path):
    old='module top(a,b,c,d,e,f,g,h,p,q,y,z,u,v);input a,b,c,d,e,f,g,h,p,q;output y,z,u,v;and(y,a,b);and(z,c,d);and(u,e,f);and(v,g,h);endmodule'
    new=old.replace('and(y,a,b);and(z,c,d);and(u,e,f);and(v,g,h);','buf(y,p);buf(z,q);buf(u,p);buf(v,q);')
    c=case(tmp_path,old,new);r=propose(c,budget_s=20.,max_targets=8,max_cost=4,patterns_count=128)
    good=[p for p in r['candidates'] if p['cost']==2 and len(p['repairs'])>=4 and prove(c,p['patch_v'],5.)['status']=='proved']
    assert good,r
    assert not r['proof_admission'] and all(not p['whole_artifact_proved'] for p in good)
    assert len(r['library_priorities'])==len(r['library'])


def test_pair_phase_budget_can_stop_without_discarding_unary_library(tmp_path,monkeypatch):
    from netx.eco import care_pairs
    old='module top(a,b,y,z);input a,b;output y,z;xor(y,a,b);and(z,a,b);endmodule'
    c=case(tmp_path,old,old.replace('xor(','xnor('))
    original=care_pairs.discover
    def expired(*args,**kwargs):
        kwargs['deadline']=-1.;return original(*args,**kwargs)
    monkeypatch.setattr(care_pairs,'discover',expired)
    r=propose(c,budget_s=10.,patterns_count=128,max_cost=2)
    assert r['care_discovery']['paired_cuts']['pair_budget_exhausted'] and r['library'],r
    assert r['candidates'] and prove(c,r['candidates'][0]['patch_v'],5.)['status']=='proved'


def test_cli_mcp_candidate_bytes_stage_and_complete_raw_proof(tmp_path):
    import asyncio,copy,hashlib,json,os,subprocess,sys
    from pathlib import Path
    from tests.test_word_rewire import open_app
    app,sid=open_app(tmp_path);root=Path(__file__).resolve().parents[1];env=dict(os.environ,PYTHONPATH=str(root));before=copy.deepcopy(app.ledger.get(sid)[2]);args={'budget_s':10.,'patterns':128,'target_cap':64,'support_cap':64}
    call=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_care_joint','--args',json.dumps(args),'--timeout','30'],cwd=root,env=env,text=True,capture_output=True,check=True)
    cli=json.loads(call.stdout);assert cli['status']=='candidate' and app.ledger.get(sid)[2]==before
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        def unpack(v):return v.structuredContent or json.loads(v.content[0].text)
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                response=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'propose_care_joint','arguments':args,'timeout':30.}));assert response['status']=='candidate'
                text=unpack(await client.call_tool('inspect_evidence',{'evidence_id':response['evidence_id'],'field':'/candidates/0/patch_v'}))['text']
                assert app.ledger.get(sid)[2]==before
                await client.call_tool('invoke',{'session_id':sid,'operation':'propose_patch','arguments':{'verilog':text},'timeout':30.})
                checked=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.}))
                return response,checked,text
    response,checked,text=asyncio.run(run());assert checked['status']=='proved'
    a=app.ledger.evidence(cli['evidence_id']);b=app.ledger.evidence(response['evidence_id'])
    assert a['result']['candidates'][0]['artifact_sha256']==b['result']['candidates'][0]['artifact_sha256']==hashlib.sha256(text.encode()).hexdigest()
    assert a['status']==b['status']=='candidate' and not b['result']['proof_admission']
    assert app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']['raw_source']['status']=='proved'
