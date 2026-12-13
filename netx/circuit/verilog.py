"""Parser for ICCAD-2022-contest-style structural Verilog.

Supported subset: one module; `input/output/wire` declarations with optional
`[msb:lsb]` ranges (body or ANSI port declarations); primitive gate instantiations
`<kind> <inst>(out, in...);` for not/buf/and/nand/or/nor/xor/xnor (n-ary);
Simple continuous connections (scalar/vector/constant) with unsigned resizing;
bit-selects and descending fixed part-selects. Ascending ranges, signed/behavioral
expressions and vector primitive ports are rejected. Escaped scalar names retain
literal brackets. The resulting graph must be a closed combinational DAG.
"""

from __future__ import annotations

import re

from .netlist import GATE_TYPES, Netlist, Word

_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_DECL = re.compile(r"^(?:(input|output)\b\s*|(wire)\b\s*(?:signed\s+)?)(?:\[(\d+)\s*:\s*(\d+)\]\s*)?(.+)$", re.S)
# gate: `kind [instname] ( ports )` — instance name optional (ICCAD-2017
# benchmarks write `and ( g1 , a , b )` with no instance name)
_INST = re.compile(r"^([a-zA-Z_]\w*)\s*(?:([\\\w$]+)\s*)?\((.*)\)$", re.S)
_ASSIGN = re.compile(r"^assign\s+(\S+)\s*=\s*(\S+)$")
_LIT = re.compile(r"^(\d+)'([bBdDhH])([0-9a-fA-Fxz_]+)$")


# Yosys internal single-bit gate cells with named ports (e.g. write_verilog -noexpr).
_YOSYS_CELL=re.compile(r'^\\?\$_(AND|OR|XOR|XNOR|NAND|NOR|NOT|BUF|ANDNOT|ORNOT|MUX|NMUX)_\s+(\S+)\s*\((.*)\)\s*$',re.S)


def _split_terms(s: str) -> list[str]:
    return [t.strip() for t in s.split(",") if t.strip()]


