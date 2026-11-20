"""Original-input-only discovery of globally shared old-source Boolean roots."""
from __future__ import annotations
import hashlib,time
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from .patch_artifact import apply, logical
from .search_limits import validate_limits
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


def _output_cut_masks(circuit, targets, check):
    """Find which selectable cuts can affect each unmodified output cone."""
    masks = {net: 1 << index for index, net in enumerate(targets)}
    for index, gate in enumerate(circuit.topo_gates()):
        if index % 128 == 0:
            check()
        mask = masks.get(gate.out, 0)
        for net in gate.ins:
            mask |= masks.get(net, 0)
        masks[gate.out] = mask
    return {net: masks.get(net, 0) for net in circuit.pos}


def propose(case,*,budget_s=120.,target_cap=512,source_cap=256,source_slots=4,gate_slots=3,
            max_cost=8,max_iterations=256,conflicts=50000,seed_checks=32,raw_only=False,
            source_bits=None,target_bits=None,start_at_cap=False,max_repairs=512,unary_boundaries=False,
            cascade=False):
    validate_limits('propose_shared_material', locals())
    if type(raw_only) is not bool:raise ValueError('raw_only must be Boolean')
    if type(unary_boundaries) is not bool:raise ValueError('unary_boundaries must be Boolean')
    if type(cascade) is not bool:raise ValueError('cascade must be Boolean')
    if unary_boundaries and (source_bits is not None or target_bits is not None):
        raise ValueError('unary_boundaries and explicit source_bits or target_bits are mutually exclusive')
    for name,values,cap in [('source_bits',source_bits,source_cap),('target_bits',target_bits,target_cap)]:
        if values is not None and (not isinstance(values,list) or len(values)>cap or any(type(n) is not int or n<0 for n in values) or len(set(values))!=len(values)):
            raise ValueError(name+' must be unique original IDs within its pool cap')
    if target_bits==[]:raise ValueError('target_bits must be nonempty when explicit')
    started=time.monotonic();deadline=started+budget_s;learn=verify=None;history=[];witnesses=[];candidates={};sources=[];targets=[];seeds={};lower=0;unresolved=[]
    required_masks = set()
    # The feature cost charges each import and binary root once. A binary
    # root also needs two distinct imports, so unavailable slots can be
    # dropped from both SAT encodings without changing the capped library.
    active_sources = min(source_slots, max_cost)
    active_gates = min(gate_slots, max(0, max_cost - 2)) if active_sources >= 2 else 0
    limits={'target_cap':target_cap,'max_repairs':max_repairs,'source_cap':source_cap,'source_slots':source_slots,'gate_slots':gate_slots,'max_cost':max_cost,'max_iterations':max_iterations,'conflicts':conflicts,'verifier_conflicts':min(2000000,conflicts*4),'seed_checks':seed_checks,'raw_only':raw_only,'cnf_clauses':2000000,'source_cycle_clause_count':len(simple_cycles(active_sources)),
            'active_source_slots':active_sources,'active_gate_slots':active_gates,'cascade':cascade}
    def check():
        if time.monotonic()>=deadline:raise TimeoutError('shared-material deadline')
        for solver in (learn,verify):
            if solver is not None and len(solver.cnf.clauses)>limits['cnf_clauses']:raise ValueError('shared-material CNF clause bound')
    def finish(reason):
        return {'status':'candidate' if candidates else 'unknown','candidates':sorted(candidates.values(),key=lambda c:(c['cost'],c['artifact_sha256']))[:4],
            'reason':reason,'seconds':time.monotonic()-started,'history':history,'witnesses':witnesses,'difference_seeds':seeds,'sources':sources,'targets':targets,'limits':limits,'sampled_lower_bound':lower,'unresolved_cost_bounds':unresolved,
            'required_cut_cones':len(required_masks),
            'method':'factored globally shared old-driver imports and two-input material roots with all-output CEGIS','proof_admission':False,
            'scope':'Finite original G1/R2-only <=4-import/3-binary-root library. All outputs constrained. Old drivers receive repaired fanins, raw PI old values stay independent, source dependency cycles through length4 excluded and actual artifacts applied/cycle checked. Programmed no-difference is not graph/raw proof or IR admission. Explicitly stage and prove each exact artifact. No full ECO/global-optimum claim.'}
    try:
        a,b=_snapshot(case.g1),_snapshot(case.r2)
        if max(len(a.gates),len(b.gates))>20000 or max(len(a.pis),len(b.pis))>4096 or max(a.n_nets,b.n_nets)>100000:raise ValueError('shared-material graph bound')
        for field in ['in_words','out_words']:
            if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('shared-material interface mismatch')
        universe=(set(a.pis)|set(a.driver_map()))-{a.const0,a.const1}
        if unary_boundaries:
            boundaries=[g for g in a.topo_gates() if g.kind.lower() in ('not','buf') and len(g.ins)==1]
            targets=list(dict.fromkeys(g.out for g in boundaries if g.out in universe))
            sources=list(a.pis)
            if not raw_only:
                sources.extend(g.ins[0] for g in boundaries)
            sources=list(dict.fromkeys(n for n in sources if n in universe))
            source_total,target_total=len(sources),len(targets)
            sources,targets=sources[:source_cap],targets[:target_cap]
        else:
            sources,targets,source_total,target_total=pools(a,target_cap,source_cap,raw_only)
        if source_bits is not None:
            if set(source_bits)-universe or raw_only and set(source_bits)-set(a.pis):raise ValueError('source_bits outside allowed original signals')
            sources=list(source_bits);source_total=len(sources)
        if target_bits is not None:
            if set(target_bits)-universe:raise ValueError('target_bits outside original signals')
            targets=list(target_bits);target_total=len(targets)
        pool_name='unary boundaries' if unary_boundaries else 'bounded original pool'
        limits.update(source_selection='explicit' if source_bits is not None else pool_name,
                      target_selection='explicit' if target_bits is not None else pool_name)
        limits.update(source_total=source_total,target_total=target_total,sources_truncated=len(sources)<source_total,targets_truncated=len(targets)<target_total)
        if not targets:return finish('no target points')
        def sink(c):
            check()
            if len(c.clauses)>limits['cnf_clauses']:raise ValueError('shared-material CNF clause bound')
        base=Cnf()
        lp=selectors(base,a,sources,targets,active_sources,active_gates,max_cost,lambda:sink(base),
                     max_repairs=max_repairs,cascade=cascade)
        cut_masks = _output_cut_masks(a, targets, check)
        cut_choices = tuple(lp['selected'][net] for net in targets)
        learn=SatSolver(base)
        enc=Tseitin();names,ap,bp=_shared_pi(enc,a,b)
        vp=selectors(enc.cnf,a,sources,targets,active_sources,active_gates,max_cost,lambda:sink(enc.cnf),
                     max_repairs=max_repairs,cascade=cascade)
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
            original = _values(a, inputs)
            for w in a.out_words:
                value = expected[w.name][0]
                changed = original[w.name][0] ^ value
                for i, n in enumerate(w.bits):
                    learn.set_const(actual[n], bool(value >> i & 1))
                    if not (changed >> i & 1):
                        continue
                    mask = cut_masks[n]
                    if mask not in required_masks:
                        # Without a cut in this cone, all of its original
                        # drivers and the differing output stay unchanged.
                        learn.add([selected for bit, selected in enumerate(cut_choices)
                                   if mask >> bit & 1])
                        required_masks.add(mask)
            witnesses.append({'inputs':inputs,'origin':origin});check()
        seeds=differences(a,b,conflicts=conflicts,max_checks=seed_checks,check=check) if seed_checks else {'witnesses':[],'queries':[],'disabled':True,'proof_admission':False}
        initial=[('zero',{w.name:0 for w in a.in_words}),('one',{w.name:(1<<w.width)-1 for w in a.in_words})]+[('original-difference',q['inputs']) for q in seeds['witnesses']]
        for origin,inputs in initial:
            if tuple(sorted(inputs.items())) not in seen:trace(inputs,origin)
        bound=max_cost if start_at_cap or unary_boundaries else 1
        limits['initial_cost_bound']=bound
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
            mask=[learn.value(v) for v in lp['choices']]
            program=decode(lp,learn,sources)
            program['imports'].extend([None] * (source_slots - active_sources))
            program['gates'].extend([None] * (gate_slots - active_gates))
            programmed_cost=sum(bool(learn.value(v)) for v in lp['features'])
            row.update(program=program,programmed_cost=programmed_cost)
            if program['repairs']:text,composed,cost,repairs,nodes=materialize(a,program)
            else:text,composed,cost,repairs,nodes=None,a,0,[],{}
            if cost>programmed_cost or (not cascade and cost!=programmed_cost) or cost>bound:
                raise ValueError('shared-material programmed/material cost mismatch')
            row['emitted_cost'] = cost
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


