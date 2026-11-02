"""Original-input-only discovery of globally shared old-source Boolean roots."""
from __future__ import annotations
import hashlib,math,time
from .shared_program import selectors,encode,decode,materialize,simple_cycles
from .constant_repair import _values
from .care_seeds import differences
from ..poly.adders import _snapshot
from ..sat.engine import Cnf,Tseitin,SatSolver
from ..sat.equiv import _shared_pi


def pools(a,target_cap,source_cap,raw_only):
    top=[g.out for g in reversed(a.fanin_cone(list(a.driver_map()))[1])]
    allpoints=[n for n in dict.fromkeys(list(a.pos)+list(a.pis)+top) if n not in (a.const0,a.const1)]
    sources=list(a.pis) if raw_only else list(dict.fromkeys(list(a.pis)+allpoints))
    return sources[:source_cap],allpoints[:target_cap],len(sources),len(allpoints)


def propose(case,*,budget_s=120.,target_cap=512,source_cap=256,source_slots=4,gate_slots=3,
            max_cost=8,max_iterations=256,conflicts=50000,seed_checks=32,raw_only=False,
            source_bits=None,target_bits=None):
    for name,value,lo,hi in [('target_cap',target_cap,1,512),('source_cap',source_cap,1,512),('source_slots',source_slots,1,4),('gate_slots',gate_slots,0,3),('max_cost',max_cost,1,8),('max_iterations',max_iterations,1,512),('conflicts',conflicts,1,1000000),('seed_checks',seed_checks,0,32)]:
        if type(value) is not int or not lo<=value<=hi:raise ValueError(name+' outside bounded range')
    if type(raw_only) is not bool:raise ValueError('raw_only must be Boolean')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .01<=budget_s<=1800:raise ValueError('finite positive shared-material budget required')
    for name,values,cap in [('source_bits',source_bits,source_cap),('target_bits',target_bits,target_cap)]:
        if values is not None and (not isinstance(values,list) or len(values)>cap or any(type(n) is not int or n<0 for n in values) or len(set(values))!=len(values)):
            raise ValueError(name+' must be unique original IDs within its pool cap')
    if target_bits==[]:raise ValueError('target_bits must be nonempty when explicit')
    started=time.monotonic();deadline=started+budget_s;learn=verify=None;history=[];witnesses=[];candidates={};sources=[];targets=[];seeds={};lower=0;unresolved=[]
    limits={'target_cap':target_cap,'source_cap':source_cap,'source_slots':source_slots,'gate_slots':gate_slots,'max_cost':max_cost,'max_iterations':max_iterations,'conflicts':conflicts,'verifier_conflicts':min(2000000,conflicts*4),'seed_checks':seed_checks,'raw_only':raw_only,'cnf_clauses':2000000,'source_cycle_clause_count':len(simple_cycles(source_slots))}
    def check():
        if time.monotonic()>=deadline:raise TimeoutError('shared-material deadline')
        for solver in (learn,verify):
            if solver is not None and len(solver.cnf.clauses)>limits['cnf_clauses']:raise ValueError('shared-material CNF clause bound')
    def finish(reason):
        return {'status':'candidate' if candidates else 'unknown','candidates':sorted(candidates.values(),key=lambda c:(c['cost'],c['artifact_sha256']))[:4],
            'reason':reason,'seconds':time.monotonic()-started,'history':history,'witnesses':witnesses,'difference_seeds':seeds,'sources':sources,'targets':targets,'limits':limits,'sampled_lower_bound':lower,'unresolved_cost_bounds':unresolved,
            'method':'factored globally shared old-driver imports and two-input material roots with all-output CEGIS','proof_admission':False,
            'scope':'Finite original G1/R2-only <=4-import/3-binary-root library. All outputs constrained. Old drivers receive repaired fanins, raw PI old values stay independent, source dependency cycles through length4 excluded and actual artifacts applied/cycle checked. Programmed no-difference is not graph/raw proof or IR admission. Explicitly stage and prove each exact artifact. No full ECO/global-optimum claim.'}
    try:
        a,b=_snapshot(case.g1),_snapshot(case.r2)
        if max(len(a.gates),len(b.gates))>20000 or max(len(a.pis),len(b.pis))>4096 or max(a.n_nets,b.n_nets)>100000:raise ValueError('shared-material graph bound')
        for field in ['in_words','out_words']:
            if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('shared-material interface mismatch')
        sources,targets,source_total,target_total=pools(a,target_cap,source_cap,raw_only)
        universe=(set(a.pis)|set(a.driver_map()))-{a.const0,a.const1}
        if source_bits is not None:
            if set(source_bits)-universe or raw_only and set(source_bits)-set(a.pis):raise ValueError('source_bits outside allowed original signals')
            sources=list(source_bits);source_total=len(sources)
        if target_bits is not None:
            if set(target_bits)-universe:raise ValueError('target_bits outside original signals')
            targets=list(target_bits);target_total=len(targets)
        limits.update(source_selection='explicit' if source_bits is not None else 'bounded original pool',target_selection='explicit' if target_bits is not None else 'bounded original pool')
        limits.update(source_total=source_total,target_total=target_total,sources_truncated=len(sources)<source_total,targets_truncated=len(targets)<target_total)
        if not targets:return finish('no target points')
        def sink(c):
            check()
            if len(c.clauses)>limits['cnf_clauses']:raise ValueError('shared-material CNF clause bound')
        base=Cnf();lp=selectors(base,a,sources,targets,source_slots,gate_slots,max_cost,lambda:sink(base));learn=SatSolver(base)
        enc=Tseitin();names,ap,bp=_shared_pi(enc,a,b);vp=selectors(enc.cnf,a,sources,targets,source_slots,gate_slots,max_cost,lambda:sink(enc.cnf))
        actual=encode(enc.cnf,vp,ap,a,sources,targets,lambda:sink(enc.cnf));gold=enc.encode(b,bp);byname={w.name:w for w in b.out_words};diff=[]
        for w in a.out_words:
            for x,y in zip(w.bits,byname[w.name].bits):
                v=enc.cnf.new_var();enc.cnf.gate_xor2(v,actual[x],gold[y]);diff.append(v)
        different=enc.cnf.new_var();enc.cnf.gate_or(different,diff);sink(enc.cnf);verify=SatSolver(enc.cnf);seen=set()
        def trace(inputs,origin):
            check();key=tuple(sorted(inputs.items()))
            if key in seen:raise ValueError('repeated shared-material counterexample; program mismatch')
            seen.add(key);pi={}
            for w in a.in_words:
                for i,n in enumerate(w.bits):v=learn.new_var();learn.set_const(v,bool(inputs[w.name]>>i&1));pi[n]=v
            actual=encode(learn,lp,pi,a,sources,targets,check);expected=_values(b,inputs)
            for w in a.out_words:
                for i,n in enumerate(w.bits):learn.set_const(actual[n],bool(expected[w.name][0]>>i&1))
            witnesses.append({'inputs':inputs,'origin':origin});check()
        seeds=differences(a,b,conflicts=conflicts,max_checks=seed_checks,check=check) if seed_checks else {'witnesses':[],'queries':[],'disabled':True,'proof_admission':False}
        initial=[('zero',{w.name:0 for w in a.in_words}),('one',{w.name:(1<<w.width)-1 for w in a.in_words})]+[('original-difference',q['inputs']) for q in seeds['witnesses']]
        for origin,inputs in initial:
            if tuple(sorted(inputs.items())) not in seen:trace(inputs,origin)
        bound=1
        for step in range(max_iterations):
            check();assumptions=[lp['bounds'][bound]] if lp['bounds'][bound] is not None else []
            ok=learn.solve(assumptions,conflicts=conflicts);row={'query':step+1,'cost_bound':bound,'learner_status':ok};history.append(row);check();best=min((c['cost'] for c in candidates.values()),default=max_cost+1)
            if ok is not True:
                if ok is False:lower=max(lower,bound)
                else:
                    if bound not in unresolved:unresolved.append(bound)
                    # Resume the SAME incremental learner after a bounded
                    # unknown. Learned clauses survive; no query is UNSAT.
                    if candidates or bound==max_cost:continue
                if candidates:
                    if lower>=best-1:return finish('finite sampled lower bound reached')
                    nxt=(lower+best)//2
                    if nxt==bound:return finish('bounded learner unresolved below candidate')
                else:
                    if bound==max_cost:return finish('finite sampled library exhausted' if ok is False else 'bounded learner unknown')
                    nxt=min(max_cost,bound*2)
                bound=max(1,nxt);continue
            mask=[learn.value(v) for v in lp['choices']];program=decode(lp,learn,sources);programmed_cost=sum(bool(learn.value(v)) for v in lp['features']);row.update(program=program,programmed_cost=programmed_cost)
            if program['repairs']:text,composed,cost,repairs,nodes=materialize(a,program)
            else:text,composed,cost,repairs,nodes=None,a,0,[],{}
            if cost!=programmed_cost or cost>bound:raise ValueError('shared-material programmed/material cost mismatch')
            row['artifact_sha256']=hashlib.sha256(text.encode()).hexdigest() if text else None
            verification_assumptions=[v if on else -v for v,on in zip(vp['choices'],mask)]+[different]
            row['verifier_attempts']=[]
            for attempt in range(16):
                check();ok=verify.solve(verification_assumptions,conflicts=limits['verifier_conflicts']);row['verifier_attempts'].append(ok);check()
                if ok is not None:break
            row['counterexample_found']=ok
            if ok is False:
                if not program['repairs']:return finish('unchanged circuit')
                h=row['artifact_sha256'];candidates[h]={'patch_v':text,'cost':cost,'artifact_sha256':h,'program':program,'repairs':repairs,'nodes':nodes,'rewires':len(repairs),'status':'candidate','whole_artifact_proved':False,'program_check':'bounded SAT reports no programmed all-output difference; actual graph/raw-source artifact unproved'}
                if cost<=lower+1:return finish('finite sampled lower bound reached')
                bound=max(1,(lower+cost)//2);continue
            if ok is None:return finish('bounded all-output verifier unknown')
            inputs={w.name:sum(int(verify.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
            if _values(composed,inputs)==_values(b,inputs):raise ValueError('shared-material counterexample fails actual artifact replay')
            row.update(inputs=inputs,resimulation_checked=True);trace(inputs,'actual-patch-counterexample')
        return finish('learner query bound exhausted')
    except (ValueError,KeyError,RecursionError,MemoryError,TimeoutError) as exc:return finish(type(exc).__name__+': '+str(exc))
    finally:
        for solver in (learn,verify):
            if solver is not None:solver.close()
