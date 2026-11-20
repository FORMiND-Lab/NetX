import json
import pytest
from benchmarks import framework
from netx.api.session import MAX_PROOF_TIMEOUT


@pytest.mark.parametrize("proof_timeout", [120, 600, MAX_PROOF_TIMEOUT])
def test_fixed_flow_exposes_proof_budget_without_changing_case_deadline(tmp_path,monkeypatch,proof_timeout):
    calls=[]
    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):
            calls.append(spec);return {'status':'unknown','evidence_id':'e','result':{}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    name,row=framework.run_case(tmp_path,'reverse',tmp_path/'test01','netx',28800,proof_timeout)
    assert calls[0]['arguments']['abc_timeout']==proof_timeout
    assert 28000<calls[0]['timeout']<=28800
    assert row['budget_seconds']==28800 and row['proof_timeout_seconds']==proof_timeout
    assert row['proof_budget']['effective_backend_seconds']==proof_timeout
    assert row['proof_budget']['api_maximum_backend_seconds']==MAX_PROOF_TIMEOUT
    assert row['proof_budget']['operation_deadline_seconds']==calls[0]['timeout']


def test_large_eco_result_is_scored_from_full_evidence(tmp_path,monkeypatch):
    from types import SimpleNamespace
    patch='module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    full={'status':'proved','evidence_id':'e','result':{'patch_v':patch,'artifact_application':{'status':'proved'}}}
    class App:
        def __init__(self,*args):self.ledger=SimpleNamespace(evidence=lambda identity:full if identity=='e' else None)
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):return {'status':'proved','evidence_id':'e','result':{'omitted':True,'bytes':200000}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'eco2021',tmp_path/'test14','symbolic',3600)
    assert row['status']=='proved' and row['patch_cost_audit']['cost']==1
    assert row['result']['patch_v']==patch


def test_eco_portfolio_preserves_proved_artifact_after_second_timeout(tmp_path,monkeypatch):
    patch='module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    calls=[]
    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):
            calls.append(spec)
            if len(calls)==1:return {'status':'proved','evidence_id':'first','result':{'patch_v':patch,'patch_cost_audit':{'cost':1},'artifact_application':{'status':'proved'}}}
            return {'status':'unknown','evidence_id':'second','reason':'deadline','result':{}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'eco2021',tmp_path/'test14','symbolic',3600,eco_strategy='portfolio')
    assert row['status']=='proved' and row['evidence_id']=='first'
    assert row['selected_strategy']=='frontier' and row['patch_cost_audit']['cost']==1
    assert [c['arguments']['strategy'] for c in calls]==['frontier','bitwise']
    assert calls[0]['timeout']<=120 and calls[1]['timeout']<3600
    assert row['strategy_trials'][1]['status']=='unknown'


def test_guided_eco_keeps_a_source_bound_patch_after_later_failures():
    from hashlib import sha256
    import time
    from netx.application.eco_portfolio import guided

    hashes = {'g1.v': 'old', 'r2.v': 'new'}
    patch = 'module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    checksum = sha256(patch.encode()).hexdigest()
    calls = []

    def proved(cost, sources):
        return {'cec': 'equiv', 'patch_v': patch, 'patch_cost_audit': {'cost': cost},
                'artifact_application': {'status': 'proved', 'artifact_sha256': checksum,
                    'raw_source': {'status': 'proved', 'artifact_sha256': checksum,
                                   'source_sha256': sources}}}

    def run(operation, arguments, limit, candidate):
        calls.append((operation, arguments))
        assert 0 < limit < 40
        if operation == 'propose_pi_functions':
            return {'result': {'status': 'candidate', 'candidates': [{'patch_v': patch}]}}
        if operation == 'combine':
            assert candidate == patch
            return {'result': proved(3, hashes)}
        if operation == 'solve':
            return {'result': proved(1, {'g1.v': 'different', 'r2.v': 'new'})}
        return {'timeout': True, 'reason': 'deadline exceeded'}

    result = guided(run, hashes, budget_s=40., deadline_monotonic=time.monotonic() + 40.)
    assert result['selected_tactic'] == 'paired-pi'
    assert result['patch_v'] == patch and result['patch_cost_audit']['cost'] == 3
    assert result['first_verified_seconds'] is not None
    paired_proof, = [a for a in result['tactic_attempts'] if a['tactic'] == 'paired-pi' and a['status'] == 'proved']
    assert paired_proof['artifact_sha256'] == checksum
    frontier, = [a for a in result['tactic_attempts'] if a['tactic'] == 'frontier']
    assert frontier['status'] == 'unknown'
    assert any(a['reason'] == 'deadline exceeded' for a in result['tactic_attempts'])
    assert [args['strategy'] for operation, args in calls if operation == 'solve'] == ['frontier']


