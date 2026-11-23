"""Sequential multi-target rectification and golden-cone transplant."""
import pytest

pytest.importorskip('pysat')

from netx.eco.session import EcoSession
from netx.eco.sequential import rectify

GOLDEN = """module top (a, b, c, d, y, z);
input a, b, c, d;
output y, z;
wire g1, g2;
and (g1, a, b);
xor (g2, g1, c);
or (y, g2, d);
or (z, b, c);
endmodule
"""

# t_0 must be a&b (an implementation net n1 already computes it); t_1 must be b|c.
IMPL = """module top (a, b, c, d, y, z);
input a, b, c, d;
output y, z;
wire t_0, t_1, n1, n2, n3;
and (n1, a, b);
xor (n2, t_0, c);
or (y, n2, d);
buf (z, t_1);
not (n3, n1);
endmodule
"""

# Only t_0 ^ t_1 is observable: the targets are interdependent.
XOR_GOLDEN = """module top (a, b, y);
input a, b;
output y;
xor (y, a, b);
endmodule
"""
XOR_IMPL = """module top (a, b, y);
input a, b;
output y;
wire t_0, t_1;
xor (y, t_0, t_1);
endmodule
"""


def _case(tmp_path, impl, golden, weights):
    (tmp_path / 'F.v').write_text(impl)
    (tmp_path / 'G.v').write_text(golden)
    (tmp_path / 'weight.txt').write_text(''.join(f'{k} {v}\n' for k, v in weights.items()))
    return EcoSession(str(tmp_path / 'F.v'), str(tmp_path / 'G.v'))


@pytest.mark.parametrize('use_golden', [True, False])
def test_two_targets_are_patched_and_proved(tmp_path, use_golden):
    s = _case(tmp_path, IMPL, GOLDEN, {'a': 5, 'b': 5, 'c': 5, 'd': 5, 'n1': 1, 'n3': 1})
    r = rectify(s, order=['t_0', 't_1'], budget_s=120, use_golden=use_golden)
    assert r['ok'] and r['cec'] == 'equiv'
    patches = r['_patches']
    # The cheapest reading of a&b is the existing net n1 (or its complement n3).
    assert set(patches['t_0'].support) <= {'n1', 'n3'}
    assert set(patches['t_1'].support) == {'b', 'c'}
    assert r['resource_cost'] == 11


def test_golden_transplant_uses_proved_equal_leaf(tmp_path):
    s = _case(tmp_path, IMPL, GOLDEN, {'a': 5, 'b': 5, 'c': 5, 'd': 5, 'n1': 1})
    r = rectify(s, order=['t_0', 't_1'], budget_s=120)
    assert [e['method'] for e in r['targets']] == ['golden-transplant', 'golden-transplant']
    assert r['_patches']['t_0'].support == ('n1',)


def test_interdependent_targets_need_no_shared_support(tmp_path):
    s = _case(tmp_path, XOR_IMPL, XOR_GOLDEN, {'a': 1, 'b': 1})
    for use_golden in (True, False):
        r = rectify(s, order=['t_0', 't_1'], budget_s=120, use_golden=use_golden)
        assert r['ok'] and r['cec'] == 'equiv'
        assert r['resource_cost'] <= 2


def test_unweighted_signals_are_never_read(tmp_path):
    # n1 is not listed in weight.txt, so it is not a legal base node.
    s = _case(tmp_path, IMPL, GOLDEN, {'a': 5, 'b': 5, 'c': 5, 'd': 5})
    r = rectify(s, order=['t_0', 't_1'], budget_s=120)
    assert r['ok']
    used = {n for p in r['_patches'].values() for n in p.support}
    assert used <= {'a', 'b', 'c', 'd'}


CONST_GOLDEN = """module top (a, b, c, y);
input a, b, c;
output y;
wire g1, g2;
and (g1, a, 1'b1);
xor (g2, g1, b);
or (y, g2, c);
endmodule
"""
CONST_IMPL = """module top (a, b, c, y);
input a, b, c;
output y;
wire t_0;
or (y, t_0, c);
endmodule
"""


def test_golden_constants_reach_the_patched_netlist(tmp_path):
    from netx.providers.eco import invoke
    s = _case(tmp_path, CONST_IMPL, CONST_GOLDEN, {'a': 1, 'b': 1, 'c': 1})
    result, _state = invoke('eco-weighted', tmp_path, 0, {}, 'solve', {'budget_s': 30})
    assert result['cec'] == 'equiv' and result['strategy'] == 'sequential'
    assert 'patched_verilog' in result
    assert set(s.candidate_nets('t_0')) >= set(result['support'])


# t_1 is cheapest as a copy of n2 = t_0 ^ c, a net in t_0's fanout.
FANOUT_GOLDEN = """module top (a, b, c, y, z);
input a, b, c;
output y, z;
wire g1;
and (g1, a, b);
xor (y, g1, c);
not (z, y);
endmodule
"""
FANOUT_IMPL = """module top (a, b, c, y, z);
input a, b, c;
output y, z;
wire t_0, t_1, n1, n2;
and (n1, a, b);
xor (n2, t_0, c);
buf (y, n2);
not (z, t_1);
endmodule
"""


def test_reads_fanout_of_an_earlier_patched_target_without_loops(tmp_path):
    s = _case(tmp_path, FANOUT_IMPL, FANOUT_GOLDEN, {'a': 9, 'b': 9, 'c': 9, 'n1': 1, 'n2': 1})
    r = rectify(s, order=['t_0', 't_1'], budget_s=120)
    assert r['ok'] and r['cec'] == 'equiv'
    assert r['_patches']['t_1'].support == ('n2',) and r['resource_cost'] == 2
    closed = rectify(s, order=['t_0', 't_1'], budget_s=120, fanout_reads=False)
    assert closed['ok'] and closed['resource_cost'] > 2


def test_polish_stages_may_read_repaired_targets(tmp_path):
    # Elimination and joint cover get the same target reads as the first pass:
    # a later target may read an earlier repaired one, and the result is proved.
    import time
    from netx.eco.sequential import _eliminate, _joint_cover, _all_signals, verify_patches
    from netx.eco.transplant import GoldenMatch
    s = _case(tmp_path, IMPL, GOLDEN, {'a': 5, 'b': 5, 'c': 5, 'd': 5, 'n1': 1, 'n3': 1})
    r = rectify(s, order=['t_0', 't_1'], budget_s=60, improve=False)
    patches, targets = dict(r['_patches']), ['t_0', 't_1']
    tset = set(s.targets)
    total = lambda ps: sum(s.w(n) for n in {x for p in ps.values() for x in p.support} if n not in tset)
    reads = lambda patched: [x for x in patched if x in tset]
    seen = []
    import netx.eco.sequential as seq
    real = seq.TargetProblem

    class Spy(real):
        def __init__(self, session, nl, target, later, candidates, deadline, **kw):
            seen.append((target, [c for c in candidates if c in tset]))
            super().__init__(session, nl, target, later, candidates, deadline, **kw)
    seq.TargetProblem = Spy
    try:
        before = total(patches)
        match = GoldenMatch(s, _all_signals(s), set(s.weights))
        _eliminate(s, patches, targets, _all_signals(s), match, time.monotonic() + 20, 0.5, True, total, reads)
        _joint_cover(s, patches, targets, _all_signals(s), time.monotonic() + 20, total, reads=reads)
    finally:
        seq.TargetProblem = real
    assert total(patches) <= before and verify_patches(s, patches) == 'equiv'
    assert any(t == 't_1' and 't_0' in got for t, got in seen)
