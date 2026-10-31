"""Independent ECO artifact check using Yosys's raw-Verilog frontend.

No NetX Verilog parser or NetX patch graph is used. Direct connections are
materialized as buffers before composition, so rectifying an assignment's LHS
must not accidentally rectify its RHS or bypass intermediate alias fanouts.
"""
from __future__ import annotations
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
from .cec import YOSYS,_abc_cec
from .rtl_text import validate_text


def _primitive_keywords(text):
    # Some published examples spell builtin primitives in uppercase, with
    # variable arity. Give those explicit case-insensitive primitive semantics.
    pattern=r'(^|;)(\s*)(AND|OR|XOR|XNOR|NAND|NOR|NOT|BUF)(?=\s*(?:[\\\w$]+\s*)?\()'
    kinds=[]
    def lower(match):
        kinds.append(match[3]);return match[1]+match[2]+match[3].lower()
    return re.sub(pattern,lower,text,flags=re.M),sorted(set(kinds))


def _materialize_connections(rtlil):
    """Preserve each frontend assignment BEFORE canonical alias mapping.

    `insbuf -chain` may choose an arbitrary chain among aliases. Such a chain
    preserves the unpatched function but not the individual ECO cut points.
    Reify the frontend's own directed connections instead.
    """
    lines=rtlil.splitlines();result=[];start=0
    while start<len(lines):
        if not lines[start].startswith('module '):
            result.append(lines[start]);start+=1;continue
        end=start+1
        while end<len(lines) and lines[end]!='end':end+=1
        if end==len(lines):raise ValueError('unterminated RTLIL module')
        block=lines[start:end+1];widths={};names=set()
        for line in block:
            if line.startswith('  wire '):
                words=line.split();widths[words[-1]]=int(words[words.index('width')+1]) if 'width' in words else 1
            if line.startswith('  cell '):names.add(line.split()[-1])
        def operand(tokens,index):
            token=tokens[index];index+=1
            if token=='{':
                width=0
                while tokens[index]!='}':
                    part,index=operand(tokens,index);width+=part
                return width,index+1
            literal=re.fullmatch(r"(\d+)'[01xz-]*",token)
            if literal:return int(literal[1]),index
            if token not in widths:raise ValueError('unknown RTLIL wire '+token)
            width=widths[token]
            if index<len(tokens) and tokens[index].startswith('['):
                indices=list(map(int,tokens[index][1:-1].split(':')))
                width=1 if len(indices)==1 else abs(indices[0]-indices[1])+1;index+=1
            return width,index
        serial=0
        for line in block:
            if not line.startswith('  connect '):result.append(line);continue
            tokens=re.findall(r'\{|\}|\[[^\]]+\]|[^\s{}]+',line[len('  connect '):])
            width,split=operand(tokens,0);other,last=operand(tokens,split)
            if width<1 or other!=width or last!=len(tokens):raise ValueError('unsupported RTLIL connection')
            lhs=' '.join(tokens[:split]);rhs=' '.join(tokens[split:]);name='\\netx_source_connection_'+str(serial)
            while name in names:name+='x'
            names.add(name);serial+=1
            result.extend([f'  cell $pos {name}', '    parameter \\A_SIGNED 0',
                           f'    parameter \\A_WIDTH {width}',f'    parameter \\Y_WIDTH {width}',
                           f'    connect \\A {rhs}',f'    connect \\Y {lhs}','  end'])
        start=end+1
    return '\n'.join(result)+'\n'


def _resolve(module,name):
    wires=module['netnames']
    if name in wires and len(wires[name]['bits'])==1:return wires[name]['bits'][0]
    match=re.fullmatch(r'(.+)\[(-?\d+)\]',name)
    if match and match[1] in wires:
        wire=wires[match[1]];index=int(match[2])-wire.get('offset',0)
        if wire.get('upto'):index=len(wire['bits'])-1-index
        if 0<=index<len(wire['bits']):return wire['bits'][index]
    raise ValueError('unknown scalar original signal '+name)


def _interface(module):
    return {(name,p['direction'],len(p['bits']),p.get('offset',0),p.get('upto',0))
            for name,p in module['ports'].items()}


def _binary_combinational(module):
    if any('init' in w.get('attributes',{}) for w in module['netnames'].values()):
        raise ValueError('initialized state is outside combinational patch semantics')
    allowed={'$and','$or','$xor','$xnor','$not','$pos','$_BUF_'}
    if any(cell['type'] not in allowed for cell in module['cells'].values()):
        raise ValueError('source is outside scalar-primitive combinational subset')
    for wire in module['netnames'].values():
        if any(type(bit) is not int and bit not in ('0','1') for bit in wire['bits']):
            raise ValueError('four-state source values unsupported')
    if any(p['direction']=='input' and any(type(bit) is not int for bit in p['bits']) for p in module['ports'].values()):
        raise ValueError('constant or driven input port')