def propose_from_incumbent(case, text, *, pool_cap, max_cost, max_iterations, budget_s):
    """Propose a cheaper repair in the authenticated incumbent's neighborhood."""
    started = time.monotonic()
    incumbent_cost = eco_patch_cost(text)['cost']
    if not 1 <= max_cost <= min(8, incumbent_cost-1):
        raise ValueError('shared material search needs a strict incumbent-derived cost cap of 1..8')
    g1 = case.g1
    patch = parse_verilog_netlist(text)
    _, mapping = apply(g1, text, return_mapping=True)
    names = {logical(name): bit for bit, name in g1.net_names.items()}
    points = [names[logical(word.name)] for word in patch.out_words]
    if len(points) > pool_cap:
        return {'ok': False, 'status': 'unknown', 'reason': 'incumbent cuts exceed the shared material pool cap'}

    imports = [mapping[word.bits[0]] for word in patch.in_words]
    drivers = g1.driver_map()
    known = (set(g1.pis) | set(drivers)) - {g1.const0, g1.const1}
    imported = [bit for bit in imports if bit in known]
    point_set = set(points)
    fanins = [bit for point in points if point in drivers for bit in drivers[point].ins if bit in known]
    fanouts = [gate.out for gate in g1.gates if point_set.intersection(gate.ins)]
    targets = list(dict.fromkeys(points + fanins + fanouts))[:pool_cap]
    sources = list(dict.fromkeys(imported + points))
    frontier = sources
    for _ in range(2):
        frontier = list(dict.fromkeys(bit for parent in frontier if parent in drivers
                                      for bit in drivers[parent].ins if bit in known))
        sources.extend(frontier)
    sources = list(dict.fromkeys(sources))[:pool_cap]
    remaining = budget_s - (time.monotonic()-started)
    if remaining < 0.01:
        return {'ok': False, 'status': 'unknown', 'reason': 'shared material scope exhausted its budget'}
    proposal = propose(case, budget_s=remaining, target_cap=pool_cap, source_cap=pool_cap,
                       max_cost=max_cost, max_iterations=max_iterations, source_bits=sources,
                       target_bits=targets, start_at_cap=True)
    candidates = []
    for original in proposal['candidates']:
        candidate = {key: value for key, value in original.items() if key != 'patch_v'}
        candidate['patch_verilog'] = original['patch_v']
        candidates.append(candidate)
    proposal.update(ok=bool(candidates), candidates=candidates,
                    incumbent_cost=incumbent_cost, incumbent_imports=imported, incumbent_targets=points)
    return proposal
