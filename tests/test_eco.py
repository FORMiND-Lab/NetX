"""Functional ECO flow: rectification + minimal patch + CEC, reusing the
NetX simulation and equivalence-checking kernel."""
import os
import subprocess

import pytest

from netx.eco import EcoSession

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
ECO = os.path.join(ROOT, "benchmarks", "eco")
have_abc = subprocess.run(["which", "yosys-abc"],
                          capture_output=True).returncode == 0


def _case(name):
    return EcoSession(os.path.join(ECO, name, "impl.v"),
                      os.path.join(ECO, name, "golden.v"))


def test_localize_and_rectify():
    s = _case("mux_and")
    assert s.diff_outputs() == ["f"]
    rec = s.rectify("f")
    assert rec["feasible"] and rec["n_on"] > 0 and rec["n_off"] > 0
    assert "w2" in s.candidate_nets("f")     # internal signal reusable


@pytest.mark.parametrize("case, max_support", [
    ("wire_reuse", 1),        # reuse one existing signal
    ("stuck_const", 0),       # tie output to a constant
    ("mux_and", 2),           # gate over two existing signals
    ("sop_add", 4),           # SOP over a small support
])
def test_patch_synthesis(case, max_support):
    s = _case(case)
    po = s.diff_outputs()[0]
    patch = s.synthesize(po)
    assert patch.feasible
    # resource cost = weight sum of the base signals (unit weights here)
    assert len(patch.support) <= max_support
    assert patch.resource_cost == len(patch.support)
    res = s.verify(patch)                     # must match golden on the stimulus
    assert res["sim_equiv"], res


@pytest.mark.skipif(not have_abc, reason="yosys-abc not available")
def test_patch_cec_equiv():
    for case in ("wire_reuse", "stuck_const", "mux_and", "sop_add"):
        s = _case(case)
        po = s.diff_outputs()[0]
        res = s.verify(s.synthesize(po))
        assert res["ok"] and res.get("cec") == "equiv", (case, res)


def test_boundary_mismatch_rejected():
    with pytest.raises(ValueError):
        EcoSession(os.path.join(ECO, "mux_and", "impl.v"),
                   os.path.join(ECO, "stuck_const", "golden.v"))
