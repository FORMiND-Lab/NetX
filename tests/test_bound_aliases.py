import copy
from pathlib import Path
import pytest
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.netlist import Word, Gate
from netx.expr import ast
from netx.verify import cec, bound_aliases as aliases
from netx.verify.diagnostics import traced

TEXT='''module top(x,k,y);
input [2:0] x,k; output [4:0] y; wire [2:0] q,nq;
xor a0(q[0],x[0],k[0]); xor a1(q[1],x[1],k[1]); xor a2(q[2],x[2],k[2]);
xnor b0(nq[0],x[0],k[0]); xnor b1(nq[1],x[1],k[1]); xnor b2(nq[2],x[2],k[2]);
not o0(y[0],nq[0]); not o1(y[1],nq[1]); not o2(y[2],nq[2]);
not o3(y[3],nq[2]); not o4(y[4],nq[2]); endmodule'''

def design(text=TEXT):
    nl=parse_verilog_netlist(text);names={v:k for k,v in nl.net_names.items()}
    return nl,Word('bound_q',[names[f'q[{i}]'] for i in range(3)],False)


def run(nl,q,expr=None,signed=None,budget=5):
    @traced
    def call():
        proof=aliases.prove(nl,nl.out_words[0],expr or ast.Var(q.name),[q],signed or {q.name},budget)
        return cec.CecResult('equiv' if proof else 'presumed',detail=proof or '')
    r=call();a=next((a for a in r.proof_diagnostics['attempts'] if a['kind']=='bound-alias-certificate'),None)
    return r,a


def test_actual_alias_cec_and_complete_signed_free_domain_preserve_graph():
    nl,q=design();before=copy.deepcopy(nl)
    r,a=run(nl,q)
    assert r.status=='equiv' and r.detail.startswith('bound-alias-exhaustive(')
    assert a['alias_status']=='equiv' and a['complete_coverage'] and a['proved_cases']==8
    assert a['free_inputs']==[{'name':q.name,'width':3}]
    assert a['seconds']<a['budget_seconds'] and len(a['source_digest'])==64
    assert nl.gates==before.gates and nl.in_words==before.in_words and nl.pis==before.pis
    # The integrated bound checker must interpret an internal signed word too.
    integrated=cec.check_expr_bound(nl,nl.out_words[0],ast.Var(q.name),[q],signed_inputs={q.name},abc_timeout=5)
    assert integrated.status=='equiv' and integrated.detail.startswith('bound-alias-exhaustive(')


def test_false_sampled_alias_never_reaches_region_proof(monkeypatch):
    nl,q=design()
    monkeypatch.setattr(aliases,'_discover',lambda *args:[{'net':nl.pos[0],'word':q.name,'bit':1,'anchor':q.bits[1],'inverted':False}])
    monkeypatch.setattr(cec,'_exhaustive',lambda *a,**k:pytest.fail('false alias must not reach region checking'))
    r,a=run(nl,q)
    assert r.status=='presumed' and a['alias_status']=='cex' and not a.get('complete_coverage')


def test_free_region_counterexample_is_not_admitted_or_propagated():
    nl,q=design();expr=ast.Add(ast.Var(q.name),ast.Eq(ast.Var(q.name),ast.Const(-1)))
    r,a=run(nl,q,expr)
    assert r.status=='presumed' and r.cex is None and a['alias_status']=='equiv' and a['region_status']=='cex'
    assert not a.get('complete_coverage')


def test_overlap_or_noninternal_bound_inputs_are_rejected(monkeypatch):
    monkeypatch.setattr(aliases,'_discover',lambda *a:pytest.fail('invalid input must not be sampled'))
    nl,q=design();q.bits[1]=q.bits[0];r,a=run(nl,q);assert r.status=='presumed' and a is None
    nl,q=design();q.bits[0]=nl.pis[0];r,a=run(nl,q);assert r.status=='presumed' and a is None


