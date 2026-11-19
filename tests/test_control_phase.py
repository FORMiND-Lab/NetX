import hashlib

from netx.eco.control_phase import propose
from netx.providers.eco_proof import prove
from netx.sat.engine import SatSolver
from tests.test_npn_rewire import case


OLD = '''module top(data,mode,result);
input [2:0] data;
input [1:0] mode;
output [1:0] result;
wire share;
xor p(share,data[0],mode[0]);
xor q(result[0],share,data[1]);
xor r(result[1],share,data[2]);
endmodule'''
NEW = OLD.replace('wire share;', 'wire share,old_phase;').replace(
    'xor p(share,data[0],mode[0]);',
    'xor p(old_phase,data[0],mode[0]); xor change(share,old_phase,mode[1]);')


def test_control_phase_search_shares_an_internal_cut_and_admits_no_proof(tmp_path):
    inputs = case(tmp_path, OLD, NEW)
    proposed = propose(inputs, max_targets=1)
    assert proposed['status'] == 'candidate' and not proposed['proof_admission']
    candidate = proposed['candidates'][0]
    assert candidate['artifact_sha256'] == hashlib.sha256(candidate['patch_v'].encode()).hexdigest()
    assert candidate['status'] == 'candidate' and not candidate['whole_artifact_proved']
    if SatSolver.supports_conflict_budget():
        assert candidate['search_stage'] == 'shared internal phases'
        assert candidate['rewires'] == 1
        assert candidate['cost'] < proposed['candidates'][-1]['cost']
    assert prove(inputs, candidate['patch_v'], 5.)['raw_source']['status'] == 'proved'


def test_data_dependent_differences_do_not_match_a_phase_profile(tmp_path):
    new = OLD.replace('xor q(result[0],share,data[1]);', 'and q(result[0],share,data[1]);')
    assert propose(case(tmp_path, OLD, new))['status'] == 'unknown'
