import asyncio,copy,hashlib,json,os,subprocess,sys,time
from pathlib import Path
import pytest
from netx.api.session import Session
from netx.application.service import Investigation
from netx.domain.identity import digest
from netx.providers.rtl_artifact import check_artifact
from netx.verify.actual_hierarchy import verify
from netx.verify.rtl_text import lower_text


ORIGINAL='''module original(a,b,c,y,z);input a,b,c;output y,z;wire middle;
xor(middle,a,b);xor(y,middle,c);and(z,a,b);endmodule'''
RTL='''module leaf #(parameter W=1)(input [W-1:0] u,v,output [W-1:0] result);assign result=u^v;endmodule
module layer(input a,b,c,output y,z);wire t;leaf #(.W(1)) first(a,b,t);leaf #(.W(1)) second(t,c,y);assign z=a&b;endmodule
module top(input a,b,c,output y,z);layer outer(a,b,c,y,z);endmodule'''
PROPOSAL={'schema':'netx.decomposition.v1','entries':[
    {'name':'p','bits':['middle'],'expr':'a^b','component':{'instance_path':['outer','first'],'output':'result','inputs':{'a':'u','b':'v'}}},
    {'name':'q','bits':['y'],'expr':'p^c','component':{'instance_path':['outer','second'],'output':'result','inputs':{'p':'u','c':'v'}}}]}


def target(tmp_path,text=ORIGINAL):
    p=tmp_path/'original.v';p.write_text(text);s=Session(str(p))
    raw=lower_text(text,tmp_path/'raw.aig',5,'original')
    return p,s,raw


def test_complete_actual_hierarchy_proves_without_admitting_expression_claims(tmp_path):
    p,s,raw=target(tmp_path);before=copy.deepcopy((s.words,s.entries,s.solved));proposal=copy.deepcopy(PROPOSAL)
    # Deliberately false/unparseable expression claims are unused in this mode.
    proposal['entries'][0]['expr']='not_an_expression('
    proposal['entries'][1]['expr']='0'
    r=verify(s,RTL,proposal,raw,10)
    assert r['status']=='proved' and r['original_bridge']['status']=='proved',r
    assert r['original_bridge']['encoding']=='ordered AIGER'
    assert r['composition']['status']=='equiv' and r['composition']['observed_component_input_buses']==4
    assert all(c['status']=='proved' and c['enumeration']['complete'] for c in r['components'])
    assert not r['proposed_expression_semantics_certified'] and not r['overlay_admission']
    assert [(o['po'],o['status']) for o in r['outputs']]==[('y','proved'),('z','proved')]
    assert r['artifact_sha256']==hashlib.sha256(RTL.encode()).hexdigest()
    assert (s.words,s.entries,s.solved)==before


def test_original_proof_reopens_source_without_reading_saved_words(tmp_path, monkeypatch):
    from netx.circuit import stepview

    source, session, raw = target(tmp_path)
    cells = tmp_path / 'cells.v'
    cells.write_text('')
    saved = tmp_path / 'fold.json'
    saved.write_text('damaged word annotations')
    session.define('saved_word', ['middle'])

    def load_source(path, library, contract):
        assert (path, library, contract) == (source, cells, {})
        return session.base, []

    monkeypatch.setattr(stepview, 'read_contract', lambda path: {})
    monkeypatch.setattr(stepview, 'load_step_view', load_source)
    result = verify(session, RTL, PROPOSAL, raw, 10)
    assert result['status'] == 'proved', result
    assert set(session.words) == {'saved_word'}
    assert saved.read_text() == 'damaged word annotations'


