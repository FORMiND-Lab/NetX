"""Structural (golden-copy) ECO rectification (netx/eco/structural.py) and
its marginal (existential-over-other-targets) care model
(netx/eco/marginal.py).

Synthetic fixtures mirror the real finding this was built for (ICCAD-2017
unit10/unit6/unit19, not vendored in this repo -- see CLAUDE.md /
tests/test_coordinate_descent.py for why): the implementation is missing a
small sub-cone whose output was left as an undriven target wire, while the
golden circuit still computes that exact function on an internal net that
isn't literally named the same. `structural_solve` must find that golden
net purely by simulate-then-SAT-verify signature matching (no signal-search
synthesis at all) and copy its fan-in cone back onto the implementation's own
primary inputs, CEC-verified."""
import subprocess

import numpy as np
import pytest

from netx.eco.marginal import marginal_care, marginal_solve
from netx.eco.session import EcoSession
from netx.eco.structural import (
    _ConeBuilder, _valid_vectors_at, structural_solve, structural_solve_targeted,
)

have_abc = subprocess.run(["which", "yosys-abc"],
                          capture_output=True).returncode == 0
have_yosys = subprocess.run(["which", "yosys"],
                            capture_output=True).returncode == 0
needs_tools = pytest.mark.skipif(not (have_abc and have_yosys),
                                 reason="yosys/yosys-abc not available")

# single target: F is missing G's "and(a,b)" sub-cone entirely; t_0 must
# equal it, but nothing in F is named that way.
F_SINGLE = """\
module top ( y0 , a , b , c );
input a , b , c ;
output y0 ;
wire t_0 ;

xor ( y0 , t_0 , c );

endmodule
"""

G_SINGLE = """\
module top ( y0 , a , b , c );
input a , b , c ;
output y0 ;
wire m ;

and ( m , a , b );
xor ( y0 , m , c );

endmodule
"""

# two independent targets: t_0 must equal G's and(a,b), t_1 must equal G's
# or(b,c) -- two unrelated missing sub-cones, each fully determined (no
# don't-care slack at all, unlike the real unit6 finding), so marginal_care
# should agree exactly with plain per-target rectify() here.
F_MULTI = """\
module top ( y0 , y1 , a , b , c );
input a , b , c ;
output y0 , y1 ;
wire t_0 ;
wire t_1 ;

xor ( y0 , t_0 , c );
xor ( y1 , t_1 , a );

endmodule
"""

G_MULTI = """\
module top ( y0 , y1 , a , b , c );
input a , b , c ;
output y0 , y1 ;
wire m ;
wire n ;

and ( m , a , b );
xor ( y0 , m , c );
or ( n , b , c );
xor ( y1 , n , a );

endmodule
"""


def _write(tmp_path, impl_text, golden_text):
    impl = tmp_path / "F.v"; impl.write_text(impl_text)
    golden = tmp_path / "G.v"; golden.write_text(golden_text)
    return EcoSession(str(impl), str(golden))


def test_marginal_care_matches_rectify_for_a_single_target(tmp_path):
    s = _write(tmp_path, F_SINGLE, G_SINGLE)
    rec = marginal_care(s)["t_0"]
    plain = s.rectify("t_0")
    assert np.array_equal(rec["onset"], plain["onset"])
    assert np.array_equal(rec["offset"], plain["offset"])
    assert rec["feasible"]


def test_marginal_care_two_independent_targets_are_fully_determined(tmp_path):
    s = _write(tmp_path, F_MULTI, G_MULTI)
    recs = marginal_care(s)
    assert set(recs) == {"t_0", "t_1"}
    for t, rec in recs.items():
        assert rec["feasible"]
        # no don't-cares at all: each target's value is pinned by its own
        # xor'd PO regardless of the other target (they don't interact)
        assert rec["n_dc"] == 0