def test_guided_eco_retries_timed_out_material_search_after_frontier():
    from hashlib import sha256
    import time
    from netx.application.eco_portfolio import MATERIAL_OPTIONS, guided

    hashes = {'g1.v': 'old', 'r2.v': 'new'}
    patch = 'module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    checksum = sha256(patch.encode()).hexdigest()
    material_limits = []

    def proved(cost):
        return {'result': {'status': 'proved', 'cec': 'equiv', 'patch_v': patch,
                            'patch_cost_audit': {'cost': cost},
                            'artifact_application': {'status': 'proved', 'artifact_sha256': checksum,
                                'raw_source': {'status': 'proved', 'artifact_sha256': checksum,
                                               'source_sha256': hashes}}}}

    def run(operation, arguments, limit, candidate):
        if operation == 'solve':
            assert arguments['strategy'] == 'frontier'
            return proved(39)
        if operation == 'propose_shared_material' and arguments['max_cost'] == MATERIAL_OPTIONS['max_cost']:
            material_limits.append(limit)
            if len(material_limits) == 1:
                return {'timeout': True, 'reason': 'deadline exceeded'}
            return {'result': {'status': 'candidate', 'candidates': [{'patch_v': patch}]}}
        if operation == 'combine':
            assert candidate == patch
            return proved(2)
        return {'result': {'status': 'unknown'}}

    result = guided(run, hashes, budget_s=160., deadline_monotonic=time.monotonic() + 160.)
    initial, repeat = material_limits
    assert repeat >= 2 * initial
    assert result['selected_tactic'] == 'shared-material'
    assert result['patch_cost_audit']['cost'] == 2
    assert any(a.get('retry') for a in result['tactic_attempts'])


def test_guided_eco_returns_after_the_first_source_verified_unit_cost_patch():
    from hashlib import sha256
    import time
    from netx.application.eco_portfolio import guided

    hashes = {'g1.v': 'old', 'r2.v': 'new'}
    patch = 'module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    checksum = sha256(patch.encode()).hexdigest()
    calls = []

    def run(operation, arguments, limit, candidate):
        calls.append(operation)
        if operation == 'propose_pi_sharing':
            assert arguments['max_cost'] == 1
            assert 0 < arguments['budget_s'] < limit <= 8.
            return {'result': {'status': 'candidate', 'candidates': [{'patch_v': patch, 'cost': 1}]}}
        assert operation == 'combine' and candidate == patch
        return {'result': {'cec': 'equiv', 'patch_v': patch, 'patch_cost_audit': {'cost': 1},
                           'artifact_application': {'status': 'proved', 'artifact_sha256': checksum,
                               'raw_source': {'status': 'proved', 'artifact_sha256': checksum,
                                              'source_sha256': hashes}}}}

    result = guided(run, hashes, budget_s=100., deadline_monotonic=time.monotonic() + 100.)
    assert calls == ['propose_pi_sharing', 'combine']
    assert result['selected_tactic'] == 'unit-cost-pi'
    assert result['tactic_attempts'][-1]['artifact_sha256'] == checksum


