"""Comprehensive unit and soundness tests for the 3-pillar unified combinational verifier."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import time

import pytest

from exp.rtl_cost import source_cost
from netx.api.session import Session
from netx.application.service import Investigation
from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Gate, Netlist
from netx.providers import rtl_artifact
from netx.verify.cache import VerifyStore, canonical_cone_digest
from netx.verify.kernel import adaptive_cec_prove, eps_prove_pair
from netx.verify.rtl_text import lower_text
from netx.verify.strategy import execute_strategy
from netx.verify.telemetry import collect_timeout_telemetry


# ---------------------------------------------------------------------------
# Pillar 1: Fast Lean Engineering, Verilog-2005 Dialect, Caching, L1 EPS, L2 SCA
# ---------------------------------------------------------------------------

def test_verilog2005_priority_port_cost_and_lowering(tmp_path):
    """IEEE 1364-2005 port names like `priority` must not crash cost or lowering."""
    orig = (
        "module top(priority, y);\n"
        "  input [3:0] priority;\n"
        "  output [3:0] y;\n"
        "  wire n0, n1;\n"
        "  not g0(n0, priority[0]);\n"
        "  and g1(n1, n0, priority[1]);\n"
        "  buf b0(y[0], priority[0]);\n"
        "  buf b1(y[1], n1);\n"
        "  buf b2(y[2], priority[2]);\n"
        "  buf b3(y[3], priority[3]);\n"
        "endmodule\n"
    )
    cand = (
        "module top(input [3:0] priority, output [3:0] y);\n"
        "  assign y[0] = priority[0];\n"
        "  assign y[1] = ~priority[0] & priority[1];\n"
        "  assign y[2] = priority[2];\n"
        "  assign y[3] = priority[3];\n"
        "endmodule\n"
    )
    assert source_cost(orig, top="top")["cost"] >= 2
    assert source_cost(cand, top="top")["cost"] >= 2

    p = tmp_path / "arb.v"
    p.write_text(orig)
    s = Session(str(p))
    res = rtl_artifact.check_artifact(s, cand, abc_timeout=10.0)
    assert res["status"] == "proved", res

    bad = cand.replace("~priority[0] & priority[1]", "priority[0] & priority[1]")
    ref = rtl_artifact.check_artifact(s, bad, abc_timeout=10.0)
    assert ref["status"] == "refuted", ref


def test_immutable_original_aig_cache_and_invalidation(tmp_path, monkeypatch):
    """Original lowering is cached by content SHA and invalidated if file changes."""
    cache_dir = tmp_path / "vcache"
    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(cache_dir))

    orig = (
        "module top(a, b, y);\n"
        "  input [3:0] a, b;\n"
        "  output [3:0] y;\n"
        "  xor g0(y[0], a[0], b[0]);\n"
        "  xor g1(y[1], a[1], b[1]);\n"
        "  xor g2(y[2], a[2], b[2]);\n"
        "  xor g3(y[3], a[3], b[3]);\n"
        "endmodule\n"
    )
    cand = "module top(input [3:0] a, b, output [3:0] y); assign y = a ^ b; endmodule\n"
    p = tmp_path / "orig.v"
    p.write_text(orig)
    s = Session(str(p))

    r1 = rtl_artifact.check_artifact(s, cand, abc_timeout=10.0, arithmetic_timeout=0.0)
    assert r1["status"] == "proved"
    cached_files = list((cache_dir / "orig_aig").glob("*.aig"))
    assert len(cached_files) == 1

    # Second call should NOT lower the original file again (only candidate)
    calls = []
    real_lower = rtl_artifact.lower_text

    def spy_lower(text, aig_path, *args, **kwargs):
        calls.append(Path(aig_path).name)
        return real_lower(text, aig_path, *args, **kwargs)

    monkeypatch.setattr(rtl_artifact, "lower_text", spy_lower)
    r2 = rtl_artifact.check_artifact(s, cand, abc_timeout=10.0, arithmetic_timeout=0.0)
    assert r2["status"] == "proved"
    assert "original.aig" not in calls
    assert "candidate.aig" in calls

    # Mutating original file invalidates cache and refutes old candidate!
    p.write_text(orig.replace("xor g0", "and g0"))
    s2 = Session(str(p))
    r3 = rtl_artifact.check_artifact(s2, cand, abc_timeout=10.0, arithmetic_timeout=0.0)
    assert r3["status"] == "refuted"
    assert "original.aig" in calls


def test_l1_eps_proves_complete_domain_and_refutes_mutant(tmp_path):
    """Small PI domain (<= 2^24) proves via L1 SIMD EPS and refutes 1-bit mutant."""
    src = (
        "module top(input [7:0] x, output [7:0] y);\n"
        "  wire [7:0] t = {x[2:0], x[7:3]} ^ (x & 8'h5a);\n"
        "  assign y = t + 8'd13;\n"
        "endmodule\n"
    )
    aig = tmp_path / "orig.aig"
    lower_text(src, aig, 10.0, "top")
    s = Session(str(aig))

    r = rtl_artifact.check_artifact(s, src, abc_timeout=10.0, arithmetic_timeout=0.0)
    assert r["status"] == "proved", r
    assert r["artifact_proof"]["kernel_method"] == "chunked-simd-exhaustive-aig-pair"
    assert r["artifact_proof"]["covered_patterns"] == 256

    mutant = src.replace("8'd13", "8'd14")
    bad = rtl_artifact.check_artifact(s, mutant, abc_timeout=10.0, arithmetic_timeout=0.0)
    assert bad["status"] == "refuted", bad


def test_l2_auto_poly_sca_proves_square_and_refutes_mutant(tmp_path):
    """L2 Auto-Poly SCA proves 16-bit squarer with no witnesses and rejects 1-bit bug."""
    cand = (
        "module top(input [15:0] a, output [31:0] y);\n"
        "  assign y = a * a;\n"
        "endmodule\n"
    )
    aig = tmp_path / "sq16.aig"
    lower_text(cand, aig, 15.0, "top")
    s = Session(str(aig))

    # 16 inputs -> 65536 patterns, so test auto_poly_sca_prove directly as well as check_artifact
    from netx.verify.kernel import auto_poly_sca_prove
    sca_res = auto_poly_sca_prove(s.base, cand, timeout=15.0)
    assert sca_res is not None and sca_res["status"] == "proved", sca_res

    bad_cand = cand.replace("a * a", "(a * a) ^ 32'd1")
    sca_bad = auto_poly_sca_prove(s.base, bad_cand, timeout=15.0)
    assert sca_bad is None or sca_bad["status"] != "proved"

    ref = rtl_artifact.check_artifact(s, bad_cand, abc_timeout=10.0)
    assert ref["status"] == "refuted"


# ---------------------------------------------------------------------------
# Pillar 2: Strategy Algebra (cuts, split, bridge) & White-Box Timeout Telemetry
# ---------------------------------------------------------------------------

def test_strategy_cuts_autolocate_chained_and_soundness(tmp_path):
    """cuts auto-locates internal wires, supports chaining, and never fakes proved on ASME."""
    orig_rtl = (
        "module top(input [7:0] a, b, c, output [15:0] y);\n"
        "  wire [7:0] sum_ab = a + b;\n"
        "  wire [7:0] xor_c = sum_ab ^ c;\n"
        "  assign y = {8'd0, xor_c} * {8'd0, sum_ab};\n"
        "endmodule\n"
    )
    aig = tmp_path / "chained.aig"
    lower_text(orig_rtl, aig, 10.0, "top")
    s = Session(str(aig))

    # 1. Valid chained cuts with auto-location (no original_nets given!)
    strat = {
        "cuts": [
            {"candidate_signal": "sum_ab", "spec": "a + b"},
            {"candidate_signal": "xor_c", "spec": "sum_ab ^ c"},
        ]
    }
    ok = rtl_artifact.check_artifact(s, orig_rtl, strategy=strat, abc_timeout=15.0)
    assert ok["status"] == "proved", ok
    assert ok["artifact_proof"]["method"] == "compositional-signal-cuts-assume-and-continue"
    dep = ok["artifact_proof"]["dependency_graph"]
    assert dep["proof_quality_qp"] == 1.0
    assert dep["unproved_cuts_asme"] == []

    # 2. Unused dead cut (Q3) is detected cleanly
    dead_rtl = orig_rtl.replace(
        "wire [7:0] xor_c = sum_ab ^ c;",
        "wire [7:0] xor_c = sum_ab ^ c;\n  wire [7:0] dead_w = a & b;",
    )
    strat_dead = {
        "cuts": [
            {"candidate_signal": "sum_ab", "spec": "a + b"},
            {"candidate_signal": "dead_w", "spec": "a & b"},
        ]
    }
    ok_dead = rtl_artifact.check_artifact(s, dead_rtl, strategy=strat_dead, abc_timeout=15.0)
    assert ok_dead["status"] == "proved", ok_dead
    assert "dead_w" in ok_dead["artifact_proof"]["dependency_graph"]["unused_cuts_q3"]

    # 3. Soundness (Brugger'26 ASME): unproved cut (wrong original_nets) MUST NEVER return proved!
    bad_strat = {
        "cuts": [
            {"candidate_signal": "sum_ab", "original_nets": [f"a[{i}]" for i in range(8)]},
        ]
    }
    unk = rtl_artifact.check_artifact(s, orig_rtl, strategy=bad_strat, abc_timeout=10.0)
    assert unk["status"] != "proved", unk
    dep_bad = unk["artifact_proof"]["dependency_graph"]
    assert "sum_ab" in dep_bad["unproved_cuts_asme"]
    assert dep_bad["proof_quality_qp"] < 1.0


def test_strategy_cuts_popcount_spec(tmp_path):
    """popcount(word) cut specification proves majority voter cleanly and refutes mutant."""
    voter_rtl = (
        "module top(input [11:0] A, output maj);\n"
        "  wire [3:0] pop = A[0]+A[1]+A[2]+A[3]+A[4]+A[5]+A[6]+A[7]+A[8]+A[9]+A[10]+A[11];\n"
        "  assign maj = (pop > 4'd6);\n"
        "endmodule\n"
    )
    aig = tmp_path / "voter12.aig"
    lower_text(voter_rtl, aig, 10.0, "top")
    s = Session(str(aig))

    strat = {"cuts": [{"candidate_signal": "pop", "spec": "popcount(A)"}]}
    ok = rtl_artifact.check_artifact(s, voter_rtl, strategy=strat, abc_timeout=15.0)
    assert ok["status"] == "proved", ok
    assert ok["artifact_proof"]["method"] == "compositional-signal-cuts-assume-and-continue"

    mutant = voter_rtl.replace("4'd6", "4'd7")
    ref = rtl_artifact.check_artifact(s, mutant, strategy=strat, abc_timeout=15.0)
    assert ref["status"] == "refuted", ref


def test_strategy_split_exhaustive_and_soundness(tmp_path):
    """Exhaustive control split proves muxed arithmetic and refutes 1-branch mutant."""
    orig_rtl = (
        "module top(input [1:0] sel, input [7:0] a, b, output [7:0] y);\n"
        "  assign y = (sel == 2'd0) ? (a + b) :\n"
        "             (sel == 2'd1) ? (a - b) :\n"
        "             (sel == 2'd2) ? (a ^ b) : (a & b);\n"
        "endmodule\n"
    )
    aig = tmp_path / "mux4.aig"
    lower_text(orig_rtl, aig, 10.0, "top")
    s = Session(str(aig))

    strat = {"split": {"controls": ["sel"]}}
    ok = rtl_artifact.check_artifact(s, orig_rtl, strategy=strat, abc_timeout=15.0)
    assert ok["status"] == "proved", ok
    assert ok["artifact_proof"]["method"] == "exhaustive-control-split"
    assert ok["artifact_proof"]["planned_cases"] == 4

    mutant = orig_rtl.replace("(a & b)", "(a | b)")
    ref = rtl_artifact.check_artifact(s, mutant, strategy=strat, abc_timeout=15.0)
    assert ref["status"] == "refuted", ref


def test_strategy_bridge_transitive_and_soundness(tmp_path):
    """Transitive bridge Orig == Bridge == Cand certifies equivalence and rejects bugs."""
    orig_rtl = (
        "module top(input [15:0] a, b, output [15:0] y);\n"
        "  assign y = (a + b) * (a - b);\n"
        "endmodule\n"
    )
    bridge_rtl = (
        "module top(input [15:0] a, b, output [15:0] y);\n"
        "  wire [15:0] p = a + b;\n"
        "  wire [15:0] q = a - b;\n"
        "  assign y = p * q;\n"
        "endmodule\n"
    )
    cand_rtl = (
        "module top(input [15:0] a, b, output [15:0] y);\n"
        "  assign y = (a * a) - (b * b);\n"
        "endmodule\n"
    )
    aig = tmp_path / "diffsq.aig"
    lower_text(orig_rtl, aig, 15.0, "top")
    s = Session(str(aig))

    strat = {"bridge": {"verilog": bridge_rtl}}
    ok = rtl_artifact.check_artifact(s, cand_rtl, strategy=strat, abc_timeout=20.0)
    assert ok["status"] == "proved", ok
    assert ok["artifact_proof"]["method"] == "transitive-rtl-bridge"

    # Mutant candidate fails even with valid bridge
    bad_cand = cand_rtl.replace("-", "+")
    ref = rtl_artifact.check_artifact(s, bad_cand, strategy=strat, abc_timeout=15.0)
    assert ref["status"] == "refuted", ref

    # Mutant bridge fails leg 1 and never certifies!
    bad_bridge = bridge_rtl.replace("a - b", "a ^ b")
    unk = rtl_artifact.check_artifact(s, cand_rtl, strategy={"bridge": {"verilog": bad_bridge}}, abc_timeout=15.0)
    assert unk["status"] != "proved", unk


def test_timeout_telemetry_structure(tmp_path):
    """collect_timeout_telemetry produces frontier, XOR density, lookahead, and recommendations."""
    rtl = (
        "module top(input [7:0] a, b, output [7:0] y);\n"
        "  wire [7:0] mid = a ^ b;\n"
        "  assign y = mid + a;\n"
        "endmodule\n"
    )
    a1 = tmp_path / "a.aig"
    a2 = tmp_path / "b.aig"
    nl1 = lower_text(rtl, a1, 10.0, "top")
    nl2 = lower_text(rtl, a2, 10.0, "top")

    tel = collect_timeout_telemetry(nl1, nl2, rtl, ["y"], timeout=2.5)
    assert tel["schema"] == "netx.timeout-telemetry.v1"
    assert "cone_profile" in tel and 0.0 <= tel["cone_profile"]["score_xor"] <= 1.0
    assert "cut_frontier" in tel and tel["cut_frontier"]["available"] is True
    assert "lookahead_probe" in tel
    assert "recommendations" in tel and len(tel["recommendations"]) >= 1
    assert tel["seconds"] < 4.0


# ---------------------------------------------------------------------------
# Pillar 3: CEX Regression Bank, Fault Localization, Incremental Cone Cache
# ---------------------------------------------------------------------------

def test_cex_bank_and_selector_fault_localization(tmp_path, monkeypatch):
    """Refuted candidate gets localized to exact buggy line and hits CEX bank on retry."""
    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "vcache"))
    orig_rtl = (
        "module top(input [7:0] a, b, c, output [7:0] y0, y1);\n"
        "  wire [7:0] t1 = a + b;\n"
        "  wire [7:0] t2 = b ^ c;\n"
        "  assign y0 = t1 ^ c;\n"
        "  assign y1 = t2 + a;\n"
        "endmodule\n"
    )
    # Bug injected on line 3 (t2 = b & c instead of b ^ c)
    buggy_rtl = (
        "module top(input [7:0] a, b, c, output [7:0] y0, y1);\n"
        "  wire [7:0] t1 = a + b;\n"
        "  wire [7:0] t2 = b & c;\n"
        "  assign y0 = t1 ^ c;\n"
        "  assign y1 = t2 + a;\n"
        "endmodule\n"
    )
    aig = tmp_path / "loc.aig"
    lower_text(orig_rtl, aig, 10.0, "top")
    s = Session(str(aig))

    r1 = rtl_artifact.check_artifact(s, buggy_rtl, abc_timeout=10.0, arithmetic_timeout=0.0)
    assert r1["status"] == "refuted", r1
    fl = r1.get("fault_localization")
    assert fl is not None and fl["available"] is True, fl
    assert fl["single_bit_sensitivity"]["sensitive_bits"] >= 1
    assert "minimal_cex_cube" not in fl
    suspect_lines = [item["line"] for item in fl["suspect_lines"]]
    assert 3 in suspect_lines or 5 in suspect_lines, fl

    # Second call replays cached CEX bank immediately!
    r2 = rtl_artifact.check_artifact(s, buggy_rtl, abc_timeout=10.0, arithmetic_timeout=0.0)
    assert r2["status"] == "refuted"
    assert r2["artifact_proof"]["method"] == "cex-bank-replay"


def test_incremental_cone_hash_cache_reuses_and_stays_sound(tmp_path, monkeypatch):
    """Multi-output edits reuse cached proved cones for untouched outputs and never mask bugs."""
    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "vcache"))
    orig_rtl = (
        "module top(input [31:0] a, b, output [31:0] y0, y1, y2, y3);\n"
        "  assign y0 = a + b;\n"
        "  assign y1 = a - b;\n"
        "  assign y2 = a ^ b;\n"
        "  assign y3 = (a & b) | (~a & ~b);\n"
        "endmodule\n"
    )
    aig = tmp_path / "inc.aig"
    lower_text(orig_rtl, aig, 10.0, "top")
    s = Session(str(aig))

    # First proof populates per-output canonical cone hashes in VerifyStore
    r1 = rtl_artifact.check_artifact(s, orig_rtl, abc_timeout=15.0, arithmetic_timeout=0.0)
    assert r1["status"] == "proved", r1

    # Rewrite y3 structurally (`~(a ^ b)`) while leaving y0, y1, y2 identical
    cand2 = orig_rtl.replace("(a & b) | (~a & ~b)", "~(a ^ b)")
    r2 = rtl_artifact.check_artifact(s, cand2, abc_timeout=15.0, arithmetic_timeout=0.0)
    assert r2["status"] == "proved", r2
    assert r2["artifact_proof"]["cache_hits"] >= 3

    # Soundness: corrupting y0 MUST NOT reuse cache and MUST refute!
    bad = cand2.replace("a + b", "a + b + 32'd1")
    r3 = rtl_artifact.check_artifact(s, bad, abc_timeout=15.0, arithmetic_timeout=0.0)
    assert r3["status"] == "refuted", r3


def test_export_artifact_and_hybrid_grader_roundtrip_with_strategy(tmp_path):
    """export_artifact persists strategy in witnesses.json and hybrid grader independently certifies."""
    from benchmarks.agent_only import grade

    voter_rtl = (
        "module top(input [11:0] A, output maj);\n"
        "  wire [3:0] pop = A[0]+A[1]+A[2]+A[3]+A[4]+A[5]+A[6]+A[7]+A[8]+A[9]+A[10]+A[11];\n"
        "  assign maj = (pop > 4'd6);\n"
        "endmodule\n"
    )
    # Build primitive gate-level original so case/top_primitive.v works cleanly
    case = tmp_path / "case"
    case.mkdir()
    aig = tmp_path / "voter12.aig"
    lower_text(voter_rtl, aig, 10.0, "top")
    from netx.circuit.structural_view import aiger_structural_view
    prim_text, _ = aiger_structural_view(aig, timeout=30.0)
    (case / "top_primitive.v").write_text(prim_text)

    app = Investigation(tmp_path / "db")
    sid = app.open({"path": str(case / "top_primitive.v")})["session_id"]
    strat = {"cuts": [{"candidate_signal": "pop", "spec": "popcount(A)"}]}
    chk = app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {"verilog": voter_rtl, "strategy": strat, "abc_timeout": 15.0},
        "timeout": 30.0,
    })
    assert chk["status"] == "proved", chk
    sha = hashlib.sha256(voter_rtl.encode()).hexdigest()

    anonymous = tmp_path / "anonymous"
    work = anonymous / "work"
    work.mkdir(parents=True)
    app.export_artifact(sid, chk["evidence_id"], sha, work)
    hints = json.loads((work / "witnesses.json").read_text())
    assert hints["artifact_sha256"] == sha
    assert hints["strategy"] == strat

    out = tmp_path / "grade"
    out.mkdir()
    graded = grade("epfl", case, anonymous, out, timeout=30.0, mode="hybrid")
    assert graded["status"] == "proved", graded
    assert graded["witnesses"]["strategy_kind"] == "cuts"


def test_cuts_retain_non_pi_bits_when_word_contains_pi_or_const_bits(tmp_path):
    """Proved cuts whose LSB aliases a PI (e.g. a*a bit 0 == a[0], bit 1 == 0) still cut upper bits."""
    rtl = (
        "module top(input [31:0] a, b, output [63:0] y);\n"
        "  wire [63:0] sq_a = a * a;\n"
        "  wire [63:0] sq_b = b * b;\n"
        "  wire [63:0] sum = sq_a + sq_b;\n"
        "  assign y = sum ^ {sum[31:0], sum[63:32]};\n"
        "endmodule\n"
    )
    aig = tmp_path / "sqsum.aig"
    lower_text(rtl, aig, 15.0, "top")
    nl = parse_aiger(str(aig))
    res = execute_strategy(
        nl, nl, rtl, aig, aig,
        {"cuts": [
            {"candidate_signal": "sq_a", "inputs": ["a"], "spec": "a*a"},
            {"candidate_signal": "sq_b", "inputs": ["b"], "spec": "b*b"},
            {"candidate_signal": "sum"},
        ]},
        timeout=30.0,
    )
    assert res["status"] == "proved", res
    by_name = {c["name"]: c for c in res["cuts"]}
    assert by_name["sq_a"]["active_cut_bits"] >= 60
    assert by_name["sq_b"]["active_cut_bits"] >= 60
    assert set(by_name["sum"]["upstream_cuts"]) == {"sq_a", "sq_b"}


def test_single_output_adaptive_cec_tries_whole_aig_path(tmp_path):
    """Single-output designs must execute whole-AIG CEC (and &dc2 fallback) instead of skipping it."""
    rtl = (
        "module top(input [31:0] a, b, output [31:0] y);\n"
        "  assign y = (a + b) ^ (a - b);\n"
        "endmodule\n"
    )
    a1, a2 = tmp_path / "o.aig", tmp_path / "c.aig"
    lower_text(rtl, a1, 10.0, "top")
    lower_text(rtl, a2, 10.0, "top")
    nl1, nl2 = parse_aiger(str(a1)), parse_aiger(str(a2))
    res = adaptive_cec_prove(nl1, nl2, a1, a2, timeout=10.0)
    assert res["status"] == "proved"
    assert res["method"] == "direct-whole-aig-cec"


def test_polynomial_rtl_handles_verilog2005_priority_port():
    """_lower_polynomial_module falls back cleanly to IEEE 1364-2005 for SV-keyword port names."""
    from netx.verify.polynomial_rtl import _lower_polynomial_module

    rtl = (
        "module top(input [3:0] priority, input [3:0] req, output [3:0] g);\n"
        "  assign g = priority & req;\n"
        "endmodule\n"
    )
    mod = _lower_polynomial_module(rtl, timeout=10.0)
    assert "priority" in mod["ports"]


def test_export_artifact_on_check_rewrite_emits_transitive_bridge_and_grades(tmp_path):
    """export_artifact on a check_rewrite record attaches untrusted strategy.bridge for independent grading."""
    from benchmarks.agent_only import grade
    from netx.circuit.structural_view import aiger_structural_view

    orig_rtl = (
        "module top(input [7:0] a, b, output [7:0] y);\n"
        "  assign y = (a & b) | (a & ~b) ^ b;\n"
        "endmodule\n"
    )
    v1_rtl = (
        "module top(input [7:0] a, b, output [7:0] y);\n"
        "  assign y = a | (a ^ b);\n"
        "endmodule\n"
    )
    v2_rtl = (
        "module top(input [7:0] a, b, output [7:0] y);\n"
        "  assign y = a | b;\n"
        "endmodule\n"
    )
    case = tmp_path / "case"
    case.mkdir()
    aig = tmp_path / "orig.aig"
    lower_text(orig_rtl, aig, 10.0, "top")
    prim_text, _ = aiger_structural_view(aig, timeout=20.0)
    (case / "top_primitive.v").write_text(prim_text)

    app = Investigation(tmp_path / "db")
    sid = app.open({"path": str(case / "top_primitive.v")})["session_id"]
    c1 = app.call({
        "session_id": sid, "operation": "check_artifact",
        "arguments": {"verilog": v1_rtl, "abc_timeout": 10.0}, "timeout": 20.0,
    })
    assert c1["status"] == "proved", c1
    sha1 = hashlib.sha256(v1_rtl.encode()).hexdigest()
    c2 = app.call({
        "session_id": sid, "operation": "check_rewrite",
        "arguments": {"verilog": v2_rtl, "evidence_id": c1["evidence_id"], "artifact_sha256": sha1, "abc_timeout": 10.0},
        "timeout": 20.0,
    })
    assert c2["status"] == "proved", c2
    sha2 = hashlib.sha256(v2_rtl.encode()).hexdigest()

    anonymous = tmp_path / "anonymous"
    work = anonymous / "work"
    work.mkdir(parents=True)
    app.export_artifact(sid, c2["evidence_id"], sha2, work)
    hints = json.loads((work / "witnesses.json").read_text())
    assert hints["artifact_sha256"] == sha2
    assert hints["strategy"]["bridge"]["verilog"] == v1_rtl

    out = tmp_path / "grade"
    out.mkdir()
    graded = grade("epfl", case, anonymous, out, timeout=20.0, mode="hybrid")
    assert graded["status"] == "proved", graded
    assert graded["witnesses"]["strategy_kind"] == "bridge"


def test_const_shr_bmux_exact_semantics_and_shiftx_xz_rejection(tmp_path):
    """Constant-$shr-to-$bmux preserves exact zero-extension and never masks out-of-bounds $shiftx X/Z."""
    # 1. Exact zero-extension when B >= A_WIDTH (A is 5-bit constant, B is 3-bit index 0..7)
    rtl_shr = (
        "module top(input [2:0] idx, output y);\n"
        "  assign y = (5'b10110 >> idx);\n"
        "endmodule\n"
    )
    aig = tmp_path / "shr.aig"
    nl = lower_text(rtl_shr, aig, 10.0, "top")
    from netx.circuit.sim import pack_word_values, simulate
    vals = list(range(8))
    v = simulate(nl, pack_word_values(nl.in_words[0], vals, 1), 1)
    bits = [(int(v[nl.out_words[0].bits[0]][0]) >> i) & 1 for i in range(8)]
    expected = [(0b10110 >> i) & 1 for i in range(8)]
    assert bits == expected, (bits, expected)

    # 2. Out-of-bounds indexed part-select ($shiftx) MUST still be rejected as four-state X/Z!
    rtl_oob = (
        "module top(input [2:0] idx, output [3:0] y);\n"
        "  localparam [15:0] TBL = 16'hCAFE;\n"
        "  assign y = TBL[idx * 4 +: 4];\n"
        "endmodule\n"
    )
    with pytest.raises(ValueError, match="four-state|contains 'x' or 'z'"):
        lower_text(rtl_oob, tmp_path / "oob.aig", 10.0, "top")


def test_strategy_cuts_plus_split_composition(tmp_path):
    """strategy allows composing cuts + split soundly (proves cuts, then splits residual)."""
    rtl = (
        "module top(input [1:0] sel, input [7:0] a, b, output [7:0] y);\n"
        "  wire [7:0] prod = a * b;\n"
        "  assign y = (sel == 2'd0) ? {prod[3:0], prod[7:4]} :\n"
        "             (sel == 2'd1) ? (prod ^ 8'h55) :\n"
        "             (sel == 2'd2) ? (prod ^ {prod[6:0], prod[7]}) : (~prod);\n"
        "endmodule\n"
    )
    aig = tmp_path / "cs.aig"
    nl = lower_text(rtl, aig, 10.0, "top")
    res = execute_strategy(
        nl, nl, rtl, aig, aig,
        {"cuts": [{"candidate_signal": "prod"}], "split": {"controls": ["sel"], "max_cases": 4}},
        timeout=20.0,
    )
    assert res["status"] == "proved", res
    assert res["residual_check"]["method"] == "exhaustive-control-split"

    # Soundness: corrupted residual branch must NOT prove!
    bad_rtl = rtl.replace("~prod", "prod")
    bad_aig = tmp_path / "cs_bad.aig"
    bad_nl = lower_text(bad_rtl, bad_aig, 10.0, "top")
    res_bad = execute_strategy(
        nl, bad_nl, bad_rtl, aig, bad_aig,
        {"cuts": [{"candidate_signal": "prod"}], "split": {"controls": ["sel"], "max_cases": 4}},
        timeout=20.0,
    )
    assert res_bad["status"] != "proved", res_bad


def test_reverse_delta_bridge_chain_soundness_and_grading(tmp_path):
    """Multi-step check_rewrite chains export lossless reverse-delta bridges and grade independently."""
    from benchmarks.agent_only import grade
    from netx.circuit.structural_view import aiger_structural_view
    from netx.verify.strategy import encode_reverse_delta_chain, decode_reverse_delta_chain

    v0 = "module top(input [7:0] a, b, output [7:0] y); wire [7:0] t = (a & b) | (a & ~b); assign y = t ^ (~a & b); endmodule\n"
    v1 = "module top(input [7:0] a, b, output [7:0] y); wire [7:0] t = a; assign y = t ^ (~a & b); endmodule\n"
    v2 = "module top(input [7:0] a, b, output [7:0] y); assign y = a | (a ^ b); endmodule\n"
    v3 = "module top(input [7:0] a, b, output [7:0] y); assign y = (a | b) & 8'hFF; endmodule\n"
    v4 = "module top(input [7:0] a, b, output [7:0] y); assign y = a | b; endmodule\n"

    # Lossless encode/decode round-trip
    enc = encode_reverse_delta_chain([v0, v1, v2, v3], v4)
    assert enc["steps"] == 4
    assert decode_reverse_delta_chain(enc["reverse_deltas_b64"], v4) == [v0, v1, v2, v3]

    # Independent hybrid grading across 5-leg chain (v0 -> v1 -> v2 -> v3 -> v4)
    case = tmp_path / "case"
    case.mkdir()
    aig = tmp_path / "orig.aig"
    lower_text(v0, aig, 10.0, "top")
    prim_text, _ = aiger_structural_view(aig, timeout=20.0)
    (case / "top_primitive.v").write_text(prim_text)

    anonymous = tmp_path / "anonymous"
    work = anonymous / "work"
    work.mkdir(parents=True)
    (work / "candidate.v").write_text(v4)
    sha4 = hashlib.sha256(v4.encode()).hexdigest()
    (work / "witnesses.json").write_text(json.dumps({
        "artifact_sha256": sha4, "outputs": {}, "strategy": {"bridge": enc},
    }))
    out = tmp_path / "grade"
    out.mkdir()
    graded = grade("epfl", case, anonymous, out, timeout=20.0, mode="hybrid")
    assert graded["status"] == "proved", graded
    assert graded["proof"]["method"] == "transitive-rtl-bridge-chain"
    assert graded["proof"]["legs_proved"] == 5

    # Soundness: corrupting final candidate breaks the final leg and MUST NOT prove!
    bad_v4 = "module top(input [7:0] a, b, output [7:0] y); assign y = a & b; endmodule\n"
    enc_bad = encode_reverse_delta_chain([v0, v1, v2, v3], bad_v4)
    (work / "candidate.v").write_text(bad_v4)
    (work / "witnesses.json").write_text(json.dumps({
        "artifact_sha256": hashlib.sha256(bad_v4.encode()).hexdigest(),
        "outputs": {}, "strategy": {"bridge": enc_bad},
    }))
    out_bad = tmp_path / "grade_bad"
    out_bad.mkdir()
    graded_bad = grade("epfl", case, anonymous, out_bad, timeout=20.0, mode="hybrid")
    assert graded_bad["status"] == "refuted", graded_bad


def test_parse_cex_prefers_untruncated_hex_input_line():
    """ABC truncates `Input pattern:` on wide (>100 PI) miters; `_parse_cex` must prefer `INPUT:` hex."""
    from netx.circuit.netlist import Word
    from netx.verify.cec import _parse_cex

    w_cut = Word("__cut_merged", list(range(128)), True)
    w_a = Word("a", list(range(128, 160)), True)
    full_hex = "DEADBEEF0123456789ABCDEF01234567"
    text = (
        "Networks are NOT EQUIVALENT.  Time = 0.50 sec\n"
        f"INPUT: __cut_merged = 128'h{full_hex}, a = 32'h019BC37C.  OUTPUT: y = 8'hFF\n"
        "Input pattern: __cut_merged[0]=1 __cut_merged[1]=1\n"
    )
    cex = _parse_cex(text, [w_a, w_cut])
    assert cex is not None
    assert cex["a"] == 0x019BC37C
    assert cex["__cut_merged"] == int(full_hex, 16)


def test_signed_uf_and_filter_support_bounded():
    """SignedUF merges overlapping signed cut classes; _filter_support_bounded drops Pareto-dominated ghosts."""
    from netx.circuit.netlist import Netlist, Word
    from netx.verify.strategy import _SignedUF, _filter_support_bounded, _merge_cut_groups

    # 1. SignedUF merges overlapping multi-copy cuts across stages with consistent polarities
    uf = _SignedUF()
    assert uf.union(("c", 10), ("o", 100), 0)
    assert uf.union(("c", 10), ("o", 101), 1)
    assert uf.union(("c", 20), ("o", 101), 0)  # implies c20 == ~c10
    assert uf.union(("c", 20), ("o", 100), 1)  # consistent!
    assert not uf.union(("c", 20), ("o", 100), 0)  # inconsistent polarity MUST fail!

    o_grps, c_grps = _merge_cut_groups(
        ["u1", "u2"],
        {"u1": [[(100, False), (101, True)]], "u2": [[(101, False)]]},
        {"u1": [10], "u2": [20]},
    )
    assert len(o_grps) == 1 and len(o_grps[0][1]) == 1  # collapsed into 1 shared cut PI!
    assert len(o_grps[0][1][0]) == 2 and len(c_grps[0][1][0]) == 2

    # 2. _filter_support_bounded keeps same-stage minimal-support duplicates, drops wider-support ghost
    nl = Netlist("t")
    p0, p1, p2 = nl.new_net("p0"), nl.new_net("p1"), nl.new_net("p2")
    nl.pis = [p0, p1, p2]
    nl.in_words = [Word("x", [p0, p1, p2], True)]
    dup1 = nl.new_net("d1"); nl.add_gate("and", dup1, (p0, p1))
    dup2 = nl.new_net("d2"); nl.add_gate("and", dup2, (p0, p1))
    # Ghost node with strictly wider support {p0, p1, p2} (not even in dup1's fanout!)
    t1 = nl.new_net("t1"); nl.add_gate("and", t1, (p0, p2))
    t2 = nl.new_net("t2"); nl.add_gate("not", t2, (p2,))
    t3 = nl.new_net("t3"); nl.add_gate("and", t3, (p0, t2))
    t4 = nl.new_net("t4"); nl.add_gate("or", t4, (t1, t3))
    ghost = nl.new_net("gh"); nl.add_gate("and", ghost, (t4, p1))
    drv = nl.driver_map()
    lvls = {p0: 0, p1: 0, p2: 0, dup1: 1, dup2: 1, t1: 1, t2: 1, t3: 2, t4: 3, ghost: 4}
    kept = _filter_support_bounded([(dup1, False), (dup2, False), (ghost, False)], nl, drv, lvls)
    kept_ids = {n for n, _ in kept}
    assert dup1 in kept_ids and dup2 in kept_ids
    assert ghost not in kept_ids


def test_auto_word_frontier_cec_staged_dag_and_soundness(tmp_path):
    """auto_word_frontier_cec proves a staged multi-word DAG with zero hints and rejects 1-bit bugs."""
    from netx.verify.strategy import auto_word_frontier_cec

    # 3-stage 8-bit arithmetic DAG where orig and cand have completely different gate structures
    # (and orig duplicates intermediate subexpressions!)
    orig_rtl = (
        "module top(input [7:0] a, input [7:0] b, output [7:0] y);\n"
        "  wire [7:0] s0_a = (a ^ b) + (a & 8'h5A);\n"
        "  wire [7:0] s0_b = (b ^ a) + (8'h5A & a);\n"
        "  wire [7:0] s1 = (s0_a * 8'd3) ^ {s0_b[6:0], s0_b[7]};\n"
        "  wire [7:0] s2 = (s1 + (s0_a << 1)) ^ (b + 8'h33);\n"
        "  assign y = (s2 ^ (s1 << 1)) + s0_b;\n"
        "endmodule\n"
    )
    cand_rtl = (
        "module top(input [7:0] a, input [7:0] b, output [7:0] y);\n"
        "  wire [7:0] stage0 = (a ^ b) + (a & 8'h5A);\n"
        "  wire [7:0] stage1 = ((stage0 << 1) + stage0) ^ {stage0[6:0], stage0[7]};\n"
        "  wire [7:0] stage2 = (stage1 + (stage0 << 1)) ^ (b + 8'h33);\n"
        "  assign y = (stage2 ^ (stage1 << 1)) + stage0;\n"
        "endmodule\n"
    )
    orig_nl = lower_text(orig_rtl, tmp_path / "wf_orig.aig", 15.0, "top")
    res = auto_word_frontier_cec(orig_nl, cand_rtl, 30.0)
    assert res["status"] == "proved", res
    assert res["method"] == "auto-word-frontier-cec"
    assert res["proved_cuts"] >= 2

    # Soundness: 1-bit bug in final stage MUST NEVER return proved!
    bad_rtl = cand_rtl.replace("+ stage0;", "+ stage0 ^ 8'h80;")
    res_bad = auto_word_frontier_cec(orig_nl, bad_rtl, 20.0)
    assert res_bad["status"] != "proved", res_bad


def test_assume_guarantee_cut_invariants_and_soundness(tmp_path):
    """Assume-Guarantee cuts prove state-recurrence circuits where free cuts fail, and reject false invariants."""
    from netx.verify.telemetry import _yosys_mod_to_netlist, elaborate_word_frontier_gates

    orig_v = (
        "module top(input [7:0] x, output [3:0] q_out, output [4:0] r_out);\n"
        "  wire [2:0] t1 = {1'b0, x[7:6]} - 3'b001;\n"
        "  wire [0:0] q1 = ~t1[2];\n"
        "  wire [1:0] r1 = t1[2] ? x[7:6] : t1[1:0];\n"
        "  wire [3:0] t2 = {r1, x[5:4]} - {q1, 2'b01};\n"
        "  wire [1:0] q2 = {q1, ~t2[3]};\n"
        "  wire [2:0] r2 = t2[3] ? {r1, x[5:4]} : t2[2:0];\n"
        "  wire [4:0] t3_base = {r2, x[3:2]} - {q2, 2'b01};\n"
        "  wire [4:0] t3 = (r2 > {q2, 1'b0}) ? 5'd0 : t3_base;\n"
        "  wire [2:0] q3 = {q2, ~t3[4]};\n"
        "  wire [3:0] r3 = t3[4] ? {r2, x[3:2]} : t3[3:0];\n"
        "  wire [5:0] t4 = {r3, x[1:0]} - {q3, 2'b01};\n"
        "  assign q_out = {q3, ~t4[5]};\n"
        "  assign r_out = t4[5] ? {r3, x[1:0]} : t4[4:0];\n"
        "endmodule\n"
    )
    cand_v = orig_v.replace("wire [4:0] t3 = (r2 > {q2, 1'b0}) ? 5'd0 : t3_base;", "wire [4:0] t3 = t3_base;")
    orig_mod = elaborate_word_frontier_gates(orig_v, 15.0, keep_wires=["q2", "r2"])
    assert orig_mod is not None
    orig_nl, onw = _yosys_mod_to_netlist(orig_mod)
    cand_nl = lower_text(cand_v, tmp_path / "ag_c.aig", 15.0)
    o_q2 = [orig_nl.net_names[b] for b in onw["q2"]["bits"]]
    o_r2 = [orig_nl.net_names[b] for b in onw["r2"]["bits"]]

    # 1. Free cuts WITHOUT invariant fail due to unreachable r2 > 2*q2 counterexample
    s_free = {"cuts": [
        {"name": "q2", "candidate_signal": "q2", "original_nets": o_q2, "inputs": []},
        {"name": "r2", "candidate_signal": "r2", "original_nets": o_r2, "inputs": []},
    ]}
    r_free = execute_strategy(orig_nl, cand_nl, cand_v, None, tmp_path / "ag_c.aig", s_free, 15.0)
    assert r_free["status"] == "unknown"
    assert r_free["residual_check"]["status"] == "refuted"

    # 2. Valid Assume-Guarantee invariant `r2 <= {q2, 1'b0}` proves both cut invariant and residual!
    s_ag = {"cuts": [
        {"name": "q2", "candidate_signal": "q2", "original_nets": o_q2, "inputs": []},
        {"name": "r2", "candidate_signal": "r2", "original_nets": o_r2, "inputs": [], "invariant": "r2 <= {q2, 1'b0}"},
    ]}
    r_ag = execute_strategy(orig_nl, cand_nl, cand_v, None, tmp_path / "ag_c.aig", s_ag, 15.0)
    assert r_ag["status"] == "proved", r_ag
    assert r_ag["cuts"][1]["invariant_status"] == "proved"

    # 3. Soundness: FALSE invariant MUST be rejected (never proved!)
    s_false = {"cuts": [
        {"name": "q2", "candidate_signal": "q2", "original_nets": o_q2, "inputs": []},
        {"name": "r2", "candidate_signal": "r2", "original_nets": o_r2, "inputs": [], "invariant": "r2 < q2"},
    ]}
    r_false = execute_strategy(orig_nl, cand_nl, cand_v, None, tmp_path / "ag_c.aig", s_false, 15.0)
    assert r_false["status"] != "proved", r_false
    assert r_false["cuts"][1]["invariant_status"] == "refuted"

    # 4. Soundness: buggy downstream logic under valid invariant MUST be rejected!
    bug_v = cand_v.replace("assign q_out = {q3, ~t4[5]};", "assign q_out = {q3, ~t4[5]} ^ 4'b0001;")
    bug_nl = lower_text(bug_v, tmp_path / "ag_b.aig", 15.0)
    r_bug = execute_strategy(orig_nl, bug_nl, bug_v, None, tmp_path / "ag_b.aig", s_ag, 15.0)
    assert r_bug["status"] != "proved", r_bug


def test_batched_single_process_split_and_cex_lifting(tmp_path):
    """Multi-case split batches cofactors into few ABC invocations and lifts leaf CEXs accurately."""
    orig_v = (
        "module top(input [5:0] sel, input [19:0] x, output [19:0] y);\n"
        "  assign y = sel[5] ? ((x * ({14'b0, sel} | 20'd1)) ^ {sel, 14'h1555}) : (x + {sel, sel, sel, 2'b01});\n"
        "endmodule\n"
    )
    cand_v = (
        "module top(input [5:0] sel, input [19:0] x, output [19:0] y);\n"
        "  wire [19:0] m = sel[5] ? ({14'b0, sel} | 20'd1) : 20'd1;\n"
        "  wire [19:0] p = x * m;\n"
        "  assign y = sel[5] ? (p ^ {sel, 14'h1555}) : (p + {sel, sel, sel, 2'b01});\n"
        "endmodule\n"
    )
    o_nl = lower_text(orig_v, tmp_path / "sp_o.aig", 15.0)
    c_nl = lower_text(cand_v, tmp_path / "sp_c.aig", 15.0)
    res = execute_strategy(
        o_nl, c_nl, cand_v, tmp_path / "sp_o.aig", tmp_path / "sp_c.aig",
        {"split": {"controls": ["sel"], "max_cases": 64}}, 25.0,
    )
    assert res["status"] == "proved", res
    assert res["proved_cases"] == 64
    assert 1 <= res.get("abc_batches_run", 0) <= 4
    assert res.get("batched_proved_cases", 0) > 0

    # Inject a bug on exactly one cofactor leaf (sel == 6'd37)
    bug_v = cand_v.replace(
        "assign y = sel[5] ? (p ^ {sel, 14'h1555}) : (p + {sel, sel, sel, 2'b01});",
        "assign y = (sel == 6'd37 && x == 20'hABCDE) ? 20'd0 : (sel[5] ? (p ^ {sel, 14'h1555}) : (p + {sel, sel, sel, 2'b01}));",
    )
    b_nl = lower_text(bug_v, tmp_path / "sp_b.aig", 15.0)
    res_bug = execute_strategy(
        o_nl, b_nl, bug_v, tmp_path / "sp_o.aig", tmp_path / "sp_b.aig",
        {"split": {"controls": ["sel"], "max_cases": 64}}, 25.0,
    )
    assert res_bug["status"] == "refuted", res_bug
    assert res_bug["counterexample"]["sel"] == 37
    assert res_bug["counterexample"]["x"] == 0xABCDE


def test_native_simd_eps_exactness_and_cex(tmp_path):
    """Compacted C++ NativeCircuit EPS proves equivalent <=16-bit designs and catches 1-pattern bugs."""
    from netx.verify.kernel import eps_prove_pair

    orig_v = "module top(input [7:0] a, b, output [7:0] y); assign y = (a * b) ^ (a + b); endmodule\n"
    cand_v = "module top(input [7:0] a, b, output [7:0] y); wire [7:0] p = b * a; assign y = p ^ (b + a); endmodule\n"
    bug_v = "module top(input [7:0] a, b, output [7:0] y); assign y = (a == 8'hA5 && b == 8'h5A) ? 8'h00 : ((a * b) ^ (a + b)); endmodule\n"
    o_nl = lower_text(orig_v, tmp_path / "e_o.aig", 10.0)
    c_nl = lower_text(cand_v, tmp_path / "e_c.aig", 10.0)
    b_nl = lower_text(bug_v, tmp_path / "e_b.aig", 10.0)

    r_ok = eps_prove_pair(o_nl, c_nl, 10.0, max_bits=16)
    assert r_ok["status"] == "proved" and r_ok["covered_patterns"] == 65536
    r_bug = eps_prove_pair(o_nl, b_nl, 10.0, max_bits=16)
    assert r_bug["status"] == "refuted"
    assert r_bug["counterexample"] == {"a": 0xA5, "b": 0x5A}
    assert r_bug["failing_outputs"] == ["y"]


def test_effective_verify_workers_controls(monkeypatch):
    """effective_verify_workers honors NETX_VERIFY_WORKERS and NETX_ARISCA_MODE=single."""
    from netx.verify.kernel import effective_verify_workers

    monkeypatch.delenv("NETX_VERIFY_WORKERS", raising=False)
    monkeypatch.setenv("NETX_ARISCA_MODE", "single")
    assert effective_verify_workers(4) == 1

    monkeypatch.setenv("NETX_VERIFY_WORKERS", "3")
    assert effective_verify_workers(4) == 3
    assert effective_verify_workers(2) == 2

    monkeypatch.setenv("NETX_VERIFY_WORKERS", "1")
    monkeypatch.setenv("NETX_ARISCA_MODE", "portfolio")
    assert effective_verify_workers(4) == 1


def test_persistent_orig_telemetry_cache_and_large_cone_influence(tmp_path, monkeypatch):
    """Original simulation & depth telemetry persists across calls; large-cone influence probe works."""
    from netx.verify.cache import load_cached_orig_telemetry
    from netx.verify.telemetry import _ORIG_TEL_MEM_CACHE, _large_cone_influence_probe, collect_timeout_telemetry

    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "tcache"))
    orig_v = (
        "module top(input [15:0] a, b, output [15:0] y);\n"
        "  wire [15:0] m = (a ^ b) + (a & 16'h5A5A);\n"
        "  assign y = (m * 16'd7) ^ (b << 1);\n"
        "endmodule\n"
    )
    o_nl = lower_text(orig_v, tmp_path / "t_o.aig", 10.0)
    c_nl = lower_text(orig_v, tmp_path / "t_c.aig", 10.0)
    _ORIG_TEL_MEM_CACHE.clear()
    tel = collect_timeout_telemetry(o_nl, c_nl, orig_v, ["y"], 3.0, orig_source_sha="tel_test_sha_1")
    assert tel["cut_frontier"]["available"] is True
    assert load_cached_orig_telemetry("tel_test_sha_1", 192, 31415, None) is not None

    # Exercise large-cone Boolean influence fallback directly
    _, o_cone = o_nl.fanin_cone([o_nl.out_words[0].bits[15]])
    inf = _large_cone_influence_probe(o_nl, o_nl.out_words[0], 15, o_cone, len(o_cone), 1.5)
    assert inf["available"] is True
    assert inf["probe_mode"] == "large-cone-boolean-influence"
    assert len(inf["top_lookahead_splitters"]) >= 1


def test_rtl_text_dead_internal_wire_allowed_and_real_x_rejected(tmp_path):
    """P0 regression: >200KB design with legal 2-state dead wires passes; genuine 1'bx/1'bz still rejected with stage+signal."""
    # 48-stage 96-bit generate loop -> triggers design.json > 200KB branch (`opt_expr; opt_clean -purge`)
    # with an unused final remainder wire `r[48]` whose dead gates opt_clean removes.
    valid_dead_rtl = (
        "module top(input [95:0] a, b, output [47:0] y);\n"
        "  wire [95:0] rad = a + b;\n"
        "  wire [97:0] r [0:48];\n"
        "  wire [47:0] q [0:48];\n"
        "  assign r[0] = 98'd0;\n"
        "  assign q[0] = 48'd0;\n"
        "  genvar i;\n"
        "  generate for (i = 0; i < 48; i = i + 1) begin: st\n"
        "    wire [97:0] t = {r[i][95:0], rad[95-2*i], rad[94-2*i]};\n"
        "    wire [49:0] d = {q[i], 2'b01};\n"
        "    wire ok = t >= {48'd0, d};\n"
        "    wire [97:0] tnext = ok ? (t - {48'd0, d}) : t;\n"
        "    assign r[i+1] = tnext;\n"
        "    assign q[i+1] = {q[i][46:0], ok};\n"
        "  end endgenerate\n"
        "  assign y = q[48];\n"
        "endmodule\n"
    )
    nl = lower_text(valid_dead_rtl, tmp_path / "dead_ok.aig", 30.0, "top")
    assert len(nl.out_words) == 1 and nl.out_words[0].width == 48

    # Genuine 4-state RTL (`1'bx` and `1'bz`) MUST still fail with diagnostic stage + signal/cell info
    for lit in ("8'hxx", "8'hzz"):
        bad_rtl = (
            "module top(input [7:0] a, output [7:0] y);\n"
            f"  wire [7:0] bad_wire = a[0] ? {lit} : a;\n"
            "  assign y = bad_wire;\n"
            "endmodule\n"
        )
        with pytest.raises(ValueError) as ei:
            lower_text(bad_rtl, tmp_path / f"bad_{lit[3]}.aig", 10.0, "top")
        msg = str(ei.value)
        assert "four-state" in msg and "stage=elaborated" in msg and ("bad_wire" in msg or "candidate.v:2" in msg)


def test_telemetry_fallback_does_not_inflate_coverage_on_rewritten_circuit(tmp_path):
    """P1 regression: lowered-aig-frontier-fallback excludes PI/PO/const and never reports 1.0 or deep_structural_chain on structurally rewritten equivalent circuits."""
    from netx.verify.kernel import multi_density_sim_refute
    from netx.verify.telemetry import _ORIG_TEL_MEM_CACHE, collect_timeout_telemetry

    # Functionally equivalent 8-bit arithmetic circuits with completely different internal factorization:
    # orig computes (a + b) * (a + b) via squarer of sum; cand expands a*a + b*b + 2*a*b with no named internal wires
    # (triggering lowered-aig-frontier-fallback while POs agree 100%!).
    orig_v = (
        "module top(input [7:0] a, b, output [15:0] y);\n"
        "  wire [8:0] s = {1'b0, a} + {1'b0, b};\n"
        "  assign y = ({7'd0, s} * {7'd0, s});\n"
        "endmodule\n"
    )
    cand_v = (
        "module top(input [7:0] a, b, output [15:0] y);\n"
        "  assign y = ({8'd0, a} * {8'd0, a}) + ({8'd0, b} * {8'd0, b}) + (({8'd0, a} * {8'd0, b}) << 1);\n"
        "endmodule\n"
    )
    o_nl = lower_text(orig_v, tmp_path / "rw_o.aig", 15.0)
    c_nl = lower_text(cand_v, tmp_path / "rw_c.aig", 15.0)
    assert multi_density_sim_refute(o_nl, c_nl, n_random=128)["status"] == "no-cex"

    _ORIG_TEL_MEM_CACHE.clear()
    tel = collect_timeout_telemetry(o_nl, c_nl, cand_v, ["y"], 3.0, orig_source_sha="rw_test_sha_1")
    fr = tel["cut_frontier"]
    assert fr["available"] is True
    assert fr["mode"] == "lowered-aig-frontier-fallback"
    assert fr["matched_wire_ratio"] == fr["matched_internal_ratio"]
    assert fr["matched_internal_ratio"] < 0.25, fr
    assert fr["suggested_cut_frontier"] == []
    assert "median_matched_orig_depth_ratio" in fr and "p90_matched_orig_depth_ratio" in fr
    assert tel["bottleneck_class"] != "deep_structural_chain", tel


def test_fast_alu_map_bit_exact_against_stock_yosys(tmp_path):
    """FAST_ALU_MAP in lower_text is formally bit-exact across signed/unsigned/asymmetric/1-bit ALU ops."""
    import subprocess
    from netx.verify.cec import YOSYS, _abc_cec

    rtl = (
        "module top(\n"
        "  input [7:0] a, input [5:0] b, input [0:0] s1, input [0:0] s2,\n"
        "  output [8:0] o_add, output [8:0] o_sub, output [8:0] o_sadd, output [8:0] o_ssub,\n"
        "  output [7:0] o_neg, output o_lt, output o_le, output o_gt, output o_ge,\n"
        "  output o_slt, output o_sle, output o_sgt, output o_sge,\n"
        "  output [0:0] o_add1, output [0:0] o_sub1, output [13:0] o_mul\n"
        ");\n"
        "  assign o_add = a + b; assign o_sub = a - b;\n"
        "  assign o_sadd = $signed(a) + $signed(b); assign o_ssub = $signed(a) - $signed(b);\n"
        "  assign o_neg = -a;\n"
        "  assign o_lt = a < b; assign o_le = a <= b; assign o_gt = a > b; assign o_ge = a >= b;\n"
        "  assign o_slt = $signed(a) < $signed(b); assign o_sle = $signed(a) <= $signed(b);\n"
        "  assign o_sgt = $signed(a) > $signed(b); assign o_sge = $signed(a) >= $signed(b);\n"
        "  assign o_add1 = s1 + s2; assign o_sub1 = s1 - s2; assign o_mul = a * b;\n"
        "endmodule\n"
    )
    fast_aig = tmp_path / "fast_alu_out.aig"
    lower_text(rtl, fast_aig, 20.0)
    (tmp_path / "ref.v").write_text(rtl)
    ref_aig = tmp_path / "stock_ref.aig"
    subprocess.run(
        [YOSYS, "-Q", "-q", "-p",
         "read_verilog -sv ref.v; hierarchy -check -top top; proc; flatten; techmap; aigmap; write_aiger -symbols stock_ref.aig"],
        cwd=tmp_path, check=True, capture_output=True, text=True, timeout=20.0,
    )
    st, det = _abc_cec(str(ref_aig), str(fast_aig), 15.0)
    assert st == "equiv", det


def test_elaborate_cut_aiger_polarity_generate_cache_and_safety(tmp_path, monkeypatch):
    """Binary AIGER cut elaboration preserves polarity, generate-block wires, disk cache, and rejects selector injection."""
    from netx.verify.telemetry import elaborate_cut_aiger

    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "cache"))
    orig_v = (
        "module top(input [7:0] a, input [7:0] b, output [7:0] y);\n"
        "  wire [7:0] mid = ~(a + b);\n"
        "  wire [7:0] inv_use = ~mid;\n"
        "  assign y = (mid ^ (inv_use << 1)) + (a & b);\n"
        "endmodule\n"
    )
    cand_v = (
        "module top(input [7:0] a, input [7:0] b, output [7:0] y);\n"
        "  wire [7:0] w_sum = a + b;\n"
        "  genvar k;\n"
        "  generate for (k = 0; k < 2; k = k + 1) begin : blk\n"
        "    wire [7:0] seg = (k == 0) ? ~w_sum : (w_sum << 1);\n"
        "  end endgenerate\n"
        "  assign y = (blk[0].seg ^ blk[1].seg) + (a & b);\n"
        "endmodule\n"
    )
    o_nl = lower_text(orig_v, tmp_path / "ca_o.aig", 15.0)
    c_nl = lower_text(cand_v, tmp_path / "ca_c.aig", 15.0)

    # 1. Safe extraction of inverted + generate-block wire and disk caching
    res1 = elaborate_cut_aiger(
        cand_v, 15.0, orig_out_names={"y"}, keep_wires=["blk[0].seg"], preserve_boundary=False
    )
    assert res1 is not None
    nl1, nw1, tmap1 = res1
    assert "blk[0].seg" in nw1 and nw1["blk[0].seg"]["width"] == 8
    assert [w.name for w in nl1.out_words] == ["y"]
    cached_files = list((tmp_path / "cache" / "cut_aig").glob("*.aig"))
    assert len(cached_files) == 1
    res2 = elaborate_cut_aiger(
        cand_v, 15.0, orig_out_names={"y"}, keep_wires=["blk[0].seg"], preserve_boundary=False
    )
    assert res2 is not None and "blk[0].seg" in res2[1]

    # 2. Full strategy.cuts proof using generate-block inverted wire (`blk[0].seg`) + soundness rejection on 1-bit bug
    s_cut = {"cuts": [{"name": "mid_cut", "candidate_signal": "blk[0].seg"}]}
    pr = execute_strategy(o_nl, c_nl, cand_v, tmp_path / "ca_o.aig", tmp_path / "ca_c.aig", s_cut, 20.0)
    assert pr["status"] == "proved", pr
    assert pr["cuts"][0]["status"] == "proved"

    bug_v = cand_v.replace("+ (a & b);", "+ ((a & b) ^ 8'h01);")
    bug_nl = lower_text(bug_v, tmp_path / "ca_b.aig", 15.0)
    pr_bug = execute_strategy(o_nl, bug_nl, bug_v, tmp_path / "ca_o.aig", tmp_path / "ca_b.aig", s_cut, 20.0)
    assert pr_bug["status"] != "proved", pr_bug

    # 3. Fail-closed rejection of unsafe Yosys selector characters
    bad = elaborate_cut_aiger(cand_v, 15.0, orig_out_names={"y"}, keep_wires=["w_sum; write_verilog pwn.v"])
    assert bad is None
    assert not (tmp_path / "pwn.v").exists()


def test_rtl_text_comb_case_rom_and_bit_acyclic_adders_and_soundness(tmp_path):
    """Combinational `always @* case` ROMs and bit-acyclic word adder cascades lower cleanly; real loops/latches/RAMs stay rejected."""
    # 1. Pure combinational case-table ROM (16 x 12-bit — triggers Yosys proc_rom without -norom)
    rom_rows = "\n".join(f"      4'd{i}: lut = 12'h{(i * 273 + 0x1A5) & 0xFFF:03x};" for i in range(16))
    rom_v = (
        "module top(input [3:0] a, output [11:0] y);\n"
        "  reg [11:0] lut;\n"
        "  always @* begin\n"
        "    case (a)\n"
        f"{rom_rows}\n"
        "      default: lut = 12'd0;\n"
        "    endcase\n"
        "  end\n"
        "  assign y = lut;\n"
        "endmodule\n"
    )
    nl_rom = lower_text(rom_v, tmp_path / "rom.aig", 15.0)
    assert [w.name for w in nl_rom.out_words] == ["y"] and nl_rom.out_words[0].width == 12

    # 2. Bit-acyclic cascaded word adders where word-level overapproximation falsely flags a loop
    #    s1[3:0] = {a[3:2], 2'b0} + {s2[1:0], 2'b0} (bit 0..1 of s1 are 0; bits 3..2 depend on s2[1:0])
    #    s2[3:0] = {s1[1:0], a[1:0]} + {2'b0, b[1:0]} (bits 1..0 of s2 depend only on a[1:0], b[1:0])
    acyc_v = (
        "module top(input [3:0] a, input [3:0] b, output [3:0] y);\n"
        "  wire [3:0] s1, s2;\n"
        "  assign s1 = {a[3:2], 2'b00} + {s2[1:0], 2'b00};\n"
        "  assign s2 = {s1[1:0], a[1:0]} + {2'b00, b[1:0]};\n"
        "  assign y = s1 ^ s2;\n"
        "endmodule\n"
    )
    nl_ac = lower_text(acyc_v, tmp_path / "acyc.aig", 15.0)
    assert [w.name for w in nl_ac.out_words] == ["y"]

    # 3. Soundness: real bit-level combinational loops, multi-drivers, latches, DFFs, RAMs,
    #    and real 4-state `12'hx` inside a case branch MUST still fail closed!
    rom_bad_x = rom_v.replace("4'd7: lut = 12'h", "4'd7: lut = 12'hx; // ")
    for label, bad_v in [
        ("case_branch_x", rom_bad_x),
        ("live_inv_loop", "module top(input a, output y); assign y = ~y; endmodule"),
        ("live_add_loop", "module top(input [3:0] a, output [3:0] y); assign y = y + a; endmodule"),
        ("multi_driver", "module top(input a, b, output y); assign y = a; assign y = b; endmodule"),
        ("latch", "module top(input en, a, output reg y); always @* if (en) y = a; endmodule"),
        ("dff", "module top(input clk, a, output reg y); always @(posedge clk) y <= a; endmodule"),
        ("ram", "module top(input clk, input [1:0] a, input [7:0] d, output [7:0] y); reg [7:0] m [0:3]; always @(posedge clk) m[a] <= d; assign y = m[a]; endmodule"),
    ]:
        with pytest.raises(ValueError, match="."):
            lower_text(bad_v, tmp_path / f"bad_{label}.aig", 10.0)


def test_p0_1_rtl_text_rejects_multidriver_and_undriven_before_opt(tmp_path):
    """P0-1: conflicting constant/logic drivers and undriven nets MUST fail BEFORE opt_expr."""
    for label, bad_v in [
        ("multidriver_const", "module top(input a, input b, output y); assign y = a & b; assign y = 1'b0; endmodule"),
        ("multidriver_expr", "module top(input a, input b, output y); assign y = a & b; assign y = a | b; endmodule"),
        ("drive_input_const", "module top(input a, output y); assign a = 1'b0; assign y = a; endmodule"),
        ("undriven_output", "module top(input a, output y); endmodule"),
        ("undriven_wire", "module top(input a, output y); wire w; assign y = a & w; endmodule"),
    ]:
        with pytest.raises(ValueError, match="."):
            lower_text(bad_v, tmp_path / f"p01_{label}.aig", 10.0)


def test_p0_2_multi_output_cert_cache_binds_output_names(tmp_path, monkeypatch):
    """P0-2: warm cut/split cert cache must NEVER prove output-swapped candidate with reordered ports."""
    from netx.verify.strategy import _execute_split, _prove_local_obligation

    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "p02_cache"))
    store = VerifyStore()
    orig_v = "module top(input a, input b, output x, output y); assign x = a; assign y = b; endmodule"
    swapped_v = "module top(input a, input b, output y, output x); assign y = a; assign x = b; endmodule"
    o_nl = lower_text(orig_v, tmp_path / "o.aig", 10.0)
    ok_nl = lower_text(orig_v, tmp_path / "ok.aig", 10.0)
    bad_nl = lower_text(swapped_v, tmp_path / "bad.aig", 10.0)

    # Warm both local obligation and split caches on genuine equivalence
    r_ok = _prove_local_obligation(o_nl, ok_nl, 10.0, store=store)
    assert r_ok["status"] == "proved", r_ok
    r_bad = _prove_local_obligation(o_nl, bad_nl, 10.0, store=store)
    assert r_bad["status"] == "refuted", r_bad

    sp_ok = _execute_split(o_nl, ok_nl, {"controls": ["a"]}, 10.0, store=store)
    assert sp_ok["status"] == "proved", sp_ok
    sp_bad = _execute_split(o_nl, bad_nl, {"controls": ["a"]}, 10.0, store=store)
    assert sp_bad["status"] == "refuted", sp_bad


def test_p0_3_split_projects_legal_domain_and_skips_unreachable(tmp_path, monkeypatch):
    """P0-3: split must filter & project legal domain onto remaining bits and skip unreachable leaves."""
    from netx.verify.strategy import _execute_split

    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "p03_cache"))
    store = VerifyStore()
    # Legal domain restricts 2-bit w to 2'b10 (w[1]=1, w[0]=0).
    # Splitting on w[0]: leaf w[0]=1 is unreachable (skipped); leaf w[0]=0 must check w[1]==1 (NOT 1'd2 -> 0!).
    orig_v = "module top(input [1:0] w, input a, output y); assign y = w[1] ? a : 1'b0; endmodule"
    cand_ok_v = "module top(input [1:0] w, input a, output y); assign y = a; endmodule"
    cand_bad_v = "module top(input [1:0] w, input a, output y); assign y = (~w[1]) ? a : 1'b0; endmodule"

    o_nl = lower_text(orig_v, tmp_path / "o.aig", 10.0)
    ok_nl = lower_text(cand_ok_v, tmp_path / "ok.aig", 10.0)
    bad_nl = lower_text(cand_bad_v, tmp_path / "bad.aig", 10.0)
    legal = {"w": [2]}

    r_ok = _execute_split(o_nl, ok_nl, {"controls": ["w[0]"]}, 10.0, legal=legal, store=store)
    assert r_ok["status"] == "proved", r_ok
    assert r_ok.get("unreachable_cases") == 1, r_ok

    r_bad = _execute_split(o_nl, bad_nl, {"controls": ["w[0]"]}, 10.0, legal=legal, store=store)
    assert r_bad["status"] == "refuted", r_bad
    assert r_bad["counterexample"]["w"] == 2, r_bad


def test_p1_1_aig_caches_bind_tool_stamp_and_verify_integrity(tmp_path, monkeypatch):
    """P1-1: rtl_aig and cut_aig caches must invalidate on _tool_stamp change and reject corrupt files."""
    import netx.verify.cache as vcache
    from netx.verify.elaborate import elaborate_cut_aiger

    cache_dir = tmp_path / "stamp_cache"
    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(cache_dir))
    rtl = "module top(input [3:0] a, b, output [3:0] y); wire [3:0] mid = a ^ b; assign y = mid + a; endmodule"

    monkeypatch.setattr(vcache, "_tool_stamp", lambda: "stamp-A")
    lower_text(rtl, tmp_path / "a1.aig", 10.0)
    res1 = elaborate_cut_aiger(rtl, 10.0, orig_out_names={"y"}, keep_wires=["mid"])
    assert res1 is not None
    rtl_files_a = list((cache_dir / "rtl_aig").glob("*.aig"))
    cut_files_a = list((cache_dir / "cut_aig").glob("*.aig"))
    assert len(rtl_files_a) == 1 and len(cut_files_a) == 1

    # Corrupt cached .aig bytes — load must fail integrity check cleanly (no crash, re-lowers)
    rtl_files_a[0].write_bytes(b"corrupted")
    assert not vcache.load_cached_aig("rtl_aig", {"ver": "rtl-aig-v6", "top": "top", "rtl_sha256": hashlib.sha256(rtl.encode()).hexdigest()}, tmp_path / "chk.aig")

    # Changing tool stamp produces distinct cache keys
    monkeypatch.setattr(vcache, "_tool_stamp", lambda: "stamp-B")
    lower_text(rtl, tmp_path / "a2.aig", 10.0)
    res2 = elaborate_cut_aiger(rtl, 10.0, orig_out_names={"y"}, keep_wires=["mid"])
    assert res2 is not None
    assert len(list((cache_dir / "rtl_aig").glob("*.aig"))) == 2
    assert len(list((cache_dir / "cut_aig").glob("*.aig"))) == 2


def test_p1_2_process_group_cancel_and_portfolio_loser_isolation(tmp_path, monkeypatch):
    """P1-2: run_cancellable_cmd kills descendant process groups; portfolio winner ignores loser errors."""
    import threading
    from netx.verify.elaborate import run_cancellable_cmd

    ev = threading.Event()
    t0 = time.monotonic()
    timer = threading.Timer(0.15, ev.set)
    timer.start()
    try:
        outcome, rc, _out, _err = run_cancellable_cmd(
            ["bash", "-c", "sleep 30 & wait"], timeout=10.0, cancel_event=ev
        )
    finally:
        timer.cancel()
    elapsed = time.monotonic() - t0
    assert outcome == "cancelled" and rc is None
    assert elapsed < 2.0, f"process-group cancel took too long: {elapsed:.2f}s"

    # Portfolio winner must not be clobbered if the losing branch raises an exception
    import netx.verify.kernel as vkernel
    import netx.verify.word_frontier as vwf

    orig_v = (
        "module top(input [7:0] a, b, output [7:0] y);\n"
        "  wire [7:0] w1 = a + b;\n"
        "  wire [7:0] w2 = w1 ^ a;\n"
        "  wire [7:0] w3 = w2 + b;\n"
        "  wire [7:0] w4 = w3 ^ w1;\n"
        "  assign y = w4;\n"
        "endmodule\n"
    )
    o_nl = lower_text(orig_v, tmp_path / "po.aig", 10.0)
    c_nl = lower_text(orig_v, tmp_path / "pc.aig", 10.0)
    # Force multi-worker portfolio path
    monkeypatch.setattr(vkernel, "effective_verify_workers", lambda cap=4: 2)
    monkeypatch.setattr(
        vkernel,
        "adaptive_cec_prove",
        lambda *a, **kw: {"status": "proved", "method": "mock-mono", "outputs": [{"po": "y", "width": 8, "status": "proved"}]},
    )

    def _boom(*a, **kw):
        raise RuntimeError("simulated loser failure")

    monkeypatch.setattr(vwf, "auto_word_frontier_cec", _boom)
    extra_gates = [Gate("buf", o_nl.n_nets + i, (o_nl.pis[0],)) for i in range(1000)]
    o_nl_big = Netlist(
        o_nl.name, o_nl.n_nets + 1000, dict(o_nl.net_names), list(o_nl.gates) + extra_gates,
        o_nl.pis, o_nl.pos, o_nl.in_words, o_nl.out_words, o_nl.const0, o_nl.const1,
    )
    res = rtl_artifact._run_cec_portfolio(
        o_nl_big, c_nl, orig_v, tmp_path / "po.aig", tmp_path / "pc.aig",
        30.0, time.monotonic() + 30.0, {}, None,
    )
    assert res["status"] == "proved" and res["method"] == "mock-mono", res


def test_p1_3_eps_wide_bus_legal_domain_no_overflow(tmp_path):
    """P1-3: 65-bit input word with legal value 1<<64 must not raise OverflowError in EPS."""
    orig_v = "module top(input [64:0] x, output y); assign y = x[64]; endmodule"
    bad_v = "module top(input [64:0] x, output y); assign y = ~x[64]; endmodule"
    o_nl = lower_text(orig_v, tmp_path / "w65_o.aig", 10.0)
    b_nl = lower_text(bad_v, tmp_path / "w65_b.aig", 10.0)
    val = 1 << 64

    r_ok = eps_prove_pair(o_nl, o_nl, 5.0, legal={"x": [val]})
    assert r_ok["status"] == "proved", r_ok
    assert r_ok["covered_patterns"] == 1

    r_bad = eps_prove_pair(o_nl, b_nl, 5.0, legal={"x": [val]})
    assert r_bad["status"] == "refuted", r_bad
    assert r_bad["counterexample"]["x"] == val


def test_p1_4_optional_diagnostics_never_downgrade_refuted(tmp_path, monkeypatch):
    """P1-4: tight deadline or slow localization must NEVER downgrade a confirmed refutation to unknown."""
    import netx.verify.localize as vloc

    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "p14_cache"))
    orig_v = "module top(input [7:0] a, b, output [7:0] y); assign y = a + b; endmodule"
    bad_v = "module top(input [7:0] a, b, output [7:0] y); assign y = a ^ b; endmodule"
    aig = tmp_path / "p14.aig"
    lower_text(orig_v, aig, 10.0)
    s = Session(str(aig))

    # Even if localization sleeps past deadline, check_artifact MUST keep status=='refuted'!
    def _slow_loc(*a, **kw):
        time.sleep(0.5)
        return {"available": True, "single_bit_sensitivity": {"sensitive_bits": 1}, "suspect_lines": []}

    monkeypatch.setattr(vloc, "localize_candidate_fault", _slow_loc)
    res = rtl_artifact.check_artifact(
        s, bad_v, abc_timeout=5.0, arithmetic_timeout=0.0,
        deadline_monotonic=time.monotonic() + 2.0,
    )
    assert res["status"] == "refuted", res


def test_p1_5_bridge_steps_mismatch_and_fixed_grader_budget(tmp_path):
    """P1-5: bridge delta steps mismatch fails closed; grader ignores submitter steps for timeout."""
    import json
    from benchmarks.programming_grade import _submission_arguments
    from netx.verify.bridge import decode_reverse_delta_chain, encode_reverse_delta_chain

    v0 = "module top(input [3:0] a, output [3:0] y); assign y = a + 4'd1; endmodule\n"
    v1 = "module top(input [3:0] a, output [3:0] y); assign y = a + 4'd2; endmodule\n"
    enc = encode_reverse_delta_chain([v0], v1)
    assert enc["steps"] == 1
    with pytest.raises(ValueError, match="steps mismatch"):
        decode_reverse_delta_chain(enc["reverse_deltas_b64"], v1, expected_steps=64)

    # Grader must NOT amplify backend_timeout based on submitter-declared bridge steps
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "top_primitive.v").write_text(v0)
    anon = tmp_path / "anon"
    (anon / "work").mkdir(parents=True)
    sha = hashlib.sha256(v1.encode()).hexdigest()
    hints = {
        "artifact_sha256": sha,
        "outputs": {},
        "strategy": {"bridge": {"reverse_deltas_b64": enc["reverse_deltas_b64"], "steps": 64}},
    }
    (anon / "work" / "witnesses.json").write_text(json.dumps(hints))
    args, _summary = _submission_arguments(case_dir, anon, v1, sha, 30.0, "work/witnesses.json")
    assert args["abc_timeout"] == 30.0, args


def test_exhaustive_pmux_unpacked_rom_accepted_and_oob_rejected(tmp_path):
    """Total 2^W unpacked array reads lower bit-exact; OOB arrays and real 4-state logic fail closed."""
    from netx.verify.cec import _abc_cec

    rom_v = (
        "module top(input [3:0] sel, output [7:0] y);\n"
        "  localparam [127:0] tab = 128'h0123456789abcdef_fedcba9876543210;\n"
        "  wire [7:0] rom [0:15];\n"
        "  genvar i;\n"
        "  generate for (i = 0; i < 16; i = i + 1) assign rom[i] = tab[i*8 +: 8]; endgenerate\n"
        "  assign y = rom[sel];\n"
        "endmodule\n"
    )
    ref_v = (
        "module top(input [3:0] sel, output [7:0] y);\n"
        "  localparam [127:0] tab = 128'h0123456789abcdef_fedcba9876543210;\n"
        "  assign y = tab >> (sel * 8);\n"
        "endmodule\n"
    )
    a1 = tmp_path / "rom_ok.aig"
    a2 = tmp_path / "rom_ref.aig"
    lower_text(rom_v, a1, 15.0)
    lower_text(ref_v, a2, 15.0)
    st, det = _abc_cec(str(a1), str(a2), 15.0)
    assert st == "equiv", det

    for lbl, bad_v in [
        ("oob_12", "module top(input [3:0] sel, output [3:0] y); wire [3:0] r [0:11]; genvar i; generate for(i=0;i<12;i=i+1) assign r[i]=i[3:0]; endgenerate assign y=r[sel]; endmodule"),
        ("rom_x_entry", "module top(input [1:0] sel, output [3:0] y); wire [3:0] r [0:3]; assign r[0]=4'h1; assign r[1]=4'hx; assign r[2]=4'h3; assign r[3]=4'h4; assign y=r[sel]; endmodule"),
        ("explicit_x", "module top(input sel, output [3:0] y); assign y = sel ? 4'hx : 4'h2; endmodule"),
    ]:
        with pytest.raises(ValueError, match="."):
            lower_text(bad_v, tmp_path / f"bad_{lbl}.aig", 10.0)


def test_bridge_uses_eps_on_small_pi_single_and_chain(tmp_path, monkeypatch):
    """Single bridge and delta-chain bridge legs prove <=24-PI circuits via L1 EPS and refute bugs."""
    import netx.verify.bridge as vbridge
    import netx.verify.strategy as vstrat

    monkeypatch.setenv("NETX_VERIFY_CACHE_DIR", str(tmp_path / "eps_br_cache"))
    orig_v = "module top(input [5:0] x, output [5:0] y); assign y = (x * x) ^ 6'h15; endmodule\n"
    br_v = "module top(input [5:0] x, output [5:0] y); wire [11:0] sq = x * x; assign y = sq[5:0] ^ 6'h15; endmodule\n"
    cand_v = "module top(input [5:0] x, output [5:0] y); wire [5:0] sq = x * x; assign y = ~(sq ^ 6'h2a); endmodule\n"
    bad_v = "module top(input [5:0] x, output [5:0] y); assign y = (x * x) ^ 6'h14; endmodule\n"

    orig_aig = tmp_path / "o.aig"
    cand_aig = tmp_path / "c.aig"
    bad_aig = tmp_path / "b.aig"
    o_nl = lower_text(orig_v, orig_aig, 10.0)
    c_nl = lower_text(cand_v, cand_aig, 10.0)
    b_nl = lower_text(bad_v, bad_aig, 10.0)
    monkeypatch.setattr(vbridge, "adaptive_cec_prove", lambda *a, **kw: {"status": "unknown", "method": "blocked"})

    # 1. Single bridge proves via EPS even with adaptive_cec_prove blocked
    res = vbridge.execute_single_bridge(
        o_nl, c_nl, cand_v, orig_aig, cand_aig,
        {"bridge": {"verilog": br_v}}, 15.0, vstrat.execute_strategy,
    )
    assert res["status"] == "proved", res
    assert res["leg1_orig_vs_bridge"]["method"] == "chunked-simd-exhaustive-aig-pair"

    # 2. Multi-step reverse-delta bridge chain proves via EPS and refutes bad final candidate
    enc_ok = vbridge.encode_reverse_delta_chain([br_v], cand_v)
    res_ch = vbridge.execute_bridge_chain(
        o_nl, c_nl, cand_v, orig_aig, cand_aig, enc_ok, 15.0, vstrat.execute_strategy,
    )
    assert res_ch["status"] == "proved", res_ch
    assert res_ch["legs"][0]["method"] == "chunked-simd-exhaustive-aig-pair"

    enc_bad = vbridge.encode_reverse_delta_chain([br_v], bad_v)
    res_bad = vbridge.execute_bridge_chain(
        o_nl, b_nl, bad_v, orig_aig, bad_aig, enc_bad, 15.0, vstrat.execute_strategy,
    )
    assert res_bad["status"] == "refuted", res_bad


def test_single_core_cec_portfolio_preserves_monolithic_tail_budget(tmp_path, monkeypatch):
    """Single-core _run_cec_portfolio caps word-frontier at <=35%/30s so monolithic CEC keeps >=65%."""
    import netx.verify.kernel as vkernel
    import netx.verify.word_frontier as vwf

    orig_v = (
        "module top(input [7:0] a, b, output [7:0] y);\n"
        "  wire [7:0] w1 = a + b; wire [7:0] w2 = w1 ^ a;\n"
        "  wire [7:0] w3 = w2 + b; wire [7:0] w4 = w3 ^ w1;\n"
        "  assign y = w4;\n"
        "endmodule\n"
    )
    o_nl = lower_text(orig_v, tmp_path / "sc_o.aig", 10.0)
    c_nl = lower_text(orig_v, tmp_path / "sc_c.aig", 10.0)
    extra = [Gate("buf", o_nl.n_nets + i, (o_nl.pis[0],)) for i in range(1000)]
    o_big = Netlist(
        o_nl.name, o_nl.n_nets + 1000, dict(o_nl.net_names), list(o_nl.gates) + extra,
        o_nl.pis, o_nl.pos, o_nl.in_words, o_nl.out_words, o_nl.const0, o_nl.const1,
    )
    seen_wf: list[float] = []
    seen_mono: list[float] = []
    monkeypatch.setattr(vkernel, "effective_verify_workers", lambda cap=4: 1)

    def _mock_wf(_orig, _v, budget, **kw):
        seen_wf.append(budget)
        return {"status": "unknown", "method": "mock-wf"}

    def _mock_mono(_orig, _cand, _oa, _ca, budget, **kw):
        seen_mono.append(budget)
        if len(seen_mono) == 1:
            return {"status": "unknown", "method": "mock-probe"}
        return {"status": "proved", "method": "mock-tail", "outputs": [{"po": "y", "width": 8, "status": "proved"}]}

    monkeypatch.setattr(vwf, "auto_word_frontier_cec", _mock_wf)
    monkeypatch.setattr(vkernel, "adaptive_cec_prove", _mock_mono)
    res = rtl_artifact._run_cec_portfolio(
        o_big, c_nl, orig_v, tmp_path / "sc_o.aig", tmp_path / "sc_c.aig",
        100.0, time.monotonic() + 100.0, {}, None,
    )
    assert res["status"] == "proved" and res["method"] == "mock-tail", res
    assert len(seen_wf) == 1 and seen_wf[0] <= 30.01, seen_wf
    assert len(seen_mono) == 2 and seen_mono[1] >= 65.0, seen_mono


def test_netxflow_and_sr_predicate_bounded_on_wide_inputs():
    """_search_predicate, lcf_comparator, and NetxFlow terminate fast on wide single-bit/wide-word nets."""
    import random
    from netx.regress.lcf import lcf_comparator
    from netx.regress.sr import SRProblem, _search_predicate
    from netx.flow.netxflow import NetxFlow

    # 1. _search_predicate with 40 1-bit variables must not explode in O(N^4)
    names = [f"b{i}" for i in range(40)]
    rng = random.Random(0)
    samples = [({n: rng.randint(0, 1) for n in names}, rng.randint(0, 1)) for _ in range(32)]
    t0 = time.monotonic()
    _search_predicate(SRProblem(names, samples, None, ()), time.time() + 1.0)
    assert time.monotonic() - t0 < 1.5

    # 2. lcf_comparator skips >128-bit single word instead of 1001-step binary search
    t0 = time.monotonic()
    res = lcf_comparator(None, None, ["wide"], {"wide": 256}, lambda e: 0, rng,
                         deadline_monotonic=time.monotonic() + 1.0)
    assert res is None and time.monotonic() - t0 < 0.5

    # 3. NetxFlow honors tight deadline_monotonic cleanly
    from netx.circuit.netlist import Word
    in_words = [Word(f"p{i}", [i], True) for i in range(40)]
    out_words = [Word(f"q{i}", [40 + i], False) for i in range(40)]
    gates = [Gate("xor", 40 + i, (i, (i + 1) % 40)) for i in range(40)]
    nl = Netlist("wide_ctrl", 80, {}, gates, list(range(40)), list(range(40, 80)), in_words, out_words, None, None)
    t0 = time.monotonic()
    eng = NetxFlow(nl, seed=0, abc_timeout=5.0, use_egraph=False, deadline_monotonic=time.monotonic() + 0.2)
    flow_res = eng.run()
    assert len(flow_res.pos) == 40
    assert time.monotonic() - t0 < 2.0


def test_deep_expr_variables_cost_and_grader_recursion_safety(tmp_path):
    """Iterative ast.variables()/cost() handle 1001-term sums; grader catches deeply nested witness RecursionError."""
    import json
    from benchmarks.programming_grade import _submission_arguments
    from netx.expr.ast import cost as expr_cost, variables as expr_vars
    from netx.expr.parse import parse_expr

    # 1. 1001-term sum (like EPFL voter popcount witness) must not hit RecursionError
    expr_1001 = " + ".join(f"((A >> {i}) & 1)" for i in range(1001)) + " >= 501"
    parsed = parse_expr(expr_1001, {"A": 1001})
    assert expr_vars(parsed) == {"A"}
    assert expr_cost(parsed) > 1000

    # 2. Adversarially deeply parenthesized witness must be ignored cleanly, never crash grading
    v0 = "module top(input a, output y); assign y = a; endmodule\n"
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "top_primitive.v").write_text(v0)
    anon = tmp_path / "anon"
    (anon / "work").mkdir(parents=True)
    sha = hashlib.sha256(v0.encode()).hexdigest()
    import sys
    depth = sys.getrecursionlimit() + 200
    deep_paren = "(" * depth + "a" + ")" * depth
    (anon / "work" / "witnesses.json").write_text(json.dumps({
        "artifact_sha256": sha,
        "outputs": {"y": deep_paren},
    }))
    args, summary = _submission_arguments(case_dir, anon, v0, sha, 10.0, "work/witnesses.json")
    assert args["witnesses"] == {}
    assert summary["status"].startswith("ignored-invalid:"), summary


def test_audit_trajectory_allows_readonly_codex_resource_discovery(tmp_path):
    """Read-only codex.list_mcp_resources is allowed; codex.read_mcp_resource and unknown tools stay blocked."""
    import json
    from benchmarks.agent_only import audit_trajectory

    p = tmp_path / "events.jsonl"
    events = [
        {"type": "item.completed", "item": {"id": "ok1", "type": "mcp_tool_call", "server": "codex", "tool": "list_mcp_resources"}},
        {"type": "item.completed", "item": {"id": "ok2", "type": "mcp_tool_call", "server": "codex", "tool": "list_mcp_resource_templates"}},
        {"type": "item.completed", "item": {"id": "bad1", "type": "mcp_tool_call", "server": "codex", "tool": "read_mcp_resource"}},
        {"type": "item.completed", "item": {"id": "bad2", "type": "mcp_tool_call", "server": "other", "tool": "exec"}},
    ]
    p.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    res = audit_trajectory(p, "mixed")
    assert res["policy_violations"] == ["bad1", "bad2"], res


def test_strategy_schema_key_accepted_by_contract_and_grader(tmp_path):
    """strategy.schema='netx.proof_strategy.v1' is valid and strategy_kind skips 'schema'."""
    import json
    from benchmarks.programming_grade import _submission_arguments, grade_final_rtl
    from netx.contracts.strategy import validate_strategy

    strat = {
        "schema": "netx.proof_strategy.v1",
        "split": {"controls": ["s"], "max_cases": 2},
    }
    assert validate_strategy(strat) == strat

    with pytest.raises(ValueError, match="unsupported strategy schema"):
        validate_strategy({"schema": "netx.proof_strategy.v999", "split": {"controls": ["s"]}})
    with pytest.raises(ValueError, match="specify cuts, split, bridge"):
        validate_strategy({"schema": "netx.proof_strategy.v1"})

    orig = (
        "module top(s, a, b, y);\n"
        "  input s, a, b;\n"
        "  output y;\n"
        "  wire ns, t0, t1;\n"
        "  not(ns, s);\n"
        "  and(t0, s, a);\n"
        "  and(t1, ns, b);\n"
        "  or(y, t0, t1);\n"
        "endmodule\n"
    )
    cand = "module top(input s, input a, input b, output y); assign y = s ? a : b; endmodule\n"
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "top_primitive.v").write_text(orig)
    anon = tmp_path / "anon"
    (anon / "work").mkdir(parents=True)
    (anon / "work" / "candidate.v").write_text(cand)
    sha = hashlib.sha256(cand.encode()).hexdigest()
    (anon / "work" / "witnesses.json").write_text(json.dumps({
        "artifact_sha256": sha,
        "outputs": {},
        "strategy": strat,
    }))
    args, summary = _submission_arguments(case_dir, anon, cand, sha, 15.0, "work/witnesses.json")
    assert summary["status"] == "untrusted-proposals", summary
    assert summary["strategy_kind"] == "split"
    assert args["strategy"] == strat

    out_dir = tmp_path / "out"
    out_dir.mkdir()
    graded = grade_final_rtl(case_dir, anon, out_dir, timeout=20.0)
    assert graded["status"] == "proved", graded
    assert graded["witnesses"]["status"] == "untrusted-proposals"
    assert graded["witnesses"]["strategy_kind"] == "split"


def test_end_to_end_1001_term_voter_witness_no_recursion_error(tmp_path):
    """Full pipeline (parse -> ast -> simplify -> _rename -> cec lanes -> sca -> expr_to_verilog -> verify) is stack-safe on 1001-term sums."""
    from netx.expr.ast import (
        Var,
        cost as expr_cost,
        evaluate,
        expr_to_verilog,
        substitute,
        to_string,
        variables as expr_vars,
    )
    from netx.expr.parse import parse_expr
    from netx.expr.simplify import simplify
    from netx.verify.artifact import _rename
    from netx.verify.cec import _lane_bits, _lanes
    from netx.verify.sca import _polynomial, _spec

    # Exact Seed voter witness shape: (11'd0+A[0]+A[1]+...+A[1000]) >= 501
    sum_terms = " + ".join(["11'd0"] + [f"A[{i}]" for i in range(1001)])
    voter_witness = f"({sum_terms}) >= 501"
    widths = {"A": 1001}
    expr = parse_expr(voter_witness, widths)

    assert expr_vars(expr) == {"A"}
    assert expr_cost(expr) > 1000
    assert evaluate(expr, {"A": (1 << 501) - 1}) == 1
    assert evaluate(expr, {"A": (1 << 500) - 1}) == 0
    s = to_string(expr)
    assert ">= 501" in s

    sub = substitute(expr, {"A": Var("B")})
    assert expr_vars(sub) == {"B"}
    assert evaluate(sub, {"B": (1 << 501) - 1}) == 1

    simp = simplify(expr)
    assert evaluate(simp, {"A": (1 << 501) - 1}) == 1
    assert evaluate(simp, {"A": (1 << 500) - 1}) == 0

    import numpy as np
    from netx.circuit.netlist import Word

    ren = _rename(expr, {"A": "in_bus"})
    assert expr_vars(ren) == {"in_bus"}

    in_words = [Word("A", list(range(1001)), True)]
    v_text = expr_to_verilog("top", in_words, {"y": (expr, 1, False)})
    assert "assign y =" in v_text

    # Test _lane_bits and _lanes on 1001-deep expressions (both overflowed Add and lane-fitting Mod2k/Neg)
    _lane_bits(expr, widths)
    deep_narrow = parse_expr(" + ".join(["x"] * 1001), {"x": 4})
    assert _lane_bits(deep_narrow, {"x": 4}) is None
    lane_out = _lanes(deep_narrow, {"x": np.array([1, 2], dtype=np.int64)})
    assert list(lane_out) == [1001, 2002]
    from netx.expr.ast import Mod2k
    deep_mod = Var("x")
    for _ in range(1001):
        deep_mod = Mod2k(deep_mod, 4, False)
    assert _lane_bits(deep_mod, {"x": 4}) == 4
    assert list(_lanes(deep_mod, {"x": np.array([5, 10], dtype=np.int64)})) == [5, 10]

    # Also test deep 1001-term Add chain through sca._polynomial and sca._spec
    deep_sum = parse_expr(" + ".join(f"A[{i}]" for i in range(1001)), widths)
    assert _polynomial(deep_sum, 11, widths) is True
    spec_s = _spec(deep_sum, {"A": (0, 1001)}, set())
    assert spec_s and "[1:1000]" in spec_s


def test_audit_cost_bypasses_session_and_reports_official_hotspots(tmp_path):
    """audit_cost returns official Appendix A/B cost, exact 30% cap, line hotspots, and quality_warning without Session."""
    from exp.rtl_cost import cost_hotspots, source_cost
    from netx.application.service import Investigation
    from netx.providers.rtl_cost import audit_source_cost

    # 10 primitive gates -> max_allowed_cost = floor(3 * 10 / 10) = 3
    orig_v = (
        "module top(a, b, c, d, y);\n"
        "  input a, b, c, d;\n"
        "  output y;\n"
        "  wire w0, w1, w2, w3, w4, w5, w6, w7, w8;\n"
        "  and g0(w0, a, b);\n"
        "  and g1(w1, w0, c);\n"
        "  or  g2(w2, w1, d);\n"
        "  xor g3(w3, w2, a);\n"
        "  and g4(w4, w3, b);\n"
        "  or  g5(w5, w4, c);\n"
        "  xor g6(w6, w5, d);\n"
        "  and g7(w7, w6, a);\n"
        "  or  g8(w8, w7, b);\n"
        "  not g9(y, w8);\n"
        "endmodule\n"
    )
    high_cost_cand = (
        "module top(input a, b, c, d, output y);\n"
        "  wire t1 = (a & b) | (c ^ d);\n"
        "  wire t2 = ~(t1 & a) ^ (b | c);\n"
        "  assign y = t2;\n"
        "endmodule\n"
    )
    low_cost_cand = (
        "module top(input a, b, c, d, output y);\n"
        "  assign y = a ^ b;\n"
        "endmodule\n"
    )
    src = tmp_path / "top_primitive.v"
    src.write_text(orig_v)

    # Verify cost_hotspots sums strictly equal source_cost()["cost"]
    sc = source_cost(high_cost_cand, top="top")
    hotspots = cost_hotspots(sc, text=high_cost_cand, top_n=10)
    assert hotspots and sum(h["cost"] for h in hotspots) == sc["cost"]
    assert hotspots[0]["cost"] >= hotspots[-1]["cost"]

    # Standalone audit_source_cost (zero Session needed)
    direct = audit_source_cost(src, high_cost_cand)
    assert direct["status"] == "observed"
    assert direct["proof_admission"] is False
    assert direct["original_gate_count"] == 10
    assert direct["max_allowed_cost"] == 3
    assert direct["passes_reduction_threshold"] is False
    assert direct["remaining_cost_to_cut"] == direct["candidate_cost"] - 3
    assert "quality_warning" in direct and "QUALITY THRESHOLD FAILED" in direct["quality_warning"]

    # Through Investigation worker subprocess
    app = Investigation(tmp_path / "db")
    sid = app.open({"path": str(src)})["session_id"]
    rec_hi = app.call({"session_id": sid, "operation": "audit_cost", "arguments": {"verilog": high_cost_cand}, "timeout": 15.0})
    assert rec_hi["status"] == "observed", rec_hi
    assert rec_hi["result"]["passes_reduction_threshold"] is False
    assert "quality_warning" in rec_hi["result"]

    rec_lo = app.call({"session_id": sid, "operation": "audit_cost", "arguments": {"verilog": low_cost_cand}, "timeout": 15.0})
    assert rec_lo["status"] == "observed"
    assert rec_lo["result"]["passes_reduction_threshold"] is True
    assert rec_lo["result"]["remaining_cost_to_cut"] == 0
    assert "quality_warning" not in rec_lo["result"]


def test_check_artifact_sim_only_screen_and_cached_aig_fast_path(tmp_path):
    """check_artifact(sim_only=True) screens legally & fast via cached AIG, never proves, and rejects check_rewrite baseline."""
    from netx.application.service import Investigation

    orig_v = (
        "module top(a, b, c, y);\n"
        "  input a, b, c;\n"
        "  output [1:0] y;\n"
        "  wire x, p, q, r, k;\n"
        "  xor(x, a, b);\n"
        "  xor(y[0], x, c);\n"
        "  and(p, a, b);\n"
        "  and(q, a, c);\n"
        "  and(r, b, c);\n"
        "  or(k, p, q);\n"
        "  or(y[1], k, r);\n"
        "endmodule\n"
    )
    good_cand = "module top(input a, b, c, output [1:0] y); assign y = {1'b0, a} + {1'b0, b} + {1'b0, c}; endmodule\n"
    bug_cand = "module top(input a, b, c, output [1:0] y); assign y = {1'b0, a ^ b}; endmodule\n"
    src = tmp_path / "top_primitive.v"
    src.write_text(orig_v)

    app = Investigation(tmp_path / "db")
    opened = app.open({"path": str(src)})
    sid = opened["session_id"]
    assert "recommended_timeouts" in opened["result"]
    rec_to = opened["result"]["recommended_timeouts"]
    assert "abc_timeout" in rec_to and "arithmetic_timeout" in rec_to and "outer_timeout" in rec_to

    # 1. Cold sim_only on valid candidate -> status='candidate', NEVER 'proved'
    r_cold = app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {"verilog": good_cand, "sim_only": True},
        "timeout": 20.0,
    })
    assert r_cold["status"] == "candidate", r_cold
    assert r_cold["result"]["sim_only"] is True
    assert r_cold["result"]["proof_admission"] is False
    assert r_cold["result"]["artifact_status"] == "unverified"
    assert r_cold["result"]["proved_outputs"] == 0

    # Soundness: sim_only candidate CANNOT be used as check_rewrite baseline!
    sha = hashlib.sha256(good_cand.encode()).hexdigest()
    with pytest.raises(ValueError, match="authenticated complete original-source artifact proof"):
        app.call({
            "session_id": sid,
            "operation": "check_rewrite",
            "arguments": {"evidence_id": r_cold["evidence_id"], "artifact_sha256": sha, "verilog": good_cand},
            "timeout": 20.0,
        })

    # 2. sim_only on buggy candidate -> status='refuted' with fault_localization
    r_bug = app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {"verilog": bug_cand, "sim_only": True},
        "timeout": 20.0,
    })
    assert r_bug["status"] == "refuted", r_bug
    assert r_bug["result"]["sim_only"] is True
    assert r_bug["result"]["proof_admission"] is False

    # 3. Full check_artifact populates cached binary original AIG; subsequent sim_only hits cached-AIG fast path!
    r_full = app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {"verilog": good_cand, "abc_timeout": 15.0, "arithmetic_timeout": 0},
        "timeout": 30.0,
    })
    assert r_full["status"] == "proved", r_full

    r_warm = app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {"verilog": good_cand, "sim_only": True},
        "timeout": 20.0,
    })
    assert r_warm["status"] == "candidate", r_warm
    assert "cached binary original AIG (sim_only fast path)" in r_warm["result"]["original_frontend"]


def test_budget_warning_covers_both_abc_and_arithmetic_timeouts_and_quality_warning(tmp_path):
    """budget_warning catches under-budgeted abc_timeout and arithmetic_timeout; quality_warning fires on >30% proved RTL."""
    from netx.providers.rtl_artifact import _budget_warning, check_artifact
    from netx.api.session import Session

    # 1. Both abc_timeout and arithmetic_timeout are checked (like GPT-6.2 passing arithmetic_timeout=12 on 421k hyp)
    w_arith_only = _budget_warning(421_390, abc_timeout=300.0, arithmetic_timeout=12.0)
    assert w_arith_only is not None and "arithmetic_timeout=12s" in w_arith_only and "arithmetic_timeout>=120" in w_arith_only

    w_abc_only = _budget_warning(421_390, abc_timeout=20.0, arithmetic_timeout=120.0)
    assert w_abc_only is not None and "abc_timeout=20s" in w_abc_only and "abc_timeout>=300" in w_abc_only

    w_both = _budget_warning(421_390, abc_timeout=15.0, arithmetic_timeout=12.0)
    assert w_both is not None and "abc_timeout=15s" in w_both and "arithmetic_timeout=12s" in w_both

    w_ok = _budget_warning(421_390, abc_timeout=300.0, arithmetic_timeout=120.0)
    assert w_ok is None

    w_zero_arith = _budget_warning(421_390, abc_timeout=300.0, arithmetic_timeout=0.0)
    assert w_zero_arith is None

    # 2. Proved candidate exceeding 30% cost emits quality_warning and quality_accepted=False
    orig_v = (
        "module top(a, b, c, y);\n"
        "  input a, b, c;\n"
        "  output y;\n"
        "  wire w0, w1;\n"
        "  and g0(w0, a, b);\n"
        "  xor g1(w1, w0, c);\n"
        "  not g2(y, w1);\n"
        "endmodule\n"
    )
    cand_v = (
        "module top(input a, b, c, output y);\n"
        "  wire w0 = a & b;\n"
        "  wire w1 = w0 ^ c;\n"
        "  assign y = ~w1;\n"
        "endmodule\n"
    )
    src = tmp_path / "small.v"
    src.write_text(orig_v)
    s = Session(str(src))
    res = check_artifact(s, cand_v, abc_timeout=15.0, arithmetic_timeout=0)
    assert res["status"] == "proved", res
    assert res["quality_accepted"] is False
    assert "quality_warning" in res and "QUALITY THRESHOLD FAILED" in res["quality_warning"]


def test_two_arm_prompt_symmetry_for_scoring_and_semantic_guidance():
    """Appendix A/B scoring and Semantic-First rules are symmetric across Pure and NetX arms; NetX adds tool guidance only."""
    from benchmarks.agent_only import instructions

    pure = instructions("reverse", 1800, None, "hybrid")
    netx = instructions("reverse", 1800, "mixed", "hybrid")

    # Shared symmetric guidance present in BOTH arms identically
    for phrase in (
        "Appendix A/B scoring, bitwise operators",
        "cost 1 regardless of bit width",
        "Prioritize recovering the true high-level word-level or architectural semantics first",
        "never overwrite work/candidate.v with an unverified or higher-cost candidate",
    ):
        assert phrase in pure, f"missing from pure arm: {phrase}"
        assert phrase in netx, f"missing from netx arm: {phrase}"

    # NetX-specific tool instructions present ONLY in NetX arm
    for tool_phrase in (
        "overview.recommended_timeouts",
        "audit_cost(verilog=TEXT)",
        "sim_only=true",
        "budget_warning",
        "quality_warning",
        "check_artifact",
    ):
        assert tool_phrase not in pure, f"leaked NetX tool into pure arm: {tool_phrase}"
        assert tool_phrase in netx, f"missing NetX tool in netx arm: {tool_phrase}"


def test_session_ledger_grader_authenticates_final_sha_without_external_rerun(tmp_path):
    """--grader session trusts host-owned proved session ledger matching final candidate SHA-256 and rejects mismatches/sim_only."""
    import json
    from benchmarks.agent_only import grade, instructions
    from netx.application.service import Investigation

    orig_v = (
        "module top(a, b, y);\n"
        "  input a, b;\n"
        "  output y;\n"
        "  xor(y, a, b);\n"
        "endmodule\n"
    )
    cand_v = "module top(input a, b, output y); assign y = b ^ a; endmodule\n"
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "top_primitive.v").write_text(orig_v)

    app = Investigation(tmp_path / "db")
    sid = app.open({"path": str(case_dir / "top_primitive.v")})["session_id"]

    # 1. sim_only record alone MUST NOT grade as proved
    app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {"verilog": cand_v, "sim_only": True},
        "timeout": 20.0,
    })
    out1 = tmp_path / "out1"
    out1.mkdir()
    app.export(sid, out1 / "netx-evidence.json")
    anon = tmp_path / "anon"
    (anon / "work").mkdir(parents=True)
    (anon / "work" / "candidate.v").write_text(cand_v)
    g1 = grade("epfl", case_dir, anon, out1, mode="session")
    assert g1["status"] == "unknown", g1

    # 2. Full check_artifact proved record -> instant session-ledger proved with exact SHA & cost
    rec = app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {"verilog": cand_v, "abc_timeout": 15.0, "arithmetic_timeout": 0},
        "timeout": 30.0,
    })
    assert rec["status"] == "proved"
    out2 = tmp_path / "out2"
    out2.mkdir()
    app.export(sid, out2 / "netx-evidence.json")
    g2 = grade("epfl", case_dir, anon, out2, mode="session")
    assert g2["status"] == "proved", g2
    assert g2["proof"]["source"] == "session-ledger"
    assert g2["proof"]["evidence_id"] == rec["evidence_id"]
    assert g2["cost_audit"]["cost"] == 1

    # 3. Overwriting candidate.v with an unproved file -> unknown (SHA mismatch)
    (anon / "work" / "candidate.v").write_text("module top(input a, b, output y); assign y = a & b; endmodule\n")
    out3 = tmp_path / "out3"
    out3.mkdir()
    app.export(sid, out3 / "netx-evidence.json")
    g3 = grade("epfl", case_dir, anon, out3, mode="session")
    assert g3["status"] == "unknown", g3

    # 4. Prompt in session mode omits external witnesses.json instructions and requires session check_artifact
    p_sess = instructions("epfl", 3600, "mixed", "session")
    assert "work/witnesses.json" not in p_sess
    assert "check_artifact" in p_sess and "netx.export_artifact" in p_sess


def test_programming_grade_isolates_invalid_outputs_from_valid_strategy(tmp_path):
    """Invalid optional PI expression in outputs must not discard a valid strategy in witnesses.json."""
    import json
    from benchmarks.programming_grade import _submission_arguments

    orig = "module top(input [3:0] a, output [3:0] y); assign y = a; endmodule\n"
    cand = "module top(input [3:0] a, output [3:0] y); assign y = a; endmodule\n"
    case_dir = tmp_path / "case"
    case_dir.mkdir()
    (case_dir / "top_primitive.v").write_text(orig)
    anon = tmp_path / "anon"
    (anon / "work").mkdir(parents=True)
    sha = hashlib.sha256(cand.encode()).hexdigest()
    strat = {"schema": "netx.proof_strategy.v1", "split": {"controls": ["a[3:2]"], "max_cases": 4}}
    (anon / "work" / "witnesses.json").write_text(json.dumps({
        "artifact_sha256": sha,
        "outputs": {"y": "a >> a[1:0]"},  # variable shift -> invalid PI expression
        "strategy": strat,
    }))
    args, summary = _submission_arguments(case_dir, anon, cand, sha, 30.0, "work/witnesses.json")
    assert summary["status"] == "untrusted-proposals", summary
    assert summary["strategy_kind"] == "split"
    assert args["strategy"] == strat
    assert args["witnesses"] == {}
    assert any("outputs:" in w for w in summary.get("ignored_fields", []))


def test_mcp_ergonomic_file_tools_doctor_and_cross_agent_setup(tmp_path, monkeypatch):
    """End-to-end stdio netx-mcp file-path tools, netx doctor, venv-preserving paths, and claude/codex/dsh setup."""
    import asyncio
    import json
    import os
    import subprocess
    import sys
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.server.setup_agent import apply_agent_setup, build_agent_plan, skill_source_dir

    # 1. Verify SKILL.md, strategy guide, and install.sh Arisca submodule init
    skill_dir = skill_source_dir()
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    assert "name: netx" in skill_md and "audit_rtl_cost" in skill_md and "check_rtl" in skill_md
    assert (skill_dir / "references" / "strategy-guide.md").is_file()
    repo_root = Path(__file__).resolve().parents[1]
    install_sh = (repo_root / "scripts" / "install.sh").read_text(encoding="utf-8")
    assert "submodule update --init --recursive" in install_sh

    # 2. Verify setup_agent preserves venv symlink instead of resolving outside the venv!
    fake_venv_py = tmp_path / "fake_venv" / "bin" / "python"
    fake_venv_py.parent.mkdir(parents=True)
    os.symlink(sys.executable, fake_venv_py)
    monkeypatch.setattr(sys, "executable", str(fake_venv_py))
    venv_plan = build_agent_plan("claude", scope="project", project_dir=str(tmp_path), workspace=str(tmp_path / "ws"))
    assert venv_plan["mcp_config"]["mcpServers"]["netx"]["command"] == str(fake_venv_py)
    monkeypatch.undo()

    # 3. Test `netx doctor` CLI
    env = dict(os.environ, PYTHONPATH=str(repo_root), PYTHONDONTWRITEBYTECODE="1")
    doc_run = subprocess.run(
        [sys.executable, "-m", "netx.cli", "doctor"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert doc_run.returncode == 0, doc_run.stdout + doc_run.stderr
    doc_json = json.loads(doc_run.stdout)
    assert doc_json["ready"] is True
    assert doc_json["binaries"]["yosys"]["available"] is True
    assert doc_json["binaries"]["yosys-abc"]["available"] is True

    # 4. Test setup-agent install & idempotency for Claude Code, Codex, and DeepSeek DSH desktop profile
    proj = tmp_path / "proj"
    proj.mkdir()
    dsh_dir = tmp_path / "dsh_home"
    dsh_desktop = dsh_dir / "profiles" / "desktop"
    dsh_desktop.mkdir(parents=True)
    existing_patch = "- insert:\n  - id: existing-plugin\n    config:\n      token: !!js process.env.TOK\n"
    (dsh_desktop / "cordis.patch.yml").write_text(existing_patch, encoding="utf-8")

    r_claude = apply_agent_setup("claude", scope="project", project_dir=str(proj), workspace=str(tmp_path / "ws"), install=True)
    assert r_claude["installed"] is True
    assert (proj / ".claude" / "skills" / "netx" / "SKILL.md").is_file()
    claude_cfg = json.loads((proj / ".mcp.json").read_text())
    assert claude_cfg["mcpServers"]["netx"]["args"] == ["-m", "netx.server.mcp"]
    assert claude_cfg["mcpServers"]["netx"]["env"]["NETX_ALLOW_EXPORT_PATH"] == "1"

    r_codex1 = apply_agent_setup("codex", scope="project", project_dir=str(proj), workspace=str(tmp_path / "ws"), install=True)
    r_codex2 = apply_agent_setup("codex", scope="project", project_dir=str(proj), workspace=str(tmp_path / "ws"), install=True)
    assert r_codex1["installed"] and r_codex2["installed"]
    codex_toml = (proj / ".codex" / "config.toml").read_text()
    assert codex_toml.count("[mcp_servers.netx]") == 1
    assert "tool_timeout_sec = 600" in codex_toml
    assert (proj / ".agents" / "skills" / "netx" / "SKILL.md").is_file()

    r_dsh1 = apply_agent_setup("dsh", dsh_dir=str(dsh_dir), workspace=str(tmp_path / "ws"), install=True)
    r_dsh2 = apply_agent_setup("dsh", dsh_dir=str(dsh_dir), workspace=str(tmp_path / "ws"), install=True)
    assert r_dsh1["installed"] and r_dsh2["installed"]
    assert r_dsh1["dsh_profile"] == "desktop"
    dsh_yml = (dsh_desktop / "cordis.patch.yml").read_text(encoding="utf-8")
    assert "existing-plugin" in dsh_yml and "!!js process.env.TOK" in dsh_yml
    assert dsh_yml.count("id: mcp-netx") == 1
    assert "- insert:" in dsh_yml and "@deepseek-ai/dsh-mcp-client" in dsh_yml and "serverName: netx" in dsh_yml
    assert (dsh_desktop / "cordis.patch.yml.bak").is_file()
    assert (dsh_dir / "skills" / "netx" / "SKILL.md").is_file()
    assert (dsh_desktop / "agents" / "skills" / "netx" / "SKILL.md").is_file()
    assert (dsh_dir / "agents" / "skills" / "netx" / "SKILL.md").is_file()
    assert r_dsh1["skill_target"] == str(dsh_dir / "skills" / "netx")

    # 4b. Verify implementation_id excludes non-proof installer/CLI glue
    from netx.domain.identity import _NON_PROOF_MODULES, implementation_id
    assert "server/setup_agent.py" in _NON_PROOF_MODULES and "cli.py" in _NON_PROOF_MODULES
    assert len(implementation_id()) == 64

    # 4. End-to-end stdio `netx-mcp` with verilog_path tools + NETX_ALLOW_EXPORT_PATH=1
    orig_v = (
        "module top(a, b, c, y);\n"
        "  input a, b, c;\n"
        "  output [1:0] y;\n"
        "  wire x, p, q, r, k;\n"
        "  xor(x, a, b);\n"
        "  xor(y[0], x, c);\n"
        "  and(p, a, b);\n"
        "  and(q, a, c);\n"
        "  and(r, b, c);\n"
        "  or(k, p, q);\n"
        "  or(y[1], k, r);\n"
        "endmodule\n"
    )
    cand1_v = "module top(input a, b, c, output [1:0] y); assign y = {1'b0, a} + {1'b0, b} + {1'b0, c}; endmodule\n"
    cand2_v = "module top(input a, b, c, output [1:0] y); assign y = {1'b0, c} + {1'b0, b} + {1'b0, a}; endmodule\n"
    orig_path = tmp_path / "orig.v"
    cand1_path = tmp_path / "cand1.v"
    cand2_path = tmp_path / "cand2.v"
    export_dir = tmp_path / "exported"
    orig_path.write_text(orig_v)
    cand1_path.write_text(cand1_v)
    cand2_path.write_text(cand2_v)

    mcp_env = dict(
        env,
        NETX_WORKSPACE=str(tmp_path / "mcp_ws"),
        NETX_ALLOW_EXPORT_PATH="1",
    )

    def _val(res):
        assert not res.isError, str(res.content)
        return res.structuredContent or json.loads(res.content[0].text)

    async def _exercise_stdio():
        params = StdioServerParameters(command=sys.executable, args=["-m", "netx.server.mcp"], env=mcp_env)
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                tools = {t.name for t in (await client.list_tools()).tools}
                assert {"check_environment", "open_target", "audit_rtl_cost", "check_rtl", "check_rtl_rewrite", "recover_rtl", "export_artifact"} <= tools

                chk_env = _val(await client.call_tool("check_environment", {}))
                assert chk_env["ready"] is True

                opened = _val(await client.call_tool("open_target", {"path": str(orig_path)}))
                sid = opened["session_id"]

                audited = _val(await client.call_tool("audit_rtl_cost", {"session_id": sid, "verilog_path": str(cand1_path)}))
                assert audited["status"] == "observed" and isinstance(audited["result"]["candidate_cost"], int)

                screened = _val(await client.call_tool("check_rtl", {"session_id": sid, "verilog_path": str(cand1_path), "sim_only": True}))
                assert screened["status"] == "candidate" and screened["result"]["proof_admission"] is False

                proved = _val(await client.call_tool("check_rtl", {"session_id": sid, "verilog_path": str(cand1_path)}))
                assert proved["status"] == "proved", proved
                sha1 = proved["result"]["artifact_proof"]["artifact_sha256"]

                rewritten = _val(await client.call_tool("check_rtl_rewrite", {
                    "session_id": sid,
                    "evidence_id": proved["evidence_id"],
                    "artifact_sha256": sha1,
                    "verilog_path": str(cand2_path),
                }))
                assert rewritten["status"] == "proved", rewritten
                sha2 = rewritten["result"]["artifact_proof"]["artifact_sha256"]

                exp_res = _val(await client.call_tool("export_artifact", {
                    "session_id": sid,
                    "evidence_id": rewritten["evidence_id"],
                    "artifact_sha256": sha2,
                    "directory": str(export_dir),
                }))
                assert exp_res["status"] == "observed"
                assert (export_dir / "candidate.v").read_text() == cand2_v

    asyncio.run(_exercise_stdio())


def test_same_cone_cut_stitching_proves_bypass_shortcuts_and_refutes_bugs(tmp_path):
    """Same-cone cut-stitching closes proofs when synthesis bypasses a proved cut, and refutes buggy residuals."""
    from netx.verify.telemetry import _yosys_mod_to_netlist, elaborate_word_frontier_gates

    # Original has an explicit redundant bypass shortcut `(hi == 4)` straight from A[7:4],
    # mirroring synthesis carry/shortcut sharing across a proved internal cut `cnt`.
    orig_v = (
        "module top(input [7:0] A, output maj);\n"
        "  wire [2:0] lo = A[0] + A[1] + A[2] + A[3];\n"
        "  wire [2:0] hi = A[4] + A[5] + A[6] + A[7];\n"
        "  wire [3:0] cnt = lo + hi;\n"
        "  assign maj = (hi == 3'd4) | (cnt >= 4'd4);\n"
        "endmodule\n"
    )
    cand_good = (
        "module top(input [7:0] A, output maj);\n"
        "  wire [3:0] cnt = A[0] + A[1] + A[2] + A[3] + A[4] + A[5] + A[6] + A[7];\n"
        "  assign maj = (cnt >= 4'd4);\n"
        "endmodule\n"
    )
    cand_bad = (
        "module top(input [7:0] A, output maj);\n"
        "  wire [3:0] cnt = A[0] + A[1] + A[2] + A[3] + A[4] + A[5] + A[6] + A[7];\n"
        "  assign maj = (cnt >= 4'd5);\n"
        "endmodule\n"
    )
    orig_mod = elaborate_word_frontier_gates(orig_v, 15.0, keep_wires=["cnt"])
    assert orig_mod is not None
    orig_nl, _ = _yosys_mod_to_netlist(orig_mod)
    cand_good_aig = tmp_path / "stitch_good.aig"
    cand_bad_aig = tmp_path / "stitch_bad.aig"
    cand_good_nl = lower_text(cand_good, cand_good_aig, 15.0)
    cand_bad_nl = lower_text(cand_bad, cand_bad_aig, 15.0)
    strat = {"schema": "netx.proof_strategy.v1", "cuts": [{"name": "cnt", "candidate_signal": "cnt"}]}

    res_good = execute_strategy(orig_nl, cand_good_nl, cand_good, None, cand_good_aig, strat, 30.0)
    assert res_good["status"] == "proved", res_good
    rc = res_good["residual_check"]
    assert rc["residual_leaked_orig_pis"], "expected bypass shortcut to leak original PIs in free-cut view"
    assert rc["stitched_fallback"]["status"] == "proved", rc
    assert "counterexample" not in rc and "failing_outputs" not in rc, rc
    assert res_good["outputs"][0]["method"].startswith("same-cone-cut-stitching("), res_good["outputs"]

    # Soundness check: buggy downstream comparator must NEVER be proved; stitched fallback must refute with real CEX!
    res_bad = execute_strategy(orig_nl, cand_bad_nl, cand_bad, None, cand_bad_aig, strat, 30.0)
    assert res_bad["status"] != "proved", res_bad
    sf = res_bad["residual_check"]["stitched_fallback"]
    assert sf["status"] == "refuted" and sf.get("counterexample"), sf
    cex_a = int(sf["counterexample"]["A"])
    assert bin(cex_a).count("1") == 4, f"expected popcount(A)==4 counterexample, got {cex_a:#x}"


def test_mcp_async_nonblocking_cancellation_and_recover_default_120s(tmp_path):
    """MCP long-running calls run non-blocking with progress/cancellation and recover_rtl defaults to 120s."""
    import asyncio
    import json
    import threading
    import time
    import anyio
    from netx.server.mcp import _build_mcp_logger, _run_with_progress, create_server

    ws = tmp_path / "ws"
    srv = create_server(workspace=str(ws), allow_export_to_path=True, max_concurrent_proofs=2)

    async def _check():
        tools = {t.name: t for t in await srv.list_tools()}
        # Context injection must stay hidden from LLM tool schemas
        for nm in ("open_target", "audit_rtl_cost", "check_rtl", "check_rtl_rewrite", "recover_rtl", "invoke", "invoke_batch"):
            assert "ctx" not in tools[nm].inputSchema.get("properties", {}), nm
        # recover_rtl default tightened to mode='portfolio', timeout=60s
        rec_props = tools["recover_rtl"].inputSchema["properties"]
        assert rec_props["mode"]["default"] == "portfolio", rec_props
        assert rec_props["timeout"]["default"] == 90.0, rec_props

        # check_environment exposes live mcp_server metadata & rotating server log path
        env_res = await srv.call_tool("check_environment", {})
        env_raw = env_res[0] if isinstance(env_res, tuple) else env_res
        env_json = json.loads(env_raw[0].text)
        mcp_meta = env_json.get("mcp_server") or {}
        assert mcp_meta.get("max_concurrent_proofs") == 2 and mcp_meta.get("active_proofs") == 0
        assert mcp_meta.get("log_path") == str((ws / "mcp-server.log").resolve())
        assert (ws / "mcp-server.log").is_file()
        assert "startup pid=" in (ws / "mcp-server.log").read_text(encoding="utf-8")

        # Verify _run_with_progress sends progress heartbeats, never blocks sibling tasks, and sets cancel_event on cancel
        progress_events = []

        class _FakeCtx:
            async def report_progress(self, progress, total=None, message=None):
                progress_events.append((progress, total, message))

        seen_cancel = []
        sibling_ran = False
        log, _ = _build_mcp_logger(ws)

        def _slow_job(ce):
            seen_cancel.append(ce)
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not ce.is_set():
                time.sleep(0.02)
            return "cancelled" if ce.is_set() else "finished"

        async def _cancel_test():
            nonlocal sibling_ran
            with anyio.move_on_after(0.25):
                async with anyio.create_task_group() as tg:
                    async def _fast_sibling():
                        nonlocal sibling_ran
                        await anyio.sleep(0.05)
                        sibling_ran = True
                    tg.start_soon(_fast_sibling)
                    await _run_with_progress(_FakeCtx(), "slow", 10.0, _slow_job, heartbeat_s=0.08, logger=log)

        await _cancel_test()
        assert sibling_ran is True
        assert seen_cancel and seen_cancel[0].is_set(), "cancel_event must be set immediately on client cancellation"
        assert len(progress_events) >= 1, f"expected >=1 heartbeat, got {progress_events}"

        # Verify heavy-proof CapacityLimiter bounds concurrency to 2, never blocks light calls,
        # and cancels queued calls without starting them.
        limiter = anyio.CapacityLimiter(2)
        lock = threading.Lock()
        active = 0
        peak = 0
        queued_cancelled_ran = False
        light_while_full = False

        def _bounded_heavy(ce):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                time.sleep(0.18)
                return {"status": "proved", "evidence_id": "abcdef1234567890"}
            finally:
                with lock:
                    active -= 1

        def _should_never_run(ce):
            nonlocal queued_cancelled_ran
            queued_cancelled_ran = True
            return {"status": "observed"}

        async def _run_heavy(idx):
            await _run_with_progress(None, f"heavy-{idx}", 10.0, _bounded_heavy, limiter=limiter, logger=log)

        async def _limiter_test():
            nonlocal light_while_full
            async with anyio.create_task_group() as tg:
                for i in range(4):
                    tg.start_soon(_run_heavy, i)

                async def _light_probe():
                    nonlocal light_while_full
                    await anyio.sleep(0.05)
                    t0 = time.monotonic()
                    res = await _run_with_progress(None, "light", 10.0, lambda _ce: {"status": "observed"}, limiter=None, logger=log)
                    light_while_full = (res["status"] == "observed" and (time.monotonic() - t0) < 0.12)

                async def _queued_cancel():
                    await anyio.sleep(0.03)
                    with anyio.move_on_after(0.05):
                        await _run_with_progress(None, "queued-victim", 10.0, _should_never_run, limiter=limiter, logger=log)

                tg.start_soon(_light_probe)
                tg.start_soon(_queued_cancel)

        await _limiter_test()
        assert peak <= 2, f"expected peak concurrent heavy proofs <= 2, got {peak}"
        assert light_while_full is True, "light call must not block behind saturated heavy-proof slots"
        assert queued_cancelled_ran is False, "queued call cancelled before slot acquisition must never start"

        # Regular ValueError from worker must propagate directly (not wrapped in ExceptionGroup)
        try:
            await _run_with_progress(None, "err", 5.0, lambda _ce: (_ for _ in ()).throw(ValueError("boom")), logger=log)
            assert False, "expected ValueError"
        except ValueError as exc:
            assert "boom" in str(exc)

        log_text = (ws / "mcp-server.log").read_text(encoding="utf-8")
        assert "call_start" in log_text and "call_done" in log_text and "call_cancelled" in log_text and "call_error" in log_text
        assert "queue_acquired" in log_text

    asyncio.run(_check())


def test_mcp_background_jobs_poll_cancel_sync_wait_cap_and_dsh_env(tmp_path):
    """MCP async background jobs support explicit background=True, sync_wait_cap_s auto-detach, poll_job, cancel_job, and DSH 45s env default."""
    import asyncio
    import json
    import os
    import sys
    import threading
    import time
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.server.mcp import _JobManager, _build_mcp_logger
    from netx.server.setup_agent import apply_agent_setup

    # 1. DSH setup_agent must configure NETX_MCP_SYNC_WAIT_CAP_S="45" inside env:
    dsh_dir = tmp_path / ".dsh"
    (dsh_dir / "desktop").mkdir(parents=True)
    res_dsh = apply_agent_setup("dsh", scope="user", dsh_dir=str(dsh_dir), install=True)
    dsh_yml = Path(res_dsh["mcp_config_path"]).read_text(encoding="utf-8")
    assert 'NETX_MCP_SYNC_WAIT_CAP_S: "45"' in dsh_yml

    # 2. Direct _JobManager unit test: auto-detach on wait_s, poll completion, list, cancel
    ws = tmp_path / "jm_ws"
    ws.mkdir()
    log, _ = _build_mcp_logger(ws)
    jm = _JobManager(2, logger=log)

    async def _check_jm():
        gate = threading.Event()

        def _slow_job(ce):
            gate.wait(timeout=5.0)
            if ce.is_set():
                return {"status": "unknown"}
            return {"status": "proved", "evidence_id": "1234567890abcdef" * 4}

        job = jm.submit("check_rtl", "sess1", 60.0, _slow_job, heavy=True)
        pending = await jm.wait_for(job, None, wait_s=0.12, cancel_on_abort=True)
        assert pending["status"] == "pending" and pending["job_id"] == job.job_id
        assert "poll_job" in pending["hint"]
        assert not job.cancel_event.is_set()

        snaps = jm.list_snapshots()
        assert any(s["job_id"] == job.job_id and s["status"] == "pending" for s in snaps)

        gate.set()
        done = await jm.wait_for(job, None, wait_s=5.0, cancel_on_abort=False)
        assert done["status"] == "proved"

        # Cancel a running job cleanly
        saw_cancel = threading.Event()

        def _cancellable(ce):
            if ce.wait(timeout=5.0):
                saw_cancel.set()
            return {"status": "unknown"}

        job2 = jm.submit("check_rtl", "sess1", 60.0, _cancellable, heavy=True)
        await asyncio.sleep(0.05)
        csnap = jm.cancel(job2.job_id)
        assert csnap["job_id"] == job2.job_id
        assert saw_cancel.wait(timeout=2.0), "cancel_event was not delivered to running job"
        final2 = await jm.wait_for(job2, None, wait_s=2.0, cancel_on_abort=False)
        assert final2["status"] == "cancelled"

    asyncio.run(_check_jm())

    # 3. End-to-end stdio MCP server with background=True + poll_job + NETX_MCP_SYNC_WAIT_CAP_S
    orig_p = tmp_path / "orig.v"
    cand_p = tmp_path / "cand.v"
    orig_p.write_text("module top(a,b,y); input a,b; output y; xor(y,a,b); endmodule\n")
    cand_p.write_text("module top(input a,b, output y); assign y = a ^ b; endmodule\n")

    mcp_env = dict(
        os.environ,
        NETX_WORKSPACE=str(tmp_path / "stdio_ws"),
        NETX_MCP_SYNC_WAIT_CAP_S="45",
    )

    def _val(reply):
        assert not reply.isError, str(reply.content)
        return reply.structuredContent or json.loads(reply.content[0].text)

    async def _stdio_jobs():
        params = StdioServerParameters(command=sys.executable, args=["-m", "netx.server.mcp"], env=mcp_env)
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                tools = {t.name for t in (await client.list_tools()).tools}
                assert {"poll_job", "cancel_job"} <= tools

                env_info = _val(await client.call_tool("check_environment", {}))
                assert env_info["mcp_server"]["sync_wait_cap_s"] == 45.0

                opened = _val(await client.call_tool("open_target", {"path": str(orig_p)}))
                sid = opened["session_id"]

                bg = _val(await client.call_tool("check_rtl", {
                    "session_id": sid,
                    "verilog_path": str(cand_p),
                    "background": True,
                }))
                assert bg["status"] in ("pending", "done") and "job_id" in bg
                jid = bg["job_id"]

                listed = _val(await client.call_tool("poll_job", {}))
                assert any(j["job_id"] == jid for j in listed["jobs"])

                polled = _val(await client.call_tool("poll_job", {"job_id": jid, "wait_seconds": 30.0}))
                assert polled["status"] == "proved", polled

    asyncio.run(_stdio_jobs())


def test_strategy_proved_const_cut_bits_disconnect_pis_and_export_invariants(tmp_path):
    """Formally proved constant bits on a cut disconnect upstream PIs and keep Assume-Guarantee invariants active."""
    from netx.circuit.netlist import Netlist, Word
    from netx.verify.telemetry import _yosys_mod_to_netlist, elaborate_word_frontier_gates

    # Build an original netlist where 5-bit cut `cnt` holds popcount(A[2:0]) in bits [1:0]
    # and gate-driven constant-0 nets `(A[0] & ~A[0])`, `(A[1] & ~A[1])`, `(A[2] & ~A[2])` in bits [4:2].
    # Downstream output `y` depends on ALL 5 bits of `cnt`, so skipping constant bits would leak A[2:0]!
    nl = Netlist("orig_const_cut")
    a_bits = [nl.new_net(f"A[{i}]") for i in range(3)]
    nl.pis = list(a_bits)
    nl.in_words = [Word("A", list(a_bits), True)]

    def _gate(kind, *ins, name=None):
        out = nl.new_net(name)
        nl.add_gate(kind, out, ins)
        return out

    # popcount(A[2:0]) -> s0, c1
    x01 = _gate("xor", a_bits[0], a_bits[1])
    s0 = _gate("xor", x01, a_bits[2], name="cnt[0]")
    ab = _gate("and", a_bits[0], a_bits[1])
    ac = _gate("and", a_bits[0], a_bits[2])
    bc = _gate("and", a_bits[1], a_bits[2])
    ab_ac = _gate("or", ab, ac)
    c1 = _gate("or", ab_ac, bc, name="cnt[1]")
    # Gate-driven constant-0 high bits (depend structurally on A[0..2], never folded to const0!)
    z_bits = []
    for i in range(3):
        na = _gate("not", a_bits[i])
        z_bits.append(_gate("and", a_bits[i], na, name=f"cnt[{i+2}]"))
    cnt_bits = [s0, c1] + z_bits
    # Downstream uses all 5 bits: y = (cnt >= 2) == c1 | cnt[2] | cnt[3] | cnt[4]
    hi_or1 = _gate("or", z_bits[0], z_bits[1])
    hi_or2 = _gate("or", hi_or1, z_bits[2])
    y_out = _gate("or", c1, hi_or2, name="y")
    nl.pos = [y_out]
    nl.out_words = [Word("y", [y_out], False)]

    cand_good = (
        "module top(input [2:0] A, output y);\n"
        "  wire [4:0] cnt = {3'b0, A[0]} + {3'b0, A[1]} + {3'b0, A[2]};\n"
        "  assign y = (cnt >= 5'd2);\n"
        "endmodule\n"
    )
    cand_bad = (
        "module top(input [2:0] A, output y);\n"
        "  wire [4:0] cnt = {3'b0, A[0]} + {3'b0, A[1]} + {3'b0, A[2]};\n"
        "  assign y = (cnt >= 5'd3);\n"
        "endmodule\n"
    )
    good_aig = tmp_path / "const_cut_good.aig"
    bad_aig = tmp_path / "const_cut_bad.aig"
    cand_good_nl = lower_text(cand_good, good_aig, 15.0)
    cand_bad_nl = lower_text(cand_bad, bad_aig, 15.0)

    strat = {
        "schema": "netx.proof_strategy.v1",
        "cuts": [{
            "name": "cnt",
            "candidate_signal": "cnt",
            "original_nets": ["cnt[0]", "cnt[1]", "cnt[2]", "cnt[3]", "cnt[4]"],
            "invariant": "cnt <= 5'd3",
        }],
    }
    res_good = execute_strategy(nl, cand_good_nl, cand_good, None, good_aig, strat, 30.0)
    assert res_good["status"] == "proved", res_good
    c0 = res_good["cuts"][0]
    assert c0["status"] == "proved" and c0["invariant_status"] == "proved", c0
    assert c0.get("proved_const_bits", 0) == 3, c0
    assert "invariant_downstream_note" not in c0, c0
    assert "stitched_fallback" not in res_good["residual_check"], "proved const bits should disconnect A without fallback"

    # Soundness: buggy downstream comparator must NEVER prove
    res_bad = execute_strategy(nl, cand_bad_nl, cand_bad, None, bad_aig, strat, 30.0)
    assert res_bad["status"] != "proved", res_bad

    # Soundness: gate-driven rare-1 signal (16-input AND, 0 on all 256 random sim patterns) must NEVER be promoted to constant!
    rare_v = (
        "module top(input [15:0] X, output y);\n"
        "  wire [1:0] w = {&X, X[0] ^ X[1]};\n"
        "  assign y = w[1] | w[0];\n"
        "endmodule\n"
    )
    rare_mod = elaborate_word_frontier_gates(rare_v, 15.0, keep_wires=["w"])
    assert rare_mod is not None
    rare_orig_nl, _ = _yosys_mod_to_netlist(rare_mod)
    rare_cand_wrong = (
        "module top(input [15:0] X, output y);\n"
        "  wire [1:0] w = {&X, X[0] ^ X[1]};\n"
        "  assign y = w[0];\n"
        "endmodule\n"
    )
    rare_aig = tmp_path / "rare_wrong.aig"
    rare_cand_nl = lower_text(rare_cand_wrong, rare_aig, 15.0)
    rare_strat = {"schema": "netx.proof_strategy.v1", "cuts": [{"name": "w", "candidate_signal": "w"}]}
    res_rare = execute_strategy(rare_orig_nl, rare_cand_nl, rare_cand_wrong, None, rare_aig, rare_strat, 20.0)
    assert res_rare["status"] != "proved", res_rare
    assert res_rare["cuts"][0].get("proved_const_bits", 0) == 0, res_rare


def test_strategy_cuts_cap_512_and_stitching_budget_reserve_below_half_gates(tmp_path, monkeypatch):
    """Cut limit allows up to 512 cuts / 256 inputs; stitching budget reservation fires even when o_res < len(orig)//2."""
    from netx.contracts.strategy import validate_strategy
    from netx.circuit.netlist import Netlist, Word
    from netx.verify import strategy as strat_mod

    # 1. Schema validation bounds
    ok_200 = {"schema": "netx.proof_strategy.v1", "cuts": [{"name": f"c{i}", "candidate_signal": f"s{i}"} for i in range(200)]}
    validate_strategy(ok_200)
    ok_512 = {"schema": "netx.proof_strategy.v1", "cuts": [{"name": f"c{i}", "candidate_signal": f"s{i}"} for i in range(512)]}
    validate_strategy(ok_512)
    with pytest.raises(ValueError, match="512"):
        validate_strategy({"schema": "netx.proof_strategy.v1", "cuts": [{"name": f"c{i}", "candidate_signal": f"s{i}"} for i in range(513)]})

    # 2. Stitching budget reservation when 200 < len(o_res.gates) < len(orig.gates) // 2
    # Construct orig with ~600 upstream gates feeding cut `c0`, and ~220 downstream gates reading `c0` + leaked PI `A[0]`.
    def _g(nl_obj, kind, *ins, name=None):
        o = nl_obj.new_net(name)
        nl_obj.add_gate(kind, o, ins)
        return o

    orig = Netlist("orig_big_upstream")
    a = [orig.new_net(f"A[{i}]") for i in range(4)]
    orig.pis = list(a)
    orig.in_words = [Word("A", list(a), True)]
    cur = a[0]
    for _ in range(300):
        t = _g(orig, "not", cur)
        cur = _g(orig, "not", t)
    cut_bit = _g(orig, "xor", cur, a[1], name="c0")
    # Downstream: ~220 gates depending on cut_bit and leaked PI a[0] (bypassing cut_bit!)
    d = _g(orig, "xor", cut_bit, a[0])
    for _ in range(110):
        t = _g(orig, "not", d)
        d = _g(orig, "not", t)
    y = _g(orig, "xor", d, a[0], name="y")
    orig.pos = [y]
    orig.out_words = [Word("y", [y], False)]
    assert len(orig.gates) > 800

    cand_v = (
        "module top(input [3:0] A, output y);\n"
        "  wire c0 = A[0] ^ A[1];\n"
        "  assign y = c0;\n"
        "endmodule\n"
    )
    cand_aig = tmp_path / "stitch_budget_cand.aig"
    cand_nl = lower_text(cand_v, cand_aig, 10.0)

    seen_timeouts: list[tuple[str, float]] = []
    real_prove = strat_mod._prove_local_obligation

    def _spy_prove(ov, cv, timeout, **kw):
        # Identify free-cut residual vs stitched fallback by input words
        has_cut_in = any(w.name.startswith("__cut_") for w in ov.in_words)
        if has_cut_in and len(ov.gates) > 200:
            seen_timeouts.append(("free_residual", float(timeout)))
            return {"status": "unknown", "method": "spy-timeout", "reason": "forced timeout", "seconds": 0.01}
        tag = "cut" if (len(ov.out_words) == 1 and ov.out_words[0].name == "c0") else "stitched"
        seen_timeouts.append((tag, float(timeout)))
        return real_prove(ov, cv, timeout, **kw)

    monkeypatch.setattr(strat_mod, "_prove_local_obligation", _spy_prove)
    strat = {
        "schema": "netx.proof_strategy.v1",
        "cuts": [{"name": "c0", "candidate_signal": "c0", "original_nets": ["c0"]}],
    }
    res = execute_strategy(orig, cand_nl, cand_v, None, cand_aig, strat, 60.0)
    assert res["status"] == "proved", res
    free_tos = [to for tag, to in seen_timeouts if tag == "free_residual"]
    stitch_tos = [to for tag, to in seen_timeouts if tag == "stitched"]
    assert free_tos and free_tos[0] <= 10.01, f"expected free_residual budget capped <=10s, got {seen_timeouts}"
    assert stitch_tos and stitch_tos[0] > 30.0, f"expected stitched_fallback to retain >30s budget, got {seen_timeouts}"


