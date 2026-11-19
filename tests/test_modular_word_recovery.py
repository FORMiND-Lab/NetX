import itertools
import random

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
