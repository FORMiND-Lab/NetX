import pytest
from netx.eco.care_joint import propose,discover
from netx.eco.cut_dag import Library,emit
from netx.eco.constant_repair import _values
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case


def test_internal_fanout_observability_can_reuse_original_dead_logic(tmp_path):
    old='module top(a,b,c,d,y,z);input a,b,c,d;output y,z;wire hidden,unused;and(hidden,a,b);or(unused,a,b);xor(y,hidden,c);or(z,hidden,d);endmodule'
    c=case(tmp_path,old,old.replace('and(hidden','or(hidden'))
    r=propose(c,budget_s=15.,max_cost=4,patterns_count=128)
    assert r['status']=='candidate',r
    assert any(p['cost']==1 and prove(c,p['patch_v'],5.)['status']=='proved' for p in r['candidates'])
    assert not r['proof_admission'] and all(not p['whole_artifact_proved'] for p in r['candidates'])
    assert r['care_discovery']['trace']


def test_partial_output_cares_can_form_a_joint_complete_two_point_repair(tmp_path):
    old='module top(a,b,c,d,y,z);input a,b,c,d;output y,z;xor(y,a,b);xor(z,c,d);endmodule'
    c=case(tmp_path,old,old.replace('xor(','xnor('));r=propose(c,budget_s=15.,patterns_count=128,max_cost=4)
    assert r['status']=='candidate' and any(p['cost']==2 and prove(c,p['patch_v'],5.)['status']=='proved' for p in r['candidates']),r
    assert any(t['scope'].startswith('word:') for t in r['care_discovery']['trace'])


def test_pair_input_interventions_keep_original_pi_sources_independent(tmp_path):
    old='module top(a,b,c,d,y,z);input a,b,c,d;output y,z;and(y,a,c);or(z,b,d);endmodule'
    c=case(tmp_path,old,old.replace('and(y,a,c);or(z,b,d);','and(y,b,c);or(z,a,d);'))
    lib=Library();offered=[]
    d=discover(c.g1,c.r2,lib,lambda t,r,**kw:offered.append(lib.describe(t,r)),lambda:None,patterns_count=128)
    plans=d['paired_cuts']['plans'];assert plans and not d['paired_cuts']['proof_admission']
    names={n:name for n,name in c.g1.net_names.items()};found=[]
    for p in plans:
        if {names[n] for n in p['targets']}!={'a','b'}:continue
        text,actual,cost=emit(c.g1,p['repairs'],lib)
        if cost==2 and prove(c,text,5.)['status']=='proved':found.append(text)
    assert found


def test_every_proposed_unary_care_replays_the_recorded_intervention(tmp_path):
    from netx.circuit.sim import simulate,pack_word_values
    from netx.eco.npn_rewire import _probe_all
    from netx.eco.word_rewire import patterns
    import numpy as np
    old='module top(a,b,c,y,z);input a,b,c;output y,z;wire t,s;and(t,a,b);or(s,a,b);xor(y,t,c);buf(z,t);endmodule'
    c=case(tmp_path,old,old.replace('and(t','or(t'));lib=Library()
    d=discover(c.g1,c.r2,lib,lambda *args,**kw:None,lambda:None,patterns_count=128)
    assignments,sample=patterns(c.g1.in_words,128);assert sample==d['sampling']['initial_sampling'];assignments+=d['sampling']['seed_assignments']
    for trace in d['trace']:
        text,actual,_=emit(c.g1,[lib.describe(trace['target'],trace['root'])],lib)
        for i,p in enumerate(assignments):
            if int(trace['care_mask_hex'],16)>>i&1:
                expected=int(trace['required_one_hex'],16)>>i&1
                # The patch's selected old-driver expression must agree with
                # the required target value, independently of PO correctness.
                original=simulate(_probe_all(c.g1),{n:np.array([p[w.name]>>j&1],dtype=np.uint64) for w in c.g1.in_words for j,n in enumerate(w.bits)},1)
                root=tuple(trace['root'])
                if root[0]=='const':value=root[1]
                elif root[0]=='old':value=int(original[root[1]][0])&1
                else:
                    kind,args=lib.nodes[root[1]];assert kind=='not' and args[0][0]=='old';value=1-(int(original[args[0][1]][0])&1)
                assert value==expected


@pytest.mark.parametrize('kwargs',[{'target_cap':0},{'support_cap':True},{'patterns_count':1025},{'budget_s':float('inf')}])
def test_care_limits_are_checked_before_graph_access(kwargs):
    with pytest.raises(ValueError):propose(None,**kwargs)
