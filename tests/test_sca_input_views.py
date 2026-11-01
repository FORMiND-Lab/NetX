"""Check the polynomial bridge for explicit input bit-vector views."""
import itertools
import re
import pytest
from netx.expr import ast
from netx.verify import sca
from netx.verify.cec import signed_env


def evaluate_spec(spec, raw, widths):
    bits=[]
    for name,width in widths.items():bits.extend((raw[name]>>i)&1 for i in range(width))
    def value(match):
        width,offset=map(int,match.groups())
        return str(sum(bits[offset+i]<<i for i in range(width)))
    return eval(re.sub(r'\[(\d+):(\d+)\]',value,spec),{'__builtins__':{}},{})


def test_explicit_native_and_narrow_views_match_all_bit_patterns():
    widths={'a':4,'b':3};offsets={'a':(0,4),'b':(4,3)}
    views=[]
    for name,width in widths.items():
        for k in range(1,width+1):
            views.extend(ast.Mod2k(ast.Var(name),k,signed) for signed in (False,True))
        views.extend(ast.Slice(ast.Var(name),hi,lo) for hi in range(width) for lo in range(hi+1))
    for view in views:
        expr=ast.Add(ast.Mul(view,ast.Var('b')),ast.Var('a'))
        assert sca.split_polynomial(expr,10,widths) is not None
        for signed in (set(),{'a'},{'b'},{'a','b'}):
            spec=sca._spec(expr,offsets,signed)
            for a,b in itertools.product(range(16),range(8)):
                raw={'a':a,'b':b}
                assert evaluate_spec(spec,raw,widths)==ast.evaluate(expr,signed_env(raw,widths,signed))


def test_general_arithmetic_truncation_and_unknown_width_fail_closed():
    widths={'a':4,'b':3}
    # Carries discarded below the result width cannot be ignored.
    truncated=ast.Mod2k(ast.Add(ast.Var('a'),ast.Var('b')),3,False)
    assert sca.split_polynomial(truncated,10,widths) is None
    assert sca.split_polynomial(ast.Mod2k(ast.Var('missing'),3,False),10,widths) is None
    assert sca.split_polynomial(ast.Slice(ast.Var('a'),5,0),10,widths) is None
    # Truncation above the observed output remains transparently safe.
    assert sca.split_polynomial(truncated,3,widths) is not None


def test_prove_routes_explicit_input_views_to_arithmetic_backend(tmp_path,monkeypatch):
    from netx.circuit.verilog import parse_verilog_netlist
    path=tmp_path/'p.v';path.write_text('module top(a,b,y);input a,b;output [1:0] y;xor g(y[0],a,b);and h(y[1],a,b);endmodule')
    nl=parse_verilog_netlist(path.read_text());calls=[]
    def backend(aag,spec,signed,work,timeout,backend):
        calls.append(spec)
        return {'status':'equiv','backend':'test-backend'}
    monkeypatch.setattr(sca,'prove_aig',backend)
    from netx.verify import scoped_polynomial
    monkeypatch.setattr(scoped_polynomial,'prove',lambda *a,**k:{'status':'unknown','reason':'external-backend routing test'})
    expr=ast.Add(ast.Mod2k(ast.Var('a'),1,False),ast.Mod2k(ast.Var('b'),1,False))
    assert sca.prove(nl,nl.out_words[0],expr,set(),1)=='test-backend'
    assert calls


def test_nested_low_bit_casts_preserve_all_signed_interpretations():
    from netx.expr.simplify import simplify
    widths={'a':4};offsets={'a':(0,4)}
    for inner in range(1,5):
        for outer in range(1,inner+1):
            for si,so in itertools.product((False,True),repeat=2):
                original=ast.Mod2k(ast.Mod2k(ast.Var('a'),inner,si),outer,so)
                normalized=simplify(original)
                assert normalized==ast.Mod2k(ast.Var('a'),outer,so)
                proof=sca.split_polynomial(original,8,widths)
                assert proof is not None
                for signed in (set(),{'a'}):
                    spec=sca._spec(proof[0],offsets,signed)
                    for raw in range(16):
                        env=signed_env({'a':raw},widths,signed)
                        assert ast.evaluate(original,env)==ast.evaluate(normalized,env)==evaluate_spec(spec,{'a':raw},widths)


def test_widening_a_signed_narrow_cast_is_not_erased():
    from netx.expr.simplify import simplify
    expr=ast.Mod2k(ast.Mod2k(ast.Var('a'),3,True),4,False)
    assert simplify(expr)==expr
    assert ast.evaluate(expr,{'a':4})==12
    assert ast.evaluate(ast.Mod2k(ast.Var('a'),4,False),{'a':4})==4
    assert sca.split_polynomial(expr,8,{'a':4}) is None


def test_input_masks_and_right_shifts_are_exact_polynomial_bit_views():
    widths={'a':4,'b':3};offsets={'a':(0,4),'b':(4,3)}
    for name,width in widths.items():
        views=[ast.Shr(ast.Var(name),k) for k in range(width)]
        views += [ast.BitAnd(ast.Var(name),ast.Const((1<<k)-1)) for k in range(1,width+1)]
        for view in views:
            expr=ast.Add(ast.Mul(view,ast.Var('b')),ast.Var('a'))
            assert sca.split_polynomial(expr,10,widths) is not None
            for signed in (set(),{'a'},{'b'},{'a','b'}):
                spec=sca._spec(expr,offsets,signed)
                for a,b in itertools.product(range(16),range(8)):
                    raw={'a':a,'b':b}
                    assert evaluate_spec(spec,raw,widths)==ast.evaluate(expr,signed_env(raw,widths,signed))


def test_general_shifts_masks_and_unknown_input_views_are_not_polynomials():
    a=ast.Var('a');widths={'a':4}
    unsupported=[ast.Shr(a,-1),ast.Shr(a,4),ast.Shr(ast.Add(a,ast.Const(1)),1),
                 ast.Shr(ast.Var('unknown'),1),ast.BitAnd(a,ast.Const(5)),
                 ast.BitAnd(a,ast.Const(31)),ast.BitAnd(ast.Add(a,a),ast.Const(3))]
    for expr in unsupported:
        assert sca.split_polynomial(expr,10,widths) is None
