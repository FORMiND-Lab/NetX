import pytest
from netx.circuit.netlist import Netlist,Gate,Word
from netx.verify import bit_refine as ref
from test_pi_cofactor import eval_pair


def pair(wrong=False):
    return Netlist(name='pair',n_nets=5,pis=[0,1,2],const0=3,gates=[Gate('and',4,(0,1,2))],pos=[4,3 if wrong else 4],in_words=[Word('x',[0,1,2],True)],out_words=[Word('lhs',[4],False),Word('rhs',[3 if wrong else 4],False)])


def test_both_real_shannon_halves_prove_after_inconclusive_root(monkeypatch):
    original=ref.bdd_pair;calls=[]
    def root_unknown(*a,**k):
        calls.append(1);return {'status':'unknown','reason':'bounded root'} if len(calls)==1 else original(*a,**k)
    monkeypatch.setattr(ref,'bdd_pair',root_unknown);r=ref.prove_pair(pair(),max_depth=2)
    assert r['status']=='proved' and r['complete'] and r['covered_cells']==r['planned_cells']==4
    assert [n['path'] for n in r['nodes']]==['','0','1'] and len(calls)==3


def test_positive_first_half_and_unknown_second_half_never_proves(monkeypatch):
    original=ref.bdd_pair;calls=[]
    def partial(*a,**k):
        calls.append(1);return original(*a,**k) if len(calls)==2 else {'status':'unknown','reason':'bounded node'}
    monkeypatch.setattr(ref,'bdd_pair',partial);r=ref.prove_pair(pair(),max_depth=1)
    assert r['status']=='unknown' and not r['complete'] and r['covered_cells']==1 and r['planned_cells']==2


def test_leaf_counterexample_restores_original_complete_input(monkeypatch):
    original=ref.bdd_pair;calls=[]
    def root_unknown(*a,**k):
        calls.append(1);return {'status':'unknown'} if len(calls)==1 else original(*a,**k)
    monkeypatch.setattr(ref,'bdd_pair',root_unknown);r=ref.prove_pair(pair(True),max_depth=2)
    assert r['status']=='refuted' and r['counterexample']=={'x':7} and eval_pair(pair(True),r['counterexample'])==[1,0]


def test_late_node_positive_cannot_admit_pair(monkeypatch):
    original=ref.bdd_pair;clock=[0.];monkeypatch.setattr(ref.time,'monotonic',lambda:clock[0])
    def late(*a,**k):
        r=original(*a,**k);clock[0]=2.;return r
    monkeypatch.setattr(ref,'bdd_pair',late);assert ref.prove_pair(pair(),timeout=1)['status']=='unknown'


@pytest.mark.parametrize('depth',[-1,4,True])
def test_refinement_tree_is_finitely_bounded(depth):
    with pytest.raises(ValueError):ref.prove_pair(pair(),max_depth=depth)


def test_final_trace_metadata_is_charged_before_positive_admission(monkeypatch):
    clock=[0.];original=ref.json.dumps
    monkeypatch.setattr(ref.time,'monotonic',lambda:clock[0])
    def slow_trace(value,*args,**kwargs):
        result=original(value,*args,**kwargs)
        if isinstance(value,list) and value and isinstance(value[0],dict) and 'path' in value[0]:clock[0]=2.
        return result
    monkeypatch.setattr(ref.json,'dumps',slow_trace)
    result=ref.prove_pair(pair(),timeout=1)
    assert result['status']=='unknown' and not result['complete'] and result['seconds']==2.
