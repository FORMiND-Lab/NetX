"""Unit tests for the agentic API: parser, registry, session ops."""

import os

import pytest

from netx.api.exprparse import ParseError, parse_expr
from netx.api.ops import op_schemas, run_op
from netx.api.session import OpError, Session
from netx.expr.ast import cost, evaluate, to_string

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
TEST01 = os.path.join(ROOT, "benchmarks", "iccad22", "testcase", "test01",
                      "top_primitive.v")

needs_bench = pytest.mark.skipif(not os.path.exists(TEST01),
                                 reason="iccad22 benchmarks not present")


# ---------------------------------------------------------------- parser
@pytest.mark.parametrize("src, env, want", [
    ("in1 + in2 * 3", {"in1": 5, "in2": 2}, 11),
    ("(a > 7) ? a - 1 : -a", {"a": 9}, 8),
    ("(a > 7) ? a - 1 : -a", {"a": 3}, -3),
    ("a << 2", {"a": 3}, 12),
    ("a >> 1", {"a": 7}, 3),
    ("mod2k(a + 3, 4)", {"a": 14}, 1),
    ("a == b", {"a": 4, "b": 4}, 1),
    ("a != b", {"a": 4, "b": 4}, 0),
    ("1 - -2", {}, 3),
])
def test_parse_eval(src, env, want):
    assert evaluate(parse_expr(src), env) == want


def test_parse_roundtrip():
    for src in ["((in1 + in2) + in3)", "((a > 7) ? (b - 2) : (b * c))",
                "((x %% 2^8) - (y >> 3))", "(-(a) + 5)"]:
        e = parse_expr(src)
        assert parse_expr(to_string(e)) == e


def test_parse_errors():
    for bad in ["a +", "a ? b", "(a", "a $$ b", "a >> b"]:
        with pytest.raises(ParseError):
            parse_expr(bad)


def test_precedence():
    # ?: binds loosest, comparisons above shifts/adds
    e = parse_expr("a + 1 > b ? 1 : 0")
    assert evaluate(e, {"a": 5, "b": 5}) == 1
    assert evaluate(e, {"a": 4, "b": 5}) == 0


# -------------------------------------------------------------- registry
def test_schemas_complete():
    specs = op_schemas()
    names = {s["name"] for s in specs}
    assert {"overview", "rewrite", "extract", "interpolate", "fit_linear",
            "search_predicate", "search", "try_expr", "check", "commit",
            "egraph", "status"} <= names
    for s in specs:
        assert s["description"], s["name"]
        assert set(s["input_schema"]["required"]) <= \
            set(s["input_schema"]["properties"])


# ------------------------------------------------------------ session ops
@needs_bench
def test_session_end_to_end():
    s = Session(TEST01, seed=1)
    ov = run_op(s, "overview", {})
    assert [w["name"] for w in ov["out_words"]] == ["out1"]

    r = run_op(s, "rewrite", {"po": "out1", "k": 4})
    assert r["ok"] and r["exact"]
    x = run_op(s, "extract", {"po": "out1", "k": 4})
    assert x["ok"] and x["cost"] == 2

    t = run_op(s, "try_expr", {"po": "out1", "expr": x["expr"]})
    assert t["mismatches"] == 0
    bad = run_op(s, "try_expr", {"po": "out1", "expr": "in1 + in2"})
    assert bad["mismatches"] > 0 and "first_cex" in bad

    # a carried verdict is honored only if this session's check recorded it
    chk = run_op(s, "check", {"po": "out1", "expr": x["expr"]})
    assert chk["status"] in ("equiv", "presumed")
    c = run_op(s, "commit", {"po": "out1", "expr": x["expr"],
                             "status": chk["status"]})
    assert c["ok"] and c["shared_cost"] == 2
    # an unbacked claim must NOT skip verification: wrong expr gets caught
    bad_claim = run_op(s, "commit", {"po": "out1", "expr": "in1 + in2",
                                     "status": "verified"})
    assert not bad_claim["ok"]
    st = run_op(s, "status", {})
    assert st["all_solved"]


@needs_bench
def test_session_fits_and_errors():
    s = Session(TEST01, seed=1)
    # 4-bit words wrap during wrap-free sampling: interpolate declines with
    # a hint, and fit_linear (modular solve) picks it up — the playbook route
    i = run_op(s, "interpolate", {"po": "out1"})
    assert i["ok"] or "fit_linear" in i["hint"]
    f = run_op(s, "fit_linear", {"po": "out1"})
    assert f["ok"] and f["cost"] == 2
    sig1 = run_op(s, "sim_signature", {"po": "out1", "fixed": {"in1": 1}})
    sig2 = run_op(s, "sim_signature", {"po": "out1", "fixed": {"in1": 1}})
    assert sig1["signature"] == sig2["signature"]

    with pytest.raises(OpError):
        run_op(s, "rewrite", {"po": "nope"})
    with pytest.raises(OpError):
        run_op(s, "try_expr", {"po": "out1", "expr": "unknown_var + 1"})
    with pytest.raises(OpError):
        run_op(s, "try_expr", {"po": "out1", "expr": "out1 + 1"})
    with pytest.raises(OpError):
        run_op(s, "nosuchop", {})
    with pytest.raises(OpError):
        run_op(s, "rewrite", {"po": "out1", "bogus": 1})


