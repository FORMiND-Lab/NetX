"""Exact affine certificates for actual combinational Yosys word-level RTL.

Normalize modulo the requested output width over independent original INPUT
BITS. No samples, fitted coefficients, emitter identity or solver timeout can
establish a proof. Truncated arithmetic below that precision and nonlinear
products are unsupported, not approximated. Yosys supplies the independent
Verilog frontend; the specification is interpreted directly from the AST.
"""
from __future__ import annotations
import hashlib
import json
import re
import subprocess
import tempfile
from pathlib import Path
from netx.expr import ast
from netx.verify.cec import YOSYS


class Unsupported(ValueError):
    pass


def _add(a,b,mod):
    out=dict(a)
    for key,value in b.items():
        out[key]=(out.get(key,0)+value)%mod
        if not out[key]:del out[key]
    return out


def _scale(a,k,mod):return {key:(value*k)%mod for key,value in a.items() if (value*k)%mod}
def _constant(a):return not any(key is not None for key in a)
def _const(n,mod):return {None:n%mod} if n%mod else {}


def _spec(expr,widths,precision,signed):
    mod=1<<precision
    def validate(e):
        if isinstance(e,ast.Slice) and not 0<=e.lo<=e.hi:raise Unsupported('invalid slice')
        if isinstance(e,ast.Mod2k) and e.k<1:raise Unsupported('nonpositive cast width')
        if isinstance(e,ast.Concat) and any(w<1 for _,w in e.parts):raise Unsupported('nonpositive concatenation width')
        for child in ast.children(e):validate(child)
    validate(expr)
    def bit(e,i):
        if isinstance(e,ast.Var):
            width=widths[e.name]
            if i>=width:
                return {(e.name,width-1):1} if e.name in signed else {}
            return {(e.name,i):1}
        if isinstance(e,ast.Const):return _const((e.val>>i)&1,mod)
        if isinstance(e,ast.Mod2k):
            if e.k<1:raise Unsupported('nonpositive cast width')
            return bit(e.a,i) if i<e.k else bit(e.a,e.k-1) if e.signed else {}
        if isinstance(e,ast.Slice):return bit(e.a,e.lo+i) if i<=e.hi-e.lo else {}
        if isinstance(e,ast.BitNot):return _add({None:1},_scale(bit(e.a,i),-1,mod),mod)
        if isinstance(e,ast.Concat):
            for part,width in reversed(e.parts):
                if width<1:raise Unsupported('nonpositive concatenation width')
                if i<width:return bit(part,i)
                i-=width
            return {}
        raise Unsupported('narrow cast/slice of arithmetic is not bit-affine')
    def view(e):
        result={}
        for i in range(precision):result=_add(result,_scale(bit(e,i),1<<i,mod),mod)
        return result
    def rec(e):
        if isinstance(e,(ast.Var,ast.Const,ast.Slice,ast.Concat)):return view(e)
        if isinstance(e,ast.Mod2k):return rec(e.a) if e.k>=precision else view(e)
        if isinstance(e,ast.Add):return _add(rec(e.a),rec(e.b),mod)
        if isinstance(e,ast.Sub):return _add(rec(e.a),_scale(rec(e.b),-1,mod),mod)
        if isinstance(e,ast.Neg):return _scale(rec(e.a),-1,mod)
        if isinstance(e,ast.BitNot):return _add(_scale(rec(e.a),-1,mod),_const(-1,mod),mod)
        if isinstance(e,ast.Mul):
            a,b=rec(e.a),rec(e.b)
            if _constant(a):return _scale(b,a.get(None,0),mod)
            if _constant(b):return _scale(a,b.get(None,0),mod)
            raise Unsupported('nonlinear specification product')
        if isinstance(e,ast.Shl) and isinstance(e.b,ast.Const) and e.b.val>=0:
            return {} if e.b.val>=precision else _scale(rec(e.a),1<<e.b.val,mod)
        raise Unsupported('unsupported specification operation '+type(e).__name__)
    return rec(expr)


