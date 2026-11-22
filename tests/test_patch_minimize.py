import shutil

import pytest

from netx.eco.patch_minimize import _merge, gate_count, minimize_patch_module


def test_merge_collapses_single_fanout_chains_into_nary_gates():
    gates = {1: ['and', ['a', 'b']], 2: ['and', [1, 'c']], 3: ['not', [2]], 4: ['or', ['d', 'e']], 5: ['or', [4, 'f']],
             6: ['xor', [4, 'g']]}
    _merge(gates, outputs={3, 5, 6})
    assert gates[3] == ['nand', ['a', 'b', 'c']]
    assert 4 in gates and gates[5] == ['or', [4, 'f']]  # shared child (fanout 2) stays


SOP = """module patch (o0, i0, i1);
  output o0;
  input i0;
  input i1;
  wire n1, n2, n3, n4, n5;
  not (n1, i1);
  and (n2, i0, n1);
  and (n3, i0, i1);
  not (n4, i0);
  and (n5, n4, i1);
  or (o0, n2, n3, n5);
endmodule
"""


@pytest.mark.skipif(shutil.which('yosys') is None, reason='yosys required')
def test_minimize_finds_the_single_or_gate():
    text, report = minimize_patch_module(SOP)
    assert report['original_gates'] == 6 and report['gates'] == 1 == gate_count(text)
    assert 'or (o0, i0, i1);' in text.replace('i1, i0', 'i0, i1')


def test_iccad2017_emit_and_compare_rank_with_contest_rules(tmp_path):
    import json
    from benchmarks.iccad2017 import compare, emit, splice
    patches = {'t_0': {'kind': 'sop', 'ops': [['or', ['g1', 'g2'], 'x']], 'support': ['g1', 'g2'], 'const': None}}
    patch_v, instance = emit(patches, ['t_0'])
    assert 'or (o0, i0, i1);' in patch_v and instance == 'patch p0 (.o0(t_0), .i0(g1), .i1(g2));'
    assert splice('module top(a); endmodule', instance).endswith(instance + '\nendmodule')
    official = {'units': ['unit1'], 'teams': {'A': {'cost': [4], 'patch_size': [1], 'seconds': [0.1]},
                                             'B': {'cost': [5], 'patch_size': [1], 'seconds': [0.1]}}}
    (tmp_path / 'official.json').write_text(json.dumps(official))
    (tmp_path / 'unit1').mkdir()
    (tmp_path / 'unit1' / 'report.json').write_text(json.dumps(
        {'within_limit': True, 'solver_seconds': 1.0, 'grade': {'status': 'equivalent', 'resource_cost': 4, 'patch_size': 2}}))
    report = compare(tmp_path, tmp_path / 'official.json')
    assert report['rows'][0]['rank_among_top3_and_netx'] == ['A', 'netx', 'B']
    assert report['points'] == {'netx': 7, 'A': 10, 'B': 5}


def test_weight_file_lists_the_only_legal_base_nodes(tmp_path):
    import shutil as sh
    from netx.eco.session import EcoSession
    unit = tmp_path / 'unit1'
    sh.copytree('benchmarks/eco/iccad2017/unit1', unit)
    (unit / 'weight.txt').write_text('\n'.join(l for l in (unit / 'weight.txt').read_text().splitlines()
                                               if not l.startswith('g3')) + '\n')
    session = EcoSession(str(unit / 'F.v'), str(unit / 'G.v'))
    names = session.candidate_nets('t_0')
    assert 'g3' not in names and {'a', 'g1', 'g2'} <= set(names)
