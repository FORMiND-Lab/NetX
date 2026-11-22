"""Bounded Boolean template DAGs for all-fanout ECO candidate libraries.

Old references read retained drivers; actual references follow selected new
values or unselected original values. Hash-consing shares material
logic across selected functions; cost keys exactly count the emitted primitive
patch, including shared supports and constants. This module admits no proof.
"""
from functools import lru_cache
from .functional import vid
from .patch_artifact import apply,logical
from .joint_resubstitution import _gate
from .constant_repair import _atmost
from ..domain.patch_cost import eco_patch_cost


def neg(expr):
    if expr[0]=='const':return ('const',1-expr[1])
    if expr[0]=='not':return expr[1]
    return ('not',expr)


def operation(kind,args):
    args=list(args)
    if kind in ('buf','not'):return args[0] if kind=='buf' else neg(args[0])
    invert=kind in ('nand','nor','xnor');kind={'nand':'and','nor':'or','xnor':'xor'}.get(kind,kind)
    if kind not in ('and','or','xor'):raise ValueError('unsupported template primitive')
    if kind in ('and','or'):
        absorbing=int(kind=='or');identity=1-absorbing
        if ('const',absorbing) in args:return ('const',absorbing^invert)
        args=[a for a in args if a!=('const',identity)];args=sorted(set(args),key=repr)
        if any(neg(a) in args for a in args):return ('const',absorbing^invert)
        result=('const',identity) if not args else args[0] if len(args)==1 else (kind,*args)
    else:
        parity=0;present=set()
        for a in args:
            if a[0]=='const':parity^=a[1];continue
            if a[0]=='not':a=a[1];parity^=1
            if a in present:present.remove(a)
            else:present.add(a)
        args=sorted(present,key=repr);result=('const',0) if not args else args[0] if len(args)==1 else ('xor',*args)
        if parity:result=neg(result)
    return neg(result) if invert else result


def _features(expr):
    found=set();todo=[expr]
    while todo:
        e=todo.pop()
        if e in found:continue
        found.add(e)
        if e[0] not in ('var','const'):todo.extend(e[1:])
    return found


def _rank(expr):
    fs=_features(expr)
    return (sum(1 if e[0] in ('var','const') else len(e)-2 for e in fs),len(fs),repr(expr))


@lru_cache(maxsize=4096)
def truth_template(table,k):
    """Exact <=4-leaf truth table -> deterministic finite template portfolio.

    Dynamic Shannon decomposition tries every pivot with XOR/complement and
    constant reductions. Direct phased AND/OR/XOR and ANF forms are included.
    Minimum standalone cost is a heuristic for later jointly shared cost.
    """
    if type(k) is not int or not 0<=k<=4 or type(table) is not int or not 0<=table<(1<<(1<<k)):raise ValueError('bounded truth table required')
    cache={}
    def build(t,variables):
        key=t,variables
        if key in cache:return cache[key]
        n=len(variables);full=(1<<(1<<n))-1
        if t in (0,full):result=('const',int(bool(t)));cache[key]=result;return result
        candidates=[]
        for pivot,var in enumerate(variables):
            remaining=variables[:pivot]+variables[pivot+1:]
            def cofactor(value):
                return sum(((t>>((v&((1<<pivot)-1))|((v>>pivot)<<(pivot+1))|(value<<pivot)))&1)<<v for v in range(1<<(n-1)))
            lo=build(cofactor(0),remaining);hi=build(cofactor(1),remaining);x=('var',var)
            if lo==hi:e=lo
            elif hi==neg(lo):e=operation('xor',[x,lo])
            else:e=operation('or',[operation('and',[neg(x),lo]),operation('and',[x,hi])])
            candidates.append(e)
        for kind in ('and','or','xor'):
            for phase in range(1<<n):
                values=[]
                for v in range(1<<n):
                    bits=[((v>>i)&1)^((phase>>i)&1) for i in range(n)]
                    values.append(int(all(bits) if kind=='and' else any(bits) if kind=='or' else sum(bits)%2))
                raw=sum(bit<<v for v,bit in enumerate(values))
                if raw==t or raw^full==t:
                    e=operation(kind,[neg(('var',var)) if phase>>i&1 else ('var',var) for i,var in enumerate(variables)])
                    candidates.append(e if raw==t else neg(e))
        coeff=[t>>v&1 for v in range(1<<n)]
        for i in range(n):
            for v in range(1<<n):
                if v>>i&1:coeff[v]^=coeff[v^(1<<i)]
        candidates.append(operation('xor',[operation('and',[('var',variables[i]) for i in range(n) if v>>i&1]) for v,on in enumerate(coeff) if on]))
        result=min(candidates,key=_rank);cache[key]=result;return result
    return build(table,tuple(range(k)))


