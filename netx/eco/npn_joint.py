"""Coordinate a finite NPN-derived physical ECO library with global CEGIS.

Library options are proposals, not raw-signal invariants. The programmed graph
retains every old driver with repaired fanins and verifies every public output.
No function or patch enters the proof ledger through this module.
"""
from __future__ import annotations
import hashlib,math,time
from .npn_rewire import propose as structural
from .joint_resubstitution import _settings,_encode,_patch,_cycle_clause
from .constant_repair import _values
from ..sat.engine import Cnf,Tseitin,SatSolver
from ..sat.equiv import _shared_pi,sample_differences


def _copy_option(target,root,phase,anchors,revised):
    """Represent a copied revised primitive over raw-verified old G1 sources.

    These sources can change after rewiring; the global verifier models that.
    Missing/constant/n-ary frontiers are omitted, never replaced by free inputs.
    """
    gate=revised.driver_map().get(root)
    if gate is None or not 1<=len(gate.ins)<=2 or any(n not in anchors for n in gate.ins):return None
    sources=[anchors[n][0] for n in gate.ins];inverted=[bool(anchors[n][1]) for n in gate.ins]
    if len(sources)==1:
        inv=(gate.kind in ('not','nand','nor','xnor'))^bool(phase)^inverted[0]
        return {'target':target,'kind':'not' if inv else 'buf','inputs':sources,'inverted':[False]}
    kind=gate.kind
    if kind not in ('and','nand','or','nor','xor','xnor'):return None
    if phase:kind={'and':'nand','nand':'and','or':'nor','nor':'or','xor':'xnor','xnor':'xor'}[kind]
    return {'target':target,'kind':kind,'inputs':sources,'inverted':inverted}


