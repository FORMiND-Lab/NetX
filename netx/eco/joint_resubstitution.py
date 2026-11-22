"""Bounded CEGIS proposals for joint Boolean ECO resubstitution.

Old G1 drivers remain present with repaired fanins. Reading a selected signal
therefore uses its retained old driver, not an independent raw-G1 assumption.
A programmed SAT result is only a candidate; actual artifact proof is external.
"""
from __future__ import annotations
import itertools
import math
import time
from ..sat.engine import Cnf,Tseitin,SatSolver
from ..sat.equiv import _shared_pi,differing_outputs,sample_differences
from .constant_repair import _atmost,_values
from .functional import vid
from .patch_artifact import apply,logical
from ..circuit.verilog import parse_verilog_netlist
from ..domain.patch_cost import eco_patch_cost

_FAMILY=(('and',False,False),('nand',False,False),('or',False,False),
         ('nor',False,False),('xor',False,False),('xnor',False,False),
         ('and',True,False),('and',False,True),('nand',True,False),('nand',False,True))
def _prefix(cnf,literals,maximum):
    """Exact at-least-j flags, for reversible cost-bound assumptions."""
    previous=[]
    for literal in literals:
        current=[]
        for j in range(min(len(previous)+1,maximum)):
            if j==0:
                if not previous:value=literal
                else:value=cnf.new_var();cnf.gate_or(value,[previous[0],literal])
            else:
                both=cnf.new_var();cnf.gate_and(both,[previous[j-1],literal])
                if j==len(previous):value=both
                else:value=cnf.new_var();cnf.gate_or(value,[previous[j],both])
            current.append(value)
        previous=current
    return previous


def _gate(sink,kind,out,ins):
    if kind=='buf':sink.eq(out,ins[0])
    elif kind=='not':sink.eq(out,-ins[0])
    elif kind in ('and','nand'):sink.gate_and(-out if kind=='nand' else out,ins)
    elif kind in ('or','nor'):sink.gate_or(-out if kind=='nor' else out,ins)
    elif kind in ('xor','xnor'):
        if len(ins)==1:sink.eq(out,-ins[0] if kind=='xnor' else ins[0]);return
        acc=ins[0]
        for i,x in enumerate(ins[1:]):
            y=(-out if kind=='xnor' else out) if i==len(ins)-2 else sink.new_var();sink.gate_xor2(y,acc,x);acc=y
    else:raise ValueError(kind)

def _options(case,pool_cap=32,support_cap=8,binary=True,target_bits=None):
    a=case.g1;diff=differing_outputs(a,case.r2)
    if not diff:return [],[],[]
    roots=[n for w in a.out_words if w.name in diff for n in w.bits];cone,_=a.fanin_cone(roots)
    all_targets=list(dict.fromkeys([n for n in a.pis if n in cone]+case.candidate_targets(diff)));targets=list(target_bits) if target_bits is not None else all_targets[:pool_cap];drivers=a.driver_map();known=set(a.pis)|set(drivers);options=[]
    for t in targets:
        first=list(drivers[t].ins) if t in drivers else []
        second=[n for p in first if p in drivers for n in drivers[p].ins];near=set([t]+first+second);neighbors=[]
        for w in a.in_words:
            touch=[i for i,n in enumerate(w.bits) if n in near]
            if touch:neighbors += [n for i,n in sorted(enumerate(w.bits),key=lambda pair:min(abs(pair[0]-j) for j in touch))]
        support=list(dict.fromkeys(n for n in [t]+first+second+neighbors+list(a.pis)+sorted(known) if n in known and n in a.net_names and n not in (a.const0,a.const1)))[:support_cap]
        for value in (0,1):options.append({'target':t,'kind':'const','inputs':[],'inverted':[],'value':value})
        for n in support:
            for kind in ('buf','not'):
                if n==t and kind=='buf':continue
                options.append({'target':t,'kind':kind,'inputs':[n],'inverted':[False]})
        if binary:
            for x,y in itertools.combinations(support,2):
                for kind,ix,iy in _FAMILY:options.append({'target':t,'kind':kind,'inputs':[x,y],'inverted':[bool(ix),bool(iy)]})
    return targets,options,all_targets

