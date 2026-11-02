"""Fresh-input ECO discovery with factored globally shared raw PI sources.

Every source is an independent original PI, including when that PI is itself
rectified. Copies/complements at arbitrary considered sites preserve the
original DAG order. A programmed no-difference answer remains a proposal;
independent actual graph and raw-source checking admits the emitted artifact.
"""
from __future__ import annotations
import hashlib
import math
import time
from .source_sharing import _encode, _shared_patch
from .constant_repair import _atmost, _values
from .cut_dag import totalizer
from .care_seeds import differences
from ..poly.adders import _snapshot
from ..sat.engine import Cnf, Tseitin, SatSolver
from ..sat.equiv import _shared_pi


def selectors(c, sources, targets, max_cost, complements, check):
    """Two symmetric raw-source slots and local copy/phase labels.

    No reachability constraints are needed: raw sources do not depend on any
    selected target. Constant polarities share one physical literal source.
    """
    slots = [[c.new_var() for _ in sources] for _ in range(max_cost)]
    enabled = []
    for ss in slots:
        check(); _atmost(c, ss, 1)
        v = c.new_var(); c.gate_or(v, ss); enabled.append(v)
    if max_cost == 2:
        c.add([-enabled[1], enabled[0]])
        for i, v in enumerate(slots[1]):c.add([-v] + slots[0][:i])
    labels = {t: [c.new_var() for _ in range(2 + 2 * max_cost)] for t in targets}
    selected = {}
    for t, vs in labels.items():
        check(); _atmost(c, vs, 1)
        v = c.new_var(); c.gate_or(v, vs); selected[t] = v
        for j in range(max_cost):
            for flag in vs[2 + 2*j:4 + 2*j]:c.add([-flag, enabled[j]])
            if not complements:c.add([-vs[3 + 2*j]])
    constant = c.new_var(); c.gate_or(constant, [v for vs in labels.values() for v in vs[:2]])
    rhs = totalizer(c, enabled + [constant], max_cost + 1, check=check)
    bounds = {bound: -rhs[bound] for bound in range(1, max_cost + 1)}
    c.add([bounds[max_cost]])
    choices = [v for ss in slots for v in ss] + [v for vs in labels.values() for v in vs]
    return {'slots':slots, 'labels':labels, 'selected':selected, 'choices':choices, 'bounds':bounds}


