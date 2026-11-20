from pathlib import Path

import pytest
from benchmarks.framework import UNARY_BOUNDARY_OPTIONS
from netx.application.service import Investigation
from netx.eco.shared_material import propose
from netx.providers.eco_proof import prove
from tests.test_npn_rewire import case


def cross_case(tmp_path):
    old='module top(a,b,c,d,control,x,y,z,guard);input a,b,c,d,control;output x,y,z,guard;wire q,r;and(q,a,b);or(r,c,d);buf(x,q);buf(y,r);xor(z,q,r);xor(guard,a,d);endmodule'
    new=old.replace('buf(x,q);buf(y,r);xor(z,q,r);','or(x,q,control);xor(y,q,control);or(z,q,r);')
    return case(tmp_path,old,new)


def test_discover_cross_driver_functions_with_shared_material_and_actual_proof(tmp_path):
    c=cross_case(tmp_path);r=propose(c,budget_s=20.)
    good=[p for p in r['candidates'] if prove(c,p['patch_v'],5.)['status']=='proved']
    assert good and min(p['cost'] for p in good)<=6,r
    assert not r['proof_admission'] and all(not p['whole_artifact_proved'] for p in good)
    assert any(set(n for n in p['program']['imports'] if n is not None)-set(c.g1.pis) for p in good)


def test_unknown_native_results_do_not_prove_lower_bounds_and_close(tmp_path,monkeypatch):
    from netx.eco import shared_material as engine
    native=engine.SatSolver;created=[]
    class Unknown:
        def __init__(self,*args,**kwargs):self.s=native(*args,**kwargs);self.closed=False;created.append(self)
        def __getattr__(self,n):return getattr(self.s,n)
        def solve(self,*args,**kwargs):return None
        def close(self):self.closed=True;self.s.close()
    monkeypatch.setattr(engine,'SatSolver',Unknown)
    r=propose(cross_case(tmp_path),budget_s=10.,seed_checks=0)
    assert r['status']=='unknown' and r['sampled_lower_bound']==0 and r['unresolved_cost_bounds']==[1,2,4,8]
    assert all(s.closed for s in created)


@pytest.mark.parametrize('kwargs',[{'source_slots':5},{'gate_slots':4},{'source_cap':True},{'max_cost':9},{'max_repairs':0},{'max_iterations':0},{'raw_only':1},{'budget_s':float('nan')}])
def test_limits_are_checked_before_accessing_graphs(kwargs):
    with pytest.raises(ValueError):propose(None,**kwargs)


def test_explicit_import_and_target_hypotheses_reduce_search_without_admission(tmp_path):
    from tests.test_shared_program import bit
    c=cross_case(tmp_path);sources=[bit(c.g1,n) for n in ['control','q','r']];targets=[bit(c.g1,n) for n in ['x','y','z']]
    r=propose(c,budget_s=10.,source_bits=sources,target_bits=targets)
    assert r['status']=='candidate' and r['sources']==sources and r['targets']==targets,r
    assert any(p['cost']==6 and prove(c,p['patch_v'],5.)['status']=='proved' for p in r['candidates'])
    assert r['limits']['source_selection']=='explicit' and not r['proof_admission']
    wrong=propose(c,budget_s=5.,source_bits=[999999],target_bits=targets)
    assert not wrong['candidates'] and 'outside allowed original' in wrong['reason']


