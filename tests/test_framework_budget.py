from benchmarks import framework


def test_fixed_flow_exposes_proof_budget_without_changing_case_deadline(tmp_path,monkeypatch):
    calls=[]
    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):
            calls.append(spec);return {'status':'unknown','evidence_id':'e','result':{}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    name,row=framework.run_case(tmp_path,'reverse',tmp_path/'test01','netx',28800,120)
    assert calls[0]['arguments']['abc_timeout']==120
    assert 28000<calls[0]['timeout']<=28800
    assert row['budget_seconds']==28800 and row['proof_timeout_seconds']==120


def test_large_eco_result_is_scored_from_full_evidence(tmp_path,monkeypatch):
    from types import SimpleNamespace
    patch='module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    full={'status':'proved','evidence_id':'e','result':{'patch_v':patch,'artifact_application':{'status':'proved'}}}
    class App:
        def __init__(self,*args):self.ledger=SimpleNamespace(evidence=lambda identity:full if identity=='e' else None)
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):return {'status':'proved','evidence_id':'e','result':{'omitted':True,'bytes':200000}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'eco2021',tmp_path/'test14','symbolic',3600)
    assert row['status']=='proved' and row['patch_cost_audit']['cost']==1
    assert row['result']['patch_v']==patch


def test_eco_portfolio_preserves_proved_artifact_after_second_timeout(tmp_path,monkeypatch):
    patch='module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    calls=[]
    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):
            calls.append(spec)
            if len(calls)==1:return {'status':'proved','evidence_id':'first','result':{'patch_v':patch,'patch_cost_audit':{'cost':1},'artifact_application':{'status':'proved'}}}
            return {'status':'unknown','evidence_id':'second','reason':'deadline','result':{}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'eco2021',tmp_path/'test14','symbolic',3600,eco_strategy='portfolio')
    assert row['status']=='proved' and row['evidence_id']=='first'
    assert row['selected_strategy']=='frontier' and row['patch_cost_audit']['cost']==1
    assert [c['arguments']['strategy'] for c in calls]==['frontier','bitwise']
    assert calls[0]['timeout']<=120 and calls[1]['timeout']<3600
    assert row['strategy_trials'][1]['status']=='unknown'
