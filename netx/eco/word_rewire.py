"""Word-coherent input rewires plus sampled small output correction proposals.

Only original G1/R2 inputs are read. Whole-word hypotheses bound the PI search.
If they produce no candidate, a bounded single-input phase pass can compose
shared output flips and small residual corrections.
Every emitted patch is applied and resimulated over ALL outputs. Sampling is
never equivalence admission; complete graph/raw-source proof remains external.
"""
from __future__ import annotations
from itertools import combinations
import hashlib,random,time
import numpy as np
from .search_limits import validate_limits
from .cut_dag import Library,emit
from .joint_resubstitution import _FAMILY
from .npn_rewire import _probe_all
from ..poly.adders import _snapshot
from ..circuit.sim import simulate,pack_word_values
from ..domain.identity import digest


def patterns(words,count=1024,seed=48071):
    rng=random.Random(seed);rows=[];seen=set();masks=[(1<<w.width)-1 for w in words];directed_limit=max(2,count//2)
    def add(values):
        key=tuple(values)
        if key not in seen and len(rows)<count:seen.add(key);rows.append(key)
    add([0]*len(words));add(masks)
    for background in [0,1]:
        for i,w in enumerate(words):
            v=[m if background else 0 for m in masks];v[i]=0 if background else masks[i];add(v)
    for bit in range(max((w.width for w in words),default=0)):
        for i,w in enumerate(words):
            if bit>=w.width:continue
            for background in [0,1]:
                if len(rows)>=directed_limit:break
                v=[m if background else 0 for m in masks];v[i]=(masks[i]^(1<<bit)) if background else 1<<bit;add(v)
    for i,w in enumerate(words):
        if len(rows)>=directed_limit:break
        pairs={(j,j+1) for j in range(w.width-1)}|{(j,w.width-1-j) for j in range(w.width//2)}
        for _ in range(min(64,w.width*(w.width-1)//2)):
            a,b=sorted(rng.sample(range(w.width),2));pairs.add((a,b))
        for a,b in sorted(pairs):
            if len(rows)>=directed_limit:break
            for background in [0,1]:
                v=[m if background else 0 for m in masks];bits=(1<<a)|(1<<b);v[i]=masks[i]^bits if background else bits;add(v)
    directed=len(rows)
    # Tiny input domains can exhaust all unique values; repetitions are then
    # explicit padding, not an unbounded unique-sample loop.
    while len(rows)<count:
        values=tuple(rng.getrandbits(w.width) for w in words)
        rows.append(values)
    assignments=[dict(zip([w.name for w in words],v)) for v in rows]
    return assignments,{'patterns':len(rows),'directed_patterns':directed,'seed':seed,'assignments_sha256':digest(assignments),'scope':'Deterministic directed+random proposals, not exhaustive-domain or proof coverage.'}


def word_domains(width):
    permutations=[('identity',tuple(range(width)))]
    if width>1:
        permutations.append(('reverse',tuple(reversed(range(width)))))
        if width>2:
            for step in sorted({1,width-1,width//2}):permutations.append(('rotate'+str(step),tuple((i+step)%width for i in range(width))))
        if width%2==0:permutations.append(('adjacent-swap',tuple(i^1 for i in range(width))))
        if width>=16 and width%8==0:permutations.append(('byte-swap',tuple(width-8-(i//8)*8+i%8 for i in range(width))))
    seen=set();out=[]
    for name,perm in permutations:
        for inv in [False,True]:
            if (perm,inv) not in seen:seen.add((perm,inv));out.append((name,perm,inv))
    return out


def profiles(words,maximum=128):
    by_name={w.name:w for w in words};ordered=sorted(words,key=lambda w:(-w.width,w.name));seen=set();out=[];truncated=False
    def offer(label,edits):
        nonlocal truncated
        mapping={}
        for name,(source,perm,inv) in edits.items():
            w=by_name[name];v=by_name[source]
            if w.width!=v.width or sorted(perm)!=list(range(w.width)):raise ValueError('invalid word permutation')
            for i,n in enumerate(w.bits):
                old=v.bits[perm[i]]
                if old!=n or inv:mapping[n]=(old,bool(inv))
        key=tuple(sorted(mapping.items()))
        if key in seen:return True
        seen.add(key)
        if len(out)>=maximum:truncated=True;return False
        out.append({'label':label,'mapping':mapping,'words':{n:{'source':v[0],'permutation':list(v[1]),'complement':v[2]} for n,v in edits.items()}});return True
    offer('identity',{})
    for reverse,inv in [(True,False),(False,True),(True,True)]:
        edits={w.name:(w.name,tuple(reversed(range(w.width))) if reverse else tuple(range(w.width)),inv) for w in ordered if w.width<=256}
        if not offer('all-word-'+('reverse' if reverse else 'identity')+('-complement' if inv else ''),edits):return out,True
    domains={w.name:word_domains(w.width) for w in ordered if w.width<=256}
    for offset in range(max((len(v) for v in domains.values()),default=0)):
        for w in ordered:
            ds=domains.get(w.name,[])
            if offset>=len(ds):continue
            name,perm,inv=ds[offset]
            if not offer('single-word-'+name+('-complement' if inv else ''),{w.name:(w.name,perm,inv)}):return out,True
    for x,y in combinations(ordered,2):
        if x.width!=y.width or x.width>256:continue
        for reverse,inv in [(False,False),(True,False),(False,True),(True,True)]:
            perm=tuple(reversed(range(x.width))) if reverse else tuple(range(x.width))
            if not offer('swap-words'+('-reverse' if reverse else '')+('-complement' if inv else ''),{x.name:(y.name,perm,inv),y.name:(x.name,perm,inv)}):return out,True
    return out,truncated


def _single_input_phases(words, previous, remaining):
    occupied = {tuple(sorted(profile['mapping'].items())) for profile in previous}
    bits = [bit for word in words for bit in word.bits]
    if len(bits) > 64:
        return []
    result = []
    for bit in bits:
        if ((bit, (bit, True)),) not in occupied:
            result.append({'label': 'single-input-phase', 'mapping': {bit: (bit, True)},
                           'words': {}, 'input_bit': bit})
    return result[:remaining]


def _binary_signature_matches(support, values, wanted, mask, check):
    """Enumerate the same sampled matches without trying every signal pair."""
    if not wanted:
        return
    positive = {}
    for index, bit in enumerate(support):
        positive.setdefault(values[bit], []).append(index)
    banks = (positive, {value ^ mask: indices for value, indices in positive.items()})
    for kind, invert_x, invert_y in _FAMILY:
        demorgan = kind in ('or', 'nor')
        left = banks[invert_x ^ demorgan]
        right = banks[invert_y ^ demorgan]
        flip = kind in ('nand', 'or', 'xnor')
        for desired in wanted:
            check()
            required = desired ^ mask if flip else desired
            if kind in ('xor', 'xnor'):
                groups = ((xs, right.get(value ^ required, ())) for value, xs in left.items())
            else:
                # A matching intersection can only use operands containing
                # every set bit of the requested signature.
                eligible_right = [(value, ys) for value, ys in right.items()
                                  if value & required == required]
                groups = ((xs, ys)
                          for value, xs in left.items() if value & required == required
                          for other, ys in eligible_right if value & other == required)
            for xs, ys in groups:
                for i in xs:
                    for j in ys:
                        if i < j:
                            yield desired, ('binary', kind, support[i], support[j], invert_x, invert_y)


def _residual_options(library, target, actual, desired, sources, mask, check):
    """Fit the remaining change using the old output and one shared product."""
    old = ('old', target)
    required = actual ^ desired
    families = [('xor', mask)]
    if not (actual & ~desired):
        families.append(('or', mask ^ actual))
    if not (desired & ~actual):
        families.append(('and', actual))
    donors = [(value, ('old', bit)) for bit, value in sources if bit != target]
    donors += [(value ^ mask, library.invert(ref)) for value, ref in donors]
    options = {}
    for kind, care in families:
        for index, (left, source) in enumerate(donors):
            check()
            if required & ~left:
                continue
            for right, other in donors[index:]:
                if (left & right & care) != required:
                    continue
                product = library.gate('and', [source, other])
                root = library.gate(kind, [old, library.invert(product) if kind == 'and' else product])
                if root not in options:
                    options[root] = library.describe(target, root)
                if len(options) >= 64:
                    return sorted(options.values(), key=lambda item: library.cost([item]))[:8]
    return sorted(options.values(), key=lambda item: library.cost([item]))[:8]


def _shared_control_plans(graph, probe, library, fixed, packed, values, desired, signature,
                          lanes, mask, incumbent_cost, check):
    """Try sharing several output corrections through one original driver."""
    changed = {bit for bit, expected in desired.items() if signature(values[bit]) != expected}
    if not 2 <= len(changed) <= 8 or len(graph.gates) > 1024:
        return []
    controls = [bit for bit in desired if bit not in changed][:8]
    shared = set.intersection(*({g.out for g in graph.fanin_cone([bit])[1]} for bit in changed))
    gates = graph.topo_gates()
    sites = [g.out for g in reversed(gates) if g.out in shared and g.out not in desired][:32]
    candidates = {}
    for site in sites:
        taps = [gate for gate in gates
                if gate.kind in ('buf', 'not') and gate.ins == (site,) and gate.out not in desired][:3]
        # An explicitly retained unary tap continues to read the old driver.
        retained = [(), *((gate,) for gate in taps)]
        if len(taps) > 1:
            retained.append(tuple(taps))
        for control in controls:
            for phase in (False, True):
                source = ~values[control] if phase else values[control]
                control_ref = ('old', control)
                if phase:
                    control_ref = library.invert(control_ref)
                for kind, replacement in (('and', values[site] & source),
                                           ('or', values[site] | source),
                                           ('xor', values[site] ^ source)):
                    if np.array_equal(replacement, values[site]):
                        continue
                    for keep in retained:
                        check()
                        force = {site: replacement, **{gate.out: values[gate.out] for gate in keep}}
                        seen = simulate(probe, packed, lanes, forced=force)
                        flips = []
                        for bit, expected in desired.items():
                            actual = signature(seen[bit])
                            if actual == expected:
                                continue
                            if actual ^ mask != expected:
                                break
                            flips.append(bit)
                        else:
                            root = library.gate(kind, [('old', site), control_ref])
                            plan = dict(fixed)
                            plan[site] = library.describe(site, root)
                            for gate in keep:
                                tap = library.gate(gate.kind, [('old', site)])
                                plan[gate.out] = library.describe(gate.out, tap)
                            for bit in flips:
                                plan[bit] = library.describe(bit, library.invert(('old', bit)))
                            cost = library.cost(list(plan.values()))
                            if cost < incumbent_cost:
                                key = tuple((bit, opt['root']) for bit, opt in sorted(plan.items()))
                                candidates[key] = cost, plan
    return [plan for _, plan in sorted(candidates.values(), key=lambda item: item[0])[:4]]


def propose(case,*,budget_s=60.,max_profiles=128,support_cap=128,beam=8,
            max_candidates=8,patterns_count=1024,max_refinements=2,conflicts=50000):
    validate_limits('propose_word_rewire', locals())
    start=time.monotonic();deadline=start+budget_s;lib=Library();candidates={};rows=[];sample_info=None;truncated=False;reason=None;support=[];profile_count=0;sample_rejections=graph_rejections=0;priority_info=None;graph_checks=[];counterexamples=[];sampling_rounds=[];all_artifacts=set()
    reuse_budget = min(12., budget_s * .4)
    def check():
        if time.monotonic()>=deadline:raise TimeoutError('word-rewire deadline')
    try:
        a,b=_snapshot(case.g1),_snapshot(case.r2)
        if max(len(a.gates),len(b.gates))>20000 or max(len(a.pis),len(b.pis))>4096 or max(a.n_nets,b.n_nets)>100000:raise ValueError('word-rewire graph bound')
        if len(a.pos)>128:raise ValueError('word-rewire public-output bit bound')
        for field in ['in_words','out_words']:
            if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('word-rewire interface mismatch')
        assignments,sample_info=patterns(a.in_words,patterns_count)
        support=list(dict.fromkeys(list(a.pos)+list(a.pis)+[g.out for g in reversed(a.fanin_cone(list(a.driver_map()))[1])]))
        support=[n for n in support if n not in (a.const0,a.const1)][:support_cap]
        todo,truncated=profiles(a.in_words,max_profiles)
        from .word_priority import propose as priority_hypotheses
        inferred,priority_info=priority_hypotheses(a,b,check=check)
        merged=[];profile_keys=set()
        for profile in todo[:1]+inferred+todo[1:]:
            key=tuple(sorted(profile['mapping'].items()))
            if key in profile_keys:continue
            profile_keys.add(key)
            if len(merged)<max_profiles:merged.append(profile)
            else:truncated=True
        regular_profiles = len(merged)
        todo = merged + _single_input_phases(a.in_words, merged, max_profiles - regular_profiles)
        profile_count=len(todo);probe=_probe_all(a)
        def physical(n,inv=False):
            ref=('old',n);return lib.invert(ref) if inv else ref
        def material(desc):
            if desc[0]=='const':return ('const',desc[1])
            if desc[0]=='old':return physical(desc[1],desc[2])
            _,kind,x,y,ix,iy=desc;return lib.gate(kind,[physical(x,ix),physical(y,iy)])
        def matches(nl):
            values=simulate(nl,raw,lanes)
            return all(signature(values[n])==signature(gold[y]) for w in nl.out_words for n,y in zip(w.bits,other[w.name].bits))
        for round_index in range(max_refinements+1):
            lanes=(len(assignments)+63)//64;mask=(1<<len(assignments))-1;raw={};gold_pi={}
            for w in a.in_words:raw.update(pack_word_values(w,[v[w.name] for v in assignments],lanes))
            for w in b.in_words:gold_pi.update(pack_word_values(w,[v[w.name] for v in assignments],lanes))
            signature=lambda v:sum(int(n)<<(i*64) for i,n in enumerate(v))&mask
            raw_signatures={n:signature(v) for n,v in raw.items()};gold=simulate(b,gold_pi,lanes);other={w.name:w for w in b.out_words};desired={}
            for w in a.out_words:
                for x,y in zip(w.bits,other[w.name].bits):
                    value=signature(gold[y])
                    if x in desired and desired[x]!=value:raise ValueError('aliased G1 public outputs need different sampled values')
                    desired[x]=value
            sampling_rounds.append({'round':round_index,'patterns':len(assignments),'assignments_sha256':digest(assignments)})
            for index,profile in enumerate(todo):
                if index == regular_profiles and candidates:
                    break
                single_phase = 'input_bit' in profile
                check();mapping=profile['mapping'];actual_pi={n:(raw[src]^np.uint64(0xffffffffffffffff) if inv else raw[src]) for n,(src,inv) in mapping.items()};actual_pi={**raw,**actual_pi}
                values=simulate(probe,actual_pi,lanes);old={n:signature(v) for n,v in values.items()};old.update(raw_signatures)
                actual_out={n:signature(values[n]) for n in desired};fixed={n:lib.describe(n,physical(src,inv)) for n,(src,inv) in mapping.items()};imports={src for src,inv in mapping.values()}
                wanted=set(desired.values());found={v:{} for v in wanted};worst={}
                def score(desc):
                    if desc[0]=='const':return 1,0,desc
                    if desc[0]=='old':return int(desc[1] not in imports),int(desc[2]),desc
                    return 1+len({desc[2],desc[3]}-imports),1+int(desc[4])+int(desc[5]),desc
                def offer(value,desc):
                    if value not in found:return
                    choices=found[value]
                    if desc in choices:return
                    rank=score(desc)
                    if len(choices)>=32 and rank>=worst[value]:return
                    choices[desc]=rank
                    if len(choices)>32:del choices[max(choices,key=lambda d:choices[d])]
                    if len(choices)==32:worst[value]=max(choices.values())
                offer(0,('const',0));offer(mask,('const',1))
                for n in support:
                    offer(old[n],('old',n,False));offer(old[n]^mask,('old',n,True))
                if not single_phase:
                    def has_choice(bit, value):
                        return actual_out[bit] == value or (
                            bit not in mapping and any(desc != ('old', bit, False) for desc in found[value]))

                    # Find indispensable binary corrections before gathering
                    # extra options for outputs already matched by cheaper roots.
                    needed = {value for bit, value in desired.items()
                              if bit not in mapping and not has_choice(bit, value)}
                    for value, description in _binary_signature_matches(support, old, needed, mask, check):
                        offer(value, description)
                    if all(has_choice(bit, value) for bit, value in desired.items()):
                        editable = {value for bit, value in desired.items() if bit not in mapping}
                        for value, description in _binary_signature_matches(support, old, editable - needed, mask, check):
                            offer(value, description)
                options={};missing=[]
                for n,value in desired.items():
                    if n in mapping:
                        if actual_out[n]==value:options[n]=[None]
                        else:missing.append(n)
                        continue
                    choices=[None] if actual_out[n]==value else []
                    for desc in sorted(found[value],key=lambda d:found[value][d]):
                        if desc==('old',n,False):continue
                        root=material(desc);option=lib.describe(n,root)
                        if option not in choices:choices.append(option)
                    if single_phase and not choices:
                        delta = actual_out[n] ^ value
                        for bit in support:
                            phase = old[bit]
                            if delta in (phase, phase ^ mask):
                                root = lib.gate('xor', [('old', n), physical(bit, phase != delta)])
                                choices.append(lib.describe(n, root))
                    if not choices:missing.append(n)
                    else:options[n]=choices[:8]
                if single_phase and 0 < len(missing) <= 2 and not set(missing) & mapping.keys():
                    for target in missing[:]:
                        residual = _residual_options(lib, target, actual_out[target], desired[target],
                                                     [(bit, old[bit]) for bit in support], mask, check)
                        if residual:
                            options[target] = residual
                            missing.remove(target)
                row={'round':round_index,'index':index,'label':profile['label'],'words':profile['words'],'pi_rewires':len(mapping),'matched_output_bits':len(desired)-len(missing),'missing_g1_bits':missing,'source_count':len(support),'sampled_candidate_count':0};rows.append(row)
                if single_phase:row['input_bit'] = profile['input_bit']
                if missing:continue
                plans=[fixed]
                for target,choices in options.items():
                    check();following=[]
                    for plan in plans:
                        for option in choices:
                            p=dict(plan)
                            if option is not None:p[target]=option
                            following.append(p)
                    unique={tuple((n,tuple(o['root'])) for n,o in sorted(p.items())):p for p in following}
                    plans=sorted(unique.values(),key=lambda p:(lib.cost(list(p.values())),len(p),repr(sorted((n,o['root']) for n,o in p.items()))))[:beam]
                def variations():
                    yield from plans
                    if fixed and plans and not single_phase:
                        yield from _shared_control_plans(
                            a, probe, lib, fixed, actual_pi, values, desired,
                            signature, lanes, mask, lib.cost(list(plans[0].values())), check)
                def record(plan, reused_inputs=False):
                    nonlocal graph_rejections, sample_rejections
                    check()
                    if not plan:
                        return None
                    chosen=[o for n,o in sorted(plan.items())]
                    try:text,patched,cost=emit(a,chosen,lib)
                    except ValueError:
                        graph_rejections+=1
                        return None
                    if not matches(patched):
                        sample_rejections+=1
                        return None
                    key=hashlib.sha256(text.encode()).hexdigest();all_artifacts.add(key);row['sampled_candidate_count']+=1
                    candidate={'patch_v':text,'cost':cost,'artifact_sha256':key,'rewires':len(plan),'repairs':chosen,'input_profile':{'index':index,'label':profile['label'],'words':profile['words']},'status':'candidate','whole_artifact_proved':False,'sampled_all_outputs_match':True,'checked_refinement_counterexamples':len(counterexamples)}
                    if single_phase:candidate['input_profile']['input_bit'] = profile['input_bit']
                    if reused_inputs:candidate['input_profile']['reused_primary_inputs'] = True
                    if key not in candidates:candidates[key]=candidate
                    return cost

                accepted_costs = [cost for plan in variations() if (cost := record(plan)) is not None]
                slot = min(reuse_budget, deadline - time.monotonic())
                if accepted_costs and fixed and slot >= .5 and profile.get('priority_observation_digest'):
                    from .word_import_reuse import refine

                    basis = dict(fixed)
                    for bit, value in desired.items():
                        if bit not in fixed and (actual_out[bit] ^ value).bit_count() * 4 > len(assignments) * 3:
                            basis[bit] = lib.describe(bit, lib.invert(('old', bit)))
                    began = time.monotonic()
                    cheaper = refine(a, b, lib, basis, raw, lanes, assignments, signature, desired,
                                     min(accepted_costs) - 1, slot, conflicts)
                    reuse_budget -= time.monotonic() - began
                    if cheaper is not None:
                        record(cheaper, reused_inputs=True)
            if not max_refinements:break
            from .word_graph_probe import probe as graph_probe
            new=[];seen_now={tuple(sorted(v.items())) for v in assignments};queued=set();checks_this_round=0
            for key,candidate in sorted(candidates.items(),key=lambda item:(item[1]['cost'],item[0])):
                check()
                if candidate.get('parsed_graph_check',{}).get('status')=='proved':continue
                if checks_this_round>=32 or len(new)>=4:break
                _,patched,_=emit(a,candidate['repairs'],lib);qualification=graph_probe(patched,b,conflicts);checks_this_round+=1
                graph_checks.append({'round':round_index,'artifact_sha256':key,'cost':candidate['cost'],'repairs':candidate['repairs'],'input_profile':candidate['input_profile'],**qualification});candidate['parsed_graph_check']=qualification
                if qualification['status']=='refuted':
                    inputs=qualification['counterexample'];witness_key=tuple(sorted(inputs.items()))
                    if witness_key in seen_now:raise ValueError('word counterexample duplicates an already matched pattern')
                    if witness_key not in queued:queued.add(witness_key);new.append(inputs);counterexamples.append(inputs)
                    del candidates[key]
            if not new:break
            assignments=assignments+new
            # All currently retained candidates must also match the added
            # examples. Parsed UNSAT facts are artifact-specific and retained.
            for key,candidate in list(candidates.items()):
                check()
                if candidate.get('parsed_graph_check',{}).get('status')=='proved':candidate['checked_refinement_counterexamples']=len(counterexamples);continue
                _,patched,_=emit(a,candidate['repairs'],lib)
                from .constant_repair import _values
                if any(_values(patched,v)!=_values(b,v) for v in new):del candidates[key]
                else:candidate['checked_refinement_counterexamples']=len(counterexamples)
            if round_index==max_refinements:break
    except (ValueError,KeyError,RecursionError,MemoryError,TimeoutError) as exc:reason=type(exc).__name__+': '+str(exc)
    ordered=sorted((c for c in candidates.values() if c.get('parsed_graph_check',{}).get('status')!='refuted' and (c.get('parsed_graph_check',{}).get('status')=='proved' or c.get('checked_refinement_counterexamples',0)==len(counterexamples))),key=lambda c:(c.get('parsed_graph_check',{}).get('status')!='proved',c['cost'],c['artifact_sha256']))[:max_candidates];nodes=sorted({n for c in ordered+graph_checks for o in c['repairs'] for n in o['nodes']})
    return {'status':'candidate' if ordered else 'unknown','candidates':ordered,'reason':reason,'seconds':time.monotonic()-start,'method':'word-coherent PI permutation/phase portfolio and bounded single-input phase with residual PO corrections',
            'sampling':sample_info,'sampling_rounds':sampling_rounds,'counterexamples':counterexamples,'graph_checks':graph_checks,'priority_observations':priority_info,'profiles':rows,'nodes':{str(n):lib.nodes[n] for n in nodes},'statistics':{'planned_profiles':profile_count,'evaluated_profiles':len(rows),'profiles_truncated':truncated,'source_count':len(support),'sample_rejections_after_actual_application':sample_rejections,'graph_rejections':graph_rejections,'unique_sampled_candidates':len(candidates),'total_distinct_sampled_artifacts':len(all_artifacts),'graph_queries':len(graph_checks),'refinement_rounds':len(sampling_rounds)},
            'limits':{'max_profiles':max_profiles,'support_cap':support_cap,'beam':beam,'max_candidates':max_candidates,'patterns_count':patterns_count,'max_refinements':max_refinements,'conflicts_per_graph_query':conflicts,'graph_queries_per_round':32,'new_counterexamples_per_round':4,'dag_nodes':32768},'proof_admission':False,
            'scope':'Original G1/R2-only finite word-input and output-gate proposals. Old PI imports retain the original raw value; all old gate drivers use repaired fanins. Every public output is resimulated after actual all-fanout application. Directed/random matches and finite impulse/pair order observations are not equivalence or word-semantics proof. Bounded parsed-graph checks are not raw-source/IR/whole-artifact admission. Explicitly stage a candidate and run complete graph plus independent raw-source proof. No full-portfolio/optimum, held-out, hardware or SOTA claim.',
            'budget_scope':'Cooperative phase checks; application owned worker enforces hard deadline.'}
