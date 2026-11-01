import pytest
from netx.circuit.netlist import Netlist,Word,Gate
from netx.circuit.sim import sim_words
from netx.verify.component_graphs import join_actual_module


def circuit(kind='xor'):
    return Netlist(name='top',n_nets=3,pis=[0,1],pos=[2],gates=[Gate(kind,2,(0,1))],
       in_words=[Word('a',[0],True),Word('b',[1],True)],out_words=[Word('y',[2],False)])


def test_distinct_bodies_share_only_explicitly_bound_original_inputs():
    n=circuit();binding={'a':n.in_words[0],'b':n.in_words[1]}
    j=join_actual_module(n,n.out_words[0],circuit(),binding,'y')
    q=sim_words(j,{'a':[0,0,1,1],'b':[0,1,0,1]})
    assert q['lhs']==q['rhs']==[0,1,1,0]
    j=join_actual_module(n,n.out_words[0],circuit('and'),binding,'y')
    q=sim_words(j,{'a':[0,0,1,1],'b':[0,1,0,1]})
    assert q['lhs']!=q['rhs']


def test_binding_original_internal_word_retains_its_actual_fanin():
    n=Netlist(name='top',n_nets=4,pis=[0,1],pos=[3],gates=[Gate('xor',2,(0,1)),Gate('not',3,(2,))],
        in_words=[Word('a',[0],True),Word('b',[1],True)],out_words=[Word('y',[3],False)])
    a=Netlist(name='top',n_nets=2,pis=[0],pos=[1],gates=[Gate('not',1,(0,))],in_words=[Word('v',[0],True)],out_words=[Word('z',[1],False)])
    j=join_actual_module(n,n.out_words[0],a,{'v':Word('unproved_word',[2],True)},'z')
    assert j.pis==[0,1] and 2 in j.driver_map()
    q=sim_words(j,{'a':[0,0,1,1],'b':[0,1,0,1]})
    assert q['lhs']==q['rhs']==[1,0,0,1]


@pytest.mark.parametrize('bad',[{}, {'a':Word('bad',[0,1],True),'b':Word('b',[1],True)}])
def test_missing_or_width_mismatched_actual_port_binding_rejected(bad):
    n=circuit()
    with pytest.raises(ValueError):join_actual_module(n,n.out_words[0],circuit(),bad,'y')


def test_extra_actual_output_cannot_be_silently_ignored():
    n=circuit();actual=circuit();actual.out_words.append(Word('extra',[0],False));actual.pos.append(0)
    with pytest.raises(ValueError):join_actual_module(n,n.out_words[0],actual,{'a':n.in_words[0],'b':n.in_words[1]},'y')


def test_source_input_names_do_not_collide_with_pair_output_names():
    n=circuit();n.in_words[0].name='lhs';n.in_words[1].name='rhs'
    j=join_actual_module(n,n.out_words[0],circuit(),{'a':n.in_words[0],'b':n.in_words[1]},'y')
    assert len({w.name for w in j.in_words+j.out_words})==4
