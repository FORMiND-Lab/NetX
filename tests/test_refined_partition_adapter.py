import copy
import pytest
from netx.verify import bit_partition as part,bit_refine as ref,actual_hierarchy as adapter,bdd_pair
from test_actual_bit_partition import gated_pair
from test_actual_hierarchy import target,RTL,PROPOSAL


def test_complete_outer_raw_partition_requires_complete_inner_shannon_domains(monkeypatch):
    original=ref.bdd_pair;calls=[]
    def bounded_root(n,*args,**kwargs):
        calls.append(len(n.pis));return {'status':'unknown','reason':'bounded parent'} if len(n.pis)==3 else original(n,*args,**kwargs)
    monkeypatch.setattr(ref,'bdd_pair',bounded_root)
    r=part.prove_pair(gated_pair(),max_control_bits=2,refinement_depth=2)
    assert r['status']=='proved' and r['planned']==r['completed']==r['proved']==4,r
    assert r['last_leaf']['covered_cells']==r['last_leaf']['planned_cells']==4
    assert r['bdd_calls']==2 and r['identical_cofactors_reused']==2
    assert calls==[3,2,2]*2 and r['total_work']>0 and r['peak_nodes']>0


def test_last_outer_control_counterexample_survives_refined_replay():
    r=part.prove_pair(gated_pair(True),max_control_bits=2,refinement_depth=2)
    assert r['status']=='refuted' and r['proved']==3 and r['planned']==4
    assert r['counterexample']=={'control':3,'data':7} and r['counterexample_outputs']==[1,0]


def test_incomplete_inner_branch_keeps_whole_outer_partition_unknown(monkeypatch):
    original=ref.bdd_pair;calls=[]
    def partial(n,*args,**kwargs):
        calls.append(1)
        return original(n,*args,**kwargs) if len(calls)==2 else {'status':'unknown','reason':'bounded final branch'}
    monkeypatch.setattr(ref,'bdd_pair',partial)
    r=part.prove_pair(gated_pair(),max_control_bits=2,refinement_depth=1)
    assert r['status']=='unknown' and not r['complete'] and r['proved']==0 and r['planned']==4


def test_refined_actual_bodies_still_require_universal_component_input_wiring(tmp_path,monkeypatch):
    _,s,raw=target(tmp_path);before=copy.deepcopy((s.words,s.entries,s.solved));proposal=copy.deepcopy(PROPOSAL)
    monkeypatch.setattr(adapter,'prove_pair',lambda *a,**k:{'status':'unknown'})
    monkeypatch.setattr(adapter,'_direct',lambda *a,**k:{'status':'unknown'})
    monkeypatch.setattr(bdd_pair,'prove_pair',lambda *a,**k:{'status':'unknown'})
    proposal['entries'][1]['component']['inputs']={'p':'v','c':'u'}
    r=adapter.verify(s,RTL,proposal,raw,10,partition=True,refinement_depth=2)
    assert r['status']=='unknown' and r['composition']['status']!='equiv',r
    assert all(c['partition']['complete'] and c['partition']['planned']==4 for c in r['components'])
    assert not r['proposed_expression_semantics_certified'] and not r['overlay_admission']
    assert (s.words,s.entries,s.solved)==before


@pytest.mark.parametrize('depth',[4,True,-1])
def test_invalid_inner_refinement_bounds_rejected(depth):
    with pytest.raises(ValueError):part.prove_pair(gated_pair(),refinement_depth=depth)