def test_grouped_original_inputs_and_parameterized_actual_module(tmp_path):
    source='module original(a0,a1,y);input a0,a1;output [1:0] y;buf(y[0],a0);buf(y[1],a1);endmodule'
    text='''module copier #(parameter W=1)(input [W-1:0] d,output [W-1:0] result);assign result=d;endmodule
module top(input a0,a1,output [1:0] y);copier #(.W(2)) chosen({a1,a0},y);endmodule'''
    proposal={'schema':'netx.decomposition.v1','entries':[{'name':'packed','group':['a0','a1']},
        {'name':'result_word','bits':['y[0]','y[1]'],'expr':'0','component':{'instance_path':['chosen'],'output':'result','inputs':{'packed':'d'}}}]}
    _,s,raw=target(tmp_path,source);r=verify(s,text,proposal,raw,10)
    assert r['status']=='proved' and r['components'][0]['enumeration']['planned_patterns']==4,r


@pytest.mark.parametrize('input_range,output_range',[('[0:1]','[0:1]'),('[3:2]','[5:4]')])
def test_actual_module_ranges_keep_yosys_port_position_semantics(tmp_path,input_range,output_range):
    source='module original(a,b,y);input [1:0] a,b;output [1:0] y;xor(y[0],a[0],b[0]);xor(y[1],a[1],b[1]);endmodule'
    text=f'module leaf(input {input_range} u,v,output {output_range} result);assign result=u^v;endmodule\nmodule top(input [1:0] a,b,output [1:0] y);leaf chosen(a,b,y);endmodule'
    proposal={'schema':'netx.decomposition.v1','entries':[{'name':'word','bits':['y[0]','y[1]'],'expr':'a^b','component':{'instance_path':['chosen'],'output':'result','inputs':{'a':'u','b':'v'}}}]}
    _,s,raw=target(tmp_path,source);r=verify(s,text,proposal,raw,10)
    assert r['status']=='proved' and r['components'][0]['enumeration']['planned_patterns']==16,r


@pytest.mark.parametrize('mutation',['body','residual','input_binding','target','future'])
def test_bad_body_cuts_or_universal_input_wiring_never_prove_artifact(tmp_path,mutation):
    _,s,raw=target(tmp_path);proposal=copy.deepcopy(PROPOSAL);text=RTL
    if mutation=='body':text=text.replace('result=u^v','result=u|v')
    elif mutation=='residual':text=text.replace('z=a&b','z=a|b')
    elif mutation=='input_binding':proposal['entries'][1]['component']['inputs']={'p':'v','c':'u'}
    elif mutation=='target':proposal['entries'][0]['bits']=['z']
    else:proposal['entries'][0]['component']['inputs']={'q':'u','b':'v'}
    r=verify(s,text,proposal,raw,10)
    assert r['status']=='unknown' and all(o['status']=='unknown' for o in r['outputs']),r
    if mutation=='input_binding':
        # XOR symmetry hides the wrong binding in body checks and final outputs.
        assert all(c['status']=='proved' for c in r['components'])
        assert r['composition']['status']!='equiv'


def test_raw_whole_output_bridge_is_mandatory(tmp_path,monkeypatch):
    from netx.verify import actual_hierarchy as adapter
    _,s,raw=target(tmp_path)
    monkeypatch.setattr(adapter,'original_bridge',lambda *a,**kw:{'status':'unknown'})
    r=verify(s,RTL,PROPOSAL,raw,10)
    assert r['status']=='unknown' and not r['components']


