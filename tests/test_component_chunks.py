import asyncio,copy,hashlib,json,os,sys,subprocess
from pathlib import Path
import pytest
from jsonschema import ValidationError
from netx.application.service import Investigation
from netx.domain.identity import digest
from netx.verify.component_chunks import prove,prepare,schema,reuse,identity
from test_actual_hierarchy import ORIGINAL,RTL,PROPOSAL,target


def call(app,sid,op,**arguments):
    return app.call({'session_id':sid,'operation':op,'arguments':arguments,'timeout':30.})


def opened(tmp_path):
    p,_,_=target(tmp_path);app=Investigation(tmp_path/'db');sid=app.open({'path':str(p)})['session_id']
    return app,sid,p


def chunk(app,sid,start=0,count=1,word='p',controls=None,text=RTL,proposal=None):
    return call(app,sid,'prove_component_chunk',verilog=text,decomposition=proposal or PROPOSAL,
                word=word,controls=controls or ['a'],start=start,count=count,budget_s=10.)


def check(app,sid,ids,**overrides):
    args={'verilog':RTL,'decomposition':PROPOSAL,'decomposition_backend':'actual','component_proofs':ids,'abc_timeout':10.,'arithmetic_timeout':0.}
    args.update(overrides);return call(app,sid,'check_artifact',**args)


def test_complete_component_chunks_survive_worker_and_host_restart(tmp_path):
    app,sid,_=opened(tmp_path);before=app.ledger.get(sid)[2]
    a=chunk(app,sid);b=chunk(app,sid,start=1)
    assert a['status']==b['status']=='observed'
    for r in [a,b]:
        saved=app.ledger.evidence(r['evidence_id'])
        assert saved['result']['status']=='proved' and saved['result']['artifact_status']=='not_checked'
        assert not saved['result']['proof_admission'] and not saved['result']['overlay_admission']
    app=Investigation(app.ledger.root)
    result=check(app,sid,[a['evidence_id'],b['evidence_id']])
    assert result['status']=='proved',result
    proof=app.ledger.evidence(result['evidence_id'])['result']['artifact_proof']
    assert proof['components'][0]['chunk_proofs']['proved']==2
    assert proof['original_bridge']['status']=='proved' and proof['composition']['status']=='equiv'
    assert app.ledger.get(sid)[2]==before


def test_word_interface_check_leaves_component_proof_on_actual_bit_graph(tmp_path, monkeypatch):
    from netx.verify import component_chunks

    _, session, _ = target(tmp_path)
    # One-bit addition has the same truth table as XOR.
    text = RTL.replace('result=u^v', 'result=u+v')
    monkeypatch.setattr(component_chunks, 'lower_text',
                        lambda *args: pytest.fail('closed candidate interface used full bit lowering'))
    result = prove(session, text, PROPOSAL, 'p', ['a'], 0, 2, 10.)
    assert result['complete'] and all(leaf['accepted'] for leaf in result['leaves'])
    assert result['artifact_status'] == 'not_checked'


def test_hole_remains_unknown_without_hidden_missing_range_solve(tmp_path):
    app,sid,_=opened(tmp_path);a=chunk(app,sid)
    r=check(app,sid,[a['evidence_id']]);assert r['status']=='unknown'
    p=app.ledger.evidence(r['evidence_id'])['result']['artifact_proof']
    assert p['components'][0]['status']=='unknown' and p['components'][0]['chunk_proofs']['proved']==1
    assert 'direct_attempt' not in p['components'][0] and p['composition']['status']=='equiv'


def test_overlapping_distinct_chunk_records_cannot_complete_coverage(tmp_path):
    app,sid,_=opened(tmp_path);a=chunk(app,sid,count=2);b=chunk(app,sid)
    r=check(app,sid,[a['evidence_id'],b['evidence_id']]);assert r['status']=='unknown'
    assert 'overlapping' in app.ledger.evidence(r['evidence_id'])['result']['artifact_proof']['reason']