def propose(case,*,budget_s=60.,cut_cap=12,beam=8,depth=16,max_pairs=5000,
            donor_cap=8,max_targets=128,max_cost=64,max_iterations=256):
    for name,value,lo,hi in [('max_targets',max_targets,1,256),('max_cost',max_cost,1,128),('max_iterations',max_iterations,1,512)]:
        if type(value) is not int or not lo<=value<=hi:raise ValueError(name+' outside bounded range')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .01<=budget_s<=1800:raise ValueError('finite positive joint NPN budget required')
    start=time.monotonic();deadline=start+budget_s;a,b=case.g1,case.r2;library={};omitted=0;library_limit=8192;target_limit=512;target_set=set()
    known=set(a.pis)|set(a.driver_map())
    def offer(option):
        nonlocal omitted
        if option is None or option['target'] not in known:return
        if set(option['inputs'])-known-{a.const0,a.const1}:return
        if option['kind']!='const' and (any(n in (a.const0,a.const1) for n in option['inputs']) or len(set(option['inputs']))==1):
            free=list(dict.fromkeys(n for n in option['inputs'] if n not in (a.const0,a.const1)))
            def value(bit):
                vs=[(int(n==a.const1) if n in (a.const0,a.const1) else bit)^bool(inv) for n,inv in zip(option['inputs'],option['inverted'])];kind=option['kind']
                v=all(vs) if kind in ('and','nand') else any(vs) if kind in ('or','nor') else sum(vs)%2 if kind in ('xor','xnor') else vs[0]
                return int(not v if kind in ('not','nand','nor','xnor') else v)
            lo,hi=value(0),value(1)
            option={'target':option['target'],'kind':'const','inputs':[],'inverted':[],'value':lo} if lo==hi else {'target':option['target'],'kind':'not' if lo else 'buf','inputs':free,'inverted':[False]}
        if option['kind']=='buf' and option['inputs']==[option['target']]:return
        key=(option['target'],option['kind'],tuple(option['inputs']),tuple(option['inverted']),option.get('value'))
        if key in library:return
        if len(library)>=library_limit or option['target'] not in target_set and len(target_set)>=target_limit:omitted+=1;return
        target_set.add(option['target']);library[key]=option
    def collect(x,y,inv,options,anchors):
        offer(_copy_option(x,y,inv,anchors,b))
        for option in options:
            if option is None:continue
            if option[0]=='old':offer({'target':x,'kind':'not' if option[2] else 'buf','inputs':[option[1]],'inverted':[False]})
            elif option[0]=='const':offer({'target':x,'kind':'const','inputs':[],'inverted':[],'value':option[1]})
            # A new patch output is NOT its retained old driver. Donor-new and
            # multi-gate copy options require another typed library; omit them.
    discovery=structural(case,budget_s=min(60.,budget_s*.4),cut_cap=cut_cap,beam=beam,depth=depth,max_candidates=1,max_pairs=max_pairs,donor_cap=donor_cap,_collect=collect)
    targets=sorted(target_set);options=sorted(library.values(),key=lambda o:(o['target'],o['kind'],tuple(o['inputs']),tuple(o['inverted']),o.get('value',-1)))
    seen=set();history=[];witnesses=[];cost_bound=1;exhausted=[];queries=invalid=0
    def finish(candidate=None,reason=None):
        return {'status':'candidate' if candidate else 'unknown','candidates':[candidate] if candidate else [],'reason':reason,'seconds':time.monotonic()-start,
                'method':'NPN-derived old-driver primitive library plus all-output CEGIS',
                'statistics':{'option_count':len(options),'target_pool':len(targets),'omitted_options':omitted,'learner_queries':queries,'invalid_selected_graphs':invalid,'exhausted_cost_bounds':exhausted,'cost_bound':cost_bound,'discovery':{k:discovery.get(k) for k in ['status','reason','seconds','statistics']}},
                'limits':{'library_options':library_limit,'library_targets':target_limit,'max_targets':max_targets,'max_cost':max_cost,'max_iterations':max_iterations},
                'library':options,'history':history,'witnesses':witnesses,'proof_admission':False,
                'scope':'Finite structural proposal library. Old drivers use repaired fanins; every public output is checked. New-output donor refs and multi-gate copied functions are omitted. Programmed UNSAT is not actual artifact admission. Agent must explicitly stage and run complete graph/raw-source proof. No optimality beyond the stated finite bounds or full published-flow claim.',
                'budget_scope':'Cooperative phase/SAT checks; application owned worker provides hard deadline.'}
    if not options:return finish(reason='no representable NPN-derived library options')
    if time.monotonic()>=deadline:return finish(reason='budget exhausted in library discovery')
    base=Cnf();lc,ls,bounds=_settings(base,targets,options,max_targets,max_cost);learn=SatSolver(base)
    enc=Tseitin();names,ap,bp=_shared_pi(enc,a,b);vc,vs,_=_settings(enc.cnf,targets,options)
    actual=_encode(enc.cnf,a,targets,options,vc,vs,ap);gold=enc.encode(b,bp);by_name={w.name:w for w in b.out_words};diff=[]
    for w in a.out_words:
        for x,y in zip(w.bits,by_name[w.name].bits):
            d=enc.cnf.new_var();enc.cnf.gate_xor2(d,actual[x],gold[y]);diff.append(d)
    different=enc.cnf.new_var();enc.cnf.gate_or(different,diff);verify=SatSolver(enc.cnf)
    def trace(inputs,origin):
        key=tuple(sorted(inputs.items()))
        if key in seen:raise ValueError('repeated CEGIS counterexample; learner/program mismatch')
        seen.add(key);pi={}
        for w in a.in_words:
            for i,n in enumerate(w.bits):v=learn.new_var();learn.set_const(v,bool(inputs[w.name]>>i&1));pi[n]=v
        out=_encode(learn,a,targets,options,lc,ls,pi);expected=_values(b,inputs)
        for w in a.out_words:
            for i,n in enumerate(w.bits):learn.set_const(out[n],bool(expected[w.name][0]>>i&1))
        witnesses.append({'inputs':inputs,'origin':origin})
    seeds=[('zero',{w.name:0 for w in a.in_words}),('one',{w.name:(1<<w.width)-1 for w in a.in_words})]
    if a.in_words:seeds += [('original-difference',r['inputs']) for r in sample_differences(a,b,max_witnesses=8,max_checks=32)['witnesses']]
    for origin,inputs in seeds:
        if tuple(sorted(inputs.items())) not in seen:trace(inputs,origin)
    for step in range(max_iterations):
        if time.monotonic()>=deadline:return finish(reason='joint search budget exhausted')
        bound=bounds[cost_bound];ok=learn.solve([bound] if bound is not None else []);queries+=1
        if ok is False:
            history.append({'query':queries,'cost_bound':cost_bound,'sampled_assignment':False});exhausted.append(cost_bound)
            if cost_bound==max_cost:return finish(reason='no sampled assignment in the finite NPN-derived library and bounds')
            cost_bound+=1;continue
        if ok is None:return finish(reason='learner unknown')
        selected=[learn.value(v) for v in lc];chosen=[o for o,on in zip(options,selected) if on];row={'query':queries,'cost_bound':cost_bound,'repairs':chosen};history.append(row)
        clause,cycle=_cycle_clause(a,chosen,[v for v,on in zip(lc,selected) if on],ls)
        if clause is not None:row.update(invalid='selected combinational cycle',cycle=cycle);learn.add_clause(clause);invalid+=1;continue
        try:
            if chosen:text,composed,cost=_patch(a,chosen)
            else:text=None;composed=a;cost=0
            if len(chosen)>max_targets or cost>cost_bound:raise RuntimeError('NPN joint encoded target/cost mismatch')
        except ValueError as exc:
            row['invalid']=str(exc);learn.add_clause([-v if on else v for v,on in zip(lc,selected)]);invalid+=1;continue
        ok=verify.solve([v if on else -v for v,on in zip(vc,selected)]+[different]);row['counterexample_found']=ok
        if ok is False:
            if not chosen:return finish(reason='unchanged circuit; no patch proposed')
            if time.monotonic()>=deadline:return finish(reason='budget exhausted in programmed verification')
            return finish({'patch_v':text,'cost':cost,'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'rewires':len(chosen),'repairs':chosen,'status':'candidate','whole_artifact_proved':False,'program_check':'no difference in programmed all-output miter; actual graph/raw artifact unproved'})
        if ok is None:return finish(reason='all-output verifier unknown')
        inputs={w.name:sum(int(verify.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
        if _values(composed,inputs)==_values(b,inputs):raise ValueError('programmed counterexample failed actual emitted-patch replay')
        row.update(inputs=inputs,resimulation_checked=True);trace(inputs,'actual-patch-counterexample')
    return finish(reason='joint query/iteration bound exhausted')