@pytest.mark.parametrize('mode', ['match', 'altered_body', 'partial_peer', 'wrong_binding'])
def test_saved_chunks_share_only_exact_component_pairs(tmp_path, mode):
    p, _, _ = target(tmp_path)
    proposal = copy.deepcopy(PROPOSAL)
    text = RTL
    if mode == 'altered_body':
        text = text.replace('module layer', 'module different(input u,v,output result);assign result=u|v;endmodule\nmodule layer')
        text = text.replace('leaf #(.W(1)) second', 'different second')
    if mode == 'wrong_binding':
        proposal['entries'][1]['component']['inputs'] = {'p':'v', 'c':'u'}

    app = Investigation(tmp_path/'db')
    sid = app.open({'path': str(p)})['session_id']
    arguments = {'verilog': text, 'decomposition': proposal}

    def chunk(word, control, count):
        reply = app.call({'session_id': sid, 'operation': 'prove_component_chunk',
                          'arguments': dict(arguments, word=word, controls=[control], start=0,
                                            count=count, budget_s=10.),
                          'timeout': 15.})
        assert reply['status'] == 'observed' and reply['result']['status'] == 'proved'
        return reply['evidence_id']

    evidence = [chunk('p', 'a', 2)]
    if mode == 'partial_peer':
        evidence.append(chunk('q', 'c', 1))
    result = app.call({'session_id': sid, 'operation': 'check_artifact',
                       'arguments': dict(arguments, component_proofs=evidence,
                                         decomposition_backend='actual', abc_timeout=10., arithmetic_timeout=0.),
                       'timeout': 15.})['result']
    proof = result['artifact_proof']
    first, peer = proof['components']
    assert first['chunk_proofs']['status'] == 'proved'
    if mode == 'match':
        assert result['status'] == 'proved'
        reused = peer['structural_reuse']
        assert reused['reference_word'] == 'p' and reused['reference_view_digest'] == first['view_digest']
        assert set(reused['input_mapping']) == {'a', 'b'}
        assert set(reused['input_mapping'].values()) == {'p', 'c'}
        assert proof['composition']['status'] == 'equiv'
    else:
        assert result['status'] == 'unknown'
        if mode == 'wrong_binding':
            assert proof['composition']['status'] != 'equiv'
        else:
            assert 'structural_reuse' not in peer


@pytest.mark.parametrize('wrong_binding',[False,True])
def test_live_pair_proof_reuse_still_checks_universal_wiring(tmp_path,monkeypatch,wrong_binding):
    from netx.verify import actual_hierarchy as adapter
    _,s,raw=target(tmp_path)
    proposal=copy.deepcopy(PROPOSAL)
    if wrong_binding:
        proposal['entries'][1]['component']['inputs']={'p':'v','c':'u'}
    monkeypatch.setattr(adapter,'_REUSE_LIVE_PROOF_INPUT_BITS',2)
    r=verify(s,RTL,proposal,raw,10)
    first,peer=r['components']
    assert first['enumeration']['complete'] and first['status']==peer['status']=='proved'
    assert peer['enumeration']['status']=='skipped'
    assert peer['structural_reuse']['reference_view_digest']==first['view_digest']
    assert (r['composition']['status']=='equiv') == (not wrong_binding)
    assert r['status']==('unknown' if wrong_binding else 'proved')


def test_local_unknown_does_not_hide_later_independent_obligations(tmp_path,monkeypatch):
    from netx.verify import actual_hierarchy as adapter
    _,s,raw=target(tmp_path);original=adapter.prove_pair;calls=[]
    def first_unknown(*a,**k):
        calls.append(1)
        return {'status':'unknown','reason':'bounded test'} if len(calls)==1 else original(*a,**k)
    monkeypatch.setattr(adapter,'prove_pair',first_unknown)
    monkeypatch.setattr(adapter,'_direct',lambda *a,**k:{'status':'unknown'})
    monkeypatch.setattr(adapter,'_REUSE_LIVE_PROOF_INPUT_BITS',2)
    r=verify(s,RTL,PROPOSAL,raw,10)
    assert len(calls)==2 and [c['status'] for c in r['components']]==['unknown','proved']
    assert r['status']=='unknown' and r['composition']['status']=='equiv'


def test_late_local_positive_cannot_admit_complete_artifact(tmp_path,monkeypatch):
    from netx.verify import actual_hierarchy as adapter
    _,s,raw=target(tmp_path);clock=[0.]
    monkeypatch.setattr(adapter.time,'monotonic',lambda:clock[0])
    def late(*a,**k):clock[0]=100.;return {'status':'proved'}
    monkeypatch.setattr(adapter,'prove_pair',late)
    r=verify(s,RTL,PROPOSAL,raw,10)
    assert r['status']=='unknown' and all(o['status']=='unknown' for o in r['outputs'])


