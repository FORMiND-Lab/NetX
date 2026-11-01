import itertools,random
import numpy as np
import pytest
from netx.circuit.netlist import Netlist,Gate,Word
from netx.circuit.sim import simulate
from netx.verify.bdd_pair import prove_pair
from netx.verify.pi_cofactor import cofactor,restore


def eval_pair(n,values):
    v=simulate(n,{b:np.array([(values[w.name]>>i)&1],dtype=np.uint64) for w in n.in_words for i,b in enumerate(w.bits)},1)
    return [sum((int(v[b][0])&1)<<i for i,b in enumerate(w.bits)) for w in n.out_words]


def test_nonadjacent_bit_cofactors_match_every_original_assignment_for_random_primitives():
    rng=random.Random(51538)
    for trial in range(30):
        n=Netlist(name='pair',n_nets=8,pis=[0,2,4,6,1,3,5,7],in_words=[Word('x',[0,2,4,6],True),Word('y',[1,3,5,7],True)])
        for _ in range(15):
            kind=rng.choice(['and','nand','or','nor','xor','xnor','not','buf']);arity=1 if kind in ('not','buf') else rng.choice([2,3]);out=n.new_net();n.gates.append(Gate(kind,out,tuple(rng.randrange(out) for _ in range(arity))))
        n.out_words=[Word('lhs',[rng.randrange(n.n_nets) for _ in range(3)],False),Word('rhs',[rng.randrange(n.n_nets) for _ in range(3)],False)];n.pos=[b for w in n.out_words for b in w.bits]
        chosen=rng.sample(n.pis,3);fixed={b:rng.randrange(2) for b in chosen};v=cofactor(n,fixed)
        assert set(v.pis)==set(n.pis)-set(chosen)
        for raw in range(1<<len(v.pis)):
            values={w.name:sum(((raw>>v.pis.index(b))&1)<<i for i,b in enumerate(w.bits)) for w in v.in_words};original=restore(n,v,fixed,values)
            assert eval_pair(v,values)==eval_pair(n,original)
            for w in n.in_words:
                for i,b in enumerate(w.bits):
                    if b in fixed:assert (original[w.name]>>i)&1==fixed[b]


def test_all_bits_fixed_and_synthetic_names_do_not_alias_original_inputs():
    n=Netlist(name='pair',n_nets=2,pis=[0,1],pos=[0,1],in_words=[Word('netx_fixed_pi_0',[0],True),Word('netx_fixed_pi_0x',[1],True)],out_words=[Word('a',[0],False),Word('b',[1],False)])
    v=cofactor(n,{0:1,1:0});assert not v.pis and not v.in_words
    assert prove_pair(v)['status']=='refuted'
    assert restore(n,v,{0:1,1:0},{})=={'netx_fixed_pi_0':1,'netx_fixed_pi_0x':0}


def test_wide_counterexample_restores_holes_in_original_bit_positions():
    n=Netlist(name='pair',n_nets=72,pis=list(range(70)),const0=70,pos=[71,70],gates=[Gate('and',71,tuple(range(70)))],in_words=[Word('wide',list(range(70)),True)],out_words=[Word('lhs',[71],False),Word('rhs',[70],False)])
    fixed={0:1,35:1,69:1};v=cofactor(n,fixed);r=prove_pair(v);assert r['status']=='refuted'
    raw=restore(n,v,fixed,r['counterexample']);assert raw=={'wide':(1<<70)-1} and eval_pair(n,raw)==[1,0]


@pytest.mark.parametrize('fixed',[{2:0},{0:2},{0:True},{'0':0}])
def test_only_original_independent_boolean_bits_can_be_fixed(fixed):
    n=Netlist(name='pair',n_nets=3,pis=[0,1],pos=[2,0],gates=[Gate('xor',2,(0,1))],in_words=[Word('x',[0,1],True)],out_words=[Word('a',[2],False),Word('b',[0],False)])
    with pytest.raises(ValueError):cofactor(n,fixed)