def test_check_rewrite_skips_bitwuzla_on_large_rtl_sources(tmp_path, monkeypatch):
    """check_rewrite must skip bitwuzla_rtl_equiv when baseline or candidate RTL exceeds 128 KB."""
    import time
    from netx.api.session import Session
    from netx.providers.rtl_artifact import check_artifact, check_rewrite
    from netx.verify import bridge as bridge_mod

    orig_p = tmp_path / "orig.v"
    orig_p.write_text(
        "module top(a,b,y); input [3:0] a,b; output [3:0] y;\n"
        "  xor(y[0], a[0], b[0]); xor(y[1], a[1], b[1]);\n"
        "  xor(y[2], a[2], b[2]); xor(y[3], a[3], b[3]);\n"
        "endmodule\n"
    )
    s = Session(str(orig_p))
    pad = "// " + ("x" * 95) + "\n"
    big_base = (pad * 1400) + "module top(input [3:0] a,b, output [3:0] y); assign y = a ^ b; endmodule\n"
    big_cand = (pad * 1400) + "module top(input [3:0] a,b, output [3:0] y); assign y = b ^ a; endmodule\n"
    assert len(big_base) > 128_000 and len(big_cand) > 128_000

    base_res = check_artifact(s, big_base)
    assert base_res["status"] == "proved", base_res
    baseline = {
        "evidence_id": "a" * 64,
        "revision": 1,
        "artifact_sha256": base_res["artifact_proof"]["artifact_sha256"],
        "source_sha256": base_res["original_source_sha256"],
        "legal_domain": {},
        "verilog": big_base,
    }

    def _forbid_bitwuzla(*a, **k):
        raise AssertionError("bitwuzla_rtl_equiv must be skipped for >128 KB RTL sources")

    # Also force eps_prove_pair to return unknown so we actually reach the bitwuzla guard line
    from netx.verify import kernel as kernel_mod
    monkeypatch.setattr(bridge_mod, "bitwuzla_rtl_equiv", _forbid_bitwuzla)
    monkeypatch.setattr(kernel_mod, "eps_prove_pair", lambda *a, **k: {"status": "unknown", "reason": "skipped"})

    rw = check_rewrite(s, baseline, big_cand, abc_timeout=15.0, deadline_monotonic=time.monotonic() + 25.0)
    assert rw["status"] == "proved", rw