@pytest.mark.parametrize('valid', [True, False])
def test_guided_eco_unit_exclusion_must_bind_the_verified_sources(valid):
    from hashlib import sha256
    from time import monotonic
    from netx.application.eco_portfolio import guided

    hashes = {'g1.v': 'old', 'r2.v': 'new'}
    patch = 'candidate bytes'
    artifact = sha256(patch.encode()).hexdigest()
    operations = []

    def run(operation, arguments, seconds, candidate):
        operations.append(operation)
        if operation == 'propose_pi_functions':
            return {'result': {'status': 'candidate', 'candidates': [{'patch_v': patch}]}}
        if operation == 'combine':
            return {'result': {'cec': 'equiv', 'patch_v': patch, 'patch_cost_audit': {'cost': 2},
                               'artifact_application': {'status': 'proved', 'artifact_sha256': artifact,
                                   'raw_source': {'status': 'proved', 'artifact_sha256': artifact,
                                                  'source_sha256': hashes}}}}
        if operation == '_eco_unit_cost_bound':
            return {'result': {'status': 'excluded', 'excluded_max_cost': 1,
                               'source_sha256': hashes if valid else {'g1.v': 'other', 'r2.v': 'new'}}}
        return {'result': {'status': 'unknown'}}

    result = guided(run, hashes, budget_s=100., deadline_monotonic=monotonic() + 100.,
                    certify_unit=True)
    assert operations.count('_eco_unit_cost_bound') == 1
    assert (operations[-1] == '_eco_unit_cost_bound') is valid
    assert ('optimality' in result) is valid
    assert result['patch_v'] == patch


@pytest.mark.parametrize('frontier_cost, final_cost, expected_caps', [
    (4, 3, [2, 3, 2, 2]),
    (2, 2, [1, 1, 1, 1]),
])
def test_guided_eco_caps_material_search_using_the_latest_verified_incumbent(
    frontier_cost, final_cost, expected_caps
):
    from hashlib import sha256
    import time
    from netx.application.eco_portfolio import guided

    hashes = {'g1.v': 'old', 'r2.v': 'new'}
    patch = 'module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    checksum = sha256(patch.encode()).hexdigest()
    seen = []

    def proved(cost):
        return {'result': {'status': 'proved', 'cec': 'equiv', 'patch_v': patch,
                            'patch_cost_audit': {'cost': cost},
                            'artifact_application': {'status': 'proved', 'artifact_sha256': checksum,
                                'raw_source': {'status': 'proved', 'artifact_sha256': checksum,
                                               'source_sha256': hashes}}}}

    def run(operation, arguments, limit, candidate):
        if operation == 'solve':
            return proved(frontier_cost)
        if operation == 'propose_shared_material':
            cap = arguments['max_cost']
            seen.append((arguments['gate_slots'], arguments.get('unary_boundaries', False), cap))
            if cap == 1:
                assert arguments['budget_s'] <= 8. * .52
            if arguments['gate_slots'] == 1 and cap == 3:
                return {'result': {'status': 'candidate', 'candidates': [{'patch_v': patch}]}}
        if operation == 'combine':
            return proved(3)
        return {'result': {'status': 'unknown'}}

    result = guided(run, hashes, budget_s=160., deadline_monotonic=time.monotonic() + 160.)
    assert seen == [(gates, unary, cap) for (gates, unary), cap in
                    zip([(0, False), (1, False), (3, True), (0, False)], expected_caps, strict=True)]
    assert result['selected_tactic'] == ('binary-material' if final_cost < frontier_cost else 'frontier')
    assert result['patch_cost_audit']['cost'] == final_cost
    assert [a['search_cost_cap'] for a in result['tactic_attempts'] if 'search_cost_cap' in a] == expected_caps


