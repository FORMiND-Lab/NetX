"""Check that the cut cap counts repaired sites across both root families."""
from itertools import product

from pysat.solvers import Cadical195

from benchmarks.eco_unit_lower_bound import build_query, raw_module


def lower(tmp_path, name, verilog):
    work = tmp_path / name
    work.mkdir()
    source = work / 'original.v'
    source.write_text(verilog)
    module, _ = raw_module(source, work)
    return module


def satisfiable(g1, r2, samples, cuts, family):
    cnf, _ = build_query(g1, r2, samples, 3, max_cuts=cuts, family=family)
    with Cadical195(bootstrap_with=cnf.clauses) as solver:
        return solver.solve()


def test_two_outputs_require_two_distinct_rectifications(tmp_path):
    g1 = lower(tmp_path, 'g1', 'module top(input a, output p, q); buf(p,a); buf(q,a); endmodule')
    r2 = lower(tmp_path, 'r2', "module top(input a, output p, q); buf(p,1'b0); buf(q,1'b1); endmodule")
    inputs = [{'a': a} for a in (0, 1)]
    assert not satisfiable(g1, r2, inputs, 1, 'unary')
    assert satisfiable(g1, r2, inputs, 2, 'unary')


def test_one_cut_can_use_an_essential_binary_root(tmp_path):
    g1 = lower(tmp_path, 'g1', 'module top(input a,b, output y); buf(y,a); endmodule')
    r2 = lower(tmp_path, 'r2', 'module top(input a,b, output y); xnor(y,a,b); endmodule')
    inputs = [{'a': a, 'b': b} for a, b in product((0, 1), repeat=2)]
    assert not satisfiable(g1, r2, inputs, 1, 'unary')
    assert satisfiable(g1, r2, inputs, 1, 'binary')


def test_four_units_can_share_two_binary_roots_on_the_same_leaves(tmp_path):
    g1 = lower(tmp_path, 'g1', 'module top(input a,b, output y,z); buf(y,a); buf(z,b); endmodule')
    r2 = lower(tmp_path, 'r2', 'module top(input a,b, output y,z); and(y,a,b); xor(z,a,b); endmodule')
    inputs = [{'a': a, 'b': b} for a, b in product((0, 1), repeat=2)]
    for cost, expected in ((3, False), (4, True)):
        cnf, _ = build_query(g1, r2, inputs, cost)
        with Cadical195(bootstrap_with=cnf.clauses) as solver:
            assert solver.solve() is expected
