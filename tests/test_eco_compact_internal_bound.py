from pysat.solvers import Cadical300

from benchmarks.eco_compact_internal_bound import order_independent_donors
from benchmarks.eco_unit_lower_bound import _one_donor
from netx.sat.engine import Cnf


def test_internal_order_follows_the_actual_repaired_fanin():
    cnf = Cnf()
    lanes = [('$pos', 9, 7, None), ('$pos', 7, 5, None), ('$pos', 22, 2, None)]
    bits = [2, 5, 7, 9, 22]
    choices = [_one_donor(cnf, [9, 22]) for _ in range(2)]
    sites = {bit: cnf.new_var() for bit in (5, 7)}
    taps = {bit: [cnf.new_var() for _ in range(4)] for bit in sites}
    for bit, site in sites.items():
        cnf.gate_or(site, taps[bit])
    order_independent_donors(cnf, lanes, bits, sites, choices, taps, ([9, 22], [9, 22]), 0)
    descending = [choices[0][22], choices[1][9]]
    ascending = [choices[0][9], choices[1][22]]
    with Cadical300(bootstrap_with=cnf.clauses) as solver:
        untouched = [-flag for row in taps.values() for flag in row]
        assert not solver.solve(assumptions=descending + untouched)
        assert solver.solve(assumptions=ascending + untouched)

        # Both polarities make old driver 9 depend on an earlier copy of 22.
        for earlier in (0, 1):
            first_cut = [flag if i == earlier else -flag for i, flag in enumerate(taps[5])]
            assert solver.solve(assumptions=descending + first_cut + [-sites[7]])

            # A cut at 7 sourced from another role hides the earlier tap at 5.
            second_cut = [-flag if i != 2 else flag for i, flag in enumerate(taps[7])]
            assert not solver.solve(assumptions=descending + first_cut + second_cut)