@pytest.mark.parametrize('checked', ['proved','unknown'])
@pytest.mark.parametrize('strategy,proposal,stage,operations', [
    ('material-portfolio','propose_shared_material','material_stage',
     ['solve','propose_shared_material','propose_patch','combine','solve']),
    ('sparse-portfolio','propose_pi_sharing','pi_sharing_stage',
     ['solve','propose_pi_sharing','propose_patch','combine','propose_pi_functions','propose_word_rewire','propose_control_phase','propose_shared_material','solve']),
    ('sparse-portfolio','propose_pi_functions','paired_pi_stage',
     ['solve','propose_pi_sharing','propose_pi_functions','propose_patch','combine','propose_word_rewire','propose_control_phase','propose_shared_material','solve']),
    ('sparse-portfolio','propose_word_rewire','word_rewire_stage',
     ['solve','propose_pi_sharing','propose_pi_functions','propose_word_rewire','propose_patch','combine','propose_control_phase','propose_shared_material','solve']),
    ('sparse-portfolio','propose_control_phase','control_phase_stage',
     ['solve','propose_pi_sharing','propose_pi_functions','propose_word_rewire','propose_control_phase','propose_patch','combine','propose_shared_material','solve']),
])
def test_eco_portfolio_ranks_only_verified_proposals(tmp_path,monkeypatch,checked,strategy,proposal,stage,operations):
    patch='module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    calls=[]
    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):
            calls.append(spec)
            op=spec['operation']
            if op==proposal:
                return {'status':'candidate','evidence_id':'search','result':{'candidates':[{'patch_v':patch}]}}
            if op in ('propose_shared_material','propose_pi_sharing','propose_pi_functions','propose_word_rewire','propose_control_phase'):
                return {'status':'unknown','evidence_id':op,'result':{}}
            if op=='propose_patch':
                return {'status':'candidate','evidence_id':'staged','result':{}}
            if op=='combine':
                return {'status':checked,'evidence_id':'checked','result':{'patch_v':patch,'patch_cost_audit':{'cost':1},
                         'artifact_application':{'status':checked}}}
            if spec['arguments']['strategy']=='frontier':
                return {'status':'proved','evidence_id':'frontier','result':{'patch_v':patch,'patch_cost_audit':{'cost':5},
                         'artifact_application':{'status':'proved'}}}
            return {'status':'unknown','evidence_id':'bitwise','result':{}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'eco2021',tmp_path/'test02','symbolic',3600,eco_strategy=strategy)
    if strategy=='sparse-portfolio' and checked=='unknown':
        operations=operations+['propose_shared_material','propose_shared_material']
    assert [c['operation'] for c in calls]==operations
    if strategy=='material-portfolio':
        assert calls[1]['arguments']['max_repairs']==4 and calls[1]['timeout']<=75.
    elif proposal=='propose_pi_sharing':
        assert calls[1]['arguments']['source_cap']==128 and calls[1]['timeout']<=33.75
        assert row['material_stage']['attempts'][0]['status']=='unknown'
    elif proposal=='propose_pi_functions':
        assert calls[2]['arguments']['max_leaves']==3 and calls[2]['timeout']<=56.25
        assert row['pi_sharing_stage']['attempts'][0]['status']=='unknown'
    elif proposal=='propose_word_rewire':
        assert calls[3]['arguments']['max_profiles']==512 and calls[3]['timeout']<=45.
        assert row['paired_pi_stage']['attempts'][0]['status']=='unknown'
    else:
        assert calls[4]['timeout']<=33.75
        assert row['word_rewire_stage']['attempts'][0]['status']=='unknown'
    assert [x['evidence_id'] for x in row[stage]['attempts']]==['search','staged','checked']
    assert row['status']=='proved'
    assert row['evidence_id']==('checked' if checked=='proved' else 'frontier')


@pytest.mark.parametrize('winner', ['frontier','shared-imports','binary-material','unary-boundaries'])
def test_extended_material_stops_at_a_verified_cost_target(tmp_path,monkeypatch,winner):
    patch='module top_eco(a,y);input a;output y;buf g(y,a);endmodule'
    extended_calls=[]

    def proved(name,cost):
        return {'status':'proved','evidence_id':name,'result':{'patch_v':patch,
                'patch_cost_audit':{'cost':cost},'artifact_application':{'status':'proved'}}}

    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def export(self,*args):pass

        def call(self,spec):
            operation,args=spec['operation'],spec['arguments']
            if operation=='solve' and args['strategy']=='frontier':
                return proved('frontier',4 if winner=='frontier' else 9)
            if operation=='propose_shared_material' and args.get('unary_boundaries'):
                stage='unary-boundaries'
            elif operation=='propose_shared_material' and args['max_cost']==4:
                stage='binary-material' if args['gate_slots'] else 'shared-imports'
            else:
                stage=None
            if stage:
                extended_calls.append((stage,args['source_slots'],args['max_repairs']))
                if stage==winner:
                    return {'status':'candidate','evidence_id':stage,'result':{'candidates':[{'patch_v':patch}]}}
            if operation=='propose_patch':
                return {'status':'candidate','evidence_id':'staged','result':{}}
            if operation=='combine':
                return proved(extended_calls[-1][0],7 if winner=='unary-boundaries' else 4)
            return {'status':'unknown','evidence_id':operation,'result':{}}

    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'eco2021',tmp_path/'case','symbolic',3600,eco_strategy='sparse-portfolio')
    assert row['selected_strategy']==winner
    assert row['result']['patch_cost_audit']['cost']==(7 if winner=='unary-boundaries' else 4)
    expected=[('shared-imports',4,8),('binary-material',2,2),('unary-boundaries',4,3)]
    count=['frontier','shared-imports','binary-material','unary-boundaries'].index(winner)
    assert extended_calls==expected[:count]


