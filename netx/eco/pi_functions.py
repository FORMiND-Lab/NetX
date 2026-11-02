"""Paired PI rectification from sampled <=3-leaf Boolean functions.

Old PI references remain independent raw inputs. Gate donors must be stable
under both cuts. Every candidate is physically applied and all POs resimulated;
parsed qualification is separate from complete raw-source artifact admission.
"""
import hashlib,math,time
from bisect import bisect_right
from functools import lru_cache
from itertools import combinations
import numpy as np
from .care_seeds import differences
from .partial_truth import infer
from .cut_dag import Library,emit
from .word_rewire import patterns
from .word_graph_probe import probe as graph_probe
from .npn_rewire import _probe_all
from .constant_repair import _values
from ..poly.adders import _snapshot
from ..circuit.sim import simulate,pack_word_values
from ..domain.identity import digest


@lru_cache(maxsize=1024)
def _shape_rank(k,table):
    from .cut_dag import truth_template
    library=Library();root=library.instantiate(truth_template(table,k),[('old',n) for n in range(k)]);option=library.describe(-1,root)
    return library.cost([option]),len(option['nodes'])


def _function_rank(function,target):
    variables=function['variables'];table=function['table']
    if variables==(target,) and table==2:return 0,0,variables,table
    cost,nodes=_shape_rank(len(variables),table)
    return cost,nodes,variables,table


def functions(target,selectors,donors,values,care,one,mask,maximum,completion_cap,check,max_leaves=3):
    found={};ordered=[];rankings=[];examined=set();truncated=0;triples=0;dropped=False;offered=0
    def offer(variables):
        nonlocal triples,truncated,dropped,offered
        key=tuple(sorted(set(variables)))
        if key in examined:return
        examined.add(key);triples+=1
        options,cut=infer(key,values,care,one,mask,completion_cap);truncated+=int(cut)
        for option in options:
            offered+=1;k=option['variables'],option['table']
            if k in found:continue
            rank=_function_rank(option,target)
            if len(ordered)>=maximum and rank>=rankings[-1]:dropped=True;continue
            position=bisect_right(rankings,rank);rankings.insert(position,rank);ordered.insert(position,option);found[k]=option
            if len(ordered)>maximum:
                worst=ordered.pop();rankings.pop();del found[worst['variables'],worst['table']];dropped=True
    offer(())
    for n in dict.fromkeys([target]+list(donors)+list(selectors)):check();offer((n,))
    if max_leaves>=2:
        for selector in selectors:
            for donor in donors:
                check();variables=tuple(sorted({target,selector,donor}))
                for size in range(2,min(max_leaves,len(variables))+1):
                    for subset in combinations(variables,size):offer(subset)
    return ordered,{'variable_sets':triples,'offered_function_instances':offered,'retained_functions':len(ordered),'functions_truncated':dropped,'completion_sets_truncated':truncated}


class _DiscoveryBudget(Exception):pass


