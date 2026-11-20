import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import pytest
from netx.application.service import Investigation
from netx.application import artifacts
from benchmarks.bound_mcp import create_server

GOOD='module top(input a,output y);assign y=a;endmodule\n'
BAD='module top(input a,output y);assign y=~a;endmodule\n'
SOURCE='module top(a,y);input a;output y;buf g(y,a);endmodule\n'
sha=lambda text:hashlib.sha256(text.encode()).hexdigest()


@pytest.fixture
def selected(tmp_path):
    case=tmp_path/'case';case.mkdir();(case/'top_primitive.v').write_text(SOURCE)
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(case/'top_primitive.v')})['session_id']
    # A compact application response cannot carry this RTL inline. The exact
    # immutable evidence, rather than that presentation, is the export source.
    text=GOOD+'//'+'padding'*24000+'\n'
    r=app.call({'session_id':sid,'operation':'check_artifact','arguments':{'verilog':text,'witnesses':{'y':'a'}},'timeout':30.})
    assert r['status']=='proved' and r['result']['omitted'],r
    root=tmp_path/'anonymous';work=root/'work';work.mkdir(parents=True)
    return app,sid,r['evidence_id'],text,work,case


def test_application_cli_and_production_mcp_select_exact_large_bytes(selected,tmp_path):
    from netx.server.mcp import create_server as production_server
    app,sid,eid,text,work,_=selected;before=app.ledger.get(sid)
    receipt=app.export_artifact(sid,eid,sha(text),work)
    assert receipt['status']=='observed' and not receipt['proof_admission'] and receipt['source_status']=='proved'
    assert receipt['files']['candidate.v']=={'bytes':len(text.encode()),'sha256':sha(text)}
    assert len(json.dumps(receipt))<2000 and (work/'candidate.v').read_text()==text
    hints=json.loads((work/'witnesses.json').read_text());assert hints=={'artifact_sha256':sha(text),'outputs':{'y':'a'}}
    # A later wrong proposal is not selected automatically in either direction.
    later=app.call({'session_id':sid,'operation':'check_artifact','arguments':{'verilog':BAD},'timeout':30.})
    assert later['status']=='refuted'
    unchanged=app.ledger.get(sid)
    r=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'export-artifact',sid,eid,sha(text),str(work)],capture_output=True,text=True,timeout=30)
    assert r.returncode==0,r.stdout+r.stderr
    assert json.loads(r.stdout)['source_evidence_id']==eid and (work/'candidate.v').read_text()==text
    async def exercise():
        disabled=production_server(app.ledger.root)
        assert 'export_artifact' not in {t.name for t in await disabled.list_tools()}
        enabled=production_server(app.ledger.root,artifact_directory=work)
        out=await enabled.call_tool('export_artifact',{'session_id':sid,'evidence_id':eid,'artifact_sha256':sha(text)})
        assert not getattr(out,'isError',False)
    asyncio.run(exercise());assert app.ledger.get(sid)==unchanged and unchanged[2]==before[2]
    assert (work/'candidate.v').read_text()==text


def test_selected_wrong_artifact_is_copied_as_observed_not_proved_and_stale_hints_removed(selected):
    app,sid,eid,text,work,_=selected;app.export_artifact(sid,eid,sha(text),work)
    wrong=app.call({'session_id':sid,'operation':'check_artifact','arguments':{'verilog':BAD},'timeout':30.})
    receipt=app.export_artifact(sid,wrong['evidence_id'],sha(BAD),work)
    assert receipt['status']=='observed' and receipt['source_status']=='refuted' and not receipt['proof_admission']
    assert (work/'candidate.v').read_text()==BAD and not (work/'witnesses.json').exists()


def test_foreign_evidence_hash_mismatch_and_changed_target_never_replace_file(selected,monkeypatch):
    app,sid,eid,text,work,case=selected;(work/'candidate.v').write_text('keep')
    foreign=app.open({'path':str(case/'top_primitive.v')})['session_id']
    for session,key,expected in [(foreign,eid,sha(text)),(sid,eid,'0'*64),(sid,eid,'../candidate.v')]:
        with pytest.raises(ValueError):app.export_artifact(session,key,expected,work)
        assert (work/'candidate.v').read_text()=='keep'
    monkeypatch.setattr(artifacts,'implementation_id',lambda:'changed')
    with pytest.raises(ValueError,match='changed'):app.export_artifact(sid,eid,sha(text),work)
    assert (work/'candidate.v').read_text()=='keep'


@pytest.mark.parametrize('kind',['file-link','directory-link','parent-link','fifo','directory'])
def test_materialization_cannot_follow_links_or_block_on_special_files(selected,tmp_path,kind):
    app,sid,eid,text,work,_=selected;external=tmp_path/'outside';external.mkdir();secret=external/'sentinel';secret.write_text('keep')
    destination=work
    if kind=='file-link':(work/'candidate.v').symlink_to(secret)
    elif kind=='directory-link':destination=work/'alias';destination.symlink_to(external,target_is_directory=True)
    elif kind=='parent-link':
        (external/'nested').mkdir();link=work/'alias';link.symlink_to(external,target_is_directory=True);destination=link/'nested'
    elif kind=='fifo':os.mkfifo(work/'candidate.v')
    else:(work/'candidate.v').mkdir()
    with pytest.raises((OSError,ValueError)):app.export_artifact(sid,eid,sha(text),destination)
    assert secret.read_text()=='keep' and not (external/'candidate.v').exists()
    assert not list(work.glob('.netx-export-*'))


def test_replace_hardlinked_slot_does_not_modify_other_name(selected,tmp_path):
    app,sid,eid,text,work,_=selected;secret=tmp_path/'secret';secret.write_text('keep');os.link(secret,work/'candidate.v')
    app.export_artifact(sid,eid,sha(text),work)
    assert secret.read_text()=='keep' and (work/'candidate.v').read_text()==text