def test_short_remaining_case_time_is_reported_as_effective_backend_limit(tmp_path,monkeypatch):
    calls=[]
    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def call(self,spec):
            calls.append(spec);return {'status':'unknown','evidence_id':'e','result':{}}
        def export(self,*args):pass
    monkeypatch.setattr(framework,'Investigation',App)
    times=iter([100.,140.,141.])
    monkeypatch.setattr(framework.time,'monotonic',lambda:next(times))
    _,row=framework.run_case(tmp_path,'reverse',tmp_path/'test01','netx',60,1800)
    assert calls[0]['timeout']==20 and calls[0]['arguments']['abc_timeout']==5
    assert row['proof_budget']['requested_backend_seconds']==1800
    assert row['proof_budget']['effective_backend_seconds']==5
    assert row['seconds']==41 and row['budget_seconds']==60


@pytest.mark.parametrize('budget',['0','-1','1800.1','inf','nan'])
def test_fixed_cli_rejects_invalid_backend_budget_before_creating_output(tmp_path,monkeypatch,budget):
    import sys
    root=tmp_path/'result'
    monkeypatch.setattr(sys,'argv',['framework','--proof-timeout',budget,'--out',str(root)])
    with pytest.raises(SystemExit) as exc:framework.main()
    assert exc.value.code==2 and not root.exists()


def test_fixed_cli_accepts_agent_maximum_and_records_budget_semantics(tmp_path,monkeypatch):
    import sys
    root=tmp_path/'result'
    # No case selected: this tests argument/manifest propagation without solving.
    monkeypatch.setattr(sys,'argv',['framework','--proof-timeout',str(MAX_PROOF_TIMEOUT),
        '--suite','reverse','--cases','no-such-case','--out',str(root)])
    framework.main()
    manifest=json.loads((root/'manifest.json').read_text())
    assert manifest['proof_timeout_seconds']==MAX_PROOF_TIMEOUT
    assert manifest['proof_budget_policy']['api_maximum_backend_seconds']==MAX_PROOF_TIMEOUT
    assert manifest['cases']==0


@pytest.mark.parametrize('flow',['netx','wolfex'])
def test_recovery_large_backend_budget_reaches_real_worker_and_artifact_proof(tmp_path,flow):
    from netx.application.service import Investigation
    from netx.application.registry import validate
    from jsonschema.exceptions import ValidationError
    netlist=tmp_path/'identity.v'
    netlist.write_text('module top(a,y);input [1:0] a;output [1:0] y;assign y=a;endmodule')
    app=Investigation(tmp_path/'workspace')
    sid=app.open({'path':str(netlist)})['session_id']
    result=app.call({'session_id':sid,'operation':'recover',
        'arguments':{'flow':flow,'abc_timeout':MAX_PROOF_TIMEOUT},'timeout':30})
    assert result['status']=='proved',result
    full=app.ledger.evidence(result['evidence_id'])
    assert full['arguments']['abc_timeout']==MAX_PROOF_TIMEOUT
    assert full['result']['artifact_status']=='proved'
    assert full['budget_seconds']==30
    with pytest.raises(ValidationError):
        validate('reverse','recover',{'abc_timeout':MAX_PROOF_TIMEOUT+.1})


@pytest.mark.parametrize('first,second,selected', [
    ('proved', 'unknown', 'netx'),
    ('unknown', 'unknown', 'netx'),
    ('unknown', 'proved', 'weighted'),
])
def test_reverse_portfolio_reserves_weighted_fallback_and_admits_only_proof(tmp_path,monkeypatch,first,second,selected):
    calls=[]
    output='module top(input a, output b); assign b=a; endmodule'

    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def export(self,*args):pass
        def call(self,spec):
            calls.append(spec)
            if spec['operation']=='recover':
                return {'status':first,'evidence_id':'first','result':{}}
            payload={'artifact_status':second,'candidate_verilog':output}
            return {'status':second,'evidence_id':'second','result':payload}

    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'reverse',tmp_path/'test01','netx-portfolio',28800,60.)
    first_call=calls[0]
    assert first_call['arguments']['flow']=='netx' and first_call['timeout']<=28800-95
    assert first_call['arguments']['abc_timeout']==60.
    assert first_call['arguments']['shifted_proof_timeout']==300.
    assert row['proof_budget']['shifted_backend_seconds']==300.
    assert row['selected_strategy']==selected and row['budget_seconds']==28800
    if first=='proved':
        assert len(calls)==1
    else:
        call=calls[1]
        assert call['operation']=='recover_arithmetic'
        assert call['arguments']=={'polynomial_backend':'weighted','budget_s':90.}
        assert call['timeout']<=95.
        assert row['evidence_id']==('second' if selected=='weighted' else 'first')


