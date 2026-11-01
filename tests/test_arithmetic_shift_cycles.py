"""Complete-domain tests for macro rollback and bounded dynamic left shifts."""

import itertools
import time
import pytest
from netx.circuit.netlist import Netlist, Word
from netx.circuit.sim import sim_words
from netx.expr import ast
from netx.poly.adders import Budget, _rewrite, _schedule_macros, _certify_carry
from netx.sat.engine import Tseitin, SatSolver
from netx.verify import affine_rtl
from netx.verify.cec import signed_env, netlist_to_verilog
from netx.verify.polynomial_rtl import PolynomialRTL, specification
from netx.verify.rtl_text import lower_text
from netx.api.session import Session
from netx.providers.arithmetic import recover_arithmetic


def value(poly, env, width):
    out = 0
    for monomial, coefficient in poly.items():
        product = 1
        for name, bit in monomial or ():
            product *= (env[name] >> bit) & 1
        out += coefficient * product
    return out % (1 << width)


def test_true_correlated_identity_with_alias_cycle_rolls_back_both_drivers():
    n = Netlist()
    n.pis = [n.new_net() for _ in range(5)]
    a, b, x, y, z = n.pis

    def gate(kind, *ins):
        out = n.new_net()
        n.add_gate(kind, out, tuple(ins))
        return out

    k = gate("and", a, b)
    s = gate("xor", a, b, k)
    c = gate("buf", k)
    t = gate("xor", x, y, z)
    carry = gate("or", gate("and", x, y), gate("and", x, z), gate("and", y, z))
    n.pos = [s, c, t, carry]
    n.in_words = [Word(f"i{i}", [bit], True) for i, bit in enumerate(n.pis)]
    n.out_words = [Word("o", list(n.pos), False)]
    pairs = [
        dict(
            sum=s,
            carry=c,
            leaves=[a, b, k],
            phases=[0, 0, 0],
            sum_inverted=False,
            carry_inverted=False,
        ),
        dict(
            sum=t,
            carry=carry,
            leaves=[x, y, z],
            phases=[0, 0, 0],
            sum_inverted=False,
            carry_inverted=False,
        ),
    ]
    if SatSolver.supports_conflict_budget():
        enc = Tseitin()
        lits = enc.encode(n, {b: enc.cnf.new_var() for b in n.pis})
        solver = SatSolver(enc.cnf)
        try:
            assert all(_certify_carry(solver, lits, p, 1000) is False for p in pairs)
        finally:
            solver.close()
    poly, row = _rewrite(n, n.pos, pairs, Budget(time.monotonic() + 5))
    assert poly is not None
    assert row["cycle_pruning"]["discarded_macros"] == 1
    assert row["cycle_pruning"]["cycle_examples"][0]["cycle"] == [k, k]
    assert row["normalized_macros"] == 1 and row["macros_used"] == 1
    assert poly.variables() <= set(n.pis)
    inputs = {w.name: [] for w in n.in_words}
    for bits in itertools.product([0, 1], repeat=5):
        for w, bit in zip(n.in_words, bits):
            inputs[w.name].append(bit)
    expected = sim_words(n, inputs)["o"]
    for i in range(32):
        assignment = {b: inputs[w.name][i] for w, b in zip(n.in_words, n.pis)}
        got = (
            sum(
                coefficient * int(all(assignment[b] for b in monomial))
                for monomial, coefficient in poly.t.items()
            )
            % 16
        )
        assert got == expected[i]


def test_multi_node_macro_cycle_uses_original_edges_and_preserves_unrelated_pair():
    # Scheduling restores original drivers instead of cutting a cycle into
    # unconstrained variables. The independent relation survives.
    original = {1: [], 2: [3], 3: [1], 4: [3], 5: [], 6: [5], 7: []}
    first = dict(sum=3, carry=4, leaves=[2])
    second = dict(sum=5, carry=6, leaves=[7])
    pairs = {3: first, 5: second}
    carries = {4: first, 6: second}
    # Original edges 1 -> 3 -> 2 are acyclic, while macro 3 -> leaf 2
    # creates the two-node rewrite cycle 2 -> 3 -> 2.
    order, row = _schedule_macros([2, 4, 5], original, pairs, carries, Budget(time.monotonic() + 5))
    assert row["discarded_macros"] == 1 and pairs == {5: second} and carries == {6: second}
    assert order.index(1) < order.index(3) < order.index(2)
    assert order.index(3) < order.index(4)
    assert row["cycle_examples"][0]["cycle"] == [2, 3, 2]
    with pytest.raises(ValueError, match="original arithmetic dependencies"):
        _schedule_macros([1], {1: [2], 2: [1]}, {}, {}, Budget(time.monotonic() + 5))


