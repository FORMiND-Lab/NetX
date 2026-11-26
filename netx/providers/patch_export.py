"""Optimize the actual scalar ECO artifact and independently prove the rewrite.

The caller owns the original whole-design CEC. A rewrite is adopted only after
all-input patch CEC with the exact same ports, establishing substitutability.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.functional import vid
from netx.verify.cec import YOSYS,ABC,_to_aig
from netx.circuit.aiger import parse_aiger

_GATES={'$_AND_':'and','$_NAND_':'nand','$_OR_':'or','$_NOR_':'nor',
        '$_XOR_':'xor','$_XNOR_':'xnor','$_NOT_':'not','$_BUF_':'buf'}


def emit_scalar(module):
    ports=module['ports']
    if any(len(p['bits'])!=1 or p['direction'] not in ('input','output') for p in ports.values()):
        raise ValueError('patch optimizer requires scalar input/output ports')
    names={};used=set(ports);body=[];declared=[]
    for n,p in ports.items():
        if p['direction']=='input':
            b=p['bits'][0]
            if b in names:raise ValueError('aliased input ports')
            names[b]=n
    for n,p in ports.items():
        b=p['bits'][0]
        if p['direction']=='output' and isinstance(b,int) and b not in names:names[b]=n
    def ref(bit):
        if bit in ('0','1'):return "1'b"+bit
        if not isinstance(bit,int):raise ValueError('unknown or high-impedance patch bit')
        if bit not in names:
            n=f'netx_patch_{bit}'
            while n in used:n+='x'
            used.add(n);names[bit]=n;declared.append(n)
        return vid(names[bit])
    for index,cell in enumerate(module['cells'].values()):
        kind=_GATES.get(cell['type'])
        if kind is None:raise ValueError('unsupported optimized cell '+cell['type'])
        c=cell['connections'];expected={'A','Y'} if kind in ('not','buf') else {'A','B','Y'}
        if set(c)!=expected or any(len(bits)!=1 for bits in c.values()):raise ValueError('invalid scalar cell')
        signals=[ref(c[p][0]) for p in ('Y','A','B') if p in c]
        body.append(f"  {kind} netx_g{index}({', '.join(signals)});")
    for index,(n,p) in enumerate(ports.items()):
        if p['direction']=='output' and ref(p['bits'][0])!=vid(n):
            body.append(f"  buf netx_o{index}({vid(n)}, {ref(p['bits'][0])});")
    lines=['module top_eco('+', '.join(vid(n) for n in ports)+');']
    lines += [f"  {p['direction']} {vid(n)};" for n,p in ports.items()]
    lines += [f'  wire {vid(n)};' for n in declared]
    return '\n'.join(lines+body+['endmodule'])+'\n'


def optimize(text,timeout=30.0):
    start=time.monotonic()
    def left():
        value=timeout-(time.monotonic()-start)
        if value<=0:raise subprocess.TimeoutExpired('patch optimization',timeout)
        return value
    report={'status':'unknown','method':'yosys-abc-scalar-rewrite + independent patch CEC',
            'original_sha256':hashlib.sha256(text.encode()).hexdigest()}
    try:
        try:report['original_cost']=eco_patch_cost(text)['cost']
        except ValueError:report['original_cost']=None
        with tempfile.TemporaryDirectory(prefix='netx-patch-export-') as tmp:
            work=Path(tmp);source=work/'original.v';source.write_text(text)
            # The command-line parser in Yosys 0.52 splits -p on commas.
            script = work/'optimize.ys'
            script.write_text('\n'.join((
                'read_verilog original.v', 'hierarchy -check -top top_eco',
                'proc', 'flatten', 'opt', 'techmap', 'opt',
                'abc -g AND,NAND,OR,NOR,XOR,XNOR', 'clean', 'write_json optimized.json',
                '',
            )))
            # Keep Yosys/ABC temp files inside `work` via short relative TMPDIR='.'
            # to avoid ABC path-length hangs when outer TMPDIR is deep.
            subprocess.run([YOSYS,'-q','-s',script.name],cwd=work,env=dict(os.environ,TMPDIR='.'),capture_output=True,check=True,timeout=left())
            candidate=emit_scalar(json.loads((work/'optimized.json').read_text())['modules']['top_eco'])
            audit=eco_patch_cost(candidate);report['optimized_cost']=audit['cost']
            if report['original_cost'] is not None and audit['cost']>=report['original_cost']:
                return text,dict(report,status='not-improved',selected_cost=report['original_cost'])
            emitted=work/'optimized.v';emitted.write_text(candidate)
            original_aig,candidate_aig=work/'original.aig',work/'optimized.aig'
            _to_aig(str(source),str(original_aig),'top_eco',left())
            _to_aig(str(emitted),str(candidate_aig),'top_eco',left())
            before,after=parse_aiger(str(original_aig)),parse_aiger(str(candidate_aig))
            interface=lambda nl:([ (w.name,w.width) for w in nl.in_words],[(w.name,w.width) for w in nl.out_words])
            if interface(before)!=interface(after):raise ValueError('patch interface/order changed')
            run=subprocess.run([ABC,'-c',f'cec {original_aig} {candidate_aig}'],capture_output=True,text=True,timeout=left())
            if run.returncode!=0 or 'Networks are equivalent' not in run.stdout+run.stderr:
                return text,dict(report,status='unknown',reason='optimized artifact not proved equivalent; retained original')
            return candidate,dict(report,status='proved',selected_cost=audit['cost'],
                                  artifact_sha256=hashlib.sha256(candidate.encode()).hexdigest())
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b'').decode(errors='replace').strip()
        return text,dict(report,reason=(detail or str(exc))[:1000])
    except (OSError,ValueError,KeyError,subprocess.SubprocessError) as exc:
        return text,dict(report,reason=str(exc)[:1000])
