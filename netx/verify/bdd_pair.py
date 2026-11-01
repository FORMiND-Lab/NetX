"""Bounded reduced ordered BDDs of actual Boolean word pairs.

The chosen variable order affects cost, never semantics. Only identical
canonical roots for every output bit prove equality over ALL independent PIs.
No expression, interpolation, sampled equality or previous fact is assumed.
"""
import math,time
from collections import Counter
import numpy as np
from netx.poly.adders import _snapshot,view_digest
from netx.circuit.sim import simulate


class Limit(ValueError):pass


class Store:
    def __init__(self,nvars,deadline,max_nodes,max_work,max_cache):
        self.nvars=nvars;self.deadline=deadline;self.max_nodes=max_nodes;self.max_work=max_work;self.max_cache=max_cache
        self.nodes=[None,None];self.unique={};self.cache={};self.work=0;self.cache_clears=0;self.hits=0;self.collections=0;self.allocated=0;self.peak_nodes=0;self.reclaimed=0
    def tick(self):
        self.work+=1
        if self.work>self.max_work:raise Limit('BDD work bound')
        if self.work%128==0 and time.monotonic()>=self.deadline:raise Limit('BDD deadline')
    def level(self,node):return self.nvars if node<2 else self.nodes[node][0]
    def mk(self,var,lo,hi):
        self.tick()
        if not 0<=var<self.nvars or min(lo,hi)<0 or max(lo,hi)>=len(self.nodes):raise ValueError('invalid BDD edge')
        if lo==hi:return lo
        if min(self.level(lo),self.level(hi))<=var:raise ValueError('unordered BDD child')
        key=(var,lo,hi)
        if key in self.unique:return self.unique[key]
        if len(self.nodes)-2>=self.max_nodes:raise Limit('BDD node bound')
        node=len(self.nodes);self.nodes.append(key);self.unique[key]=node
        self.allocated+=1;self.peak_nodes=max(self.peak_nodes,len(self.nodes)-2);return node
    def apply(self,op,a,b):
        self.tick()
        if op not in ('and','or','xor'):raise ValueError('invalid BDD operator')
        if a>b:a,b=b,a
        if a==b:return 0 if op=='xor' else a
        if a==0:return 0 if op=='and' else b
        if a==1 and op=='and':return b
        if a==1 and op=='or':return 1
        if b<2:
            return int((bool(a) and bool(b)) if op=='and' else (bool(a) or bool(b)) if op=='or' else bool(a)^bool(b))
        key=(op,a,b)
        if key in self.cache:self.hits+=1;return self.cache[key]
        var=min(self.level(a),self.level(b))
        al,ah=self.nodes[a][1:] if self.level(a)==var else (a,a)
        bl,bh=self.nodes[b][1:] if self.level(b)==var else (b,b)
        result=self.mk(var,self.apply(op,al,bl),self.apply(op,ah,bh))
        if self.max_cache:
            if len(self.cache)>=self.max_cache:self.cache.clear();self.cache_clears+=1
            self.cache[key]=result
        return result

    def collect(self,roots):
        # Called only between complete gate applications; no recursive apply
        # frame or borrowed root ID can survive compaction.
        self.tick()
        if time.monotonic()>=self.deadline:raise Limit('BDD GC deadline')
        live=set();todo=list(roots.values())
        while todo:
            node=todo.pop();self.tick()
            if node<2 or node in live:continue
            live.add(node);todo.extend(self.nodes[node][1:])
        nodes=[None,None];unique={};mapping={0:0,1:1}
        for old in sorted(live):
            self.tick();var,lo,hi=self.nodes[old]
            # Child IDs are older than every newly-created parent ID.
            key=(var,mapping[lo],mapping[hi]);node=len(nodes)
            if key in unique or key[1]==key[2]:raise ValueError('noncanonical live BDD')
            nodes.append(key);unique[key]=node;mapping[old]=node
        remapped={net:mapping[root] for net,root in roots.items()}
        self.reclaimed+=len(self.nodes)-len(nodes)
        self.nodes=nodes;self.unique=unique;self.cache.clear()
        self.cache_clears+=1;self.collections+=1
        if time.monotonic()>=self.deadline:raise Limit('BDD GC deadline')
        return remapped


