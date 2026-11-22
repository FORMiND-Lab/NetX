"""Bounded incumbent component CEGIS under full-output don't-care conditions.

Old original drivers, new cut values, and private patch nodes are distinct IR
references. Programmed UNSAT is a proposal check; artifact admission requires
fresh independent graph and raw-source equivalence in the parent provider.
"""
from __future__ import annotations
from dataclasses import dataclass
from graphlib import TopologicalSorter
import hashlib
import itertools
import math
import time
import numpy as np
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.patch_artifact import apply,logical
from netx.eco.functional import vid
from netx.eco.joint_resubstitution import _gate,_prefix,_FAMILY
from netx.eco.constant_repair import _atmost,_values
from netx.eco.cut_cycles import new_orders
from netx.sat.engine import Cnf,Tseitin,SatSolver
from netx.sat.equiv import _shared_pi


@dataclass(frozen=True,order=True)
class Ref:
    space: str
    net: int


@dataclass(frozen=True)
class Node:
    kind: str
    inputs: tuple[Ref,...]


class Program:
    """Typed fixed incumbent, independent of concrete selected library choices."""
    def __init__(self,case,text):
        self.g1=case.g1;self.patch=parse_verilog_netlist(text)
        for field in ('in_words','out_words'):
            if {(w.name,w.width) for w in getattr(case.g1,field)}!={(w.name,w.width) for w in getattr(case.r2,field)}:raise ValueError('component source interface mismatch')
        _,mapping=apply(self.g1,text,return_mapping=True)
        names={logical(n):b for b,n in self.g1.net_names.items()}
        self.targets=[names[logical(w.name)] for w in self.patch.out_words]
        self.outputs={w.bits[0]:n for w,n in zip(self.patch.out_words,self.targets)}
        self.inputs={w.bits[0]:mapping[w.bits[0]] for w in self.patch.in_words}
        self.roots={n:b for b,n in self.outputs.items()}
        self.nodes={self.old(g.out):Node(g.kind,tuple(self.actual(n) for n in g.ins)) for g in self.g1.gates}
        self.patch_nodes={self.patch_ref(g.out):Node(g.kind,tuple(self.patch_ref(n) for n in g.ins)) for g in self.patch.gates}
        if len(self.nodes)!=len(self.g1.gates) or len(self.patch_nodes)!=len(self.patch.gates):raise ValueError('ambiguous program driver')
        for node in list(self.nodes.values())+list(self.patch_nodes.values()):
            if len(node.inputs)<1 or node.kind in ('buf','not') and len(node.inputs)!=1:raise ValueError('invalid primitive arity')
    def old(self,n):
        if n==self.g1.const0:return Ref('constant',0)
        if n==self.g1.const1:return Ref('constant',1)
        return Ref('old',n)
    def actual(self,n):return Ref('new',n) if n in self.targets else self.old(n)
    def patch_ref(self,n):
        if n==self.patch.const0:return Ref('constant',0)
        if n==self.patch.const1:return Ref('constant',1)
        if n in self.inputs:return self.old(self.inputs[n])
        if n in self.outputs:return Ref('new',self.outputs[n])
        return Ref('patch',n)
    def fixed(self,selected):
        selected=set(selected);visited={};imports=set();constants=set()
        pending=[Ref('new',n) for n in reversed(self.targets) if n not in selected]
        while pending:
            ref=pending.pop()
            if ref.space=='old':imports.add(ref.net);continue
            if ref.space=='constant':constants.add(ref.net);continue
            if ref.space=='new' and ref.net in selected:continue
            if ref in visited:continue
            node=self.patch_nodes[ref];visited[ref]=node;pending.extend(reversed(node.inputs))
        base=(len(self.targets)+sum(r.space=='patch' for r in visited)
              +sum(len(node.inputs)-2 for node in visited.values())-len(selected)
              +len(imports)+len(constants))
        return visited,imports,constants,base
    def encode(self,sink,selected,options,choices,inputs):
        fixed,_,_,_=self.fixed(selected);cache={}
        def lit(ref):
            if ref not in cache:
                if ref.space=='old' and ref.net in inputs:cache[ref]=inputs[ref.net]
                else:
                    cache[ref]=sink.new_var()
                    if ref.space=='constant':sink.set_const(cache[ref],bool(ref.net))
            return cache[ref]
        for ref,node in itertools.chain(self.nodes.items(),fixed.items()):_gate(sink,node.kind,lit(ref),[lit(r) for r in node.inputs])
        for option,choice in zip(options,choices):
            out=lit(Ref('new',option['target']));args=[-lit(self.old(n)) if inv else lit(self.old(n)) for n,inv in zip(option['inputs'],option['inverted'])]
            if option['kind']=='const':value=lit(Ref('constant',option['value']))
            elif option['kind']=='buf':value=args[0]
            elif option['kind']=='not':value=-args[0]
            else:value=sink.new_var();_gate(sink,option['kind'],value,args)
            sink.add([-choice,-out,value]);sink.add([-choice,out,-value])
        return {n:lit(self.actual(n)) for n in self.g1.pos}
    def cyclic(self,selected,chosen):
        fixed,_,_,_=self.fixed(selected);nodes=dict(self.nodes);nodes.update(fixed)
        for option in chosen:nodes[Ref('new',option['target'])]=Node('buf',tuple(self.old(n) for n in option['inputs']))
        color={}
        for root in nodes:
            if color.get(root):continue
            color[root]=1;pending=[(root,iter(nodes[root].inputs))]
            while pending:
                ref,children=pending[-1]
                try:child=next(children)
                except StopIteration:color[ref]=2;pending.pop();continue
                if child not in nodes or color.get(child)==2:continue
                if color.get(child)==1:return True
                color[child]=1;pending.append((child,iter(nodes[child].inputs)))
        return False
    def cut_dependencies(self, selected, options):
        """Project each donor's fixed dependency cone onto the selected roots."""
        fixed, _, _, _ = self.fixed(selected)
        graph = {ref: node.inputs for ref, node in itertools.chain(self.nodes.items(), fixed.items())}
        cuts = {Ref('new', target): {target} for target in selected}
        reached = {}
        for ref in TopologicalSorter(graph).static_order():
            reached[ref] = cuts.get(ref, set()).union(*(reached[parent] for parent in graph.get(ref, ())))
        return [
            {'target': option['target'],
             'new_inputs': sorted(set().union(*(reached.get(self.old(n), ()) for n in option['inputs'])))}
            for option in options
        ]
    def emit(self,selected,chosen):
        if {o['target'] for o in chosen}!=set(selected):raise ValueError('component must replace every selected root')
        fixed,_,_,_=self.fixed(selected);nodes=dict(fixed)
        for o in chosen:
            if o['kind']=='const':node=Node('buf',(Ref('constant',o['value']),))
            else:node=Node(o['kind'],tuple(self.old(n) for n in o['inputs']))
            nodes[Ref('new',o['target'])]=node
        options={o['target']:o for o in chosen};used={logical(n) for n in self.g1.net_names.values()};wires=[];body=[];imports={};cache={};visiting=set()
        def fresh():
            name='netx_component_'+str(len(used))
            while name in used:name+='x'
            used.add(name);wires.append(name);return name
        def gate(kind,name,args):body.append(kind+' g'+str(len(body))+'('+','.join(vid(n) if n not in ("1'b0","1'b1") else n for n in [name]+args)+');')
        for n in self.targets:
            pending=[(Ref('new',n),False)]
            while pending:
                r,ready=pending.pop()
                if r in cache:continue
                if r.space=='constant':cache[r]="1'b"+str(r.net);continue
                if r.space=='old':
                    name=logical(self.g1.net_names[r.net])+('_in' if r.net in self.targets else '')
                    if name in {logical(self.g1.net_names[n]) for n in self.targets}:raise ValueError('component input namespace collision')
                    if name in imports and imports[name]!=r.net:raise ValueError('ambiguous component import')
                    imports[name]=r.net;cache[r]=name;continue
                node=nodes[r]
                if not ready:
                    if r in visiting:raise ValueError('cyclic patch component')
                    visiting.add(r);pending.append((r,True));pending.extend((a,False) for a in reversed(node.inputs));continue
                args=[cache[a] for a in node.inputs]
                if r.space=='new' and r.net in options:
                    for i,inv in enumerate(options[r.net]['inverted']):
                        if inv:name=fresh();gate('not',name,[args[i]]);args[i]=name
                name=logical(self.g1.net_names[r.net]) if r.space=='new' else fresh();gate(node.kind,name,args);visiting.remove(r);cache[r]=name
        outputs=[logical(self.g1.net_names[n]) for n in self.targets];lines=['module top_eco('+','.join(vid(n) for n in outputs+list(imports))+');']
        lines+=['output '+vid(n)+';' for n in outputs]+['input '+vid(n)+';' for n in imports]+['wire '+vid(n)+';' for n in wires]
        text='\n'.join(lines+body+['endmodule'])+'\n';composed,mapping=apply(self.g1,text,return_mapping=True);parsed=parse_verilog_netlist(text)
        if any(mapping[w.bits[0]]!=imports[logical(w.name)] for w in parsed.in_words):raise ValueError('component physical import mismatch')
        return text,composed