def test_self_alias_proposal_is_rejected(monkeypatch):
    nl,q=design()
    monkeypatch.setattr(aliases,'_discover',lambda *args:[{'net':q.bits[0],'word':q.name,'bit':0,'anchor':q.bits[0],'inverted':False}])
    r,a=run(nl,q);assert r.status=='presumed' and 'invalid proposed alias' in a['reason']


def test_cyclic_original_cone_is_rejected():
    nl,q=design();nl.gates.append(Gate('not',nl.n_nets,(nl.n_nets,)));nl.n_nets+=1
    nl.out_words[0].bits[0]=nl.n_nets-1;nl.pos=list(nl.out_words[0].bits)
    r,a=run(nl,q);assert r.status=='presumed' and ('cycle' in a['reason'] or 'undriven' in a['reason'])


def test_late_alias_cec_success_is_not_a_proof(monkeypatch):
    nl,q=design();now=[0.0];monkeypatch.setattr(aliases.time,'monotonic',lambda:now[0])
    monkeypatch.setattr(cec,'_to_aig',lambda source,aig,*args:Path(aig).write_bytes(b'deadline-test'))
    def late(*args):now[0]=6.;return 'equiv','Networks are equivalent'
    monkeypatch.setattr(cec,'_abc_cec',late)
    r,a=run(nl,q);assert r.status=='presumed' and 'deadline' in a['reason'] and not a.get('complete_coverage')


def test_exhaustive_deadline_rejects_late_final_batch(monkeypatch):
    nl,q=design();now=[0.0];monkeypatch.setattr(cec.time,'monotonic',lambda:now[0])
    original=cec.simulate
    def late(*args):
        value=original(*args);now[0]=2.;return value
    monkeypatch.setattr(cec,'simulate',late)
    # Direct exhaustive check isolates its final-batch deadline from alias discovery.
    assert cec._exhaustive(nl,nl.out_words[0],ast.Const(0),set(),{},deadline=1) is not None  # a real cex is allowed
    now[0]=0.
    expr=ast.Mod2k(ast.BitXor(ast.Var('x'),ast.Var('k')),3,True)
    assert cec._exhaustive(nl,nl.out_words[0],expr,set(),{},deadline=1) is None


def test_alias_discovery_is_not_restricted_to_the_callers_legal_domain():
    text=TEXT.replace('xnor b0(nq[0],x[0],k[0]);','not b0(nq[0],k[0]);')
    nl,q=design(text)
    result=cec.check_expr_bound(nl,nl.out_words[0],ast.Var(q.name),[q],signed_inputs={q.name},legal={'x':[0]},abc_timeout=5)
    assert result.status=='equiv'
    attempts=result.proof_diagnostics['attempts']
    certificate=next(a for a in attempts if a['kind']=='bound-alias-certificate')
    assert certificate['status']=='unknown' and not certificate.get('complete_coverage')
    assert attempts[-1]['stage']=='abc-bound-miter-including-preprocessing'


def prepared(tmp_path):
    from netx.api.session import Session
    path=tmp_path/'target.v';path.write_text(TEXT)
    session=Session(str(path));session.fold_path=None
    first=session.replace('first',[f'q[{i}]' for i in range(3)],'x^k',abc_timeout=5)
    assert first['status']=='equiv'
    second=session.replace('second',[f'y[{i}]' for i in range(5)],'first',signed=['first'],abc_timeout=5)
    assert second['status']=='equiv' and second['proof'].startswith('bound-alias-exhaustive(')
    assert second['bound_context']==['first']
    return path,session


def test_replace_binding_survives_snapshot_and_actual_export_reproof(tmp_path):
    from netx.providers.reverse import snapshot,restore
    from netx.providers.mixed import finalize_public
    path,session=prepared(tmp_path)
    state=snapshot(session);assert state['entries']['second']['bound_context']==['first']
    restored=restore(path,0,state)
    result=finalize_public(restored,5)
    assert result['status']=='proved',result
    proof=result['artifact_proof']
    assert proof['original_replays'][1]['proof'].startswith('bound-alias-exhaustive(')
    assert proof['original_replays'][1]['bound_context']==['first']
    assert all(r['status']=='proved' for r in proof['components']) and proof['composition']['status']=='equiv'


