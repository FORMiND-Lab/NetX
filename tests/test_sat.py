"""NetX symbolic SAT engine: CNF encoding + incremental CaDiCaL, and the
incremental ECO rectifier agreeing with the z3 reference."""
import os
import pytest

from netx.sat.engine import Cnf, Tseitin, SatSolver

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
    from netx.eco.optimal import optimal_support
    sup = optimal_support(s, s.targets[0], budget_s=30)[0]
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
    import shutil
    isolated = tmp_path / "case"
    shutil.copytree(d, isolated)
    d = str(isolated)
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


def test_joint_resynthesizer_domain_neutral():
    """JointResynthesizer with no ECO involved: 2 boolean targets t0,t1 of a
    3-bit input x=(a,b,c), spec S0=a&b, S1=a^c, jointly resynthesized over
    candidates {a,b,c} (as literal "nets" 0,1,2) with a trivial care model."""
    from netx.sat.learn import JointFreeInstance, JointResynthesizer

    class TinyCare:
        """work(v, x) = (v0==S0(x)) and (v1==S1(x)); a,b,c are fresh vars per
        instance, net ids 0/1/2 map directly to their literals."""
        def _vars(self, enc):
            a, b, c = enc.cnf.new_var(), enc.cnf.new_var(), enc.cnf.new_var()
            return {0: a, 1: b, 2: c}

        def _spec(self, enc, r):
            a, b, c = r[0], r[1], r[2]
            s0 = enc.cnf.new_var(); enc.cnf.gate_and(s0, [a, b])       # a&b
            s1 = enc.cnf.new_var(); enc.cnf.gate_xor2(s1, a, c)        # a^c
            return s0, s1

        def _eq(self, enc, x, y):
            d = enc.cnf.new_var(); enc.cnf.gate_xor2(d, x, y)
            eq = enc.cnf.new_var()
            enc.cnf.add([-eq, -d]); enc.cnf.add([eq, d])
            return eq

        def _work_for_v(self, enc, s0, s1, v):
            v0, v1 = v & 1, (v >> 1) & 1
            e0 = enc.cnf.new_var()
            if v0:
                enc.cnf.add([-e0, s0]); enc.cnf.add([e0, -s0])
            else:
                enc.cnf.add([-e0, -s0]); enc.cnf.add([e0, s0])
            e1 = enc.cnf.new_var()
            if v1:
                enc.cnf.add([-e1, s1]); enc.cnf.add([e1, -s1])
            else:
                enc.cnf.add([-e1, -s1]); enc.cnf.add([e1, s1])
            w = enc.cnf.new_var(); enc.cnf.gate_and(w, [e0, e1])
            return w

        def free_instance(self, enc, tag, k):
            r = self._vars(enc)
            by = {(f"x{n}", 0): lit for n, lit in r.items()}
            s0, s1 = self._spec(enc, r)
            t = [enc.cnf.new_var() for _ in range(k)]
            eq0, eq1 = self._eq(enc, t[0], s0), self._eq(enc, t[1], s1)
            work = enc.cnf.new_var(); enc.cnf.gate_and(work, [eq0, eq1])
            return JointFreeInstance(by, work, r, t)

        def instance_for_vs(self, enc, tag, pi_by_name, vs):
            r = {n: pi_by_name[(f"x{n}", 0)] for n in range(3)}
            s0, s1 = self._spec(enc, r)
            return {v: self._work_for_v(enc, s0, s1, v) for v in vs}

        def simulate_work(self, pattern, v):
            a, b, c = (pattern.get("x0", 0) & 1, pattern.get("x1", 0) & 1,
                      pattern.get("x2", 0) & 1)
            s0, s1 = a & b, a ^ c
            return (v & 1) == s0 and ((v >> 1) & 1) == s1

        def synth_instance(self, enc, tag, k):
            r = self._vars(enc)
            s0, s1 = self._spec(enc, r)
            work = [self._work_for_v(enc, s0, s1, v) for v in range(1 << k)]
            return r, work

        def infeasible_literal(self, enc, tag, k):
            return None                            # every x has a correct v

    care = TinyCare()
    r = JointResynthesizer(care, k=2, candidate_nets=[0, 1, 2])
    assert r.feasible()[0] is True
    ok, _cover, _pair = r.validate([0, 1, 2])       # full support must be valid
    assert ok is True
    sup = r.greedy_support(budget_s=10)
    assert sup is not None
    onsets = r.synthesize(sup)
    assert onsets is not None and len(onsets) == 2


