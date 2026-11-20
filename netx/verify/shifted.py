"""Certify a right-shifted polynomial by bounding its exact low remainder.

For an integer p, a w-bit y and ANY k-bit low value l,
    (y * 2**k + l) == p (mod 2**(w+k))
implies y == (p >> k) (mod 2**w). Low-bit synthesis is only a proof
proposal: a wrong low circuit can prevent success, never justify a wrong y.
"""
from __future__ import annotations
from dataclasses import replace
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


def _prove_residual(nl, po, expr, signed, deadline):
    """Enumerate every assignment of the exact modular difference's support."""
    from netx.poly.adders import recover_polynomials
    from .polynomial_rtl import from_native, specification

    precision = po.width + expr.k
    modulus = 1 << precision
    widths = {w.name: w.width for w in nl.in_words}
    expected = specification(expr.a, widths, precision, signed, cap=20_000)
    view = replace(nl, net_names=dict(nl.net_names))
    bits = [view.get_const(0)] * expr.k + po.bits
    view.out_words = [Word(po.name, bits, False)]
    view.pos = bits
    polys, observations = recover_polynomials(
        view, deadline=deadline, max_queries=0, max_terms=20_000, backend='weighted'
    )
    shifted = polys[po.name]
    if shifted is None:
        return None
    actual = from_native(shifted, view.in_words)
    residual = {}
    support = set()
    for term in expected.keys() | actual.keys():
        coefficient = (expected.get(term, 0) - actual.get(term, 0)) % modulus
        if coefficient:
            residual[term] = coefficient
            if term is not None:
                support.update(term)
                if len(support) > 15:
                    return None

    positions = {bit: i for i, bit in enumerate(sorted(support))}
    values = [0] * (1 << len(positions))
    for term, coefficient in residual.items():
        index = sum(1 << positions[bit] for bit in term) if term is not None else 0
        values[index] = coefficient
    # The subset zeta transform evaluates the multilinear polynomial on every
    # assignment to its support. All other independent inputs have simplified
    # out of this exact difference.
    for i in range(len(positions)):
        if time.monotonic() >= deadline:
            return None
        step = 1 << i
        for block in range(0, len(values), step * 2):
            for j in range(block + step, block + 2 * step):
                values[j] = (values[j] + values[j - step]) % modulus
    # Since the shifted circuit has k zero low bits, a residual in [0, 2**k)
    # must equal p's low bits and leave the claimed high bits unchanged.
    if max(values) >= 1 << expr.k or time.monotonic() >= deadline:
        return None
    return {
        'status': 'proved', 'support_bits': len(support), 'terms': len(residual),
        'view_digest': observations['view_digest'], 'relation_digest': observations['relation_digest'],
    }


def prove_canonical_shift(canonical, original, word, expr, timeout, root):
    """Link an exact shifted residual on the native graph to the raw graph."""
    from .decomposition import original_bridge
    from .range_casts import strip_proven_casts

    deadline = time.monotonic() + timeout
    widths = {w.name: w.width for w in canonical.in_words}
    native = next((w for w in canonical.out_words if w.name == word.name), None)
    try:
        expr, _ = strip_proven_casts(expr, widths)
        expr = _unwrapped(expr, word.width)
        if (native is None or native.width != word.width or not supports(expr, word.width, widths)
                or word.width + expr.k > 128):
            return None
        residual = _prove_residual(canonical, native, expr, set(), deadline)
        left = deadline - time.monotonic()
        if residual is None or left <= 0:
            return None
        bridge = original_bridge(canonical, original, root, left, direct_aig=True)
        if bridge['status'] != 'proved' or time.monotonic() >= deadline:
            return None
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError):
        return None
    return {'shift': expr.k, 'residual': residual, 'original_bridge': bridge}


def prove(nl,po,expr,signed,timeout,workdir=None,max_shift=64):
    """Prove the actual shifted result by exact range or augmented equality."""
    from . import sca
    from .cec import _to_aig
    from .diagnostics import emit, stage
    widths={w.name:w.width for w in nl.in_words}
    expr=_unwrapped(expr,po.width)
    if timeout<=0 or not supports(expr,po.width,widths,max_shift):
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
        if 1024 < len(nl.gates) <= 16384 and po.width + expr.k <= 128:
            residue_budget = min(30., remaining() / 4)
            with stage('shifted-polynomial-residual', residue_budget) as observation:
                try:
                    certificate = _prove_residual(nl, po, expr, signed, time.monotonic() + residue_budget)
                except (ValueError, KeyError, RecursionError) as exc:
                    observation['reason'] = f'{type(exc).__name__}: {exc}'[:500]
                    certificate = None
                if certificate is not None and remaining() > 0:
                    observation.update(certificate)
                    return f"shifted-polynomial({expr.k} bits; weighted residual on {certificate['support_bits']} bits)"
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
        emit('preprocessing', stage='shifted-polynomial', status='unknown',
             reason=f'{type(exc).__name__}: {exc}'[:500])
        return None
    return None