class _RTL:
    def __init__(self,module,widths):
        self.cells=module.get('cells',{});self.inputs={};self.drivers={};self.cache={};self.visiting=set()
        for name,width in widths.items():
            bits=module['ports'][name]['bits']
            if len(bits)!=width or len(set(bits))!=len(bits) or any(type(b) is not int or b in self.inputs for b in bits):raise Unsupported('aliased or non-net input ports')
            for i,b in enumerate(bits):self.inputs[b]=(name,i)
        for name,cell in self.cells.items():
            kind=cell['type'];binary=kind in ('$add','$sub','$mul')
            if not binary and kind not in ('$neg','$pos','$not'):raise Unsupported('unsupported RTL cell '+kind)
            expected={'A','B','Y'} if binary else {'A','Y'}
            if set(cell['connections'])!=expected or set(cell['port_directions'])!=expected:raise Unsupported('unexpected cell interface')
            for port in expected:
                direction='output' if port=='Y' else 'input'
                if cell['port_directions'][port]!=direction or len(cell['connections'][port])!=self.parameter(cell,port+'_WIDTH'):raise Unsupported('invalid cell width/direction')
            for port in ('A','B') if binary else ('A',):
                if self.parameter(cell,port+'_SIGNED') not in (0,1):raise Unsupported('invalid signedness')
            for i,b in enumerate(cell['connections']['Y']):
                if type(b) is not int or b in self.inputs or b in self.drivers:raise Unsupported('multiple/constant/PI output driver')
                self.drivers[b]=(name,i)
    @staticmethod
    def parameter(cell,name):
        value=cell['parameters'][name]
        if not isinstance(value,str) or not value or set(value)-{'0','1'}:raise Unsupported('unknown parameter bits')
        return int(value,2)
    def wire(self,bits,precision,signed=False):
        if not bits:raise Unsupported('empty word')
        mod=1<<precision;bits=list(bits[:precision])
        bits += [bits[-1] if signed else '0']*(precision-len(bits))
        out={};i=0
        while i<precision:
            b=bits[i]
            if b in ('0','1'):
                out=_add(out,_const(int(b)<<i,mod),mod);i+=1;continue
            if type(b) is not int:raise Unsupported('four-state or malformed wire')
            if b in self.inputs:
                out=_add(out,{self.inputs[b]:1<<i},mod);i+=1;continue
            if b not in self.drivers:raise Unsupported('floating wire')
            name,index=self.drivers[b];j=i+1
            while j<precision and self.drivers.get(bits[j])==(name,index+j-i):j+=1
            # A low-bit prefix covering all remaining demanded bits commutes
            # with modulo arithmetic. A narrower intermediate does not.
            if index!=0 or j!=precision:raise Unsupported('sliced/truncated intermediate arithmetic')
            out=_add(out,_scale(self.cell(name,precision-i),1<<i,mod),mod);i=j
        return out
    def cell(self,name,precision):
        key=(name,precision)
        if key in self.cache:return self.cache[key]
        if key in self.visiting:raise Unsupported('combinational cycle')
        self.visiting.add(key);cell=self.cells[name];kind=cell['type'];mod=1<<precision;con=cell['connections']
        if len(con['Y'])<precision:raise Unsupported('insufficient arithmetic width')
        signed=bool(self.parameter(cell,'A_SIGNED'))
        if 'B' in con:signed &= bool(self.parameter(cell,'B_SIGNED'))
        a=self.wire(con['A'],precision,signed)
        if kind=='$pos':out=a
        elif kind=='$neg':out=_scale(a,-1,mod)
        elif kind=='$not':out=_add(_scale(a,-1,mod),_const(-1,mod),mod)
        else:
            b=self.wire(con['B'],precision,signed)
            if kind=='$add':out=_add(a,b,mod)
            elif kind=='$sub':out=_add(a,_scale(b,-1,mod),mod)
            elif _constant(a):out=_scale(b,a.get(None,0),mod)
            elif _constant(b):out=_scale(a,b.get(None,0),mod)
            else:raise Unsupported('nonlinear RTL product')
        self.visiting.remove(key);self.cache[key]=out;return out


def _lower_module(text, module, timeout):
    with tempfile.TemporaryDirectory(prefix='netx-affine-rtl-') as tmp:
        source=Path(tmp)/'actual.v';result=Path(tmp)/'actual.json';source.write_text(text)
        subprocess.run([YOSYS,'-Q','-T','-p',f'read_verilog {source}; hierarchy -top {module}; proc; flatten -noscopeinfo; opt_expr; opt_clean; check -assert; scc -expect 0; write_json {result}'],capture_output=True,text=True,check=True,timeout=timeout)
        return json.loads(result.read_text())['modules'][module]


