"""Exact-cost shared multi-level cut-template proposals with all-output CEGIS."""
from __future__ import annotations
import hashlib,math,time
from .cut_dag import Library,truth_template,settings,encode,emit
from .npn_rewire import propose as structural,enumerate_cuts
from .cut_cycles import cycle_clause,original_paths,pair_cycles,conditional_orders
from .constant_repair import _values
from ..poly.adders import _snapshot
from ..sat.engine import Cnf,Tseitin,SatSolver
from ..sat.equiv import _shared_pi,sample_differences


def propose(case,*,budget_s=120.,cut_cap=12,beam=8,depth=16,max_pairs=5000,
            donor_cap=8,max_targets=128,max_cost=64,max_iterations=256,
            max_candidates=4,conflicts=50000,fair_roots=True,new_refs=False,path_clauses=True,_discover=None):
    for name,value,lo,hi in [('cut_cap',cut_cap,2,32),('beam',beam,1,16),('depth',depth,1,32),('max_pairs',max_pairs,1,20000),('donor_cap',donor_cap,0,32),('max_targets',max_targets,1,256),('max_cost',max_cost,1,128),('max_iterations',max_iterations,1,512),('max_candidates',max_candidates,1,8),('conflicts',conflicts,1,1000000)]:
        if type(value) is not int or not lo<=value<=hi:raise ValueError(name+' outside bounded range')
    if any(type(v) is not bool for v in (fair_roots,new_refs,path_clauses)):raise ValueError('library switches must be Boolean')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .01<=budget_s<=1800:raise ValueError('finite positive cut-library budget required')
    start=time.monotonic();deadline=start+budget_s;lib=Library();pool={};priorities={};options=[];targets=[];omitted=0;discovery={};history=[];witnesses=[];candidates={};cost_bound=1;lower=0;unresolved=[];queries=invalid=0;learn=verify=None;preconstraints={};correlations={};pairs=set();derived_count=0;cycle_counts={}
    limits={'library_options':8192,'library_targets':512,'options_per_target':128,'old_options_per_target':64,'new_options_per_target':64,'new_refs':new_refs,'path_clauses':path_clauses,'dag_nodes':32768,'max_targets':max_targets,'max_cost':max_cost,'max_iterations':max_iterations,'max_candidates':max_candidates,'conflicts_per_learner_query':conflicts,'conflicts_per_verifier_query':min(2000000,conflicts*4),'cnf_clauses':2000000,'cycle_queries_per_cost_bound':32}
    def check():
        if time.monotonic()>=deadline:raise TimeoutError('cut-library deadline')
        for solver in (learn,verify):
            if solver is not None and len(solver.cnf.clauses)>limits['cnf_clauses']:raise ValueError('cut-library CNF clause bound')
    def finish(reason=None):
        ranked=sorted(candidates.values(),key=lambda c:(c['cost'],c['artifact_sha256']))[:max_candidates]
        needed=sorted({n for o in options for n in o['nodes']})
        return {'status':'candidate' if ranked else 'unknown','candidates':ranked,'reason':reason,'seconds':time.monotonic()-start,
                'method':'shared multilevel <=4-leaf cut-template library plus bounded all-output CEGIS',
                'statistics':{'option_count':len(options),'target_pool':len(targets),'omitted_options':omitted,'material_nodes':len(needed),'allocated_dag_nodes':len(lib.nodes),'learner_queries':queries,'invalid_selected_graphs':invalid,'proved_sampled_lower_bound':lower,'unresolved_cost_bounds':unresolved,'last_cost_bound':cost_bound,'cycle_preconstraints':preconstraints,'new_derived_functions':derived_count,'correspondence_pairs':len(pairs),'discovery':{k:discovery.get(k) for k in ['status','reason','seconds','statistics']}},
                'limits':limits,'library_priorities':[priorities.get((o['target'],tuple(o['root'])),0) for o in options],'library':options,'nodes':{str(n):lib.nodes[n] for n in needed},'history':history,'witnesses':witnesses,'proof_admission':False,
                'scope':'Finite original-G1/R2 cut library only. Functions read retained old drivers with repaired fanins; common material DAG nodes, imports and constants have exact emitted cost. New/actual references follow a selected patch output or the original signal when unselected; old-driver reads stay distinct. Programmed UNSAT is not actual graph/raw-source artifact admission, global optimality or full paper reproduction. Explicitly stage and combine each selected artifact.',
                'budget_scope':'Native conflict budgets and cooperative checks, with application-owned hard wall deadline. Interrupted/unknown queries never establish UNSAT.'}
    try:
        a,b=_snapshot(case.g1),_snapshot(case.r2)
        if max(len(a.gates),len(b.gates))>20000 or max(len(a.pis),len(b.pis))>4096 or max(a.n_nets,b.n_nets)>100000:raise ValueError('cut-library graph bound')
        for field in ['in_words','out_words']:
            if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('cut-library public interface mismatch')
        known=set(a.pis)|set(a.driver_map())
        def rank(option):
            base=lib.cost([option]);key=option['target'],tuple(option['root'])
            return (base,len(option['nodes']),repr(option['root'])) if _discover is None else (base,priorities.get(key,0),len(option['nodes']),repr(option['root']))
        def offer(target,root,priority=0):
            nonlocal omitted
            if type(priority) is not int or not 0<=priority<=1000000:raise ValueError('invalid internal library priority')
            key=target,root;priorities[key]=min(priorities.get(key,priority),priority)
            if target not in known or root in (('old',target),('new',target)):return
            option=lib.describe(target,root)
            if set(option['inputs'])-known or len(option['inputs'])>4:return
            if sum(weight for _,weight in lib.cost_keys(option))>max_cost:omitted+=1;return
            if target not in pool:
                if len(pool)>=limits['library_targets']:omitted+=1;return
                pool[target]={}
            choices=pool[target]
            if root in choices:return
            choices[root]=option
            group=[r for r,o in choices.items() if bool(o.get('new_inputs'))==bool(option.get('new_inputs'))]
            if len(group)>64:
                worst=max(group,key=lambda r:rank(choices[r]));del choices[worst];omitted+=1
        if _discover is None:
            bc,_=enumerate_cuts(b,cut_cap,check=check);discovery_anchors={};known=set(a.pis)|set(a.driver_map());copied={}
            def physical(n,inv=False):
                ref=('const',int(n==a.const1)) if n in (a.const0,a.const1) else ('old',n)
                return lib.invert(ref) if inv else ref
            def collect(x,y,inv,plans,anchors):
                nonlocal omitted
                check()
                if not discovery_anchors:discovery_anchors.update(anchors)
                if x in known:
                    pair=x,y,bool(inv);pairs.add(pair)
                    counts=correlations.setdefault(y,{});counts[x,bool(inv)]=counts.get((x,bool(inv)),0)+1
                for p in plans:
                    if p is None:continue
                    if p[0]=='old':offer(x,physical(p[1],bool(p[2])))
                    elif p[0]=='const':offer(x,('const',p[1]))
                key=y,bool(inv)
                if key not in copied:
                    found=[]
                    for cut in bc[y]:
                        check()
                        if any(n not in anchors for n in cut.leaves):continue
                        try:
                            mapped={n:physical(*anchors[n]) for n in cut.leaves}
                            root=lib.instantiate(truth_template(cut.table,len(cut.leaves)),[mapped[n] for n in cut.leaves]);found.append(lib.invert(root) if inv else root)
                            try:root=lib.closed_copy(b,y,mapped)
                            except ValueError:continue
                            found.append(lib.invert(root) if inv else root)
                        except ValueError:omitted+=1
                    copied[key]=list(dict.fromkeys(found))
                for root in copied[key]:offer(x,root)
            discovery=structural(case,budget_s=min(60.,max(.001,(deadline-time.monotonic())*.4)),cut_cap=cut_cap,beam=beam,depth=depth,max_candidates=1,max_pairs=max_pairs,donor_cap=donor_cap,_collect=collect,_fair_roots=fair_roots)
            if new_refs:
                derived={}
                def new_functions(y,inv):
                    nonlocal omitted,derived_count
                    key=y,inv
                    if key in derived:return derived[key]
                    found=[]
                    for cut in bc[y]:
                        check();choices=[]
                        for leaf in cut.leaves:
                            options_for_leaf=[]
                            if leaf in discovery_anchors:options_for_leaf.append(physical(*discovery_anchors[leaf]))
                            ranked=sorted(correlations.get(leaf,{}),key=lambda p:((p[0] in a.pis)!=(leaf in b.pis),-correlations[leaf][p],p))[:4]
                            options_for_leaf += [lib.invert(('new',n)) if phase else ('new',n) for n,phase in ranked]
                            choices.append(list(dict.fromkeys(options_for_leaf)))
                        if any(not c for c in choices):continue
                        variants=[]
                        if choices:
                            baseline=[c[0] for c in choices];variants.append(baseline)
                            for offset in range(1,5):variants.append([c[min(offset,len(c)-1)] for c in choices])
                            for i,c in enumerate(choices):
                                for value in c[1:]:q=list(baseline);q[i]=value;variants.append(q)
                        else:variants=[[]]
                        for values in dict.fromkeys(tuple(v) for v in variants):
                            if not any(lib.describe(0,v)['new_inputs'] for v in values):continue
                            try:
                                root=lib.instantiate(truth_template(cut.table,len(cut.leaves)),values);found.append(lib.invert(root) if inv else root)
                                try:root=lib.closed_copy(b,y,dict(zip(cut.leaves,values)))
                                except ValueError:continue
                                found.append(lib.invert(root) if inv else root)
                            except ValueError:omitted+=1
                    derived[key]=list(dict.fromkeys(found));derived_count+=len(derived[key]);return derived[key]
                # Build each revised function once, then offer it at all structural
                # correspondences. These are hypotheses, not trusted equivalences.
                for x,y,inv in sorted(pairs):
                    check()
                    for root in new_functions(y,inv):offer(x,root)
        else:
            if not callable(_discover):raise ValueError('internal discovery callback required')
            discovery=_discover(a,b,lib,offer,check)
        targets=sorted(t for t,choices in pool.items() if choices);ordered={t:sorted(pool[t].values(),key=rank) for t in targets}
        for offset in range(limits['options_per_target']):
            for target in targets:
                if offset<len(ordered[target]):
                    if len(options)<limits['library_options']:options.append(ordered[target][offset])
                    else:omitted+=1
        if not options:return finish('no usable cut-template library options')
        targets=sorted({o['target'] for o in options});check()
        def check_sink(sink):
            check()
            if len(sink.clauses)>limits['cnf_clauses']:raise ValueError('cut-library CNF clause bound')
        base=Cnf();lc,ls,bounds=settings(base,targets,options,lib,max_targets,max_cost,check=lambda:check_sink(base))
        if path_clauses:
            preconstraints['original_paths']=original_paths(base,a,targets,options,lc,ls,check=lambda:check_sink(base))
            preconstraints['new_pair_cycles']=pair_cycles(base,options,lc,check=lambda:check_sink(base))
            preconstraints['conditional_orders']=conditional_orders(base,a,targets,options,lc,ls,check=lambda:check_sink(base))
        check_sink(base);learn=SatSolver(base)
        enc=Tseitin();names,ap,bp=_shared_pi(enc,a,b);vc,vs,_=settings(enc.cnf,targets,options,lib,check=lambda:check_sink(enc.cnf))
        actual=encode(enc.cnf,a,targets,options,lib,vc,vs,ap,check=lambda:check_sink(enc.cnf));gold=enc.encode(b,bp);by_name={w.name:w for w in b.out_words};diff=[]
        for w in a.out_words:
            for x,y in zip(w.bits,by_name[w.name].bits):
                d=enc.cnf.new_var();enc.cnf.gate_xor2(d,actual[x],gold[y]);diff.append(d)
        different=enc.cnf.new_var();enc.cnf.gate_or(different,diff);verify=SatSolver(enc.cnf);check();seen=set()
        def trace(inputs,origin):
            key=tuple(sorted(inputs.items()))
            if key in seen:raise ValueError('repeated cut-library counterexample; program mismatch')
            seen.add(key);pi={}
            for w in a.in_words:
                for i,n in enumerate(w.bits):v=learn.new_var();learn.set_const(v,bool(inputs[w.name]>>i&1));pi[n]=v
            out=encode(learn,a,targets,options,lib,lc,ls,pi,check=check);expected=_values(b,inputs)
            for w in a.out_words:
                for i,n in enumerate(w.bits):learn.set_const(out[n],bool(expected[w.name][0]>>i&1))
            witnesses.append({'inputs':inputs,'origin':origin});check()
        seeds=[('zero',{w.name:0 for w in a.in_words}),('one',{w.name:(1<<w.width)-1 for w in a.in_words})]
        if a.in_words:
            original_samples=discovery['difference_seeds'] if _discover is not None and 'difference_seeds' in discovery else sample_differences(a,b,max_witnesses=8,max_checks=32)
            seeds += [('original-difference',r['inputs']) for r in original_samples['witnesses']]
        for origin,inputs in seeds:
            if tuple(sorted(inputs.items())) not in seen:trace(inputs,origin)
        for step in range(max_iterations):
            check();bound=bounds[cost_bound];ok=learn.solve([bound] if bound is not None else [],conflicts=conflicts);queries+=1
            row={'query':queries,'cost_bound':cost_bound,'sampled_assignment':ok};history.append(row)
            best=min((c['cost'] for c in candidates.values()),default=max_cost+1)
            if ok is not True:
                if ok is False:lower=max(lower,cost_bound)
                else:unresolved.append(cost_bound)
                if candidates:
                    if lower>=best-1:return finish('finite library sampled lower bound reached')
                    next_bound=(lower+best)//2
                    if next_bound==cost_bound:return finish('bounded learner unresolved during refinement')
                else:
                    if cost_bound==max_cost:return finish('learner unknown at maximum bound' if ok is None else 'no sampled assignment within finite library bounds')
                    next_bound=min(max_cost,cost_bound*2)
                cost_bound=max(1,next_bound);continue
            mask=[learn.value(v) for v in lc];chosen=[o for o,on in zip(options,mask) if on];row['repairs']=chosen
            clause,cycle=cycle_clause(a,chosen,[v for v,on in zip(lc,mask) if on],ls)
            if clause is not None:
                row.update(invalid='selected combinational cycle',cycle=cycle);learn.add_clause(clause);invalid+=1
                cycle_counts[cost_bound]=cycle_counts.get(cost_bound,0)+1
                if cycle_counts[cost_bound]>=limits['cycle_queries_per_cost_bound']:
                    unresolved.append(cost_bound);row['cost_bound_incomplete_due_to_cycles']=True
                    if candidates:return finish('cycle exploration incomplete below programmed incumbent')
                    if cost_bound==max_cost:return finish('cycle exploration incomplete at maximum cost bound')
                    cost_bound=min(max_cost,cost_bound*2)
                continue
            try:
                if chosen:text,composed,cost=emit(a,chosen,lib)
                else:text=None;composed=a;cost=0
                if len(chosen)>max_targets or cost>cost_bound:raise RuntimeError('cut-library target/cost encoding mismatch')
            except ValueError as exc:
                row['invalid']=str(exc);learn.add_clause([-v if on else v for v,on in zip(lc,mask)]);invalid+=1;continue
            ok=verify.solve([v if on else -v for v,on in zip(vc,mask)]+[different],conflicts=limits['conflicts_per_verifier_query']);row['counterexample_found']=ok
            if ok is False:
                if not chosen:return finish('unchanged circuit; no patch proposed')
                key=hashlib.sha256(text.encode()).hexdigest();candidates[key]={'patch_v':text,'cost':cost,'artifact_sha256':key,'rewires':len(chosen),'repairs':chosen,'status':'candidate','whole_artifact_proved':False,'program_check':'bounded SAT reports no difference on programmed all-output miter; actual graph/raw-source artifact unproved'}
                if cost<=lower+1:return finish('finite library sampled lower bound reached')
                cost_bound=max(1,(lower+cost)//2);continue
            if ok is None:return finish('bounded all-output verifier unknown')
            inputs={w.name:sum(int(verify.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
            if _values(composed,inputs)==_values(b,inputs):raise ValueError('cut-library counterexample fails actual emitted-patch replay')
            row.update(inputs=inputs,resimulation_checked=True);trace(inputs,'actual-patch-counterexample')
        return finish('cut-library query bound exhausted')
    except (ValueError,KeyError,RecursionError,MemoryError,TimeoutError) as exc:return finish(type(exc).__name__+': '+str(exc))
    finally:
        for solver in (learn,verify):
            if solver is not None:solver.close()