def test_presentation_helpful_field_errors_and_cli_args_file_verilog_path(tmp_path, capsys):
    """presentation.result_field gives actionable key/prefix hints; CLI supports --args-file and verilog_path."""
    import json
    from netx.application.presentation import result_field
    from netx.cli import main as cli_main

    sample = {"status": "proved", "artifact_proof": {"outputs": [{"po": "y"}]}}
    with pytest.raises(ValueError, match="unknown result field") as e1:
        result_field(sample, "missing_key")
    assert "artifact_proof" in str(e1.value) and "available keys" in str(e1.value)

    with pytest.raises(ValueError, match="unknown result pointer") as e2:
        result_field(sample, "/result/artifact_proof")
    assert 'omit the leading "/result" prefix' in str(e2.value) and "artifact_proof" in str(e2.value)

    with pytest.raises(ValueError, match="unknown result pointer") as e3:
        result_field(sample, "/artifact_proof/outputs/9")
    assert "expected integer index 0..0" in str(e3.value)

    # CLI --args-file + verilog_path expansion
    ws = tmp_path / "cli_ws"
    orig_p = tmp_path / "orig.v"
    cand_p = tmp_path / "cand.v"
    args_p = tmp_path / "args.json"
    orig_p.write_text("module top(a,b,y); input a,b; output y; xor(y,a,b); endmodule\n")
    cand_p.write_text("module top(input a,b, output y); assign y = a ^ b; endmodule\n")
    args_p.write_text(json.dumps({"verilog_path": str(cand_p)}), encoding="utf-8")

    assert cli_main(["--workspace", str(ws), "open", str(orig_p)]) == 0
    opened = json.loads(capsys.readouterr().out)
    sid = opened["session_id"]

    assert cli_main(["--workspace", str(ws), "call", sid, "audit_cost", "--args-file", str(args_p)]) == 0
    audited = json.loads(capsys.readouterr().out)
    assert audited["status"] == "observed" and isinstance(audited["result"]["candidate_cost"], int)

    assert cli_main(["--workspace", str(ws), "call", sid, "check_artifact", "--args-file", str(args_p)]) == 0
    proved = json.loads(capsys.readouterr().out)
    assert proved["status"] == "proved", proved

    # Conflicting --args + --args-file must fail closed
    assert cli_main(["--workspace", str(ws), "call", sid, "audit_cost", "--args", "{}", "--args-file", str(args_p)]) == 1
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["status"] == "error" and "--args-file" in err_out["reason"]

    # Conflicting verilog + verilog_path must fail closed
    bad_args = tmp_path / "bad_args.json"
    bad_args.write_text(json.dumps({"verilog": "module top; endmodule", "verilog_path": str(cand_p)}), encoding="utf-8")
    assert cli_main(["--workspace", str(ws), "call", sid, "audit_cost", "--args-file", str(bad_args)]) == 1
    err_out2 = json.loads(capsys.readouterr().out)
    assert err_out2["status"] == "error" and "verilog_path" in err_out2["reason"]


