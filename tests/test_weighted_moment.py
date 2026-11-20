import itertools, random, time
import pytest
from netx.poly.poly import Poly
from netx.poly.adders import Budget, ArithmeticLimit
from netx.poly.weighted_moment import WeightedManager, WeightedPolynomial, WeightedLimit, ZERO


@pytest.mark.parametrize("width", [1, 2, 5, 23])
def test_weighted_canonical_arithmetic_against_explicit_ring_and_all_boolean_inputs(width):
    m = WeightedManager([3, 1, 2, 0], width, Budget(time.monotonic() + 20))
    r = random.Random(9721 + width)
    keys = [frozenset(v for v in range(4) if mask >> v & 1) for mask in range(16)]
    for j in range(80):
        # Common even factors exercise projection/annihilation, not just odd inverses.
        a = Poly({k: r.randrange(-8, 9) * (1 << (j % width)) for k in keys}, width)._norm()
        b = Poly({k: r.randrange(-8, 9) * (1 << ((j + 1) % width)) for k in keys}, width)._norm()
        x, y = m.encode(a), m.encode(b)
        assert m.decode(x, 16) == a
        assert m.add(x, y) == m.add(y, x) == m.encode(a + b)
        product = m.multiply(x, y)
        assert product == m.multiply(y, x) == m.encode(a * b)
        actual = m.decode(product, 16)
        for bits in itertools.product([0, 1], repeat=4):
            env = dict(enumerate(bits))
            evaluate = lambda p: sum(c * all(env[v] for v in k) for k, c in p.t.items())
            assert evaluate(actual) % (1 << width) == evaluate(a) * evaluate(b) % (1 << width)


def test_even_factors_lower_precision_and_zero_divisors_do_not_get_inverted():
    m = WeightedManager([0], 3, Budget(time.monotonic() + 3))
    x = m.encode(Poly.var(0, 3))
    p = m.add(m.constant(1), m.multiply(m.constant(2), x))
    twice = m.multiply(m.constant(2), p)
    assert m.decode(twice, 2) == Poly({frozenset(): 2, frozenset({0}): 4}, 3)._norm()
    assert m.decode(m.multiply(m.constant(2), twice), 2) == Poly.const(4, 3)
    assert m.multiply(m.constant(2), m.constant(4)) == ZERO
    assert m.multiply(x, x) == x
    assert m.multiply(x, m.add(m.constant(1), m.multiply(m.constant(-1), x))) == ZERO
    assert m.multiply(m.add(m.constant(1), x), m.add(m.constant(1), x)) != m.add(m.constant(1), x)


@pytest.mark.parametrize("width", [1, 4, 23])
def test_weighted_elimination_and_compaction_preserve_exact_polynomial(width):
    rng = random.Random(72)
    keys = [frozenset(v for v in range(5) if mask >> v & 1) for mask in range(32)]
    for _ in range(30):
        p = Poly({k: rng.randrange(-8, 9) for k in keys}, width)._norm()
        d = WeightedPolynomial(p, list(range(5)), Budget(time.monotonic() + 3))
        for var in range(4):
            a, b = Poly.var(var + 1, width), Poly.var(4, width)
            q = a + b - (a * b).scale(2)
            d.substitute(var, q)
            p = p.substitute(var, q)
            assert d.to_poly(32) == p
        assert d.statistics()["implicit_terms"] == len(p.t)
        assert d.statistics()["collections"] <= 4


def test_weighted_exponential_family_is_compact_but_final_decode_is_bounded():
    m = WeightedManager(list(range(40)), 23, Budget(time.monotonic() + 3))
    value = m.constant(1)
    for var in reversed(range(40)):
        value = m.multiply(value, m.add(m.constant(1), m.encode(Poly.var(var, 23))))
    assert m.counts[value[1]] == 1 << 40 and len(m.nodes) < 200
    with pytest.raises(WeightedLimit, match="explicit-term"):
        m.decode(value, 1000000)
    value = m.collect(value)
    assert m.counts[value[1]] == 1 << 40 and len(m.nodes) < 50


def test_weighted_addition_accepts_long_variable_paths_with_exact_coefficients():
    variables = list(range(1600))
    m = WeightedManager(variables, 7, Budget(time.monotonic() + 10))
    one = m.constant(1)
    left = right = ZERO
    for var in reversed(variables):
        if var % 2:
            left = m.node(7, var, left, one)
        else:
            right = m.node(7, var, right, one)
    summed = m.add(left, right)
    expected = Poly({frozenset({var}): 1 for var in variables}, 7)
    assert m.decode(summed, len(variables)) == expected
    assert m.add(right, left) == summed


