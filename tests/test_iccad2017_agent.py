"""ICCAD 2017 A submission form, the weighted-eco tool policy and patch-module export."""
import asyncio
import json
import shutil
import time

import pytest

pytest.importorskip('pysat')

from benchmarks.iccad2017 import structure, grade
from benchmarks.agent_only import instructions
from netx.eco.patch_module import emit, splice

F = """module top (a, b, c, y, z);
input a, b, c;
output y, z;
wire n1, t_0, t_1;
and (n1, a, b);
xor (y, t_0, c);
buf (z, t_1);
endmodule
"""
G = """module top (a, b, c, y, z);
input a, b, c;
output y, z;
wire g1;
and (g1, a, b);
xor (y, g1, c);
or (z, b, c);
endmodule
"""
WEIGHTS = 'a 5\nb 5\nc 5\nn1 1\n'
PATCHES = {'t_0': {'kind': 'wire', 'ops': [], 'support': ['n1'], 'const': None},
           't_1': {'kind': 'gate', 'ops': [('or', ['b', 'c'], 'x')], 'support': ['b', 'c'], 'const': None}}


@pytest.fixture
def unit(tmp_path):
    (tmp_path / 'F.v').write_text(F)
    (tmp_path / 'G.v').write_text(G)
    (tmp_path / 'weight.txt').write_text(WEIGHTS)
    return tmp_path


def _submission():
    module, instance = emit(PATCHES, ['t_0', 't_1'])
    return module, splice(F, instance)


def test_emitted_submission_has_the_contest_form(unit):
    module, out = _submission()
    support, gates = structure(unit, module, out)
    assert support == ['n1', 'b', 'c'] and gates == 2
    # Keywords may touch their parentheses, and declarations may share a line.
    tight = module.replace('or (o1, i1, i2)', 'or(o1,i1,i2)').replace('  input i1;\n  input i2;', '  input i1,i2;')
    assert structure(unit, tight, out) == (support, gates)


def test_a_patch_may_read_another_repaired_target(unit):
    # t_1 reads t_0's repaired value through the module's own output o0;
    # no input port reads a target net.
    patches = {'t_0': PATCHES['t_0'],
               't_1': {'kind': 'gate', 'ops': [('or', ['b', 'c'], 'x'), ('and', ['x', 't_0'], 'y'),
                                               ('or', ['y', 'x'], 'z')],
                       'support': ['b', 'c', 't_0'], 'const': None}}
    module, instance = emit(patches, ['t_0', 't_1'])
    assert 'input' in module and '.i' in instance and 't_0)' in instance
    assert '(t_0)' in instance and instance.count('(t_0)') == 1      # only as the o0 output
    assert 'and (n_o1_1, n_o1_0, o0);' in module
    support, _ = structure(unit, module, splice(F, instance))
    assert set(support) == {'n1', 'b', 'c'}


@pytest.mark.parametrize('mutate, message', [
    (lambda m, o: (m, o.replace('and (n1, a, b);', 'and (n1, a, a);')), 'equal F.v'),
    (lambda m, o: (m.replace('  buf (o0, i0);', '  assign o0 = i0;'), o), 'only declarations'),
    (lambda m, o: (m, o.replace('.o1(t_1)', '.o1(t_0)')), 'each target'),
    (lambda m, o: (m, o.replace('.i0(n1)', '.i0(t_1)')), 'cannot read a target'),
    (lambda m, o: (m.replace('module patch', 'module fix'), o), 'named patch'),
    (lambda m, o: (m, o + 'patch p1 (.o0(t_0));\n'), 'exactly one instance'),
])
def test_malformed_submissions_are_rejected(unit, mutate, message):
    module, out = mutate(*_submission())
    with pytest.raises(ValueError, match=message):
        structure(unit, module, out)


@pytest.mark.skipif(shutil.which('yosys') is None or shutil.which('yosys-abc') is None, reason='needs Yosys and ABC')
def test_grade_proves_and_prices_the_submission(unit):
    module, out = _submission()
    report = grade(unit, module, out)
    assert report['status'] == 'equivalent' and report['resource_cost'] == 11 and report['patch_size'] == 2
    assert grade(unit, module, out.replace('.i1(b)', '.i1(a)'))['status'] == 'not-equivalent'


