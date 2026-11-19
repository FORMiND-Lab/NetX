import itertools
import pytest
from netx.expr import ast
from netx.expr.share import factor_mux_products, factor_scaled_addends, lower_guarded_products, share_mux_addends
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.verify.cec import _to_aig
from exp.rtl_cost import source_cost


def check(tmp_path,specs,expected_cost=None):
    words=[Word('a',[0,1,2],True),Word('b',[3,4,5],True)]
    text=ast.expr_to_verilog('top',words,specs)
    if expected_cost is not None:assert source_cost(text,top='top')['cost']==expected_cost
    p=tmp_path/'candidate.v';p.write_text(text);aig=tmp_path/'candidate.aig';_to_aig(str(p),str(aig),'top',30)
    envs=[{'a':a,'b':b} for a,b in itertools.product(range(8),repeat=2)]
    outputs=sim_words(parse_aiger(str(aig)),{name:[e[name] for e in envs] for name in ('a','b')})
    for name,(expr,width,_signed) in specs.items():
        assert list(outputs[name])==[ast.evaluate(expr,e)&((1<<width)-1) for e in envs]
    return text


def test_shared_arithmetic_is_charged_once_across_outputs(tmp_path):
    a,b=ast.Var('a'),ast.Var('b');product=ast.Mul(a,b)
    specs={'p':(product,3,False),'y':(ast.Add(product,product),7,False),'z':(ast.Sub(product,a),7,False)}
    check(tmp_path,specs,3) # multiply, add and subtract


def test_signed_casts_and_predicates_keep_distinct_semantics(tmp_path):
    a,b=ast.Var('a'),ast.Var('b')
    signed=ast.Add(ast.Mod2k(a,3,True),b);unsigned=ast.Add(ast.Mod2k(a,3,False),b)
    pred=ast.Cmp('<',signed,unsigned)
    specs={'s':(signed,5,False),'u':(unsigned,5,False),
           'p':(pred,1,False),'y':(ast.Ite(pred,signed,unsigned),5,False)}
    check(tmp_path,specs,4) # distinct adds, one comparison, one conditional


def test_ring_normalization_exposes_shared_sums_without_merging_subtractions(tmp_path):
    a,b=ast.Var('a'),ast.Var('b')
    difference=ast.Sub(ast.Sub(ast.Const(6),b),a)
    specs={'p':(ast.Add(b,a),4,False),'q':(difference,5,False),
           'n':(ast.Mod2k(difference,3,True),5,False),
           'ab':(ast.Sub(a,b),5,False),'ba':(ast.Sub(b,a),5,False)}
    check(tmp_path,specs,4)


def test_complementary_boolean_products_lower_to_one_conditional():
    selector, a, b, offset = map(ast.Var, ("selector", "a", "b", "offset"))
    original = ast.Add(
        ast.Add(ast.Mul(a, ast.Sub(ast.Const(1), selector)), offset),
        ast.Mul(selector, b),
    )
    assert lower_guarded_products(original, {"a_word_bit"}) == original
    candidate = lower_guarded_products(original, {"selector"})
    assert candidate == ast.Add(ast.Ite(selector, b, a), offset)
    for s, x, y, n in itertools.product(range(2), range(-3, 5), range(-3, 5), (-2, 1)):
        values = dict(selector=s, a=x, b=y, offset=n)
        assert ast.evaluate(candidate, values) == ast.evaluate(original, values)


def test_equal_constant_factors_across_additive_tree(tmp_path):
    a, b = ast.Var('a'), ast.Var('b')
    signed = ast.Mod2k(b, 3, True)
    original = ast.Add(ast.Add(ast.Mul(a, ast.Const(-3)), b),
                       ast.Mul(ast.Const(-3), signed))
    expected = ast.Add(b, ast.Mul(ast.Const(-3), ast.Add(a, signed)))
    candidate = factor_scaled_addends(original)
    assert candidate == expected
    for x, y in itertools.product(range(8), repeat=2):
        values = {'a': x, 'b': y}
        assert ast.evaluate(candidate, values) == ast.evaluate(original, values)
    check(tmp_path, {'y': (candidate, 6, False)}, 4)