def propose(case, *, budget_s=120., target_cap=512, source_cap=128,
            max_cost=2, max_iterations=256, conflicts=50000,
            seed_checks=32, complements=True):
    for name, value, lo, hi in [('target_cap',target_cap,1,512),('source_cap',source_cap,1,256),
            ('max_cost',max_cost,1,2),('max_iterations',max_iterations,1,512),
            ('conflicts',conflicts,1,1000000),('seed_checks',seed_checks,0,32)]:
        if type(value) is not int or not lo <= value <= hi:raise ValueError(name+' outside bounded range')
    if type(complements) is not bool:raise ValueError('complements must be Boolean')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .01<=budget_s<=1800:raise ValueError('finite positive PI-sharing budget required')
    start=time.monotonic(); deadline=start+budget_s; learn=verify=None
    history=[]; witnesses=[]; candidates=[]; source_pool=[]; target_pool=[]; seeds={}; lower=0; unresolved=[]
    limits={'target_cap':target_cap,'source_cap':source_cap,'max_cost':max_cost,
            'max_iterations':max_iterations,'conflicts':conflicts,'verifier_conflicts':min(2000000,conflicts*4),
            'seed_checks':seed_checks,'complements':complements,'cnf_clauses':2000000}
    def check():
        if time.monotonic()>=deadline:raise TimeoutError('PI-sharing deadline')
        for s in (learn,verify):
            if s is not None and len(s.cnf.clauses)>limits['cnf_clauses']:raise ValueError('PI-sharing CNF clause bound')
    def finish(reason):
        return {'status':'candidate' if candidates else 'unknown','candidates':candidates,'reason':reason,
            'seconds':time.monotonic()-start,'history':history,'witnesses':witnesses,'difference_seeds':seeds,
            'sources':source_pool,'targets':target_pool,'limits':limits,
            'sampled_lower_bound':lower,'unresolved_cost_bounds':unresolved,
            'method':'factored globally shared raw-PI copy/complement all-output CEGIS',
            'proof_admission':False,'scope':'Original G1/R2 only, finite raw-PI source/target pool and cost1/2 family. All public outputs constrained, including initially equal outputs. Old PI reads retain independent raw values even when rectified; old gate drivers receive repaired fanins. Programmed no-difference is not actual artifact admission, global optimality or a whole-source proof. Explicitly stage and independently prove each artifact.'}
    try:
        a,b=_snapshot(case.g1),_snapshot(case.r2)
        if max(len(a.gates),len(b.gates))>20000 or max(len(a.pis),len(b.pis))>4096 or max(a.n_nets,b.n_nets)>100000:raise ValueError('PI-sharing graph bound')
        for field in ['in_words','out_words']:
            if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('PI-sharing public interface mismatch')
        # Public PI correspondence is used only to rank input fanout in G1/R2.
        # Internal signal names and cross-netlist structural correspondences
        # play no role in source selection or in synthesized functions.
        counts={}
        for nl in (a,b):
            freq={}
            for g in nl.gates:
                for n in g.ins:freq[n]=freq.get(n,0)+1
            for w in nl.in_words:
                for i,n in enumerate(w.bits):counts[w.name,i]=counts.get((w.name,i),0)+freq.get(n,0)
        pi_positions=[(w.name,i,n) for w in a.in_words for i,n in enumerate(w.bits)]
        order={n:(counts[name,i],j) for j,(name,i,n) in enumerate(pi_positions)}
        source_pool=sorted(a.pis,key=lambda n:(-order[n][0],order[n][1]))[:source_cap]
        top=[g.out for g in reversed(a.fanin_cone(list(a.driver_map()))[1])]
        eligible=list(dict.fromkeys(list(a.pos)+list(a.pis)+top))
        eligible=[n for n in eligible if n not in (a.const0,a.const1)]
        target_pool=eligible[:target_cap]
        limits.update(source_total=len(a.pis),target_total=len(eligible),sources_truncated=len(source_pool)<len(a.pis),targets_truncated=len(target_pool)<len(eligible))
        if not target_pool:return finish('no target points')
        def sink_check(c):
            check()
            if len(c.clauses)>limits['cnf_clauses']:raise ValueError('PI-sharing CNF clause bound')
        base=Cnf();lp=selectors(base,source_pool,target_pool,max_cost,complements,lambda:sink_check(base));learn=SatSolver(base)
        enc=Tseitin();names,ap,bp=_shared_pi(enc,a,b)
        vp=selectors(enc.cnf,source_pool,target_pool,max_cost,complements,lambda:sink_check(enc.cnf))
        actual=_encode(enc.cnf,vp,ap,a,source_pool,target_pool);gold=enc.encode(b,bp)
        byname={w.name:w for w in b.out_words};ds=[]
        for w in a.out_words:
            for x,y in zip(w.bits,byname[w.name].bits):
                v=enc.cnf.new_var();enc.cnf.gate_xor2(v,actual[x],gold[y]);ds.append(v)
        different=enc.cnf.new_var();enc.cnf.gate_or(different,ds);sink_check(enc.cnf);verify=SatSolver(enc.cnf)
        seen=set()
        def trace(inputs,origin):
            check();key=tuple(sorted(inputs.items()))
            if key in seen:raise ValueError('repeated PI-sharing counterexample; program mismatch')
            seen.add(key);pi={}
            for w in a.in_words:
                for i,n in enumerate(w.bits):
                    v=learn.new_var();learn.set_const(v,bool(inputs[w.name]>>i&1));pi[n]=v
            out=_encode(learn,lp,pi,a,source_pool,target_pool);expected=_values(b,inputs)
            for w in a.out_words:
                for i,n in enumerate(w.bits):learn.set_const(out[n],bool(expected[w.name][0]>>i&1))
            witnesses.append({'inputs':inputs,'origin':origin});check()
        seeds=differences(a,b,conflicts=conflicts,max_checks=seed_checks,check=check) if seed_checks else {'witnesses':[],'queries':[],'disabled':True,'proof_admission':False}
        initial=[('zero',{w.name:0 for w in a.in_words}),('one',{w.name:(1<<w.width)-1 for w in a.in_words})]
        initial += [('original-difference',w['inputs']) for w in seeds['witnesses']]
        for origin,p in initial:
            if tuple(sorted(p.items())) not in seen:trace(p,origin)
        bound=1
        for step in range(max_iterations):
            check();ok=learn.solve([lp['bounds'][bound]],conflicts=conflicts)
            row={'query':step+1,'cost_bound':bound,'learner_status':ok};history.append(row);check()
            if ok is not True:
                if ok is False:lower=max(lower,bound)
                else:unresolved.append(bound)
                if bound==max_cost:return finish('finite sampled library exhausted' if ok is False else 'bounded learner unknown')
                bound+=1;continue
            mask=[learn.value(v) for v in lp['choices']]
            supports=[next((n for n,v in zip(source_pool,ss) if learn.value(v)),None) for ss in lp['slots']]
            chosen=[]
            for t,vs in lp['labels'].items():
                label=next((i for i,v in enumerate(vs) if learn.value(v)),None)
                if label is None:continue
                if label<2:o={'target':t,'kind':'const','inputs':[],'inverted':[],'value':label}
                else:o={'target':t,'kind':'buf' if label%2==0 else 'not','inputs':[supports[(label-2)//2]],'inverted':[False]}
                chosen.append(o)
            row.update(supports=supports,repairs=chosen)
            # Actual application also performs a cycle check. The raw-only
            # construction guarantees acyclicity, so errors are not search
            # exclusions and must be reported rather than silently discarded.
            text,composed,cost=_shared_patch(a,chosen) if chosen else (None,a,0)
            if cost>bound:raise ValueError('PI-sharing exact artifact cost exceeds encoded bound')
            ok=verify.solve([v if on else -v for v,on in zip(vp['choices'],mask)]+[different],conflicts=limits['verifier_conflicts'])
            row['counterexample_found']=ok;check()
            if ok is False:
                if not chosen:return finish('unchanged circuit')
                candidates.append({'patch_v':text,'cost':cost,'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),
                    'repairs':chosen,'rewires':len(chosen),'status':'candidate','whole_artifact_proved':False,
                    'program_check':'bounded SAT reports no all-output difference; independent actual graph/raw proof required'})
                return finish('programmed candidate found')
            if ok is None:return finish('bounded all-output verifier unknown')
            p={w.name:sum(int(verify.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
            if _values(composed,p)==_values(b,p):raise ValueError('PI-sharing counterexample fails actual patch replay')
            row.update(inputs=p,resimulation_checked=True);trace(p,'actual-patch-counterexample')
        return finish('learner query bound exhausted')
    except (ValueError,KeyError,RecursionError,MemoryError,TimeoutError) as exc:return finish(type(exc).__name__+': '+str(exc))
    finally:
        for s in (learn,verify):
            if s is not None:s.close()