def settings(sink,selected,options,fixed_imports,fixed_constants,max_extra=None):
    choices=[sink.new_var() for _ in options];groups={n:[] for n in selected};costs={}
    for option,var in zip(options,choices):
        groups[option['target']].append(var)
        keys=[('input',n) for n in option['inputs'] if n not in fixed_imports]
        if option['kind']=='const' and option['value'] not in fixed_constants:keys.append(('constant',option['value']))
        if len(option['inputs'])==2:keys.append(('binary',option['target']))
        for key in keys:costs.setdefault(key,[]).append(var)
    for variables in groups.values():sink.add(variables);_atmost(sink,variables,1)
    flags=[]
    for variables in costs.values():v=sink.new_var();sink.gate_or(v,variables);flags.append(v)
    bounds={}
    if max_extra is not None:
        counts=_prefix(sink,flags,max_extra+1);bounds={k:(-counts[k] if k<len(counts) else None) for k in range(max_extra+1)}
    return choices,bounds


def _constrain_acyclic_choices(cnf, program, selected, options, choices):
    # The retained graph is acyclic with selected roots disconnected. Every
    # remaining cycle must traverse one or more of the projected edges.
    projected = program.cut_dependencies(selected, options)
    enabled = cnf.new_var()
    cnf.set_const(enabled, True)
    result = new_orders(cnf, selected, projected, choices, dict.fromkeys(selected, enabled))
    if result['edges_encoded'] != result['edges_total']:
        raise ValueError('component cycle projection exceeded the order bound')
    return result['edges_encoded']