def parse_verilog_netlist(text: str, *, allow_undriven: bool = False) -> Netlist:
    text = _COMMENT.sub(" ", text)
    m = re.search(r"module\s+([\\\w$]+)\s*\((.*?)\)\s*;(.*)endmodule", text, re.S)
    if not m:
        raise ValueError("no module found")
    nl = Netlist(name=m.group(1))
    header=m.group(2);body=m.group(3)
    header_terms=_split_terms(header)
    ansi=bool(header_terms and re.match(r'^(input|output)\b',header_terms[0]))
    port_formals=[]
    if ansi:
        declarations=[];direction=None;span=''
        for term in header_terms:
            match=re.match(r'^(input|output)\b\s*(.*)$',term,re.S)
            if match:direction,term=match.groups();span=''
            term=re.sub(r'^wire\b\s*','',term)
            width=re.match(r'^(\[\d+\s*:\s*\d+\])\s*(.*)$',term,re.S)
            if width:span,term=width.groups()
            if not term or direction is None:raise ValueError('invalid ANSI port declaration')
            declarations.append(direction+' '+span+' '+term+';')
            port_formals.append(term)
        body=' '.join(declarations)+body
    elif any(re.match(r'^(input|output)\b',term) for term in header_terms):
        raise ValueError('mixed ANSI and non-ANSI port declarations')
    else:
        port_formals=header_terms

    net_of: dict[str, int] = {}

    def net(ref: str) -> int:
        ref = ref.strip()
        if ref.startswith("\\"):
            ref = ref[1:].strip()
        lit = _LIT.match(ref)
        if lit:
            width, base, digits = lit.groups()
            val = int(digits.replace("_", ""), {"b": 2, "d": 10, "h": 16}[base.lower()])
            if int(width) != 1:
                raise ValueError(f"multi-bit literal in gate position: {ref}")
            return nl.get_const(val & 1)
        if ref not in net_of:
            net_of[ref] = nl.new_net(ref)
        return net_of[ref]

    inputs=[];outputs=[];declarations={}
    statements=[" ".join(raw.split()) for raw in body.split(";") if raw.strip()]
    # A net declaration assignment `wire [m:l] x = y` is a declaration plus a
    # continuous assignment.
    split=[]
    for stmt in statements:
        w=re.match(r'^wire\s+(?:signed\s+)?((?:\[\d+\s*:\s*\d+\]\s*)?)(\\\S+|[A-Za-z_$][\w$]*)\s*=\s*(.+)$',stmt)
        split += [f'wire {w.group(1)}{w.group(2)}'.replace('  ',' '),f'assign {w.group(2)} = {w.group(3)}'] if w else [stmt]
    statements=split
    def identifier(ref):
        if ref.startswith("\\"):
            return ref[1:].strip()
        if not re.fullmatch(r"[A-Za-z_$][\w$]*",ref):
            if any(ch in ref for ch in "[]+-*/?:"):
                raise ValueError(
                    f"unsupported behavioral/parameterized declaration {ref!r} "
                    "(structural netlist parser accepts primitive-gate Verilog only; "
                    "to verify a behavioral RTL rewrite against a proved baseline use check_rtl_rewrite)"
                )
            raise ValueError(f"unsupported identifier: {ref}")
        return ref
    # Collect widths before resolving any connection; Verilog declarations need
    # not precede the continuous assignment using them.
    for stmt in statements:
        d=_DECL.match(stmt)
        if not d:continue
        k_port,k_wire,msb,lsb,names=d.groups()
        kind=k_port or k_wire
        span=(int(msb),int(lsb)) if msb is not None else None
        if span and span[0]<span[1]:raise ValueError('ascending declarations are unsupported')
        for raw_name in _split_terms(names):
            name=identifier(raw_name)
            if name in declarations and declarations[name]!=span:raise ValueError('conflicting signal widths')
            declarations[name]=span
            if kind=='input':inputs.append(name)
            elif kind=='output':outputs.append(name)
    if len(set(inputs+outputs))!=len(inputs+outputs):raise ValueError('duplicate or overlapping port declarations')
    # Keep declaration order for analysis and retain header order separately
    # for positional instantiation of a recovered module.
    try:
        formals=tuple(identifier(name) for name in port_formals)
    except ValueError:
        formals=()
    if len(formals)==len(inputs)+len(outputs) and set(formals)==set(inputs+outputs):
        nl.port_order=formals

    def connection(ref, lhs=False):
        ref=ref.strip()
        lit=_LIT.fullmatch(ref)
        if lit:
            if lhs:raise ValueError('constant driver output')
            width,base,digits=lit.groups();width=int(width)
            if not 1<=width<=4096:raise ValueError('literal width outside 1..4096')
            try:value=int(digits.replace('_',''),{'b':2,'d':10,'h':16}[base.lower()])
            except ValueError:raise ValueError('unknown or invalid constant') from None
            return [nl.get_const((value>>i)&1) for i in range(width)]
        if ref.startswith("\\"):
            name=identifier(ref);selection=None
        else:
            match=re.fullmatch(r"([A-Za-z_$][\w$]*)(?:\[(\d+)(?::(\d+))?\])?",ref)
            if not match:raise ValueError(f'unsupported connection expression: {ref}')
            name,hi,lo=match.groups();selection=(int(hi),int(lo) if lo is not None else int(hi)) if hi is not None else None
        span=declarations.get(name)
        if selection:
            hi,lo=selection
            if hi<lo:raise ValueError('ascending part-select is unsupported')
            if span is None or lo<span[1] or hi>span[0]:raise ValueError('selection outside declared vector')
            return [net(f'{name}[{i}]') for i in range(lo,hi+1)]
        if span is not None:return [net(f'{name}[{i}]') for i in range(span[1],span[0]+1)]
        return [net('\\'+name) if ref.startswith('\\') else net(name)]


    for stmt in statements:
        if _DECL.match(stmt):continue
        a=_ASSIGN.match(stmt)
        if a:
            lhs,rhs=a.groups();dest=connection(lhs,True);source=connection(rhs)
            for index,out in enumerate(dest):
                inp=source[index] if index<len(source) else nl.get_const(0)
                nl.add_gate('buf',out,(inp,))
                nl.assign_buffers += 1
            continue
        g=_INST.match(stmt)
        if g:
            kind=g.group(1).lower()
            if kind not in GATE_TYPES:raise ValueError(f'unsupported cell type: {kind}')
            refs=_split_terms(g.group(3))
            if len(refs)<2 or (kind in ('not','buf') and len(refs)!=2):raise ValueError('invalid primitive arity')
            terms=[connection(ref,i==0) for i,ref in enumerate(refs)]
            if any(len(term)!=1 for term in terms):raise ValueError('vector primitive ports are unsupported')
            nl.add_gate(kind,terms[0][0],tuple(term[0] for term in terms[1:]));continue
        y=_YOSYS_CELL.match(stmt)
        if y:
            kind=y.group(1)
            pins={}
            for pin in _split_terms(y.group(3)):
                m=re.fullmatch(r'\s*\.([ABSY])\s*\((.*)\)\s*',pin,re.S)
                if not m or m.group(1) in pins:raise ValueError(f'invalid {kind} cell connection')
                pins[m.group(1)]=connection(m.group(2),m.group(1)=='Y')
            needed={'NOT':'AY','BUF':'AY','MUX':'ABSY','NMUX':'ABSY'}.get(kind,'ABY')
            if set(pins)!=set(needed) or any(len(t)!=1 for t in pins.values()):
                raise ValueError(f'invalid {kind} cell connection')
            a,b,sel,out=(pins.get(k,[None])[0] for k in 'ABSY')
            def fresh(gate,ins):
                n=nl.new_net();nl.add_gate(gate,n,ins);return n
            if kind in ('NOT','BUF'):nl.add_gate(kind.lower(),out,(a,))
            elif kind=='ANDNOT':nl.add_gate('and',out,(a,fresh('not',(b,))))
            elif kind=='ORNOT':nl.add_gate('or',out,(a,fresh('not',(b,))))
            elif kind in ('MUX','NMUX'):
                low=fresh('and',(a,fresh('not',(sel,))));high=fresh('and',(b,sel))
                nl.add_gate('or' if kind=='MUX' else 'nor',out,(low,high))
            else:nl.add_gate(kind.lower(),out,(a,b))
            continue
        raise ValueError(f'unparsed statement: {stmt[:120]}')
    for names,is_input in [(inputs,True),(outputs,False)]:
        for name in names:
            # Use an escaped reference for literal names containing brackets.
            ref=name if re.fullmatch(r'[A-Za-z_$][\w$]*',name) else '\\'+name
            bits=connection(ref);word=Word(name,bits,is_input)
            (nl.in_words if is_input else nl.out_words).append(word)
            (nl.pis if is_input else nl.pos).extend(bits)
    drivers={}
    known=set(nl.pis)|{b for b in (nl.const0,nl.const1) if b is not None}
    for gate in nl.gates:
        if gate.out in drivers or gate.out in known:raise ValueError('multiple drivers or driven input/constant')
        drivers[gate.out]=gate
    if allow_undriven:
        # ECO implementation holes are explicit unknown targets, not implicit
        # constants. Only that caller opts in; cycles remain rejected.
        used=set(nl.pos)|{b for g in nl.gates for b in g.ins}
        known.update(used-set(drivers)-known)
    pending={g.out:set(g.ins)-known for g in nl.gates};users={}
    for out,deps in pending.items():
        for bit in deps:users.setdefault(bit,[]).append(out)
    ready=[out for out,deps in pending.items() if not deps]
    while ready:
        bit=ready.pop();known.add(bit)
        for out in users.get(bit,[]):
            pending[out].discard(bit)
            if not pending[out] and out not in known:ready.append(out)
    if any(g.out not in known for g in nl.gates) or any(b not in known for b in nl.pos):
        raise ValueError('cyclic or undriven structural netlist')
    return nl


def parse_verilog_file(path: str, *, allow_undriven: bool = False) -> Netlist:
    with open(path) as f:
        return parse_verilog_netlist(f.read(),allow_undriven=allow_undriven)
