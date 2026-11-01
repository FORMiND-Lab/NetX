import copy,itertools,random
import pytest
from netx.circuit.netlist import Netlist,Gate,Word
from netx.circuit.sim import sim_words
from netx.verify import bdd_pair as bdd


def xor_pair():
    return Netlist(name='top',n_nets=8,pis=[0,1],pos=[2,7],
        gates=[Gate('xor',2,(0,1)),Gate('not',3,(0,)),Gate('not',4,(1,)),Gate('and',5,(0,4)),Gate('and',6,(3,1)),Gate('or',7,(5,6))],
        in_words=[Word('a',[0],True),Word('b',[1],True)],out_words=[Word('lhs',[2],False),Word('rhs',[7],False)])


@pytest.mark.parametrize('order',['word-blocks','bit-columns','control-first-output-support',[1,0]])
def test_different_boolean_constructions_are_canonical_under_each_order(order):
    r=bdd.prove_pair(xor_pair(),order=order);assert r['status']=='proved',r


def scalar(n,pattern):
    values={b:(pattern>>i)&1 for i,b in enumerate(n.pis)}
    if n.const0 is not None:values[n.const0]=0
    if n.const1 is not None:values[n.const1]=1
    for g in n.topo_gates():
        ins=[values[b] for b in g.ins];v=ins[0]
        for x in ins[1:]:
            if g.kind in ('and','nand'):v=v and x
            elif g.kind in ('or','nor'):v=v or x
            else:v=v^x
        values[g.out]=int(not v) if g.kind in ('not','nand','nor','xnor') else int(v)
    return [sum(values[b]<<i for i,b in enumerate(w.bits)) for w in n.out_words]


def test_random_gate_pairs_against_independent_complete_scalar_truth_tables():
    rng=random.Random(721)
    for trial in range(90):
        n=Netlist(name='top',n_nets=4,pis=list(range(4)),in_words=[Word('x',list(range(4)),True)])
        for _ in range(12):
            kind=rng.choice(['and','nand','or','nor','xor','xnor','not','buf']);arity=1 if kind in ('not','buf') else rng.choice([2,3])
            ins=tuple(rng.randrange(n.n_nets) for _ in range(arity));out=n.new_net();n.gates.append(Gate(kind,out,ins))
        a=[rng.randrange(n.n_nets) for _ in range(3)];b=[rng.randrange(n.n_nets) for _ in range(3)]
        if trial%3==0:b=list(a)
        n.out_words=[Word('lhs',a,False),Word('rhs',b,False)];n.pos=a+b
        expected=all((v:=scalar(n,p))[0]==v[1] for p in range(16))
        order=list(n.pis);rng.shuffle(order);r=bdd.prove_pair(n,order=order)
        assert (r['status']=='proved')==expected and r['status'] in ['proved','refuted'],r
        if not expected:
            q=sim_words(n,{k:[v] for k,v in r['counterexample'].items()});assert q['lhs']!=q['rhs']


def test_rare_last_input_mismatch_has_replayed_raw_counterexample():
    n=Netlist(name='top',n_nets=12,pis=list(range(10)),pos=[10,11],const0=11,gates=[Gate('and',10,tuple(range(10)))],
        in_words=[Word('x',list(range(10)),True)],out_words=[Word('lhs',[10],False),Word('rhs',[11],False)])
    r=bdd.prove_pair(n);assert r['status']=='refuted' and r['counterexample']=={'x':1023}


@pytest.mark.parametrize('bound',[{'max_nodes':1},{'max_work':0}])
def test_bounded_rewrite_is_unknown_not_a_prefix_proof(bound):
    r=bdd.prove_pair(xor_pair(),**bound);assert r['status']=='unknown' and r['counterexample'] is None


def test_cache_eviction_and_zero_cache_preserve_function_semantics():
    for cap in [0,1,3]:assert bdd.prove_pair(xor_pair(),max_cache=cap)['status']=='proved'


def test_duplicate_or_missing_order_and_extra_output_fail_closed():
    for order in [[0,0],[0],[0,2]]:assert bdd.prove_pair(xor_pair(),order=order)['status']=='unknown'
    n=xor_pair();n.out_words.append(Word('ignored',[0],False));n.pos.append(0)
    assert bdd.prove_pair(n)['status']=='unknown'


def test_zero_input_constants_and_changed_actual_body():
    n=Netlist(name='top',n_nets=2,const0=0,const1=1,pos=[0,1],out_words=[Word('lhs',[0],False),Word('rhs',[1],False)])
    assert bdd.prove_pair(n)['status']=='refuted'
    n.out_words[1].bits=[0];n.pos=[0,0];assert bdd.prove_pair(n)['status']=='proved'


def test_late_positive_cannot_be_admitted(monkeypatch):
    clock=[0.];original=bdd.Store.mk
    monkeypatch.setattr(bdd.time,'monotonic',lambda:clock[0])
    def slow(self,*a):
        value=original(self,*a);clock[0]=2.;return value
    monkeypatch.setattr(bdd.Store,'mk',slow)
    assert bdd.prove_pair(xor_pair(),timeout=1)['status']=='unknown'