def propose(case,*,budget_s=120.,pi_cap=64,pair_cap=512,source_cap=256,
            selector_cap=16,function_cap=128,completion_cap=16,max_candidates=8,
            patterns_count=256,max_refinements=4,conflicts=50000,max_leaves=3):
    for name,value,lo,hi in [('max_leaves',max_leaves,1,3),('pi_cap',pi_cap,2,128),('pair_cap',pair_cap,1,4096),('source_cap',source_cap,8,512),('selector_cap',selector_cap,1,32),('function_cap',function_cap,8,512),('completion_cap',completion_cap,1,256),('max_candidates',max_candidates,1,16),('patterns_count',patterns_count,128,4096),('max_refinements',max_refinements,0,16),('conflicts',conflicts,1,1000000)]:
        if type(value) is not int or not lo<=value<=hi:raise ValueError(name+' outside bounded range')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .01<=budget_s<=1800:raise ValueError('finite positive PI-function budget required')
    start=time.monotonic();deadline=start+budget_s;candidates={};observations=[];checks=[];witnesses=[];rounds=[];reason=None;seeds=None;sample=None;phase_limits=[]
    def check():
        if time.monotonic()>=deadline:raise TimeoutError('paired PI-function deadline')
    def unpack_library(candidate):
        lib=Library();lib.nodes=[None]*(max(map(int,candidate['nodes']),default=-1)+1)
        for n,(kind,args) in candidate['nodes'].items():lib.nodes[int(n)]=(kind,tuple(tuple(v) for v in args))
        return lib
    try:
        a,b=_snapshot(case.g1),_snapshot(case.r2)
        if max(len(a.gates),len(b.gates))>20000 or max(len(a.pis),len(b.pis))>4096 or max(a.n_nets,b.n_nets)>100000 or len(a.pos)>128:raise ValueError('paired PI graph bound')
        for field in ('in_words','out_words'):
            if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('paired PI interface mismatch')
        assignments,initial=patterns(a.in_words,patterns_count);seeds=differences(a,b,conflicts=conflicts,check=check);seen={tuple(sorted(v.items())) for v in assignments};seed_assignments=[]
        for item in seeds['witnesses']:
            key=tuple(sorted(item['inputs'].items()))
            if key not in seen:seen.add(key);assignments.append(item['inputs']);seed_assignments.append(item['inputs'])
        sample={'initial':initial,'seed_assignments':seed_assignments}
        words=sorted(a.in_words,key=lambda w:(w.width>4,w.width));pis=[n for w in words for n in w.bits][:pi_cap]
        selector_pool=[n for w in words if w.width<=4 for n in w.bits]
        if not selector_pool:selector_pool=list(pis)
        selector_pool=selector_pool[:selector_cap];pairs=list(combinations(pis,2))[:pair_cap];graph=_probe_all(a);by_name={w.name:w for w in b.out_words}
        fanout={}
        for gate in a.gates:
            for n in gate.ins:fanout.setdefault(n,set()).add(gate.out)
        descendants={};stored=0
        for target in pis:
            check();todo=list(fanout.get(target,()));desc=set()
            while todo:
                n=todo.pop()
                if n in desc:continue
                desc.add(n);stored+=1
                if stored>2000000:raise ValueError('paired PI descendant bound')
                todo.extend(fanout.get(n,()))
            descendants[target]=desc
        for round_index in range(max_refinements+1):
            check();lanes=(len(assignments)+63)//64;mask=(1<<len(assignments))-1;raw={};gold_pi={}
            for w in a.in_words:raw.update(pack_word_values(w,[v[w.name] for v in assignments],lanes))
            for w in b.in_words:gold_pi.update(pack_word_values(w,[v[w.name] for v in assignments],lanes))
            sig=lambda v:sum(int(n)<<(64*i) for i,n in enumerate(v))&mask
            original=simulate(graph,raw,lanes);old={n:sig(v) for n,v in original.items()};gold=simulate(b,gold_pi,lanes)
            outputs=[(n,sig(gold[y])) for w in a.out_words for n,y in zip(w.bits,by_name[w.name].bits)]
            rounds.append({'round':round_index,'patterns':len(assignments),'assignments_sha256':digest(assignments)})
            zero=np.zeros(lanes,dtype=np.uint64);one=zero^np.uint64(0xffffffffffffffff)
            known=list(dict.fromkeys(list(a.pis)+list(a.pos)+[g.out for g in reversed(a.fanin_cone(list(a.driver_map()))[1])]))
            discovery_deadline=time.monotonic()+max(.001,(deadline-time.monotonic())*.35)
            def discovery_check():
                check()
                if time.monotonic()>=discovery_deadline:raise _DiscoveryBudget
            try:
                for x,y in pairs:
                    discovery_check();allowed=[]
                    for u,v in [(0,0),(0,1),(1,0),(1,1)]:
                        values=simulate(graph,{**raw,x:one if u else zero,y:one if v else zero},lanes);bad=0
                        for n,wanted in outputs:bad|=sig(values[n])^wanted
                        allowed.append(mask^bad)
                    if (allowed[0]|allowed[1]|allowed[2]|allowed[3])!=mask:continue
                    invalid=descendants[x]|descendants[y];donors=[n for n in known if n not in invalid and n not in (a.const0,a.const1)][:source_cap]
                    f0,f1=allowed[0]|allowed[1],allowed[2]|allowed[3];g0,g1=allowed[0]|allowed[2],allowed[1]|allowed[3]
                    fc,fs=functions(x,selector_pool,donors,old,(mask^f0)|(mask^f1),mask^f0,mask,function_cap,completion_cap,discovery_check,max_leaves)
                    gc,gs=functions(y,selector_pool,donors,old,(mask^g0)|(mask^g1),mask^g0,mask,function_cap,completion_cap,discovery_check,max_leaves)
                    record={'round':round_index,'targets':[x,y],'stable_sources':donors,'selectors':selector_pool,'allowed_configuration_masks_hex':[hex(v) for v in allowed],'function_statistics':[fs,gs],'functions':[[{'variables':f['variables'],'table':f['table']} for f in group] for group in (fc,gc)],'sample_sha256':digest(assignments),'candidate_shas':[]};observations.append(record)
                    library=Library();roots={}
                    def material(f):
                        key=f['variables'],f['table']
                        if key not in roots:roots[key]=library.instantiate(f['expression'],[('old',n) for n in f['variables']])
                        return roots[key]
                    following=[];following_ranks=[];plan_seen=set();cache={}
                    for f in fc:
                        discovery_check();value=f['signature'];nf=value^mask;a0=(nf&allowed[0])|(value&allowed[2]);a1=(nf&allowed[1])|(value&allowed[3])
                        if a0|a1!=mask:continue
                        care=(mask^a0)|(mask^a1);required=mask^a0
                        if (care,required) not in cache:cache[care,required]=[g for g in gc if g['signature']&care==required]
                        for g in cache[care,required]:
                            chosen=[]
                            for target,function in [(x,f),(y,g)]:
                                root=material(function)
                                if root!=('old',target):chosen.append(library.describe(target,root))
                            if not chosen:continue
                            plan_key=tuple((o['target'],tuple(o['root'])) for o in chosen)
                            if plan_key in plan_seen:continue
                            plan_seen.add(plan_key);cost=library.cost(chosen);rank=cost,len(chosen),repr(chosen)
                            if len(following)>=max_candidates*8 and rank>=following_ranks[-1]:continue
                            position=bisect_right(following_ranks,rank);following_ranks.insert(position,rank);following.insert(position,(cost,chosen,[f,g]))
                            if len(following)>max_candidates*8:following.pop();following_ranks.pop()
                    emitted=set()
                    for cost,chosen,functions_chosen in following[:max_candidates*8]:
                        discovery_check()
                        try:text,patched,actual_cost=emit(a,chosen,library)
                        except ValueError:continue
                        if actual_cost!=cost:raise ValueError('paired PI source cost mismatch')
                        key=hashlib.sha256(text.encode()).hexdigest()
                        if key in emitted:continue
                        emitted.add(key);values=simulate(patched,raw,lanes)
                        if any(sig(values[n])!=sig(gold[v]) for w in patched.out_words for n,v in zip(w.bits,by_name[w.name].bits)):raise ValueError('paired PI candidate fails actual all-output sampled replay')
                        needed=sorted({n for option in chosen for n in option['nodes']})
                        candidate={'status':'candidate','whole_artifact_proved':False,'patch_v':text,'artifact_sha256':key,'cost':cost,'rewires':len(chosen),'repairs':chosen,'nodes':{str(n):library.nodes[n] for n in needed},'functions':[{k:v for k,v in f.items() if k!='expression'} for f in functions_chosen],'targets':[x,y],'generation_round':round_index,'sample_sha256':digest(assignments),'sampled_all_outputs_match':True,'checked_counterexamples':len(witnesses)}
                        if key not in candidates or candidates[key].get('parsed_graph_check',{}).get('status')!='proved':candidates[key]=candidate
                        else:candidates[key]['checked_counterexamples']=len(witnesses)
                        record['candidate_shas'].append(key)
                    # Keep a bounded physical portfolio, before native qualification.
                    candidates=dict(sorted(candidates.items(),key=lambda item:(item[1].get('parsed_graph_check',{}).get('status')!='proved',item[1]['cost'],item[0]))[:max_candidates])
            except _DiscoveryBudget:phase_limits.append(round_index)
            candidates=dict(sorted(candidates.items(),key=lambda item:(item[1].get('parsed_graph_check',{}).get('status')!='proved',item[1]['cost'],item[0]))[:max_candidates])
            new=[];known_inputs={tuple(sorted(v.items())) for v in assignments};minimum_found=False
            for key,candidate in sorted(candidates.items(),key=lambda item:(item[1]['cost'],item[0])):
                check()
                if candidate.get('parsed_graph_check',{}).get('status')=='proved':
                    if candidate['cost']==1:minimum_found=True;break
                    continue
                _,patched,_=emit(a,candidate['repairs'],unpack_library(candidate));qualification=graph_probe(patched,b,conflicts);candidate['parsed_graph_check']=qualification
                checks.append({'round':round_index,'candidate':copy_candidate(candidate),**qualification})
                if qualification['status']=='proved' and candidate['cost']==1:minimum_found=True;break
                if qualification['status']=='refuted':
                    witness=qualification['counterexample'];del candidates[key];witness_key=tuple(sorted(witness.items()))
                    if witness_key in known_inputs:raise ValueError('paired PI counterexample duplicates a matched sample')
                    if witness not in new:new.append(witness);witnesses.append(witness)
                    if len(new)>=4:break
            if new:
                assignments+=new
                for other,retained in list(candidates.items()):
                    _,actual,_=emit(a,retained['repairs'],unpack_library(retained))
                    if any(_values(actual,v)!=_values(b,v) for v in new):del candidates[other]
                    else:retained['checked_counterexamples']=len(witnesses)
            if minimum_found:
                candidates={k:c for k,c in candidates.items() if c.get('parsed_graph_check',{}).get('status')=='proved'}
                break
            if not new:break
    except (ValueError,KeyError,RecursionError,MemoryError,TimeoutError) as exc:reason=type(exc).__name__+': '+str(exc)
    ranked=sorted((c for c in candidates.values() if c.get('parsed_graph_check',{}).get('status')=='proved' or c['checked_counterexamples']==len(witnesses)),key=lambda c:(c.get('parsed_graph_check',{}).get('status')!='proved',c['cost'],c['artifact_sha256']))[:max_candidates]
    return {'status':'candidate' if ranked else 'unknown','candidates':ranked,'reason':reason,'seconds':time.monotonic()-start,'method':'paired PI cuts with sampled <=3-leaf Boolean care completions','sampling':sample,'difference_seeds':seeds,'sampling_rounds':rounds,'discovery_phase_limits':phase_limits,'counterexamples':witnesses,'graph_checks':checks,'pair_observations':observations,'proof_admission':False,'limits':{'max_leaves':max_leaves,'pi_cap':pi_cap,'pair_cap':pair_cap,'source_cap':source_cap,'selector_cap':selector_cap,'function_cap':function_cap,'completion_cap':completion_cap,'max_refinements':max_refinements,'conflicts':conflicts,'max_candidates':max_candidates,'material_nodes_per_pair':32768,'discovery_budget_fraction':.35,'new_counterexamples_per_round':4},'scope':'Original G1/R2-only finite PI-pair and three-variable function hypotheses. Raw old PI sources are independent; gate donors exclude descendants of either modified PI. Actual all-output sampled application and bounded parsed graph checks are not raw-source/IR/whole artifact admission. Explicitly stage and run complete graph plus independent raw-source verification. No global optimum, held-out, hardware or SOTA claim.'}


def copy_candidate(candidate):
    return {k:v for k,v in candidate.items() if k!='parsed_graph_check'}