def test_core_mcp_toolset_protected_export_and_overview_topology(tmp_path):
    """Verify 10-tool core MCP surface, legacy op hiding, protected export_artifact(path=...), and overview topology."""
    import asyncio
    import hashlib
    import inspect
    import json
    from netx.server.mcp import create_server

    ws = tmp_path / "ws"
    srv_core = create_server(workspace=str(ws), allow_export_to_path=True, toolset="core")
    core_names = {t.name for t in asyncio.run(srv_core.list_tools())}
    assert core_names == {
        "open_target",
        "recover_rtl",
        "check_rtl",
        "check_rtl_rewrite",
        "audit_rtl_cost",
        "export_artifact",
        "inspect_evidence",
        "poll_job",
        "cancel_job",
        "solve_eco",
    }

    srv_full = create_server(workspace=str(ws), allow_export_to_path=True, toolset="full")
    full_names = {t.name for t in asyncio.run(srv_full.list_tools())}
    assert core_names < full_names
    assert {"invoke", "operations", "list_unknowns"} <= full_names

    # Verify recover_rtl defaults to portfolio / 90s
    rec_tool = srv_core._tool_manager.get_tool("recover_rtl")
    sig = inspect.signature(rec_tool.fn)
    assert sig.parameters["mode"].default == "portfolio"
    assert sig.parameters["timeout"].default == 90.0

    # Flat primitive-gate 4-bit ripple-carry adder (parsed directly by Session)
    prim_p = tmp_path / "top_primitive.v"
    prim_p.write_text(
        "module top(a, b, y);\n"
        "  input [3:0] a, b;\n"
        "  output [4:0] y;\n"
        "  wire c1, c2, c3, p1, p2, p3, g1a, g1b, g2a, g2b, g3a, g3b;\n"
        "  xor(y[0], a[0], b[0]);\n"
        "  and(c1, a[0], b[0]);\n"
        "  xor(p1, a[1], b[1]);\n"
        "  xor(y[1], p1, c1);\n"
        "  and(g1a, a[1], b[1]);\n"
        "  and(g1b, p1, c1);\n"
        "  or(c2, g1a, g1b);\n"
        "  xor(p2, a[2], b[2]);\n"
        "  xor(y[2], p2, c2);\n"
        "  and(g2a, a[2], b[2]);\n"
        "  and(g2b, p2, c2);\n"
        "  or(c3, g2a, g2b);\n"
        "  xor(p3, a[3], b[3]);\n"
        "  xor(y[3], p3, c3);\n"
        "  and(g3a, a[3], b[3]);\n"
        "  and(g3b, p3, c3);\n"
        "  or(y[4], g3a, g3b);\n"
        "endmodule\n"
    )

    def _call(srv, name, args):
        raw = asyncio.run(srv.call_tool(name, args))
        blocks = raw[0] if isinstance(raw, tuple) else raw
        return json.loads(blocks[0].text)

    opened = _call(srv_core, "open_target", {"path": str(prim_p), "task": "reverse"})
    sid = opened["session_id"]
    ov = opened["result"]
    assert ov["max_depth"] >= 4
    assert isinstance(ov["gate_histogram"], dict) and sum(ov["gate_histogram"].values()) == ov["gates"]

    # Legacy op hiding in full server's operations (consistent between summary=True and summary=False)
    ops_default = _call(srv_full, "operations", {"session_id": sid, "summary": True})
    ops_default_full = _call(srv_full, "operations", {"session_id": sid})
    assert "rewrite" not in ops_default and set(ops_default.keys()) == set(ops_default_full.keys())
    ops_all = _call(srv_full, "operations", {"session_id": sid, "summary": True, "include_legacy": True})
    assert "rewrite" in ops_all and set(ops_default.keys()) < set(ops_all.keys())

    # Check cheap proved RTL + export to explicit filename recovered.v
    cheap_rtl = "module top(input [3:0] a, input [3:0] b, output [4:0] y);\n  assign y = a + b;\nendmodule\n"
    costly_rtl = (
        "module top(input [3:0] a, input [3:0] b, output [4:0] y);\n"
        "  wire [4:0] t1 = ({1'b0, a} + {1'b0, b}) ^ 5'd0;\n"
        "  assign y = t1;\n"
        "endmodule\n"
    )
    bad_rtl = "module top(input [3:0] a, input [3:0] b, output [4:0] y);\n  assign y = a ^ b;\nendmodule\n"
    p_cheap = _call(srv_core, "check_rtl", {"session_id": sid, "verilog": cheap_rtl})
    assert p_cheap["status"] == "proved"
    sha_cheap = hashlib.sha256(cheap_rtl.encode()).hexdigest()
    out_file = tmp_path / "out_dir" / "recovered.v"
    exp_res = _call(
        srv_core,
        "export_artifact",
        {"session_id": sid, "evidence_id": p_cheap["evidence_id"], "artifact_sha256": sha_cheap, "path": str(out_file)},
    )
    assert out_file.is_file() and out_file.read_text() == cheap_rtl
    assert "recovered.v" in exp_res["files"]

    # Protected export refuses to overwrite proved file with higher-cost proved or unproved artifact
    p_costly = _call(srv_core, "check_rtl", {"session_id": sid, "verilog": costly_rtl})
    assert p_costly["status"] == "proved"
    sha_costly = hashlib.sha256(costly_rtl.encode()).hexdigest()
    with pytest.raises(Exception, match="refusing to overwrite lower-cost proved"):
        _call(
            srv_core,
            "export_artifact",
            {"session_id": sid, "evidence_id": p_costly["evidence_id"], "artifact_sha256": sha_costly, "path": str(out_file)},
        )
    assert out_file.read_text() == cheap_rtl

    p_bad = _call(srv_core, "check_rtl", {"session_id": sid, "verilog": bad_rtl, "sim_only": True})
    assert p_bad["status"] == "refuted"
    sha_bad = hashlib.sha256(bad_rtl.encode()).hexdigest()
    with pytest.raises(Exception, match="refusing to overwrite proved"):
        _call(
            srv_core,
            "export_artifact",
            {"session_id": sid, "evidence_id": p_bad["evidence_id"], "artifact_sha256": sha_bad, "path": str(out_file)},
        )
    assert out_file.read_text() == cheap_rtl


