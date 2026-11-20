import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import pytest
from netx.api.session import Session
from netx.application.service import Investigation
from netx.application.ledger import Ledger, Conflict
from netx.domain.identity import digest

ADDER='''module top(a,b,y);
input [1:0] a,b;
output [2:0] y;
wire c0,s1,c1,t;
xor g0(y[0],a[0],b[0]);
and g1(c0,a[0],b[0]);
xor g2(s1,a[1],b[1]);
xor g3(y[1],s1,c0);
and g4(c1,a[1],b[1]);
and g5(t,s1,c0);
or g6(y[2],c1,t);
endmodule
'''
SIGN='''module top(a,y);
input [1:0] a;
output [2:0] y;
assign y[0] = a[0];
assign y[1] = a[1];
assign y[2] = a[1];
endmodule
'''

@pytest.fixture
def target(tmp_path):
    p=tmp_path/'adder.v';p.write_text(ADDER);return p


def invoke(app,sid,op,**args):
    return app.call(dict(session_id=sid,operation=op,arguments=args,timeout=30.0))


@pytest.mark.parametrize(('operation', 'mode'), [
    ('recover_portfolio', None), ('recover_arithmetic', None),
    ('finalize', 'expressions'), ('finalize', 'mixed'),
])
def test_recovered_rtl_keeps_original_port_positions(tmp_path, operation, mode):
    slang = pytest.importorskip('pyslang')
    original = tmp_path / 'ordered.v'
    original.write_text(ADDER.replace('top(a,b,y)', 'top(y,b,a)'))
    app = Investigation(tmp_path / 'db')
    sid = app.open({'path': str(original)})['session_id']
    if mode == 'expressions':
        proof = invoke(app, sid, 'check', po='y', expr='a + b')
        assert proof['status'] == 'proved'
        assert invoke(app, sid, 'commit', po='y', expr='a + b')['status'] == 'proved'
    elif mode == 'mixed':
        assert invoke(app, sid, 'replace', name='low', bits=['y[0]', 'y[1]'], expr='a + b')['status'] == 'proved'
    receipt = invoke(app, sid, operation, **({'mode': mode} if mode else {}))
    assert receipt['status'] == 'proved', receipt
    result = app.ledger.evidence(receipt['evidence_id'])['result']
    emitted = result['candidate_verilog']
    assert result['artifact_proof']['artifact_sha256'] == sha256(emitted.encode()).hexdigest()
    compilation = slang.ast.Compilation()
    compilation.addSyntaxTree(slang.syntax.SyntaxTree.fromText(emitted))
    root, = compilation.getRoot().topInstances
    assert [port.name for port in root.body.portList] == ['y', 'b', 'a']


def test_signed_proof_cache(tmp_path):
    p=tmp_path/'signed.v';p.write_text(SIGN);s=Session(str(p))
    assert s.check('y','a',signed=['a'])['status']=='equiv'
    r=s.commit('y','a',signed=[],status='verified')
    assert r['ok'] is False and r['status']=='cex'


def test_focus_resets_verdicts(target):
    s=Session(str(target));assert s.check('y','a+b')['status']=='equiv'
    assert s._verdicts
    s.focus(['y'],['a','b'])
    assert not s._verdicts


def test_unknown_not_equivalent():
    from netx.verify.cec import CecResult
    assert not CecResult('presumed').ok


