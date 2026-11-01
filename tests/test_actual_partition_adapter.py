import copy
from netx.verify import actual_hierarchy as adapter,bdd_pair
from test_actual_hierarchy import target,RTL,PROPOSAL


def test_actual_partition_uses_real_bdd_when_other_local_backends_are_unknown(tmp_path,monkeypatch):
    _,s,raw=target(tmp_path);before=copy.deepcopy((s.words,s.entries,s.solved))
    monkeypatch.setattr(adapter,'prove_pair',lambda *a,**k:{'status':'unknown'})
    monkeypatch.setattr(adapter,'_direct',lambda *a,**k:{'status':'unknown'})
    r=adapter.verify(s,RTL,PROPOSAL,raw,10,partition=True)
    assert r['status']=='proved' and all(c['bdd_attempt']['status']=='proved' for c in r['components']),r
    assert not r['overlay_admission'] and not r['proposed_expression_semantics_certified']
    assert (s.words,s.entries,s.solved)==before


def test_actual_partition_runs_real_complete_domains_and_still_checks_all_wiring(tmp_path,monkeypatch):
    _,s,raw=target(tmp_path)
    monkeypatch.setattr(adapter,'prove_pair',lambda *a,**k:{'status':'unknown'})
    monkeypatch.setattr(adapter,'_direct',lambda *a,**k:{'status':'unknown'})
    monkeypatch.setattr(bdd_pair,'prove_pair',lambda *a,**k:{'status':'unknown'})
    proposal=copy.deepcopy(PROPOSAL)
    # XOR symmetry makes this local relation equal; universal port wiring fails.
    proposal['entries'][1]['component']['inputs']={'p':'v','c':'u'}
    r=adapter.verify(s,RTL,proposal,raw,10,partition=True)
    assert r['status']=='unknown' and not r['overlay_admission'],r
    assert all(c['partition']['status']=='proved' and c['partition']['planned']==4 for c in r['components'])
    assert r['composition']['status']!='equiv'
