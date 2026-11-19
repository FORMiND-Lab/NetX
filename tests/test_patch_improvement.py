import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import time
import pytest
from jsonschema import ValidationError
from netx.application.service import Investigation
from netx.application.artifacts import improvement_input
from netx.domain.patch_cost import eco_patch_cost
from netx.providers.patch_improvement import improve

OLD='module top(a,b,c,o);input a,b,c;output o;and g(o,a,b,c);endmodule'
NEW='module top(a,b,c,o);input a,b,c;output o;wire n;and g(n,b,c);or h(o,a,n);endmodule'
PATCH='module top_eco(a,b,c,o);input a,b,c;output o;wire n;and g(n,b,c);or h(o,a,n);endmodule'
WRONG="module top_eco(o);output o;buf g(o,1'b0);endmodule"
sha=lambda s:hashlib.sha256(s.encode()).hexdigest()


@pytest.fixture
def baseline(tmp_path):
    case=tmp_path/'case';case.mkdir()
    for n,t in [('g1.v',OLD),('r1.v',OLD),('r2.v',NEW)]:(case/n).write_text(t)
    app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(case/'g1.v'),'old_spec':str(case/'r1.v'),'golden':str(case/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30.})
    assert call('propose_patch',{'verilog':PATCH})['status']=='candidate'
    r=call('combine',{'abc_timeout':5.});assert r['status']=='proved',r
    full=app.ledger.evidence(r['evidence_id']);text=full['result']['patch_v'];assert eco_patch_cost(text)['cost']==5
    return app,sid,full,text,case