class Library:
    def __init__(self,node_limit=32768):self.nodes=[];self.unique={};self.node_limit=node_limit
    def gate(self,kind,args):
        # Reuse the exact reductions without expanding already hashed DAGs.
        def atom(ref):
            if ref[0]=='const':return ref
            if ref[0]=='node' and self.nodes[ref[1]][0]=='not':return neg(atom(self.nodes[ref[1]][1][0]))
            return ('ref',ref)
        expr=operation(kind,[atom(r) for r in args])
        def material(e):
            if e[0]=='ref':return e[1]
            if e[0]=='const':return ('const',e[1])
            ins=tuple(material(a) for a in e[1:]);key=e[0],ins
            # Push double inversion/constant inversion through node references.
            if key[0]=='not':
                arg=ins[0]
                if arg[0]=='const':return ('const',1-arg[1])
                if arg[0]=='node' and self.nodes[arg[1]][0]=='not':return self.nodes[arg[1]][1][0]
            if key not in self.unique:
                if len(self.nodes)>=self.node_limit:raise ValueError('template DAG node bound')
                self.unique[key]=len(self.nodes);self.nodes.append(key)
            return ('node',self.unique[key])
        return material(expr)
    def invert(self,ref):return self.gate('not',[ref])
    def instantiate(self,expr,variables):
        if expr[0]=='var':return variables[expr[1]]
        if expr[0]=='const':return ('const',expr[1])
        return self.gate(expr[0],[self.instantiate(a,variables) for a in expr[1:]])
    def describe(self,target,root):
        supports=set();new=set();constants=set();nodes=set();todo=[root]
        while todo:
            ref=todo.pop();kind,n=ref
            if kind=='old':supports.add(n)
            elif kind=='new':new.add(n)
            elif kind=='const':constants.add(n)
            elif kind=='node':
                if n in nodes:continue
                nodes.add(n);todo.extend(self.nodes[n][1])
            else:raise ValueError('unknown template reference')
        return {'target':target,'root':root,'inputs':sorted(supports|new),'old_inputs':sorted(supports),'new_inputs':sorted(new),'constants':sorted(constants),'nodes':sorted(nodes)}
    def cost_keys(self,option):
        keys=[(('support',n),1) for n in option.get('old_inputs',option['inputs'])]+[(('constant',v),1) for v in option['constants']]
        keys += [(('gate',n),len(self.nodes[n][1])-1) for n in option['nodes'] if len(self.nodes[n][1])>1]
        return keys
    def cost(self,options):
        selected={o['target'] for o in options};features={key:weight for option in options for key,weight in self.cost_keys(option)}
        for option in options:
            for n in option.get('new_inputs',[]):
                if n not in selected:features['support',n]=1
        return sum(features.values())
    def closed_copy(self,revised,root,frontier,*,node_cap=64):
        drivers=revised.driver_map();todo=[(root,False)];cache=dict(frontier);visited=set()
        while todo:
            bit,ready=todo.pop()
            if bit in cache:continue
            if bit in (revised.const0,revised.const1):cache[bit]=('const',int(bit==revised.const1));continue
            if bit not in drivers:raise ValueError('cut not structurally closed')
            g=drivers[bit]
            if not ready:
                visited.add(bit)
                if len(visited)>node_cap:raise ValueError('copied template node bound')
                todo.append((bit,True));todo.extend((n,False) for n in reversed(g.ins));continue
            cache[bit]=self.gate(g.kind,[cache[n] for n in g.ins])
        return cache[root]


def totalizer(cnf,literals,cap,*,check=lambda:None):
    """Forward bounded totalizer; negative RHS[k] enforces sum <=k.

    RHS need not be an exact count observation. Every true input-count forces
    the corresponding flag, and an extension exists at the minimum flags.
    Repeated literals count repeated integer weights.
    """
    check()
    if not literals:return []
    if len(literals)==1:return list(literals)
    middle=len(literals)//2;left=totalizer(cnf,literals[:middle],cap,check=check);right=totalizer(cnf,literals[middle:],cap,check=check);out=[cnf.new_var() for _ in range(min(cap,len(left)+len(right)))]
    for i,a in enumerate(left,1):
        if i<=len(out):cnf.add([-a,out[i-1]])
        for j,b in enumerate(right,1):
            if i+j<=len(out):cnf.add([-a,-b,out[i+j-1]])
    for j,b in enumerate(right,1):
        if j<=len(out):cnf.add([-b,out[j-1]])
    return out