def test_auto_poly_sca_effective_bitwidth_and_native_extra_pos(tmp_path):
    """Verify effective bit-width auto-cut in auto_poly_sca_prove (sound + refutes high-bit bugs) and native extra_pos sim."""
    import numpy as np
    from netx.verify.elaborate import sim_netlist
    from netx.verify.kernel import auto_poly_sca_prove
    from netx.verify.rtl_text import lower_text

    # 3*a + 5*b + 7*c over 8-bit inputs fits in 12 bits (max 15*255 = 3825 < 4096), zero-extended into 20 bits!
    ref_v = (
        "module top(input [7:0] a, input [7:0] b, input [7:0] c, output [19:0] y);\n"
        "  assign y = 4'd3 * a + 4'd5 * b + 4'd7 * c;\n"
        "endmodule\n"
    )
    cand_bad_hi = (
        "module top(input [7:0] a, input [7:0] b, input [7:0] c, output [19:0] y);\n"
        "  assign y = (4'd3 * a + 4'd5 * b + 4'd7 * c) | (20'd1 << 12);\n"
        "endmodule\n"
    )
    orig = lower_text(ref_v, tmp_path / "orig.aig", 15.0)
    cand_ok = lower_text(ref_v, tmp_path / "cand_ok.aig", 15.0)
    cand_bad = lower_text(cand_bad_hi, tmp_path / "cand_bad.aig", 15.0)

    res_ok = auto_poly_sca_prove(orig, ref_v, 15.0, cand=cand_ok)
    assert res_ok is not None and res_ok["status"] == "proved", res_ok
    assert res_ok["outputs"][0]["effective_width"] == 12
    assert "auto-poly-sca-effwidth" in res_ok["outputs"][0]["method"]

    # High-bit mutant must NEVER be proved
    res_bad = auto_poly_sca_prove(orig, cand_bad_hi, 10.0, cand=cand_bad)
    assert res_bad is None or res_bad["status"] != "proved", res_bad

    # Native sim_netlist with extra_pos matches pure-Python fallback bit-for-bit
    in_vals = {"a": [0, 1, 7, 255, 13], "b": [0, 2, 9, 255, 42], "c": [0, 3, 11, 255, 99]}
    extra = [g.out for g in orig.gates[:16]]
    v_nat = sim_netlist(orig, in_vals, 1, extra_pos=extra, prefer_native=True)
    v_py = sim_netlist(orig, in_vals, 1, extra_pos=extra, prefer_native=False)
    for nid in extra + list(orig.pos):
        assert np.array_equal(v_nat[nid], v_py[nid]), f"mismatch at net {nid}"