def test_persistence_mixed_and_evidence(target,tmp_path):
    root=tmp_path/'db';app=Investigation(root)
    opened=app.open({'path':str(target)});assert opened['status']=='observed',opened
    sid=opened['session_id']
    r=invoke(app,sid,'replace',name='sum',bits=['y[0]','y[1]','y[2]'],expr='a+b')
    assert r['status']=='proved',r
    # Caller edits do not alter already snapshotted netlists.
    target.write_text('invalid changed source')
    restarted=Investigation(root)
    ir=invoke(restarted,sid,'inspect_ir')['result']
    assert ir['residual_gates_total']==0 and ir['word_nodes'][0]['width']==3
    assert ir['word_nodes'][0]['bits_lsb_first']
    assert ir['word_nodes'][0]['proof_reference']=={'session_id':sid,'revision':r['revision']}
    exported=invoke(restarted,sid,'export_ir')['result']['verilog']
    assert 'netx_r0' in exported and 'netx_rest' in exported
    assert invoke(restarted,sid,'retract',names=['sum'])['result']['gates_needed']==7
    ev=restarted.evidence(r['evidence_id'])
    assert ev['status']=='proved' and ev['snapshot_digest']
    bundle=tmp_path/'bundle.json';restarted.export(sid,bundle)
    data=json.loads(bundle.read_text());assert len(data['records'])==5
    assert all(digest({k:v for k,v in x.items() if k!='evidence_id'})==x['evidence_id'] for x in data['records'])


def test_rejected_proof_does_not_admit_overlay(target,tmp_path):
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(target)})['session_id']
    r=invoke(app,sid,'replace',name='bad',bits=['y[0]','y[1]','y[2]'],expr='a-b')
    assert r['status']=='refuted'
    assert not invoke(app,sid,'inspect_ir')['result']['word_nodes']


def test_rewrite_links_only_the_same_session_exact_proved_artifact(target,tmp_path):
    from hashlib import sha256
    app = Investigation(tmp_path/'db')
    sid = app.open({'path':str(target)})['session_id']
    def rtl(expression):
        return 'module top(input [1:0] a,b, output [2:0] y); assign y='+expression+'; endmodule'
    base = rtl("(a+b)^3'b000")
    proved = invoke(app,sid,'check_artifact',verilog=base)
    assert proved['status']=='proved'
    artifact_sha = sha256(base.encode()).hexdigest()
    new = rtl('a+b')
    before = app.ledger.get(sid)[2]
    args = {'evidence_id':proved['evidence_id'],'artifact_sha256':artifact_sha}
    revised = invoke(app,sid,'check_rewrite',verilog=new,**args)
    assert revised['status']=='proved'
    result = revised['result']
    assert result['artifact_proof']['baseline']['evidence_id']==proved['evidence_id']
    assert result['artifact_proof']['artifact_sha256']==sha256(new.encode()).hexdigest()
    assert result['rtl_cost_audit']['candidate_cost']==1
    assert result['original_source_sha256']==sha256(target.read_bytes()).hexdigest()
    assert app.ledger.get(sid)[2]==before
    wrong = invoke(app,sid,'check_rewrite',verilog=rtl('a-b'),**args)
    assert wrong['status']=='refuted'
    with pytest.raises(ValueError,match='selected artifact SHA mismatch'):
        invoke(app,sid,'check_rewrite',verilog=new,**{**args,'artifact_sha256':'0'*64})
    second = app.open({'path':str(target)})['session_id']
    with pytest.raises(ValueError,match='bound target'):
        invoke(app,second,'check_rewrite',verilog=new,**args)


@pytest.mark.parametrize('operation', ['recover_arithmetic', 'recover_portfolio'])
def test_rewrite_uses_complete_recovery_receipt(tmp_path, operation):
    source = tmp_path/'target.v'
    source.write_text('module top(a,b,y); input a,b; output y; xor g(y,a,b); endmodule\n')
    app = Investigation(tmp_path/'db')
    sid = app.open({'path':str(source)})['session_id']
    recovered = invoke(app, sid, operation)
    assert recovered['status'] == 'proved', recovered
    original = app.ledger.evidence(recovered['evidence_id'])['result']
    argument = {
        'evidence_id':recovered['evidence_id'],
        'artifact_sha256':sha256(original['candidate_verilog'].encode()).hexdigest(),
    }
    before = app.ledger.get(sid)[2]
    candidate = 'module top(a,b,y); input a,b; output y; assign y=a^b; endmodule\n'
    revised = invoke(app, sid, 'check_rewrite', verilog=candidate, **argument)
    assert revised['status'] == 'proved', revised
    assert revised['result']['artifact_proof']['baseline']['evidence_id'] == recovered['evidence_id']
    assert revised['result']['original_source_sha256'] == sha256(source.read_bytes()).hexdigest()
    assert app.ledger.get(sid)[2] == before
    wrong = invoke(app, sid, 'check_rewrite', verilog=candidate.replace('a^b', 'a&b'), **argument)
    assert wrong['status'] == 'refuted'


