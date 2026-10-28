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
