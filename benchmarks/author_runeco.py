"""Author ABC runeco on explicitly selected, independently proved ECO cuts.

This is not a reproduction of a full ICCAD2021 target-selection algorithm.
Normalized old drivers retain NEW fanin values, including PI rectifications.
Every translated patch still requires graph and independent raw-source proof.
"""
from pathlib import Path
import json,hashlib,math,re,subprocess,time
from netx.circuit.verilog import parse_verilog_netlist
from netx.verify.cec import ABC
from netx.eco.patch_artifact import apply,logical
from netx.eco.iccad21 import vid
from netx.domain.patch_cost import eco_patch_cost
from netx.verify.source_patch import verify as raw_verify
from netx.eco.patch_artifact import verify as graph_verify


def targets_from_patch(case,text):
    p=parse_verilog_netlist(text);names={logical(n):b for b,n in case.g1.net_names.items()}
    if p.name!='top_eco' or any(w.width!=1 for w in p.out_words):raise ValueError('scalar top_eco incumbent required')
    apply(case.g1,text)
    return [names[logical(w.name)] for w in p.out_words]


def build(case,targets):
    a,b=case.g1,case.r2
    if not targets or len(set(targets))!=len(targets) or not set(targets)<=set(a.net_names):raise ValueError('distinct original targets required')
    if set(targets)&{a.const0,a.const1}:raise ValueError('literal target unsupported')
    for field in ['in_words','out_words']:
        if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('public interface mismatch')
    shared={(w.name,i):f'n_{bit}' for w in a.in_words for i,bit in enumerate(w.bits)}
    b_pi={bit:shared[w.name,i] for w in b.in_words for i,bit in enumerate(w.bits)}
    pi=[f'n_{bit}' for w in a.in_words for bit in w.bits]
    ordered=[(w.name,i,bit) for w in a.out_words for i,bit in enumerate(w.bits)]
    po=[f'po_{i}' for i in range(len(ordered))];replacements={bit:f't_{i}' for i,bit in enumerate(targets)}
    def emit(n,is_f):
        def old(bit):
            if bit==n.const0:return "1'b0"
            if bit==n.const1:return "1'b1"
            return (f'n_{bit}' if is_f else b_pi.get(bit,f'g_{bit}'))
        def actual(bit):return replacements.get(bit,old(bit)) if is_f else old(bit)
        lines=['module top('+','.join(pi+po)+');','input '+','.join(pi)+';','output '+','.join(po)+';']
        wires=set(replacements.values()) if is_f else set()
        gates=n.topo_gates()
        for g in gates:
            wires.add(old(g.out));wires.update(actual(bit) for bit in g.ins)
        wires-=set(pi+po+ ["1'b0","1'b1"])
        if wires:lines.append('wire '+','.join(sorted(wires))+';')
        for i,g in enumerate(gates):lines.append(g.kind+' g'+str(i)+'('+','.join([old(g.out)]+[actual(bit) for bit in g.ins])+');')
        outputs={w.name:w for w in n.out_words}
        for index,(name,i,_) in enumerate(ordered):lines.append('buf out'+str(index)+'('+po[index]+','+actual(outputs[name].bits[i])+');')
        return '\n'.join(lines+['endmodule'])+'\n'
    return {'implementation':emit(a,True),'specification':emit(b,False),
            'weights':'\n'.join(f'n_{n} 1' for n in sorted(a.net_names) if n not in (a.const0,a.const1))+'\n',
            'target_map':{f't_{i}':n for i,n in enumerate(targets)},'targets':targets,
            'scope':'Exact all-fanout cuts; old drivers keep patched fanins. Same raw native PI/PO order, no incumbent function supplied to ABC.'}