@pytest.mark.parametrize('mutation',['artifact','proposal','session','provider','tamper','operation','status','range'])
def test_host_rejects_wrong_or_unauthenticated_chunk_scope(tmp_path,mutation):
    app,sid,p=opened(tmp_path);a=chunk(app,sid,count=2);key=a['evidence_id'];args={}
    if mutation=='artifact':args['verilog']=RTL+'\n'
    elif mutation=='proposal':
        q=copy.deepcopy(PROPOSAL);q['entries'][0]['expr']='0';args['decomposition']=q
    elif mutation=='session':sid=app.open({'path':str(p)})['session_id']
    elif mutation=='tamper':
        with app.ledger.connect() as c:
            r=c.execute('SELECT document FROM evidence WHERE id=?',(key,)).fetchone()
            c.execute('UPDATE evidence SET document=? WHERE id=?',(r[0].replace('not_checked','forged'),key))
    else:
        record=app.ledger.evidence(key);doc={k:v for k,v in record.items() if k not in ('evidence_id','session_id','revision','snapshot_digest')}
        if mutation=='provider':doc['provider']=dict(doc['provider'],implementation='changed')
        elif mutation=='operation':doc['operation']='check_artifact'
        elif mutation=='range':doc['arguments']=dict(doc['arguments'],count=3)
        else:doc['status']='proved'
        rev,_,state=app.ledger.get(sid);key=app.ledger.commit(sid,rev,state,doc)['evidence_id']
    with pytest.raises(ValueError):check(app,sid,[key],**args)


def test_local_body_proofs_do_not_certify_bad_component_input_wiring(tmp_path):
    app,sid,_=opened(tmp_path);proposal=copy.deepcopy(PROPOSAL)
    proposal['entries'][1]['component']['inputs']={'p':'v','c':'u'}
    a=chunk(app,sid,count=2,proposal=proposal)
    b=chunk(app,sid,count=2,word='q',controls=['p'],proposal=proposal)
    r=check(app,sid,[a['evidence_id'],b['evidence_id']],decomposition=proposal)
    assert r['status']=='unknown'
    proof=app.ledger.evidence(r['evidence_id'])['result']['artifact_proof']
    assert all(c['status']=='proved' for c in proof['components'])
    assert proof['composition']['status']!='equiv'


@pytest.mark.parametrize('kwargs',[
    {'controls':['missing']},{'controls':['a','a']},{'start':-1},{'start':2},{'count':0},{'count':257},
    {'word':'q'},{'budget_s':True},{'budget_s':float('inf')}, {'controls':[]}, {'start':True}])
def test_invalid_raw_domain_or_range_never_produces_a_local_fact(tmp_path,kwargs):
    _,s,_=target(tmp_path);args=dict(verilog=RTL,decomposition=PROPOSAL,word='p',controls=['a'],start=0,count=1,budget_s=10.)
    args.update(kwargs)
    with pytest.raises(ValueError):prove(s,**args)


def test_unknown_and_late_backend_results_cannot_be_reused(tmp_path,monkeypatch):
    from netx.verify import component_chunks as m
    _,s,_=target(tmp_path)
    monkeypatch.setattr(m,'prove_pair',lambda *a,**k:{'status':'unknown','complete':False})
    r=prove(s,RTL,PROPOSAL,'p',['a'],0,2,10.)
    assert r['status']=='unknown' and not r['complete'] and len(r['leaves'])==1
    clock=[0.]
    monkeypatch.setattr(m.time,'monotonic',lambda:clock[0])
    def late(*a,**k):clock[0]=11.;return {'status':'proved','complete':True}
    monkeypatch.setattr(m,'prove_pair',late)
    with pytest.raises(TimeoutError):prove(s,RTL,PROPOSAL,'p',['a'],0,1,10.)


