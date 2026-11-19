"""Exhaustive small-control partitioning for arithmetic equivalence proofs.

A branch is a complete assignment to selected primary-input words. Every
assignment is visited; each residual data path must be proved independently.
Simulation, incomplete coverage and unknown leaf proofs never establish success.
"""
from __future__ import annotations
from itertools import product
import time
from netx.circuit.netlist import Netlist, Word, Gate
from netx.expr import ast
from netx.expr.simplify import simplify
from . import sca


def specialize(expr, values):
    """Exact integer substitution and constant folding, including predicates."""
    expr=ast.substitute(expr,{name:ast.Const(value) for name,value in values.items()})
    def fold(node):
        if isinstance(node,(ast.Const,ast.Var)):return node
        if isinstance(node,ast.Concat):
            rebuilt=ast.Concat(tuple((fold(part),width) for part,width in node.parts))
        else:
            fields={name:getattr(node,name) for name in node.__dataclass_fields__}
            rebuilt=type(node)(**{name:fold(value) if isinstance(value,ast.Expr) else value for name,value in fields.items()})
        if not ast.variables(rebuilt):return ast.Const(ast.evaluate(rebuilt,{}))
        if isinstance(rebuilt,ast.Ite) and isinstance(rebuilt.c,ast.Const):
            return rebuilt.t if rebuilt.c.val else rebuilt.f
        if isinstance(rebuilt,(ast.BitAnd,ast.BitOr,ast.BitXor)):
            a,b=rebuilt.a,rebuilt.b
            if isinstance(a,ast.Const):a,b=b,a
            if isinstance(b,ast.Const):
                if b.val==0:return ast.Const(0) if isinstance(rebuilt,ast.BitAnd) else a
                if b.val==-1 and isinstance(rebuilt,ast.BitAnd):return a
        return rebuilt
    return simplify(fold(expr))


def circuit(nl, po, fixed):
    """Exact combinational cofactor with Boolean constant/identity propagation."""
    widths={w.name:w.width for w in nl.in_words}
    if set(fixed)-widths.keys() or any(type(v) is not int or not 0<=v<(1<<widths[n]) for n,v in fixed.items()):
        raise ValueError('invalid complete-word cofactor assignment')
    bit_values = {}
    remaining_words = []
    for word in nl.in_words:
        if word.name in fixed:
            bit_values.update({bit: (fixed[word.name] >> i) & 1 for i, bit in enumerate(word.bits)})
        else:
            remaining_words.append(word)
    return _fold_circuit(nl, po, bit_values, remaining_words)


def _fold_circuit(nl, po, bit_values, remaining_words):
    """Fold validated assignments and preserve the caller's remaining PI layout."""
    view=Netlist(name=nl.name,n_nets=nl.n_nets,net_names=dict(nl.net_names),const0=nl.const0,const1=nl.const1)
    zero,one=view.get_const(0),view.get_const(1)
    constants={zero:0,one:1}
    alias = {bit: one if value else zero for bit, value in bit_values.items()}
    view.in_words = [Word(word.name, list(word.bits), True) for word in remaining_words]
    view.pis=[bit for word in view.in_words for bit in word.bits]
    ref=lambda bit:alias.get(bit,bit)
    for gate in nl.topo_gates():
        ins=[ref(bit) for bit in gate.ins]
        base={'not':'buf','nand':'and','nor':'or','xnor':'xor'}.get(gate.kind,gate.kind)
        invert=gate.kind in ('not','nand','nor','xnor')
        value=None
        if base=='buf':
            if ins[0] in constants:value=constants[ins[0]]
        elif base in ('and','or'):
            decisive=0 if base=='and' else 1
            if any(constants.get(bit)==decisive for bit in ins):value=decisive
            else:
                ins=[bit for bit in ins if bit not in constants]
                if not ins:value=1-decisive
        elif base=='xor':
            invert ^= bool(sum(constants.get(bit,0) for bit in ins)%2)
            ins=[bit for bit in ins if bit not in constants]
            if not ins:value=0
        else:raise ValueError('unsupported gate '+gate.kind)
        if value is not None:alias[gate.out]=one if value^invert else zero
        elif len(ins)==1:
            if invert:view.gates.append(Gate('not',gate.out,tuple(ins)))
            else:alias[gate.out]=ins[0]
        else:
            kind={'and':'nand','or':'nor','xor':'xnor'}[base] if invert else base
            view.gates.append(Gate(kind,gate.out,tuple(ins)))
    target=Word(po.name,[ref(bit) for bit in po.bits],False)
    view.out_words=[target];view.pos=list(target.bits)
    _,view.gates=view.fanin_cone(target.bits)
    return view,target


def prove(nl,po,expr,signed,timeout,workdir=None,max_control_bits=4):
    """Return a proof-method description only after complete branch coverage."""
    used=ast.variables(expr)
    controls=[w for w in nl.in_words if w.name in used and w.width<=max_control_bits]
    bits=sum(w.width for w in controls)
    if not controls or bits>max_control_bits:
        from .diagnostics import emit
        emit('eligibility', stage='control-cofactors', status='unsupported',
             reason=f'control input bits {bits}; supported range 1..{max_control_bits}')
        return None
    started=time.monotonic();cases=[]
    widths={w.name:w.width for w in nl.in_words if w not in controls}
    for values in product(*(range(1<<w.width) for w in controls)):
        fixed=dict(zip((w.name for w in controls),values))
        interpreted={w.name:v-(1<<w.width) if w.name in signed and w.width>1 and v>>(w.width-1) else v
                     for w,v in zip(controls,values)}
        leaf=specialize(expr,interpreted)
        if not isinstance(leaf,ast.Const) and not sca.supports(leaf,po.width,widths,signed):return None
        cases.append((fixed,leaf))
    methods=[]
    for index,(fixed,leaf) in enumerate(cases):
        remaining=timeout-(time.monotonic()-started)
        if remaining<=0:return None
        view,target=circuit(nl,po,fixed)
        if isinstance(leaf,ast.Const):
            if all(bit in (view.const0,view.const1) for bit in target.bits):
                value=sum((bit==view.const1)<<i for i,bit in enumerate(target.bits))
                if value!=leaf.val&((1<<po.width)-1):return None
                methods.append('structural-constant')
            else:
                # Reconvergent paths can cancel to a constant without local
                # propagation seeing it (e.g. a zeroed multiplier). Prove the
                # whole residual output with ABC instead of guessing zero.
                import tempfile
                from .cec import _miter
                from netx.expr.ast import expr_to_verilog
                candidate=expr_to_verilog('top',view.in_words,{target.name:(leaf,target.width,False)},signed-set(fixed))
                with tempfile.TemporaryDirectory(prefix='netx-cofactor-',dir=workdir) as branch:
                    status,_=_miter(view,target,candidate,{},remaining/(len(cases)-index),branch)
                if status!='equiv':return None
                methods.append('abc-constant')
        else:
            backend=sca.prove(view,target,leaf,signed-set(fixed),remaining/(len(cases)-index),workdir)
            if backend is None:return None
            methods.append(backend)
    if time.monotonic()-started>timeout:return None
    return f'exhaustive-control-cofactors({bits} bits, {len(cases)} cases; '+','.join(sorted(set(methods)))+')'
