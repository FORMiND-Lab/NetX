"""Reduce ECO patch ports using whole-design care, never free-port equivalence.

A substitution is a hypothesis. Simulation only rejects candidates; both graph
and raw-source application proofs are required before accepting a lower cost.
"""
from __future__ import annotations
import hashlib
import time
from pathlib import Path
import numpy as np
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.netlist import Gate
from netx.circuit.sim import simulate
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.functional import vid
from netx.eco.patch_artifact import apply, verify, logical
from netx.verify.source_patch import verify as verify_source


def substitute(text, source, target):
    """Emit one same-polarity input merge, pruning dead patch logic/ports."""
    patch=parse_verilog_netlist(text)
    inputs={logical(w.name):w.bits[0] for w in patch.in_words}
    if source==target or source not in inputs or target not in inputs:
        raise ValueError('expected two distinct patch inputs')
    old,new=inputs[source],inputs[target]
    patch.gates=[Gate(g.kind,g.out,tuple(new if b==old else b for b in g.ins)) for g in patch.gates]
    for attr in ('_driver_map','_topo_cache'):
        if hasattr(patch,attr):delattr(patch,attr)
    needed,gates=patch.fanin_cone(patch.pos)
    ins=[w for w in patch.in_words if w.bits[0] in needed]
    outs=patch.out_words
    labels={w.bits[0]:logical(w.name) for w in ins+outs};wires=[];reserved=set(labels.values())
    def ref(bit):
        if bit==patch.const0:return "1'b0"
        if bit==patch.const1:return "1'b1"
        if bit not in labels:
            name='netx_merge_'+str(bit)
            while name in reserved:name+='x'
            reserved.add(name);labels[bit]=name;wires.append(name)
        return vid(labels[bit])
    body=[f"  {g.kind} netx_m{i}({', '.join(ref(b) for b in (g.out,*g.ins))});" for i,g in enumerate(gates)]
    names=[logical(w.name) for w in outs+ins]
    lines=['module top_eco('+', '.join(vid(n) for n in names)+');']
    lines+=['  output '+vid(logical(w.name))+';' for w in outs]
    lines+=['  input '+vid(logical(w.name))+';' for w in ins]
    lines+=['  wire '+vid(n)+';' for n in wires]
    return '\n'.join(lines+body+['endmodule'])+'\n'


def samples(case,lanes=4):
    if type(lanes) is not int or not 1<=lanes<=64:raise ValueError('lanes must be an integer in 1..64')
    rng=np.random.default_rng(93017)
    flat=rng.integers(0,2**64,size=(len(case.g1.pis),lanes),dtype=np.uint64)
    # Random-only signatures miss rare enables and deep priority inputs.
    # Reserve at least half the existing pattern budget for random stimuli;
    # the other half includes boundaries and bounded walking-one/zero probes.
    directed_bits=min(len(flat),(lanes*64//2-2)//2)
    flat[:,0]&=~np.uint64(1)
    flat[:,0]|=np.uint64(2)
    for i in range(directed_bits):
        for pattern,onehot in ((2+2*i,True),(3+2*i,False)):
            lane,bit=divmod(pattern,64);mask=np.uint64(1<<bit)
            if onehot:
                flat[:,lane]&=~mask;flat[i,lane]|=mask
            else:
                flat[:,lane]|=mask;flat[i,lane]&=~mask
    words={};offset=0
    for word in case.g1.in_words:
        words[word.name]=flat[offset:offset+word.width];offset+=word.width
    def inputs(nl):
        if {(w.name,w.width) for w in nl.in_words}!={(w.name,w.width) for w in case.g1.in_words}:raise ValueError('input interface mismatch')
        return {b:words[w.name][i] for w in nl.in_words for i,b in enumerate(w.bits)}
    golden=simulate(case.r2,inputs(case.r2),lanes)
    expected={w.name:[golden[b] for b in w.bits] for w in case.r2.out_words}
    def accepts(candidate):
        nl=apply(case.g1,candidate)
        if {(w.name,w.width) for w in nl.out_words}!={(name,len(v)) for name,v in expected.items()}:return False
        actual=simulate(nl,inputs(nl),lanes)
        return all(np.array_equal(actual[b],expected[w.name][i]) for w in nl.out_words for i,b in enumerate(w.bits))
    return accepts


def optimize(case,text,timeout=10.,max_candidates=256):
    start=time.monotonic();deadline=start+timeout;best=text;digest=lambda t:hashlib.sha256(t.encode()).hexdigest()
    report={'status':'not-improved','method':'patch-input merge hypotheses + whole-design graph/raw-source CEC','original_sha256':digest(text),'attempts':[],'simulation_rejections':0,'candidates':0,'accepted':[]}
    try:
        cost=eco_patch_cost(best)['cost'];report['original_cost']=cost
        if timeout<=0 or max_candidates<=0:return best,dict(report,status='unknown',reason='no search budget',selected_cost=cost)
        accepts=samples(case)
        while time.monotonic()<deadline and report['candidates']<max_candidates:
            inputs=sorted(logical(w.name) for w in parse_verilog_netlist(best).in_words);improved=False
            for source in inputs:
                for target in inputs:
                    if source==target:continue
                    if time.monotonic()>=deadline or report['candidates']>=max_candidates:break
                    report['candidates']+=1
                    candidate=substitute(best,source,target);new_cost=eco_patch_cost(candidate)['cost']
                    if new_cost>=cost:continue
                    try:plausible=accepts(candidate)
                    except ValueError:plausible=False
                    if not plausible:report['simulation_rejections']+=1;continue
                    attempt={'source':source,'target':target,'cost':new_cost,'artifact_sha256':digest(candidate)};report['attempts'].append(attempt)
                    left=deadline-time.monotonic()
                    if left<=0:break
                    proof=verify(case,candidate,left);attempt['graph_proof']=proof
                    if proof['status']!='proved':continue
                    left=deadline-time.monotonic()
                    if left<=0:break
                    raw=verify_source(Path(case.dir)/'g1.v',Path(case.dir)/'r2.v',candidate,left);attempt['raw_source_proof']=raw
                    if raw['status']!='proved' or time.monotonic()>=deadline:continue
                    best=candidate;cost=new_cost;report['accepted'].append(attempt);improved=True;break
                if improved:break
            if not improved:break
        report.update(status='proved' if report['accepted'] else 'not-improved',selected_cost=cost,artifact_sha256=digest(best),budget_exhausted=time.monotonic()>=deadline or report['candidates']>=max_candidates)
    except Exception as exc:
        report.update(status='proved' if report['accepted'] else 'unknown',reason=f'{type(exc).__name__}: {exc}'[:1000],selected_cost=eco_patch_cost(best)['cost'],artifact_sha256=digest(best))
    report['seconds']=time.monotonic()-start
    return best,report