def test_prefix_keeps_only_timely_proved_leaves_and_requires_the_suffix(tmp_path,monkeypatch):
    from netx.verify import component_chunks as chunks

    _,session,_=target(tmp_path)
    pair,row=prepare(session,RTL,PROPOSAL,'p',lambda:10.)
    identity_row=identity(hashlib.sha256(Path(session.path).read_bytes()).hexdigest(),
                          hashlib.sha256(RTL.encode()).hexdigest(),PROPOSAL,row)
    prefix_clock=[0.]
    original_prove=chunks.prove_pair
    calls=[]

    def prove_near_deadline(*args,**kwargs):
        result=original_prove(*args,**kwargs)
        calls.append(result)
        prefix_clock[0]=1. if len(calls)==1 else 9.5
        return result

    monkeypatch.setattr(chunks.time,'monotonic',lambda:prefix_clock[0])
    monkeypatch.setattr(chunks,'prove_pair',prove_near_deadline)
    prefix=prove(session,RTL,PROPOSAL,'p',['a'],0,2,10.,allow_prefix=True)
    assert [leaf['index'] for leaf in prefix['leaves']]==[0]
    assert prefix['status']=='proved' and prefix['complete']
    assert (prefix['start'],prefix['count'],prefix['requested_count'])==(0,1,2)
    receipts=[{'evidence_id':'a'*64,'result':prefix}]
    assert reuse(pair,identity_row,receipts,lambda:10.)['status']=='unknown'
    monkeypatch.setattr(chunks,'prove_pair',original_prove)
    suffix=prove(session,RTL,PROPOSAL,'p',['a'],1,1,10.)
    receipts.append({'evidence_id':'b'*64,'result':suffix})
    assert reuse(pair,identity_row,receipts,lambda:10.)['status']=='proved'


def test_external_grader_resumes_at_the_verified_prefix_boundary(monkeypatch):
    from benchmarks import programming_grade as grader

    requests=[]
    class App:
        def call(self,request):
            requests.append(request)
            count=len(requests)
            if request['operation']=='check_artifact':
                return {'status':'proved','evidence_id':'c','seconds':0.1}
            args=request['arguments']
            return {'status':'observed','evidence_id':chr(96+count),'seconds':0.2,
                    'result':{'status':'proved','complete':True,'planned':4,'start':args['start'],
                              'count':1 if count==1 else args['count'],'requested_count':4}}

    monkeypatch.setattr(grader.time,'monotonic',lambda:0.)
    job={'word':'p','controls':['a'],'start':0,'count':4,'contexts':4}
    reply,attempts,_=grader._partition_check(App(),'sid',{'verilog':RTL,'decomposition':PROPOSAL},[job],900.)
    assert reply['status']=='proved'
    assert [(attempt['start'],attempt['count'],attempt['proved_count']) for attempt in attempts[:-1]]==[
        (0,4,1),(1,3,3)]
    assert all(call['timeout']==300 for call in requests[:-1])
    assert requests[-1]['arguments']['component_proofs']==['a','b']


def test_controls_and_all_remaining_inputs_are_universal(tmp_path):
    _,s,_=target(tmp_path)
    # OR agrees with XOR when a=0, differs for a=1,b=1. One chunk is not a theorem for the pair.
    bad=RTL.replace('result=u^v','result=u|v')
    yes=prove(s,bad,PROPOSAL,'p',['a'],0,1,10.)
    no=prove(s,bad,PROPOSAL,'p',['a'],1,1,10.)
    assert yes['status']=='proved' and no['status']=='unknown' and not no['complete']
    assert yes['leaves'][0]['proof']['input_bits']==1


