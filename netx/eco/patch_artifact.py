"""Apply an actual scalar top_eco artifact to original G1 signal names.

Validation is separate from the internal rectification representation. Names
must resolve in G1, drivers must be unique, and the resulting graph must be a
closed combinational DAG before an equivalence query is meaningful.
"""
from copy import deepcopy
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.netlist import Gate


def logical(name):return name[1:].strip() if name.startswith('\\') else name


def apply(g1,text,*,return_mapping=False):
    patch=parse_verilog_netlist(text)
    if patch.name!='top_eco':raise ValueError('expected top_eco')
    ports=patch.in_words+patch.out_words
    if any(w.width!=1 for w in ports):raise ValueError('patch ports must be scalar')
    if len({logical(w.name) for w in ports})!=len(ports):raise ValueError('duplicate patch ports')
    names={logical(n):b for b,n in g1.net_names.items()}
    if len(names)!=len(g1.net_names):raise ValueError('ambiguous G1 signal names')
    targets={}
    for w in patch.out_words:
        n=logical(w.name)
        if n not in names:raise ValueError('unknown patch output '+n)
        targets[n]=names[n]
    if not targets:raise ValueError('patch has no targets')
    result=deepcopy(g1)
    replacements={bit:result.new_net('netx_new_'+str(bit)) for bit in targets.values()}
    mapping={w.bits[0]:replacements[targets[logical(w.name)]] for w in patch.out_words}
    for w in patch.in_words:
        n=logical(w.name)
        if n.endswith('_in') and n[:-3] in targets:mapping[w.bits[0]]=targets[n[:-3]]
        elif n in names and n not in targets:mapping[w.bits[0]]=names[n]
        else:raise ValueError('unknown or ambiguous patch input '+n)
    # All original fanouts use the new value. The old driver is retained for
    # x_in, and its own fanins also receive all-fanout changes. This includes
    # legal rectification of primary inputs (official problem Table 5).
    gates=[Gate(g.kind,g.out,tuple(replacements.get(b,b) for b in g.ins)) for g in g1.gates]
    result.pos=[replacements.get(b,b) for b in result.pos]
    for w in result.out_words:w.bits=[replacements.get(b,b) for b in w.bits]
    if patch.const0 is not None:mapping[patch.const0]=result.get_const(0)
    if patch.const1 is not None:mapping[patch.const1]=result.get_const(1)
    for bit in range(patch.n_nets):
        if bit not in mapping:mapping[bit]=result.new_net('netx_patch_'+str(bit))
    gates += [Gate(g.kind,mapping[g.out],tuple(mapping[b] for b in g.ins)) for g in patch.gates]
    # Check every used driver and detect cycles with Kahn's algorithm. Cached
    # topology copied from G1 must never be trusted for the modified graph.
    result.gates=gates
    for attr in ('_driver_map','_topo_cache'):
        if hasattr(result,attr):delattr(result,attr)
    drivers={}
    for g in gates:
        if g.out in drivers or g.out in result.pis:raise ValueError('multiple drivers')
        drivers[g.out]=g
    known=set(result.pis)|{b for b in (result.const0,result.const1) if b is not None}
    todo={g.out:set(g.ins)-known for g in gates};users={}
    for out,deps in todo.items():
        for b in deps:users.setdefault(b,[]).append(out)
    ready=[b for b,deps in todo.items() if not deps]
    while ready:
        b=ready.pop();known.add(b)
        for out in users.get(b,[]):
            todo[out].discard(b)
            if not todo[out] and out not in known:ready.append(out)
    if any(g.out not in known for g in gates) or any(b not in known for b in result.pos):
        raise ValueError('cyclic or undriven patch composition')
    return (result,mapping) if return_mapping else result


def externalize(case,text,canonical_outputs=False):
    """Translate a trusted canonical-emitter patch into scalar original names.

    Only call at the known emitter boundary. Never repair arbitrary imported
    patch names by guessing IDs during verification.
    """
    from netx.eco.functional import _support_original_name,vid
    patch=parse_verilog_netlist(text)
    needed,_=patch.fanin_cone(patch.pos)
    used=needed & set(patch.pis)
    inputs={b:_support_original_name(case,logical(patch.net_names[b])) for b in patch.pis if b in used}
    outputs={b:(_support_original_name(case,logical(patch.net_names[b])) if canonical_outputs else logical(patch.net_names[b])) for b in patch.pos}
    if len(set(outputs.values()))!=len(outputs):raise ValueError('aliased output names')
    inputs={b:n+'_in' if n in outputs.values() else n for b,n in inputs.items()}
    if set(inputs.values()) & set(outputs.values()):raise ValueError('ambiguous patch ports')
    labels={**inputs,**outputs};reserved=set(labels.values());wires=[]
    def ref(b):
        if b==patch.const0:return "1'b0"
        if b==patch.const1:return "1'b1"
        if b not in labels:
            n=f'netx_p{b}'
            while n in reserved:n+='x'
            reserved.add(n);labels[b]=n;wires.append(n)
        return vid(labels[b])
    _,gates=patch.fanin_cone(patch.pos)
    body=[f"  {g.kind} netx_g{i}({', '.join(ref(b) for b in (g.out,*g.ins))});" for i,g in enumerate(gates)]
    port_names=list(outputs.values())+list(inputs.values())
    lines=['module top_eco('+', '.join(vid(n) for n in port_names)+');']
    lines += [f'  output {vid(n)};' for n in outputs.values()]
    lines += [f'  input {vid(n)};' for n in inputs.values()]
    lines += [f'  wire {vid(n)};' for n in wires]
    return '\n'.join(lines+body+['endmodule'])+'\n'


def verify(case,text,timeout=30):
    import hashlib,tempfile,time
    from pathlib import Path
    from netx.eco.functional import emit_full
    from netx.verify.cec import _to_aig,_abc_cec
    start=time.monotonic()
    def remaining():
        left=timeout-(time.monotonic()-start)
        if left<=0:raise TimeoutError('patch application verification deadline')
        return left
    patched=apply(case.g1,text)
    with tempfile.TemporaryDirectory(prefix='netx-apply-patch-') as d:
        d=Path(d);p=d/'patched.v';gold=d/'gold.v';pa=d/'patched.aig';ga=d/'gold.aig'
        p.write_text(emit_full(patched));gold.write_text(emit_full(case.r2))
        _to_aig(str(p),str(pa),'top',remaining());_to_aig(str(gold),str(ga),'top',remaining())
        verdict,detail=_abc_cec(str(pa),str(ga),remaining())
    return {'status':{'equiv':'proved','cex':'refuted'}.get(verdict,'unknown'),
            'scope':'actual patch ports connected to original G1; all outputs versus R2',
            'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'method':'yosys-abc-cec','detail':detail[-1000:]}