def _settings(cnf,targets,options,max_targets=None,max_cost=None):
    choices=[cnf.new_var() for _ in options];groups={t:[] for t in targets};cost_groups={}
    for o,v in zip(options,choices):
        groups[o['target']].append(v)
        keys=[('support',n) for n in o['inputs']]
        if o['kind']=='const':keys.append(('constant',o['value']))
        elif len(o['inputs'])==2:keys.append(('binary',o['target']))
        for key in keys:cost_groups.setdefault(key,[]).append(v)
    selected={}
    for t,vs in groups.items():
        _atmost(cnf,vs,1);v=cnf.new_var();cnf.gate_or(v,vs);selected[t]=v
    if max_targets is not None:_atmost(cnf,list(selected.values()),max_targets)
    cost_bounds={}
    if max_cost is not None:
        costs=[]
        for vs in cost_groups.values():v=cnf.new_var();cnf.gate_or(v,vs);costs.append(v)
        counts=_prefix(cnf,costs,max_cost+1)
        cost_bounds={k:(-counts[k] if k<len(counts) else None) for k in range(1,max_cost+1)}
    return choices,selected,cost_bounds

def _encode(sink,nl,targets,options,choices,selected,inputs):
    old={n:inputs[n] if n in inputs else sink.new_var() for n in range(nl.n_nets)}
    if nl.const0 is not None:sink.set_const(old[nl.const0],False)
    if nl.const1 is not None:sink.set_const(old[nl.const1],True)
    actual=dict(old);actual.update({t:sink.new_var() for t in targets})
    for g in nl.gates:_gate(sink,g.kind,old[g.out],[actual[n] for n in g.ins])
    for t,v in selected.items():
        r,x=actual[t],old[t];sink.add([v,-r,x]);sink.add([v,r,-x])
    cache={}
    for o,v in zip(options,choices):
        if o['kind']=='const':
            key=('const',o['value'])
            if key not in cache:z=sink.new_var();sink.set_const(z,bool(o['value']));cache[key]=z
            f=cache[key]
        elif len(o['inputs'])==1:f=-old[o['inputs'][0]] if o['kind']=='not' else old[o['inputs'][0]]
        else:
            ins=tuple(-old[n] if inv else old[n] for n,inv in zip(o['inputs'],o['inverted']));key=(o['kind'],ins)
            if key not in cache:z=sink.new_var();_gate(sink,o['kind'],z,list(ins));cache[key]=z
            f=cache[key]
        r=actual[o['target']];sink.add([-v,-r,f]);sink.add([-v,r,-f])
    return actual

def _patch(nl,chosen):
    outputs={o['target']:logical(nl.net_names[o['target']]) for o in chosen};imports={};used=set(nl.net_names.values())|set(outputs.values());internal=[];body=[];constants=set();binary=0
    def source(n):
        name=logical(nl.net_names[n])+('_in' if n in outputs else '')
        if name in outputs.values() or (name in imports and imports[name]!=n):raise ValueError('_patch input namespace collision')
        imports[name]=n;return name
    for o in chosen:
        out=outputs[o['target']]
        if o['kind']=='const':constants.add(o['value']);body.append(f"buf ({vid(out)},1'b{o['value']});");continue
        args=[]
        for n,inv in zip(o['inputs'],o['inverted']):
            name=source(n)
            if inv:
                tmp='__netx_resub_'+str(len(used))
                while tmp in used:tmp+='x'
                used.add(tmp);internal.append(tmp);body.append(f'not ({vid(tmp)},{vid(name)});');name=tmp
            args.append(name)
        body.append(o['kind']+' ('+', '.join(vid(n) for n in [out]+args)+');');binary+=len(args)-1
    names=list(outputs.values())+list(imports);text='module top_eco('+', '.join(vid(n) for n in names)+');\noutput '+', '.join(vid(n) for n in outputs.values())+';\n'
    if imports:text+='input '+', '.join(vid(n) for n in imports)+';\n'
    if internal:text+='wire '+', '.join(vid(n) for n in internal)+';\n'
    text+='\n'.join(body)+'\nendmodule\n';expected=len(imports)+len(constants)+binary
    if eco_patch_cost(text)['cost']!=expected:raise ValueError('encoded cost disagrees with actual source cost')
    applied,mapping=apply(nl,text,return_mapping=True);parsed=parse_verilog_netlist(text)
    for w in parsed.in_words:
        if mapping[w.bits[0]]!=imports[logical(w.name)]:raise ValueError('old-value support mapping mismatch')
    return text,applied,expected