def pools(program,selected,support_cap,family):
    nl=program.g1;drivers=nl.driver_map();_,fixed_imports,_,_=program.fixed(selected);options=[]
    for t in selected:
        cone,_=program.patch.fanin_cone([program.roots[t]])
        dep=[program.inputs[w.bits[0]] for w in program.patch.in_words if w.bits[0] in cone]
        first=list(drivers[t].ins) if t in drivers else [];second=[n for p in first if p in drivers for n in drivers[p].ins]
        near=set([t]+first+second);neighbors=[]
        for word in nl.in_words:
            touch=[i for i,n in enumerate(word.bits) if n in near]
            if touch:neighbors.extend(n for i,n in sorted(enumerate(word.bits),key=lambda x:min(abs(x[0]-j) for j in touch)))
        pool=list(dict.fromkeys(n for n in [t]+dep+list(program.inputs.values())+sorted(fixed_imports)+first+second+neighbors+list(nl.pis) if n in nl.net_names and n not in (nl.const0,nl.const1)))[:support_cap]
        for v in (0,1):options.append({'target':t,'kind':'const','value':v,'inputs':[],'inverted':[]})
        for n in pool:
            for kind in ('buf','not'):options.append({'target':t,'kind':kind,'inputs':[n],'inverted':[False]})
        if family=='binary':
            for x,y in itertools.combinations(pool,2):
                for kind,ix,iy in _FAMILY:options.append({'target':t,'kind':kind,'inputs':[x,y],'inverted':[ix,iy]})
    return options


