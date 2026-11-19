import itertools,time
import pytest
from netx.circuit.netlist import Gate, Netlist, Word
from netx.verify import bdd_pair as bdd
from test_boolean_bdd_pair import test_random_gate_pairs_against_independent_complete_scalar_truth_tables as random_check
from test_boolean_bdd_pair import xor_pair


def evaluate(store,root,bits):
    while root>=2:
        var=store.level(root)
        lo,hi=store.children(root)
        root=hi if bits[var] else lo
    return root


def test_repeated_compaction_discards_cached_ids_and_preserves_all_roots():
    s=bdd.Store(5,time.monotonic()+10,1000,1000000,20)
    roots={i:s.mk(i,0,1) for i in range(5)}
    roots[5]=s.apply('xor',roots[0],roots[1])
    roots[6]=s.apply('xor',roots[0],roots[1]^1)
    assert roots[6]==roots[5]^1
    assert s.mk(0,1,0)==roots[0]^1
    expected={k:[evaluate(s,v,bits) for bits in itertools.product(range(2),repeat=5)] for k,v in roots.items()}
    for i in range(30):
        # Unretained intermediate nodes/cache entries must not keep old IDs.
        x=s.apply('xor',roots[5],roots[2]);s.apply('or',x,roots[3])
        roots=s.collect(roots)
        assert not s.cache
        assert len(s.unique)==s.node_count
        for k,v in roots.items():
            assert [evaluate(s,v,bits) for bits in itertools.product(range(2),repeat=5)]==expected[k]
        assert s.apply('xor',roots[0],roots[1])==roots[5]
    assert s.collections==30 and s.reclaimed>0


def test_frequent_gc_random_pairs_exhaustive_all_primitive_semantics(monkeypatch):
    original=bdd.prove_pair;collections=[]
    def force(*args,**kwargs):
        r=original(*args,**kwargs,max_nodes=1000,gc_fraction=.001)
        collections.append(r.get('collections',0));return r
    monkeypatch.setattr(bdd,'prove_pair',force);random_check()
    assert sum(collections)>=80


@pytest.mark.parametrize('fraction',[0,-1,float('nan'),float('inf'),1.1])
def test_invalid_gc_thresholds_are_rejected(fraction):
    with pytest.raises(ValueError):bdd.prove_pair(xor_pair(),gc_fraction=fraction)


def test_collection_deadline_cannot_produce_positive(monkeypatch):
    clock=[0.];original=bdd.Store.collect
    monkeypatch.setattr(bdd.time,'monotonic',lambda:clock[0])
    def slow(self,*args):
        value=original(self,*args);clock[0]=2.;return value
    monkeypatch.setattr(bdd.Store,'collect',slow)
    r=bdd.prove_pair(xor_pair(),timeout=1,gc_fraction=.000001)
    assert r['status']=='unknown'

def test_node_limited_gate_reclaims_dead_nodes_before_recomputing():
    # This graph fills the node store during a wide OR even with only 25
    # nodes allowed. Unreachable temporaries can be dropped before the retry.
    gates = [
        Gate('or', 15, (4, 2, 6, 8)), Gate('xor', 18, (2, 7)),
        Gate('xor', 19, (6, 8)), Gate('or', 21, (18, 3, 19)),
        Gate('or', 24, (18, 6, 1, 0)), Gate('or', 26, (2, 21)),
        Gate('or', 29, (26, 15, 2, 2)), Gate('not', 31, (24,)),
        Gate('not', 32, (31,)), Gate('xor', 33, (24, 29)),
        Gate('xor', 34, (24, 33)),
    ]
    inputs = list(range(9))
    n = Netlist(n_nets=35, pis=inputs, pos=[24, 29, 32, 34], gates=gates,
                in_words=[Word('x', inputs, True)],
                out_words=[Word('lhs', [24, 29], False), Word('rhs', [32, 34], False)])
    proof = bdd.prove_pair(n, max_nodes=25)
    assert proof['status'] == 'proved' and proof['compared_output_bits'] == 2
    assert proof['node_limit_retries'] == 1 and proof['peak_nodes'] == 25