class ComponentFrontend:
    """One actual-source lowering per composition attempt, never across runs.

    Pure component modules share the Verilog frontend result. Hierarchical or
    parameterized modules retain the standalone elaboration path. This object
    is only a lowering cache, not an equivalence certificate.
    """
    def __init__(self, text):
        self.text=text
        self.artifact_sha256=hashlib.sha256(text.encode()).hexdigest()
        self._modules=None
        self._standalone={}
        self.shared_lowerings=0
        self.standalone_lowerings=0

    def module(self, text, module, timeout):
        if text!=self.text:raise Unsupported('component frontend source mismatch')
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*',module):raise Unsupported('unsupported module identifier')
        if self._modules is None:
            with tempfile.TemporaryDirectory(prefix='netx-components-') as tmp:
                source=Path(tmp)/'actual.v';result=Path(tmp)/'actual.json';source.write_text(text)
                subprocess.run([YOSYS,'-Q','-T','-p',f'read_verilog {source}; hierarchy -check; proc; opt_expr; opt_clean; write_json {result}'],capture_output=True,text=True,check=True,timeout=timeout)
                self._modules=json.loads(result.read_text())['modules']
                self.shared_lowerings+=1
        if module not in self._modules:
            if module not in self._standalone:
                self._standalone[module]=_lower_module(text,module,timeout)
                self.standalone_lowerings+=1
            return self._standalone[module]
        rtl=self._modules[module]
        # Unresolved hierarchy/parameters require Yosys elaboration, not a
        # guessed closure or an interpretation of a black-box instance.
        if rtl.get('parameter_default_values') or any(c['type'] in self._modules or not c['type'].startswith('$') for c in rtl.get('cells',{}).values()):
            if module not in self._standalone:
                self._standalone[module]=_lower_module(text,module,timeout)
                self.standalone_lowerings+=1
            rtl=self._standalone[module]
        return rtl

    def to_aig(self, text, module, path, timeout):
        from netx.verify.cec import _to_aig
        rtl=self.module(text,module,timeout)
        with tempfile.TemporaryDirectory(prefix='netx-component-aig-') as tmp:
            source=Path(tmp)/'actual.json'
            source.write_text(json.dumps({'modules':{module:rtl}}))
            _to_aig(str(source),str(path),module,timeout,source_format='json')


def prove(text,module,output,width,widths,expr,signed_inputs=None,timeout=30.0,*,frontend=None):
    """Prove ONE actual module/output against a direct integer-AST spec.

    No legal-input assumptions: every input bit is independently quantified.
    The caller must separately prove original semantics and hierarchy wiring.
    """
    report={'status':'unknown','method':'independent-yosys-affine-word-certificate',
            'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'module':module,'output':output,'width':width}
    try:
        if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_$]*',module):raise Unsupported('unsupported module identifier')
        if not 0<width<=4096 or any(not 0<w<=4096 for w in widths.values()):raise Unsupported('unsupported precision')
        marked=set(signed_inputs or [])
        if marked-widths.keys() or ast.variables(expr)-widths.keys():raise Unsupported('unknown specification input')
        expected=_spec(expr,widths,width,marked)
        rtl=frontend.module(text,module,timeout) if frontend is not None else _lower_module(text,module,timeout)
        expected_ports={n:('input',w) for n,w in widths.items()}|{output:('output',width)}
        if output in widths or {n:(p['direction'],len(p['bits'])) for n,p in rtl['ports'].items()}!=expected_ports:raise Unsupported('actual module interface mismatch')
        if any(int(rtl.get('attributes',{}).get(n,'0'),2) for n in ('blackbox','whitebox')):raise Unsupported('opaque module')
        actual=_RTL(rtl,widths).wire(rtl['ports'][output]['bits'],width);mod=1<<width
        difference=_add(actual,_scale(expected,-1,mod),mod)
        report.update(input_bits=sum(widths.values()),normalized_terms=len(actual),rtl_cells=len(rtl.get('cells',{})))
        if not difference:report['status']='proved'
        else:
            cex=dict.fromkeys(widths,0)
            if not difference.get(None):
                name,bit=next(key for key in difference if key is not None);cex[name]=1<<bit
            report.update(status='refuted',counterexample=cex)
    except (Unsupported,KeyError,ValueError,TypeError,RecursionError,subprocess.SubprocessError,OSError) as exc:
        report['reason']=f'{type(exc).__name__}: {exc}'[:1500]
    return report
