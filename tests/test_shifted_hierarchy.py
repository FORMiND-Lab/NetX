from hashlib import sha256
from pathlib import Path

from benchmarks.bound_mcp import available
from netx.application.service import Investigation
from netx.contracts.decomposition import validate
from netx.regress.shifted_hierarchy import propose
from netx.api.session import Session
from netx.verify.decomposition import Components
from netx.verify.compositional import verify_residual
from netx.circuit.netlist import Word

CASE = Path(__file__).parents[1] / 'benchmarks' / 'iccad22' / 'testcase' / 'test26' / 'top_primitive.v'


def test_shifted_hierarchy_proposal_binds_actual_residual_without_changing_session(tmp_path):
    app = Investigation(tmp_path / 'workspace')
    opened = app.open({'path':str(CASE),'task':'reverse'})
    sid = opened['session_id']
    state = app.ledger.get(sid)[2]
    assert 'propose_shifted_hierarchy' in available(app, sid, 'mixed')
    assert 'propose_shifted_hierarchy' not in available(app, sid, 'atomic')
    answer = app.call({'session_id':sid, 'operation':'propose_shifted_hierarchy',
                       'arguments':{}, 'timeout':20.})
    assert answer['status'] == 'candidate'
    payload = app.ledger.evidence(answer['evidence_id'])['result']
    text = payload['candidate_verilog']
    assert payload['artifact_status'] == 'unverified'
    assert payload['original_source_sha256'] == sha256(CASE.read_bytes()).hexdigest()
    assert payload['partition_plan']['artifact_sha256'] == sha256(text.encode()).hexdigest()
    partition = payload['partition_plan']['components']
    wide = [row for row in partition if row['contexts'] == 16384]
    assert len(wide) == 1 and wide[0]['chunk_size'] == wide[0]['contexts']
    assert all(row['chunk_size'] == 128 for row in partition if row['contexts'] == 512)
    assert payload['rtl_cost_audit']['candidate_cost'] == 46
    assert app.ledger.get(sid)[2] == state

    spec = validate(payload['decomposition'])
    frontend = Components(text, spec['entries'], 15.)
    session = Session(str(CASE))
    words, components = {}, []
    for entry in spec['entries']:
        name = entry['name']
        binding = frontend.bindings[name]
        ports = binding['inputs']
        words[name] = Word(name, [session._net(bit) for bit in entry['bits']], True)
        components.append((binding['module'],name,entry,sorted(ports),ports,binding['output']))
    checked = verify_residual(session.base,words,components,text,15.,composition_loader=frontend.abstract)
    assert checked['status'] == 'equiv'
    assert checked['observed_component_input_buses'] == 44


def test_shifted_hierarchy_honors_an_expired_search_deadline():
    assert propose(Session(str(CASE)).base, 0.) is None