def test_satsolver_sparse_model_indexing():
    """Regression: SatSolver.value() must not assume get_model() is a dense
    array indexed by var-1 — CaDiCaL/python-sat only reports variables that
    have appeared in some clause, so a variable read before ANY clause
    mentions it (or one whose defining clauses lag behind others in variable
    number) must still resolve correctly, not IndexError or silently misread
    a neighbouring variable's value."""
    from netx.sat.engine import Cnf, SatSolver
    c = Cnf()
    a, b = c.new_var(), c.new_var()   # allocated but not yet clause-referenced
    s = SatSolver(c)
    r1 = s.solve([])                  # empty CNF: get_model() is genuinely []
    assert r1 is True
    assert s.value(a) in (True, False)   # must not raise
    assert s.value(b) in (True, False)
    # now block whatever we found for `a` and confirm it actually flips
    prev_a = s.value(a)
    block = [-a] if prev_a else [a]
    s.add_clause(block)
    r2 = s.solve([])
    assert r2 is True
    assert s.value(a) != prev_a          # a's value differs from before
    # a gap case: only a HIGH-numbered var (c) is clause-referenced; b (lower)
    # never is — get_model() may report c without b appearing at the "right"
    # dense offset.
    d = c.new_var()
    s.add_clause([d, -d])             # tautology referencing only d
    assert s.solve([]) is True
    assert s.value(d) in (True, False)
    assert s.value(b) in (True, False)   # b still resolvable, not misaligned


def test_allsat_wide_support_no_bitcount_cap():
    """exact_function must not hard-cap on support width (only a pattern-count
    safety cap).  AllSAT's win requires REACHABILITY to be restricted — a
    support of independent free bits has 2**width reachable patterns regardless
    (AllSAT gives no speedup there, honestly); the realistic case it targets is
    a WIDE support whose signals are all DERIVED from a much smaller set of
    true inputs (as in real circuits, where "support" candidates are internal
    signals downstream of few PIs).  Here: 20 support signals, all gates over
    just 4 real PI bits, so only <=16 patterns are truly reachable — must
    resolve in a handful of iterations, not 2**20."""
    from netx.sat.learn import Instance, Resynthesizer

    class DerivedCare:
        NPI, NSUP = 4, 20
        def _pis(self, enc):
            return [enc.cnf.new_var() for _ in range(self.NPI)]
        def _support_signals(self, enc, p):
            sigs = []
            for i in range(self.NSUP):
                a, b = p[i % self.NPI], p[(i + 1) % self.NPI]
                y = enc.cnf.new_var()
                if i % 3 == 0:
                    enc.cnf.gate_and(y, [a, b])
                elif i % 3 == 1:
                    enc.cnf.gate_or(y, [a, b])
                else:
                    enc.cnf.gate_xor2(y, a, b)
                sigs.append(y)
            return sigs
        def _target(self, enc, p):
            y = enc.cnf.new_var(); enc.cnf.gate_and(y, [p[0], p[1]]); return y
        def _neg(self, enc, lit):
            n = enc.cnf.new_var(); enc.cnf.add([-n, -lit]); enc.cnf.add([n, lit])
            return n
        def instance(self, enc, tag):
            p = self._pis(enc)
            sigs = self._support_signals(enc, p)
            by = {(f"p{i}", 0): pi for i, pi in enumerate(p)}
            t = self._target(enc, p)
            read = {i: s for i, s in enumerate(sigs)}
            return Instance(by, t, self._neg(enc, t), read)
        def synth_instance(self, enc, tag):
            p = self._pis(enc)
            sigs = self._support_signals(enc, p)
            read = {i: s for i, s in enumerate(sigs)}
            return read, self._target(enc, p)
        def infeasible_literal(self, enc, tag):
            return None

    care = DerivedCare()
    support = list(range(care.NSUP))       # width 20 -> 2**20 would be ~1e6
    r = Resynthesizer(care, support)
    import time
    t0 = time.time()
    minterms = r.exact_function(support, max_patterns=10_000)
    dt = time.time() - t0
    assert minterms is not None
    assert dt < 15, f"AllSAT took {dt:.1f}s for a 16-reachable-pattern support"


def test_joint_cli_validate_translates_names_to_ids(tmp_path):
    """Regression: joint_cli.validate() must translate the agent-proposed
    support (signal NAMES) to net ids before querying JointResynthesizer
    (which is keyed by id) -- otherwise every assumption is silently dropped
    and validate() ignores whatever support the agent proposed, repeating the
    same 'add this signal' suggestion forever."""
    import subprocess, sys, json, os
    d = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "iccad2017")
    B = os.environ.get("NETX_TEST_2017_BENCH")
    if not B:
        import pytest
        pytest.skip("real ICCAD-2017 multi-target bench not available in CI")
    sess = str(tmp_path / "s")
    root = os.path.join(os.path.dirname(__file__), "..")
    def run(*a):
        r = subprocess.run([sys.executable, "-m", "netx.eco.joint_cli", "-s",
                            sess, *a], capture_output=True, text=True, cwd=root)
        return json.loads(r.stdout)
    run("load", f"{B}/unit16/F.v", f"{B}/unit16/G.v", '"unit16"')
    sup = []
    seen = set()
    for _ in range(30):
        v = run("validate", json.dumps({"support": sup, "budget_s": 20}))
        if v["valid"] is True:
            break
        add = v["distinguishing_candidates"][0]["signal"]
        assert add not in seen, f"regression: {add} suggested twice"
        seen.add(add); sup.append(add)
    assert v["valid"] is True