def test_sca_prove_effwidth_and_adaptive_dcec_fallback(tmp_path, monkeypatch):
    """Verify sca.prove effective bit-width auto-cut (unsigned + signed + sound refutation) and adaptive dcec fallback."""
    from netx.expr import ast
    from netx.verify import kernel as kernel_mod, sca, scoped_polynomial
    from netx.verify.rtl_text import lower_text

    # Force sca.prove past scoped_polynomial to directly exercise the Arisca effwidth cut path
    monkeypatch.setattr(scoped_polynomial, "prove", lambda *args, **kwargs: {"status": "unknown"})

    # 1. Unsigned zero-extended polynomial in sca.prove
    u_v = (
        "module top(input [7:0] a, input [7:0] b, input [7:0] c, output [19:0] y);\n"
        "  assign y = 4'd3 * a + 4'd5 * b + 4'd7 * c;\n"
        "endmodule\n"
    )
    u_bad_v = (
        "module top(input [7:0] a, input [7:0] b, input [7:0] c, output [19:0] y);\n"
        "  assign y = (4'd3 * a + 4'd5 * b + 4'd7 * c) | (20'd1 << 12);\n"
        "endmodule\n"
    )
    u_expr = ast.Add(
        ast.Add(ast.Mul(ast.Const(3), ast.Var("a")), ast.Mul(ast.Const(5), ast.Var("b"))),
        ast.Mul(ast.Const(7), ast.Var("c")),
    )
    u_orig = lower_text(u_v, tmp_path / "u_orig.aig", 15.0)
    u_bad = lower_text(u_bad_v, tmp_path / "u_bad.aig", 15.0)
    meth_u = sca.prove(u_orig, u_orig.out_words[0], u_expr, set(), 15.0)
    assert meth_u is not None and "effwidth(12/20)" in meth_u, meth_u
    assert sca.prove(u_bad, u_bad.out_words[0], u_expr, set(), 10.0) is None

    # 2. Signed sign-extended polynomial in sca.prove
    s_v = (
        "module top(input signed [7:0] a, input signed [7:0] b, output signed [15:0] y);\n"
        "  assign y = a - b;\n"
        "endmodule\n"
    )
    s_orig = lower_text(s_v, tmp_path / "s_orig.aig", 15.0)
    s_expr = ast.Sub(ast.Var("a"), ast.Var("b"))
    meth_s = sca.prove(s_orig, s_orig.out_words[0], s_expr, {"a", "b"}, 15.0)
    assert meth_s is not None and "effwidth(9/16)" in meth_s, meth_s

    # 3. adaptive_cec_prove falls back to ABC dcec when direct cec times out (both equiv and cex)
    a_v = "module top(input [3:0] a, input [3:0] b, output [4:0] y); assign y = a + b; endmodule\n"
    b_v = "module top(input [3:0] a, input [3:0] b, output [4:0] y); assign y = b + a; endmodule\n"
    c_v = "module top(input [3:0] a, input [3:0] b, output [4:0] y); assign y = a ^ b; endmodule\n"
    a_aig, b_aig, c_aig = tmp_path / "a.aig", tmp_path / "b.aig", tmp_path / "c.aig"
    a_nl = lower_text(a_v, a_aig, 10.0)
    b_nl = lower_text(b_v, b_aig, 10.0)
    c_nl = lower_text(c_v, c_aig, 10.0)

    monkeypatch.setattr(kernel_mod, "_abc_run_cec", lambda *args, **kwargs: ("presumed", "forced timeout"))
    eq_res = kernel_mod.adaptive_cec_prove(a_nl, b_nl, a_aig, b_aig, 30.0)
    assert eq_res["status"] == "proved" and eq_res["method"] == "direct-whole-aig-dcec", eq_res

    neq_res = kernel_mod.adaptive_cec_prove(a_nl, c_nl, a_aig, c_aig, 30.0)
    assert neq_res["status"] == "refuted" and neq_res["method"] == "direct-whole-aig-dcec", neq_res
    assert isinstance(neq_res.get("counterexample"), dict) and set(neq_res["counterexample"]) == {"a", "b"}, neq_res


