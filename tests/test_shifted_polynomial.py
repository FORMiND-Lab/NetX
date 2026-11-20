"""Exhaustively validate the high/low augmentation proof, including failure paths."""
import itertools
import time
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.expr import ast
from netx.verify import sca,shifted
from netx.verify.cec import _to_aig,signed_env


def synthesize(tmp_path,expr,width,signed):
    words=[Word('a',list(range(4)),True),Word('b',list(range(4,8)),True)]
    source=tmp_path/'target.v';aig=tmp_path/'target.aig'
    source.write_text(ast.expr_to_verilog('top',words,{'y':(expr,width,False)},signed))
    _to_aig(str(source),str(aig),'top',10)
    return parse_aiger(str(aig))


def exhaustive_backend(view,target,expr,signed,*_):
    widths={w.name:w.width for w in view.in_words}
    envs=[dict(zip(widths,values)) for values in itertools.product(*(range(1<<n) for n in widths.values()))]
    result=sim_words(view,{n:[e[n] for e in envs] for n in widths})[target.name]
    expected=[ast.evaluate(expr,signed_env(e,widths,signed))&((1<<target.width)-1) for e in envs]
    return 'complete-enumeration' if list(result)==expected else None


def test_augmented_proof_handles_negative_values_truncation_and_bit_order(tmp_path,monkeypatch):
    a,b=ast.Var('a'),ast.Var('b');p=ast.Sub(ast.Mul(a,b),ast.Const(5))
    monkeypatch.setattr(sca,'prove',exhaustive_backend)
    for signed in (set(),{'a'},{'a','b'}):
        for k in (1,2,3):
            expr=ast.Shr(p,k);nl=synthesize(tmp_path,expr,5,signed)
            assert shifted.prove(nl,nl.out_words[0],expr,signed,10)==f'shifted-polynomial({k} bits; complete-enumeration)'


def test_wrong_high_bits_cannot_be_hidden_by_synthesized_low_bits(tmp_path,monkeypatch):
    p=ast.Sub(ast.Mul(ast.Var('a'),ast.Var('b')),ast.Const(5));expr=ast.Shr(p,2)
    nl=synthesize(tmp_path,ast.Add(expr,ast.Const(1)),5,{'a'})
    monkeypatch.setattr(sca,'prove',exhaustive_backend)
    assert shifted.prove(nl,nl.out_words[0],expr,{'a'},10) is None


def test_weighted_residual_proves_every_assignment_and_rejects_wrong_high_slice(tmp_path):
    a, b = ast.Var('a'), ast.Var('b')
    expr = ast.Shr(ast.Sub(ast.Mul(a, b), ast.Const(5)), 3)
    signed = {'a'}
    good = synthesize(tmp_path, expr, 5, signed)
    wrong = synthesize(tmp_path, ast.Add(expr, ast.Const(1)), 5, signed)
    before = (good.n_nets, dict(good.net_names), list(good.pos), good.const0)

    proof = shifted._prove_residual(good, good.out_words[0], expr, signed, time.monotonic()+10)
    assert proof['status'] == 'proved' and proof['support_bits'] <= 6
    assert (good.n_nets, good.net_names, good.pos, good.const0) == before
    assert shifted._prove_residual(wrong, wrong.out_words[0], expr, signed, time.monotonic()+10) is None


def test_unknown_augmented_proof_and_expired_budget_do_not_prove(tmp_path,monkeypatch):
    p=ast.Mul(ast.Var('a'),ast.Var('b'));expr=ast.Shr(p,2);nl=synthesize(tmp_path,expr,5,set())
    monkeypatch.setattr(sca,'prove',lambda *a:None)
    assert shifted.prove(nl,nl.out_words[0],expr,set(),10) is None
    assert shifted.prove(nl,nl.out_words[0],expr,set(),0) is None


def test_nonpolynomial_or_excessive_shift_does_not_synthesize(tmp_path,monkeypatch):
    a,b=ast.Var('a'),ast.Var('b');nl=synthesize(tmp_path,a,5,set())
    def unexpected(*a,**kw):raise AssertionError('inapplicable proof must not synthesize')
    from netx.verify import cec
    monkeypatch.setattr(cec,'_to_aig',unexpected)
    for expr in (ast.Shr(ast.Mod2k(ast.Mul(a,b),3,False),2),ast.Shr(ast.Mul(a,b),65),ast.Shr(ast.Mul(a,b),-1)):
        assert shifted.prove(nl,nl.out_words[0],expr,set(),10) is None


