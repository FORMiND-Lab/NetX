from pathlib import Path
import hashlib
import itertools
import pytest
from netx.application.service import Investigation
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.iccad21 import Case2021
from netx.eco.incumbent_resubstitution import propose
from netx.eco.joint_resubstitution import search


def circuits(n=9):
    v=[f'v{i}' for i in range(n)];y=[f'y{i}' for i in range(n)];inputs=['a','b','c']+v;outputs=y+['yp','yq','o']
    header='module top('+','.join(inputs+outputs)+');input '+','.join(inputs)+';output '+','.join(outputs)+';wire p,q;xor g0(p,a,b);xor g1(q,a,c);'
    old=header+''.join(f'buf g{i+2}({o},{i_});' for i,(i_,o) in enumerate(zip(v,y)))+'not gp(yp,p);not gq(yq,q);and go(o,b,c);endmodule'
    new=header+''.join(f'not g{i+2}({o},{i_});' for i,(i_,o) in enumerate(zip(v,y)))+'buf gp(yp,p);buf gq(yq,q);xor go(o,b,c);endmodule'
    patch='module top_eco('+','.join(outputs+v+['p','q','b','c'])+');output '+','.join(outputs)+';input '+','.join(v+['p','q','b','c'])+';'+''.join(f'not g{i}({o},{i_});' for i,(i_,o) in enumerate(zip(v,y)))+'buf gp(yp,p);buf gq(yq,q);xor go(o,b,c);endmodule'
    return old,new,patch


def case_at(root,n=9):
    old,new,patch=circuits(n)
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(root/name).write_text(text)
    return Case2021(str(root)),patch


def test_incumbent_resubstitution_keeps_more_than_eight_targets_and_uses_correlated_shared_ports(tmp_path):
    from netx.providers.eco_proof import prove
    case,patch=case_at(tmp_path);assert eco_patch_cost(patch)['cost']==14
    proposals=propose(case,patch,pool_cap=32,budget_s=10.)
    assert proposals['ok'] and proposals['status']=='candidate' and proposals['incumbent_targets']==12
    best=proposals['candidates'][0];assert best['cost']==12 and best['status']=='candidate'
    assert 'SAT' in best['node_check'] and 'actual artifact unproved' in best['node_check']
    proof=prove(case,best['patch_verilog'],5.);assert proof['status']==proof['raw_source']['status']=='proved'
    assert proof['raw_source']['artifact_sha256']==hashlib.sha256(best['patch_verilog'].encode()).hexdigest()
    # Nine disjoint v_i -> y_i paths already need at least9 changes. The joint
    # library cap8 cannot repair this case from scratch; local rewriting keeps
    # the already-correct12-target incumbent instead of re-solving that task.
    joint=search(case,max_targets=8,max_cost=13,pool_cap=32,support_cap=8,budget_s=2.)
    assert not joint['ok'] and joint['status']=='unknown'


def test_shared_application_accepts_only_raw_source_proved_local_improvement(tmp_path):
    case,patch=case_at(tmp_path);app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args,timeout=30.):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':timeout})
    assert call('propose_patch',{'verilog':patch})['status']=='candidate'
    incumbent=call('combine',{'abc_timeout':5.});assert incumbent['status']=='proved' and incumbent['result']['patch_cost_audit']['cost']==14,incumbent
    text=incumbent['result']['patch_v'];before=app.ledger.get(sid)[2]
    result=call('improve_patch',{'evidence_id':incumbent['evidence_id'],'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'budget_s':15.,'abc_timeout':5.})
    assert result['status']=='proved',result
    q=result['result'];assert q['improvement']['selected_cost']==12 and q['improvement']['selected_source']=='incumbent-local'
    assert q['artifact_application']['raw_source']['status']=='proved' and app.ledger.get(sid)[2]==before
    assert len(q['improvement']['attempts'][0]['search']['candidates'])>=1 and q['improvement']['attempts'][0]['mode']=='incumbent-local'


def test_sampling_match_without_sat_equality_does_not_emit_a_certified_candidate(tmp_path,monkeypatch):
    import netx.eco.incumbent_resubstitution as local
    case,patch=case_at(tmp_path)
    class AlwaysSat(local.SatSolver):
        def solve(self,assumptions=None):return True
    monkeypatch.setattr(local,'SatSolver',AlwaysSat)
    result=local.propose(case,patch,budget_s=5.)
    assert not result['ok'] and result['sample_matches']>0 and result['sat_checks']>0


@pytest.mark.parametrize('options',[{'pool_cap':0},{'pool_cap':65},{'max_candidates':9},{'max_sat_checks':129},{'budget_s':float('nan')},{'family':'arbitrary'}])
def test_local_proposal_bounds_fail_before_search(tmp_path,options):
    case,patch=case_at(tmp_path)
    with pytest.raises(ValueError):propose(case,patch,**options)


def test_failed_local_proposals_do_not_hide_a_later_actual_source_proved_candidate(tmp_path):
    from netx.providers.patch_improvement import improve
    from netx.providers.eco_proof import prove
    old='module top(a,b,c,o);input a,b,c;output o;and g(o,a,b,c);endmodule'
    new='module top(a,b,c,o);input a,b,c;output o;wire n;and g(n,b,c);or h(o,a,n);endmodule'
    text='module top_eco(a,b,c,o);input a,b,c;output o;wire n;and g(n,b,c);or h(o,a,n);endmodule'
    for name,t in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(t)
    case=Case2021(str(tmp_path));good=search(case,max_cost=4,pool_cap=8,support_cap=4,budget_s=5.)
    assert good['ok'] and good['cost']==3
    baseline={'patch_v':text,'artifact_application':prove(case,text,5.),'source_evidence_id':'fixture','source_revision':1,'artifact_sha256':hashlib.sha256(text.encode()).hexdigest()}
    def runner(*args):return {'result':{'ok':True,'candidates':[{'patch_verilog':'not valid RTL'},
        {'patch_verilog':"module top_eco(o);output o;buf g(o,1'b0);endmodule"},good]}}
    r=improve(tmp_path,baseline,runner,budget_s=10.,abc_timeout=3.)
    assert r['status']=='proved' and r['improvement']['selected_cost']==3
    checks=r['improvement']['attempts'][0]['candidate_checks'];assert checks[0]['status']=='unsupported' and checks[1]['status']=='refuted' and checks[2]['selected']
    assert r['artifact_application']['raw_source']['status']=='proved'