def test_default_techmap_fallback_readonly_rebase_and_explicit_original_nets(tmp_path, monkeypatch):
    """Verify default-techmap CEC fallback, read-only ledger rebase safety, and explicit original_nets in .v cuts."""
    from netx.application.ledger import Conflict, Ledger
    from netx.application.service import Investigation
    from netx.verify import kernel as kernel_mod
    from netx.verify.rtl_text import lower_text

    # 1. Default-techmap fallback when primary fast_alu AIG times out
    a_v = "module top(input [3:0] a, input [3:0] b, output [4:0] y); assign y = a + b; endmodule\n"
    b_v = "module top(input [3:0] a, input [3:0] b, output [4:0] y); assign y = b + a; endmodule\n"
    a_aig, b_aig = tmp_path / "a.aig", tmp_path / "b.aig"
    a_nl = lower_text(a_v, a_aig, 10.0)
    b_nl = lower_text(b_v, b_aig, 10.0)
    real_run_cec = kernel_mod._abc_run_cec

    def _timeout_fast_alu(p1, p2, timeout, **kwargs):
        if Path(p2).name == "b.aig":
            return "presumed", "forced fast_alu timeout"
        return real_run_cec(p1, p2, timeout, **kwargs)

    monkeypatch.setattr(kernel_mod, "_abc_run_cec", _timeout_fast_alu)
    res_alt = kernel_mod.adaptive_cec_prove(a_nl, b_nl, a_aig, b_aig, 30.0, cand_verilog=b_v)
    assert res_alt["status"] == "proved" and res_alt["method"] == "direct-whole-aig-cec(default-techmap)", res_alt
    monkeypatch.setattr(kernel_mod, "_abc_run_cec", real_run_cec)

    # 2. Read-only rebase allows concurrent read-only commits when state_hash is unchanged,
    #    while still raising Conflict if state mutated or allow_readonly_rebase=False.
    ledger = Ledger(tmp_path / "ledger_rebase")
    ledger.create("s", {"task": "reverse", "target_digest": "d"})
    ev = {"status": "observed", "operation": "audit_cost", "result": {}}
    r1 = ledger.commit("s", 0, {"k": 1}, ev)
    assert r1["revision"] == 1
    r2 = ledger.commit("s", 1, {"k": 1}, ev, allow_readonly_rebase=True)
    assert r2["revision"] == 2
    r3 = ledger.commit("s", 1, {"k": 1}, ev, allow_readonly_rebase=True)
    assert r3["revision"] == 3
    with pytest.raises(Conflict):
        ledger.commit("s", 1, {"k": 1}, ev, allow_readonly_rebase=False)
    r4 = ledger.commit("s", 3, {"k": 2}, ev)
    assert r4["revision"] == 4
    with pytest.raises(Conflict):
        ledger.commit("s", 3, {"k": 1}, ev, allow_readonly_rebase=True)

    # 3. Explicit original_nets (with `~` polarity) resolve cleanly on primitive .v targets
    prim = tmp_path / "prim.v"
    prim.write_text(
        "module top(a, b, y);\n"
        "  input [1:0] a, b;\n"
        "  output [2:0] y;\n"
        "  wire c1, p1, g1a, g1b;\n"
        "  xor(y[0], a[0], b[0]);\n"
        "  and(c1, a[0], b[0]);\n"
        "  xor(p1, a[1], b[1]);\n"
        "  xor(y[1], p1, c1);\n"
        "  and(g1a, a[1], b[1]);\n"
        "  and(g1b, p1, c1);\n"
        "  or(y[2], g1a, g1b);\n"
        "endmodule\n"
    )
    cand = (
        "module top(input [1:0] a, input [1:0] b, output [2:0] y);\n"
        "  wire c_inv = ~(a[0] & b[0]);\n"
        "  wire c1 = ~c_inv;\n"
        "  assign y[0] = a[0] ^ b[0];\n"
        "  assign y[1] = a[1] ^ b[1] ^ c1;\n"
        "  assign y[2] = (a[1] & b[1]) | ((a[1] ^ b[1]) & c1);\n"
        "endmodule\n"
    )
    app = Investigation(tmp_path / "ws_orig_nets")
    sid = app.open({"path": str(prim), "task": "reverse"})["session_id"]
    out = app.call({
        "session_id": sid,
        "operation": "check_artifact",
        "arguments": {
            "verilog": cand,
            "abc_timeout": 15.0,
            "strategy": {
                "schema": "netx.proof_strategy.v1",
                "cuts": [{"name": "c_inv", "candidate_signal": "c_inv", "original_nets": ["~c1"]}],
            },
        },
        "timeout": 40.0,
    })
    assert out["status"] == "proved", out
    full_ev = app.ledger.evidence(out["evidence_id"])
    assert full_ev["result"]["artifact_proof"]["cuts"][0]["status"] == "proved", full_ev