def test_forged_parent_or_binding_context_cannot_certify_export(tmp_path):
    from netx.providers.mixed import compose_public
    from netx.verify.compositional import verify
    _,session=prepared(tmp_path);text=compose_public(session)
    forged=copy.deepcopy(session);forged.entries['first']['expr']='x';forged.proof_links={'first':{'status':'proved'}}
    result=verify(forged,text,5);assert result['status']=='unknown' and result['original_replays'][0]['status']!='equiv'
    missing=copy.deepcopy(session);del missing.entries['second']['bound_context']
    result=verify(missing,text,5);assert result['status']=='unknown' and result['original_replays'][1]['status']!='equiv'
    wrong=copy.deepcopy(session);wrong.entries['second']['bound_context']=['second']
    result=verify(wrong,text,5);assert result['status']=='unknown' and 'bound_context' in result['reason']


def test_actual_bound_component_wiring_is_still_checked(tmp_path):
    from netx.providers.mixed import compose_public
    from netx.verify.compositional import verify
    _,session=prepared(tmp_path);text=compose_public(session)
    old='netx_r1 r1(.first(first), .second(second));'
    assert old in text
    bad=text.replace(old,'netx_r1 r1(.first(x), .second(second));')
    result=verify(session,bad,5)
    assert result['status']=='unknown' and all(r['status']=='proved' for r in result['components'])
    assert result['composition']['status']=='cex'


def test_bound_dependency_order_and_retract_are_enforced(tmp_path):
    from netx.providers.reverse import restore,snapshot
    from netx.api.session import OpError
    path,session=prepared(tmp_path);state=snapshot(session);state['entry_order']=['second','first']
    with pytest.raises(OpError,match='forward'):restore(path,0,state)
    result=session.retract(['first']);assert result['removed']==['first','second'] and not session.entries


def test_real_mcp_bound_proof_has_dependency_and_immutable_evidence(tmp_path):
    import asyncio,json,os,sys
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.domain.identity import digest
    source=tmp_path/'source.v';source.write_text(TEXT)
    def value(reply):
        assert not reply.isError
        return reply.structuredContent or json.loads(reply.content[0].text)
    async def exercise():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db'),PYTHONPATH=str(Path(__file__).parents[1])))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                sid=value(await client.call_tool('open_target',{'path':str(source)}))['session_id']
                first=value(await client.call_tool('invoke',{'session_id':sid,'operation':'replace','arguments':{'name':'first','bits':[f'q[{i}]' for i in range(3)],'expr':'x^k','abc_timeout':5}}))
                assert first['status']=='proved'
                second=value(await client.call_tool('invoke',{'session_id':sid,'operation':'replace','arguments':{'name':'second','bits':[f'y[{i}]' for i in range(5)],'expr':'first','signed':['first'],'abc_timeout':5}}))
                assert second['status']=='proved' and second['result']['bound_context']==['first']
                full=value(await client.call_tool('inspect_evidence',{'evidence_id':second['evidence_id']}))
                assert digest({k:v for k,v in full.items() if k!='evidence_id'})==second['evidence_id']
                ir=value(await client.call_tool('invoke',{'session_id':sid,'operation':'inspect_ir','arguments':{}}))['result']
                word=next(w for w in ir['word_nodes'] if w['name']=='second')
                assert word['proof_binding_context']==['first'] and word['proof_reference']=={'session_id':sid,'revision':second['revision']}
                final=value(await client.call_tool('invoke',{'session_id':sid,'operation':'finalize','arguments':{'mode':'mixed','abc_timeout':5}}))
                assert final['status']=='proved'
    asyncio.run(exercise())