def test_weighted_collection_reclaims_dead_nodes_across_substitutions():
    width = 16
    variables = list(range(100))
    expected = Poly.var(0, width)
    d = WeightedPolynomial(expected, variables, Budget(time.monotonic() + 5))
    d.manager.max_nodes = 64
    for var in variables[:-1]:
        replacement = Poly.const(1, width) + Poly.var(var + 1, width).scale(3)
        expected = expected.substitute(var, replacement)
        d.substitute(var, replacement)
    assert d.to_poly(2) == expected
    assert 0 < d.manager.collections < len(variables) - 1
    assert d.manager.peak_store <= d.manager.max_nodes


def test_weighted_cancellation_does_not_traverse_the_normalized_dag():
    width = 11
    variables = list(range(100))
    m = WeightedManager(variables, width, Budget(time.monotonic() + 5))
    root = ZERO
    for var in reversed(variables):
        root = m.node(width, var, root, m.constant(1))
    positive = m.scale(root, 12, width)
    negative = m.scale(root, -12, width)
    assert positive[1] == negative[1] and m.counts[positive[1]] == len(variables)
    m.max_work = m.work + 2
    assert m.add(positive, negative) == m.add(negative, positive) == ZERO


def test_weighted_addition_projects_a_shared_primitive_on_a_long_path():
    width = 7
    variables = list(range(1600))
    m = WeightedManager(variables, width, Budget(time.monotonic() + 5))
    root = ZERO
    for var in reversed(variables):
        coefficient = 32 if var % 2 == 0 else 1
        root = m.node(width, var, root, m.constant(coefficient))
    triple = m.scale(root, 3, width)
    assert root[1] == triple[1]

    expected = Poly({frozenset({var}): 4 for var in variables if var % 2}, width)
    summed = m.add(root, triple)
    assert m.decode(summed, len(variables)) == expected
    assert m.add(triple, root) == summed
    assert m.scale(root, 4, width) == summed


def test_wrong_precision_expired_budget_and_invalid_replacement_are_not_admitted():
    with pytest.raises(ArithmeticLimit):
        WeightedManager([0], 4, Budget(time.monotonic() - 1))
    with pytest.raises(ValueError):
        WeightedManager([0, 0], 4, Budget(time.monotonic() + 1))
    m = WeightedManager([0], 8, Budget(time.monotonic() + 1))
    x = m.encode(Poly.var(0, 8))
    with pytest.raises(ValueError, match="precision"):
        m.add(x, x, p=4)
    d = WeightedPolynomial(Poly.var(1, 4), [0, 1], Budget(time.monotonic() + 1))
    with pytest.raises(ValueError, match="DAG"):
        d.substitute(1, Poly.var(0, 4))


def test_weighted_store_work_bounds_and_tiny_lru_caches_fail_closed_or_preserve_coefficients():
    with pytest.raises(ValueError):
        WeightedManager([0], 4, Budget(time.monotonic() + 1), max_nodes=True)
    m = WeightedManager([0], 4, Budget(time.monotonic() + 1), max_nodes=2)
    with pytest.raises(WeightedLimit, match="allocated-node"):
        m.encode(Poly.var(0, 4))
    m = WeightedManager([0], 4, Budget(time.monotonic() + 1), max_work=2)
    one = m.constant(1)
    m.add(one, one)
    m.add(one, one)
    with pytest.raises(WeightedLimit, match="total-work"):
        m.add(one, one)
    m = WeightedManager([0, 1, 2], 8, Budget(time.monotonic() + 3))
    m.cache_cap = 2
    rng = random.Random(255)
    keys = [frozenset(v for v in range(3) if mask >> v & 1) for mask in range(8)]
    for _ in range(20):
        p = Poly({k: rng.randrange(-7, 8) for k in keys}, 8)._norm()
        root = m.encode(p)
        root = m.collect(root)
        assert not m.plus and not m.times and not m.truncated
        assert m.decode(root, 8) == p
        assert m.multiply(root, root) == m.encode(p * p)
        assert max(len(m.plus), len(m.times), len(m.truncated)) <= 2