def test_p0_p1_shifted_poly_cut_keep_split_sca_parallel_dag_and_omp_eps(tmp_path):
    """Regression suite for P0/P1 verifier upgrades: aliased keep_wires, general deg-2 Arisca spec,
    shifted-poly `(P>>k)+Q`, split-leaf SCA, parallel DAG waves, and OpenMP SIMD EPS."""
    from netx.verify.elaborate import elaborate_word_json
    from netx.verify.kernel import auto_poly_sca_prove
    from netx.verify.omp_eps import omp_eps_prove_pair
    from netx.verify.rtl_text import lower_text

    # 1. elaborate_word_json retains aliased cut wire names when passed via keep_wires
    alias_v = (
        "module top(input [7:0] a, input [7:0] b, input [15:0] c, output [16:0] out1);\n"
        "  wire [16:0] wide_sum = a * b + c;\n"
        "  assign out1 = wide_sum;\n"
        "endmodule\n"
    )
    wmod = elaborate_word_json(alias_v, 10.0, keep_wires=["wide_sum"])
    assert wmod is not None and "wide_sum" in wmod["netnames"], list((wmod or {}).get("netnames", {}))

    # 2. General mixed signed/unsigned multi-term degree-2 auto_poly_sca_prove
    dot_v = (
        "module top(input signed [5:0] a, input signed [5:0] b, input [5:0] c, input [5:0] d, output [13:0] y);\n"
        "  wire signed [11:0] p1 = a * b;\n"
        "  wire [11:0] p2 = c * d;\n"
        "  assign y = $signed(p1) + $signed({2'b0, p2});\n"
        "endmodule\n"
    )
    dot_nl = lower_text(dot_v, tmp_path / "dot.aig", 15.0)
    r_dot = auto_poly_sca_prove(dot_nl, dot_v, 15.0, cand=dot_nl)
    assert r_dot is not None and r_dot["status"] == "proved", r_dot

    # 3. Right-shifted polynomial output `(a * b) >> 3 + c` via shifted_wire + prove_residual_poly
    sh_v = (
        "module top(input [5:0] a, input [5:0] b, input [8:0] c, output [8:0] y);\n"
        "  wire [11:0] prod = a * b;\n"
        "  assign y = prod[11:3] + c;\n"
        "endmodule\n"
    )
    sh_nl = lower_text(sh_v, tmp_path / "sh.aig", 15.0)
    r_sh = auto_poly_sca_prove(sh_nl, sh_v, 15.0, cand=sh_nl)
    assert r_sh is not None and r_sh["status"] == "proved", r_sh
    assert "auto-shifted-poly-residual" in r_sh["outputs"][0]["method"], r_sh

    # 4. Control cofactor split with polynomial arithmetic leaves (`_prove_split_leaf_sca`)
    mux_v = (
        "module top(input sel, input [7:0] a, input [7:0] b, input [15:0] c, output [15:0] y);\n"
        "  wire [15:0] m = a * b + c;\n"
        "  assign y = sel ? m : (c + 16'd7);\n"
        "endmodule\n"
    )
    mux_o = lower_text(mux_v, tmp_path / "mux_o.aig", 15.0)
    mux_c = lower_text(mux_v, tmp_path / "mux_c.aig", 15.0)
    r_sp = execute_strategy(
        mux_o, mux_c, mux_v, tmp_path / "mux_o.aig", tmp_path / "mux_c.aig",
        {"schema": "netx.proof_strategy.v1", "split": {"controls": ["sel"], "max_cases": 4}}, 20.0,
    )
    assert r_sp["status"] == "proved" and r_sp["proved_cases"] == 2, r_sp

    # 5. Interleaved multi-wave parallel topological DAG cuts
    dag_v = (
        "module top(input [5:0] a, input [5:0] b, input [5:0] c, input [5:0] d, output [12:0] y);\n"
        "  wire [11:0] p1 = a * b;\n"
        "  wire [11:0] q1 = p1 + {6'd0, c};\n"
        "  wire [11:0] p2 = c * d;\n"
        "  wire [11:0] q2 = p2 + {6'd0, a};\n"
        "  assign y = {1'b0, q1} + {1'b0, q2};\n"
        "endmodule\n"
    )
    dag_o = lower_text(dag_v, tmp_path / "dag_o.aig", 15.0)
    dag_c = lower_text(dag_v, tmp_path / "dag_c.aig", 15.0)
    r_dag = execute_strategy(
        dag_o, dag_c, dag_v, tmp_path / "dag_o.aig", tmp_path / "dag_c.aig",
        {
            "schema": "netx.proof_strategy.v1",
            "cuts": [
                {"name": "p1", "candidate_signal": "p1", "inputs": []},
                {"name": "q1", "candidate_signal": "q1", "inputs": ["p1"]},
                {"name": "p2", "candidate_signal": "p2", "inputs": []},
                {"name": "q2", "candidate_signal": "q2", "inputs": ["p2"]},
            ],
        },
        30.0,
    )
    assert r_dag["status"] == "proved" and len(r_dag["cuts"]) == 4, r_dag

    # 6. Multi-threaded C++ OpenMP SIMD exhaustive AIG miter (`omp_eps_prove_pair`)
    eps_ok_v = "module top(input [4:0] a, input [4:0] b, output [9:0] y); assign y = a * b; endmodule\n"
    eps_bad_v = "module top(input [4:0] a, input [4:0] b, output [9:0] y); assign y = (a == 5'd19 && b == 5'd23) ? 10'd0 : (a * b); endmodule\n"
    eo = lower_text(eps_ok_v, tmp_path / "eo.aig", 10.0)
    ec = lower_text(eps_ok_v, tmp_path / "ec.aig", 10.0)
    eb = lower_text(eps_bad_v, tmp_path / "eb.aig", 10.0)
    r_eo = omp_eps_prove_pair(eo, ec, 15.0, threads=2)
    assert r_eo["status"] == "proved" and r_eo["covered_patterns"] == 1024, r_eo
    r_eb = omp_eps_prove_pair(eo, eb, 15.0, threads=2)
    assert r_eb["status"] == "refuted" and r_eb["counterexample"] == {"a": 19, "b": 23} and r_eb["failing_outputs"] == ["y"], r_eb


def test_additive_bias_separation_cut_isomorphism_and_partitioned_omp_eps(tmp_path):
    """Verify partition-pruned omp_eps (multi-partition), additive bias separation, cut isomorphism, and cut-level split."""
    from netx.verify.cut_tactics import prove_additive_bias_separation, prove_cut_isomorphism
    from netx.verify.omp_eps import omp_eps_prove_pair
    from netx.verify.rtl_text import lower_text
    from netx.verify.strategy import execute_strategy

    # 1. Multi-partition (>16 PI) partition-pruned omp_eps: both proved and exact high-partition CEX
    p20_ok = "module top(input [9:0] a, input [9:0] b, output [15:0] y); assign y = (a * b) >> 4; endmodule\n"
    p20_bad = (
        "module top(input [9:0] a, input [9:0] b, output [15:0] y);\n"
        "  wire [15:0] base = (a * b) >> 4;\n"
        "  assign y = (a == 10'd701 && b == 10'd913) ? (base ^ 16'h0001) : base;\n"
        "endmodule\n"
    )
    o20 = lower_text(p20_ok, tmp_path / "o20.aig", 15.0)
    c20 = lower_text(p20_ok, tmp_path / "c20.aig", 15.0)
    b20 = lower_text(p20_bad, tmp_path / "b20.aig", 15.0)
    r_p20 = omp_eps_prove_pair(o20, c20, 20.0, threads=4)
    assert r_p20["status"] == "proved" and r_p20["covered_patterns"] == (1 << 20), r_p20
    r_b20 = omp_eps_prove_pair(o20, b20, 20.0, threads=4)
    assert r_b20["status"] == "refuted" and r_b20["counterexample"] == {"a": 701, "b": 913}, r_b20

    # 2. Additive modular bias separation (`f(x, b) == f(x, 0) + sext(b) mod 2^16`)
    bias_v1 = (
        "module top(input [7:0] a, input [7:0] b, input [10:0] bias, output [15:0] y);\n"
        "  wire [15:0] prod = a * b;\n"
        "  wire signed [15:0] sbias = $signed(bias);\n"
        "  assign y = sbias + prod[15:3];\n"
        "endmodule\n"
    )
    bias_v2 = (
        "module top(input [7:0] a, input [7:0] b, input [10:0] bias, output [15:0] y);\n"
        "  wire [15:0] p = (b * a) >> 3;\n"
        "  assign y = p + {{5{bias[10]}}, bias};\n"
        "endmodule\n"
    )
    bo = lower_text(bias_v1, tmp_path / "bo.aig", 15.0)
    bc = lower_text(bias_v2, tmp_path / "bc.aig", 15.0)
    r_bias = prove_additive_bias_separation(bo, bc, list(bo.in_words), 25.0, workdir=tmp_path, omp_threads=4)
    assert r_bias is not None and r_bias["status"] == "proved", r_bias
    assert "bias" in (r_bias.get("peeled_biases") or []) and r_bias.get("core_bits") == 16, r_bias

    # 3. Functional cut isomorphism transfer (positive & negative soundness)
    iso_a = (
        "module top(input [5:0] a1, input [5:0] b1, input [7:0] s, input [7:0] off1, output [11:0] y);\n"
        "  wire signed [6:0] d = $signed(a1) - $signed(b1);\n"
        "  assign y = $signed(off1) + ((d * $signed(s)) >>> 3);\n"
        "endmodule\n"
    )
    iso_b = (
        "module top(input [5:0] a2, input [5:0] b2, input [7:0] s, input [7:0] off2, output [11:0] y);\n"
        "  wire signed [6:0] d = $signed(a2) - $signed(b2);\n"
        "  assign y = ((d * $signed(s)) >>> 3) + $signed(off2);\n"
        "endmodule\n"
    )
    iso_diff = (
        "module top(input [5:0] a2, input [5:0] b2, input [7:0] s, input [7:0] off2, output [11:0] y);\n"
        "  wire signed [6:0] d = $signed(a2) + $signed(b2);\n"
        "  assign y = ((d * $signed(s)) >>> 3) + $signed(off2);\n"
        "endmodule\n"
    )
    ia = lower_text(iso_a, tmp_path / "ia.aig", 15.0)
    ib = lower_text(iso_b, tmp_path / "ib.aig", 15.0)
    idiff = lower_text(iso_diff, tmp_path / "idiff.aig", 15.0)
    assert prove_cut_isomorphism(ia, ia, ib, ib, 15.0, tmp_path) is True
    assert prove_cut_isomorphism(ia, ia, idiff, idiff, 15.0, tmp_path) is False

    # 4. Cut-level `split` and `linear_inputs` via execute_strategy
    multi_v = (
        "module top(input [3:0] a1, input [3:0] b1, input [3:0] a2, input [3:0] b2, input [7:0] off1, input [7:0] off2, output [8:0] y);\n"
        "  wire [7:0] lane1 = (a1 * b1) + off1;\n"
        "  wire [7:0] lane2 = (a2 * b2) + off2;\n"
        "  assign y = {1'b0, lane1} + {1'b0, lane2};\n"
        "endmodule\n"
    )
    mo = lower_text(multi_v, tmp_path / "mo.aig", 15.0)
    mc = lower_text(multi_v, tmp_path / "mc.aig", 15.0)
    r_multi = execute_strategy(
        mo, mc, multi_v, tmp_path / "mo.aig", tmp_path / "mc.aig",
        {
            "schema": "netx.proof_strategy.v1",
            "cuts": [
                {"name": "lane1", "candidate_signal": "lane1", "inputs": [], "linear_inputs": ["off1"]},
                {"name": "lane2", "candidate_signal": "lane2", "inputs": [], "split": {"controls": ["a2[1:0]"], "max_cases": 4}},
            ],
        },
        30.0,
    )
    assert r_multi["status"] == "proved", r_multi
    assert any("isomorphic-transfer" in c.get("method", "") for c in r_multi["cuts"]), r_multi



