def test_retract_a_physical_context_only_parent_preserves_remaining_binding(tmp_path):
    from netx.api.session import Session
    from netx.providers.mixed import finalize_public
    path=tmp_path/'context.v';path.write_text(TEXT);s=Session(str(path));s.fold_path=None
    assert s.replace('first',[f'q[{i}]' for i in range(3)],'x^k',abc_timeout=5)['status']=='equiv'
    assert s.replace('other',['nq[0]'],'(first&1)^1',abc_timeout=5)['status']=='equiv'
    r=s.replace('second',[f'y[{i}]' for i in range(5)],'first',signed=['first'],abc_timeout=5)
    assert r['status']=='equiv' and r['bound_context']==['first','other']
    assert s.retract(['other'])['removed']==['other']
    assert s.entries['second']['bound_context']==['first']
    assert finalize_public(s,5)['status']=='proved'


@pytest.mark.parametrize('context',[[],['first','first'],'first',['first',1]])
def test_malformed_persisted_binding_context_is_rejected(tmp_path,context):
    from netx.providers.reverse import snapshot,restore
    from netx.api.session import OpError
    path,s=prepared(tmp_path);state=snapshot(s);state['entries']['second']['bound_context']=context
    with pytest.raises(OpError,match='invalid persisted'):restore(path,0,state)


def test_false_sampled_alias_is_removed_then_remaining_set_is_reproved(monkeypatch):
    nl,q=design();rows=aliases._discover(nl,nl.out_words[0],[q])
    wrong=next(r for r in rows if r['net']==nl.pos[0])
    wrong.update(bit=1,anchor=q.bits[1],inverted=False)
    monkeypatch.setattr(aliases,'_discover',lambda *a:copy.deepcopy(rows))
    r,a=run(nl,q)
    assert r.status=='equiv' and a['complete_coverage']
    assert [p['status'] for p in a['refinements']]==['cex','equiv']
    assert a['refinements'][0]['removed']==1
    assert a['proved_aliases']==len(rows)-1
    assert nl.pos[0] not in {row['net'] for row in a['aliases']}


def test_unparseable_alias_counterexample_cannot_become_a_proof(monkeypatch):
    nl,q=design()
    monkeypatch.setattr(cec,'_abc_cec',lambda *args:('cex','unparseable witness'))
    monkeypatch.setattr(cec,'_exhaustive',lambda *a,**k:pytest.fail('unproved aliases'))
    r,a=run(nl,q)
    assert r.status=='presumed' and not a.get('complete_coverage')
    assert len(a['refinements'])==1


def test_public_alias_batches_prove_lower_and_repage_without_mutating_discovery(tmp_path):
    from netx.providers.mixed import finalize_public
    _,s=prepared(tmp_path);before=copy.deepcopy(s.entries)
    page=s.alias_candidates('first',limit=2)
    assert s.entries==before and page['status']=='candidate'
    assert len(page['aliases'])==2 and page['total_candidates']==3 and page['next_offset']==2
    first=s.replace('aliases0',**page['replace_arguments'],abc_timeout=5)
    assert first['status']=='equiv'
    next_page=s.alias_candidates('first',limit=2)
    assert next_page['total_candidates']==1 and next_page['next_offset'] is None
    assert not set(next_page['replace_arguments']['bits']) & set(page['replace_arguments']['bits'])
    assert s.replace('aliases1',**next_page['replace_arguments'],abc_timeout=5)['status']=='equiv'
    assert s.alias_candidates('first')['replace_arguments'] is None
    result=finalize_public(s,5)
    assert result['status']=='proved' and result['proved_outputs']==1
    assert all(p['status']=='proved' for p in result['artifact_proof']['components'])