def test_application_can_propose_and_prove_a_cascaded_patch(tmp_path):
    old='module top(a,b,c,y,z);input a,b,c;output y,z;buf(y,a);and(z,b,c);endmodule'
    target=case(tmp_path,old,old.replace('buf(y,a);','xor(y,a,b,c);'))
    from tests.test_shared_program import bit
    imports=[bit(target.g1,name) for name in ('a','b','c')]
    cuts=[bit(target.g1,'y')]
    options={'source_bits':imports,'target_bits':cuts,'source_slots':3,
             'gate_slots':2,'max_cost':5,'budget_s':10.}
    assert not propose(target,**options)['candidates']

    app=Investigation(tmp_path/'cascade')
    opened=app.open({'path':str(tmp_path/'g1.v'),'task':'eco2021',
                     'golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')})
    sid=opened['session_id']
    result=app.call({'session_id':sid,'operation':'propose_shared_material',
                     'arguments':dict(options,cascade=True),'timeout':15.})
    assert result['status']=='candidate',result
    evidence=app.ledger.evidence(result['evidence_id'])['result']
    assert evidence['limits']['cascade'] and not evidence['proof_admission']
    patch=evidence['candidates'][0]
    assert patch['cost']==5
    assert any(['gate',0] in gate[:2] for gate in patch['program']['gates'] if gate is not None)
    staged=app.call({'session_id':sid,'operation':'propose_patch',
                     'arguments':{'verilog':patch['patch_v']},'timeout':10.})
    assert staged['status']=='candidate'
    checked=app.call({'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':10.})
    assert checked['status']=='proved'
    artifact=app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']
    assert artifact['raw_source']['status']=='proved' and artifact['artifact_sha256']==patch['artifact_sha256']


def test_rectified_sites_and_shared_material_have_independent_bounds(tmp_path):
    from tests.test_shared_program import bit

    c=cross_case(tmp_path)
    sources=[bit(c.g1,n) for n in ['control','q','r']]
    targets=[bit(c.g1,n) for n in ['x','y','z']]
    too_few=propose(c,budget_s=10.,source_bits=sources,target_bits=targets,max_repairs=2)
    assert not too_few['candidates'] and too_few['limits']['max_repairs']==2
    exact=propose(c,budget_s=10.,source_bits=sources,target_bits=targets,max_repairs=3)
    assert any(p['cost']==6 and len(p['program']['repairs'])==3 and prove(c,p['patch_v'],5.)['status']=='proved'
               for p in exact['candidates'])


def test_shared_material_requires_a_cut_in_a_differing_output_cone(tmp_path):
    from tests.test_shared_program import bit

    original = 'module top(a,b,y,z);input a,b;output y,z;buf(y,a);buf(z,b);endmodule'
    target = case(tmp_path, original, original.replace('buf(y,a)', 'not(y,a)'))
    a, z = (bit(target.g1, name) for name in ('a', 'z'))
    settings = {'max_cost': 1, 'max_repairs': 1, 'seed_checks': 0, 'budget_s': 5.}
    outside = propose(target, target_bits=[z], **settings)
    assert outside['required_cut_cones'] == 1
    assert outside['sampled_lower_bound'] == 1 and not outside['candidates']

    inside = propose(target, target_bits=[a], **settings)
    assert inside['required_cut_cones'] == 1
    patch = inside['candidates'][0]['patch_v']
    assert prove(target, patch, 5.)['status'] == 'proved'


@pytest.mark.parametrize('kwargs',[{'source_bits':[True]},{'source_bits':[1,1]},{'source_bits':['a']},{'target_bits':[]},{'target_bits':[-1]},
                                  {'unary_boundaries':'yes'},{'unary_boundaries':True,'source_bits':[1]}])
def test_explicit_hypothesis_type_limits_precede_graph_access(kwargs):
    with pytest.raises(ValueError):propose(None,**kwargs)


def test_cost_bound_removes_unreachable_slots_and_keeps_program_shape(tmp_path):
    old = 'module top(a,b,y);input a,b;output y;xor(y,a,b);endmodule'
    revised = old.replace('xor(y,a,b)', 'not(y,a)')
    target = case(tmp_path, old, revised)
    result = propose(target, source_slots=4, gate_slots=3, max_cost=1, budget_s=10.)
    assert result['limits']['active_source_slots'] == 1
    assert result['limits']['active_gate_slots'] == 0
    candidate = result['candidates'][0]
    assert candidate['program']['imports'][1:] == [None] * 3
    assert candidate['program']['gates'] == [None] * 3
    assert candidate['cost'] == 1 and prove(target, candidate['patch_v'], 5.)['status'] == 'proved'


