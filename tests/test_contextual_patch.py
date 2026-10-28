from netx.eco.iccad21 import Case2021
from netx.providers import contextual_patch
from netx.eco.patch_artifact import verify
from netx.domain.patch_cost import eco_patch_cost
from netx.circuit.verilog import parse_verilog_netlist
from netx.sat.structural_match import verified_matches


def case(tmp_path,old,new):
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    return Case2021(str(tmp_path))


def test_patch_reuses_existing_logic_only_after_actual_application_proof(tmp_path):
    old='module top(a,b,c,y);input a,b,c;output y;wire t;and g(t,a,b);or h(y,t,c);endmodule'
    new=old.replace('or h','xor h');c=case(tmp_path,old,new)
    patch='module top_eco(a,b,c,y);input a,b,c;output y;wire p;and g(p,a,b);xor h(y,p,c);endmodule'
    candidate,report=contextual_patch.optimize(c,patch)
    assert report['status']=='proved',report
    assert eco_patch_cost(candidate)['cost']==3<eco_patch_cost(patch)['cost']
    assert 'input t;' in candidate and 'input a;' not in candidate
    assert verify(c,candidate)['status']=='proved'


def test_bad_match_never_replaces_the_valid_original(monkeypatch,tmp_path):
    old='module top(a,b,c,y);input a,b,c;output y;wire t;and g(t,a,b);or h(y,t,c);endmodule'
    c=case(tmp_path,old,old.replace('or h','xor h'))
    patch='module top_eco(a,b,c,y);input a,b,c;output y;wire p;and g(p,a,b);xor h(y,p,c);endmodule'
    def false_match(a,b,**kw):return {b.pos[0]:(a.pis[0],False)}
    monkeypatch.setattr(contextual_patch,'verified_matches',false_match)
    candidate,report=contextual_patch.optimize(c,patch)
    assert candidate==patch and report['status']=='unknown'
    assert report['artifact_application']['status']=='refuted'


def test_target_fanout_is_excluded_before_representative_selection(monkeypatch,tmp_path):
    old='module top(a,y);input a;output y;wire d;not g(y,a);not h(d,y);endmodule'
    new='module top(a,y);input a;output y;buf g(y,a);endmodule'
    c=case(tmp_path,old,new);patch='module top_eco(a,y);input a;output y;wire p;not g(p,a);not h(y,p);endmodule'
    observed=[];real=contextual_patch.verified_matches
    def track(a,b,**kw):observed.append(kw['eligible_a']);return real(a,b,**kw)
    monkeypatch.setattr(contextual_patch,'verified_matches',track)
    candidate,report=contextual_patch.optimize(c,patch)
    unstable={n for n,name in c.g1.net_names.items() if name in ('y','d')}
    assert not observed[0]&unstable
    assert verify(c,candidate)['status']=='proved'


def test_eligible_pool_retains_a_later_equivalent_representative():
    nl=parse_verilog_netlist('module top(a,y);input a;output y;wire n;not g(n,a);not h(y,n);endmodule')
    result=verified_matches(nl,nl,lanes=1,eligible_a={nl.pos[0]})
    assert result[nl.pis[0]]==(nl.pos[0],False)
