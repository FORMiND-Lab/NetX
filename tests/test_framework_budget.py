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