REDUNDANT = {'t_0': {'kind': 'gate', 'ops': [('and', ['a', 'b'], 'x1'), ('not', ['x1'], 'x2'),
                                             ('and', ['x2', 'c'], 'x3'), ('or', ['x3', 'a'], 'x4')],
                     'support': ['a', 'b', 'c'], 'const': None},
             't_1': {'kind': 'const', 'ops': [], 'support': [], 'const': 1}}


@pytest.mark.skipif(shutil.which('yosys') is None, reason='needs Yosys')
def test_minimized_patch_is_proved_and_unread_inputs_are_pruned():
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.eco.patch_module import minimized, prune_inputs
    from netx.sat.equiv import equivalent
    module, instance = emit(REDUNDANT, ['t_0', 't_1'])
    smaller, report = minimized(module)
    # (~(a&b)&c)|a is a|c: fewer gates, proved, and b is no longer read.
    assert report['status'] == 'proved-equivalent' and report['gates'] < report['original_gates']
    assert equivalent(parse_verilog_netlist(module), parse_verilog_netlist(smaller))
    pruned, inst, removed = prune_inputs(smaller, instance)
    assert removed == ['b'] and '.i1(b)' not in inst and 'input i1;' not in pruned
    assert prune_inputs(pruned, inst)[2] == []


def test_a_refuted_minimization_keeps_the_original(monkeypatch):
    import netx.eco.patch_minimize as pm
    from netx.eco.patch_module import minimized
    module, _ = emit(REDUNDANT, ['t_0', 't_1'])
    # Fewer gates but o0 = a, not a|c.
    wrong = module.split('  wire')[0] + "  buf (o0, i0);\n  buf (o1, 1'b1);\nendmodule\n"
    monkeypatch.setattr(pm, 'minimize_patch_module', lambda text, *a: (wrong, {'tried': []}))
    text, report = minimized(module)
    assert text == module and report['status'] == 'refuted'


def test_weighted_prompt_names_both_files_and_the_policy_solver():
    pure = instructions('eco2017', 1800)
    assert 'work/patch.v' in pure and 'work/out.v' in pure and 'netx' not in pure.split('No prebuilt')[0].lower()
    assisted = instructions('eco2017', 1800, 'weighted-eco')
    assert 'solve(strategy="sequential"' in assisted and 'patch_v_sha256' in assisted
    assert 'propose_patch' not in assisted


def test_weighted_policy_exposes_sequential_solve_and_exports_both_files(unit):
    from benchmarks.bound_mcp import available, create_server
    from netx.application.service import Investigation
    app = Investigation(unit / 'ws')
    sid = app.open({'task': 'eco-weighted', 'path': str(unit / 'F.v'), 'golden': str(unit / 'G.v'),
                    'weights': str(unit / 'weight.txt')}, timeout=60)['session_id']
    ops = available(app, sid, 'weighted-eco')
    assert ops['solve']['schema']['properties']['strategy'] == {'enum': ['sequential']}
    assert 'solve' not in available(app, sid, 'atomic')
    work = unit / 'work'
    work.mkdir()
    server = create_server(app, sid, time.time() + 600, 'weighted-eco', 'focused', True, work)
    text = lambda r: (r[0][0].text if isinstance(r, tuple) else r[0].text)
    record = json.loads(text(asyncio.run(server.call_tool(
        'invoke', {'operation': 'solve', 'arguments': {'strategy': 'sequential', 'budget_s': 60}, 'timeout': 120}))))
    result = record['result']
    assert result['cec'] == 'equiv' and result['resource_cost'] == 11
    asyncio.run(server.call_tool('export_artifact', {'evidence_id': record['evidence_id'],
                                                     'artifact_sha256': result['patch_v_sha256']}))
    support, _ = structure(unit, (work / 'patch.v').read_text(), (work / 'out.v').read_text())
    assert set(support) == {'n1', 'b', 'c'}
