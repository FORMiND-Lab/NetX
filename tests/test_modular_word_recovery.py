import itertools
import random
from pathlib import Path

import pytest

from netx.expr.ast import Add, Const, Mul, Var, evaluate
from netx.expr.share import share_boolean_products, shared_cost
from netx.regress.interp import modular_quadratic


def test_modular_mixed_differences_recover_coefficients_across_wrapping_samples():
    widths = {"scale": 2, "data": 5, "select": 1}

    def value(env):
        return (24 * env["scale"] - 3 + env["data"] * env["select"]) % 64

    expr = modular_quadratic(lambda rows: [value(row) for row in rows],
                             list(widths), widths, 64, random.Random(443))
    assert expr is not None
    for values in itertools.product(range(4), range(32), range(2)):
        env = dict(zip(widths, values))
        assert evaluate(expr, env) % 64 == value(env)


def test_nonquadratic_full_domain_probes_reject_the_small_domain_fit():
    widths = {"word": 4}
    expr = modular_quadratic(lambda rows: [row["word"] ** 3 % 256 for row in rows],
                             ["word"], widths, 256, random.Random(251))
    assert expr is None


def test_shared_boolean_products_preserve_all_values_and_share_datapaths():
    exprs = {}
    for coeff in (12, 24):
        for selector in ("a", "b", "c", "d"):
            bias = Add(Var("offset"), Mul(Const(coeff), Var("scale")))
            exprs[f"out{coeff}{selector}"] = Add(bias, Mul(Var(selector), Var("data")))
    rewritten = share_boolean_products(exprs, {"a", "b", "c", "d"})
    assert shared_cost(rewritten) < shared_cost(exprs)
    for scale, data, offset, *bits in itertools.product(range(4), range(8), range(2), *(range(2),) * 4):
        env = dict(zip(("a", "b", "c", "d"), bits), scale=scale, data=data, offset=offset)
        assert {key: evaluate(expr, env) for key, expr in rewritten.items()} == {
            key: evaluate(expr, env) for key, expr in exprs.items()
        }


def test_direct_closed_source_proof_checks_every_named_output():
    from netx.verify.artifact import verify_closed_source_pair

    original = "module original(input a, b, output y, z); assign y=a; assign z=b; endmodule"
    correct = "module top(input b, a, output z, y); assign y=a; assign z=b; endmodule"
    wrong = "module top(input b, a, output z, y); assign y=a; assign z=~b; endmodule"
    ports = [('a', 1, True), ('b', 1, True), ('y', 1, False), ('z', 1, False)]
    proved = verify_closed_source_pair(original, 'original', correct, ports, 10.)
    assert proved['status'] == 'proved'
    assert {word['po'] for word in proved['outputs']} == {'y', 'z'}
    assert verify_closed_source_pair(original, 'original', wrong, ports, 10.)['status'] == 'unknown'


def test_affine_threshold_hypotheses_share_the_wide_output_and_prove_actual_rtl(tmp_path):
    from netx.expr.ast import expr_to_verilog
    from netx.regress.threshold import affine_threshold_hypotheses
    from netx.verify.artifact import verify_closed_source_pair
    from netx.verify.rtl_text import lower_text

    source = """
        module top(input [2:0] a, b, output [3:0] score, output low, high, flag);
          wire signed [3:0] delta = $signed({1'b0,a}) - $signed({1'b0,b});
          assign score = delta;
          assign low = delta < -4'sd2;
          assign high = delta >= -4'sd2;
          assign flag = 1'b1;
        endmodule
    """
    netlist = lower_text(source, tmp_path / 'original.aig', 10.)
    interface = sorted((w.name, w.width, w.is_input) for w in netlist.in_words + netlist.out_words)
    forms = affine_threshold_hypotheses(netlist)
    assert forms is not None
    candidate = expr_to_verilog('top', netlist.in_words,
        {w.name: (forms[w.name], w.width, False) for w in netlist.out_words}, fixed_width_negative_literals=True)
    assert "5'sh1e" in candidate
    assert verify_closed_source_pair(source, 'top', candidate, interface, 10.)['status'] == 'proved'

    nonmonotone = source.replace("delta < -4'sd2", "delta[0]")
    graph = lower_text(nonmonotone, tmp_path / 'nonmonotone.aig', 10.)
    assert affine_threshold_hypotheses(graph) is None


@pytest.mark.parametrize(('case', 'outputs', 'rtl_cost', 'method'), [
    ('test13', 5, 15, 'factored-signed-comparisons'),
    ('test16', 4, 5, 'wide-comparisons'),
    ('test17', 6, 7, 'wide-comparisons'),
])
def test_comparison_recovery_uses_named_original_source_proof(case, outputs, rtl_cost, method):
    from netx.api.session import Session
    from netx.providers.recovery import recover
    from netx.sat.engine import SatSolver

    if case == 'test16' and not SatSolver.supports_conflict_budget():
        pytest.skip('rare comparator discovery requires bounded SAT witnesses')
    source = Path(__file__).resolve().parents[1] / 'benchmarks/iccad22/testcase' / case / 'top_primitive.v'
    result = recover(Session(str(source)), abc_timeout=15.)
    assert result['recovery_method'] == method
    assert result['artifact_status'] == 'proved'
    assert result['proved_outputs'] == result['outputs_total'] == outputs
    assert result['artifact_proof']['method'] == 'direct closed-source whole-output CEC'
    assert result['rtl_cost_audit']['candidate_cost'] == rtl_cost
