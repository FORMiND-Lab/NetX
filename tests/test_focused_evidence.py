"""Retained field views preserve proof decisions and can reconstruct exact source data."""
import asyncio
import copy
import hashlib
import json
import time
import pytest
from netx.application.service import Investigation
from netx.application.presentation import focused_view, present_evidence, field_text, result_field
from benchmarks.bound_mcp import create_server


def retained(app, status='unknown'):
    app.ledger.create('session', {'task':'eco2021'})
    payload={'status':status,'scope':'all original outputs; two-state',
             'counterexample':{'port':'x','value':3},'legal_domain':{'x':'all bits'},
             'artifact_application':{'status':status,'scope':'raw source full interface'},
             'quality_accepted':False,'patch_cost_audit':{'cost':17},
             'patch_v':'module top;\n/*'+('漢字abcdef'*2000)+'*/\nendmodule\n',
             'input_optimization':{'status':'not-improved','selected_cost':17,'budget_exhausted':True,
                 'attempts':[{'graph_proof':{'status':s,'scope':'candidate only','detail':'trace'*1000},'target':str(i)}
                             for i,s in enumerate(['unknown','refuted','proved']*15)]}}
    return app.ledger.commit('session',0,{}, {'operation':'combine','status':status,'result':payload,
        'provider':{'id':'test','tools':{'abc':'hash'}},'arguments':{},'scope':{'semantic_model':'two-state'},
        'limitations':['not globally optimal'],'seconds':3.0})


@pytest.mark.parametrize('status',['proved','unknown','refuted'])
def test_large_result_keeps_claims_and_recovers_exact_pages(tmp_path,status):
    app=Investigation(tmp_path);record=retained(app,status);original=copy.deepcopy(record)
    capped=app.compact(record);assert capped['result']['omitted']
    view=present_evidence(app,capped,'focused')
    assert not view['result'].get('omitted')
    assert view['status']==status and view['scope']==record['scope']
    assert view['limitations']==record['limitations'] and view['seconds']==3.0
    for key in ('status','scope','counterexample','legal_domain','artifact_application','quality_accepted','patch_cost_audit'):
        assert view['result'][key]==record['result'][key]
    optimization=view['result']['input_optimization']
    assert optimization['budget_exhausted'] and optimization['selected_cost']==17 and optimization['status']=='not-improved'
    assert optimization['attempts']['nested_status_counts']=={'proved':15,'refuted':15,'unknown':15}
    for pointer in view['_presentation']['paged_fields']:
        ref=result_field(view['result'],pointer);pieces=[];offset=0
        while True:
            page=app.evidence(record['evidence_id'],pointer,offset,997)
            pieces.append(page['text']);offset=page['next_offset']
            if offset is None:break
        restored=''.join(pieces)
        assert restored==field_text(result_field(record['result'],pointer))
        assert len(restored)==ref['characters']
        assert hashlib.sha256(restored.encode()).hexdigest()==ref['text_sha256']
        assert ref['read_with']['arguments']['field']==pointer
    assert record==original and app.ledger.evidence(record['evidence_id'])==original
    assert focused_view(view)==view
    assert len(json.dumps(view))<len(json.dumps(record))//10


def test_pointer_escaping_arrays_and_legacy_keys():
    result={'foo/bar':9,'/legacy':8,'a/b':{'~key':[{'value':42},11]},'':7}
    assert result_field(result,'foo/bar')==9
    assert result_field(result,'/legacy')==8
    assert result_field(result,'/a~1b/~0key/0/value')==42
    assert result_field(result,'/')==7
    for field in ('/a~2b','/a~1b/~0key/-1','/a~1b/~0key/01','/a~1b/~0key/2','/missing','no-key'):
        with pytest.raises(ValueError):result_field(result,field)


