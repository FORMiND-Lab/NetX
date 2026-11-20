from hashlib import sha256
from itertools import permutations
import json
from time import monotonic

import pytest

from benchmarks.pa30_packed_accumulator import (
    _TERMS,
    _candidate_orders,
    _partial_products,
    _prove_digit,
    _rewrite,
)
from benchmarks.public_artifacts import FRAMEWORK


def test_packing_density_minimizes_partial_products_for_mixed_widths():
    terms = _TERMS[-4:]
    orders = [order for window, order in _candidate_orders(4) if window == terms]
    assert min(map(_partial_products, orders)) == min(map(_partial_products, permutations(terms)))

    full_orders = [order for _, order in _candidate_orders(len(_TERMS))]
    assert len(set(full_orders)) == len(full_orders) == 25
    assert {_partial_products(order) for order in full_orders[1:]} == {3525}


def test_permuted_packing_proves_and_preserves_input_coefficient_pairs():
    reference = (FRAMEWORK / 'artifacts/iccad2022-a/test24.v').read_text()
    report = json.loads((FRAMEWORK / 'reverse-packed-accumulator-results.json').read_bytes())
    for row in report['candidates']:
        terms = tuple(tuple(term) for term in row['terms'])
        assert sha256(_rewrite(reference, terms).encode()).hexdigest() == row['candidate_sha256']

    terms = _TERMS
    order = next(order for window, order in _candidate_orders(len(terms)) if window == terms and order != terms)
    candidate = _rewrite(reference, terms, order)
    assert _prove_digit(candidate, reference, terms, order)['radix_bits'] == 29
    with pytest.raises(ValueError, match='reconstruct the exact reference'):
        _prove_digit(candidate, reference, terms)

    (left, a), (right, b), *tail = order
    mismatched = ((left, b), (right, a), *tail)
    with pytest.raises(ValueError, match='preserve every input and coefficient pair'):
        _rewrite(reference, terms, mismatched)


def test_weighted_packing_uses_same_session_proof_and_checks_both_instances(tmp_path):
    pytest.importorskip('pyslang')
    from netx.application.service import Investigation
    from netx.verify.rtl_text import lower_text

    baseline = """
module weighted(input [2:0] x, y, z, u, output signed [10:0] value);
  wire signed [10:0] xx = x, yy = y, zz = z, uu = u;
  wire signed [10:0] chain =
      (((11'sd5*xx + 11'sd6*yy) + 11'sd7*zz) + 11'sd9*uu) - 11'sd1;
  assign value = chain;
endmodule
module top(input [2:0] a, b, c, d, output signed [10:0] v, w);
  weighted first(a,b,c,d,v);
  weighted second(b,d,a,c,w);
endmodule
"""
    source = tmp_path / 'source.aig'
    lower_text(baseline, source, 30.)
    app = Investigation(tmp_path / 'workspace')
    sid = app.open({'path': str(source)})['session_id']

    def invoke(name, arguments, session_id=sid):
        return app.call({'session_id': session_id, 'operation': name, 'arguments': arguments, 'timeout': 30.})

    proof = invoke('check_artifact', {'verilog': baseline})
    assert proof['status'] == 'proved', proof
    args = {'evidence_id': proof['evidence_id'], 'artifact_sha256': sha256(baseline.encode()).hexdigest(),
            'module': 'weighted', 'signal': 'chain', 'order_trials': 2}
    before = app.ledger.get(sid)[2]
    result = invoke('pack_weighted_sum', args)
    assert result['status'] == 'proved', result
    packed = result['result']
    assert packed['proved_outputs'] == packed['outputs_total'] == 2
    assert packed['artifact_proof']['baseline']['evidence_id'] == proof['evidence_id']
    assert packed['rtl_cost_audit']['candidate_cost'] < packed['baseline_cost']
    assert packed['artifact_proof']['digit_certificate']['orders_measured'] == 2
    assert app.ledger.get(sid)[2] == before
    large = dict(packed, candidate_verilog=' ' * 128_001 + packed['candidate_verilog'])
    compact = app.compact(dict(result, result=large))['result']
    assert compact['artifact_sha256'] == packed['artifact_proof']['artifact_sha256']
    assert compact['candidate_cost'] == packed['rtl_cost_audit']['candidate_cost']
    candidate = packed['candidate_verilog']
    assert invoke('check_artifact', {'verilog': candidate})['status'] == 'proved'
    assert invoke('check_rewrite', {'verilog': candidate, 'evidence_id': result['evidence_id'],
                                    'artifact_sha256': sha256(candidate.encode()).hexdigest()})['status'] == 'proved'
    with pytest.raises(ValueError, match='selected artifact SHA mismatch'):
        invoke('pack_weighted_sum', dict(args, artifact_sha256='0' * 64))
    other = app.open({'path': str(source)})['session_id']
    with pytest.raises(ValueError, match='bound target/provider'):
        invoke('pack_weighted_sum', args, other)