def translate(case,raw,prepared):
    # ABC's zero-support emitter may write an empty input/wire declaration.
    # Remove only this syntax with no declared signal, at this known boundary.
    raw=re.sub(r'^\s*(?:input|wire)\s*;\s*$', '',raw,flags=re.M)
    p=parse_verilog_netlist(raw);a=case.g1;tmap=prepared['target_map'];targets=set(tmap.values())
    if p.name!='patch' or any(w.width!=1 for w in p.in_words+p.out_words):raise ValueError('unexpected ABC patch interface')
    if {w.name for w in p.out_words}!=set(tmap):raise ValueError('ABC omitted or added targets')
    outputs={w.bits[0]:logical(a.net_names[tmap[w.name]]) for w in p.out_words};inputs={}
    for w in p.in_words:
        match=re.fullmatch(r'n_(\d+)',w.name)
        if match is None:raise ValueError('ABC divisor is not an original old-driver signal')
        bit=int(match[1])
        if bit not in a.net_names:raise ValueError('unknown ABC original divisor')
        name=logical(a.net_names[bit])+('_in' if bit in targets else '')
        if name in outputs.values() or name in inputs.values():raise ValueError('ambiguous translated support')
        inputs[w.bits[0]]=name
    labels={**inputs,**outputs};reserved=set(logical(n) for n in a.net_names.values())|set(labels.values());wires=[]
    def ref(bit):
        if bit==p.const0:return "1'b0"
        if bit==p.const1:return "1'b1"
        if bit not in labels:
            name='netx_abc_'+str(bit)
            while name in reserved:name+='x'
            reserved.add(name);labels[bit]=name;wires.append(name)
        return vid(labels[bit])
    body=[g.kind+' g'+str(i)+'('+','.join(ref(bit) for bit in (g.out,*g.ins))+');' for i,g in enumerate(p.topo_gates())]
    names=list(outputs.values())+list(inputs.values());lines=['module top_eco('+','.join(vid(n) for n in names)+');']
    lines+=['output '+vid(n)+';' for n in outputs.values()]+['input '+vid(n)+';' for n in inputs.values()]+['wire '+vid(n)+';' for n in wires]
    text='\n'.join(lines+body+['endmodule'])+'\n'
    apply(a,text);eco_patch_cost(text)
    return text


def run(case,incumbent,root,timeout=120,proof_seconds=30):
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or not 1<=timeout<=1800:raise ValueError('bounded ABC timeout required')
    if type(proof_seconds) not in (int,float) or not math.isfinite(proof_seconds) or not .001<=proof_seconds<=1800:raise ValueError('bounded proof timeout required')
    root=Path(root);root.mkdir();started=time.monotonic();prepared=build(case,targets_from_patch(case,incumbent))
    for field,name in [('implementation','F.v'),('specification','G.v'),('weights','weight.txt')]: (root/name).write_text(prepared[field])
    (root/'bindings.json').write_text(json.dumps(prepared,indent=2)+'\n')
    command=f'runeco -T {max(1,int(timeout))} -u F.v G.v weight.txt'
    out={'status':'unknown','method':'author ABC runeco on incumbent-selected all-fanout cuts','incumbent_cost':eco_patch_cost(incumbent)['cost'],'targets':len(prepared['targets']),'command':command,'abc_seconds':None,'cost':None,'candidate_verilog':None,'whole_artifact_proved':False,'improved':False}
    try:
        baseline_graph=graph_verify(case,incumbent,proof_seconds)
        baseline_raw=raw_verify(Path(case.dir)/'g1.v',Path(case.dir)/'r2.v',incumbent,proof_seconds)
    except (ValueError,TimeoutError,subprocess.SubprocessError,OSError) as exc:
        out.update(reason='incumbent proof unavailable: '+type(exc).__name__+': '+str(exc),seconds=time.monotonic()-started)
        (root/'result.json').write_text(json.dumps(out,indent=2)+'\n');return out
    out['incumbent_proof']={'graph':baseline_graph,'raw_source':baseline_raw}
    if baseline_graph['status']!='proved' or baseline_raw['status']!='proved':
        out.update(reason='incumbent did not independently prove; no cost-improvement claim',seconds=time.monotonic()-started)
        (root/'result.json').write_text(json.dumps(out,indent=2)+'\n');return out
    try:
        t=time.monotonic();r=subprocess.run([ABC,'-c',command],cwd=root,capture_output=True,text=True,timeout=timeout+5)
        out['abc_seconds']=time.monotonic()-t;(root/'abc.stdout').write_text(r.stdout);(root/'abc.stderr').write_text(r.stderr);out['exit_code']=r.returncode
        if r.returncode!=0 or not (root/'patch.v').is_file():out['reason']='ABC did not produce a patch; exit code alone is not acceptance'
        if r.returncode==0 and (root/'patch.v').is_file():
            raw=(root/'patch.v').read_text();out['empty_declarations_removed']=len(re.findall(r'^\s*(?:input|wire)\s*;\s*$',raw,flags=re.M))
            text=translate(case,raw,prepared);(root/'candidate.v').write_text(text)
            out.update(cost=eco_patch_cost(text)['cost'],candidate_verilog=text,artifact_sha256=hashlib.sha256(text.encode()).hexdigest())
            out['graph_proof']=graph_verify(case,text,proof_seconds)
            out['raw_proof']=raw_verify(Path(case.dir)/'g1.v',Path(case.dir)/'r2.v',text,proof_seconds)
            ok=out['graph_proof']['status']==out['raw_proof']['status']=='proved'
            out.update(status='proved' if ok else 'unknown',whole_artifact_proved=ok,improved=ok and out['cost']<out['incumbent_cost'])
    except (ValueError,TimeoutError,subprocess.SubprocessError,OSError) as exc:
        if isinstance(exc,subprocess.TimeoutExpired):
            (root/'abc.stdout').write_bytes(exc.stdout or b'');(root/'abc.stderr').write_bytes(exc.stderr or b'')
        out['reason']=type(exc).__name__+': '+str(exc)
    out['seconds']=time.monotonic()-started;(root/'result.json').write_text(json.dumps(out,indent=2)+'\n');return out


