"""Bounded reduced ordered BDDs of actual Boolean word pairs.

The chosen variable order affects cost, never semantics. Only identical
canonical roots for every output bit prove equality over ALL independent PIs.
No expression, interpolation, sampled equality or previous fact is assumed.
"""
import math,time
from collections import Counter, defaultdict
import numpy as np
from netx.poly.adders import _snapshot,view_digest
from netx.circuit.sim import simulate


class Limit(ValueError):pass


class NodeLimit(Limit):pass


class Store:
    """Canonical nodes with a complemented bit in each reference.

    References 0 and 1 are terminals. Every stored node has a regular low
    edge. The low-edge phase is factored into the returned reference, which
    permits a function and its complement to share one node.
    """

    def __init__(self,nvars,deadline,max_nodes,max_work,max_cache):
        self.nvars=nvars;self.deadline=deadline;self.max_nodes=max_nodes;self.max_work=max_work;self.max_cache=max_cache
        self.nodes=[None];self.unique={};self.cache={};self.work=0;self.cache_clears=0;self.hits=0;self.collections=0;self.allocated=0;self.peak_nodes=0;self.reclaimed=0
    @property
    def node_count(self):
        return len(self.nodes)-1

    def tick(self):
        self.work+=1
        if self.work>self.max_work:raise Limit('BDD work bound')
        if self.work%128==0 and time.monotonic()>=self.deadline:raise Limit('BDD deadline')
    def level(self,ref):
        return self.nvars if ref<2 else self.nodes[ref>>1][0]

    def children(self,ref):
        _,lo,hi=self.nodes[ref>>1]
        phase=ref&1
        return lo^phase,hi^phase

    def mk(self,var,lo,hi):
        if not 0<=var<self.nvars or min(lo,hi)<0 or (max(lo,hi)>>1)>=len(self.nodes):raise ValueError('invalid BDD edge')
        if lo!=hi and min(self.level(lo),self.level(hi))<=var:raise ValueError('unordered BDD child')
        return self._intern(var,lo,hi)

    def _intern(self,var,lo,hi):
        """Intern children already known to be below the selected variable."""
        self.tick()
        if lo==hi:return lo
        phase=lo&1
        key=(var,lo^phase,hi^phase)
        ref=self.unique.get(key)
        if ref is None:
            count=len(self.nodes)
            if count>self.max_nodes:raise NodeLimit('BDD node bound')
            ref=count<<1
            self.nodes.append(key)
            self.unique[key]=ref
            self.allocated+=1
            if count>self.peak_nodes:self.peak_nodes=count
        return ref^phase

    def apply(self,op,a,b):
        if op=='or':
            return self.apply('and',a^1,b^1)^1
        self.tick()
        phase=0
        if op=='xor':
            phase=(a^b)&1
            a&=~1
            b&=~1
        elif op!='and':
            raise ValueError('invalid BDD operator')
        if a>b:a,b=b,a
        if a==b:return phase if op=='xor' else a
        if a==0:return 0 if op=='and' else b^phase
        if a==1:return b
        if (a^b)==1:return 0
        key=(op,a,b)
        cached=self.cache.get(key)
        if cached is not None:
            self.hits+=1
            return cached^phase
        # Terminal shortcuts above leave two valid nonterminal references.
        # Splitting at their earliest level leaves only later variables, so
        # the recursively constructed children need no second order check.
        a_level,al,ah=self.nodes[a>>1]
        b_level,bl,bh=self.nodes[b>>1]
        var=min(a_level,b_level)
        al,ah=(al^(a&1),ah^(a&1)) if a_level==var else (a,a)
        bl,bh=(bl^(b&1),bh^(b&1)) if b_level==var else (b,b)
        result=self._intern(var,self.apply(op,al,bl),self.apply(op,ah,bh))
        if self.max_cache:
            if len(self.cache)>=self.max_cache:self.cache.clear();self.cache_clears+=1
            self.cache[key]=result
        return result^phase

    def collect(self,roots):
        # Called only between complete gate applications; no recursive apply
        # frame or borrowed root ID can survive compaction.
        self.tick()
        if time.monotonic()>=self.deadline:raise Limit('BDD GC deadline')
        live=set();todo=[ref>>1 for ref in roots.values()]
        while todo:
            node=todo.pop();self.tick()
            if not node or node in live:continue
            live.add(node)
            _,lo,hi=self.nodes[node]
            todo.extend((lo>>1,hi>>1))
        nodes=[None];unique={};mapping={0:0}
        def remap(ref):
            return (mapping[ref>>1]<<1)|(ref&1)
        for old in sorted(live):
            self.tick();var,lo,hi=self.nodes[old]
            # Child IDs are older than every newly-created parent ID.
            key=(var,remap(lo),remap(hi));node=len(nodes)
            if key in unique or key[1]==key[2]:raise ValueError('noncanonical live BDD')
            nodes.append(key);unique[key]=node<<1;mapping[old]=node
        remapped={net:remap(root) for net,root in roots.items()}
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