def variable_order(n,mode):
    if mode=='word-blocks':return list(n.pis)
    bit_info={b:(wi,i,w.width) for wi,w in enumerate(n.in_words) for i,b in enumerate(w.bits)}
    if mode=='bit-columns':return sorted(n.pis,key=lambda b:(bit_info[b][1],bit_info[b][0]))
    if mode!='control-first-output-support':raise ValueError('unknown BDD ordering')
    # Structural support is an over-approximation, used only for ordering.
    position={b:i for i,b in enumerate(n.pis)};supports={b:1<<i for b,i in position.items()}
    for c in (n.const0,n.const1):
        if c is not None:supports[c]=0
    for g in n.topo_gates():
        value=0
        for b in g.ins:value|=supports[b]
        supports[g.out]=value
    first=[max(w.width for w in n.out_words)]*len(n.pis)
    for word in n.out_words:
        for i,bit in enumerate(word.bits):
            mask=supports[bit]
            while mask:
                low=mask&-mask;j=low.bit_length()-1;first[j]=min(first[j],i);mask^=low
    chosen=[];count=0
    for _,word in sorted(enumerate(n.in_words),key=lambda item:(item[1].width,item[0])):
        if word.width<=9 and count+word.width<=14:chosen.extend(word.bits);count+=word.width
    control=set(chosen)
    return chosen+sorted((b for b in n.pis if b not in control),key=lambda b:(first[position[b]],bit_info[b][1],bit_info[b][0]))


def paired_gate_order(n):
    # Alternating complete output-bit cones only changes gate lifetimes.
    drivers=n.driver_map();done=set();order=[]
    for a,b in zip(n.out_words[0].bits,n.out_words[1].bits):
        for root in (a,b):
            todo=[(root,False)]
            while todo:
                bit,ready=todo.pop()
                if bit in done or bit not in drivers:continue
                gate=drivers[bit]
                if ready:done.add(bit);order.append(gate)
                else:
                    todo.append((bit,True))
                    todo.extend((child,False) for child in reversed(gate.ins) if child not in done)
    return order


