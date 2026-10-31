"""Prove emitted mask rewrites, including underflow and signed comparisons."""
import builtins
from types import SimpleNamespace
import pytest
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.expr.ast import Var,Const,Sub,BitAnd,Cmp,Shr,expr_to_verilog
from netx.verify.cec import _to_aig,check_expr
from netx.providers.rtl_cost import audit_result


@pytest.mark.parametrize('mask',[0,1,7,31,255,10,-1])
@pytest.mark.parametrize('signed',[False,True])
@pytest.mark.parametrize('reverse',[False,True])
def test_mask_emission_matches_integer_semantics_at_actual_ports(tmp_path,mask,signed,reverse):
    x=Var('x');value=Sub(Const(1),x);m=Const(mask)
    expr=BitAnd(m,value) if reverse else BitAnd(value,m)
    words=[Word('x',list(range(5)),True)];marked={'x'} if signed else set()
    outputs={'y':(expr,10,False),'less':(Cmp('<',expr,x),1,False),'shift':(Shr(expr,2),8,False)}
    text=expr_to_verilog('top',words,outputs,marked)
    if mask in [0,1,7,31,255]:assert ' & ' not in text
    else:assert ' & ' in text  # arbitrary/negative masks must not become low-bit views
    p=tmp_path/'candidate.v';p.write_text(text);aig=tmp_path/'candidate.aig'
    _to_aig(str(p),str(aig),'top',30);nl=parse_aiger(str(aig))
    for output in nl.out_words:
        proof=check_expr(nl,output,outputs[output.name][0],signed_inputs=marked,abc_timeout=30)
        assert proof.status=='equiv' and proof.detail=='exhaustive'


def test_actual_cost_rejects_equivalent_but_unreduced_artifact(tmp_path):
    text='module top(a,b,y);input [3:0] a,b;output [3:0] y;assign y=a&b;endmodule'
    p=tmp_path/'original.v';p.write_text(text)
    r=audit_result(SimpleNamespace(path=p),{'artifact_status':'proved','status':'proved','candidate_verilog':text})
    assert r['status']=='proved' and r['quality_accepted'] is None
    c=r['rtl_cost_audit'];assert c['candidate_cost']==c['original_cost']==4
    assert c['reduction'] is None and c['original_gate_count'] is None
    assert c['passes_reduction_threshold'] is None  # Behavioral source is not the contest's primitive input.


def test_source_scoring_failure_does_not_erase_semantic_proof(tmp_path):
    p=tmp_path/'original.aig';p.write_bytes(b'aig')
    r=audit_result(SimpleNamespace(path=p),{'status':'proved','artifact_status':'proved','candidate_verilog':'module top(a,y);input a;output y;assign y=a;endmodule'})
    assert r['status']=='proved' and r['quality_accepted'] is None
    assert r['rtl_cost_audit']['status']=='partial' and r['rtl_cost_audit']['candidate_cost']==0
    assert r['rtl_cost_audit']['original_cost'] is None


def test_missing_optional_scorer_is_not_zero_cost_or_acceptance(tmp_path,monkeypatch):
    p=tmp_path/'original.v';p.write_text('module top(a,y);input a;output y;buf b(y,a);endmodule')
    original=builtins.__import__
    def absent(name,*args,**kwargs):
        if name=='exp.rtl_cost':raise ImportError('scoring extra absent')
        return original(name,*args,**kwargs)
    monkeypatch.setattr(builtins,'__import__',absent)
    r=audit_result(SimpleNamespace(path=p),{'status':'proved','artifact_status':'proved','candidate_verilog':'module top(a,y);input a;output y;assign y=a;endmodule'})
    assert r['status']=='proved' and r['quality_accepted'] is None
    assert r['rtl_cost_audit']['status']=='unavailable' and r['rtl_cost_audit']['candidate_cost'] is None


def test_unproved_zero_cost_candidate_cannot_pass_quality(tmp_path):
    p=tmp_path/'original.v';p.write_text('module top(a,y);input a;output y;buf b(y,a);endmodule')
    r=audit_result(SimpleNamespace(path=p),{'status':'unknown','artifact_status':'unknown','candidate_verilog':'module top(a,y);input a;output y;assign y=a;endmodule'})
    assert r['rtl_cost_audit']['passes_reduction_threshold'] is True
    assert r['quality_accepted'] is False and r['status']=='unknown'