def test_identical_cofactors_reference_earlier_actual_proofs_only(tmp_path,monkeypatch):
    from netx.verify import component_chunks as chunks
    from test_actual_bit_partition import gated_pair
    _,session,_=target(tmp_path)
    pair=gated_pair()
    row={'word':'p','module':'m','instance_path':['inst'],'source_target_bits':[42],
         'source_input_binding':{'control':[3,4]},'view_digest':'pair','actual_aig_sha256':'actual'}
    monkeypatch.setattr(chunks,'prepare',lambda *args:(pair,row))
    result=prove(session,RTL,PROPOSAL,'p',['control'],0,4,10.)
    assert result['status']=='proved' and result['bdd_calls']==2 and result['identical_cofactors_reused']==2
    assert result['leaves'][2]['proof']['first_proved_index']==0
    saved=[{'evidence_id':'a'*64,'result':result}]
    assert reuse(pair,result['identity'],saved,lambda:10.)['proved']==4
    result['leaves'][2]['proof']['first_proved_index']=1
    result['leaves_digest']=digest(result['leaves'])
    with pytest.raises(ValueError,match='matching earlier proof'):
        reuse(pair,result['identity'],saved,lambda:10.)
    monkeypatch.setattr(chunks,'_MAX_LEAF_TRACE_BYTES',1)
    bounded=prove(session,RTL,PROPOSAL,'p',['control'],0,4,10.)
    assert bounded['status']=='unknown' and not bounded['complete'] and 'trace size limit' in bounded['reason']


def test_large_component_results_keep_local_completion_visible():
    summary = Investigation.compact({'operation':'prove_component_chunk','result':{
        'status':'proved','complete':True,'start':0,'count':16384,'planned':16384,
        'bdd_calls':510,'native_bdd_calls':1,'native_bdd_proofs':1,
        'identical_cofactors_reused':15873,'leaves':['a'*129000]}})
    result = summary['result']
    assert result['omitted'] and 'leaves' in result['keys'] and 'leaves' not in result
    assert result['status']=='proved' and result['complete'] and result['count']==16384
    assert result['bdd_calls']==510 and result['identical_cofactors_reused']==15873
    assert result['native_bdd_calls']==result['native_bdd_proofs']==1


def test_control_transfer_reuses_exact_folded_shapes_and_checks_every_index(monkeypatch):
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.poly.adders import view_digest
    from netx.verify import component_chunks as chunks

    pair = parse_verilog_netlist(
        'module top(a,b,data,lhs,rhs); input [3:0] a,b; input data; '
        'output [1:0] lhs,rhs; wire gate, phase; '
        'xnor(gate,a[0],b[2],b[1]); nand(phase,a[2],b[0]); '
        'or(lhs[0],gate,data); or(rhs[0],data,gate); '
        'buf(lhs[1],phase); buf(rhs[1],phase); endmodule'
    )
    controls = schema(pair, ['b', 'a'])
    shape = chunks.pair_at
    expected = [view_digest(shape(pair, controls, index)) for index in range(256)]
    calls = []

    def build(graph, schema, index):
        calls.append(index)
        return shape(graph, schema, index)

    monkeypatch.setattr(chunks, 'pair_at', build)
    views = chunks._CofactorViews(pair, controls)
    assert [views.at(index)[1] for index in range(256)] == expected
    assert len(calls) == len(set(expected)) == 4
    assert (views.input_bits, views.output_bits) == (1, 2)


def test_native_bdd_has_to_close_every_bit_of_the_miter():
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.poly.adders import view_digest
    from netx.verify.native_bdd import prove_pair

    source = ('module top(a,b,c,d); input a,b; output [1:0] c,d; '
              'and(c[0],a,b); or(c[1],a,b); '
              'and(d[0],b,a); or(d[1],b,a); endmodule')
    graph = parse_verilog_netlist(source)
    proved = prove_pair(graph, 5.)
    assert proved['status'] == 'proved' and proved['complete']
    assert proved['input_bits'] == proved['compared_output_bits'] == 2
    assert proved['source_view_digest'] == view_digest(graph)
    different = parse_verilog_netlist(source.replace('or(d[1],b,a)', 'xor(d[1],b,a)'))
    failed = prove_pair(different, 5.)
    assert failed['status'] == 'unknown' and not failed['complete']