def test_provider_selector_is_explicit_and_defaults_remain_expression_based(tmp_path):
    _,s,_=target(tmp_path)
    r=check_artifact(s,RTL,decomposition=PROPOSAL,decomposition_backend='actual',arithmetic_timeout=0,abc_timeout=10)
    assert r['status']=='proved' and r['artifact_proof']['method']=='actual-source-freecut-hierarchy'
    default=check_artifact(s,RTL,decomposition=PROPOSAL,arithmetic_timeout=0,abc_timeout=10)
    assert default['status']=='proved' and default['artifact_proof']['method']=='external-decomposition-compositional-certificate'
    for kwargs in [{'decomposition_backend':'invalid'},{'decomposition_backend':True},{'decomposition_backend':'actual'},{'decomposition_backend':'actual_partition'},{'decomposition_backend':'actual_refined'}]:
        with pytest.raises(ValueError):check_artifact(s,RTL,**kwargs)


def test_explicit_actual_backend_returns_partial_evidence_without_hidden_fallback(tmp_path,monkeypatch):
    from netx.providers import rtl_artifact,arithmetic
    _,s,_=target(tmp_path)
    def forbidden(*a,**k):raise AssertionError('explicit backend invoked a different proof strategy')
    monkeypatch.setattr(rtl_artifact,'verify_hybrid_public',forbidden)
    monkeypatch.setattr(arithmetic,'recover_arithmetic',forbidden)
    r=check_artifact(s,RTL.replace('result=u^v','result=u|v'),decomposition=PROPOSAL,
        decomposition_backend='actual',arithmetic_timeout=0,abc_timeout=10)
    assert r['status']=='unknown' and not r['quality_accepted']
    assert len(r['artifact_proof']['components'])==2 and r['artifact_proof']['composition']['status']=='equiv'


@pytest.mark.parametrize('backend',['actual','actual_partition','actual_refined'])
def test_application_cli_and_stdio_mcp_share_selector_and_exact_evidence(tmp_path,backend):
    p,_,_=target(tmp_path);db=tmp_path/'db';app=Investigation(db);sid=app.open({'path':str(p)})['session_id'];before=app.ledger.get(sid)[2]
    method=('actual-source-freecut-hierarchy-refined-bdd-partition' if backend=='actual_refined' else
            'actual-source-freecut-hierarchy-bdd-partition' if backend=='actual_partition' else 'actual-source-freecut-hierarchy')
    args={'verilog':RTL,'decomposition':PROPOSAL,'decomposition_backend':backend,'arithmetic_timeout':0,'abc_timeout':10}
    ROOT=Path(__file__).resolve().parents[1]
    env=dict(os.environ,PYTHONPATH=str(ROOT))
    cli=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(db),'call',sid,'check_artifact','--args',json.dumps(args),'--timeout','30'],cwd=ROOT,env=env,capture_output=True,text=True,check=True)
    value=json.loads(cli.stdout);assert value['status']=='proved',value
    record=app.ledger.evidence(value['evidence_id']);assert record['result']['artifact_proof']['method']==method
    assert digest({k:v for k,v in record.items() if k!='evidence_id'})==record['evidence_id']
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(db)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as c:
                await c.initialize()
                r=await c.call_tool('invoke',{'session_id':sid,'operation':'check_artifact','arguments':args,'timeout':30})
                return r.structuredContent or json.loads(r.content[0].text)
    result=asyncio.run(run());assert result['status']=='proved',result
    record=app.ledger.evidence(result['evidence_id']);assert record['result']['artifact_proof']['method']==method
    assert record['arguments']['decomposition_backend']==backend and record['result']['candidate_verilog']==RTL
    assert app.ledger.get(sid)[2]==before and not before['entries'] and not before['solved']
