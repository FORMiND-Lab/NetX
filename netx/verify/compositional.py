"""Dependency-preserving proof of an actual emitted mixed RTL hierarchy.

Reprove original replacements in order, prove the actual component modules,
then check residual logic, public outputs AND EVERY component input connection
with component outputs universally abstracted. A failed local certificate is
unknown, not a counterexample to whole-design equivalence.
"""
from __future__ import annotations
import copy
import hashlib
import json
import subprocess
import tempfile
import time
from pathlib import Path
from netx.api.exprparse import parse_expr
from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Netlist,Word
from netx.domain.identity import digest
from netx.expr import ast
from netx.verify import affine_rtl, polynomial_rtl
from netx.verify.cec import YOSYS,_to_aig,_abc_cec,check_expr,netlist_to_verilog


class Unproved(ValueError):
    pass


def verify(session,text,timeout=30.0,*,component_bindings=None,frontend=None,composition_loader=None):
    base=session.base
    report={'status':'unknown','method':'actual-hierarchy-compositional-certificate',
            'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),
            'original_graph_digest':digest({'gates':[(g.kind,g.out,g.ins) for g in base.gates],
                'inputs':[(w.name,w.bits) for w in base.in_words],'outputs':[(w.name,w.bits) for w in base.out_words],
                'const0':base.const0,'const1':base.const1}),
            'original_replays':[],'components':[],
            'outputs':[{'po':w.name,'width':w.width,'status':'unknown','method':'compositional-certificate'} for w in base.out_words]}
    try:
        if session.states or session.focus_spec:raise Unproved('requires original combinational view')
        fresh=copy.deepcopy(session);fresh.words={};fresh.entries={};fresh.proof_links={};fresh.fold_path=None;fresh._view(fresh.base)
        widths=dict(fresh.widths);components=[]
        frontend=frontend or affine_rtl.ComponentFrontend(text)
        if frontend.artifact_sha256!=report['artifact_sha256']:raise Unproved('component frontend artifact identity mismatch')
        if component_bindings is not None and set(component_bindings)!={n for n,e in session.entries.items() if 'expr' in e}:
            raise Unproved('component bindings do not match replacement definitions')
        for index,(name,spec) in enumerate(session.entries.items()):
            if 'group' in spec:
                fresh.group(name,spec['group']);widths[name]=fresh.words[name].width;continue
            if 'bits' not in spec or 'expr' not in spec:raise Unproved('invalid replacement definition')
            binding={'bound_context':spec['bound_context']} if 'bound_context' in spec else {}
            proof=fresh._replace(name,spec['bits'],spec['expr'],spec.get('signed',[]),timeout,context=spec.get('context',[] if component_bindings is None else None),**binding)
            report['original_replays'].append(proof)
            if proof['status']!='equiv':raise Unproved('original replacement did not reprove: '+name)
            expr=parse_expr(spec['expr'],widths);read=sorted(ast.variables(expr))
            selected=component_bindings.get(name) if component_bindings is not None else None
            port_names=dict(selected['inputs']) if selected is not None else {n:ast.verilog_name(n) for n in read}
            if set(port_names)!=set(read):raise Unproved('component input binding must match expression variables')
            if len(set(port_names.values()))!=len(read):raise Unproved('encoded input collision')
            target=selected['output'] if selected is not None else ast.verilog_name(name)
            if target in port_names.values():raise Unproved('encoded component output collision')
            actual_widths={port_names[n]:widths[n] for n in read}
            actual_expr=ast.substitute(expr,{n:ast.Var(port_names[n]) for n in read})
            signed={port_names[n] for n in spec.get('signed',[]) if n in port_names}
            width=len(spec['bits']);module=selected['module'] if selected is not None else f'netx_r{index}'
            actual=affine_rtl.prove(text,module,target,width,actual_widths,actual_expr,signed,timeout,frontend=frontend)
            row={'word':name,'module':module,'affine_attempt':actual}
            if actual['status']!='proved':
                polynomial=polynomial_rtl.prove_component(text,module,target,width,actual_widths,actual_expr,signed,timeout,frontend=frontend)
                row['polynomial_attempt']=polynomial
                if polynomial['status']=='proved':actual=polynomial
            if actual['status']!='proved':
                # General bounded fallback for non-affine component functions.
                with tempfile.TemporaryDirectory(prefix='netx-component-') as tmp:
                    aig=Path(tmp)/'actual.aig'
                    frontend.to_aig(text,module,aig,timeout);nl=parse_aiger(str(aig))
                    if {w.name:w.width for w in nl.in_words}!=actual_widths or [(w.name,w.width) for w in nl.out_words]!=[(target,width)]:raise Unproved('component interface mismatch')
                    result=check_expr(nl,nl.out_words[0],actual_expr,signed_inputs=signed,abc_timeout=timeout)
                    row['fallback']={'status':result.status,'method':result.detail,'counterexample':result.cex}
                    actual={'status':'proved' if result.status=='equiv' else 'unknown'}
            row['status']=actual['status'];report['components'].append(row)
            if row['status']!='proved':raise Unproved('actual component did not prove: '+name)
            components.append((module,name,spec,read,port_names,target));widths[name]=width
        if not components:raise Unproved('no replacement components')
        report['composition']=verify_residual(base,{n:fresh.words[n] for n in fresh.entries},components,text,timeout,composition_loader=composition_loader)
        if report['composition']['status']!='equiv':raise Unproved('universal wiring/residual check did not prove; a free-cut counterexample may be unreachable')
        report['component_frontend']={'artifact_sha256':frontend.artifact_sha256,
            'shared_lowerings':frontend.shared_lowerings,'standalone_lowerings':frontend.standalone_lowerings}
        report['status']='proved'
        for row in report['outputs']:row['status']='proved'
    except (Unproved,ValueError,KeyError,TypeError,RecursionError,subprocess.SubprocessError,OSError) as exc:
        report['reason']=f'{type(exc).__name__}: {exc}'[:2000]
    return report


