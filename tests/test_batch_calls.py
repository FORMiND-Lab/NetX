import argparse
import asyncio
import json
import time
from pathlib import Path
import pytest
from netx.application.service import Investigation
from netx.application.ledger import Conflict
from netx.domain.identity import digest
from netx.contracts.models import BatchCall

@pytest.fixture
def case(tmp_path):
    old='module top(a,b,y);input a,b;output y;xor g(y,a,b);endmodule'
    new=old.replace('xor g','xnor g')
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    app=Investigation(tmp_path/'db')
    sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    return app,sid

def proposal(kind='not'):
    return {'operation':'propose_patch','arguments':{'verilog':f'module top_eco(a,a_in);input a_in;output a;{kind} g(a,a_in);endmodule'}}

def test_actual_batch_has_separate_artifact_proof_and_durable_prefix(case):
    app,sid=case
    r=app.batch({'session_id':sid,'calls':[proposal(),{'operation':'combine'}],'timeout':30.0,'expected_revision':1})
    assert r['execution_status']=='completed' and r['completed']==2 and r['last_committed_revision']==3
    assert [e['status'] for e in r['records']]==['candidate','proved']
    assert 'status' not in r and 'evidence_id' not in r
    whole=app.ledger.evidence(r['records'][1]['evidence_id'])
    assert whole['result']['artifact_application']['raw_source']['status']=='proved'
    assert whole['result']['patch_cost_audit']['cost']==1
    for e in r['records']:
        full=app.ledger.evidence(e['evidence_id']);assert digest({k:v for k,v in full.items() if k!='evidence_id'})==e['evidence_id']
    assert Investigation(app.ledger.root).ledger.get(sid)[0]==3

def test_refuted_batch_stops_without_running_tail(case):
    app,sid=case;r=app.batch({'session_id':sid,'calls':[proposal('buf'),{'operation':'combine'},proposal()]})
    assert r['execution_status']=='stopped' and r['stopped_at']==1 and r['next_index']==2
    assert r['completed']==2 and r['records'][-1]['status']=='refuted'
    assert 'buf g' in app.ledger.get(sid)[2]['artifact_candidate']
    assert 'solution' not in app.ledger.get(sid)[2]

def test_all_schemas_preflighted_before_mutation(case):
    app,sid=case
    with pytest.raises(Exception):app.batch({'session_id':sid,'calls':[proposal(),{'operation':'combine','arguments':{'bad':1}}]})
    assert app.ledger.get(sid)[0]==1
    with pytest.raises(Conflict):app.batch({'session_id':sid,'calls':[proposal()],'expected_revision':0})
    assert app.ledger.get(sid)[0]==1

@pytest.mark.parametrize('calls,timeout',[([],1),([{'operation':'status'}]*9,1),([{'operation':'status'}],float('nan')),([{'operation':'status','session_id':'other'}],1),([{'operation':'status','timeout':float('inf')}],1)])
def test_bounded_strict_contract(calls,timeout):
    with pytest.raises(ValueError):BatchCall.model_validate({'session_id':'s','calls':calls,'timeout':timeout})

def fake_app(tmp_path):
    app=Investigation(tmp_path);app.ledger.create('s',{'task':'eco2021'});return app

def test_batch_deadline_caps_calls_and_retains_finished_prefix(tmp_path,monkeypatch):
    app=fake_app(tmp_path);clock=[10.];seen=[]
    monkeypatch.setattr('netx.application.service.time.monotonic',lambda:clock[0])
    def call(req):
        seen.append(req);clock[0]+=2
        return {'revision':1,'status':'observed','evidence_id':'synthetic'}
    monkeypatch.setattr(app,'call',call)
    r=app.batch({'session_id':'s','timeout':1.0,'calls':[{'operation':'status','timeout':20.0},{'operation':'status'}]})
    assert r['execution_status']=='deadline' and r['completed']==1 and r['next_index']==1
    assert seen[0]['timeout']==1.0 and seen[0]['expected_revision']==0

@pytest.mark.parametrize('status',['unknown','error','unsupported'])
def test_non_success_stops_and_never_claims_batch_proof(tmp_path,monkeypatch,status):
    app=fake_app(tmp_path);seen=[]
    def call(req):seen.append(req);return {'revision':1,'status':status}
    monkeypatch.setattr(app,'call',call)
    r=app.batch({'session_id':'s','calls':[{'operation':'status'},{'operation':'status'}]})
    assert r['completed']==1 and r['execution_status']=='stopped' and len(seen)==1 and 'status' not in r

def test_mid_sequence_conflict_preserves_prefix_and_revision_guard(tmp_path,monkeypatch):
    app=fake_app(tmp_path);seen=[]
    def call(req):
        seen.append(req)
        if len(seen)==2:raise Conflict('concurrent write')
        return {'revision':1,'status':'observed'}
    monkeypatch.setattr(app,'call',call)
    r=app.batch({'session_id':'s','calls':[{'operation':'status'}]*3})
    assert r['execution_status']=='stopped' and r['completed']==1 and r['next_index']==1
    assert seen[1]['expected_revision']==1 and 'Conflict' in r['reason']

