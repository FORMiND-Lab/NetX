import copy
import numpy as np
import pytest
from netx.circuit.netlist import Netlist,Gate,Word
from netx.circuit.sim import sim_words
from netx.verify import bit_pair as enum


def xor_pair():
    # lhs uses XOR; rhs is an independently constructed SOP.
    return Netlist(name='top',n_nets=8,pis=[0,1],pos=[2,7],
        gates=[Gate('xor',2,(0,1)),Gate('not',3,(0,)),Gate('not',4,(1,)),
               Gate('and',5,(0,4)),Gate('and',6,(3,1)),Gate('or',7,(5,6))],
        in_words=[Word('a',[0],True),Word('b',[1],True)],
        out_words=[Word('lhs',[2],False),Word('rhs',[7],False)])


@pytest.mark.parametrize('chunk',[1,3,64,65536])
def test_independent_xor_and_sop_all_inputs_and_chunk_boundaries(chunk):
    r=enum.prove_pair(xor_pair(),chunk_patterns=chunk)
    assert r['status']=='proved' and r['complete'] and r['covered_patterns']==r['planned_patterns']==4


@pytest.mark.parametrize(('start', 'count'), [
    ((1 << 25) - (1 << 16), 1 << 16),
    ((1 << 24) - 64, 128),
    ((1 << 24) - 5, 69),
])
def test_packed_counters_preserve_every_pi_lane_and_padding(start, count):
    pis = list(reversed(range(25)))
    index = np.arange(start, start + count, dtype=np.uint64)
    lanes = (count + 63) // 64
    packed = enum._counter_inputs(pis, start, count)
    for bit, net in enumerate(pis):
        expected = enum._pack((index >> np.uint64(bit)) & np.uint64(1), lanes)
        assert packed[net].tobytes() == expected.tobytes()


def test_last_input_only_mismatch_prevents_prefix_proof():
    n=Netlist(name='top',n_nets=12,pis=list(range(10)),pos=[10,11],const0=11,
        gates=[Gate('and',10,tuple(range(10)))],in_words=[Word('x',list(range(10)),True)],
        out_words=[Word('lhs',[10],False),Word('rhs',[11],False)])
    seen=[];r=enum.prove_pair(n,chunk_patterns=64,progress=lambda q:seen.append(q['status']))
    assert r['status']=='refuted' and not r['complete'] and set(seen)=={'unknown'}
    assert r['counterexample']=={'x':1023} and r['counterexample_pattern']==1023
    assert sim_words(n,{'x':[1023]})=={'lhs':[1],'rhs':[0]}


def test_both_word_bits_and_bit_order_are_checked():
    n=xor_pair();n.out_words=[Word('lhs',[0,1],False),Word('rhs',[1,0],False)];n.pos=[0,1,1,0]
    r=enum.prove_pair(n);assert r['status']=='refuted'
    vals=sim_words(n,{k:[v] for k,v in r['counterexample'].items()})
    assert vals['lhs']!=vals['rhs'] and [vals['lhs'][0],vals['rhs'][0]]==r['counterexample_outputs']


def test_resource_bound_does_not_simulate_an_incomplete_prefix(monkeypatch):
    def forbidden(*a,**k):raise AssertionError('simulation must not start')
    monkeypatch.setattr(enum,'simulate',forbidden)
    r=enum.prove_pair(xor_pair(),max_patterns=3)
    assert r['status']=='unknown' and r['covered_patterns']==0 and r['planned_patterns']==4


def test_late_positive_is_unknown(monkeypatch):
    clock=[0.0];original=enum.simulate
    monkeypatch.setattr(enum.time,'monotonic',lambda:clock[0])
    def slow(*a,**k):
        values=original(*a,**k);clock[0]=2;return values
    monkeypatch.setattr(enum,'simulate',slow)
    r=enum.prove_pair(xor_pair(),timeout=1)
    assert r['status']=='unknown' and not r['complete']


@pytest.mark.parametrize('damage',['pi_alias','extra_po','unequal_width'])
def test_invalid_or_incomplete_comparison_scope_fails_closed(damage):
    n=xor_pair()
    if damage=='pi_alias':n.in_words[1].bits=[0];n.pis=[0,0]
    elif damage=='extra_po':n.out_words.append(Word('ignored',[0],False));n.pos.append(0)
    else:n.out_words[1].bits=[7,0];n.pos=[2,7,0]
    r=enum.prove_pair(n);assert r['status']=='unknown' and not r['complete']


def test_zero_input_constant_graph_is_fully_checked():
    n=Netlist(name='top',n_nets=2,const0=0,const1=1,pos=[0,1],out_words=[Word('lhs',[0],False),Word('rhs',[1],False)])
    r=enum.prove_pair(n)
    assert r['status']=='refuted' and r['counterexample']=={} and r['counterexample_pattern']==0


def test_invalid_budget_cannot_enable_unbounded_run():
    for kwargs in [{'timeout':float('nan')},{'max_patterns':1<<26},{'chunk_patterns':True}]:
        with pytest.raises(ValueError):enum.prove_pair(xor_pair(),**kwargs)
