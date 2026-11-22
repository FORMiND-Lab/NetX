"""Counterexample-guided proposals for joint constant ECO cuts.

The programmed gate graph is a search model. Only combine's independent
verification of the actual original-G1 artifact can certify a repair.
"""
from __future__ import annotations
import copy
import math
import time
from ..circuit.netlist import Gate,Word
from ..circuit.sim import sim_words,simulate
from ..sat.engine import Cnf,Tseitin,SatSolver
from ..sat.equiv import _shared_pi,sample_differences,differing_outputs
from .functional import vid
from .patch_artifact import apply

def _program(nl,targets):
 p=copy.deepcopy(nl);used=set(p.net_names.values())|{w.name for w in p.in_words+p.out_words};controls=[];replaced={}
 def fresh(stem):
  while stem in used:stem+='x'
  used.add(stem);return p.new_net(stem)
 for i,t in enumerate(targets):
  s=fresh(f'netx_const_sel_{i}');v=fresh(f'netx_const_val_{i}');r=fresh(f'netx_const_out_{i}');controls.append((t,s,v));replaced[t]=r
  for n in (s,v):p.pis.append(n);p.in_words.append(Word(p.net_names[n],[n],True))
 p.gates=[Gate(g.kind,g.out,tuple(replaced.get(n,n) for n in g.ins)) for g in nl.gates]
 for t,s,v in controls:
  ns=fresh('netx_const_not');a=fresh('netx_const_a');b=fresh('netx_const_b')
  p.gates.extend([Gate('not',ns,(s,)),Gate('and',a,(ns,t)),Gate('and',b,(s,v)),Gate('or',replaced[t],(a,b))])
 p.pos=[replaced.get(n,n) for n in nl.pos]
 for w in p.out_words:w.bits=[replaced.get(n,n) for n in w.bits]
 for name in ['_topo_cache','_driver_map']:
  if hasattr(p,name):delattr(p,name)
 return p,controls

def _atmost(cnf,selectors,k):
 prev=[]
 for s in selectors:
  current=[]
  for j in range(min(len(prev)+1,k+1)):
   if j==0:
    if not prev:y=s
    else:y=cnf.new_var();cnf.gate_or(y,[prev[0],s])
   else:
    a=cnf.new_var();cnf.gate_and(a,[prev[j-1],s])
    if j==len(prev):y=a
    else:y=cnf.new_var();cnf.gate_or(y,[prev[j],a])
   current.append(y)
  prev=current
 if len(prev)>k:cnf.add([-prev[k]])

def _values(nl,inputs):
    if nl.in_words:return sim_words(nl,{n:[v] for n,v in inputs.items()})
    # A circuit with no PIs still has one concrete input assignment.
    values=simulate(nl,{},1)
    return {w.name:[sum((int(values[n][0])&1)<<i for i,n in enumerate(w.bits))] for w in nl.out_words}


def _patch(nl,chosen):
    ports=[vid(nl.net_names[n]) for n,_ in chosen]
    return ('module top_eco('+', '.join(ports)+');output '+', '.join(ports)+';'
            +''.join(f"buf ({vid(nl.net_names[n])},1'b{v});" for n,v in chosen)+'endmodule\n')