def test_packing_rejects_signed_raw_operands_and_word_overflow():
    pytest.importorskip('pyslang')
    from netx.verify.weighted_packing import UnsupportedPacking, pack

    source = """module top(input{sign} [2:0] a,b,c,d, output{sign} [{msb}:0] y);
    wire{sign} [{msb}:0] target =
      ((({width}'{literal}5*a + {width}'{literal}6*b) + {width}'{literal}7*c) + {width}'{literal}9*d);
    assign y=target;
endmodule"""
    for text in (source.format(sign=' signed', msb=8, width=9, literal='sd'),
                 source.format(sign='', msb=4, width=5, literal='d')):
        with pytest.raises(UnsupportedPacking, match='no eligible contiguous weighted sum'):
            pack(text, 'top', 'target', deadline=monotonic() + 5)


def test_grouped_packing_keeps_subtractions_and_checks_unsigned_preadders(tmp_path):
    pytest.importorskip('pyslang')
    from netx.application.service import Investigation
    from netx.verify.rtl_text import lower_text

    # The original expression has eight eligible products on both sides
    # of two retained subtractions, with two unsigned pre-adder operands.
    base = """
module top(input [1:0] a,b,c,d, output signed [10:0] y);
  wire signed [10:0] aa=a, bb=b, cc=c, dd=d;
  wire signed [10:0] total =
    (((((((((11'sd5*(aa+bb) + 11'sd6*bb) - 11'sd3*cc) +
    11'sd7*cc) + 11'sd9*dd) + 11'sd11*(cc+dd)) -
    11'sd13*bb) + 11'sd14*aa) + 11'sd15*bb) + 11'sd17*cc);
  assign y=total;
endmodule
"""
    source = tmp_path / 'source.aig'
    lower_text(base, source, 20.)
    app = Investigation(tmp_path / 'workspace')
    sid = app.open({'path': str(source)})['session_id']

    def invoke(name, arguments):
        return app.call({'session_id': sid, 'operation': name, 'arguments': arguments, 'timeout': 30.})

    proof = invoke('check_artifact', {'verilog': base})
    assert proof['status'] == 'proved', proof
    args = {'evidence_id': proof['evidence_id'], 'artifact_sha256': sha256(base.encode()).hexdigest(),
            'module': 'top', 'signal': 'total', 'group_sizes': [4, 4]}
    result = invoke('pack_weighted_sum', args)
    assert result['status'] == 'proved', result
    artifact = result['result']
    certificate = artifact['artifact_proof']['digit_certificate']
    assert [len(group['ports']) for group in certificate['groups']] == [4, 4]
    assert sum(len(ports) == 2 for group in certificate['groups'] for ports in group['ports']) == 2
    assert artifact['baseline_cost'] - artifact['rtl_cost_audit']['candidate_cost'] == 2
    assert invoke('check_artifact', {'verilog': artifact['candidate_verilog']})['status'] == 'proved'
    assert invoke('pack_weighted_sum', dict(args, group_sizes=[7]))['status'] == 'unknown'
    assert invoke('pack_weighted_sum', dict(args, lanes=4))['status'] == 'unknown'

    automatic = {key: args[key] for key in ('evidence_id', 'artifact_sha256')}
    selected = invoke('pack_weighted_sum', automatic)
    assert selected['status'] == 'proved', selected
    artifact = selected['result']
    certificate = artifact['artifact_proof']['digit_certificate']
    assert certificate['automatic'] and certificate['group_sizes'] == [8]
    assert certificate['module'] == 'top' and certificate['signal'] == 'total'
    assert artifact['baseline_cost'] - artifact['rtl_cost_audit']['candidate_cost'] == 5
    assert invoke('check_artifact', {'verilog': artifact['candidate_verilog']})['status'] == 'proved'
    assert invoke('pack_weighted_sum', dict(automatic, module='top'))['status'] == 'unknown'
