"""Bounded exact Shannon refinement of an actual Boolean word pair."""
import hashlib,json,math,time
import numpy as np
from netx.poly.adders import _snapshot,view_digest
from netx.verify.bdd_pair import prove_pair as bdd_pair,variable_order
from netx.circuit.sim import simulate
from .pi_cofactor import cofactor,restore


def _pivot(n):
    # Structural over-approximation ranks cost only. Every chosen pivot is
    # still an independent physical PI and both Boolean values are required.
    order=variable_order(n,'control-first-output-support')
    positions={bit:i for i,bit in enumerate(n.pis)}
    supports={bit:1<<i for bit,i in positions.items()};counts=[0]*len(n.pis)
    for constant in (n.const0,n.const1):
        if constant is not None:supports[constant]=0
    for gate in n.topo_gates():
        mask=0
        for bit in gate.ins:mask|=supports[bit]
        supports[gate.out]=mask
        while mask:
            low=mask&-mask;counts[low.bit_length()-1]+=1;mask^=low
    bit=max(order,key=lambda bit:counts[positions[bit]])
    return bit,counts[positions[bit]]


def prove_pair(nl,timeout=120,*,max_depth=2,max_nodes=500000,max_work=50000000,max_cache=250000,probe_seconds=20,
               cofactored=False):
    """Refine an exact pair. Callers may supply a root already constant-folded by cofactoring."""
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0:raise ValueError('finite positive refinedpair budget required')
    if type(max_depth) is not int or not 0<=max_depth<=3:raise ValueError('refinement depth must be0..3')
    if type(probe_seconds) not in (int,float) or not math.isfinite(probe_seconds) or probe_seconds<=0:raise ValueError('finite positive probe budget required')
    if type(cofactored) is not bool:raise ValueError('cofactored must be Boolean')
    started=time.monotonic();deadline=started+timeout;records=[];covered=bytearray(1<<max_depth);counterexample=None;counterexample_outputs=None;reason=None
    n=_snapshot(nl)
    if len(n.pis)>256 or len(n.gates)>20000:raise ValueError('refinement graph bound')
    def visit(fixed,path):
        nonlocal counterexample,counterexample_outputs,reason
        if time.monotonic()>=deadline:reason='shared Shannon deadline';return 'unknown'
        v=n if cofactored and not fixed else cofactor(n,fixed)
        left=min(probe_seconds,deadline-time.monotonic())
        if left<=0:reason='cofactor preprocessing deadline';return 'unknown'
        gc_fraction = .7 if cofactored and not fixed else .5
        r=bdd_pair(v,left,max_nodes=max_nodes,max_work=max_work,max_cache=max_cache,gc_fraction=gc_fraction)
        node={'path':path,'fixed':dict(fixed),'view_digest':view_digest(v),'bdd':r};records.append(node)
        if time.monotonic()>=deadline:reason='late refined node';return 'unknown'
        if r['status']=='proved':
            low=(int(path,2) if path else 0)<<(max_depth-len(path));high=low+(1<<(max_depth-len(path)))
            if any(covered[low:high]):raise ValueError('overlapping proved partition cells')
            covered[low:high]=b'\1'*(high-low);node['status']='proved';return 'proved'
        if r['status']=='refuted' and r.get('counterexample') is not None:
            raw=restore(n,v,fixed,r['counterexample']);inputs={b:np.array([(raw[w.name]>>i)&1],dtype=np.uint64) for w in n.in_words for i,b in enumerate(w.bits)};observed=simulate(n,inputs,1);outputs=[sum((int(observed[b][0])&1)<<i for i,b in enumerate(w.bits)) for w in n.out_words]
            if outputs[0]==outputs[1]:raise ValueError('refined counterexample failed complete rawpair replay')
            if time.monotonic()>=deadline:reason='late originalpair counterexample';return 'unknown'
            counterexample=raw;counterexample_outputs=outputs;node['status']='refuted';return 'refuted'
        if len(path)>=max_depth or not v.pis:reason=r.get('reason','unproved final refined leaf');node['status']='unknown';return 'unknown'
        pivot,score=_pivot(v)
        if pivot in fixed or pivot not in n.pis:raise ValueError('refinement pivot is not an independent remaining PI')
        node['pivot']=pivot;node['pivot_score']=score
        for value in [0,1]:
            status=visit({**fixed,pivot:value},path+str(value))
            if status!='proved':node['status']=status;return status
        node['status']='proved-by-both-children';return 'proved'
    try:
        status=visit({},'')
        if status=='proved' and not all(covered):raise ValueError('incomplete refined coverage')
    except (ValueError,KeyError,TypeError,RecursionError,MemoryError) as exc:status='unknown';reason=type(exc).__name__+': '+str(exc)
    if time.monotonic()>=deadline:status='unknown';reason='late complete refined pair'
    result = {'status':status,'complete':status=='proved','method':'exact-actual-pair-shannon-bdd','pivot_policy':'structural-support-incidence, ties by BDD order','max_depth':max_depth,'covered_cells':sum(covered),'planned_cells':len(covered),'coverage_sha256':hashlib.sha256(covered).hexdigest(),'trace_sha256':hashlib.sha256(json.dumps(records,sort_keys=True,separators=(',',':')).encode()).hexdigest(),'nodes':records,'peak_nodes':max((r['bdd'].get('peak_nodes',r['bdd'].get('nodes',0)) for r in records),default=0),'work':sum(r['bdd'].get('work',0) for r in records),'input_bits':len(n.pis),'max_nodes':max_nodes,'max_work':max_work,'max_cache':max_cache,'probe_seconds':probe_seconds,'compared_output_bits':n.out_words[0].width if status=='proved' else None,'counterexample':counterexample,'counterexample_outputs':counterexample_outputs,'reason':reason,'source_view_digest':view_digest(n),'seconds':time.monotonic()-started,'scope':'Exact supplied completeactualwordpair only; eachbinarypivot is a remainingindependentPI. Bothchildrenmandatory; allotherinputs universal. Partial/lateunknown, nofreecutwholeartifactrefutation.'}

    finished=time.monotonic()
    if finished>=deadline:result.update(status='unknown',complete=False,reason='late complete refined metadata')
    result['seconds']=finished-started
    return result