def test_mcp_batch_is_opt_in_and_policy_checks_entire_list(case):
    from benchmarks.bound_mcp import create_server
    app,sid=case
    async def exercise():
        normal=create_server(app,sid,time.time()+60,'atomic')
        batch=create_server(app,sid,time.time()+60,'atomic',batch_calls=True)
        assert 'invoke_batch' not in {t.name for t in await normal.list_tools()}
        assert 'invoke_batch' in {t.name for t in await batch.list_tools()}
        with pytest.raises(Exception,match='excluded'):
            await batch.call_tool('invoke_batch',{'calls':[proposal(),{'operation':'rectify_all'}]})
        assert app.ledger.get(sid)[0]==1
        value=await batch.call_tool('invoke_batch',{'calls':[{'operation':'status'},{'operation':'overview'}]})
        r=value[1] if isinstance(value,tuple) else json.loads(value[0].text)
        assert r['completed']==2 and all(x['evidence_id'] for x in r['records'])
    asyncio.run(exercise())

def test_opt_in_configuration_and_trajectory(tmp_path):
    from benchmarks.gpt_agent import configuration,trajectory
    config=configuration(tmp_path,tmp_path,'s',100,'high','atomic',batch_calls=True)
    assert config['mcp_servers.netx.env']['NETX_EVAL_BATCH_CALLS']=='1'
    assert config['mcp_servers.netx.tools.invoke_batch.approval_mode']=='approve'
    event={'type':'item.completed','item':{'id':'batch','type':'mcp_tool_call','server':'netx','tool':'invoke_batch','status':'completed'}}
    p=tmp_path/'events';p.write_text(json.dumps(event))
    assert trajectory(p)['policy_violations']==['batch'] and trajectory(p,True)['policy_violations']==[]

def test_matrix_flag_is_forwarded_and_resume_bound(tmp_path,monkeypatch):
    from benchmarks import gpt_matrix as matrix
    code=tmp_path/'src';(code/'benchmarks').mkdir(parents=True)
    harness=code/'benchmarks/gpt_matrix.py';harness.write_text('# frozen\n')
    monkeypatch.setattr(matrix,'__file__',str(harness));monkeypatch.setattr(matrix,'implementation_id',lambda:'code')
    monkeypatch.setattr(matrix,'fingerprints',lambda:{});monkeypatch.setattr(matrix,'public_input',lambda *a:None)
    monkeypatch.setattr(matrix,'plan',lambda *a:[{'id':'one','suite':'eco2021','case':'test01','policy':'atomic','repeat':1}])
    commands=[]
    def run(cmd,**kw):
        if '--version' in cmd:return argparse.Namespace(stdout='client',returncode=0)
        commands.append(cmd);out=Path(cmd[cmd.index('--out')+1]);out.mkdir();(out/'report.json').write_text(json.dumps({'status':'unknown','quality_accepted':False}));return argparse.Namespace(returncode=0)
    monkeypatch.setattr(matrix.subprocess,'run',run)
    args=argparse.Namespace(out=str(tmp_path/'results'),suite='eco2021',policies='atomic',repeats=1,arisca=None,client='/client',model='model',reasoning='high',resume=False,response_view='compact',batch_calls=True)
    matrix.run(args);assert '--batch-calls' in commands[0]
    args.resume=True;args.batch_calls=False
    with pytest.raises(ValueError,match='configuration/source mismatch'):matrix.run(args)

def test_cli_and_production_mcp_share_batch_application(case,capsys):
    from netx.cli import main
    from netx.server.mcp import create_server
    app,sid=case
    assert main(['--workspace',str(app.ledger.root),'batch',sid,'--calls','[{"operation":"status"}]'])==0
    assert json.loads(capsys.readouterr().out)['completed']==1
    async def exercise():
        server=create_server(app.ledger.root)
        result=await server.call_tool('invoke_batch',{'session_id':sid,'calls':[{'operation':'status'}],'expected_revision':2})
        r=result[1] if isinstance(result,tuple) else json.loads(result[0].text)
        assert r['last_committed_revision']==3
    asyncio.run(exercise())


def test_actual_stdio_mcp_transports_individual_evidence(case):
    import os,sys
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    app,sid=case
    async def exercise():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env={**os.environ,'NETX_WORKSPACE':str(app.ledger.root)})
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                answer=await client.call_tool('invoke_batch',{'session_id':sid,'calls':[{'operation':'status'},{'operation':'overview'}],'timeout':30.0})
                assert not answer.isError
                data=json.loads(answer.content[0].text)
                assert data['execution_status']=='completed' and data['completed']==2
                for item in data['records']:
                    assert app.ledger.evidence(item['evidence_id'])['revision']==item['revision']
    asyncio.run(exercise())