def test_expiry_during_preparation_leaves_all_existing_files_unchanged(selected,monkeypatch):
    app,sid,eid,text,work,_=selected;(work/'candidate.v').write_text('old');(work/'witnesses.json').write_text('old hints')
    ticks=iter([1.,3.]);monkeypatch.setattr(artifacts.time,'time',lambda:next(ticks))
    with pytest.raises(ValueError,match='deadline'):app.export_artifact(sid,eid,sha(text),work,deadline=2.)
    assert (work/'candidate.v').read_text()=='old' and (work/'witnesses.json').read_text()=='old hints'
    assert not list(work.glob('.netx-export-*'))


def test_final_grader_checks_later_file_edit_instead_of_export_receipt(selected,tmp_path):
    from benchmarks.programming_grade import grade_final_rtl
    app,sid,eid,text,work,case=selected;app.export_artifact(sid,eid,sha(text),work)
    (work/'candidate.v').write_text(BAD);out=tmp_path/'grade';out.mkdir()
    verdict=grade_final_rtl(case,work.parent,out,10.)
    assert verdict['status']=='refuted' and verdict['artifact_sha256']==sha(BAD)
    assert verdict['witnesses']['status'].startswith('ignored-invalid:')


@pytest.mark.parametrize(('mode','bound','candidate','expected','seconds'), [
    ('partitioned', True, GOOD, 'proved', None),
    ('partitioned-extended', True, GOOD, 'proved', 300.),
    ('partitioned-extended', False, GOOD, 'proved', 5.),
    ('partitioned-extended', True, BAD, 'refuted', 300.),
])
def test_extended_grader_applies_budget_only_to_bound_hints(
    tmp_path, mode, bound, candidate, expected, seconds
):
    from benchmarks.agent_only import grade

    case = tmp_path/'case'
    case.mkdir()
    (case/'top_primitive.v').write_text(SOURCE)
    work = tmp_path/'anonymous'/'work'
    work.mkdir(parents=True)
    (work/'candidate.v').write_text(candidate)
    (work/'witnesses.json').write_text(json.dumps({
        'artifact_sha256': sha(candidate) if bound else '0'*64,
        'outputs': {'y': 'a'},
    }))
    output = tmp_path/'grade'
    output.mkdir()
    verdict = grade('reverse', case, work.parent, output, timeout=5., mode=mode)
    assert verdict['status'] == expected
    assert verdict['artifact_sha256'] == sha(candidate)
    assert verdict['witnesses'].get('backend_timeout_seconds') == seconds


def test_bound_export_is_optional_target_bound_before_deadline_and_atomic_strips_internal_hints(selected):
    app,sid,eid,text,work,_=selected
    # Use real ledger records for session/provider integrity; these hypotheses
    # carry no new proof claim. Atomic exports only the allowed PI hints.
    revision,target,state=app.ledger.get(sid);record=copy.deepcopy(app.ledger.evidence(eid))
    for key in ('evidence_id','session_id','revision','snapshot_digest'):record.pop(key)
    record['result']['verification_hints']={'artifact_sha256':sha(text),'outputs':{'y':'a'},'decomposition':{
        'schema':'netx.decomposition.v1','entries':[{'name':'p','bits':['y'],'expr':'a','component':{
            'instance_path':['word'],'output':'r','inputs':{'a':'d'}}}]}}
    fake=app.ledger.commit(sid,revision,state,record)
    async def exercise():
        assert 'export_artifact' not in {t.name for t in await create_server(app,sid,time.time()+60,'mixed').list_tools()}
        mixed=create_server(app,sid,time.time()+60,'mixed',artifact_directory=work)
        await mixed.call_tool('export_artifact',{'evidence_id':fake['evidence_id'],'artifact_sha256':sha(text)})
        assert 'decomposition' in json.loads((work/'witnesses.json').read_text())
        atomic=create_server(app,sid,time.time()+60,'atomic',artifact_directory=work)
        await atomic.call_tool('export_artifact',{'evidence_id':fake['evidence_id'],'artifact_sha256':sha(text)})
        assert 'decomposition' not in json.loads((work/'witnesses.json').read_text())
        expired=create_server(app,sid,time.time()-1,'mixed',artifact_directory=work)
        with pytest.raises(Exception,match='deadline'):
            await expired.call_tool('export_artifact',{'evidence_id':eid,'artifact_sha256':sha(text)})
        tool=next(t for t in await atomic.list_tools() if t.name=='export_artifact')
        assert 'directory' not in tool.inputSchema['properties']
    asyncio.run(exercise())


def test_eco_exports_exact_patch_only_with_no_reverse_hint_side_effects(tmp_path):
    root=Path(__file__).parents[1]/'benchmarks/iccad21/test01'
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(root/'g1.v'),'task':'eco2021','golden':str(root/'r2.v'),'old_spec':str(root/'r1.v')})['session_id']
    app.call({'session_id':sid,'operation':'rectify_all','arguments':{'budget_s':5.},'timeout':15.})
    r=app.call({'session_id':sid,'operation':'combine','arguments':{'abc_timeout':10.},'timeout':30.})
    assert r['status']=='proved',r
    text=app.ledger.evidence(r['evidence_id'])['result']['patch_v'];work=tmp_path/'work';work.mkdir();(work/'witnesses.json').write_text('unrelated reverse hints')
    result=app.export_artifact(sid,r['evidence_id'],sha(text),work)
    assert (work/'patch.v').read_text()==text and set(result['files'])=={'patch.v'}
    assert (work/'witnesses.json').read_text()=='unrelated reverse hints'