def search(case,mode='any',pool_cap=512,max_targets=8,max_iterations=128,budget_s=60.0):
    """Propose at most max_targets constant overrides; never a patch proof.

    SAT queries are incremental. The search budget is checked between phases
    and solves; the application worker supplies the hard process deadline.
    """
    if mode not in ('zero','one','any'):raise ValueError('mode must be zero, one or any')
    for name,value,maximum in [('pool_cap',pool_cap,512),('max_targets',max_targets,8),('max_iterations',max_iterations,256)]:
        if type(value) is not int or not 1<=value<=maximum:raise ValueError(f'{name} must be an integer 1..{maximum}')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not 0<budget_s<=1800:raise ValueError('budget_s must be finite and in (0,1800]')
    t0=time.monotonic();a,b=case.g1,case.r2;history=[];seen=set();witnesses=[]
    diff=differing_outputs(a,b);roots=[n for w in a.out_words if w.name in diff for n in w.bits];cone,_=a.fanin_cone(roots)
    eligible=list(dict.fromkeys([n for n in a.pis if n in cone]+case.candidate_targets(diff)));targets=eligible[:pool_cap]
    def finish(ok,reason,**extra):
        return {'ok':ok,'status':'candidate' if ok else 'unknown','reason':reason,'seconds':time.monotonic()-t0,
                'candidate_targets_total':len(eligible),'candidate_targets_considered':len(targets),'pool_truncated':len(eligible)>len(targets),
                'mode':mode,'max_targets':max_targets,'iterations':len(history),'witnesses':witnesses,'history':history,
                'scope':'bounded joint-constant search on a programmed graph; actual exported-patch equivalence and optimality are unproved',
                'budget_scope':'cooperative checks between SAT calls; outer application worker deadline remains authoritative',**extra}
    if not targets:return finish(False,'no eligible differing-output cone; no patch proposed')
    if time.monotonic()-t0>=budget_s:return finish(False,'budget exhausted in difference localization')
    p,controls=_program(a,targets);cnf=Cnf();sel=[cnf.new_var() for _ in controls];vals=[cnf.new_var() for _ in controls];_atmost(cnf,sel,max_targets)
    if mode!='any':
        for v in vals:cnf.set_const(v,mode=='one')
    learner=SatSolver(cnf);enc=Tseitin(sink=learner)
    params={n:v for (_,s,n),v in zip(controls,vals)}|{s:v for (_,s,_),v in zip(controls,sel)}
    verifier_enc=Tseitin();names,ap,bp=_shared_pi(verifier_enc,a,b)
    vs=[verifier_enc.cnf.new_var() for _ in controls];vv=[verifier_enc.cnf.new_var() for _ in controls]
    pp=ap|{s:v for (_,s,_),v in zip(controls,vs)}|{n:v for (_,s,n),v in zip(controls,vv)}
    pl=verifier_enc.encode(p,pp);bl=verifier_enc.encode(b,bp);bm={w.name:w for w in b.out_words};ds=[]
    for w in p.out_words:
        for x,y in zip(w.bits,bm[w.name].bits):
            d=verifier_enc.cnf.new_var();verifier_enc.cnf.gate_xor2(d,pl[x],bl[y]);ds.append(d)
    different=verifier_enc.cnf.new_var();verifier_enc.cnf.gate_or(different,ds);verifier=SatSolver(verifier_enc.cnf)
    def trace(inputs,origin):
        key=tuple(sorted(inputs.items()))
        if key in seen:raise ValueError('repeated counterexample; programmed model or learner is inconsistent')
        seen.add(key);pi=dict(params)
        for w in a.in_words:
            for i,n in enumerate(w.bits):
                v=learner.new_var();learner.set_const(v,bool((inputs[w.name]>>i)&1));pi[n]=v
        lit=enc.encode(p,pi);gold=_values(b,inputs)
        for w in p.out_words:
            for i,n in enumerate(w.bits):learner.set_const(lit[n],bool((gold[w.name][0]>>i)&1))
        witnesses.append({'inputs':inputs,'origin':origin})
    seed_info=(sample_differences(a,b,max_witnesses=8,max_checks=64) if a.in_words else
               {'status':'candidate','witnesses':[],'scope':'no PIs; the single empty-input trace is used, not an artifact proof'})
    seeds=[('zero',{w.name:0 for w in a.in_words}),('one',{w.name:(1<<w.width)-1 for w in a.in_words})]
    seeds += [('original-difference',x['inputs']) for x in seed_info['witnesses']]
    for origin,seed in seeds:
        if tuple(sorted(seed.items())) not in seen:trace(seed,origin)
    for _ in range(max_iterations):
        if time.monotonic()-t0>=budget_s:return finish(False,'search budget exhausted',seed_sampling=seed_info)
        ok=learner.solve()
        if ok is not True:return finish(False,'no sampled assignment in bounded family' if ok is False else 'learner unknown',seed_sampling=seed_info)
        selection=[learner.value(s) for s in sel];values=[learner.value(v) for v in vals]
        chosen=[(t,int(v)) for (t,_,_),s,v in zip(controls,selection,values) if s]
        if len(chosen)>max_targets:raise ValueError('learner violated target cardinality')
        text=_patch(a,chosen) if chosen else None
        composed=apply(a,text) if text else a
        assumptions=[s if bit else -s for s,bit in zip(vs,selection)]+[v if bit else -v for v,bit in zip(vv,values)]+[different]
        ok=verifier.solve(assumptions)
        row={'targets':[{'g1_bit':n,'name':a.net_names[n],'constant':v} for n,v in chosen],'counterexample_found':ok};history.append(row)
        if ok is False:
            if not chosen:return finish(False,'no change selected; no patch proposed',seed_sampling=seed_info)
            return finish(True,None,patch_verilog=text,targets=row['targets'],program_check='no difference in programmed all-output SAT miter; artifact unproved',seed_sampling=seed_info)
        if ok is None:return finish(False,'verifier unknown',seed_sampling=seed_info)
        inputs={w.name:sum(int(verifier.value(names[w.name,j]))<<j for j in range(w.width)) for w in a.in_words}
        actual=_values(composed,inputs);gold=_values(b,inputs)
        if actual==gold:raise ValueError('programmed counterexample failed independent actual-patch simulation')
        row.update(inputs=inputs,resimulation_checked=True);trace(inputs,'actual-patch-counterexample')
    return finish(False,'iteration limit exhausted',seed_sampling=seed_info)