def test_deadline_and_schema(target,tmp_path):
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(target)})['session_id']
    before=app.ledger.get(sid)[2]
    out=app.call({'session_id':sid,'operation':'overview','timeout':0.001})
    assert out['status']=='unknown'
    assert app.ledger.get(sid)[2]==before
    assert app.ledger.unknowns(sid)
    with pytest.raises(Exception):invoke(app,sid,'simulate',po='y',n='10')
    with pytest.raises(Exception):invoke(app,sid,'overview',unexpected=True)
    with pytest.raises(Conflict):app.call({'session_id':sid,'operation':'overview','expected_revision':0})


def test_ledger_conflict_and_integrity(tmp_path):
    ledger=Ledger(tmp_path/'db');ledger.create('s',{'task':'reverse','target_digest':'x'})
    ev={'status':'observed','operation':'test','result':{}}
    r=ledger.commit('s',0,{'value':1},ev)
    with pytest.raises(Conflict):ledger.commit('s',0,{},ev)
    assert ledger.evidence(r['evidence_id'])['result']=={}
    with ledger.connect() as c:c.execute("UPDATE sessions SET state='{}' WHERE id='s'")
    with pytest.raises(ValueError,match='integrity'):ledger.get('s')


def test_sat_interface_mismatch():
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.sat.equiv import equivalent
    a=parse_verilog_netlist(ADDER);b=parse_verilog_netlist(ADDER)
    b.out_words[0].name='different'
    with pytest.raises(ValueError,match='interface'):equivalent(a,b)


def test_eco2021_atomic_roundtrip(tmp_path):
    root=Path(__file__).parents[1]/'benchmarks/iccad21/test01'
    app=Investigation(tmp_path/'db')
    opened=app.open({'path':str(root/'g1.v'),'task':'eco2021','golden':str(root/'r2.v'),'old_spec':str(root/'r1.v')})
    assert opened['status']=='observed',opened
    sid=opened['session_id']
    rectified=invoke(app,sid,'rectify_all',budget_s=10.0)
    assert rectified['result'].get('rectified',0)>0,rectified
    r=invoke(Investigation(tmp_path/'db'),sid,'combine',abc_timeout=10.0)
    assert r['status']=='proved' and 'module top_eco' in r['result']['patch_v'],r


def test_material_bound_proof_scope_and_symbolic_refinement(tmp_path):
    pytest.importorskip('pysat')
    root = Path(__file__).parents[1] / 'benchmarks/iccad21/test01'
    app = Investigation(tmp_path / 'db')
    sid = app.open({'path': str(root/'g1.v'), 'task': 'eco2021',
                    'golden': str(root/'r2.v'), 'old_spec': str(root/'r1.v')})['session_id']
    _, target, state = app.ledger.get(sid)
    initial = [{'a': 0, 'b': 0, 'c': 0}]
    checked = invoke(app, sid, 'prove_eco_bound', max_cost=2, samples=initial)
    result = checked['result']
    assert checked['status'] == 'proved' and result['lower_bound'] == 3, checked
    assert result['samples'][:1] == initial and len(result['samples']) > 1
    assert result['source_sha256'] == {name: sha256((root/name).read_bytes()).hexdigest()
                                        for name in ('g1.v', 'r2.v')}
    assert [(p['imports'], p['status']) for p in result['partitions']] == [
        ([0, 1], 'excluded'), ([2], 'excluded')]

    partition = invoke(app, sid, 'prove_eco_bound', max_cost=2, imports=2, samples=result['samples'])
    assert partition['status'] == 'proved', partition
    assert partition['result']['scope'] == 'single_import_partition'
    assert 'lower_bound' not in partition['result']
    assert partition['result']['partitions'][0]['dimacs_sha256'] == result['partitions'][1]['dimacs_sha256']
    possible = invoke(app, sid, 'prove_eco_bound', max_cost=3)
    assert possible['status'] == 'unknown'
    assert 'lower_bound' not in possible['result'] and 'patch_v' not in possible['result']
    assert any(p['imports'] == [2] and p['status'] == 'unknown' for p in possible['result']['partitions'])
    invalid = invoke(app, sid, 'prove_eco_bound', max_cost=2, samples=[{'a': 2, 'b': 0, 'c': 0}])
    assert invalid['status'] == 'unknown' and 'invalid original PI sample' in invalid['reason']
    with pytest.raises(ValueError, match='imports cannot exceed'):
        invoke(app, sid, 'prove_eco_bound', max_cost=2, imports=3)
    assert app.ledger.get(sid)[1:] == (target, state)