def _cycle_clause(nl,chosen,choice_ids,selected):
    bytarget={o['target']:(o,c) for o,c in zip(chosen,choice_ids)}
    actual=lambda n:('new',n) if n in bytarget else ('old',n)
    deps={('old',g.out):[actual(n) for n in g.ins] for g in nl.gates}
    deps.update({('new',t):[('old',n) for n in o['inputs']] for t,(o,_) in bytarget.items()})
    color={};positions={};path=[]
    for root in deps:
        if color.get(root):continue
        stack=[(root,iter(deps[root]))];color[root]=1;positions[root]=len(path);path.append(root)
        while stack:
            node,children=stack[-1]
            try:child=next(children)
            except StopIteration:
                color[node]=2;positions.pop(node);path.pop();stack.pop();continue
            if color.get(child)==1:
                cycle=path[positions[child]:];clause=[]
                for index,(kind,n) in enumerate(cycle):
                    if kind=='new':clause.append(-bytarget[n][1])
                    elif n not in bytarget and n in selected and cycle[index-1][0]=='old':clause.append(selected[n])
                return list(dict.fromkeys(clause)),cycle
            if color.get(child,0)==0:
                color[child]=1;positions[child]=len(path);path.append(child);stack.append((child,iter(deps.get(child,[]))))
    return None,None