@needs_bench
def test_simplify_and_egraph_passthrough():
    s = Session(TEST01, seed=1)
    r = run_op(s, "simplify_expr", {"expr": "(in1 + 0) * 1"})
    assert r["expr"] == "in1" and r["cost"] == 0
    g = run_op(s, "egraph",
               {"exprs": {"a": "(in1 + in2) * (in1 + in2)"}})
    assert g["after"] <= g["before"]


def test_egraph_rewrites_delta_selection_only_for_boolean_guards():
    pytest.importorskip("egglog")
    from netx.api.exprparse import parse_expr
    from netx.expr.ast import Ite, evaluate
    from netx.expr.eggopt import egg_minimize

    widths = {"base": 3, "alternate": 3, "select": 1}
    original = parse_expr("base + select * (alternate - base)", widths)
    optimized = egg_minimize({"y": original}, {"select"}, widths)["y"]
    assert isinstance(optimized, Ite)
    for selector in range(2):
        for base in range(8):
            for alternate in range(8):
                values = {"base": base, "alternate": alternate, "select": selector}
                assert evaluate(optimized, values) == evaluate(original, values)

    widths["select"] = 2
    wide = egg_minimize({"y": original}, set(), widths)["y"]
    values = {"base": 1, "alternate": 3, "select": 2}
    assert evaluate(wide, values) == evaluate(original, values) == 5


def test_egraph_shares_existing_constant_products_across_outputs():
    pytest.importorskip("egglog")
    from netx.api.exprparse import parse_expr
    from netx.expr.ast import evaluate
    from netx.expr.eggopt import egg_minimize
    from netx.expr.share import shared_cost

    widths = {"offset": 3, "scale": 3}
    original = {name: parse_expr(expr, widths) for name, expr in {
        "out_near": "offset + 5 * scale", "out_far": "offset + scale * 10",
    }.items()}
    optimized = egg_minimize(original, set(), widths)
    assert shared_cost(optimized) == shared_cost(original) - 1
    for offset in range(8):
        for scale in range(8):
            values = {"offset": offset, "scale": scale}
            for name, expr in optimized.items():
                assert evaluate(expr, values) == evaluate(original[name], values)


@needs_bench
def test_simulate_vectors():
    s = Session(TEST01, seed=1)
    r = run_op(s, "simulate", {"po": "out1",
                               "vectors": [{}, {"in1": 1}, {"in1": 2, "in2": 3}]})
    outs = [x["out"] for x in r["samples"]]
    assert outs == [0, 1, 5]      # in1+in2+in3 mod 16 with zero fill
    with pytest.raises(OpError):
        run_op(s, "simulate", {"po": "out1", "vectors": []})


# ---------------------------------------------------------- derived macros
@needs_bench
def test_probe_affine_reads_adder():
    s = Session(TEST01, seed=1)
    r = run_op(s, "probe_affine", {"po": "out1"})
    assert r["affine"] and r["residual_fraction"] == 0.0
    assert r["coeffs"] == {"in1": 1, "in2": 1, "in3": 1}
    assert r["offset"] == 0


@needs_bench
def test_decompile_recovers_affine_leaf():
    # a pure adder is a one-leaf "mux nest" — decompile must return it exactly
    s = Session(TEST01, seed=1)
    r = run_op(s, "decompile", {"po": "out1"})
    assert r["ok"] and r["screen_mismatches"] == 0
    assert r["distinct_forms"] == 1
    # equivalent to the ground-truth adder
    t = run_op(s, "try_expr", {"po": "out1", "expr": r["expr"], "n": 512})
    assert t["mismatches"] == 0


@needs_bench
def test_residual_diagnoses_wrong_candidate():
    s = Session(TEST01, seed=1)
    r = run_op(s, "residual", {"po": "out1", "expr": "in1 + in2"})
    assert r["mismatches"] > 0
    assert r["diff_distribution"]      # non-empty structured diff report


def test_op_taxonomy():
    specs = op_schemas()
    kinds = {s["name"]: s["kind"] for s in specs}
    assert kinds["simulate"] == "kernel" and kinds["decompile"] == "derived"
    # every derived op documents itself and lists a compose role
    for s in specs:
        assert s.get("role")
        assert s["description"]