@pytest.mark.parametrize('solver', ['Kissat404', 'Cadical300'])
def test_fixed_bank_material_replay(tmp_path, solver):
    from itertools import product
    from netx.sat.dimacs_replay import available

    if not available(solver):
        pytest.skip(f'{solver} is unavailable')
    root = Path(__file__).parents[1] / 'benchmarks/iccad21/test01'
    app = Investigation(tmp_path / 'db')
    sid = app.open({'path': str(root/'g1.v'), 'task': 'eco2021',
                    'golden': str(root/'r2.v'), 'old_spec': str(root/'r1.v')})['session_id']
    before = app.ledger.get(sid)[1:]
    bank = [dict(zip('abc', values, strict=True)) for values in product((0, 1), repeat=3)]
    fixed = invoke(app, sid, 'prove_eco_bound', max_cost=2, solver=solver, samples=bank)
    default = invoke(app, sid, 'prove_eco_bound', max_cost=2, samples=bank)
    assert fixed['status'] == 'proved' and fixed['result']['lower_bound'] == 3, fixed
    assert fixed['result']['solver'] == solver and fixed['result']['sample_policy'] == 'fixed'
    assert fixed['result']['samples'] == bank
    key = 'dimacs_sha256'
    assert [p[key] for p in fixed['result']['partitions']] == [p[key] for p in default['result']['partitions']]
    weak = invoke(app, sid, 'prove_eco_bound', max_cost=2, solver=solver, samples=bank[:1])
    assert weak['status'] == 'unknown' and 'lower_bound' not in weak['result']
    assert any(p.get('reason') == 'the fixed sample bank admits a modeled program'
               for p in weak['result']['partitions'])
    assert weak['result']['samples'] == bank[:1]
    assert app.ledger.get(sid)[1:] == before


def test_fixed_bank_replay_times_out_without_a_verdict(monkeypatch):
    from subprocess import TimeoutExpired
    from netx.sat import dimacs_replay
    from netx.sat.engine import Cnf, dimacs_sha256

    paths = []

    def timeout(argv, **kwargs):
        path = Path(argv[-1])
        assert path.is_file()
        paths.append(path)
        raise TimeoutExpired(argv, kwargs['timeout'])

    monkeypatch.setattr(dimacs_replay.subprocess, 'run', timeout)
    query = Cnf()
    query.set_const(query.new_var(), True)
    verdict, stamp, reason = dimacs_replay.replay(query, 'Kissat404', lambda: 1.)
    assert verdict is None and stamp == dimacs_sha256(query) and reason == 'fixed-bank SAT deadline'
    assert paths and not paths[0].exists()