@needs_tools
def test_structural_solve_finds_golden_cone_for_single_target(tmp_path):
    s = _write(tmp_path, F_SINGLE, G_SINGLE)
    res = structural_solve(s, abc_timeout=30.0)
    assert res["ok"] and res["cec"] == "equiv"
    assert set(res["support"]) == {"a", "b"}


@needs_tools
def test_structural_solve_finds_golden_cones_for_two_targets(tmp_path):
    s = _write(tmp_path, F_MULTI, G_MULTI)
    res = structural_solve(s, abc_timeout=30.0)
    assert res["ok"] and res["cec"] == "equiv"
    assert set(res["support"]) <= {"a", "b", "c"}
    # each individual patch must depend on the RIGHT two PIs
    assert set(res["patches"]["t_0"].support) == {"a", "b"}
    assert set(res["patches"]["t_1"].support) == {"b", "c"}


@needs_tools
def test_structural_solve_reports_quantified_gap_when_no_exact_match(tmp_path):
    """If no golden signal exactly matches a target's required function, the
    module must say so with a quantified best-agreement figure, never
    silently fall back to a guess."""
    f = """\
module top ( y0 , a , b );
input a , b ;
output y0 ;
wire t_0 ;

xor ( y0 , t_0 , b );

endmodule
"""
    # golden's y0 depends on BOTH a and b in a way no single internal net
    # captures on its own (y0 = maj(a,b,~a) style non-decomposable relation);
    # simplest genuine non-match: golden doesn't even read `t_0`'s role the
    # same way -- make golden's y0 a function with no sub-net equal to
    # required t_0* = a (the only node ever equal to `a` here is `a` itself,
    # which IS a match -- so force a genuine miss by using an unrelated
    # golden output instead).
    g = """\
module top ( y0 , a , b );
input a , b ;
output y0 ;

and ( y0 , a , b );

endmodule
"""
    s = _write(tmp_path, f, g)
    res = structural_solve(s, abc_timeout=30.0)
    # required t_0* = a XOR y0_golden = a XOR (a AND b); no golden net (a, b,
    # or a AND b) equals that function, so this must be reported as a miss.
    if not res["ok"]:
        assert "best_agreement" in res
        assert "t_0" in res["best_agreement"]
    else:
        # if some coincidental net DID match (small truth table, plausible),
        # the result must still be genuinely CEC-verified either way.
        assert res["cec"] == "equiv"


def test_marginal_solve_end_to_end(tmp_path):
    """marginal_solve (independent per-target CEGIS synthesis, not the
    structural-copy path) should also close this fixture, confirming the
    two techniques agree on a case simple enough for both."""
    if not (have_abc and have_yosys):
        pytest.skip("yosys/yosys-abc not available")
    s = _write(tmp_path, F_MULTI, G_MULTI)
    res = marginal_solve(s, max_iters=10, abc_timeout=30.0)
    assert res["ok"] and res["cec"] == "equiv"


def _sim_patch_at(s, target, patch, pattern):
    """The patched value of `target` at one PI pattern (dict), holding every
    OTHER undriven target at const 0 -- for directly probing `_ConeBuilder`
    output without needing a full multi-target splice."""
    from netx.eco.session import Patch
    others = {t: Patch(t, "const", "0", const=0) for t in s.targets if t != target}
    nl = s._patched_netlist_multi({**others, target: patch})
    forced = s._forced_from_pat(pattern)
    vals = s._sim(nl, forced)
    tid = s._net_by_name(nl, target)
    return bool(int(vals[tid][0]) & 1)