def test_unary_boundaries_recover_three_changes_in_public_eco(tmp_path):
    directory = Path(__file__).resolve().parents[1]/'benchmarks/iccad21/test10'
    app = Investigation(tmp_path/'unary')
    opened = app.open({'path':str(directory/'g1.v'),'task':'eco2021',
                       'golden':str(directory/'r2.v'),'old_spec':str(directory/'r1.v')})
    sid = opened['session_id']
    proposal = app.call({'session_id':sid,'operation':'propose_shared_material',
                         'arguments':dict(UNARY_BOUNDARY_OPTIONS,budget_s=20.),'timeout':30.})
    assert proposal['status']=='candidate'
    result = app.ledger.evidence(proposal['evidence_id'])['result']
    assert result['limits']['source_selection']=='unary boundaries'
    assert result['limits']['initial_cost_bound']==7
    assert not result['proof_admission']
    candidate = result['candidates'][0]
    assert candidate['cost']==7 and len(candidate['program']['repairs'])==3
    staged = app.call({'session_id':sid,'operation':'propose_patch',
                       'arguments':{'verilog':candidate['patch_v']},'timeout':10.})
    assert staged['status']=='candidate'
    verified = app.call({'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':20.})
    assert verified['status']=='proved'
    final = app.ledger.evidence(verified['evidence_id'])['result']
    assert final['artifact_application']['raw_source']['status']=='proved'
    assert final['patch_cost_audit']['cost']==7


def test_cli_and_live_mcp_select_exact_shared_material_artifact_then_prove(tmp_path):
    import asyncio,copy,hashlib,json,os,subprocess,sys
    c=cross_case(tmp_path);root=Path(__file__).resolve().parents[1]
    app=Investigation(tmp_path/'workspace');sid=app.open({'path':str(tmp_path/'g1.v'),'task':'eco2021','golden':str(tmp_path/'r2.v'),'old_spec':str(tmp_path/'r1.v')})['session_id'];before=copy.deepcopy(app.ledger.get(sid)[2])
    env=dict(os.environ,PYTHONPATH=str(root));args={'budget_s':10.,'max_repairs':3,'source_bits':[next(n for n,v in c.g1.net_names.items() if v==name) for name in ['control','q','r']],'target_bits':[next(n for n,v in c.g1.net_names.items() if v==name) for name in ['x','y','z']]}
    call=subprocess.run([sys.executable,'-m','netx.cli','--workspace',str(app.ledger.root),'call',sid,'propose_shared_material','--args',json.dumps(args),'--timeout','30'],cwd=root,env=env,text=True,capture_output=True,check=True)
    cli=json.loads(call.stdout);assert cli['status']=='candidate' and app.ledger.get(sid)[2]==before
    async def run():
        from mcp import ClientSession,StdioServerParameters
        from mcp.client.stdio import stdio_client
        def unpack(v):return v.structuredContent or json.loads(v.content[0].text)
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(env,NETX_WORKSPACE=str(app.ledger.root)))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize();response=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'propose_shared_material','arguments':args,'timeout':30.}));assert response['status']=='candidate'
                text=unpack(await client.call_tool('inspect_evidence',{'evidence_id':response['evidence_id'],'field':'/candidates/0/patch_v'}))['text']
                assert app.ledger.get(sid)[2]==before
                await client.call_tool('invoke',{'session_id':sid,'operation':'propose_patch','arguments':{'verilog':text},'timeout':30.})
                checked=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'combine','arguments':{'abc_timeout':5.},'timeout':30.}));return response,checked,text
    response,checked,text=asyncio.run(run());assert checked['status']=='proved'
    a=app.ledger.evidence(cli['evidence_id']);b=app.ledger.evidence(response['evidence_id'])
    assert a['result']['candidates'][0]['artifact_sha256']==b['result']['candidates'][0]['artifact_sha256']==hashlib.sha256(text.encode()).hexdigest()
    assert b['status']=='candidate' and not b['result']['proof_admission']
    assert app.ledger.evidence(checked['evidence_id'])['result']['artifact_application']['raw_source']['status']=='proved'


