import copy
import pytest
from netx.circuit.netlist import Netlist,Gate,Word
from netx.circuit.sim import sim_words
from netx.verify import bit_partition as part
from netx.verify.bdd_pair import prove_pair as bdd_pair


def gated_pair(wrong=False):
    n=Netlist(name='pair',n_nets=6,pis=list(range(5)),const0=5,
              in_words=[Word('data',[0,1,2],True),Word('control',[3,4],True)])
    a=n.new_net();n.gates.append(Gate('and',a,(0,1,2,3,4)))
    n.out_words=[Word('lhs',[a],False),Word('rhs',[5 if wrong else a],False)];n.pos=[b for w in n.out_words for b in w.bits]
    return n


def test_every_raw_control_and_all_remaining_inputs_are_required():
    n=gated_pair();r=part.prove_pair(n,max_control_bits=2)
    assert r['status']=='proved' and r['complete'] and r['planned']==r['completed']==r['proved']==4,r
    assert r['controls']==[{'name':'control','width':2}] and r['last_context']=={'control':3}
    assert r['last_leaf']['input_bits']==3
    assert r['last_leaf']['compared_output_bits']==1
    assert r['bdd_calls']==2 and r['identical_cofactors_reused']==2


def test_last_control_rare_data_mismatch_is_replayed_on_uncofactored_pair():
    n=gated_pair(True);r=part.prove_pair(n,max_control_bits=2)
    assert r['status']=='refuted' and not r['complete'] and r['proved']==3 and r['completed']==4,r
    assert r['counterexample']=={'control':3,'data':7}
    observed=sim_words(n,{k:[v] for k,v in r['counterexample'].items()})
    assert observed['lhs']!=observed['rhs']


def test_unknown_leaf_keeps_full_denominator_and_stops(monkeypatch):
    count=[];original=part.prove_bdd
    def leaf(*args,**kw):
        count.append(1)
        return {'status':'unknown','reason':'bounded leaf'} if len(count)==2 else original(*args,**kw)
    monkeypatch.setattr(part,'prove_bdd',leaf)
    r=part.prove_pair(gated_pair(),max_control_bits=2)
    assert r['status']=='unknown' and r['planned']==4 and r['completed']==4 and r['proved']==3
    assert not r['complete'] and len(count)==2


def test_bad_leaf_counterexample_cannot_refute_actual_raw_pair(monkeypatch):
    monkeypatch.setattr(part,'prove_bdd',lambda *a,**k:{'status':'refuted','counterexample':{'data':0}})
    r=part.prove_pair(gated_pair(),max_control_bits=2)
    assert r['status']=='unknown' and r['counterexample'] is None and not r['complete']


def test_late_leaf_cannot_complete_partition(monkeypatch):
    clock=[0.];original=part.prove_bdd
    monkeypatch.setattr(part.time,'monotonic',lambda:clock[0])
    def late(*args,**kw):
        r=original(*args,**kw);clock[0]=2.;return r
    monkeypatch.setattr(part,'prove_bdd',late)
    r=part.prove_pair(gated_pair(),timeout=1,max_control_bits=2)
    assert r['status']=='unknown' and not r['complete'] and r['proved']==0


def test_cofactor_preprocessing_is_charged_to_leaf_and_shared_deadlines(monkeypatch):
    clock=[0.];original=part.circuit
    monkeypatch.setattr(part.time,'monotonic',lambda:clock[0])
    def late(*args,**kw):
        r=original(*args,**kw);clock[0]=2.;return r
    monkeypatch.setattr(part,'circuit',late)
    r=part.prove_pair(gated_pair(),timeout=1,max_control_bits=2)
    assert r['status']=='unknown' and not r['complete'] and r['completed']==0


def test_no_word_fits_and_extra_output_are_inconclusive():
    n=gated_pair();assert part.prove_pair(n,max_word_bits=1)['status']=='unknown'
    n.out_words.append(Word('ignored',[0],False));n.pos.append(0)
    assert part.prove_pair(n)['status']=='unknown'


@pytest.mark.parametrize('kwargs',[{'timeout':0},{'timeout':float('nan')},{'leaf_seconds':0},
    {'max_control_bits':15},{'max_control_bits':True},{'max_word_bits':10}])
def test_invalid_partition_domains_and_budgets_are_rejected(kwargs):
    with pytest.raises(ValueError):part.prove_pair(gated_pair(),**kwargs)


def test_lsb_word_assignments_with_duplicate_output_bits_are_preserved():
    n=gated_pair();n.out_words=[Word('lhs',[0,1,2,0],False),Word('rhs',[0,1,2,0],False)];n.pos=[b for w in n.out_words for b in w.bits]
    r=part.prove_pair(n,max_control_bits=2)
    assert r['status']=='proved' and r['last_leaf']['compared_output_bits']==4


def test_counterexample_replay_preserves_input_words_wider_than_machine_integer():
    n=Netlist(name='wide_pair',n_nets=74,pis=list(range(72)),const0=72,
        in_words=[Word('wide',list(range(70)),True),Word('control',[70,71],True)],
        gates=[Gate('and',73,tuple(range(72)))],pos=[73,72],
        out_words=[Word('lhs',[73],False),Word('rhs',[72],False)])
    r=part.prove_pair(n,max_control_bits=2)
    assert r['status']=='refuted' and r['proved']==3 and r['completed']==4,r
    assert r['counterexample']=={'wide':(1<<70)-1,'control':3}
    assert r['counterexample_outputs']==[1,0]
