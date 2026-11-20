from itertools import combinations, product

from pysat.solvers import Cadical300

from benchmarks.eco_exact_five_bound import _restrict
from benchmarks.eco_unit_lower_bound import _one_donor
from netx.sat.engine import Cnf


def test_five_cut_partitions_choose_exactly_the_expected_multiplicities():
    for roots, distribution in product(('constant', 'signals'), ('balanced', 'triple')):
        cnf = Cnf()
        cuts = range(10, 16)
        primary = {2, 3, 4}
        choices = [_one_donor(cnf, [*sorted(primary), *cuts]) for _ in range(3)]
        taps = {bit: [cnf.new_var() for _ in range(6)] for bit in cuts}
        for flags in taps.values():
            for left, right in combinations(flags, 2):
                cnf.add([-left, -right])
        _restrict(cnf, choices, taps, primary, roots, distribution)

        expected = [1, 2, 2] if distribution == 'balanced' else [1, 1, 3]
        leaves = ('0', 15, 3) if roots == 'constant' else (2, 15, 3)
        selected = [row[leaf] for row, leaf in zip(choices, leaves, strict=True)]
        with Cadical300(bootstrap_with=cnf.clauses) as solver:
            for assignments in product(range(3), repeat=5):
                assumptions = [taps[bit][2 * role + bit % 2] for bit, role in zip(cuts, assignments)]
                assert solver.solve(assumptions=selected + assumptions) is (
                    sorted(assignments.count(role) for role in range(3)) == expected
                )
            assert not solver.solve(assumptions=[-flag for flags in taps.values() for flag in flags])
            assert not solver.solve(assumptions=[choices[0][2], choices[1][4], choices[2][3]])
            assert not solver.solve(assumptions=[choices[0][15], choices[1][15]])
            assert not solver.solve(assumptions=[choices[1][15], taps[15][2]])
            assert not solver.solve(assumptions=[row[role % 3 * 2]
                                                 for role, row in enumerate(taps.values())])