def prove_pair(nl,timeout=30,*,order='control-first-output-support',max_nodes=500000,max_work=20000000,max_cache=250000,gc_fraction=0.5):
    started=time.monotonic();r={'status':'unknown','method':'exact-actual-pair-interleaved-gc-reduced-ordered-bdd','counterexample':None,
        'scope':'Every independent input bit of this exact supplied graph; both complete output words. Free-cut differences do not refute the complete artifact.'}
    if type(timeout) not in (int,float) or not math.isfinite(timeout) or timeout<=0:raise ValueError('positive finite BDD budget required')
    if any(type(v) is not int or v<0 for v in [max_nodes,max_work,max_cache]):raise ValueError('nonnegative integer BDD limits required')
    if max_nodes>1000000 or max_work>100000000 or max_cache>1000000:raise ValueError('BDD configuration exceeds supported bounds')
    if type(gc_fraction) not in (int,float) or not math.isfinite(gc_fraction) or not 0<gc_fraction<=1:raise ValueError('GC fraction must be in (0,1]')
    deadline=started+timeout;store=None
    try:
        n=_snapshot(nl)
        if len(n.out_words)!=2 or n.out_words[0].width!=n.out_words[1].width:raise ValueError('requires two complete equal-width output words')
        if len(n.pis)>256 or len(n.gates)>20000:raise Limit('BDD graph/input bound')
        ordered=variable_order(n,order) if isinstance(order,str) else list(order)
        if len(ordered)!=len(n.pis) or set(ordered)!=set(n.pis):raise ValueError('BDD variable order must cover every PI exactly once')
        rank={b:i for i,b in enumerate(ordered)};store=Store(len(ordered),deadline,max_nodes,max_work,max_cache)
        roots={b:store.mk(rank[b],0,1) for b in n.pis}
        if n.const0 is not None:roots[n.const0]=0
        if n.const1 is not None:roots[n.const1]=1
        r.update(view_digest=view_digest(n),input_bits=len(n.pis),order=order if isinstance(order,str) else 'explicit',variable_order=ordered,
            max_nodes=max_nodes,max_work=max_work,max_cache=max_cache,processed_gates=0)
        gates=paired_gate_order(n);uses=Counter(n.pos)
        for gate in gates:uses.update(gate.ins)
        roots={bit:root for bit,root in roots.items() if uses[bit]}
        threshold=max(1,int(max_nodes*gc_fraction));next_gc=threshold
        output_pairs=list(zip(n.out_words[0].bits,n.out_words[1].bits));matched=set()
        def release_equal_outputs():
            for i,(a,b) in enumerate(output_pairs):
                if i in matched or a not in roots or b not in roots or roots[a]!=roots[b]:continue
                matched.add(i)
                for bit in (a,b):
                    uses[bit]-=1
                    if not uses[bit]:roots.pop(bit,None)
        release_equal_outputs()
        for g in gates:
            if r['processed_gates']%64==0 and time.monotonic()>=deadline:raise Limit('BDD deadline')
            ins=[roots[b] for b in g.ins];op={'nand':'and','nor':'or','xnor':'xor'}.get(g.kind,g.kind)
            value=ins[0]
            if op not in ('buf','not'):
                for b in ins[1:]:value=store.apply(op,value,b)
            if g.kind in ('not','nand','nor','xnor'):value=store.apply('xor',value,1)
            roots[g.out]=value;r['processed_gates']+=1
            for bit in g.ins:
                uses[bit]-=1
                if not uses[bit]:roots.pop(bit,None)
            if not uses[g.out]:roots.pop(g.out,None)
            release_equal_outputs()
            if len(store.nodes)-2>=next_gc:
                roots=store.collect(roots)
                # Avoid collecting after every gate when most nodes stay live.
                next_gc=max(threshold,(len(store.nodes)-2)+max(1,max_nodes//10))
        wrong=next((i for i in range(len(output_pairs)) if i not in matched),None)
        if time.monotonic()>=deadline:raise Limit('BDD deadline')
        if wrong is None:r.update(status='proved',compared_output_bits=n.out_words[0].width)
        else:
            an,bn=output_pairs[wrong];a,b=roots[an],roots[bn];assignment={}
            while a>=2 or b>=2:
                var=min(store.level(a),store.level(b))
                al,ah=store.nodes[a][1:] if store.level(a)==var else (a,a)
                bl,bh=store.nodes[b][1:] if store.level(b)==var else (b,b)
                if al!=bl:assignment[var]=0;a,b=al,bl
                else:assignment[var]=1;a,b=ah,bh
            assert a!=b
            raw={w.name:sum(assignment.get(rank[b],0)<<i for i,b in enumerate(w.bits)) for w in n.in_words}
            values=simulate(n,{b:np.array([assignment.get(rank[b],0)],dtype=np.uint64) for b in n.pis},1)
            observed=[sum((int(values[b][0])&1)<<i for i,b in enumerate(w.bits)) for w in n.out_words]
            if observed[0]==observed[1]:raise ValueError('BDD separating input does not replay on actual graph')
            r.update(status='refuted',counterexample=raw,counterexample_outputs=observed,first_different_output_bit=wrong)
    except (ValueError,KeyError,TypeError,RecursionError,MemoryError) as exc:
        r.update(status='unknown',reason=type(exc).__name__+': '+str(exc))
    if store:r.update(nodes=len(store.nodes)-2,work=store.work,cache_entries=len(store.cache),cache_clears=store.cache_clears,cache_hits=store.hits,collections=store.collections,allocated=store.allocated,peak_nodes=store.peak_nodes,reclaimed=store.reclaimed)
    if time.monotonic()>=deadline:r.update(status='unknown',reason='Late BDD result')
    r['seconds']=time.monotonic()-started;return r
