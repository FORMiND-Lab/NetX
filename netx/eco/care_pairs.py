"""Finite paired cut interventions with stable old-driver unary sources."""
from itertools import combinations
import time
import numpy as np
from ..circuit.sim import simulate


class _PairBudget(Exception):pass


def discover(a,graph,raw,outputs,lib,offer,check,*,mask,lanes,targets,descendants,old,
             source_cap=512,pair_cap=50000,mode='partial',deadline=None):
    if mode not in ('all','partial'):raise ValueError('pair scope mode must be all or partial')
    wrong={i for i,(n,goal,_) in enumerate(outputs) if old[n]!=goal}
    affected={t:{i for i,(n,_,_) in enumerate(outputs) if n==t or n in descendants[t]} for t in targets}
    positions={n:i for i,n in enumerate(targets)}
    pairs=[(x,y) for x,y in combinations(targets,2) if (wrong<=affected[x]|affected[y] if mode=='all' else bool(wrong&(affected[x]|affected[y])))] if wrong else []
    pairs.sort(key=lambda p:(max(positions[p[0]],positions[p[1]]),min(positions[p[0]],positions[p[1]])))
    sig=lambda v:sum(int(x)<<(64*i) for i,x in enumerate(v))&mask
    zero=np.zeros(lanes,dtype=np.uint64);one=zero^np.uint64(0xffffffffffffffff)
    trace=[];offered=set();feasible=considered=queries=0;phase_exhausted=False
    def tick():
        check()
        if deadline is not None and time.monotonic()>=deadline:raise _PairBudget
    def root(desc):return lib.invert(('old',desc[1])) if desc[0]=='inv' else desc
    try:
        for x,y in pairs[:pair_cap]:
            tick();considered+=1;failures=[]
            for u,v in [(0,0),(0,1),(1,0),(1,1)]:
                pi=dict(raw);forced={}
                for n,bit in [(x,u),(y,v)]:
                    if n in raw:pi[n]=one if bit else zero
                    else:forced[n]=one if bit else zero
                values=simulate(graph,pi,lanes,forced=forced)
                failures.append([sig(values[n])^goal for n,goal,_ in outputs])
            scopes=[('all',list(range(len(outputs))))]
            if mode=='partial':
                active=wrong&(affected[x]|affected[y])
                scopes += [('word:'+word,[i for i,(_,_,name) in enumerate(outputs) if name==word]) for word in dict.fromkeys(outputs[i][2] for i in sorted(active))]
                scopes += [('bit:'+str(i),[i]) for i in sorted(active)]
            invalid=descendants[x]|descendants[y]
            stable=[n for n in old if n not in invalid and n not in (a.const0,a.const1)][:source_cap]
            # Keep four physical alternatives per signature for shared imports.
            groups={0:[('const',0)],mask:[('const',1)]}
            for n in stable:
                for desc,value in [(('old',n),old[n]),(('inv',n),old[n]^mask)]:
                    choices=groups.setdefault(value,[])
                    if len(choices)<4:choices.append(desc)
            sources=list(groups.items());seen_scopes=set()
            for label,indices in scopes:
                tick();allowed=[]
                for values in failures:
                    bad=0
                    for i in indices:bad|=values[i]
                    allowed.append(mask^bad)
                key=tuple(allowed)
                if key in seen_scopes or (allowed[0]|allowed[1]|allowed[2]|allowed[3])!=mask:continue
                seen_scopes.add(key);feasible+=1;accepted=0;emitted=set();cache={}
                for f,lefts in sources:
                    tick();nf=f^mask;a0=(nf&allowed[0])|(f&allowed[2]);a1=(nf&allowed[1])|(f&allowed[3])
                    if a0|a1!=mask:continue
                    care=(mask^a0)|(mask^a1);must1=mask^a0
                    if (care,must1) not in cache:
                        cache[care,must1]=[rights for g,rights in sources if g&care==must1];queries+=len(sources)
                    for rights in cache[care,must1]:
                        for left in lefts:
                            for right in rights:
                                plan=[]
                                for target,desc in [(x,left),(y,right)]:
                                    if desc==('old',target):continue
                                    plan.append(lib.describe(target,root(desc)))
                                if not plan:continue
                                plan_key=tuple((p['target'],tuple(p['root'])) for p in plan)
                                if plan_key in emitted:continue
                                emitted.add(plan_key)
                                for option in plan:
                                    option_key=option['target'],tuple(option['root'])
                                    if option_key not in offered:offer(option['target'],tuple(option['root']));offered.add(option_key)
                                trace.append({'targets':[x,y],'repairs':plan,'output_scope':label,'output_positions':indices,'allowed_configuration_masks_hex':[hex(v) for v in allowed],'scope':'Only these sampled output positions; sources exclude strict original descendants of either cut. All-output CEGIS and independent complete graph/raw proof remain required.'})
                                accepted+=1
                                if accepted>=8 or len(trace)>=4096:break
                            if accepted>=8 or len(trace)>=4096:break
                        if accepted>=8 or len(trace)>=4096:break
                    if accepted>=8 or len(trace)>=4096:break
                if len(trace)>=4096:break
            if len(trace)>=4096:break
    except _PairBudget:phase_exhausted=True
    return {'mode':mode,'pair_cap':pair_cap,'source_cap':source_cap,'target_pool':len(targets),'eligible_pairs':len(pairs),'pairs_considered':considered,'pair_budget_exhausted':phase_exhausted,'trace_plan_limit':4096,'trace_limit_reached':len(trace)>=4096,'pairs_truncated':considered<len(pairs),'feasible_scopes':feasible,'source_signature_queries':queries,'offered_options':len(offered),'plans':trace,'proof_admission':False,'scope':'Finite partial/all-output pair intervention proposals; four physical alternatives per stable signature, eight plans per scope, no whole artifact proof or optimum claim.'}