def test_binary_aiger_preserves_ordered_literals_and_output_phases(tmp_path):
    import numpy as np

    from netx.circuit.aiger import parse_aiger
    from netx.circuit.sim import simulate
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.verify.sca import binary_aig, write_aag

    source = ("module top(a,y); input [69:0] a; output [2:0] y; "
              "nand(y[0],a[69],a[0]); xor(y[1],a[0],a[69]); "
              "buf(y[2],1'b1); endmodule")
    original = parse_verilog_netlist(source)
    word = original.out_words[0]
    ascii_path = tmp_path / "graph.aag"
    binary_path = tmp_path / "graph.aig"
    write_aag(original, original.in_words, word, 0b010, ascii_path)
    binary_path.write_bytes(binary_aig(original, original.in_words, word, 0b010))

    for path in (ascii_path, binary_path):
        graph = parse_aiger(str(path))
        patterns = [0b1010] + [0] * 68 + [0b1100]
        values = simulate(graph, {bit: np.array([pattern], dtype=np.uint64)
                                  for bit, pattern in zip(graph.pis, patterns, strict=True)}, 1)
        assert [int(values[bit][0]) & 0b1111 for bit in graph.pos] == [0b0111, 0b1001, 0b1111]


def test_cofactor_preserves_distinct_raw_input_and_pair_output_names():
    from netx.verify.component_chunks import pair_at
    from netx.verify.bit_refine import prove_pair
    from test_actual_bit_partition import gated_pair

    pair = gated_pair()
    pair.in_words[0].name = 'lhs'
    pair.out_words[0].name = 'lhsx'
    view = pair_at(pair, schema(pair, ['control']), 3)
    assert [word.name for word in view.in_words + view.out_words] == ['lhs','lhsx','rhs']
    assert prove_pair(view)['status'] == 'proved'


def test_missing_bridge_still_blocks_complete_chunk_inventory(tmp_path,monkeypatch):
    from netx.verify import actual_hierarchy as hierarchy
    from netx.providers.rtl_artifact import check_artifact
    _,s,_=target(tmp_path);r=prove(s,RTL,PROPOSAL,'p',['a'],0,2,10.)
    monkeypatch.setattr(hierarchy,'original_bridge',lambda *a,**k:{'status':'unknown'})
    out=check_artifact(s,RTL,decomposition=PROPOSAL,decomposition_backend='actual',abc_timeout=10.,arithmetic_timeout=0.,
                       authorized_component_proofs=[{'evidence_id':'a'*64,'result':r}])
    assert out['status']=='unknown'


def test_mcp_discovers_and_executes_chunk_then_reuses_exact_host_id(tmp_path):
    app,sid,_=opened(tmp_path);root=Path(__file__).resolve().parents[1]
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],
            env=dict(os.environ,PYTHONPATH=str(root),NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                r=await client.call_tool('invoke',{'session_id':sid,'operation':'prove_component_chunk',
                    'arguments':{'verilog':RTL,'decomposition':PROPOSAL,'word':'p','controls':['a'],'start':0,'count':2,'budget_s':10.},'timeout':30.})
                return r.structuredContent or json.loads(r.content[0].text)
    r=asyncio.run(run());assert r['status']=='observed',r
    args={'verilog':RTL,'decomposition':PROPOSAL,'decomposition_backend':'actual',
          'component_proofs':[r['evidence_id']],'abc_timeout':10.,'arithmetic_timeout':0.}
    completed=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),
        'call',sid,'check_artifact','--args',json.dumps(args),'--timeout','30'],cwd=root,
        env=dict(os.environ,PYTHONPATH=str(root)),capture_output=True,text=True,check=True)
    assert json.loads(completed.stdout)['status']=='proved'


def test_agent_cannot_submit_raw_proof_documents_or_duplicate_ids(tmp_path):
    app,sid,_=opened(tmp_path)
    for values in [[{'status':'proved'}],['a'*64,'a'*64]]:
        with pytest.raises(ValidationError):check(app,sid,values)
    with pytest.raises(ValueError):check(app,sid,['a'*64],decomposition_backend='expressions')