def test_reverse_portfolio_reserves_larger_weighted_budget_for_large_source(tmp_path, monkeypatch):
    calls = []

    class App:
        def __init__(self, *args): pass
        def open(self, *args, **kwargs): return {'session_id':'s','target_digest':'d','status':'observed'}
        def export(self, *args): pass
        def call(self, spec):
            calls.append(spec)
            return {'status':'unknown','evidence_id':'e','result':{}}

    monkeypatch.setattr(framework, 'Investigation', App)
    with (tmp_path / 'top_primitive.v').open('wb') as fixture:
        fixture.truncate(framework.LARGE_WEIGHTED_SOURCE_BYTES)
    _, row = framework.run_case(tmp_path, 'reverse', tmp_path, 'netx-portfolio', 28800, 60.)
    assert calls[0]['timeout'] <= 28800 - 360
    assert calls[1]['timeout'] == 360.
    assert calls[1]['arguments']['budget_s'] == 342.
    assert row['proof_budget']['weighted_operation_reservation_seconds'] == 360.


@pytest.mark.parametrize('matching', [True, False])
def test_shifted_hierarchy_fallback_requires_actual_artifact_identity(monkeypatch, matching):
    import hashlib
    import time

    source = 'module top(input a, output q); assign q = a; endmodule'
    sha = hashlib.sha256(source.encode()).hexdigest()
    decomposition = {'entries':[{'name':'cut','component':{}}]}
    schedule = {'artifact_sha256':sha,'components':[
        {'word':'cut','controls':['a'],'contexts':2,'chunk_size':2}]}
    calls = []

    class App:
        def call(self, spec):
            calls.append(spec)
            return {'status':'candidate','evidence_id':'proposal','result':{
                'candidate_verilog':source,'decomposition':decomposition,'partition_plan':schedule}}

    def prove(app, sid, args, jobs, deadline):
        assert args == {'verilog':source,'decomposition':decomposition}
        assert jobs == [dict(word='cut',controls=['a'],start=0,count=2,contexts=2)]
        proof = {'status':'proved','artifact_sha256':sha if matching else 'other'}
        return {'status':'proved','evidence_id':'complete','result':{
            'candidate_verilog':source,'artifact_proof':proof}}, [], None

    from netx.application import reverse_portfolio
    monkeypatch.setattr(reverse_portfolio, 'prove_partitioned_artifact', prove)
    result, stage = reverse_portfolio.shifted_hierarchy_trial(App(), 'session', time.monotonic()+28800.)
    assert calls[0]['operation'] == 'propose_shifted_hierarchy'
    assert stage['partition_count'] == 1
    assert stage['status'] == ('proved' if matching else 'unknown')
    assert (result is not None) == matching


@pytest.mark.parametrize('proved', [True, False])
def test_long_reverse_budget_can_prove_hierarchy_before_weighted_fallback(monkeypatch, proved):
    from netx.application import reverse_portfolio as portfolio

    calls = []
    verified = {'status': 'proved', 'evidence_id': 'certificate', 'result': {}}

    class App:
        def call(self, spec):
            calls.append(spec['operation'])
            if spec['operation'] == 'recover':
                return {'status': 'unknown', 'evidence_id': 'initial', 'result': {}}
            assert spec['operation'] == 'recover_arithmetic'
            assert spec['timeout'] == 95. and spec['arguments']['budget_s'] == 90.
            return {**verified, 'result': {'artifact_status': 'proved', 'candidate_verilog': 'candidate'}}

    def hierarchy(app, sid, deadline):
        calls.append('prove-hierarchy')
        assert deadline == 28800. - 95.
        stage = {'strategy': 'shifted-hierarchy', 'status': 'proved' if proved else 'unknown'}
        return (verified if proved else None), stage

    monkeypatch.setattr(portfolio.time, 'monotonic', lambda: 0.)
    monkeypatch.setattr(portfolio, 'shifted_hierarchy_trial', hierarchy)
    result, trace = portfolio.run_portfolio(App(), 's', deadline=28800., remaining=28800.,
                                          proof_timeout=60., source_size=10000)
    assert result['status'] == 'proved'
    expected = ['recover', 'prove-hierarchy']
    if not proved:
        expected.append('recover_arithmetic')
    assert calls == expected
    assert trace['selected_strategy'] == ('shifted-hierarchy' if proved else 'weighted')