def groups(program,pool_cap,max_groups):
    score={n:sum(max(0,len(g.ins)-1) for g in program.patch.fanin_cone([program.roots[n]])[1])+max(0,len(program.patch.fanin_cone([program.roots[n]])[1])-1) for n in program.targets}
    considered=sorted(program.targets,key=lambda n:(-score[n],program.targets.index(n)))[:pool_cap];allowed=set(considered)
    # Small incumbent cut sets need coordinated replacements even when their
    # internal target names do not belong to one original port word.
    proposals=[tuple(considered)] if 1<len(considered)<=8 else []
    for word in program.g1.in_words+program.g1.out_words:
        ns=[n for n in word.bits if n in allowed]
        for i in range(0,len(ns),8):
            block=tuple(ns[i:i+8])
            if len(block)>1:proposals.append(block)
    proposals.extend((n,) for n in considered)
    proposals=list(dict.fromkeys(proposals));proposals.sort(key=lambda g:(-sum(score[n] for n in g),-len(g),g))
    return proposals[:max_groups],len(proposals)


def propose(case,text,*,pool_cap=32,support_cap=8,max_groups=8,max_iterations=128,budget_s=10.,family='binary',target_names=None):
    for name,value,cap in [('pool_cap',pool_cap,64),('support_cap',support_cap,16),('max_groups',max_groups,8),('max_iterations',max_iterations,256)]:
        if type(value) is not int or not 1<=value<=cap:raise ValueError(name+' outside configured bounds')
    if family not in ('unary','binary') or type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not 0<budget_s<=1800:raise ValueError('invalid component family or budget')
    if target_names is not None and (type(target_names) is not list or not 1<=len(target_names)<=8 or any(type(n) is not str or not n or len(n)>4096 for n in target_names)):
        raise ValueError('component target_names must be1..8 incumbent output names')
    start=time.monotonic();deadline=start+budget_s;program=Program(case,text);old_cost=eco_patch_cost(text)['cost']
    if target_names is None:planned,total=groups(program,pool_cap,max_groups)
    else:
        lookup={logical(program.g1.net_names[n]):n for n in program.targets};requested=[logical(n) for n in target_names]
        if len(set(requested))!=len(requested) or set(requested)-set(lookup):raise ValueError('component targets must be unique existing incumbent outputs')
        planned,total=[tuple(lookup[n] for n in requested)],1
    history=[];queries=0
    def finish(candidate=None,reason=None):
        return {'ok':candidate is not None,'status':'candidate' if candidate else 'unknown','candidates':[candidate] if candidate else [],'method':'full-output incumbent component CEGIS with typed old/new/patch references','incumbent_cost':old_cost,'incumbent_targets':len(program.targets),'groups_total':total,'groups_planned':len(planned),'group_selection':'explicit-incumbent-outputs' if target_names is not None else 'bounded-automatic','groups':history,'queries':queries,'seconds':time.monotonic()-start,'reason':reason,'scope':'bounded one-gate-per-selected-root library, fixed retained patch, exact measured full cost; candidate still needs independent graph and raw-source proof; no global optimality claim'}
    for selected in planned:
        if time.monotonic()>=deadline:return finish(reason='component budget exhausted')
        fixed,imports,constants,base=program.fixed(selected);extra=old_cost-1-base;row={'selected_targets':list(selected),'fixed_cost':base,'extra_cost_limit':extra,'history':[]};history.append(row)
        if extra<0:row['status']='fixed cost already too high';continue
        options=pools(program,selected,support_cap,family)
        extra=min(extra,len({n for o in options for n in o['inputs']})+2+len(selected))
        cnf=Cnf();lc,bounds=settings(cnf,selected,options,imports,constants,extra)
        row['cycle_dependency_edges'] = _constrain_acyclic_choices(cnf, program, selected, options, lc)
        learn=SatSolver(cnf)
        enc=Tseitin();names,ap,bp=_shared_pi(enc,case.g1,case.r2);vc,_=settings(enc.cnf,selected,options,imports,constants);output=program.encode(enc.cnf,selected,options,vc,ap);gold=enc.encode(case.r2,bp);bm={w.name:w for w in case.r2.out_words};diffs=[]
        for w in case.g1.out_words:
            for x,y in zip(w.bits,bm[w.name].bits):d=enc.cnf.new_var();enc.cnf.gate_xor2(d,output[x],gold[y]);diffs.append(d)
        different=enc.cnf.new_var();enc.cnf.gate_or(different,diffs);verify=SatSolver(enc.cnf);seen=set()
        def trace(values):
            key=tuple(sorted(values.items()))
            if key in seen:raise ValueError('component repeated counterexample')
            seen.add(key);pi={}
            for w in case.g1.in_words:
                for i,n in enumerate(w.bits):v=learn.new_var();learn.set_const(v,bool(values[w.name]>>i&1));pi[n]=v
            out=program.encode(learn,selected,options,lc,pi);expected=_values(case.r2,values)
            for w in case.g1.out_words:
                for i,n in enumerate(w.bits):learn.set_const(out[n],bool(expected[w.name][0]>>i&1))
        rng=np.random.default_rng(640221);seeds=[{w.name:0 for w in case.g1.in_words},{w.name:(1<<w.width)-1 for w in case.g1.in_words}]
        for _ in range(4):seeds.append({w.name:int.from_bytes(rng.bytes((w.width+7)//8),'little')&((1<<w.width)-1) for w in case.g1.in_words})
        for seed in seeds:
            if time.monotonic()>=deadline:return finish(reason='component budget exhausted during seeds')
            if tuple(sorted(seed.items())) not in seen:trace(seed)
        bound=0
        while bound<=extra and queries<max_iterations:
            if time.monotonic()>=deadline:return finish(reason='component budget exhausted')
            assumption=bounds[bound];ok=learn.solve([] if assumption is None else [assumption]);queries+=1
            if ok is False:bound+=1;continue
            if ok is None:return finish(reason='component learner unknown')
            mask=[learn.value(v) for v in lc];chosen=[o for o,on in zip(options,mask) if on];attempt={'query':queries,'full_cost_bound':base+bound,'repairs':chosen};row['history'].append(attempt)
            block=[-v if on else v for v,on in zip(lc,mask)]
            if program.cyclic(selected,chosen):
                raise ValueError('component cycle projection disagrees with the full typed graph')
            try:candidate,composed=program.emit(selected,chosen);cost=eco_patch_cost(candidate)['cost']
            except ValueError as exc:attempt['invalid']=str(exc)[:300];learn.add_clause(block);continue
            if cost>base+bound or cost>=old_cost:raise ValueError('component full cost encoding mismatch')
            ok=verify.solve([v if on else -v for v,on in zip(vc,mask)]+[different]);attempt['counterexample_found']=ok
            if ok is False:
                h=hashlib.sha256(candidate.encode()).hexdigest();return finish({'status':'candidate','patch_verilog':candidate,'cost':cost,'artifact_sha256':h,'selected_targets':list(selected),'program_check':'UNSAT full-output programmed miter, actual artifact unproved'})
            if ok is None:return finish(reason='component verifier unknown')
            values={w.name:sum(int(verify.value(names[w.name,i]))<<i for i in range(w.width)) for w in case.g1.in_words}
            if _values(composed,values)==_values(case.r2,values):raise ValueError('component counterexample disagrees with actual full patch replay')
            attempt.update(counterexample=values,resimulation_checked=True);trace(values)
        row['status']='bounded group exhausted'
        if queries>=max_iterations:return finish(reason='component query limit')
    return finish(reason='bounded component groups exhausted')