def test_arithmetic_bridge_routes_only_nonpolynomial_root_shifts(tmp_path,monkeypatch):
    a,b=ast.Var('a'),ast.Var('b');expr=ast.Shr(ast.Mul(a,b),2);nl=synthesize(tmp_path,expr,5,set());calls=[]
    def check(view,po,proposal,signed,timeout,workdir):
        calls.append(proposal)
        return 'certified-shift'
    monkeypatch.setattr(shifted,'prove',check)
    assert sca.prove(nl,nl.out_words[0],expr,set(),10)=='certified-shift'
    assert calls==[expr]


def test_control_partition_requires_both_shifted_arithmetic_leaves(tmp_path,monkeypatch):
    from netx.verify import cofactor
    a,b,c=ast.Var('a'),ast.Var('b'),ast.Var('c')
    expr=ast.Ite(c,ast.Shr(ast.Mul(a,b),1),ast.Shr(ast.Add(a,b),2))
    words=[Word('a',list(range(5)),True),Word('b',list(range(5,10)),True),Word('c',[10],True)]
    source=tmp_path/'branches.v';aig=tmp_path/'branches.aig'
    source.write_text(ast.expr_to_verilog('top',words,{'y':(expr,5,False)}));_to_aig(str(source),str(aig),'top',10)
    nl=parse_aiger(str(aig));checks=[]
    def check(*args):
        checks.append(args[2])
        return exhaustive_backend(*args)
    monkeypatch.setattr(sca,'prove',check)
    assert '2 cases' in cofactor.prove(nl,nl.out_words[0],expr,set(),10)
    assert len(checks)==2 and all(isinstance(e,ast.Shr) for e in checks)
    monkeypatch.setattr(sca,'prove',lambda *args:None)
    assert cofactor.prove(nl,nl.out_words[0],expr,set(),10) is None


def test_output_width_casts_preserve_shifted_proof(tmp_path,monkeypatch):
    p=ast.Sub(ast.Mul(ast.Var('a'),ast.Var('b')),ast.Const(5));expr=ast.Shr(p,2)
    nl=synthesize(tmp_path,expr,5,{'a'});monkeypatch.setattr(sca,'prove',exhaustive_backend)
    wrappers=[ast.Mod2k(expr,5,False),ast.Mod2k(expr,5,True),ast.Mod2k(expr,9,True),
              ast.Slice(expr,4,0),ast.Slice(ast.Mod2k(expr,8,True),5,0)]
    for wrapped in wrappers:
        assert shifted.supports(wrapped,5,{'a':4,'b':4})
        assert shifted.prove(nl,nl.out_words[0],wrapped,{'a'},10)=='shifted-polynomial(2 bits; complete-enumeration)'


def test_narrow_or_shifted_slices_are_not_transparent(tmp_path,monkeypatch):
    expr=ast.Shr(ast.Mul(ast.Var('a'),ast.Var('b')),2);nl=synthesize(tmp_path,expr,5,set())
    from netx.verify import cec
    monkeypatch.setattr(cec,'_to_aig',lambda *a,**k:(_ for _ in ()).throw(AssertionError('must not synthesize')))
    for wrapped in [ast.Mod2k(expr,4,False),ast.Mod2k(expr,4,True),ast.Slice(expr,3,0),ast.Slice(expr,5,1)]:
        assert not shifted.supports(wrapped,5,{'a':4,'b':4})
        assert shifted.prove(nl,nl.out_words[0],wrapped,set(),10) is None


def test_wrong_wrapped_shift_cannot_be_proved(tmp_path,monkeypatch):
    expr=ast.Shr(ast.Mul(ast.Var('a'),ast.Var('b')),2)
    nl=synthesize(tmp_path,ast.Add(expr,ast.Const(1)),5,{'a'})
    monkeypatch.setattr(sca,'prove',exhaustive_backend)
    assert shifted.prove(nl,nl.out_words[0],ast.Mod2k(expr,5,True),{'a'},10) is None