def test_mcp_views_have_same_tools_and_enforce_session_isolation(tmp_path):
    async def exercise():
        app=Investigation(tmp_path);record=retained(app)
        # Deliver a fixed persisted result, isolating transport from solver behavior.
        app.call=lambda request:app.compact(copy.deepcopy(record))
        compact=create_server(app,'session',time.time()+60,'atomic','compact')
        focused=create_server(app,'session',time.time()+60,'atomic','focused')
        assert await compact.list_tools()==await focused.list_tools()
        def payload(value):return value[1] if isinstance(value,tuple) else json.loads(value[0].text)
        a=payload(await compact.call_tool('invoke',{'operation':'combine','arguments':{}}))
        b=payload(await focused.call_tool('invoke',{'operation':'combine','arguments':{}}))
        assert a['result']['omitted'] and b['result']['status']=='unknown'
        ref=b['result']['patch_v'];read=ref['read_with']
        assert read['tool']=='read_evidence'
        page=payload(await focused.call_tool(read['tool'],read['arguments']))
        assert page['text']==record['result']['patch_v'][:4096]
        app.ledger.create('foreign',{'task':'eco2021'})
        foreign=app.ledger.commit('foreign',0,{},dict(record,operation='combine'))
        with pytest.raises(Exception,match='other sessions'):
            await focused.call_tool('read_evidence',{'evidence_id':foreign['evidence_id'],'field':'/patch_v'})
        with pytest.raises(Exception,match='excluded'):
            await focused.call_tool('invoke',{'operation':'rectify_all','arguments':{}})
    asyncio.run(exercise())


def test_focused_option_reaches_runner_and_resume_contract(tmp_path,monkeypatch):
    from benchmarks.gpt_agent import configuration
    from benchmarks import gpt_matrix as matrix
    import argparse
    config=configuration(tmp_path,tmp_path/'out','session',123,'high','atomic','focused')
    assert config['mcp_servers.netx.env']['NETX_EVAL_RESPONSE_VIEW']=='focused'
    code=tmp_path/'src';(code/'benchmarks').mkdir(parents=True)
    harness=code/'benchmarks/gpt_matrix.py';harness.write_text('# frozen\n')
    monkeypatch.setattr(matrix,'__file__',str(harness));monkeypatch.setattr(matrix,'implementation_id',lambda:'code')
    monkeypatch.setattr(matrix,'fingerprints',lambda:{})
    monkeypatch.setattr(matrix,'public_input',lambda *a:None)
    monkeypatch.setattr(matrix,'plan',lambda *a:[{'id':'one','suite':'reverse','case':'test01','policy':'atomic','repeat':1}])
    commands=[]
    def run(cmd,**kwargs):
        if '--version' in cmd:return argparse.Namespace(stdout='client',returncode=0)
        commands.append(cmd);out=__import__('pathlib').Path(cmd[cmd.index('--out')+1]);out.mkdir()
        (out/'report.json').write_text(json.dumps({'status':'unknown','quality_accepted':False}))
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(matrix.subprocess,'run',run)
    args=argparse.Namespace(out=str(tmp_path/'results'),suite='reverse',policies='atomic',repeats=1,arisca=None,
                            client='/client',model='model',reasoning='high',resume=False,response_view='focused')
    matrix.run(args);assert commands[0][commands[0].index('--response-view')+1]=='focused'
    args.resume=True;args.response_view='compact'
    with pytest.raises(ValueError,match='configuration/source mismatch'):matrix.run(args)


def test_no_paged_fields_keeps_compact_response_exact():
    from netx.application.presentation import evidence_view
    record={'evidence_id':'parent','status':'unknown','result':{'reason':'timeout','patch_v':'small'},'arguments':{}}
    assert focused_view(record)==evidence_view(record)


@pytest.mark.parametrize(('operation', 'field'), [
    ('prove_component_chunk', 'leaves'),
    ('constant_repair', 'history'),
    ('propose_shared_material', 'history'),
    ('propose_shared_material', 'witnesses'),
])
def test_operation_trace_keeps_exact_coverage_and_paged_diagnostics(operation, field):
    trace = [{'status': 'proved', 'detail': 'y' * 4400},
             {'status': 'unknown', 'detail': 'timeout' * 900}]
    payload = {'status': 'unknown', 'complete': False, 'planned': 32, 'count': 8,
               'reason': 'budget', 'scope_key': 'bound', 'candidates': [], field: trace}
    record = {'operation': operation, 'evidence_id': 'a' * 64, 'result': payload}
    result = focused_view(record)['result']
    assert {key: result[key] for key in payload if key != field} == {
        key: value for key, value in payload.items() if key != field
    }
    retained = result[field]
    assert retained['field'] == '/' + field
    assert retained['text_sha256'] == hashlib.sha256(field_text(trace).encode()).hexdigest()
    assert retained['nested_status_counts'] == {'proved': 1, 'unknown': 1}
    assert result_field(record['result'], retained['field']) == trace
    assert focused_view(dict(record, operation='other'))['result'][field] == trace
