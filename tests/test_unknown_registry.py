import asyncio
import base64
import json
from concurrent.futures import ThreadPoolExecutor
import pytest
from netx.application.service import Investigation
from netx.application.ledger import Conflict
from netx.domain.identity import digest
from netx.domain.unknowns import qualifies


@pytest.fixture
def app(tmp_path):
    app=Investigation(tmp_path/'db');files={'netlist.v':base64.b64encode(b'test circuit').decode()}
    app.ledger.create('s',{'task':'reverse','target_digest':digest(files),'files':files})
    return app


def observation(app,status='unknown',args=None,state=None,proof_key=None,sid='s'):
    rev,target,current=app.ledger.get(sid)
    result={'status':'equiv' if status=='proved' else status}
    if proof_key:result['proof_key']=proof_key
    return app.ledger.commit(sid,rev,current if state is None else state,{
        'operation':'check','arguments':args or {'po':'y','expr':'a+b'},'status':status,'result':result,
        'target_digest':target['target_digest'],'provider':{'id':'netx-reverse','implementation':'frozen','tools':{}},
        'scope':{'state_digest':digest(current)},'reason':None})


def record(app,question='  Is sum\n equivalent?  ',anchor=None,**kw):
    return app.record_unknown('s',dict(question=question,domain='arithmetic',anchor_evidence_id=anchor,**kw))['unknown']


def update(app,current,status='investigating',**kw):
    return app.update_unknown('s',dict(unknown_id=current['unknown_id'],expected_revision=current['revision'],status=status,**kw))


def test_scoped_resolution_survives_restart_without_rewriting_failure_or_state(app,tmp_path):
    original=observation(app);u=record(app,anchor=original['evidence_id']);before=app.ledger.get('s')[2]
    proof=observation(app,'proved');resolved=update(app,u,'resolved',supporting_evidence_ids=[proof['evidence_id']],
        resolution={'disposition':'verified','rationale':'Same operation and input state proved','evidence_ids':[proof['evidence_id']]})
    assert resolved['unknown']['status']=='resolved' and resolved['evidence']['status']=='observed' and not resolved['proof_admission']
    assert app.ledger.get('s')[2]==before and app.ledger.evidence(original['evidence_id'])==original
    reopened=Investigation(app.ledger.root);page=reopened.ledger.unknown_registry('s',history=True)
    assert len(page['items'])==2 and page['items'][1]['previous_revision_digest']==u['revision_digest']
    assert reopened.ledger.unknowns('s')[0]['status']=='unresolved-at-observation'
    out=tmp_path/'bundle.json';reopened.export('s',out);bundle=json.loads(out.read_text())
    assert len(bundle['unknown_registry'])==2 and len(bundle['records'])==bundle['revision']==4
    assert bundle['records'][0]==original and not reopened.ledger.proved_checks('s')


def test_semantic_check_key_allows_same_claim_after_unrelated_state_change(app):
    anchor=observation(app,proof_key='a'*64);u=record(app,anchor=anchor['evidence_id'])
    observation(app,state={'unrelated':1});proof=observation(app,'proved',proof_key='a'*64)
    assert qualifies(anchor,proof)
    assert update(app,u,'resolved',supporting_evidence_ids=[proof['evidence_id']],
        resolution={'disposition':'verified','rationale':'Identical semantic proof key','evidence_ids':[proof['evidence_id']]})['unknown']['status']=='resolved'