def test_mcp_stdio_contract(target,tmp_path):
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    async def exercise():
        env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'mcp-db'),PYTHONPATH=str(Path(__file__).parents[1]))
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=env)
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                names={t.name for t in (await client.list_tools()).tools}
                assert {'open_target','invoke','inspect_evidence','list_unknowns'}<=names
                r=await client.call_tool('open_target',{'path':str(target)})
                assert not r.isError
                record=r.structuredContent or json.loads(r.content[0].text)
                if 'result' in record and 'session_id' not in record:record=record['result']
                sid=record['session_id']
                catalog=await client.call_tool('operations',{'session_id':sid,'summary':True})
                focused=await client.call_tool('operations',{'session_id':sid,'operation':'check'})
                complete=await client.call_tool('operations',{'session_id':sid})
                assert not (catalog.isError or focused.isError or complete.isError)
                catalog,focused,complete=(reply.structuredContent or json.loads(reply.content[0].text)
                                          for reply in (catalog,focused,complete))
                assert catalog.keys()==complete.keys()
                assert set(catalog['check'])=={'description'}
                assert focused=={'check':complete['check']}
                checked=await client.call_tool('invoke',{'session_id':sid,'operation':'check','arguments':{'po':'y','expr':'a+b'}})
                assert not checked.isError
                data=checked.structuredContent or json.loads(checked.content[0].text)
                assert data['status']=='proved',data
                assert data['_presentation']['omitted_metadata']==['arguments','provider.tools']
                assert 'tools' not in data['provider'] and data['result']['status']=='equiv'
                full=await client.call_tool('inspect_evidence',{'evidence_id':data['evidence_id']})
                original=full.structuredContent or json.loads(full.content[0].text)
                assert original['result']==data['result'] and original['scope']==data['scope']
                assert original['arguments']=={'po':'y','expr':'a+b'} and original['provider']['tools']
                assert digest({k:v for k,v in original.items() if k!='evidence_id'})==data['evidence_id']
    asyncio.run(exercise())


def test_concurrent_ledger_initialization(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    barrier=threading.Barrier(8)
    def create(i):
        barrier.wait()
        ledger=Ledger(tmp_path/'concurrent')
        ledger.create(str(i),{'task':'reverse','target_digest':str(i)})
    with ThreadPoolExecutor(max_workers=8) as pool:list(pool.map(create,range(8)))
    assert len(Ledger(tmp_path/'concurrent').sessions())==8


def test_mixed_lowering_whole_cec(target,tmp_path):
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(target)})['session_id']
    # Replace one output slice; the carry network remains at bit level.
    replaced=invoke(app,sid,'replace',name='low',bits=['y[0]','y[1]'],expr='a+b')
    assert replaced['status']=='proved',replaced
    ir=invoke(app,sid,'inspect_ir')['result']
    assert ir['word_nodes'] and ir['residual_gates_total']>0
    checked=invoke(app,sid,'verify_ir')
    assert checked['status']=='proved',checked
    assert checked['result']['scope']=='combinational-all-outputs'


def test_agent_uses_durable_application(target,tmp_path):
    from types import SimpleNamespace as N
    from netx.agent.investigator import investigate
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(target)})['session_id']
    class Messages:
        def __init__(self):self.turn=0
        def create(self,**request):
            self.turn+=1
            block={'type':'tool_use','id':str(self.turn),'name':'invoke','input':{'operation':'check','arguments':{'po':'y','expr':'a+b'}}} if self.turn==1 else {'type':'tool_use','id':'2','name':'finish','input':{'summary':'Local expression checked.'}}
            return N(content=[block],usage=N(input_tokens=10,output_tokens=10))
    result=investigate(app,sid,client=N(messages=Messages()),model='test-double',seconds=30)
    assert result['status']=='agent-finished' and result['usage']['input_tokens']==20
    action=result['turns'][0]['actions'][0]['result']
    assert action['status']=='proved' and app.evidence(action['evidence_id'])['operation']=='check'
    assert Path(result['trajectory_path']).is_file()


def test_toolchain_change_rejects_stale_session(target,tmp_path,monkeypatch):
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(target)})['session_id']
    monkeypatch.setenv('NETX_YOSYS','missing-test-yosys')
    with pytest.raises(ValueError,match='toolchain changed'):invoke(app,sid,'overview')


def test_recovery_checks_emitted_artifact(target,tmp_path):
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(target)})['session_id']
    result=invoke(app,sid,'recover',flow='netx',egraph=False)
    assert result['status']=='proved',result
    assert result['result']['artifact_status']=='proved'
    assert result['result']['artifact_proof']['method']=='emitted-aig-output-certificates'
