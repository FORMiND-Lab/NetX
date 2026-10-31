"""Native signed views need their sign bit, not arbitrary 128-bit arithmetic."""
import re
from netx.circuit.netlist import Word
from netx.circuit.aiger import parse_aiger
from netx.expr.ast import Var,Const,Add,Sub,Mul,Mod2k,expr_to_verilog
from netx.verify.cec import _to_aig,check_expr


def test_nested_signed_cast_modular_emit_preserves_all_inputs(tmp_path):
    a,b=Var('a'),Var('b');words=[Word('a',list(range(5)),True),Word('b',list(range(5,10)),True)]
    expressions=[
        Add(Mul(Const(-37),Mod2k(a,5,True)),Mul(Const(53),Mod2k(b,5,True))),
        Mod2k(Sub(Mod2k(Add(a,b),4,True),Mod2k(Sub(a,b),3,True)),7,False),
        Mul(Mod2k(Mod2k(a,4,True),8,True),Mod2k(Sub(b,Const(31)),6,True)),
    ]
    for i,expr in enumerate(expressions):
        text=expr_to_verilog('top',words,{'y':(expr,13,False)})
        assert '[127:0]' not in text
        source=tmp_path/f'candidate{i}.v';source.write_text(text);aig=tmp_path/f'candidate{i}.aig'
        _to_aig(str(source),str(aig),'top',30);nl=parse_aiger(str(aig))
        proof=check_expr(nl,nl.out_words[0],expr,abc_timeout=30)
        assert proof.status=='equiv' and proof.detail=='exhaustive'