@pytest.mark.parametrize(('method', 'artifact_status', 'expected_timeout'), [
    ('priority-affine', 'proved', 20.),
    ('weighted-accumulator', 'proved', 20.),
    ('weighted-accumulator', 'unknown', 95.),
    ('modular-quadratic', 'proved', 95.),
])
def test_reverse_portfolio_shortens_only_proved_specialized_refinements(
        monkeypatch, method, artifact_status, expected_timeout):
    from netx.application import reverse_portfolio as portfolio

    calls = []
    incumbent = {'status': 'proved', 'evidence_id': 'initial', 'result': {
        'recovery_method': method, 'artifact_status': artifact_status,
        'rtl_cost_audit': {'candidate_cost': 48},
    }}

    class App:
        def call(self, spec):
            calls.append(spec)
            if spec['operation'] == 'recover':
                return incumbent
            return {'status': 'unknown', 'evidence_id': 'weighted', 'result': {}}

    monkeypatch.setattr(portfolio.time, 'monotonic', lambda: 0.)
    result, trace = portfolio.run_portfolio(
        App(), 's', deadline=28800., remaining=28800., proof_timeout=60., source_size=10000)
    assert result is incumbent
    assert trace['selected_strategy'] == 'netx'
    recovery, weighted = calls
    assert recovery['operation'] == 'recover'
    assert weighted['operation'] == 'recover_arithmetic'
    assert weighted['timeout'] == expected_timeout
    assert weighted['arguments']['budget_s'] == min(90., .95 * expected_timeout)


def test_reverse_portfolio_app_publishes_a_source_bound_artifact_and_preserves_state(tmp_path):
    from hashlib import sha256
    from netx.application.service import Investigation

    source = tmp_path/'identity.v'
    source.write_text('module top(a,y);input [1:0] a;output [1:0] y;assign y=a;endmodule')
    app = Investigation(tmp_path/'workspace')
    sid = app.open({'path':str(source)})['session_id']
    revision, _, snapshot = app.ledger.get(sid)
    claimed = app.call({'session_id':sid, 'operation':'recover_portfolio', 'timeout':15,
                        'arguments':{'abc_timeout':3.}, 'expected_revision':revision})
    result = app.ledger.evidence(claimed['evidence_id'])['result']
    assert claimed['status'] == result['artifact_status'] == result['artifact_proof']['status'] == 'proved'
    assert result['original_source_sha256'] == sha256(source.read_bytes()).hexdigest()
    artifact_hash = sha256(result['candidate_verilog'].encode()).hexdigest()
    assert result['artifact_proof']['artifact_sha256'] == artifact_hash
    assert result['portfolio']['selected_strategy'] == 'netx'
    stage, = result['portfolio']['strategy_trials']
    assert stage['status'] == 'proved' and len(stage['receipt_sha256']) == 64
    assert 'evidence_id' not in stage
    assert app.ledger.get(sid)[0] == revision+1 and app.ledger.get(sid)[2] == snapshot
    assert len(app.ledger.sessions()) == 1
    out = tmp_path/'submission'
    out.mkdir()
    app.export_artifact(sid, claimed['evidence_id'], artifact_hash, out)
    assert sha256((out/'candidate.v').read_bytes()).hexdigest() == artifact_hash