def test_atomic_baseline_policy_does_not_expose_component_chunk_capability(tmp_path):
    from benchmarks.bound_mcp import available
    app,sid,_=opened(tmp_path)
    atomic=available(app,sid,'atomic');mixed=available(app,sid,'mixed')
    assert 'prove_component_chunk' not in atomic and 'prove_component_chunk' in mixed
    assert 'component_proofs' not in atomic['check_artifact']['schema']['properties']
    assert 'component_proofs' in mixed['check_artifact']['schema']['properties']


@pytest.mark.parametrize('field',['source_target_bits','source_input_binding','view_digest','actual_aig_sha256','original_source_sha256'])
def test_fresh_physical_relation_identity_cannot_be_redirected(tmp_path,field):
    _,s,_=target(tmp_path);r=prove(s,RTL,PROPOSAL,'p',['a'],0,2,10.)
    pair,row=prepare(s,RTL,PROPOSAL,'p',lambda:10.)
    ident=identity(hashlib.sha256(Path(s.path).read_bytes()).hexdigest(),hashlib.sha256(RTL.encode()).hexdigest(),PROPOSAL,row)
    r['identity'][field]='different';r['scope_key']=digest(r['identity'])
    with pytest.raises(ValueError,match='scope/proof mismatch'):
        reuse(pair,ident,[{'evidence_id':'a'*64,'result':r}],lambda:10.)


def test_saved_chunks_must_use_one_exact_control_schema(tmp_path):
    _,s,_=target(tmp_path);a=prove(s,RTL,PROPOSAL,'p',['a'],0,1,10.);b=prove(s,RTL,PROPOSAL,'p',['b'],1,1,10.)
    pair,row=prepare(s,RTL,PROPOSAL,'p',lambda:10.)
    with pytest.raises(ValueError,match='different control schemas'):
        reuse(pair,a['identity'],[{'evidence_id':'a'*64,'result':a},{'evidence_id':'b'*64,'result':b}],lambda:10.)


@pytest.mark.parametrize('invert_rhs', [False, True])
def test_native_bdd_checks_dense_interpolation_sized_residuals(tmp_path, monkeypatch, invert_rhs):
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.verify import component_chunks
    from netx.poly.adders import view_digest

    _, session, _ = target(tmp_path)
    nets = [f'w{i}' for i in range(540)]
    lines = [
        'module top(control,data,lhs,rhs); input control; input [25:0] data; output lhs,rhs;',
        'wire ' + ','.join(nets) + ';',
        'xor(w0,control,data[0]);',
    ]
    for i, (previous, current) in enumerate(zip(nets, nets[1:]), 1):
        kind = ('xor', 'and', 'or')[i % 3]
        lines.append(f'{kind}({current},{previous},data[{i % 26}]);')
    lines.extend([f'buf(lhs,{nets[-1]});',
                  f'{"not" if invert_rhs else "buf"}(rhs,{nets[-1]});', 'endmodule'])
    pair = parse_verilog_netlist('\n'.join(lines))
    row = {'word':'p', 'module':'m', 'instance_path':['u'], 'source_target_bits':list(pair.out_words[0].bits),
           'source_input_binding':{w.name:w.bits for w in pair.in_words},
           'view_digest':view_digest(pair), 'actual_aig_sha256':'fixture'}
    monkeypatch.setattr(component_chunks, 'prepare', lambda *args: (pair, row))

    leaf = component_chunks.pair_at(pair, schema(pair, ['control']), 1)
    assert len(leaf.pis) == 26 and len(leaf.gates) >= 512
    result = prove(session, RTL, PROPOSAL, 'p', ['control'], 1, 1, 10.)
    assert result['native_bdd_calls'] == 1
    if not invert_rhs:
        assert result['complete'] and result['native_bdd_proofs'] == 1 and result['bdd_calls'] == 0
    else:
        assert not result['complete'] and result['native_bdd_proofs'] == 0 and result['bdd_calls'] == 1
