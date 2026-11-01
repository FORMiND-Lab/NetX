"""Sampled observability care -> internal unary repair library -> all-PO CEGIS.

Finite care matches propose library members, never certify signal semantics.
No incumbent, case name, or original/modified source-name correspondence is used.
"""
import math,time
import numpy as np
from .word_rewire import patterns
from .npn_rewire import _probe_all
from .cut_joint import propose as joint
from ..circuit.sim import simulate,pack_word_values
from ..domain.identity import digest
from .care_seeds import differences


def discover(a,b,lib,offer,check,*,target_cap=512,support_cap=512,patterns_count=256,seed_conflicts=50000,pair_mode='partial',pair_deadline=None,seed_checks=32,unary_fallback=True):
    if len(a.pos)>128:raise ValueError('care public-output bit bound')
    assignments,initial_sample=patterns(a.in_words,patterns_count)
    seeds=differences(a,b,conflicts=seed_conflicts,max_checks=seed_checks,check=check) if seed_checks else {'status':'observed','witnesses':[],'queries':[],'disabled':True,'proof_admission':False,'scope':'Explicit seed-disabled control; no equivalence admission.'}
    seen={tuple(sorted(p.items())) for p in assignments};added=[]
    for witness in seeds['witnesses']:
        key=tuple(sorted(witness['inputs'].items()))
        if key not in seen:seen.add(key);assignments.append(witness['inputs']);added.append(witness['inputs'])
    sample={'patterns':len(assignments),'initial_sampling':initial_sample,'seed_assignments':added,'assignments_sha256':digest(assignments),'scope':'Deterministic directed/random assignments plus replayed bounded original-difference witnesses; not equivalence coverage.'}
    lanes=(len(assignments)+63)//64;mask=(1<<len(assignments))-1
    raw={};gold_pi={}
    for w in a.in_words:raw.update(pack_word_values(w,[v[w.name] for v in assignments],lanes))
    for w in b.in_words:gold_pi.update(pack_word_values(w,[v[w.name] for v in assignments],lanes))
    sig=lambda v:sum(int(x)<<(64*i) for i,x in enumerate(v))&mask
    graph=_probe_all(a);base=simulate(graph,raw,lanes);old={n:sig(v) for n,v in base.items()};gold=simulate(b,gold_pi,lanes)
    other={w.name:w for w in b.out_words}
    outputs=[(n,sig(gold[y]),w.name) for w in a.out_words for n,y in zip(w.bits,other[w.name].bits)]
    wrong=[i for i,(n,v,_) in enumerate(outputs) if old[n]!=v]
    order=[g.out for g in reversed(a.fanin_cone(list(a.driver_map()))[1])]
    known=list(dict.fromkeys(list(a.pos)+list(a.pis)+order))
    targets=[n for n in known if n not in (a.const0,a.const1)][:target_cap]
    fanout={}
    for g in a.gates:
        for n in g.ins:fanout.setdefault(n,set()).add(g.out)
    zero=np.zeros(lanes,dtype=np.uint64);one=zero^np.uint64(0xffffffffffffffff)
    rows=[];trace=[];proposed=set();source_total=len(known);descendants={};descendant_entries=0
    for t in targets:
        check();desc=set();todo=list(fanout.get(t,()))
        while todo:
            n=todo.pop()
            if n in desc:continue
            desc.add(n);descendant_entries+=1
            if descendant_entries>2000000:raise ValueError('care descendant storage bound')
            todo.extend(fanout.get(n,()))
        descendants[t]=desc
        affected=[i for i,(n,_,_) in enumerate(outputs) if n==t or n in desc]
        if not set(affected)&set(wrong):continue
        first=[];driver=a.driver_map().get(t)
        if driver:first=list(driver.ins)
        sources=list(dict.fromkeys(first+known))
        sources=[n for n in sources if n not in desc and n not in (a.const0,a.const1)][:support_cap]
        values=[]
        for forced in (zero,one):
            values.append(simulate(graph,{**raw,t:forced},lanes) if t in raw else simulate(graph,raw,lanes,forced={t:forced}))
        failures=[[sig(v[n])^goal for n,goal,_ in outputs] for v in values]
        scopes=[('all',list(range(len(outputs))))]
        for word in dict.fromkeys(outputs[i][2] for i in affected if i in wrong):
            scopes.append(('word:'+word,[i for i,(_,_,name) in enumerate(outputs) if name==word]))
        scopes += [('bit:'+str(i),[i]) for i in affected if i in wrong]
        seen=set();offered=0
        for label,indices in scopes:
            check();f0=f1=0
            for i in indices:f0|=failures[0][i];f1|=failures[1][i]
            if f0&f1:continue
            care=f0|f1;must_one=f0
            if not care or (care,must_one) in seen:continue
            seen.add((care,must_one));descs=[]
            for bit in (0,1):
                if ((mask if bit else 0)&care)==must_one:descs.append(('const',bit))
            for n in sources:
                for inv in (False,True):
                    if n==t and not inv:continue
                    value=old[n]^(mask if inv else 0)
                    if value&care==must_one:descs.append(('old',n,inv))
            # Per-scope truncation is explicit. Single-source formulas have
            # equal import cost, so prefer immediate original fanins then
            # stable public/reverse-topological source order.
            for desc in descs[:16]:
                root=desc if desc[0]=='const' else lib.invert(('old',desc[1])) if desc[2] else ('old',desc[1])
                key=t,root
                if key in proposed:continue
                proposed.add(key);offer(t,root);offered+=1
                trace.append({'target':t,'root':root,'scope':label,'output_positions':indices,'care_mask_hex':hex(care),'required_one_hex':hex(must_one),'patterns_sha256':sample['assignments_sha256']})
        rows.append({'target':t,'affected_output_positions':affected,'source_count':len(sources),'care_scopes':len(seen),'offered':offered})
    fallback=[]
    if unary_fallback:
        # Care experiments rank hypotheses; they must not exclude a correction
        # that only works after several other sites are repaired as well.
        counts={}
        bad_cone=a.fanin_cone([outputs[i][0] for i in wrong])[1] if wrong else []
        for g in bad_cone:
            for n in g.ins:counts[n]=counts.get(n,0)+1
        position={n:i for i,n in enumerate(known)}
        common=sorted((n for n in known if n not in (a.const0,a.const1)),key=lambda n:(-counts.get(n,0),position[n]))[:16]
        for t in targets:
            check();g=a.driver_map().get(t);first=list(g.ins) if g else []
            second=[n for x in first for n in (a.driver_map()[x].ins if x in a.driver_map() else [])]
            ranked=[(n,10+i) for i,n in enumerate(common)]+[(n,40+i) for i,n in enumerate(first)]+[(n,50+i) for i,n in enumerate(second)]+[(t,60)]+[(n,80+i) for i,n in enumerate(a.pis)]
            seen_fallback=set()
            for n,priority in ranked:
                if n in seen_fallback or n in descendants[t] or n in (a.const0,a.const1):continue
                if len(seen_fallback)>=min(support_cap,64):break
                seen_fallback.add(n)
                for inv in (False,True):
                    if n==t and not inv:continue
                    root=lib.invert(('old',n)) if inv else ('old',n)
                    actual_priority=priority+1000 if inv and n!=t else priority
                    offer(t,root,priority=actual_priority);fallback.append({'target':t,'root':root,'priority':actual_priority})
            for bit in (0,1):offer(t,('const',bit),priority=70+bit);fallback.append({'target':t,'root':('const',bit),'priority':70+bit})
    from .care_pairs import discover as paired
    pair_info=paired(a,graph,raw,outputs,lib,offer,check,mask=mask,lanes=lanes,targets=targets,descendants=descendants,old=old,source_cap=support_cap,mode=pair_mode,deadline=pair_deadline)
    return {'paired_cuts':pair_info,'status':'candidate' if proposed or pair_info['offered_options'] else 'unknown','method':'sampled internal observability care, constant/copy/complement proposals',
            'unary_fallback':fallback,'sampling':sample,'difference_seeds':seeds,'trace':trace,'targets':rows,'statistics':{'target_total':len(known),'targets_considered':len(targets),'targets_truncated':len(known)>len(targets),'source_total':source_total,'offered':len(proposed)},
            'proof_admission':False,'scope':'Original G1/R2 finite sampled per-output care only. Partial-output matches do not certify a whole repair. Strict original descendants excluded as old sources; target old driver is a distinct allowed import. Joint actual application/cycle checks and all-output CEGIS follow; independent graph/raw proof is required.'}