@pytest.mark.parametrize('change',['unknown','different-args','different-state','different-provider','different-key','contradiction','no-anchor','no-support'])
def test_unrelated_or_insufficient_evidence_cannot_verify(app,change):
    anchor=observation(app,proof_key='a'*64 if change=='different-key' else None)
    if change=='different-state':observation(app,state={'focus':'different'})
    proof=observation(app,'unknown' if change=='unknown' else 'proved',
        args={'po':'z','expr':'a+b'} if change=='different-args' else None,
        proof_key='b'*64 if change=='different-key' else None)
    if change=='different-provider':
        assert not qualifies(anchor,{**proof,'provider':{'id':'different','implementation':'other','tools':{}}})
        return
    u=record(app,anchor=None if change=='no-anchor' else anchor['evidence_id']);rev=app.ledger.get('s')[0]
    with pytest.raises(ValueError):update(app,u,'resolved',
        supporting_evidence_ids=[] if change=='no-support' else [proof['evidence_id']],
        contradicting_evidence_ids=[anchor['evidence_id']] if change=='contradiction' else [],
        resolution={'disposition':'verified','rationale':'Claimed solved','evidence_ids':[proof['evidence_id']]})
    assert app.ledger.get('s')[0]==rev and app.ledger.unknown_registry('s')['total']==1


def test_cross_session_same_target_and_missing_evidence_rejected(app):
    _,target,_=app.ledger.get('s');app.ledger.create('other',target)
    other=observation(app,'proved',sid='other');before=app.ledger.get('s')[0]
    for key in [other['evidence_id'],'f'*64]:
        with pytest.raises(ValueError):record(app,supporting_evidence_ids=[key])
    assert app.ledger.get('s')[0]==before and app.ledger.unknown_registry('s')['total']==0


def test_dependency_cycles_missing_nodes_and_self_links_rollback(app):
    a=record(app,'A');b=record(app,'B',relationships=[{'type':'depends-on','unknown_id':a['unknown_id']}])
    before=app.ledger.get('s')[0]
    for key in [a['unknown_id'],b['unknown_id'],'f'*64]:
        with pytest.raises(ValueError):update(app,a,relationships=[{'type':'depends-on','unknown_id':key}])
    assert app.ledger.get('s')[0]==before
    # Historical edge removal permits a later reverse edge without a cycle.
    b2=update(app,b)['unknown'];update(app,a,relationships=[{'type':'depends-on','unknown_id':b2['unknown_id']}])
    assert app.ledger.unknown_registry('s',history=True)['total']==4


def test_normalized_identity_conflicts_and_concurrent_updates_are_atomic(app):
    u=record(app);rev=app.ledger.get('s')[0]
    with pytest.raises(Conflict):record(app,'Is sum equivalent?')
    assert app.ledger.get('s')[0]==rev
    def change(_):
        try:update(app,u);return 'ok'
        except Conflict:return 'conflict'
    with ThreadPoolExecutor(max_workers=2) as pool:assert sorted(pool.map(change,range(2)))==['conflict','ok']
    assert app.ledger.get('s')[0]==rev+1 and app.ledger.unknown_registry('s',history=True)['total']==2
    with pytest.raises(Conflict):app.record_unknown('s',{'question':'Different','domain':'logic'},expected_session_revision=0)


@pytest.mark.parametrize('corruption',['body','gap','mutation','reference'])
def test_tampered_history_or_evidence_fails_reads_and_export(app,tmp_path,corruption):
    proof=observation(app,'proved');u=record(app,anchor=proof['evidence_id']);update(app,u)
    with app.ledger.connect() as c:
        if corruption=='body':c.execute("UPDATE unknown_revisions SET document=replace(document,'investigating','blocked') WHERE revision=2")
        elif corruption=='gap':c.execute('DELETE FROM unknown_revisions WHERE revision=1')
        else:c.execute("UPDATE evidence SET document=replace(document,'observed','proved') WHERE id=?",(u['mutation_evidence_id'],)) if corruption=='mutation' else c.execute('DELETE FROM evidence WHERE id=?',(proof['evidence_id'],))
    with pytest.raises(ValueError):app.ledger.unknown_registry('s')
    with pytest.raises(ValueError):app.export('s',tmp_path/'bad.json')
    assert not (tmp_path/'bad.json').exists()