@pytest.mark.parametrize("width", [1, 4, 8])
@pytest.mark.parametrize("signed_a", [False, True])
@pytest.mark.parametrize("signed_b", [False, True])
@pytest.mark.parametrize("expression", ["a<<b", "(a*b)<<b", "a<<{b[0],b[0]}"])
def test_actual_dynamic_shift_matches_every_independent_aig_assignment(
    tmp_path, width, signed_a, signed_b, expression
):
    ta = "signed " if signed_a else ""
    tb = "signed " if signed_b else ""
    text = f"module top(input {ta}[1:0] a,input {tb}[1:0] b,output [{width-1}:0] y);assign y={expression};endmodule"
    rtl = affine_rtl._lower_module(text, "top", 10)
    poly = PolynomialRTL(rtl, {"a": 2, "b": 2}).wire(rtl["ports"]["y"]["bits"], width)
    n = lower_text(text, tmp_path / "actual.aig", 10)
    inputs = {"a": [], "b": []}
    for a, b in itertools.product(range(4), repeat=2):
        inputs["a"].append(a)
        inputs["b"].append(b)
    outputs = sim_words(n, inputs)["y"]
    for i in range(16):
        env = {name: v[i] for name, v in inputs.items()}
        assert value(poly, env, width) == outputs[i]


@pytest.mark.parametrize("signed", [set(), {"a"}])
@pytest.mark.parametrize(
    "control",
    [
        ast.Var("b"),
        ast.Slice(ast.Var("b"), 1, 0),
        ast.BitXor(ast.Var("b"), ast.Const(3)),
        ast.Concat(((ast.Var("b"), 2), (ast.Const(1), 1))),
    ],
)
def test_dynamic_shift_specification_exhaustive_with_shared_data_controls(signed, control):
    widths = {"a": 3, "b": 2}
    expr = ast.Shl(ast.Add(ast.Mul(ast.Var("a"), ast.Var("b")), ast.Const(-3)), control)
    poly = specification(expr, widths, 8, signed)
    for a, b in itertools.product(range(8), range(4)):
        env = {"a": a, "b": b}
        assert value(poly, env, 8) == ast.evaluate(expr, signed_env(env, widths, signed)) % 256


def test_dynamic_shift_limits_negative_counts_and_computed_controls_fail_closed():
    for expr, widths, signed in [
        (ast.Shl(ast.Const(1), ast.Var("b")), {"b": 9}, set()),
        (ast.Shl(ast.Const(1), ast.Var("b")), {"b": 2}, {"b"}),
        (ast.Shl(ast.Const(1), ast.Const(-1)), {}, set()),
        (ast.Shl(ast.Const(1), ast.Pow(ast.Var("b"), 4000)), {"b": 2}, set()),
    ]:
        with pytest.raises(affine_rtl.Unsupported):
            specification(expr, widths, 8, signed)
    text = "module top(input[1:0]a,b,output[7:0]y);assign y=a<<(b+1);endmodule"
    rtl = affine_rtl._lower_module(text, "top", 10)
    with pytest.raises(affine_rtl.Unsupported, match="primary-input bit view"):
        PolynomialRTL(rtl, {"a": 2, "b": 2}).wire(rtl["ports"]["y"]["bits"], 8)
    with pytest.raises(affine_rtl.Unsupported, match="term cap"):
        specification(ast.Shl(ast.Var("a"), ast.Var("b")), {"a": 3, "b": 2}, 8, set(), cap=1)


def test_large_constant_padding_and_control_support_are_checked():
    text = "module top(input[1:0]a,b,output[7:0]y);assign y=a<<{1'b1,100'b0,b};endmodule"
    rtl = affine_rtl._lower_module(text, "top", 10)
    assert PolynomialRTL(rtl, {"a": 2, "b": 2}).wire(rtl["ports"]["y"]["bits"], 8) == {}
    text = "module top(input a,input[8:0]b,output[7:0]y);assign y=a<<b;endmodule"
    rtl = affine_rtl._lower_module(text, "top", 10)
    with pytest.raises(affine_rtl.Unsupported, match="eight bits"):
        PolynomialRTL(rtl, {"a": 1, "b": 9}).wire(rtl["ports"]["y"]["bits"], 8)


def test_source_derived_dynamic_shift_and_false_artifact_are_independently_checked(tmp_path):
    import re

    gold = "module top(input[2:0]a,input[1:0]b,output[7:0]y);assign y=(1<<b)*a;endmodule"
    n = lower_text(gold, tmp_path / "source.aig", 10)
    structural = netlist_to_verilog(n, n.out_words, "original")
    structural = re.sub(r"wire (\w+)\s*=\s*([^;]+);", r"wire \1;buf(\1,\2);", structural)
    p = tmp_path / "source.v"
    p.write_text(structural)
    good = recover_arithmetic(Session(str(p)), outputs={"y": {"expr": "(1<<b)*a"}}, budget_s=10)
    assert good["status"] == "proved", good.get("reason")
    assert good["artifact_proof"]["original_bridge"]["status"] == "proved"
    auto = recover_arithmetic(Session(str(p)), budget_s=10)
    assert auto["status"] == "proved", auto.get("reason")
    assert auto["rtl_cost_audit"]["candidate_cost"] == 1
    wrong = recover_arithmetic(
        Session(str(p)), verilog=gold.replace("(1<<b)*a", "(1<<b)*a+1"), budget_s=10
    )
    assert wrong["status"] == "unknown"
    assert "counterexample" not in wrong