def propose(case,*,budget_s=120.,target_cap=512,support_cap=512,patterns_count=256,
            max_targets=16,max_cost=16,max_iterations=256,max_candidates=4,conflicts=50000,seed_checks=32,pair_mode='partial',unary_fallback=True):
    for name,value,lo,hi in [('target_cap',target_cap,1,1024),('support_cap',support_cap,1,1024),('patterns_count',patterns_count,128,1024)]:
        if type(value) is not int or not lo<=value<=hi:raise ValueError(name+' outside bounded range')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .01<=budget_s<=1800:raise ValueError('finite positive care budget required')
    if type(unary_fallback) is not bool:raise ValueError('unary_fallback must be Boolean')
    if type(seed_checks) is not int or not 0<=seed_checks<=32:raise ValueError('seed_checks outside bounded range')
    if pair_mode not in ('all','partial'):raise ValueError('pair_mode must be all or partial')
    pair_deadline=time.monotonic()+budget_s*.35
    discovery={}
    def build(a,b,lib,offer,check):
        discovery.update(discover(a,b,lib,offer,check,target_cap=target_cap,support_cap=support_cap,patterns_count=patterns_count,seed_conflicts=conflicts,seed_checks=seed_checks,pair_mode=pair_mode,pair_deadline=pair_deadline,unary_fallback=unary_fallback));return discovery
    result=joint(case,budget_s=budget_s,max_targets=max_targets,max_cost=max_cost,max_iterations=max_iterations,max_candidates=max_candidates,conflicts=conflicts,new_refs=False,_discover=build)
    result.update(method='sampled internal observability-care unary library plus bounded all-output CEGIS',care_discovery=discovery)
    result['limits'].update(care_target_cap=target_cap,care_support_cap=support_cap,care_patterns=patterns_count,care_formulas_per_scope=16,care_seed_checks=seed_checks,pair_mode=pair_mode,pair_budget_fraction=.35,unary_fallback=unary_fallback,care_fallback_sources=min(support_cap,64),care_common_sources=16)
    return result
