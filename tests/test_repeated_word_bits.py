"""Physical aliases must retain every bit position's numeric weight."""
import itertools
import pytest
from netx.poly.poly import Poly
from netx.poly.rewrite import backward_rewrite
from netx.circuit.netlist import Netlist,Word
from netx.circuit.sim import sim_words


@pytest.mark.parametrize('bits',[[0,0],[0,1,1,1],[0,1,0,1],[2,2,2,2]])
@pytest.mark.parametrize('signed',[False,True])
@pytest.mark.parametrize('mod_bits',[None,2,5])
def test_word_alias_weights_match_integer_interpretation(bits,signed,mod_bits):
    p=Poly.word(bits,signed=signed,mod_bits=mod_bits)
    for values in itertools.product((0,1),repeat=len(set(bits))):
        assignment=dict(zip(sorted(set(bits)),values))
        value=sum(assignment[b]<<i for i,b in enumerate(bits))
        if signed and assignment[bits[-1]]:value-=1<<len(bits)
        got=p.assign(assignment)
        assert got.is_const()
        if mod_bits:assert got.const_val()%(1<<mod_bits)==value%(1<<mod_bits)
        else:assert got.const_val()==value


@pytest.mark.parametrize('signed',[False,True])
def test_backward_rewrite_repeated_output_nets_matches_gate_simulation(signed):
    nl=Netlist();a=nl.new_net('a');b=nl.new_net('b');product=nl.new_net('p')
    nl.add_gate('and',product,(a,b));nl.pis=[a,b];nl.in_words=[Word('a',[a],True),Word('b',[b],True)]
    nl.pos=[a,product,product,product];nl.out_words=[Word('y',nl.pos,False)]
    p=backward_rewrite(nl,nl.pos,signed=signed,mod_bits=None)
    inputs={'a':[0,0,1,1],'b':[0,1,0,1]};expected=sim_words(nl,inputs)['y']
    for i,y in enumerate(expected):
        if signed and y&8:y-=16
        assert p.assign({a:inputs['a'][i],b:inputs['b'][i]}).const_val()==y