def test_public_false_alias_proposal_is_not_admitted(tmp_path,monkeypatch):
    from netx.api.session import Session
    path=tmp_path/'target.v';path.write_text(TEXT);s=Session(str(path));s.fold_path=None
    assert s.replace('first',[f'q[{i}]' for i in range(3)],'x^k',abc_timeout=5)['status']=='equiv'
    q=s.words['first'];net=s.base.out_words[0].bits[0]
    monkeypatch.setattr(aliases,'_discover',lambda *a:[{'net':net,'word':'first','bit':1,'anchor':q.bits[1],'inverted':False}])
    proposal=s.alias_candidates('first')
    result=s.replace('wrong_alias',**proposal['replace_arguments'],abc_timeout=5)
    assert result['status']=='cex' and 'wrong_alias' not in s.entries
    assert proposal['status']=='candidate'


@pytest.mark.parametrize('arguments',[{'offset':True},{'offset':-1},{'limit':0},{'limit':33},{'limit':False}])
def test_public_alias_bounds(tmp_path,arguments):
    from netx.api.session import OpError
    _,s=prepared(tmp_path)
    with pytest.raises(OpError):s.alias_candidates('first',**arguments)
    with pytest.raises(OpError):s.alias_candidates('x')


def test_public_alias_operation_over_real_mcp(tmp_path):
    import asyncio,json,os,sys
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.domain.identity import digest
    source=tmp_path/'source.v';source.write_text(TEXT)
    def value(reply):
        assert not reply.isError
        return reply.structuredContent or json.loads(reply.content[0].text)
    async def exercise():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db'),PYTHONPATH=str(Path(__file__).parents[1])))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                sid=value(await client.call_tool('open_target',{'path':str(source)}))['session_id']
                specs=value(await client.call_tool('operations',{'session_id':sid}))
                assert 'alias_candidates' in specs
                result=value(await client.call_tool('invoke',{'session_id':sid,'operation':'replace','arguments':{'name':'first','bits':[f'q[{i}]' for i in range(3)],'expr':'x^k','abc_timeout':5}}))
                assert result['status']=='proved'
                page=value(await client.call_tool('invoke',{'session_id':sid,'operation':'alias_candidates','arguments':{'word':'first','limit':32}}))
                assert page['status']=='candidate'
                record=value(await client.call_tool('inspect_evidence',{'evidence_id':page['evidence_id']}))
                assert digest({k:v for k,v in record.items() if k!='evidence_id'})==page['evidence_id']
                assert len(record['result']['aliases'])==8
                args={'name':'aliases',**record['result']['replace_arguments'],'abc_timeout':5}
                admitted=value(await client.call_tool('invoke',{'session_id':sid,'operation':'replace','arguments':args}))
                assert admitted['status']=='proved'
                final=value(await client.call_tool('invoke',{'session_id':sid,'operation':'finalize','arguments':{'mode':'mixed','abc_timeout':5}}))
                assert final['status']=='proved'
    asyncio.run(exercise())


def test_public_alias_polarity_mask_preserves_bit_order_and_signed_extension(tmp_path):
    from netx.api.session import Session
    from netx.api.exprparse import parse_expr
    from netx.providers.mixed import finalize_public
    path=tmp_path/'target.v';path.write_text(TEXT);s=Session(str(path));s.fold_path=None
    assert s.replace('first',[f'q[{i}]' for i in range(3)],'x^k',abc_timeout=5)['status']=='equiv'
    page=s.alias_candidates('first');assert any(r['inverted'] for r in page['aliases'])
    assert any(not r['inverted'] for r in page['aliases'])
    candidate=page['replace_arguments'];assert '~' not in candidate['expr'] and candidate['expr'].count('^')==1
    # Entire finite native input space includes all sign-bit and alias-bit patterns.
    assert s.replace('all_aliases',**candidate,abc_timeout=5)['status']=='equiv'
    result=finalize_public(s,5)
    assert result['status']=='proved' and result['proved_outputs']==result['outputs_total']==1
    proof=result['artifact_proof'];assert proof['composition']['status']=='equiv'
    assert all(row['status']=='proved' for row in proof['components'])