def search(case,target_bits=None,pool_cap=32,support_cap=8,max_targets=8,max_cost=8,
           family='binary',max_iterations=128,budget_s=60.0):
    """Search subsets of explicit points, or a bounded automatic point pool.

    Constants, copies and complements are always included. The binary family
    additionally includes all ten genuinely two-variable Boolean functions.
    Budgets are cooperative between SAT calls; the worker owns hard deadlines.
    """
    if family not in ('unary','binary'):raise ValueError('family must be unary or binary')
    for name,value,maximum in [('pool_cap',pool_cap,128),('support_cap',support_cap,16),('max_targets',max_targets,8),('max_cost',max_cost,32),('max_iterations',max_iterations,256)]:
        if type(value) is not int or not 1<=value<=maximum:raise ValueError(f'{name} must be an integer 1..{maximum}')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not 0<budget_s<=1800:raise ValueError('budget_s must be finite and in (0,1800]')
    a,b=case.g1,case.r2;known=set(a.pis)|set(a.driver_map())
    if target_bits is not None:
        if (not isinstance(target_bits,(list,tuple)) or not 1<=len(target_bits)<=8 or
                any(type(n) is not int for n in target_bits) or len(set(target_bits))!=len(target_bits) or set(target_bits)-known):
            raise ValueError('explicit points must be1..8 unique original gate outputs or PIs')
    start=time.monotonic();targets,opts,eligible=_options(case,pool_cap,support_cap,family=='binary',target_bits)
    history=[];seen=set();witnesses=[];current_cost=1;exhausted=[];queries=0;invalid=0
    def finish(ok,reason,**extra):
        return {'ok':ok,'status':'candidate' if ok else 'unknown','reason':reason,'seconds':time.monotonic()-start,
                'pool_mode':'selected-subsets' if target_bits is not None else 'automatic',
                'target_pool':[{'g1_bit':n,'name':a.net_names[n]} for n in targets],
                'candidate_targets_total':len(target_bits) if target_bits is not None else len(eligible),
                'pool_truncated':target_bits is None and len(eligible)>len(targets),
                'support_cap':support_cap,'option_count':len(opts),'option_limit':50000,
                'family':family,'max_targets':max_targets,'max_cost':max_cost,'cost_bound':current_cost,
                'exhausted_cost_bounds':exhausted,'learner_queries':queries,'invalid_selected_graphs':invalid,
                'history':history,'witnesses':witnesses,
                'scope':'finite joint-library proposal; actual exported-patch equivalence and global optimality are unproved',
                'budget_scope':'cooperative checks between phases/SAT calls; outer application worker is the hard deadline',**extra}
    if not targets:return finish(False,'no differing-output candidate pool; no patch proposed')
    if len(opts)>50000:return finish(False,'configured library exceeds option limit; reduce pools')
    if time.monotonic()-start>=budget_s:return finish(False,'budget exhausted in localization')
    base=Cnf();lc,ls,bounds=_settings(base,targets,opts,max_targets,max_cost);learn=SatSolver(base)
    v_enc=Tseitin();names,ap,bp=_shared_pi(v_enc,a,b);vc,vs,_=_settings(v_enc.cnf,targets,opts)
    pl=_encode(v_enc.cnf,a,targets,opts,vc,vs,ap);bl=v_enc.encode(b,bp);outb={w.name:w for w in b.out_words};differences=[]
    for w in a.out_words:
        for x,y in zip(w.bits,outb[w.name].bits):
            v=v_enc.cnf.new_var();v_enc.cnf.gate_xor2(v,pl[x],bl[y]);differences.append(v)
    different=v_enc.cnf.new_var();v_enc.cnf.gate_or(different,differences);verify=SatSolver(v_enc.cnf)
    def trace(inputs,origin):
        key=tuple(sorted(inputs.items()))
        if key in seen:raise ValueError('repeated counterexample; learner/program inconsistency')
        seen.add(key);pi={}
        for w in a.in_words:
            for i,n in enumerate(w.bits):
                v=learn.new_var();learn.set_const(v,bool((inputs[w.name]>>i)&1));pi[n]=v
        out=_encode(learn,a,targets,opts,lc,ls,pi);gold=_values(b,inputs)
        for w in a.out_words:
            for i,n in enumerate(w.bits):learn.set_const(out[n],bool((gold[w.name][0]>>i)&1))
        witnesses.append({'inputs':inputs,'origin':origin})
    seeds=[('zero',{w.name:0 for w in a.in_words}),('one',{w.name:(1<<w.width)-1 for w in a.in_words})]
    if a.in_words:seeds += [('original-difference',w['inputs']) for w in sample_differences(a,b,max_witnesses=8,max_checks=64)['witnesses']]
    for origin,x in seeds:
        if tuple(sorted(x.items())) not in seen:trace(x,origin)
    for step in range(max_iterations):
        if time.monotonic()-start>=budget_s:return finish(False,'search budget exhausted')
        assumption=bounds[current_cost];ok=learn.solve([assumption] if assumption is not None else []);queries+=1
        if ok is False:
            history.append({'query':queries,'cost_bound':current_cost,'sampled_assignment':False});exhausted.append(current_cost)
            if current_cost==max_cost:return finish(False,'no sampled assignment within configured library and cost bounds')
            current_cost+=1;continue
        if ok is None:return finish(False,'learner unknown')
        mask=[learn.value(v) for v in lc];chosen=[o for o,on in zip(opts,mask) if on]
        if len({o['target'] for o in chosen})!=len(chosen):raise RuntimeError('SAT one-choice constraint mismatch')
        row={'query':queries,'cost_bound':current_cost,'repairs':chosen};history.append(row)
        clause,cycle=_cycle_clause(a,chosen,[v for v,on in zip(lc,mask) if on],ls)
        if clause is not None:
            # Preserve possible supersets: a new cut of an original fanin edge
            # on this cycle may break it. Old-value patch reads do not rewire.
            row.update(invalid='selected combinational cycle',cycle=cycle);learn.add_clause(clause);invalid+=1;continue
        try:
            if chosen:text,composed,cost=_patch(a,chosen)
            else:text=None;composed=a;cost=0
            if len(chosen)>max_targets or cost>current_cost:raise RuntimeError('SAT target/cost encoding mismatch')
        except ValueError as exc:
            # Name/application failures are blocked exactly, never by a subset
            # that might become valid when another signal is also repaired.
            row['invalid']=str(exc);learn.add_clause([-v if on else v for v,on in zip(lc,mask)]);invalid+=1;continue
        ok=verify.solve([v if on else -v for v,on in zip(vc,mask)]+[different]);row['counterexample_found']=ok
        if ok is False:
            if not chosen:return finish(False,'unchanged design; no patch proposed')
            return finish(True,None,patch_verilog=text,cost=cost,repairs=chosen,
                          program_check='no difference in programmed all-output miter; actual artifact unproved')
        if ok is None:return finish(False,'verifier unknown')
        inputs={w.name:sum(int(verify.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
        if _values(composed,inputs)==_values(b,inputs):raise ValueError('programmed counterexample failed independent actual-patch replay')
        row.update(inputs=inputs,resimulation_checked=True);trace(inputs,'actual-patch-counterexample')
    return finish(False,'query/iteration limit exhausted')