def test_joint_synthesize_detects_sprawling_vs_compact():
    """Regression locking in the mechanism behind joint_cli.probe_synthesizable:
    JointResynthesizer.synthesize(max_patterns=N) must return None (sprawling)
    for a support with genuinely many reachable combinations, and a real list
    for a compact one -- a SAT-valid support is not automatically cheap to
    synthesize (validated against a real case: a 32-signal support on ICCAD-
    2017 unit10 validated in seconds but had 228,970+ reachable patterns)."""
    from netx.sat.learn import JointFreeInstance, JointResynthesizer

    class IndependentBitsCare:
        """k=1 target = AND of ALL support bits; support bits are otherwise
        free/uncorrelated -> genuinely many reachable combinations (sprawling
        by construction, not a tool artifact)."""
        N = 16
        def _vars(self, enc):
            return [enc.cnf.new_var() for _ in range(self.N)]
        def _target(self, enc, xs):
            y = enc.cnf.new_var(); enc.cnf.gate_and(y, xs); return y
        def _eq_const(self, enc, lit, val):
            """literal that's true iff lit == val (val: 0 or 1)."""
            if val:
                return lit
            n = enc.cnf.new_var(); enc.cnf.add([-n, -lit]); enc.cnf.add([n, lit])
            return n
        def free_instance(self, enc, tag, k):
            xs = self._vars(enc)
            by = {(f"x{i}", 0): x for i, x in enumerate(xs)}
            tgt = self._target(enc, xs)
            t = enc.cnf.new_var()               # k=1 free var
            d = enc.cnf.new_var(); enc.cnf.gate_xor2(d, t, tgt)
            work = enc.cnf.new_var()            # work <-> t==tgt
            enc.cnf.add([-work, -d]); enc.cnf.add([work, d])
            read = {i: x for i, x in enumerate(xs)}
            return JointFreeInstance(by, work, read, [t])
        def instance_for_vs(self, enc, tag, pi_by_name, vs):
            xs = [pi_by_name[(f"x{i}", 0)] for i in range(self.N)]
            tgt = self._target(enc, xs)
            return {v: self._eq_const(enc, tgt, v) for v in vs}
        def simulate_work(self, pattern, v):
            bits = [pattern.get(f"x{i}", 0) & 1 for i in range(self.N)]
            return all(bits) == bool(v)
        def synth_instance(self, enc, tag, k):
            xs = self._vars(enc)
            read = {i: x for i, x in enumerate(xs)}
            tgt = self._target(enc, xs)
            work = [self._eq_const(enc, tgt, v) for v in range(1 << k)]
            return read, work
        def infeasible_literal(self, enc, tag, k):
            return None

    care = IndependentBitsCare()
    support = list(range(care.N))          # 16 independent bits -> 2**16 reachable
    r = JointResynthesizer(care, k=1, candidate_nets=support)
    sprawling = r.synthesize(support, max_patterns=500)
    assert sprawling is None, "16 independent bits must exceed a 500-pattern cap"
    # the "compact" direction (few reachable patterns despite a real support)
    # is covered by test_allsat_wide_support_no_bitcount_cap via Resynthesizer,
    # the same underlying AllSAT/max_patterns mechanism JointResynthesizer uses


def test_compression_scores_identifies_correlated_signal():
    """compressive_search.compression_scores: a candidate that's a COPY of an
    existing support signal should score ~1.0 (adds no new reachable
    combinations); an independent one should score higher."""
    from netx.eco.session import EcoSession
    from netx.eco.compressive_search import compression_scores
    d = os.path.join(os.path.dirname(__file__), "..", "benchmarks", "eco",
                     "iccad2017", "unit4")
    if not os.path.exists(os.path.join(d, "F.v")):
        pytest.skip("bench missing")
    s = EcoSession(os.path.join(d, "F.v"), os.path.join(d, "G.v"))
    t = s.targets[0]
    cands = s.candidate_nets(t)
    assert len(cands) >= 2
    support = [cands[0]]
    scores = compression_scores(s, support, [cands[0], cands[1]])
    # the support signal itself, re-offered as a "candidate", is perfectly
    # correlated with itself -> growth ratio must be 1.0 (adds nothing new)
    assert abs(scores[cands[0]] - 1.0) < 1e-9
    assert scores[cands[1]] >= 1.0