def test_strict_cost_reduction_changes_rectification_and_proves_actual_source_without_staging(baseline):
    app,sid,prior,text,_=baseline;before=app.ledger.get(sid)[2]
    r=app.call({'session_id':sid,'operation':'improve_patch','arguments':{'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text),'budget_s':10.,'abc_timeout':3.},'timeout':20.})
    assert r['status']=='proved',r
    q=r['result'];assert q['improvement']['improved'] and q['improvement']['original_cost']==5 and q['improvement']['selected_cost']==3
    assert q['improvement']['strict_cost_bound']==4 and eco_patch_cost(q['patch_v'])['cost']==3
    assert not q['staged'] and app.ledger.get(sid)[2]==before and app.ledger.evidence(prior['evidence_id'])==prior
    assert q['artifact_application']['status']==q['artifact_application']['raw_source']['status']=='proved'
    assert q['artifact_application']['raw_source']['artifact_sha256']==sha(q['patch_v']) and q['proof_reuse'] is None
    assert q['baseline_reference']['source_evidence_id']==prior['evidence_id']
    # Another call may explicitly select this exact improved record. A cost3
    # outcome remains no larger, even when no further hypothesis is proved.
    again=app.call({'session_id':sid,'operation':'improve_patch','arguments':{'evidence_id':r['evidence_id'],'artifact_sha256':sha(q['patch_v']),'budget_s':.01},'timeout':5.})
    assert again['status']=='proved' and again['result']['patch_v']==q['patch_v'] and not again['result']['improvement']['improved']
    assert again['result']['proof_reuse']['evidence_id']==r['evidence_id'] and app.ledger.get(sid)[2]==before


def test_shared_material_is_scoped_to_a_proved_incumbent(baseline):
    app,sid,prior,text,_=baseline
    before=app.ledger.get(sid)[2]
    record=app.call({'session_id':sid,'operation':'improve_patch','arguments':{
        'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text),
        'shared_material':True,'budget_s':10.,'abc_timeout':3.},'timeout':20.})
    assert record['status']=='proved' and app.ledger.get(sid)[2]==before
    result=record['result']
    attempt=result['improvement']['attempts'][0]
    assert attempt['mode']=='incumbent-material' and attempt['max_cost']==4
    assert attempt['search']['limits']['source_selection']=='explicit'
    assert attempt['search']['limits']['target_selection']=='explicit'
    assert result['improvement']['selected_source']=='incumbent-material'
    assert result['patch_cost_audit']['cost']==3 and result['artifact_application']['raw_source']['status']=='proved'
    assert result['artifact_application']['raw_source']['artifact_sha256']==sha(result['patch_v'])


@pytest.mark.parametrize('mode',['timeout','error','candidate-wrong','candidate-not-cheaper','bad-proof-sha','bad-proof-source'])
def test_unknown_or_wrong_search_results_cannot_replace_proved_baseline(baseline,monkeypatch,mode):
    import netx.providers.patch_improvement as provider
    app,sid,prior,text,case=baseline;_,selected=improvement_input(app.ledger,sid,prior['evidence_id'],sha(text));bounds=[]
    def runner(settings,seconds):
        bounds.append(settings['max_cost']);assert 0<seconds<10 and settings['max_cost']==4
        if mode=='timeout':return {'timeout':True,'reason':'owned child phase deadline'}
        if mode=='error':return {'error':'ProviderFailure','reason':'owned child failed'}
        return {'result':{'ok':True,'status':'candidate','patch_verilog':text if mode=='candidate-not-cheaper' else WRONG,'cost':0,'program_check':'claims proved'}}
    if mode.startswith('bad-proof'):
        fake=copy.deepcopy(selected['artifact_application']);fake['artifact_sha256']=sha(WRONG);fake['raw_source']['artifact_sha256']=sha(WRONG)
        if mode=='bad-proof-sha':fake['artifact_sha256']='0'*64
        else:fake['raw_source']['source_sha256']['g1.v']='0'*64
        monkeypatch.setattr(provider,'prove',lambda *a:fake)
    r=improve(case,selected,runner,budget_s=10.)
    assert bounds and r['status']=='proved' and r['patch_v']==text and not r['improvement']['improved']
    assert r['proof_reuse']['evidence_id']==prior['evidence_id'] and r['artifact_application']==prior['result']['artifact_application']
    assert r['patch_cost_audit']['cost']==5


def test_selector_and_proof_scope_rejected_before_any_worker_mutation(baseline,monkeypatch):
    app,sid,prior,text,case=baseline;before=app.ledger.get(sid)
    for args in [{'evidence_id':prior['evidence_id'],'artifact_sha256':'0'*64},
                 {'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text),'max_cost':999},
                 {'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text),'patch_v':WRONG}]:
        with pytest.raises((ValueError,ValidationError)):app.call({'session_id':sid,'operation':'improve_patch','arguments':args})
        assert app.ledger.get(sid)==before
    # A syntax-only candidate is not a whole-source certificate.
    c=app.call({'session_id':sid,'operation':'propose_patch','arguments':{'verilog':PATCH}})
    with pytest.raises(ValueError,match='complete original|no task RTL'):
        app.call({'session_id':sid,'operation':'improve_patch','arguments':{'evidence_id':c['evidence_id'],'artifact_sha256':sha(PATCH)}})
    # A real full proof from a different session is still not transferable by ID.
    foreign=app.open({'task':'eco2021','path':str(case/'g1.v'),'old_spec':str(case/'r1.v'),'golden':str(case/'r2.v')})['session_id']
    with pytest.raises(ValueError,match='bound target'):
        app.call({'session_id':foreign,'operation':'improve_patch','arguments':{'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text)}})


def test_outer_timeout_keeps_original_evidence_and_staged_state(baseline):
    app,sid,prior,text,_=baseline;before=app.ledger.get(sid)[2]
    r=app.call({'session_id':sid,'operation':'improve_patch','arguments':{'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text),'budget_s':60.},'timeout':.001})
    assert r['status']=='unknown' and app.ledger.get(sid)[2]==before and app.ledger.evidence(prior['evidence_id'])==prior


def test_real_stdio_mcp_discovers_and_improves_by_only_evidence_id_and_sha(baseline,tmp_path):
    import sys
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    app,sid,prior,text,_=baseline;work=tmp_path/'work';work.mkdir()
    async def run():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(app.ledger.root),PYTHONPATH=str(Path(__file__).parents[1]),NETX_ARTIFACT_DIRECTORY=str(work)))
        def value(r):assert not r.isError;return r.structuredContent or json.loads(r.content[0].text)
        async with stdio_client(params) as (rd,wr):
            async with ClientSession(rd,wr) as client:
                await client.initialize();spec=value(await client.call_tool('operations',{'session_id':sid}))['improve_patch']['schema']
                assert set(spec['required'])=={'evidence_id','artifact_sha256'} and 'max_cost' not in spec['properties']
                r=value(await client.call_tool('invoke',{'session_id':sid,'operation':'improve_patch','arguments':{'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text),'budget_s':10.,'abc_timeout':3.},'timeout':20.}))
                assert r['status']=='proved' and r['result']['improvement']['selected_cost']==3
                patch=r['result']['patch_v'];receipt=value(await client.call_tool('export_artifact',{'session_id':sid,'evidence_id':r['evidence_id'],'artifact_sha256':sha(patch)}));assert receipt['status']=='observed' and (work/'patch.v').read_text()==patch
    asyncio.run(run())


@pytest.mark.parametrize('fault',['graph-hash','raw-hash','raw-source','raw-status'])
def test_authenticated_record_still_requires_exact_complete_source_certificate(baseline,fault):
    app,sid,prior,text,_=baseline;revision,_,state=app.ledger.get(sid)
    doc=copy.deepcopy(prior)
    for k in ('evidence_id','session_id','revision','snapshot_digest'):doc.pop(k)
    proof=doc['result']['artifact_application']
    if fault=='graph-hash':proof['artifact_sha256']='0'*64
    elif fault=='raw-hash':proof['raw_source']['artifact_sha256']='0'*64
    elif fault=='raw-source':proof['raw_source']['source_sha256']['g1.v']='0'*64
    else:proof['raw_source']['status']='unknown'
    record=app.ledger.commit(sid,revision,state,doc);before=app.ledger.get(sid)
    with pytest.raises(ValueError,match='complete original'):
        app.call({'session_id':sid,'operation':'improve_patch','arguments':{'evidence_id':record['evidence_id'],'artifact_sha256':sha(text)}})
    assert app.ledger.get(sid)==before


def test_real_cost_is_recomputed_and_selected_old_proof_ignores_later_bad_staging(baseline):
    app,sid,prior,text,_=baseline;revision,_,state=app.ledger.get(sid)
    doc=copy.deepcopy(prior)
    for k in ('evidence_id','session_id','revision','snapshot_digest'):doc.pop(k)
    doc['result']['patch_cost_audit']['cost']=999  # A report field is not the objective oracle.
    altered=app.ledger.commit(sid,revision,state,doc)
    app.call({'session_id':sid,'operation':'propose_patch','arguments':{'verilog':WRONG}})
    staged=app.ledger.get(sid)[2]
    result=app.call({'session_id':sid,'operation':'improve_patch','arguments':{
        'evidence_id':altered['evidence_id'],'artifact_sha256':sha(text),'budget_s':10.,'abc_timeout':3.},'timeout':20.})
    assert result['status']=='proved' and result['result']['improvement']['original_cost']==5 and result['result']['improvement']['strict_cost_bound']==4
    assert result['result']['improvement']['selected_cost']==3 and app.ledger.get(sid)[2]==staged


def test_new_candidate_proof_on_different_source_cannot_rebind_incumbent_certificate(baseline):
    app,sid,prior,text,case=baseline;_,selected=improvement_input(app.ledger,sid,prior['evidence_id'],sha(text))
    # Exercise the provider directly with changed files: the copied incumbent
    # certificate still binds the original target, regardless of current paths.
    (case/'r2.v').write_text("module top(a,b,c,o);input a,b,c;output o;buf g(o,1'b0);endmodule")
    def runner(*a):return {'result':{'ok':True,'patch_verilog':WRONG}}
    result=improve(case,selected,runner,budget_s=10.,abc_timeout=3.)
    assert result['status']=='proved' and result['patch_v']==text and not result['improvement']['improved']
    trials=result['improvement']['attempts'];assert trials and trials[0]['artifact_application']['status']=='proved'
    assert trials[0]['artifact_application']['raw_source']['source_sha256']!=selected['artifact_application']['raw_source']['source_sha256']


def test_focused_improvement_trace_is_paged_without_hiding_selected_proof_or_costs():
    from netx.application.presentation import focused_view,result_field,field_text
    from netx.domain.identity import digest
    report={'status':'proved','result':{'patch_v':PATCH,'artifact_application':{'status':'proved','scope':'all original outputs'},
        'improvement':{'improved':False,'original_cost':5,'selected_cost':5,'attempts':[{'status':'unknown','reason':'x'*5000}]}}}
    report['evidence_id']=digest(report);view=focused_view(report);ref=view['result']['improvement']['attempts']
    assert ref['omitted'] and ref['field']=='/improvement/attempts' and ref['nested_status_counts']=={'unknown':1}
    assert view['result']['artifact_application']==report['result']['artifact_application']
    assert view['result']['improvement']['selected_cost']==5 and not view['result']['improvement']['improved']
    assert sha(field_text(result_field(report['result'],ref['field'])))==ref['text_sha256']


def test_real_cli_improves_the_same_authenticated_selected_bytes(baseline):
    import subprocess,sys
    app,sid,prior,text,_=baseline
    args={'evidence_id':prior['evidence_id'],'artifact_sha256':sha(text),'budget_s':10.,'abc_timeout':3.}
    result=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'improve_patch','--args',json.dumps(args),'--timeout','20'],capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
    record=json.loads(result.stdout);assert record['status']=='proved' and record['result']['improvement']['selected_cost']==3
    assert record['result']['baseline_reference']['source_evidence_id']==prior['evidence_id']
