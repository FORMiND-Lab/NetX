from netx.circuit.netlist import Netlist,Gate,Word
from netx.verify import bdd_pair as bdd
from test_boolean_bdd_pair import xor_pair


def test_equal_outputs_released_early_do_not_hide_later_mismatch():
    n=xor_pair();n.const0=n.new_net();n.const1=n.new_net()
    n.out_words=[Word('lhs',[0,2,n.const0,2],False),Word('rhs',[0,7,n.const1,7],False)];n.pos=[b for w in n.out_words for b in w.bits]
    r=bdd.prove_pair(n,gc_fraction=.00001)
    assert r['status']=='refuted' and r['first_different_output_bit']==2
    n.out_words[1].bits[2]=n.const0;n.pos=[b for w in n.out_words for b in w.bits]
    r=bdd.prove_pair(n,gc_fraction=.00001)
    assert r['status']=='proved' and r['compared_output_bits']==4


def test_paired_schedule_is_topological_and_does_not_change_graph():
    n=xor_pair();order=bdd.paired_gate_order(n);ready=set(n.pis)
    for gate in order:
        assert all(bit in ready for bit in gate.ins);ready.add(gate.out)
    assert set(g.out for g in order)==set(g.out for g in n.topo_gates())
    assert n.pos==[2,7]
