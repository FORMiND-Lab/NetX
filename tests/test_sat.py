"""NetX symbolic SAT engine: CNF encoding + incremental CaDiCaL, and the
incremental ECO rectifier agreeing with the z3 reference."""
import os
import pytest

from netx.verify.sat import Cnf, Tseitin, SatSolver

BENCH = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "eco")


def test_cnf_solver_basic():
    c = Cnf()
    a, b = c.new_var(), c.new_var()
    c.add([a, b]); c.add([-a])
    s = SatSolver(c)
    assert s.solve() is True
    assert s.value(b) is True          # a false forces b true
    assert s.solve([-b]) is False      # contradiction under assumption


def test_tseitin_and_gate():
    from netx.circuit.netlist import Netlist
    nl = Netlist()
    x = nl.new_net("x"); y = nl.new_net("y"); o = nl.new_net("o")
    nl.pis = [x, y]
    nl.add_gate("and", o, (x, y))
    enc = Tseitin()
    lit = enc.encode(nl, {x: enc.cnf.new_var(), y: enc.cnf.new_var()})
    s = SatSolver(enc.cnf)
    # o must be 1 only when both inputs 1
    assert s.solve([lit[o]]) is True
    assert s.value(lit[x]) and s.value(lit[y])
    assert s.solve([lit[o], -lit[x]]) is False


@pytest.mark.parametrize("case", ["unit1", "unit4"])
def test_incremental_matches_z3(case):
    pytest.importorskip("z3")
    from netx.eco.session import EcoSession
    from netx.eco.formal import RectifyFormal
    from netx.eco.formal_inc import RectifyIncremental
    d = os.path.join(os.path.dirname(__file__), "..",
                     "benchmarks", "eco", "iccad2017", case)
    if not os.path.exists(os.path.join(d, "F.v")):
        pytest.skip("bench missing")
    s = EcoSession(os.path.join(d, "F.v"), os.path.join(d, "G.v"))
    t = s.targets[0]; s._cur_target = t
    z = RectifyFormal(s, t); inc = RectifyIncremental(s, t)
    assert z.feasible()[0] == inc.feasible()[0]
    # empty support is invalid for both, and both agree on a valid support
    assert z.validate([])[0] == inc.validate([])[0]
    from netx.eco.optimal import optimal_support
    sup, _cost, opt = optimal_support(s, t, budget_s=60)
    if opt:
        assert z.validate(sup)[0] is True
        assert inc.validate(sup)[0] is True


def test_patch_size_alignment():
    """Generate + optimize a real patch and measure its size (paper's axis)."""
    from netx.eco.session import EcoSession
    from netx.eco.patchgen import patch_size
    d = os.path.join(os.path.dirname(__file__), "..",
                     "benchmarks", "eco", "iccad2017", "unit4")
    if not os.path.exists(os.path.join(d, "F.v")):
        import pytest
        pytest.skip("bench missing")
    s = EcoSession(os.path.join(d, "F.v"), os.path.join(d, "G.v"))
    import json
    rec = os.path.join(os.path.dirname(__file__), "..",
                       "results", "eco_best", "unit4.json")
    sup = json.load(open(rec))["support"]
    ps = patch_size(s, s.targets[0], sup)
    assert ps.get("aig_nodes") is not None and ps["aig_nodes"] >= 0
    assert ps["resource_cost"] == 32


def test_iccad21_single_wire():
    """ICCAD-2021 Problem A adapter: solve a single-wire case end to end."""
    from netx.eco.iccad21 import Case2021, solve_case
    d = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "iccad21",
                     "test01")
    if not os.path.exists(os.path.join(d, "g1.v")):
        import pytest
        pytest.skip("iccad21 bench missing")
    c = Case2021(d)
    assert c.differing_pos() == ["o"]
    r = solve_case(c, max_targets=10, budget_s=30)
    assert r["status"] == "patched"
    assert r["aig_nodes"] is not None
    assert "top_eco" in r["patch_v"]


def test_iccad21_multi_target():
    """Multi-output rectification: a case needing several rectified bits, with
    the combined patch abc-CEC equivalent to R2."""
    from netx.eco.iccad21 import Case2021, multi_solve_case
    d = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "iccad21",
                     "test08")
    if not os.path.exists(os.path.join(d, "g1.v")):
        import pytest
        pytest.skip("iccad21 bench missing")
    r = multi_solve_case(Case2021(d), budget_s=60)
    assert r["status"] == "patched"
    assert r["n_targets"] >= 2
    assert r["cec"] == "equiv"


def test_sat_infra_equiv_and_resynth():
    """The general (task-neutral) SAT infra: netlist equivalence + resynthesis
    of a target as a function of a validated support, independent of ECO."""
    from netx.circuit.netlist import Netlist
    from netx.sat.equiv import equivalent, differing_bits
    # a = AND(x,y); b = OR(x,y)  -> differ on output o
    def build(kind):
        nl = Netlist()
        x = nl.new_net("x"); y = nl.new_net("y"); o = nl.new_net("o")
        nl.pis = [x, y]
        from netx.circuit.netlist import Word
        nl.in_words = [Word("x", [x], True), Word("y", [y], True)]
        nl.out_words = [Word("o", [o], False)]
        nl.pos = [o]
        nl.add_gate(kind, o, (x, y))
        return nl
    a, b = build("and"), build("or")
    assert equivalent(a, a) is True
    assert equivalent(a, b) is False
    assert [(nm, i) for (nm, i, _x, _y) in differing_bits(a, b)] == [("o", 0)]


def test_iccad21_agent_ops(tmp_path):
    """Agent-drivable 2021 ECO ops compose into a CEC-equiv solve."""
    import subprocess, sys, json, os
    d = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "iccad21",
                     "test08")
    if not os.path.exists(os.path.join(d, "g1.v")):
        import pytest
        pytest.skip("iccad21 bench missing")
    sess = str(tmp_path / "s")
    root = os.path.join(os.path.dirname(__file__), "..")
    def run(*a):
        r = subprocess.run([sys.executable, "-m", "netx.eco.cli21", "-s", sess, *a],
                           capture_output=True, text=True, cwd=root)
        return json.loads(r.stdout)
    ov = run("load", os.path.join(d, "g1.v"), os.path.join(d, "r2.v"))
    assert len(ov["differing_bits"]) >= 2
    res = run("solve", json.dumps({"budget_s": 60}))
    assert res["ok"] and res["cec"] == "equiv"


def test_iccad21_frontier_copy():
    """Wide-arithmetic ECO conquered by SAT-verified frontier-copy: copy R2's
    changed logic onto G1 wires proven equal to R2 intermediates."""
    from netx.eco.iccad21 import Case2021, frontier_copy_solve
    import os
    d = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "iccad21",
                     "test03")
    if not os.path.exists(os.path.join(d, "g1.v")):
        import pytest
        pytest.skip("iccad21 bench missing")
    r = frontier_copy_solve(Case2021(d))
    assert r["status"] == "patched" and r["cec"] == "equiv"
    assert r["n_verified_matches"] > 0