def main():
    import argparse,shutil
    from netx.eco.iccad21 import Case2021
    from netx.application.toolchain import fingerprints
    parser=argparse.ArgumentParser(description='ABC author runeco given-incumbent-cuts optimizer control, with independent whole-artifact proof. Not blind target discovery.')
    parser.add_argument('--case',required=True,help='directory with g1.v, r1.v and r2.v')
    parser.add_argument('--incumbent',required=True,help='scalar top_eco patch; independently proved before comparison')
    parser.add_argument('--out',required=True,help='new output directory; existing results are never overwritten')
    parser.add_argument('--abc-timeout',type=float,default=60.)
    parser.add_argument('--proof-timeout',type=float,default=20.)
    args=parser.parse_args();source=Path(args.case).resolve(strict=True);incumbent=Path(args.incumbent).resolve(strict=True)
    if (not math.isfinite(args.abc_timeout) or not 1<=args.abc_timeout<=1800
            or not math.isfinite(args.proof_timeout) or not .001<=args.proof_timeout<=1800):parser.error('finite bounded backend/proof timeouts required')
    root=Path(args.out).resolve();root.mkdir(parents=True);inputs=root/'inputs';inputs.mkdir()
    for name in ['g1.v','r1.v','r2.v']:shutil.copy2(source/name,inputs/name)
    shutil.copy2(incumbent,inputs/'incumbent.v')
    sha=lambda p:hashlib.sha256(p.read_bytes()).hexdigest()
    hashes={n:sha(inputs/n) for n in ['g1.v','r1.v','r2.v','incumbent.v']};tools=fingerprints()
    plan={'method':'author ABC runeco given-incumbent-cuts control','module_sha256':sha(Path(__file__)),
          'input_sha256':hashes,'tools':tools,'abc_seconds':args.abc_timeout,'proof_seconds_per_stage':args.proof_timeout,
          'objective':'ABC unit signal-support weights; exported ICCAD2021 primitive cost measured separately',
          'scope':'Selected incumbent cut locations supplied, incumbent functions not supplied to ABC. G1/R2 synthesis only; not full2024NPN or2025signal-selection reproduction.',
          'timing':'ABC request plus5s process allowance; four proof stages each capped separately. Total measured separately; not original contest hardware certification.',
          'sota_claim':False}
    (root/'plan.json').write_text(json.dumps(plan,indent=2)+'\n')
    result=run(Case2021(str(inputs)),(inputs/'incumbent.v').read_text(),root/'attempt',args.abc_timeout,args.proof_timeout)
    if hashes!={n:sha(inputs/n) for n in hashes} or tools!=fingerprints():
        result.update(status='unknown',whole_artifact_proved=False,improved=False,reason='source/tool identity changed during experiment')
    result['plan_sha256']=sha(root/'plan.json');(root/'result.json').write_text(json.dumps(result,indent=2)+'\n')
    print(json.dumps({k:v for k,v in result.items() if k not in ['candidate_verilog','graph_proof','raw_proof','incumbent_proof']}))


if __name__=='__main__':main()