def test_portable_recovery_witness_uses_explicit_signed_input_width():
    from types import SimpleNamespace
    from netx.api.exprparse import parse_expr
    from netx.expr import ast
    from netx.providers.recovery import _portable_witnesses

    session = SimpleNamespace(focus_spec={}, states=[],
        base=SimpleNamespace(in_words=[SimpleNamespace(name='a',width=3)]))
    widths = {'a':3}
    witness = _portable_witnesses(session, {'y':ast.Var('a'), 'cut':ast.Var('internal')}, {'a'}, 'hash')
    assert witness == {'artifact_sha256':'hash','outputs':{'y':'smod2k(a, 3)'}}
    assert parse_expr(witness['outputs']['y'], widths) == ast.Mod2k(ast.Var('a'),3,True)


def test_portfolio_export_installs_a_bound_partition_plan(tmp_path, monkeypatch):
    from hashlib import sha256
    from netx.application import artifacts

    text = 'module top(input a, output y);assign y=a;endmodule'
    digest = sha256(text.encode()).hexdigest()
    decomposition = {'schema':'netx.decomposition.v1', 'entries':[
        {'name':'cut', 'bits':['x'], 'expr':'a',
         'component':{'instance_path':['part'], 'output':'y', 'inputs':{'a':'a'}}}]}
    plan = {'artifact_sha256':digest, 'components':[
        {'word':'cut', 'controls':['a'], 'contexts':2, 'chunk_size':2}]}
    result = {'verification_hints':{'artifact_sha256':digest, 'outputs':{}, 'decomposition':decomposition},
              'portfolio':{'selected_strategy':'shifted-hierarchy', 'strategy_trials':[
                  {'strategy':'shifted-hierarchy', 'status':'proved', 'partition_plan':plan}]}}
    record = {'operation':'recover_portfolio', 'status':'proved', 'revision':1, 'result':result}
    target = {'task':'reverse', 'target_digest':'source'}
    monkeypatch.setattr(artifacts, 'select_artifact', lambda *args:(1,target,record,text))

    exported = artifacts.export_artifact(None,'session','evidence',digest,tmp_path)
    assert set(exported['files']) == {'candidate.v','witnesses.json','partition_plan.json'}
    assert json.loads((tmp_path/'partition_plan.json').read_text()) == plan
    assert json.loads((tmp_path/'witnesses.json').read_text())['decomposition'] == decomposition
    assert (tmp_path/'candidate.v').read_text() == text
    previous = (tmp_path/'partition_plan.json').read_bytes()
    plan['artifact_sha256'] = 'wrong'
    with pytest.raises(ValueError, match='artifact SHA mismatch'):
        artifacts.export_artifact(None,'session','evidence',digest,tmp_path)
    assert (tmp_path/'partition_plan.json').read_bytes() == previous
    assert (tmp_path/'candidate.v').read_text() == text


@pytest.mark.parametrize('method,incumbent,cost,expected_calls,expected', [
    ('modular-quadratic', 11, 6, 2, 'weighted'),
    ('modular-quadratic', 11, 11, 2, 'netx'),
    ('modular-quadratic', 11, 33, 2, 'netx'),
    ('netx', 57, 31, 2, 'weighted'),
    ('netx', 57, 63, 2, 'netx'),
    ('netx', 31, 30, 1, 'netx'),
])
def test_reverse_portfolio_keeps_cheapest_proved_artifact(
    tmp_path, monkeypatch, method, incumbent, cost, expected_calls, expected
):
    calls=[]
    output='module top(input a, output b); assign b=a; endmodule'

    class App:
        def __init__(self,*args):pass
        def open(self,*args,**kwargs):return {'session_id':'s','target_digest':'d','status':'observed'}
        def export(self,*args):pass
        def call(self,spec):
            operation=spec['operation']
            calls.append(operation)
            payload={'artifact_status':'proved','candidate_verilog':output}
            if operation=='recover':
                payload.update(recovery_method=method,rtl_cost_audit={'candidate_cost':incumbent})
                return {'status':'proved','evidence_id':'first','result':payload}
            payload['rtl_cost_audit']={'candidate_cost':cost}
            return {'status':'proved','evidence_id':'second','result':payload}

    monkeypatch.setattr(framework,'Investigation',App)
    _,row=framework.run_case(tmp_path,'reverse',tmp_path/'test01','netx-portfolio',28800,60.)
    assert calls==['recover','recover_arithmetic'][:expected_calls]
    assert row['selected_strategy']==expected and row['status']=='proved'
    assert len(row['strategy_trials'])==expected_calls
