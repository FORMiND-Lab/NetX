import pytest
from netx.eco.care_seeds import differences
from netx.eco.care_joint import propose
from netx.circuit.verilog import parse_verilog_netlist
from netx.eco.constant_repair import _values
from tests.test_npn_rewire import case


def test_seeded_rare_difference_is_replayed_and_solver_closed(monkeypatch):
    from netx.eco import care_seeds
    real=care_seeds.SatSolver;closed=[];budgets=[]
    class Tracked(real):
        def solve(self,*args,**kwargs):budgets.append(kwargs.get('conflicts'));return super().solve(*args,**kwargs)
        def close(self):closed.append(True);return super().close()
    monkeypatch.setattr(care_seeds,'SatSolver',Tracked)
    a=parse_verilog_netlist("module top(a,b,y);input a,b;output y;and(y,a,b);endmodule")
    b=parse_verilog_netlist("module top(a,b,y);input a,b;output y;buf(y,1'b0);endmodule")
    r=differences(a,b,conflicts=321,max_witnesses=2,max_checks=2)
    assert r['witnesses'] and closed==[True] and budgets==[321]
    assert all(_values(a,w['inputs'])!=_values(b,w['inputs']) and w['resimulation_checked'] for w in r['witnesses'])
    assert not r['proof_admission']


def test_unknown_and_all_unsat_do_not_become_equivalence_admission(monkeypatch):
    from netx.eco import care_seeds
    n=parse_verilog_netlist('module top(a,y);input a;output y;buf(y,a);endmodule')
    positive=differences(n,n);assert positive['status']=='observed' and not positive['proof_admission'] and not positive['witnesses']
    monkeypatch.setattr(care_seeds.SatSolver,'solve',lambda *args,**kwargs:None)
    unknown=differences(n,n);assert unknown['unknown_checks']==1 and unknown['status']=='observed' and not unknown['witnesses']


def test_solver_is_closed_even_if_independent_replay_rejects_model(monkeypatch):
    from netx.eco import care_seeds
    n=parse_verilog_netlist('module top(a,y);input a;output y;buf(y,a);endmodule');closed=[]
    monkeypatch.setattr(care_seeds.SatSolver,'solve',lambda *args,**kwargs:True)
    monkeypatch.setattr(care_seeds.SatSolver,'value',lambda *args,**kwargs:True)
    real_close=care_seeds.SatSolver.close
    def close(self):closed.append(True);real_close(self)
    monkeypatch.setattr(care_seeds.SatSolver,'close',close)
    with pytest.raises(ValueError,match='independent original-graph replay'):differences(n,n)
    assert closed==[True]


def test_native_seeds_repair_a_difference_missed_by_deliberately_weak_samples(tmp_path,monkeypatch):
    from netx.domain.identity import digest
    from netx.providers.eco_proof import prove
    old="module top(a,b,y);input a,b;output y;and(y,a,b);endmodule";new=old.replace('and(y,a,b)',"buf(y,1'b0)");c=case(tmp_path,old,new)
    def weak(words,count,seed=48071):
        rows=[{w.name:0 for w in words} for _ in range(count)];return rows,{'patterns':count,'assignments_sha256':digest(rows)}
    monkeypatch.setattr('netx.eco.care_joint.patterns',weak)
    off=propose(c,budget_s=10.,seed_checks=0,pair_mode='all',patterns_count=128,unary_fallback=False)
    assert off['status']=='unknown' and not off['candidates']
    on=propose(c,budget_s=10.,seed_checks=32,pair_mode='all',patterns_count=128,unary_fallback=False)
    assert on['care_discovery']['sampling']['seed_assignments'] and on['candidates'],on
    assert prove(c,on['candidates'][0]['patch_v'],5.)['status']=='proved'
    assert not on['proof_admission'] and not on['candidates'][0]['whole_artifact_proved']


@pytest.mark.parametrize('kwargs',[{'conflicts':True},{'max_checks':0},{'max_witnesses':17}])
def test_seed_limits_are_checked_before_graph_access(kwargs):
    with pytest.raises(ValueError):differences(None,None,**kwargs)
