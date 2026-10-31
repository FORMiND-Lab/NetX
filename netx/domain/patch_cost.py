"""Strict independent audit of the ICCAD2021-A scalar patch cost formula."""
from __future__ import annotations
import re

_PATTERN=re.compile(r"\s+|//[^\n]*|/\*.*?\*/|\\[^\s]+|\d+'[bB][01]|[A-Za-z_$][\w$]*|[(),;=]",re.S)
_IDENT=re.compile(r'(?:[A-Za-z_$][\w$]*|\\[^\s]+)\Z')
_GATES={'and','nand','or','nor','xor','xnor','not','buf'}


def eco_patch_cost(text):
    tokens=[];pos=0
    while pos<len(text):
        match=_PATTERN.match(text,pos)
        if not match:raise ValueError(f'unsupported patch syntax near character {pos}')
        token=match.group();pos=match.end()
        if token.isspace() or token.startswith(('//','/*')):continue
        tokens.append(token)
    index=0
    def take(expected=None):
        nonlocal index
        if index>=len(tokens):raise ValueError('truncated patch')
        value=tokens[index];index+=1
        if expected is not None and value!=expected:raise ValueError(f'expected {expected}, got {value}')
        return value
    def name():
        value=take()
        if not _IDENT.fullmatch(value):raise ValueError(f'expected scalar identifier, got {value}')
        # Escaping is lexical; the same logical identifier may be redeclared.
        return value[1:] if value.startswith('\\') else value
    def sequence(item,end):
        values=[]
        if tokens[index]!=end:
            values.append(item())
            while tokens[index]==',':take(',');values.append(item())
        take(end);return values
    take('module')
    if name()!='top_eco':raise ValueError('expected top_eco module')
    take('(')
    ports=[];inputs=set();outputs=set();direction=None;style=None
    while index<len(tokens) and tokens[index]!=')':
        token=tokens[index]
        if token in ('input','output'):
            if style=='non-ansi':raise ValueError('mixed ANSI and non-ANSI port declarations')
            style='ansi';direction=take()
        elif style is None:style='non-ansi'
        if direction is not None and tokens[index]=='wire':take('wire')
        port=name();ports.append(port)
        if direction=='input':inputs.add(port)
        elif direction=='output':outputs.add(port)
        if tokens[index]!=',':break
        take(',')
        if tokens[index]==')':raise ValueError('trailing port comma')
    take(')');take(';')
    wires=set(ports);constants=set();primitives=[]
    def signal():
        if index>=len(tokens):raise ValueError('missing gate signal')
        token=tokens[index]
        if re.fullmatch(r"1'[bB][01]",token):
            take();constants.add(token[-1]);return ('constant',token[-1])
        value=name();wires.add(value);return ('wire',value)
    while index<len(tokens) and tokens[index]!='endmodule':
        kind=take()
        if kind in ('input','output','wire'):
            if kind in ('input','output') and tokens[index]=='wire':take('wire')
            declared=sequence(name,';');wires.update(declared)
            if kind=='input':inputs.update(declared)
            elif kind=='output':outputs.update(declared)
            continue
        if kind=='assign':
            output=signal();take('=');signal();take(';')
            if output[0]!='wire':raise ValueError('assignment output must be a wire')
            continue
        if kind not in _GATES:raise ValueError(f'unsupported primitive or statement {kind}')
        if tokens[index]!='(':name()  # optional primitive instance name
        take('(');signals=sequence(signal,')');take(';')
        arity=len(signals)-1
        if arity<1 or signals[0][0]!='wire':raise ValueError('invalid gate output/arity')
        if kind in ('not','buf') and arity!=1:raise ValueError('multi-output buffers are outside this audit dialect')
        primitives.append({'kind':kind,'inputs':arity,'cost':arity-2})
    take('endmodule')
    if index!=len(tokens):raise ValueError('expected one patch module')
    if len(set(ports))!=len(ports) or inputs&outputs or set(ports)!=inputs|outputs:
        raise ValueError('invalid patch interface')
    primitive_cost=sum(p['cost'] for p in primitives)
    return {'metric':'ICCAD2021-A published formula (independent audit)',
            'wire_count':len(wires),'primitive_cost':primitive_cost,'constant_count':len(constants),
            'cost':len(wires)+primitive_cost+len(constants),'primitives':primitives,
            'port_declaration_style':style or 'non-ansi',
            'limitations':['scalar primitive/wire-assignment subset; equivalence checked separately; not the official executable']}