def test_withdrawal_reopen_paging_and_strict_schema(app):
    u=record(app);withdrawn=update(app,u,'resolved',resolution={'disposition':'withdrawn','rationale':'Duplicate question','evidence_ids':[]})['unknown']
    update(app,withdrawn,'open');record(app,'Other')
    first=app.ledger.unknown_registry('s',limit=1);assert first['total']==2 and first['next_offset']==1
    assert len(app.ledger.unknown_registry('s',offset=1,limit=1)['items'])==1
    assert app.ledger.unknown_registry('s',status='resolved')['total']==0
    for request in [{'question':'','domain':'x'},{'question':'Q','domain':'x','status':'resolved'}]:
        with pytest.raises(ValueError):app.record_unknown('s',request)
    with pytest.raises(ValueError):app.ledger.unknown_registry('s',limit=201)


def test_cli_and_mcp_share_registry_without_provider_execution(app):
    import io
    from contextlib import redirect_stdout
    from netx.cli import main
    from netx.server.mcp import create_server
    root=str(app.ledger.root)
    output=io.StringIO()
    with redirect_stdout(output):
        assert main(['--workspace',root,'record-unknown','s','--args',json.dumps({'question':'CLI question','domain':'logic'})])==0
    value=json.loads(output.getvalue());key=value['unknown']['unknown_id']
    async def check():
        server=create_server(root)
        tools={t.name:t for t in await server.list_tools()}
        assert {'record_unknown','update_unknown','list_unknown_registry'}<=set(tools)
        schema=tools['record_unknown'].inputSchema
        assert 'anchor_evidence_id' in json.dumps(schema) and 'relationships' in json.dumps(schema)
        result=await server.call_tool('list_unknown_registry',{'session_id':'s'})
        # FastMCP returns content and structured content in the installed SDK.
        data=result[1] if isinstance(result,tuple) else json.loads(result[0].text)
        assert data['items'][0]['unknown_id']==key
    asyncio.run(check())


def test_real_timeout_proof_resolution_and_mcp_update(tmp_path):
    from netx.server.mcp import create_server
    path=tmp_path/'wire.v';path.write_text('module top(a,y); input [1:0] a; output [1:0] y; assign y=a; endmodule\n')
    app=Investigation(tmp_path/'real');sid=app.open({'path':str(path)})['session_id']
    request={'session_id':sid,'operation':'check','arguments':{'po':'y','expr':'a'}}
    failed=app.call(dict(request,timeout=0.001));assert failed['status']=='unknown'
    u=app.record_unknown(sid,{'question':'Does y equal a for every input?','domain':'equivalence','anchor_evidence_id':failed['evidence_id']})['unknown']
    proof=app.call(dict(request,timeout=30.0));assert proof['status']=='proved'
    async def resolve():
        server=create_server(app.ledger.root)
        return await server.call_tool('update_unknown',{'session_id':sid,'update':{
            'unknown_id':u['unknown_id'],'expected_revision':1,'status':'resolved',
            'supporting_evidence_ids':[proof['evidence_id']],
            'resolution':{'disposition':'verified','rationale':'Exact original query proved after deadline retry','evidence_ids':[proof['evidence_id']]}}})
    asyncio.run(resolve())
    head=app.ledger.unknown_registry(sid)['items'][0];assert head['status']=='resolved'
    assert app.ledger.evidence(failed['evidence_id'])==failed
    assert app.ledger.unknowns(sid)[0]['evidence_id']==failed['evidence_id']
    assert app.ledger.get(sid)[0]==5


def test_bundle_uses_one_read_snapshot_during_concurrent_registry_commit(app,monkeypatch):
    first=record(app,'Before export');original=app.ledger._registry;changed=False
    def interleave(c,sid):
        nonlocal changed
        if not changed:
            changed=True;record(app,'Committed during export')
        return original(c,sid)
    monkeypatch.setattr(app.ledger,'_registry',interleave)
    bundle=app.ledger.bundle('s')
    assert bundle['revision']==len(bundle['records'])==len(bundle['unknown_registry'])==1
    assert bundle['unknown_registry'][0]['unknown_id']==first['unknown_id']
    assert app.ledger.get('s')[0]==2 and app.ledger.unknown_registry('s')['total']==2