def test_build_with_overrides_is_a_mux_not_a_blind_flip(tmp_path):
    """Regression for a real bug: an earlier version XORed in a "correction"
    bit assuming the base cone always DISAGREES with the desired value at an
    override point (true for find_best_g_signal's OWN overrides, which come
    from a measured mismatch) -- but `structural_solve_targeted` passes in
    externally-determined desired values that the base cone may already
    satisfy, and blindly flipping then produces the WRONG value.  Caught by
    comparing before/after adding an override and finding the target's value
    unexpectedly changed even though the "desired" value already held."""
    s = _write(tmp_path, F_SINGLE, G_SINGLE)
    m = s._net_by_name(s.golden, "m")            # golden's and(a,b)
    cb = _ConeBuilder(s, {})
    p_base = cb.build(m, False, "t_0")

    pat_m_true = {"a": 1, "b": 1, "c": 0}          # m = a&b = 1 here
    pat_m_false = {"a": 0, "b": 1, "c": 0}         # m = 0 here
    assert _sim_patch_at(s, "t_0", p_base, pat_m_true) is True
    assert _sim_patch_at(s, "t_0", p_base, pat_m_false) is False

    # override to the value the base ALREADY computes: must be a no-op
    cb1 = _ConeBuilder(s, {})
    p_agree = cb1.build_with_overrides(m, False, "t_0", [(pat_m_true, True)],
                                       s.impl.in_words)
    assert _sim_patch_at(s, "t_0", p_agree, pat_m_true) is True
    # and the base's value elsewhere must be untouched
    assert _sim_patch_at(s, "t_0", p_agree, pat_m_false) is False

    # override to the OPPOSITE of what the base computes: must flip
    cb2 = _ConeBuilder(s, {})
    p_flip = cb2.build_with_overrides(m, False, "t_0", [(pat_m_true, False)],
                                      s.impl.in_words)
    assert _sim_patch_at(s, "t_0", p_flip, pat_m_true) is False
    assert _sim_patch_at(s, "t_0", p_flip, pat_m_false) is False


def test_valid_vectors_at_matches_direct_masks(tmp_path):
    """_valid_vectors_at (single-pattern, used by structural_solve_targeted
    to diagnose which target is at fault at a failing input) must agree with
    the full-stimulus marginal_care machinery on a fully-determined case."""
    s = _write(tmp_path, F_MULTI, G_MULTI)
    # a=1,b=1,c=0 -> t_0*=and(a,b)=1, t_1*=or(b,c)=1
    valid = _valid_vectors_at(s, {"a": 1, "b": 1, "c": 0})
    idx = {t: i for i, t in enumerate(s.targets)}
    for v in valid:
        assert bool((v >> idx["t_0"]) & 1) is True
        assert bool((v >> idx["t_1"]) & 1) is True


@needs_tools
def test_structural_solve_targeted_end_to_end(tmp_path):
    """structural_solve_targeted (find-and-copy per target, then diagnose
    and locally correct any cross-target combination error via
    _valid_vectors_at) must reach a genuinely CEC-verified result on a case
    where one target's value is read by another (y1 depends on t_0 too, not
    just its own target) -- a milder version of the real cross-target
    coupling `structural_solve`'s independent per-target matching can, in
    principle, get wrong (see marginal.py's documented decomposition gap;
    this particular fixture turns out mild enough that plain
    `structural_solve` already succeeds on it too -- the real, DELIBERATELY
    hard case this was built for is unit11/14/17, not vendored here, see
    `netx/eco/structural.py`'s docstrings for that investigation)."""
    f = """\
module top ( y0 , y1 , a , b , c );
input a , b , c ;
output y0 , y1 ;
wire t_0 ;
wire t_1 ;

xor ( y0 , t_0 , a );
xor ( y1 , t_1 , t_0 );

endmodule
"""
    g = """\
module top ( y0 , y1 , a , b , c );
input a , b , c ;
output y0 , y1 ;
wire m ;

and ( m , a , b );
xor ( y0 , m , a );
xor ( y1 , c , m );

endmodule
"""
    s = _write(tmp_path, f, g)
    targeted = structural_solve_targeted(s, abc_timeout=30.0, max_iters=50)
    assert targeted["ok"] and targeted["cec"] == "equiv"
