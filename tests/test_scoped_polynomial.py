"""Independent truth-domain checks for proof-view and actual RTL bit routing."""

import copy
import hashlib
import itertools
import json
import subprocess
from pathlib import Path
import pytest
from netx.circuit.netlist import Netlist, Word
from netx.circuit.sim import sim_words
from netx.circuit.verilog import parse_verilog_netlist
from netx.expr import ast
from netx.verify import affine_rtl, sca, cec
from netx.verify.rtl_text import lower_text
from netx.verify.polynomial_rtl import specification, PolynomialRTL, prove_component
from netx.verify.scoped_polynomial import prove


def polynomial_value(poly, env, width):
    result = 0
    for monomial, coefficient in poly.items():
        value = 1
        for name, bit in monomial or ():
            value *= (env[name] >> bit) & 1
        result += coefficient * value
    return result % (1 << width)


@pytest.mark.parametrize("native", [1, 3])
@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("precision", [1, 7])
@pytest.mark.parametrize("kind", ["shr0", "shr1", "shr5", "mask0", "mask5", "maskneg"])
def test_input_bit_views_match_every_integer_value(native, signed, precision, kind):
    a = ast.Var("a")
    widths = {"a": native}
    marked = {"a"} if signed else set()
    expr = (
        ast.Shr(a, int(kind[-1]))
        if kind.startswith("shr")
        else ast.BitAnd(a, ast.Const({"mask0": 0, "mask5": 5, "maskneg": -1}[kind]))
    )
    poly = specification(expr, widths, precision, marked)
    for raw in range(1 << native):
        env = cec.signed_env({"a": raw}, widths, marked)
        assert polynomial_value(poly, {"a": raw}, precision) == ast.evaluate(expr, env) % (
            1 << precision
        )


def coarse(text, tmp):
    # Keep the actual Yosys cells before constant-shift optimization so the
    # word interpreter is tested independently of the AIG frontend below.
    (tmp / "actual.v").write_text(text)
    subprocess.run(
        [
            cec.YOSYS,
            "-Q",
            "-q",
            "-p",
            "read_verilog -noopt -sv actual.v; hierarchy -check -top top; proc -noopt; write_json coarse.json",
        ],
        cwd=tmp,
        check=True,
        capture_output=True,
        timeout=10,
    )
    return json.loads((tmp / "coarse.json").read_text())["modules"]["top"]


@pytest.mark.parametrize("native", [1, 3])
@pytest.mark.parametrize("width", [1, 7])
@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("op", [">>", ">>>"])
@pytest.mark.parametrize("shift", [0, 1, 5])
def test_actual_constant_shift_cells_match_all_aig_values_and_demanded_prefixes(
    tmp_path, native, width, signed, op, shift
):
    marker = "signed " if signed else ""
    text = f"module top(input {marker}[{native-1}:0] a,output[{width-1}:0] y);assign y=a {op} {shift};endmodule"
    rtl = coarse(text, tmp_path)
    assert any(c["type"] in ("$shr", "$sshr") for c in rtl["cells"].values())
    n = lower_text(text, tmp_path / "truth.aig", 10)
    values = sim_words(n, {"a": list(range(1 << native))})["y"]
    for precision in set([1, width]):
        poly = PolynomialRTL(rtl, {"a": native}).wire(
            rtl["ports"]["y"]["bits"][:precision], precision
        )
        for raw, expected in enumerate(values):
            assert polynomial_value(poly, {"a": raw}, precision) == expected % (1 << precision)


@pytest.mark.parametrize("signed_a", [False, True])
@pytest.mark.parametrize("signed_b", [False, True])
@pytest.mark.parametrize("expression", ["a&b", "a&5", "a&(-1)"])
def test_actual_bitwise_and_cells_match_all_independent_aig_inputs(
    tmp_path, signed_a, signed_b, expression
):
    sa = "signed " if signed_a else ""
    sb = "signed " if signed_b else ""
    text = f"module top(input {sa}[1:0]a,input {sb}[2:0]b,output[6:0]y);assign y={expression};endmodule"
    rtl = coarse(text, tmp_path)
    poly = PolynomialRTL(rtl, {"a": 2, "b": 3}).wire(rtl["ports"]["y"]["bits"], 7)
    n = lower_text(text, tmp_path / "truth.aig", 10)
    inputs = {"a": [], "b": []}
    for a, b in itertools.product(range(4), range(8)):
        inputs["a"].append(a)
        inputs["b"].append(b)
    values = sim_words(n, inputs)["y"]
    for i, expected in enumerate(values):
        assert polynomial_value(poly, {name: v[i] for name, v in inputs.items()}, 7) == expected