def settings(cnf,targets,options,library,max_targets=None,max_cost=None,*,check=lambda:None):
    choices=[cnf.new_var() for _ in options];groups={t:[] for t in targets};features={}
    for option,v in zip(options,choices):
        check()
        groups[option['target']].append(v)
        for key,weight in library.cost_keys(option):features.setdefault(key,[weight,[]])[1].append(v)
    selected={}
    for target,vs in groups.items():_atmost(cnf,vs,1);flag=cnf.new_var();cnf.gate_or(flag,vs);selected[target]=flag
    if max_targets is not None and max_targets<len(targets):
        flags=totalizer(cnf,list(selected.values()),max_targets+1,check=check);cnf.add([-flags[max_targets]])
    bounds={}
    if max_cost is not None:
        costs=[]
        new_groups={}
        for option,v in zip(options,choices):
            for n in option.get('new_inputs',[]):new_groups.setdefault(n,[]).append(v)
        for n,vs in new_groups.items():
            used=cnf.new_var();cnf.gate_or(used,vs)
            if n in selected:needed=cnf.new_var();cnf.gate_and(needed,[used,-selected[n]])
            else:needed=used
            features.setdefault(('support',n),[1,[]])[1].append(needed)
        for weight,vs in features.values():flag=cnf.new_var();cnf.gate_or(flag,vs);costs.extend([flag]*weight)
        flags=totalizer(cnf,costs,max_cost+1,check=check);bounds={k:-flags[k] if k<len(flags) else None for k in range(1,max_cost+1)}
    return choices,selected,bounds


def encode(sink,nl,targets,options,library,choices,selected,inputs,*,check=lambda:None):
    old={n:inputs[n] if n in inputs else sink.new_var() for n in range(nl.n_nets)}
    for n,v in [(nl.const0,False),(nl.const1,True)]:
        if n is not None:sink.set_const(old[n],v)
    actual=dict(old);actual.update({t:sink.new_var() for t in targets})
    for i,g in enumerate(nl.gates):
        if i%128==0:check()
        _gate(sink,g.kind,old[g.out],[actual[n] for n in g.ins])
    for target,v in selected.items():sink.add([v,-actual[target],old[target]]);sink.add([v,actual[target],-old[target]])
    values={};constants={}
    def value(ref):
        kind,n=ref
        if kind=='old':return old[n]
        if kind=='new':return actual[n]
        if kind=='node':return values[n]
        if n not in constants:z=sink.new_var();sink.set_const(z,bool(n));constants[n]=z
        return constants[n]
    for n in sorted({n for option in options for n in option['nodes']}):
        if n%128==0:check()
        kind,args=library.nodes[n];z=sink.new_var();_gate(sink,kind,z,[value(r) for r in args]);values[n]=z
    for option,v in zip(options,choices):
        z=value(option['root']);out=actual[option['target']];sink.add([-v,-out,z]);sink.add([-v,out,-z])
    return actual


def emit(nl,chosen,library):
    outputs={o['target']:logical(nl.net_names[o['target']]) for o in chosen}
    if len(outputs)!=len(chosen) or len(set(outputs.values()))!=len(outputs):raise ValueError('ambiguous template targets')
    imports={};reserved={logical(n) for n in nl.net_names.values()}|set(outputs.values());reserved|={n+'_in' for n in outputs.values()};internals={};body=[]
    def source(ref):
        kind,n=ref
        if kind=='const':return "1'b"+str(n)
        if kind=='node':return internals[n]
        if kind=='new' and n in outputs:return outputs[n]
        name=logical(nl.net_names[n])+('_in' if n in outputs else '')
        if name in outputs.values() or name in imports and imports[name]!=n:raise ValueError('template old-driver namespace collision')
        imports[name]=n;return name
    def gate(kind,out,args):
        quote=lambda s:s if s in ("1'b0","1'b1") else vid(s)
        body.append(kind+'('+','.join(quote(x) for x in [out]+args)+');')
    for n in sorted({n for option in chosen for n in option['nodes']}):
        name='netx_cut_'+str(n)
        while name in reserved:name+='x'
        reserved.add(name);internals[n]=name;kind,args=library.nodes[n];gate(kind,name,[source(r) for r in args])
    for option in chosen:gate('buf',outputs[option['target']],[source(option['root'])])
    ports=list(outputs.values())+list(imports);lines=['module top_eco('+','.join(vid(n) for n in ports)+');']
    lines += ['output '+vid(n)+';' for n in outputs.values()]+['input '+vid(n)+';' for n in imports]+['wire '+vid(n)+';' for n in internals.values()]
    text='\n'.join(lines+body+['endmodule'])+'\n';cost=eco_patch_cost(text)['cost']
    if cost!=library.cost(chosen):raise ValueError('DAG feature cost differs from actual patch cost')
    applied,mapping=apply(nl,text,return_mapping=True)
    return text,applied,cost