def test_mux_addends_expose_cross_output_sums(tmp_path):
    a, b = ast.Var('a'), ast.Var('b')
    high, low = ast.Slice(a, 1, 1), ast.Slice(a, 0, 0)
    product = ast.Mul(a, b)
    base = ast.Add(product, a)
    bumped = ast.Add(base, ast.Const(3))
    yes = ast.Add(ast.Add(product, b), ast.Add(a, ast.Const(3)))
    no = ast.Ite(low, ast.Add(ast.Add(product, b), a), b)
    forms = {'base': base, 'bumped': bumped, 'y': ast.Ite(high, yes, no)}
    compact = share_mux_addends(forms)
    assert compact['y'] == ast.Add(b, ast.Ite(high, bumped, ast.Ite(low, base, ast.Const(0))))
    for x, y in itertools.product(range(8), repeat=2):
        values = {'a': x, 'b': y}
        assert ast.evaluate(compact['y'], values) == ast.evaluate(forms['y'], values)
    check(tmp_path, {name: (expr, 7, False) for name, expr in compact.items()}, 8)


@pytest.mark.parametrize('signed', [set(), {'c'}])
def test_mux_products_share_selected_operands(signed):
    a,b,c,d = map(ast.Var, ('a','b','c','d'))
    zero = ast.Const(0)
    third = -2 if signed else 2
    original = ast.Ite(ast.Eq(c,zero), zero,
               ast.Ite(ast.Eq(c,ast.Const(1)), ast.Mul(b,d),
               ast.Ite(ast.Eq(c,ast.Const(third)), ast.Mul(a,d), ast.Mul(a,b))))
    candidate = factor_mux_products(original, {'c': 2}, signed)
    assert isinstance(candidate, ast.Mul)
    for x,y,z,raw in itertools.product(range(3), range(3), range(3), range(4)):
        val = raw - 4 if signed and raw >= 2 else raw
        env = {'a':x,'b':y,'d':z,'c':val}
        assert ast.evaluate(candidate, env) == ast.evaluate(original, env)


def test_priority_arithmetic_shares_bias_across_sign_and_default_cases():
    from netx.expr.share import compact_priority_arithmetic, shared_cost

    x, y, a, b, c, default, flag, first, second, third = map(
        ast.Var, ('x', 'y', 'a', 'b', 'c', 'default', 'flag', 'first', 'second', 'third'))
    tail = ast.Ite(first, x+a, ast.Ite(second, x+b, ast.Ite(third, x+c, default)))
    original = ast.Ite(flag, ast.Neg(tail), tail) + ast.Ite(flag, x+y, default)
    candidate = compact_priority_arithmetic(original, lambda: None)
    assert shared_cost({'y':candidate}) < shared_cost({'y':original})
    for bits in itertools.product(range(2),repeat=4):
        for values in ((-8, 1, 2, -3, -5, -1),(7, -4, -6, 5, 3, 0),(0, 0, 0, 0, 0, 0)):
            env = dict(zip(('flag','first','second','third','x','y','a','b','c','default'), bits+values))
            assert ast.evaluate(candidate,env) == ast.evaluate(original,env)


def test_strict_affine_predicates_share_independently_sign_selected_operands():
    from netx.expr.share import shared_cost
    from netx.regress.comparison import factor_signed_comparison_muxes

    x, y, z = [ast.Mod2k(ast.Var(name),3,True) for name in ('x','y','z')]
    u, v = map(ast.Var, ('u','v'))
    twice_minus = ast.Const(2)*y-z
    low = ast.Ite(v,ast.Cmp('<',x,z),ast.Cmp('<',x,twice_minus))
    high = ast.Ite(v,ast.Cmp('>',x,twice_minus),ast.Cmp('>',x,z))
    original = {'q':ast.Ite(u,high,low), 'plain':ast.Cmp('<',y,z)}
    result = factor_signed_comparison_muxes(original)
    assert result['plain'] == original['plain']
    assert shared_cost(result) < shared_cost(original)
    for values in itertools.product(range(8),range(8),range(8),range(2),range(2)):
        env = dict(zip(('x','y','z','u','v'),values))
        assert ast.evaluate(result['q'],env) == ast.evaluate(original['q'],env)


def test_typed_polynomial_replays_a_raw_bit_conditional_at_output_width():
    from netx.verify import polynomial_rtl

    selector, a, b = map(ast.Var, ('selector','a','b'))
    expression = ast.Ite(selector, a+b, b-a)
    widths = {'selector':1,'a':3,'b':3}
    polynomial = polynomial_rtl.specification(expression,widths,5,set())
    for flag, left, right in itertools.product(range(2),range(8),range(8)):
        env = dict(selector=flag, a=left, b=right)
        total = sum(value for term,value in polynomial.items()
                    if term is None or all((env[name] >> bit) & 1 for name,bit in term))
        assert total % 32 == ast.evaluate(expression,env) % 32
    with pytest.raises(ValueError, match='unsupported specification operation Ite'):
        polynomial_rtl.specification(expression,dict(widths,selector=2),5,set())
