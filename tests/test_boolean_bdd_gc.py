import itertools,time
import pytest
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
