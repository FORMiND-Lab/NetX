import itertools
import numpy as np
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.sim import simulate,pack_word_values,unpack_word_values
from netx.expr import ast
from netx.verify import cofactor
from netx.verify.cec import signed_env

TEXT='''module top(a,b,c,y);input a,b;input [1:0] c;output y;
wire x,nc,p,q;xor g(x,a,b);not n(nc,c[0]);and h(p,nc,x);and i(q,c[0],a);or j(y,p,q);endmodule'''


def value(nl,po,env):
    inputs={}
    for word in nl.in_words:inputs.update(pack_word_values(word,[env[word.name]],1))
    return unpack_word_values(po,simulate(nl,inputs,1),1)[0]


def test_boolean_cofactors_match_original_all_assignments_and_leave_it_unchanged():
    nl=parse_verilog_netlist(TEXT);before=list(nl.gates)
    for c in range(4):
        view,target=cofactor.circuit(nl,nl.out_words[0],{'c':c})
        assert [w.name for w in view.in_words]==['a','b']
        for a,b in itertools.product(range(2),repeat=2):
            assert value(view,target,{'a':a,'b':b})==value(nl,nl.out_words[0],{'a':a,'b':b,'c':c})
    assert nl.gates==before and len(nl.in_words)==3


def test_signed_predicate_specialization_and_boolean_identities():
    expr=ast.Ite(ast.Cmp('<',ast.Var('c'),ast.Const(0)),ast.Mul(ast.Var('a'),ast.Var('c')),ast.BitOr(ast.Var('a'),ast.Const(0)))
    for c in range(4):
        env=signed_env({'c':c,'a':5},{'c':2,'a':4},{'c'})
        leaf=cofactor.specialize(expr,{'c':env['c']})
        assert ast.evaluate(leaf,{'a':5})==ast.evaluate(expr,env)
        assert 'c' not in ast.variables(leaf)


def test_every_branch_is_required_and_unknown_does_not_prove(monkeypatch):
    nl=parse_verilog_netlist(TEXT)
    # Restrict partitioning to c by giving data ports native widths > 4;
    # unused bits are genuine free inputs and do not affect the circuit.
    for word in nl.in_words[:2]:
        word.bits.extend(nl.new_net(word.name+str(i)) for i in range(1,5))
    nl.pis=[bit for word in nl.in_words for bit in word.bits]
    expr=ast.Ite(ast.BitAnd(ast.Var('c'),ast.Const(1)),ast.Var('a'),ast.Add(ast.Var('a'),ast.Var('b')))
    calls=[]
    def prove(view,target,leaf,*args):
        calls.append(leaf)
        for a,b in itertools.product(range(32),repeat=2):
            if value(view,target,{'a':a,'b':b})!=(ast.evaluate(leaf,{'a':a,'b':b})&1):return None
        return 'exhaustive-test'
    monkeypatch.setattr(cofactor.sca,'prove',prove)
    assert '4 cases' in cofactor.prove(nl,nl.out_words[0],expr,set(),10)
    assert len(calls)==4
    calls.clear()
    def unknown(*args):calls.append(None);return None
    monkeypatch.setattr(cofactor.sca,'prove',unknown)
    assert cofactor.prove(nl,nl.out_words[0],expr,set(),10) is None
    assert len(calls)==1
    assert cofactor.prove(nl,nl.out_words[0],expr,set(),0) is None


def test_reconvergent_constant_branch_needs_an_actual_proof(monkeypatch):
    text='module top(a,b,c,y);input [4:0] a,b;input c;output y;wire na,z,x,p,q,nc;not n(na,a[0]);xnor k(z,a[0],na);and h(x,a[0],b[0]);not j(nc,c);and l(p,z,nc);and m(q,x,c);or o(y,p,q);endmodule'
    nl=parse_verilog_netlist(text)
    expr=ast.Ite(ast.Var('c'),ast.Mul(ast.Var('a'),ast.Var('b')),ast.Const(0))
    def prove(view,target,leaf,*args):
        for a,b in itertools.product(range(32),repeat=2):
            if value(view,target,{'a':a,'b':b})!=(ast.evaluate(leaf,{'a':a,'b':b})&1):return None
        return 'exhaustive-test'
    monkeypatch.setattr(cofactor.sca,'prove',prove)
    assert 'abc-constant' in cofactor.prove(nl,nl.out_words[0],expr,set(),10)
    wrong=ast.Ite(ast.Var('c'),expr.t,ast.Const(1))
    assert cofactor.prove(nl,nl.out_words[0],wrong,set(),10) is None


def test_all_primitive_polarities_and_multi_input_constants():
    text='module top(a,b,c,y);input a,b;input [1:0] c;output [7:0] y;nand n(y[0],a,b,c[0]);nor r(y[1],a,b,c[1]);xnor x(y[2],a,b,c[0],c[1]);and d(y[3],a,b,c[0],c[1]);or o(y[4],a,b,c[0],c[1]);xor q(y[5],a,b,c[0],c[1]);buf f(y[6],c[0]);not i(y[7],c[1]);endmodule'
    nl=parse_verilog_netlist(text)
    for c in range(4):
        view,target=cofactor.circuit(nl,nl.out_words[0],{'c':c})
        for a,b in itertools.product(range(2),repeat=2):
            assert value(view,target,{'a':a,'b':b})==value(nl,nl.out_words[0],{'a':a,'b':b,'c':c})
