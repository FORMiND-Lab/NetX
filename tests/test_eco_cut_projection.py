from itertools import product

from pysat.solvers import Cadical300

from benchmarks.eco_cut_projection import add_cost_cap, project, projection_query
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.raw_eco import raw_module
from netx.verify.source_patch import verify


def test_projection_removes_coupled_repairs_and_keeps_old_driver_import(tmp_path):
    module = """
module top(a, b, c, z);
input a, b, c;
output [1:0] z;
wire t, u, low;
not (t, a);
not (u, b);
xor (low, t, u);
assign z[0] = low;
SECOND
endmodule
"""
    source, golden = tmp_path / 'g1.v', tmp_path / 'r2.v'
    source.write_text(module.replace('SECOND', 'buf (z[1], c);'))
    golden.write_text(module.replace('SECOND', 'xnor (z[1], t, b);'))
    raw = {}
    for path in (source, golden):
        lowered = tmp_path / path.stem
        lowered.mkdir()
        raw[path.stem], _ = raw_module(path, lowered)
    patch = parse_verilog_netlist(r"""
module top_eco(t, u, \z[1] , t_in, u_in, b);
output t, u, \z[1] ;
input t_in, u_in, b;
not (t, t_in);
not (u, u_in);
xnor (\z[1] , t_in, b);
endmodule
""")
    pins = patch.pos
    samples = [dict(zip('abc', bits)) for bits in product((0, 1), repeat=3)]
    cnf, selectors, units = projection_query(raw['g1'], raw['r2'], patch, samples)
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        for choices in product((False, True), repeat=3):
            if not any(choices):
                continue
            kept = [pin for pin, choice in zip(pins, choices) if choice]
            text = project(patch, kept)
            expected = 'proved' if choices in ((True, True, True), (False, False, True)) else 'refuted'
            assert verify(source, golden, text)['status'] == expected
            assumptions = [selectors[pin] if pin in kept else -selectors[pin] for pin in pins]
            assert solver.solve(assumptions=assumptions) == (expected == 'proved')
    improved = project(patch, pins[-1:])
    assert 'input t;' in improved and 't_in' not in improved
    assert eco_patch_cost(project(patch, pins))['cost'] == 4
    assert eco_patch_cost(improved)['cost'] == 3
    add_cost_cap(cnf, units, 3)
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        assert solver.solve()
        assert set(solver.get_model()) & set(selectors.values()) == {selectors[pins[-1]]}