def test_narrow_arithmetic_views_and_variable_actual_right_shift_remain_unknown(tmp_path):
    for e in [
        ast.Shr(ast.Add(ast.Var("a"), ast.Const(1)), 1),
        ast.BitAnd(ast.Mul(ast.Var("a"), ast.Var("a")), ast.Const(7)),
    ]:
        with pytest.raises(affine_rtl.Unsupported):
            specification(e, {"a": 3}, 7, set())
    for expression in ["(a*b)>>1", "a>>b", "(a*b)&3"]:
        text = f"module top(input[2:0]a,b,output[6:0]y);assign y={expression};endmodule"
        rtl = coarse(text, tmp_path)
        with pytest.raises(affine_rtl.Unsupported):
            PolynomialRTL(rtl, {"a": 3, "b": 3}).wire(rtl["ports"]["y"]["bits"], 7)


def test_source_proof_is_fresh_in_each_independent_cut_domain_and_has_no_fake_cex():
    source = parse_verilog_netlist(
        "module top(a,b,y);input a,b;output [1:0] y;wire c,p,q,r;and(c,a,b);xor(y[0],a,b,c);and(p,a,b);and(q,a,c);and(r,b,c);or(y[1],p,q,r);endmodule"
    )
    a, b = source.pis
    c = next(g.out for g in source.gates if g.kind == "and")
    expr = ast.Add(ast.Add(ast.Var("a"), ast.Var("b")), ast.Var("c"))
    # c is correlated in the original graph, but becomes an independent input
    # in this new view. A fresh proof must use the new function/domain.
    full = copy.deepcopy(source)
    full.in_words.append(Word("dummy", [full.new_net()], True))
    full.pis.append(full.in_words[-1].bits[0])
    original = prove(full, full.out_words[0], ast.BitOr(ast.Var("a"), ast.Var("b")), set(), 5)
    assert original["status"] == "unknown"  # unsupported AST is never evidence
    original_expression = ast.Add(
        ast.Add(ast.Var("a"), ast.Var("b")), ast.Mul(ast.Var("a"), ast.Var("b"))
    )
    original_good = prove(full, full.out_words[0], original_expression, set(), 5)
    assert original_good["status"] == "proved"
    cut = source.cut(source.out_words, [Word("c", [c], True)])
    good = prove(cut, cut.out_words[0], expr, set(), 5)
    assert good["status"] == "proved"
    assert good["view_digest"] != original_good["view_digest"]
    assert prove(cut, cut.out_words[0], original_expression, set(), 5)["status"] == "unknown"
    wrong = prove(cut, cut.out_words[0], ast.Add(ast.Var("a"), ast.Var("b")), set(), 5)
    assert wrong["status"] == "unknown" and "counterexample" not in wrong
    assert "coefficient mismatch" in wrong["reason"]


def test_default_check_proves_a_large_input_domain_without_external_provers(tmp_path, monkeypatch):
    text = (
        "module top(input[16:0]a,input[1:0]b,input[7:0]unused,output[18:0]y);assign y=a*b;endmodule"
    )
    n = lower_text(text, tmp_path / "actual.aig", 10)
    assert sum(w.width for w in n.in_words) > 24

    def forbidden(*a, **kw):
        raise AssertionError("exact certificate fell through to external proof")

    monkeypatch.setattr(sca, "prove_aig", forbidden)
    monkeypatch.setattr(cec, "_miter", forbidden)
    result = cec.check_expr(
        n, n.out_words[0], ast.Mul(ast.Var("a"), ast.Var("b")), sim_patterns=32, abc_timeout=5
    )
    assert result.status == "equiv" and result.detail.startswith(
        "scoped-certified-adder-polynomial("
    )
    certificate = next(
        x for x in result.proof_diagnostics["attempts"] if x.get("stage") == "scoped-polynomial"
    )
    assert (
        certificate["status"] == "proved"
        and certificate["view_digest"]
        and certificate["polynomial_digest"]
    )
    assert prove(n, n.out_words[0], ast.Const(0), set(), 5)["status"] == "unknown"
    assert prove(n, n.out_words[0], ast.Const(0), set(), 0)["status"] == "unknown"


def test_actual_component_polynomial_check_does_not_fabricate_linear_counterexample():
    expr = ast.Add(ast.Shr(ast.Var("a"), 1), ast.Mul(ast.Var("a"), ast.Var("b")))
    text = "module top(input[2:0]a,b,output[6:0]y);assign y=(a>>1)+a*b;endmodule"
    good = prove_component(text, "top", "y", 7, {"a": 3, "b": 3}, expr, timeout=5)
    assert good["status"] == "proved", good
    bad = prove_component(
        text.replace("+a*b", "+a*b+1"), "top", "y", 7, {"a": 3, "b": 3}, expr, timeout=5
    )
    assert bad["status"] == "unknown" and "counterexample" not in bad
    assert "coefficient mismatch" in bad["reason"]
