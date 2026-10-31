"""Certify a right-shifted polynomial by proving an augmented output.

For an integer p, a w-bit y and ANY k-bit low value l,
    (y * 2**k + l) == p (mod 2**(w+k))
implies y == (p >> k) (mod 2**w). Low-bit synthesis is only a proof
proposal: a wrong low circuit can prevent success, never justify a wrong y.
"""
from __future__ import annotations
import subprocess
import tempfile
import time
from pathlib import Path
from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Gate, Netlist, Word
from netx.expr import ast


def _adjoin(nl, po, low):
    """Connect a synthesized low circuit to the SAME original input bits."""
    inputs={ast.verilog_name(w.name):w for w in nl.in_words}
    if len(inputs)!=len(nl.in_words):raise ValueError('ambiguous normalized input names')
    if (len(low.in_words)!=len(inputs) or
        {(w.name,w.width) for w in low.in_words}!={(n,w.width) for n,w in inputs.items()}):
        raise ValueError('low-bit input interface mismatch')
    if len(low.out_words)!=1:raise ValueError('expected one low-bit output')
    _,cone=nl.fanin_cone(po.bits)
    view=Netlist(name=nl.name,n_nets=nl.n_nets,net_names=dict(nl.net_names),
                 gates=list(cone),pis=list(nl.pis),
                 in_words=[Word(w.name,list(w.bits),True) for w in nl.in_words],
                 const0=nl.const0,const1=nl.const1)
    mapping={b:inputs[w.name].bits[i] for w in low.in_words for i,b in enumerate(w.bits)}
    if low.const0 is not None:mapping[low.const0]=view.get_const(0)
    if low.const1 is not None:mapping[low.const1]=view.get_const(1)
    for bit in range(low.n_nets):
        if bit not in mapping:mapping[bit]=view.new_net()
    view.gates.extend(Gate(g.kind,mapping[g.out],tuple(mapping[b] for b in g.ins)) for g in low.topo_gates())
    target=Word(po.name,[mapping[b] for b in low.out_words[0].bits]+list(po.bits),False)
    view.out_words=[target];view.pos=list(target.bits)
    return view,target


def _unwrapped(expr,width):
    """Remove only output-width-preserving casts; narrow truncation is semantic."""
    from .sca import _transparent
    while _transparent(expr,width):
        expr=expr.a
    return expr


def supports(expr,width,widths,max_shift=64):
    """Recognize a bounded root shift of a polynomial, without claiming proof."""
    from . import sca
    expr=_unwrapped(expr,width)
    return (isinstance(expr,ast.Shr) and 0<expr.k<=max_shift and
            sca.split_polynomial(expr.a,width+expr.k,widths) is not None)


def prove(nl,po,expr,signed,timeout,workdir=None,max_shift=64):
    """Return a proof method only after exact augmented polynomial proof."""
    from . import sca
    from .cec import _to_aig
    widths={w.name:w.width for w in nl.in_words}
    expr=_unwrapped(expr,po.width)
    if timeout<=0 or not supports(expr,po.width,widths,max_shift):
        from .diagnostics import emit
        emit('eligibility', stage='shifted-polynomial', status='unsupported',
             reason='nonpositive budget or expression outside supported polynomial/shift shapes')
        return None
    started=time.monotonic()
    def remaining():
        left=timeout-(time.monotonic()-started)
        if left<=0:raise TimeoutError('shifted polynomial proof deadline')
        return left
    name='netx_shift_low'
    used={ast.verilog_name(w.name) for w in nl.in_words}
    while name in used:name+='x'
    try:
        with tempfile.TemporaryDirectory(prefix='netx-shift-proof-',dir=workdir) as tmp:
            tmp=Path(tmp);source,aig=tmp/'low.v',tmp/'low.aig'
            source.write_text(ast.expr_to_verilog('top',nl.in_words,{name:(expr.a,expr.k,False)},signed))
            _to_aig(str(source),str(aig),'top',remaining())
            low=parse_aiger(str(aig))
            if len(low.out_words)!=1 or low.out_words[0].width!=expr.k:return None
            view,target=_adjoin(nl,po,low)
            method=sca.prove(view,target,expr.a,signed,remaining(),workdir)
            if method and remaining()>0:return f'shifted-polynomial({expr.k} bits; {method})'
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        from .diagnostics import emit
        emit('preprocessing', stage='shifted-polynomial', status='unknown',
             reason=f'{type(exc).__name__}: {exc}'[:500])
        return None
    return None
