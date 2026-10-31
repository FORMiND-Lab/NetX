from netx.providers import patch_inputs
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.iccad21 import Case2021
from netx.verify.source_patch import verify


def fixture(tmp_path):
    old='module top(a,b,y);input a,b;output y;wire t;or g(t,a,b);and h(y,t,b);endmodule'
    new=old.replace('h(y,t,b)','h(y,t,a)')
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]: (tmp_path/name).write_text(text)
    return Case2021(str(tmp_path)), 'module top_eco(t,a,y);input t,a;output y;and g(y,t,a);endmodule'


def test_care_merge_reduces_ports_with_actual_raw_source_proof(tmp_path):
    case,text=fixture(tmp_path);candidate,r=patch_inputs.optimize(case,text)
    assert r['status']=='proved',r
    assert eco_patch_cost(candidate)['cost']==2<eco_patch_cost(text)['cost']
    assert 'input t;' not in candidate
    assert r['accepted'][0]['source']=='t' and r['accepted'][0]['target']=='a'
    assert r['accepted'][0]['raw_source_proof']['status']=='proved'
    assert verify(tmp_path/'g1.v',tmp_path/'r2.v',candidate)['status']=='proved'


def test_simulation_false_positive_still_requires_equivalence(tmp_path,monkeypatch):
    case,text=fixture(tmp_path);monkeypatch.setattr(patch_inputs,'samples',lambda case:lambda text:True)
    candidate,r=patch_inputs.optimize(case,text)
    assert any(a.get('graph_proof',{}).get('status')=='refuted' for a in r['attempts'])
    assert r['status']=='proved' and verify(tmp_path/'g1.v',tmp_path/'r2.v',candidate)['status']=='proved'


def test_unknown_raw_source_does_not_accept_graph_only_proof(tmp_path,monkeypatch):
    case,text=fixture(tmp_path);monkeypatch.setattr(patch_inputs,'verify_source',lambda *a,**k:{'status':'unknown'})
    candidate,r=patch_inputs.optimize(case,text)
    assert candidate==text and not r['accepted']
    assert any(a.get('raw_source_proof',{}).get('status')=='unknown' for a in r['attempts'])


def test_no_budget_preserves_original(tmp_path):
    case,text=fixture(tmp_path)
    for options in [{'timeout':0},{'max_candidates':0}]:
        candidate,r=patch_inputs.optimize(case,text,**options)
        assert candidate==text and r['status']=='unknown'


def test_independent_inputs_not_merged(tmp_path):
    design='module top(a,b,y);input a,b;output y;and h(y,a,b);endmodule'
    for n in ['g1.v','r1.v','r2.v']:(tmp_path/n).write_text(design)
    text='module top_eco(a,b,y);input a,b;output y;and g(y,a,b);endmodule'
    candidate,r=patch_inputs.optimize(Case2021(str(tmp_path)),text)
    assert candidate==text and r['simulation_rejections']==2 and not r['accepted']


def test_escaped_old_driver_input_and_internal_names_survive():
    text='module top_eco(\\q[0] , \\q[0]_in , a);output \\q[0] ;input \\q[0]_in ,a;wire netx_merge_3;and g(netx_merge_3,\\q[0]_in ,a);not h(\\q[0] ,netx_merge_3);endmodule'
    candidate=patch_inputs.substitute(text,'q[0]_in','a')
    assert '\\q[0] ' in candidate and 'q[0]_in' not in candidate
    assert eco_patch_cost(candidate)['cost']<eco_patch_cost(text)['cost']


def test_graph_unknown_never_reaches_raw_acceptance(tmp_path,monkeypatch):
    case,text=fixture(tmp_path);monkeypatch.setattr(patch_inputs,'verify',lambda *a,**k:{'status':'unknown'})
    def unexpected(*a,**k):raise AssertionError('raw proof must follow a graph proof')
    monkeypatch.setattr(patch_inputs,'verify_source',unexpected)
    candidate,r=patch_inputs.optimize(case,text)
    assert candidate==text and not r['accepted']
    assert any(a.get('graph_proof',{}).get('status')=='unknown' for a in r['attempts'])


def test_candidate_limit_is_global(tmp_path,monkeypatch):
    case,text=fixture(tmp_path);monkeypatch.setattr(patch_inputs,'samples',lambda case:lambda text:False)
    candidate,r=patch_inputs.optimize(case,text,max_candidates=1)
    assert candidate==text and r['candidates']==1 and r['budget_exhausted']
