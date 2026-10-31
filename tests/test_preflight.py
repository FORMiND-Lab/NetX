import argparse
import copy
import hashlib
import json
import sys
from pathlib import Path
import pytest
from benchmarks import preflight


def record(artifact='module top(input a, output z); assign z=a; endmodule'):
    return {'operation':'recover','status':'proved','session_id':'s','target_digest':'t','evidence_id':'e',
            'result':{'status':'proved','artifact_status':'proved','candidate_verilog':artifact,
                      'outputs_total':1,'proved_outputs':1,
                      'outputs':[{'po':'z','status':'proved','proof':'exhaustive'}],
                      'artifact_proof':{'status':'proved','artifact_sha256':hashlib.sha256(artifact.encode()).hexdigest(),
                                        'outputs':[{'po':'z','status':'proved','method':'exhaustive'}]}}}


def test_gate_requires_actual_full_proof_and_recomputes_cost(tmp_path):
    source=tmp_path/'source.v'
    source.write_text('module top(input a, output z); wire x; not g1(x,a); not g2(z,x); endmodule')
    r=record();accepted,cost,_=preflight.gate(r,source)
    assert accepted and cost['cost']==0 and cost['original_cost']>0
    bads=[]
    for status in ('candidate','unknown','observed'):
        b=copy.deepcopy(r);b['status']=status;bads.append(b)
    b=copy.deepcopy(r);b['result']['candidate_verilog']+=' ';bads.append(b)
    b=copy.deepcopy(r);b['result']['artifact_proof']['outputs']=[];bads.append(b)
    b=copy.deepcopy(r);b['result']['artifact_proof']['outputs'][0]['po']='different';bads.append(b)
    b=copy.deepcopy(r);b['result']['outputs_total']=2;bads.append(b)
    b=copy.deepcopy(r);b['result']['artifact_status']='unknown';bads.append(b)
    for b in bads:assert not preflight.gate(b,source)[0]
    # A claimed quality flag cannot bypass actual emitted RTL scoring.
    expensive=record(source.read_text());expensive['result']['quality_accepted']=True
    accepted,cost,_=preflight.gate(expensive,source)
    assert not accepted and cost['cost']==cost['original_cost']


def test_preflight_charges_opening_and_never_restarts_case_clock(monkeypatch):
    now=[112.];monkeypatch.setattr(preflight.time,'monotonic',lambda:now[0])
    r=record();requests=[]
    class App:
        ledger=argparse.Namespace(evidence=lambda eid:r)
        def call(self,request):requests.append(request);now[0]+=3;return {'evidence_id':'e','result':{'omitted':True}}
    config=preflight.settings(argparse.Namespace(suite='reverse',preflight_seconds=30))
    monkeypatch.setattr(preflight,'gate',lambda *a:(True,{'cost':0},'passed'))
    opened={'session_id':'s','target_digest':'t','status':'observed'}
    phase=preflight.run(App(),opened,Path('unused'),100.,20.,config)
    assert requests[0]['timeout']==8 and requests[0]['arguments']['abc_timeout']==2
    assert phase['opening_seconds']==12 and phase['operation_seconds']==3 and phase['seconds_from_case_start']==15
    assert phase['accepted']
    now[0]=121.;requests.clear()
    phase=preflight.run(App(),opened,Path('unused'),100.,20.,config)
    assert not phase['accepted'] and not requests
    now[0]=118.
    phase=preflight.run(App(),opened,Path('unused'),100.,20.,config)
    assert not phase['accepted'] and phase['reason']=='case deadline exhausted before preflight acceptance'


@pytest.mark.parametrize('seconds',[-1,float('nan'),float('inf'),28801])
def test_invalid_preflight_limits(seconds):
    with pytest.raises(ValueError):preflight.settings(argparse.Namespace(suite='reverse',preflight_seconds=seconds))


def test_preflight_is_explicit_and_reverse_only():
    assert not preflight.settings(argparse.Namespace(suite='both'))['enabled']
    with pytest.raises(ValueError):preflight.settings(argparse.Namespace(suite='both',preflight_seconds=30))
    with pytest.raises(ValueError):preflight.settings(argparse.Namespace(suite='reverse',preflight_proof_timeout=0))


@pytest.mark.parametrize('seconds,expect_model',[(15.,False),(.001,True)])
def test_real_runner_keeps_preflight_and_model_accounting_separate(tmp_path,seconds,expect_model):
    from benchmarks.gpt_agent import run
    marker=tmp_path/'model-started'
    client=tmp_path/'client'
    client.write_text(f'#!{sys.executable}\nimport sys\nfrom pathlib import Path\n'
                      f'if "--version" in sys.argv: print("test-client")\n'
                      f'else: Path({str(marker)!r}).write_text("started")\n')
    client.chmod(0o755)
    out=tmp_path/'trial'
    args=argparse.Namespace(suite='reverse',case='test01',out=str(out),budget=30.,client=str(client),
                            model='test-double-no-inference',reasoning='high',policy='mixed',preflight_seconds=seconds)
    run(args)
    report=json.loads((out/'report.json').read_text());manifest=json.loads((out/'manifest.json').read_text())
    assert marker.exists()==report['model_started']==expect_model
    assert manifest['budget_seconds']==30 and manifest['preflight']['seconds']==seconds
    assert report['seconds']>=report['preflight']['seconds_from_case_start']
    assert (out/'workspace/investigations.sqlite3').exists()
    if expect_model:
        assert report['status']=='unknown' and not report['quality_accepted']
        assert not report['usage_complete'] and report['usage']=={}  # Missing usage is not zero.
        assert 0<report['agent_budget_seconds_at_start']<30 and not (out/'candidate.v').exists()
    else:
        assert report['status']=='proved' and report['quality_accepted']
        assert report['solution_source']=='preflight' and report['usage_complete']
        assert report['usage']['input_tokens']==report['usage']['output_tokens']==report['model_seconds']==0
        assert report['calls']==[] and (out/'candidate.v').exists()
        evidence=json.loads((out/'evidence.json').read_text())
        assert [r['operation'] for r in evidence['records']]==['overview','recover']