def _gate_value(store, gate, roots):
    inputs = [roots[bit] for bit in gate.ins]
    op = {'nand':'and','nor':'or','xnor':'xor'}.get(gate.kind,gate.kind)
    value = inputs[0]
    if op not in ('buf','not'):
        for other in inputs[1:]:
            value = store.apply(op,value,other)
    return value ^ (gate.kind in ('not','nand','nor','xnor'))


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
            node_encoding='regular-low-complemented-edges',
            max_nodes=max_nodes,max_work=max_work,max_cache=max_cache,gc_fraction=gc_fraction,
            processed_gates=0,node_limit_retries=0)
        gates=paired_gate_order(n);uses=Counter(n.pos)
        for gate in gates:uses.update(gate.ins)
        roots={bit:root for bit,root in roots.items() if uses[bit]}
        threshold=max(1,int(max_nodes*gc_fraction));next_gc=threshold
        output_pairs=list(zip(n.out_words[0].bits,n.out_words[1].bits));matched=set()
        pairs_by_signal=defaultdict(list)
        for i,(a,b) in enumerate(output_pairs):
            pairs_by_signal[a].append(i)
            if a!=b:pairs_by_signal[b].append(i)
        def release_equal_outputs(indices):
            for i in indices:
                a,b=output_pairs[i]
                if i in matched or a not in roots or b not in roots or roots[a]!=roots[b]:continue
                matched.add(i)
                for bit in (a,b):
                    uses[bit]-=1
                    if not uses[bit]:roots.pop(bit,None)
        release_equal_outputs(range(len(output_pairs)))
        for g in gates:
            if r['processed_gates']%64==0 and time.monotonic()>=deadline:raise Limit('BDD deadline')
            try:
                value = _gate_value(store,g,roots)
            except NodeLimit:
                # The interrupted apply left no active frames. Keep only
                # committed roots and recompute the whole gate once.
                before = store.reclaimed
                roots = store.collect(roots)
                if store.reclaimed == before:
                    raise
                r['node_limit_retries'] += 1
                value = _gate_value(store,g,roots)
            roots[g.out]=value;r['processed_gates']+=1
            for bit in g.ins:
                uses[bit]-=1
                if not uses[bit]:roots.pop(bit,None)
            if not uses[g.out]:roots.pop(g.out,None)
            release_equal_outputs(pairs_by_signal.get(g.out,()))
            if store.node_count>=next_gc:
                roots=store.collect(roots)
                # Avoid collecting after every gate when most nodes stay live.
                next_gc=max(threshold,store.node_count+max(1,max_nodes//10))
        wrong=next((i for i in range(len(output_pairs)) if i not in matched),None)
        if time.monotonic()>=deadline:raise Limit('BDD deadline')
        if wrong is None:r.update(status='proved',compared_output_bits=n.out_words[0].width)
        else:
            an,bn=output_pairs[wrong];a,b=roots[an],roots[bn];assignment={}
            while a>=2 or b>=2:
                var=min(store.level(a),store.level(b))
                al,ah=store.children(a) if store.level(a)==var else (a,a)
                bl,bh=store.children(b) if store.level(b)==var else (b,b)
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
    if store:r.update(nodes=store.node_count,work=store.work,cache_entries=len(store.cache),cache_clears=store.cache_clears,cache_hits=store.hits,collections=store.collections,allocated=store.allocated,peak_nodes=store.peak_nodes,reclaimed=store.reclaimed)
    if time.monotonic()>=deadline:r.update(status='unknown',reason='Late BDD result')
    r['seconds']=time.monotonic()-started;return r