def verify_residual(base,words,components,text,timeout,*,composition_loader=None,shared_deadline=None):
    """Conditional full-output AND every-component-input wiring obligation.

    Component outputs are independent. This alone proves no component body.
    Legacy callers retain per-backend limits; direct hierarchy checks pass a
    shared deadline and require every local body relation separately.
    """
    def budget():
        if shared_deadline is None:return timeout
        left=min(timeout,shared_deadline-time.monotonic())
        if left<=0:raise TimeoutError('universal residual wiring deadline')
        return left
    widths={w.name:w.width for w in base.in_words}|{n:w.width for n,w in words.items()}
    with tempfile.TemporaryDirectory(prefix='netx-composition-') as tmp:
        tmp=Path(tmp);source=tmp/'actual.v';raw=tmp/'graph.json';source.write_text(text)
        def yosys(script):
            subprocess.run([YOSYS,'-Q','-T','-p',script],capture_output=True,text=True,check=True,timeout=budget())
        modules={module for module,_,_,_,_,_ in components}
        if composition_loader is None:
            yosys(f'read_verilog {source}; hierarchy -top top; proc; blackbox '+ ' '.join(sorted(modules))+f'; flatten -noscopeinfo; check -assert; scc -expect 0; write_json {raw}')
            top=json.loads(raw.read_text())['modules']['top']
        else:top=composition_loader(tmp,modules,budget())
        public={w.name:('input' if w.is_input else 'output',w.width) for w in base.in_words+base.out_words}
        if {n:(p['direction'],len(p['bits'])) for n,p in top['ports'].items()}!=public:raise Unproved('public interface mismatch')
        if any(p.get('offset',0)!=0 or p.get('upto',0)!=0 for p in top['ports'].values()):
            raise Unproved('public port range is not the canonical descending zero-based range')
        encoded={n:ast.verilog_name(n) for n in public}
        if len(set(encoded.values()))!=len(encoded):raise Unproved('encoded public interface collision')
        top['ports']={encoded[n]:p for n,p in top['ports'].items()}
        instances={}
        for cellname,cell in top['cells'].items():
            if cell['type'] in modules:instances.setdefault(cell['type'],[]).append((cellname,cell))
        if set(instances)!=modules or any(len(v)!=1 for v in instances.values()):raise Unproved('component missing or instantiated more than once')
        inputs=list(base.in_words);outputs=list(base.out_words);allwords={w.name:w for w in base.in_words}|dict(words)
        driven=set();pi_bits={b for p in top['ports'].values() if p['direction']=='input' for b in p['bits']};used=set(top['ports'])|set(top.get('netnames',{}))
        def port(stem):
            while stem in used:stem+='x'
            used.add(stem);return stem
        for i,(module,name,spec,read,port_names,target) in enumerate(components):
            cellname,cell=instances[module][0]
            if set(cell['connections'])!=set(port_names.values())|{target}:raise Unproved('component connection interface mismatch')
            bits=cell['connections'][target]
            if cell['port_directions'][target]!='output' or len(bits)!=len(spec['bits']) or any(type(b) is not int for b in bits):raise Unproved('invalid cut output bits')
            if len(set(bits))!=len(bits) or set(bits)&(pi_bits|driven):raise Unproved('cut outputs alias each other or primary inputs')
            driven.update(bits);label=port(f'certificate_cut_{i}')
            top['ports'][label]={'direction':'input','bits':bits};inputs.append(Word(label,words[name].bits,True))
            for j,n in enumerate(read):
                actual_name=port_names[n];bits=cell['connections'][actual_name]
                if cell['port_directions'][actual_name]!='input' or len(bits)!=widths[n]:raise Unproved('component input width/direction mismatch')
                observed=port(f'certificate_input_{i}_{j}')
                top['ports'][observed]={'direction':'output','bits':bits};outputs.append(Word(observed,allwords[n].bits,False))
            del top['cells'][cellname]
        cuts={b for _,name,_,_,_,_ in components for b in words[name].bits}
        expected=Netlist(name='top',n_nets=base.n_nets,net_names=base.net_names,gates=[g for g in base.gates if g.out not in cuts],
            in_words=inputs,out_words=outputs,pis=[b for w in inputs for b in w.bits],pos=[b for w in outputs for b in w.bits],const0=base.const0,const1=base.const1)
        (tmp/'expected.v').write_text(netlist_to_verilog(expected,outputs,'top'))
        (tmp/'abstract.json').write_text(json.dumps({'modules':{'top':top}}))
        yosys(f'read_json {tmp}/abstract.json; hierarchy -top top; check -assert; scc -expect 0; write_verilog -noattr {tmp}/abstract.v')
        for name in ('expected','abstract'):_to_aig(str(tmp/f'{name}.v'),str(tmp/f'{name}.aig'),'top',budget())
        result,detail=_abc_cec(str(tmp/'expected.aig'),str(tmp/'abstract.aig'),budget())
        composition={'status':result,'detail':detail[-2000:],'cut_input_bits':len(driven),
                               'observed_component_input_buses':len(outputs)-len(base.out_words)}
        return composition