def _compose(g1,patch):
    """All original input pins/fanouts use new values; old drivers survive."""
    if any(p['direction'] not in ('input','output') or len(p['bits'])!=1 for p in patch['ports'].values()):
        raise ValueError('patch must have scalar input/output ports')
    outputs={name:_resolve(g1,name) for name,p in patch['ports'].items() if p['direction']=='output'}
    if not outputs or any(type(bit) is not int for bit in outputs.values()):raise ValueError('invalid patch targets')
    if len(set(outputs.values()))!=len(outputs):raise ValueError('aliased patch targets')
    result=deepcopy(g1)
    allbits=[bit for w in result['netnames'].values() for bit in w['bits'] if type(bit) is int]
    allbits += [bit for cell in result['cells'].values() for bits in cell['connections'].values() for bit in bits if type(bit) is int]
    next_id=max(allbits,default=1)+1
    def fresh():
        nonlocal next_id
        bit=next_id;next_id+=1;return bit
    replacements={bit:fresh() for bit in outputs.values()}
    for cell in result['cells'].values():
        for port,bits in cell['connections'].items():
            direction=cell['port_directions'][port]
            if direction=='input':cell['connections'][port]=[replacements.get(b,b) for b in bits]
            elif direction!='output':raise ValueError('unsupported original cell port direction')
    for name,port in result['ports'].items():
        if port['direction']=='output':
            port['bits']=[replacements.get(b,b) for b in port['bits']]
            result['netnames'][name]['bits']=list(port['bits'])
        elif port['direction']!='input':raise ValueError('unsupported original interface')
    mapping={}
    for name,port in patch['ports'].items():
        if port['direction']!='input':continue
        if name.endswith('_in') and name[:-3] in outputs:bit=outputs[name[:-3]]
        elif name in outputs:raise ValueError('patch input aliases target without _in')
        else:bit=_resolve(g1,name)
        mapping[port['bits'][0]]=bit
    for wire in patch['netnames'].values():
        for bit in wire['bits']:
            if type(bit) is int and bit not in mapping:mapping[bit]=fresh()
    def mapped(bit):
        if bit in ('x','z'):raise ValueError('four-state patch values unsupported')
        return mapping[bit] if type(bit) is int else bit
    def cell_name():
        name='netx_source_patch_'+str(len(result['cells']))
        while name in result['cells']:name+='x'
        return name
    for cell in patch['cells'].values():
        copy=deepcopy(cell)
        copy['connections']={p:[mapped(b) for b in bits] for p,bits in cell['connections'].items()}
        result['cells'][cell_name()]=copy
    for name,old in outputs.items():
        source=mapped(patch['ports'][name]['bits'][0])
        result['cells'][cell_name()]={'hide_name':0,'type':'$_BUF_','parameters':{},'attributes':{},
            'port_directions':{'A':'input','Y':'output'},'connections':{'A':[source],'Y':[replacements[old]]}}
    return result


def verify(g1_path,r2_path,text,timeout=30.):
    """Prove the actual patch against raw original sources, or report unknown."""
    started=time.monotonic()
    report={'status':'unknown','method':'yosys-json-all-fanout + raw-source ABC CEC',
            'scope':'raw G1/R2 parsed by Yosys; original directed RTLIL connections materialized before composition',
            'artifact_sha256':hashlib.sha256(text.encode()).hexdigest()}
    def remaining():
        left=timeout-(time.monotonic()-started)
        if left<=0:raise TimeoutError('source patch verification deadline')
        return left
    def run(script):
        return subprocess.run([YOSYS,'-q','-p',script],check=True,capture_output=True,text=True,timeout=remaining())
    q=lambda p:json.dumps(str(p))
    try:
        validate_text(text,allow_processes=False)
        original=Path(g1_path).read_bytes();gold=Path(r2_path).read_bytes()
        report['source_sha256']={'g1.v':hashlib.sha256(original).hexdigest(),'r2.v':hashlib.sha256(gold).hexdigest()}
        with tempfile.TemporaryDirectory(prefix='netx-source-patch-') as directory:
            root=Path(directory);g1=root/'g1.v';r2=root/'r2.v';patch=root/'patch.v'
            original_text,original_kinds=_primitive_keywords(original.decode())
            gold_text,gold_kinds=_primitive_keywords(gold.decode())
            validate_text(original_text,128*1024*1024,allow_processes=False);validate_text(gold_text,128*1024*1024,allow_processes=False)
            report['primitive_keyword_normalizations']={'g1.v':original_kinds,'r2.v':gold_kinds}
            g1.write_text(original_text);r2.write_text(gold_text);patch.write_text(text)
            def load(path,top,materialize):
                output=root/(top+'.json')
                il=root/(top+'.il')
                run(f'read_verilog -sv -noopt {q(path)}; hierarchy -check -top {top}; write_rtlil {q(il)}')
                rtlil=il.read_text()
                # Declaration initializers can become constants and lose init
                # attributes in proc. Reject processes before any lowering.
                if re.search(r'^  process ',rtlil,re.M):
                    raise ValueError('initialized or procedural state is outside scalar-primitive combinational subset')
                if materialize:il.write_text(_materialize_connections(rtlil))
                prefix=f'read_rtlil {q(il)}; hierarchy -check -top {top}; flatten; '
                run(prefix+f'check -assert; scc -expect 0; write_json {q(output)}')
                module=json.loads(output.read_text())['modules'][top]
                _binary_combinational(module)
                return module
            implementation=load(g1,'top',True);candidate=load(patch,'top_eco',False)
            patched=_compose(implementation,candidate);design=root/'patched.json';design.write_text(json.dumps({'modules':{'top':patched}}))
            pa=root/'patched.aig';ga=root/'gold.aig'
            run(f'read_json {q(design)}; hierarchy -check -top top; check -assert; scc -expect 0; techmap; opt; aigmap; write_aiger -symbols {q(pa)}')
            golden=load(r2,'top',False)
            run(f'read_json {q(root/"top.json")}; hierarchy -check -top top; techmap; opt; aigmap; write_aiger -symbols {q(ga)}')
            if _interface(implementation)!=_interface(golden):raise ValueError('raw source interface mismatch')
            verdict,detail=_abc_cec(str(pa),str(ga),remaining())
            report.update(status={'equiv':'proved','cex':'refuted'}.get(verdict,'unknown'),detail=detail[-1500:])
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        detail=getattr(exc,'stderr',None)
        report.update(reason=f'{type(exc).__name__}: {detail or exc}'[-1800:])
    report['seconds']=time.monotonic()-started
    return report
