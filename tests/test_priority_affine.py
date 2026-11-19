from hashlib import sha256
from pathlib import Path

from netx.application.service import Investigation


CASE = Path(__file__).parents[1] / 'benchmarks' / 'iccad22' / 'testcase' / 'test27' / 'top_primitive.v'


def test_recover_proves_priority_arithmetic_with_a_shared_signed_sum(tmp_path):
    app = Investigation(tmp_path / 'workspace')
    sid = app.open({'path': str(CASE), 'task': 'reverse'})['session_id']
    result = app.call({'session_id': sid, 'operation': 'recover',
                       'arguments': {'abc_timeout': 30.}, 'timeout': 45.})
    assert result['status'] == 'proved'
    payload = app.ledger.evidence(result['evidence_id'])['result']
    assert payload['recovery_method'] == 'priority-affine'
    assert payload['proved_outputs'] == payload['outputs_total'] == 2
    assert payload['rtl_cost_audit']['candidate_cost'] == 48
    assert payload['quality_accepted']
    assert payload['original_source_sha256'] == sha256(CASE.read_bytes()).hexdigest()
    proof = payload['artifact_proof']
    assert proof['method'] == 'direct closed-source whole-output CEC'
    assert proof['artifact_sha256'] == sha256(payload['candidate_verilog'].encode()).hexdigest()
