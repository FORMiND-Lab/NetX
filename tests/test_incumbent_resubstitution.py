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


def redundant_case(root,n=9):
    ins=['a']+[f'v{i}' for i in range(n)];outs=['z']+[f'y{i}' for i in range(n)]
    header='module top('+','.join(ins+outs)+');input '+','.join(ins)+';output '+','.join(outs)+';buf gz(z,a);'
    old=header+''.join(f'buf g{i}(y{i},v{i});' for i in range(n))+'endmodule'
    new=header+''.join(f'not g{i}(y{i},v{i});' for i in range(n))+'endmodule'
    patch='module top_eco('+','.join(outs+ins)+');output '+','.join(outs)+';input '+','.join(ins)+';buf gz(z,a);'+''.join(f'not g{i}(y{i},v{i});' for i in range(n))+'endmodule'
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(root/name).write_text(text)
    return Case2021(str(root)),patch


def test_redundant_target_removal_improves_more_than_eight_required_repairs_through_shared_application(tmp_path):
    case,patch=redundant_case(tmp_path);assert eco_patch_cost(patch)['cost']==10
    app=Investigation(tmp_path/'db');sid=app.open({'task':'eco2021','path':str(tmp_path/'g1.v'),'old_spec':str(tmp_path/'r1.v'),'golden':str(tmp_path/'r2.v')})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30.})
    assert call('propose_patch',{'verilog':patch})['status']=='candidate'
    baseline=call('combine',{'abc_timeout':5.});assert baseline['status']=='proved'
    text=baseline['result']['patch_v'];state=app.ledger.get(sid)[2]
    r=call('improve_patch',{'evidence_id':baseline['evidence_id'],'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'budget_s':15.,'abc_timeout':5.})
    q=r['result'];assert r['status']=='proved' and q['improvement']['selected_cost']==9 and q['improvement']['selected_source']=='incumbent-local'
    from netx.circuit.verilog import parse_verilog_netlist
    assert len(parse_verilog_netlist(q['patch_v']).out_words)==9 and app.ledger.get(sid)[2]==state
    assert q['artifact_application']['raw_source']['status']=='proved'
    candidates=q['improvement']['attempts'][0]['search']['candidates']
    assert any(c['removed_target']=='z' and c['target_count']==9 for c in candidates)


@pytest.mark.parametrize('target,primary',[('z',False),('a',True),('bus[0]',True)])
def test_dropping_target_rebinds_existing_old_driver_import_to_original_signal(tmp_path,target,primary):
    from netx.providers.eco_proof import prove
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.eco.iccad21 import vid
    from netx.eco.patch_artifact import logical
    pin=target if primary else 'a'
    old='module top('+vid(pin)+',o);input '+vid(pin)+';output o;'+('' if primary else 'wire '+vid(target)+';buf gz('+vid(target)+',a);')+'buf go(o,'+vid(target)+');endmodule'
    new=old.replace('buf go','not go')
    # A redundant shared-input buffer is cost-neutral to drop under cost-1.
    # XOR-zero has a strictly reducible actual cost and keeps the _in import.
    patch='module top_eco('+vid(target)+',o,'+vid(target+'_in')+');output '+vid(target)+',o;input '+vid(target+'_in')+';xor gz('+vid(target)+','+vid(target+'_in')+",1'b0);not go(o,"+vid(target+'_in')+');endmodule'
    for name,text in [('g1.v',old),('r1.v',old),('r2.v',new)]:(tmp_path/name).write_text(text)
    case=Case2021(str(tmp_path));assert prove(case,patch,5.)['status']=='proved'
    proposals=propose(case,patch,pool_cap=1,budget_s=5.,family='unary')
    best=next(c for c in proposals['candidates'] if c['removed_target']==target);assert best['cost']==1
    parsed=parse_verilog_netlist(best['patch_verilog']);assert [logical(w.name) for w in parsed.in_words]==[target]
    proof=prove(case,best['patch_verilog'],5.);assert proof['status']==proof['raw_source']['status']=='proved'


def test_node_equivalence_does_not_admit_target_removal_that_creates_feedback(tmp_path):
    from netx.eco.patch_artifact import apply
    from netx.providers.eco_proof import prove
    from netx.circuit.verilog import parse_verilog_netlist
    old='module top(a,y,z);input a;output y,z;buf gz(z,a);buf gy(y,z);endmodule'
    patch="module top_eco(a,y,z);input a;output y,z;xor gy(y,a,1'b0);buf gz(z,y);endmodule"
    for name in ['g1.v','r1.v','r2.v']:(tmp_path/name).write_text(old)
    case=Case2021(str(tmp_path));assert prove(case,patch,5.)['status']=='proved'
    unsafe='module top_eco(y,z);input y;output z;buf g(z,y);endmodule'
    with pytest.raises(ValueError,match='cyclic'):apply(case.g1,unsafe)
    r=propose(case,patch,budget_s=5.,family='unary');assert r['ok'] and r['sat_checks']>0
    for candidate in r['candidates']:
        assert candidate['removed_target']!='y'
        apply(case.g1,candidate['patch_verilog'])
        assert prove(case,candidate['patch_verilog'],5.)['raw_source']['status']=='proved'


def test_single_last_target_is_never_removed_to_emit_an_empty_patch(tmp_path):
    old='module top(a,y);input a;output y;buf g(y,a);endmodule'
    for name in ['g1.v','r1.v','r2.v']:(tmp_path/name).write_text(old)
    patch='module top_eco(y,y_in);output y;input y_in;buf g(y,y_in);endmodule'
    r=propose(Case2021(str(tmp_path)),patch,budget_s=5.,family='unary')
    assert not r['ok'] and not r['candidates']


def _masked_repair(root, expose_w=False):
    ports = 'a,b,en,y,z' if expose_w else 'a,b,en,y'
    interface = f'module top({ports});input a,b,en;output y;'
    tap = 'output z;buf tap(z,w);' if expose_w else ''
    old = interface + 'wire w;xor original(w,a,b);and downstream(y,w,en);' + tap + 'endmodule'
    new = (interface + 'wire w,disabled,extra;not mask(disabled,en);and keep(extra,b,disabled);'
           'or revised(w,a,extra);and downstream(y,w,en);' + tap + 'endmodule')
    patch = ('module top_eco(a,b,en,w);input a,b,en;output w;wire disabled,extra;'
             'not mask(disabled,en);and keep(extra,b,disabled);or revised(w,a,extra);endmodule')
    for name, text in [('g1.v', old), ('r1.v', old), ('r2.v', new)]:
        (root / name).write_text(text)
    return Case2021(str(root)), patch


@pytest.mark.parametrize('transport', ['application', 'mcp'])
def test_observable_local_replacement_is_admitted_by_application(tmp_path, transport):
    case, patch = _masked_repair(tmp_path)
    assert eco_patch_cost(patch)['cost'] == 5
    assert not propose(case, patch, family='unary')['ok']
    app = Investigation(tmp_path / 'db')
    sid = app.open({'task': 'eco2021', 'path': str(tmp_path / 'g1.v'),
                    'old_spec': str(tmp_path / 'r1.v'),
                    'golden': str(tmp_path / 'r2.v')})['session_id']

    def call(operation, arguments):
        return app.call({'session_id': sid, 'operation': operation, 'arguments': arguments, 'timeout': 30.})

    assert call('propose_patch', {'verilog': patch})['status'] == 'candidate'
    incumbent = call('combine', {'abc_timeout': 5.})
    assert incumbent['status'] == 'proved'
    arguments = {
        'evidence_id': incumbent['evidence_id'],
        'artifact_sha256': incumbent['result']['artifact_application']['artifact_sha256'],
        'budget_s': 15., 'abc_timeout': 5., 'family': 'unary',
        'observability_dont_cares': True,
    }
    before = app.ledger.get(sid)[2]
    if transport == 'application':
        result = call('improve_patch', arguments)
    else:
        import asyncio
        import json
        import os
        import sys

        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def invoke():
            env = dict(os.environ, NETX_WORKSPACE=str(app.ledger.root),
                       PYTHONPATH=str(Path(__file__).parents[1]))
            params = StdioServerParameters(command=sys.executable, args=['-m', 'netx.server.mcp'], env=env)

            def data(response):
                assert not response.isError
                return response.structuredContent or json.loads(response.content[0].text)

            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    operations = data(await client.call_tool('operations', {'session_id': sid}))
                    spec = operations['improve_patch']['schema']['properties']['observability_dont_cares']
                    assert spec['type'] == 'boolean' and spec['default'] is False
                    return data(await client.call_tool('invoke', {
                        'session_id': sid, 'operation': 'improve_patch',
                        'arguments': arguments, 'timeout': 25.,
                    }))

        result = asyncio.run(invoke())
    assert result['status'] == 'proved'
    improved = result['result']
    report = improved['improvement']
    assert report['selected_cost'] == 1
    assert report['selected_source'] == 'incumbent-local'
    assert app.ledger.get(sid)[2] == before
    search = report['attempts'][0]['search']
    assert search['observability_dont_cares'] and search['sat_checks'] > 0
    proof = improved['artifact_application']['raw_source']
    assert proof['status'] == 'proved'
    assert proof['artifact_sha256'] == hashlib.sha256(improved['patch_v'].encode()).hexdigest()


def test_observability_sat_checks_each_public_output_after_sample_filter(tmp_path, monkeypatch):
    import netx.eco.incumbent_resubstitution as local

    case, patch = _masked_repair(tmp_path, expose_w=True)
    simulate = local.simulate
    # Pretend the sample filter saw no observable inputs. The independent
    # local solver must still reject cheap substitutions that alter output z.
    monkeypatch.setattr(local, 'simulate',
                        lambda netlist, values, lanes, forced=None: simulate(netlist, values, lanes))
    result = local.propose(case, patch, family='unary', observability_dont_cares=True)
    assert result['sample_matches'] > 0 and result['sat_checks'] > 0
    assert result['observability_counterexamples'] > 0 and result['witness_rejections'] > 0
    assert not result['ok']
