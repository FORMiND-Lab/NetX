"""Bounded NPN cut-guided all-fanout ECO proposals, never proof admission.

Both circuits are original inputs. Truth tables treat cut leaves independently;
phase/permutation certificates guide a beam of physical rewires. Raw-G1 matches
can change after simultaneous rewiring, so every proposal still needs complete
graph AND raw-source validation. This is not a full published-flow reproduction.
"""
from dataclasses import dataclass
from functools import lru_cache
from itertools import permutations
import copy,hashlib,heapq,math,time
from netx.circuit.netlist import Word
from netx.poly.adders import _snapshot
from netx.sat.structural_match import verified_matches
from netx.eco.iccad21 import vid,_forward_reachable
from netx.eco.patch_artifact import apply,logical
from netx.domain.patch_cost import eco_patch_cost


@dataclass(frozen=True)
class Cut:
    leaves: tuple
    table: int
    distance: int = 0


def mask(k):return (1<<(1<<k))-1


@lru_cache(maxsize=32768)
def expand(table,positions,k):
    return sum(((table>>sum(((value>>p)&1)<<i for i,p in enumerate(positions)))&1)<<value
               for value in range(1<<k))


def reduce_cut(leaves,table,distance):
    k=len(leaves);used=[]
    for i in range(k):
        if any(((table>>v)^(table>>(v^(1<<i))))&1 for v in range(1<<k)):used.append(i)
    reduced=tuple(leaves[i] for i in used)
    result=sum(((table>>sum(((v>>j)&1)<<i for j,i in enumerate(used)))&1)<<v for v in range(1<<len(used)))
    return Cut(reduced,result,distance)


@lru_cache(maxsize=8192)
def transform(table,perm,phase):
    k=len(perm)
    return sum(((table>>(sum(((v>>perm[i])&1)<<i for i in range(k))^phase))&1)<<v for v in range(1<<k))


@lru_cache(maxsize=4096)
def canonical(table,k):
    if type(k) is not int or not 0<=k<=4 or type(table) is not int or not 0<=table<=mask(k):raise ValueError('bounded NPN truth table required')
    return min(min(value,mask(k)^value) for perm in permutations(range(k)) for phase in range(1<<k)
               for value in [transform(table,perm,phase)])


@lru_cache(maxsize=1024)
def alignments(left,right,k):
    # left(z[perm[i]] XOR phase[i]) XOR output_phase == right(z).
    if canonical(left,k)!=canonical(right,k):return ()
    result=[]
    for perm in permutations(range(k)):
        for phase in range(1<<k):
            value=transform(left,perm,phase)
            if value==right:result.append((perm,phase,0))
            elif value^mask(k)==right:result.append((perm,phase,1))
    return tuple(result)


def enumerate_cuts(nl,cap=12,*,check=lambda:None,work_limit=500000):
    if type(cap) is not int or not 2<=cap<=32:raise ValueError('cut cap must be2..32')
    n=_snapshot(nl);cuts={bit:[Cut((bit,),2)] for bit in n.pis};work=trimmed=0
    for bit,value in [(n.const0,0),(n.const1,1)]:
        if bit is not None:cuts[bit]=[Cut((),value)]
    # Include original dead logic as possible reusable physical structure.
    gates=n.fanin_cone(list(n.driver_map()))[1]
    for gate in gates:
        check();states=[Cut((),1 if gate.kind in ('and','nand') else 0)]
        for bit in gate.ins:
            check()
            following={}
            for a in states:
                for b in cuts[bit]:
                    work+=1
                    if work>work_limit:raise ValueError('cut enumeration work bound')
                    if work%256==0:check()
                    leaves=tuple(sorted(set(a.leaves)|set(b.leaves)))
                    if len(leaves)>4:continue
                    aa=expand(a.table,tuple(leaves.index(v) for v in a.leaves),len(leaves))
                    bb=expand(b.table,tuple(leaves.index(v) for v in b.leaves),len(leaves))
                    value=(aa&bb if gate.kind in ('and','nand') else aa|bb if gate.kind in ('or','nor') else aa^bb if gate.kind in ('xor','xnor') else bb)
                    c=Cut(leaves,value,max(a.distance,b.distance));following[leaves,value]=c
            ordered=sorted(following.values(),key=lambda c:(len(c.leaves),c.distance,c.leaves,c.table))
            trimmed+=max(0,len(ordered)-cap*4);states=ordered[:cap*4]
        final={}
        for c in states:
            value=c.table^mask(len(c.leaves)) if gate.kind in ('not','nand','nor','xnor') else c.table
            r=reduce_cut(c.leaves,value,c.distance+1);final[r.leaves,r.table]=r
        ordered=sorted(final.values(),key=lambda c:(len(c.leaves),-c.distance,c.leaves,c.table))
        trimmed+=max(0,len(ordered)-(cap-1));cuts[gate.out]=[Cut((gate.out,),2)]+ordered[:cap-1]
    return cuts,{'work':work,'trimmed':trimmed,'root_count':len(cuts),'cut_cap':cap,'all_original_dead_gates_included':True}


def _probe_all(n):
    v=copy.copy(n);v.pos=list(dict.fromkeys(n.pos+[g.out for g in n.gates]));v.out_words=[]
    for i in range(0,len(v.pos),4096):v.out_words.append(Word('npn_probe_'+str(i),v.pos[i:i+4096],False))
    for key in ('_topo_cache','_driver_map'):
        if hasattr(v,key):delattr(v,key)
    return v


def _emit(a,b,anchors,plan):
    if not plan:raise ValueError('empty rewire plan')
    outputs={n:logical(a.net_names[n]) for n in sorted(plan)}
    if len(set(outputs.values()))!=len(outputs):raise ValueError('ambiguous original targets')
    imports={};reserved={logical(n) for n in a.net_names.values()}|set(outputs.values())|{name+'_in' for name in outputs.values()};wires=[];body=[];cache={};drivers=b.driver_map()
    unstable=_forward_reachable(a,set(plan));stable_anchors={n:(source,inv) for n,(source,inv) in anchors.items() if source not in unstable or source in a.pis}
    def fresh():
        name='netx_npn_'+str(len(reserved))
        while name in reserved:name+='x'
        reserved.add(name);wires.append(name);return name
    def gate(kind,out,args):
        ref=lambda x:x if x in ("1'b0","1'b1") else vid(x)
        body.append(kind+' g'+str(len(body))+'('+','.join(ref(n) for n in [out]+args)+');')
    def old(source):
        if source==a.const0:return "1'b0"
        if source==a.const1:return "1'b1"
        name=logical(a.net_names[source])+('_in' if source in plan else '')
        if name in outputs.values() or name in imports and imports[name]!=source:raise ValueError('old-driver import collision')
        imports[name]=source;reserved.add(name);return name
    def invert(value):
        if value in ("1'b0","1'b1"):return "1'b"+str(1-int(value[-1]))
        out=fresh();gate('not',out,[value]);return out
    def revised(root):
        if root in cache:return cache[root]
        pending=[(root,False)]
        while pending:
            bit,ready=pending.pop()
            if bit in cache:continue
            if bit in (b.const0,b.const1):cache[bit]="1'b"+str(int(bit==b.const1));continue
            if bit in stable_anchors:
                source,inv=stable_anchors[bit];value=old(source);cache[bit]=invert(value) if inv else value;continue
            if bit not in drivers:raise ValueError('unmatched revised input')
            g=drivers[bit]
            if not ready:pending.append((bit,True));pending.extend((n,False) for n in reversed(g.ins));continue
            out=fresh();gate(g.kind,out,[cache[n] for n in g.ins]);cache[bit]=out
        return cache[root]
    for target,option in sorted(plan.items()):
        if option[0]=='const':value="1'b"+str(option[1])
        elif option[0]=='old':value=old(option[1]);value=invert(value) if option[2] else value
        elif option[0]=='new':
            if option[1] not in outputs:raise ValueError('new-value source is not a selected patch output')
            value=outputs[option[1]];value=invert(value) if option[2] else value
        else:value=revised(option[1]);value=invert(value) if option[2] else value
        gate('buf',outputs[target],[value])
    names=list(outputs.values())+list(imports);lines=['module top_eco('+','.join(vid(n) for n in names)+');']
    lines+=['output '+vid(n)+';' for n in outputs.values()]+['input '+vid(n)+';' for n in imports]+['wire '+vid(n)+';' for n in wires]
    text='\n'.join(lines+body+['endmodule'])+'\n';apply(a,text)
    return text,eco_patch_cost(text)['cost']


def propose(case,*,budget_s=30.,cut_cap=12,beam=4,depth=12,max_candidates=8,max_pairs=5000,donor_cap=8,_collect=None,_fair_roots=False):
    for name,value,lo,hi in [('cut_cap',cut_cap,2,32),('beam',beam,1,16),('depth',depth,1,32),('max_candidates',max_candidates,1,16),('max_pairs',max_pairs,1,20000),('donor_cap',donor_cap,0,32)]:
        if type(value) is not int or not lo<=value<=hi:raise ValueError(name+' outside bounded range')
    if type(budget_s) not in (int,float) or not math.isfinite(budget_s) or not .001<=budget_s<=1800:raise ValueError('finite positive NPN budget required')
    if type(_fair_roots) is not bool:raise ValueError('fair-root switch must be Boolean')
    started=time.monotonic();deadline=started+budget_s;candidate=[];reason=None;stats={};pair_count=0;alignment_count=0;donors=0;memo={};active_pair_limit=max_pairs;root_slices=[]
    def check():
        if time.monotonic()>=deadline:raise TimeoutError('NPN proposal deadline')
    try:
        a,b=_snapshot(case.g1),_snapshot(case.r2)
        if max(len(a.gates),len(b.gates))>20000:raise ValueError('NPN graph bound')
        if max(len(a.pis),len(b.pis))>4096 or max(a.n_nets,b.n_nets)>100000:raise ValueError('NPN input/net bound')
        for field in ['in_words','out_words']:
            if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:raise ValueError('NPN public interface mismatch')
        anchors=verified_matches(_probe_all(a),_probe_all(b),lanes=4,seed=19037,deadline=deadline)
        api={(w.name,i):bit for w in a.in_words for i,bit in enumerate(w.bits)}
        for w in b.in_words:
            for i,bit in enumerate(w.bits):anchors[bit]=(api[w.name,i],False)
        ac,astat=enumerate_cuts(a,cut_cap,check=check);bc,bstat=enumerate_cuts(b,cut_cap,check=check);stats.update(g1=astat,r2=bstat,raw_verified_anchors=len(anchors))
        index={};unusable={}
        if donor_cap:
            for root,cuts in ac.items():
                for c in cuts:
                    check()
                    if len(c.leaves)<2:continue
                    key=len(c.leaves),canonical(c.table,len(c.leaves));matches=index.setdefault(key,{})
                    matches[root]=max(c.distance,matches.get(root,0))
        cones={}
        def copy_nodes(root):
            if root not in cones:cones[root]=b.fanin_cone([root])
            return cones[root]
        def rank(plan):
            imports=set();constants=set();gates={}
            for option in plan.values():
                if option[0]=='old':imports.add(option[1])
                elif option[0]=='const':constants.add(option[1])
                elif option[0]=='new':continue
                else:
                    support,cone=copy_nodes(option[1]);imports.update(api[w.name,i] for w in b.in_words for i,n in enumerate(w.bits) if n in support)
                    gates.update({g.out:g for g in cone})
                    if b.const0 in support:constants.add(0)
                    if b.const1 in support:constants.add(1)
            return (len(imports)+len(constants)+sum(len(g.ins)-1 for g in gates.values()),len(plan),tuple(sorted(plan.items())))
        def prune(plans):
            unique={tuple(sorted(p.items())):p for p in plans}
            return sorted(unique.values(),key=rank)[:beam]
        def merge(left,right):
            if any(n in left and left[n]!=v for n,v in right.items()):return None
            return {**left,**right}
        def flip(plan,root):
            result=dict(plan);op=result.get(root,('old',root,0))
            result[root]=('const',1-op[1]) if op[0]=='const' else (op[0],op[1],1-op[2]);return result
        def solve(x,y,inv,level,borrow=True):
            nonlocal pair_count,alignment_count,donors
            check();key=x,y,inv,level,borrow
            if key in memo:return memo[key]
            result=[{x:('copy',y,inv)}]
            if y in (b.const0,b.const1):result.append({x:('const',int(y==b.const1)^inv)})
            if y in anchors:
                source,phase=anchors[y];result.append({} if source==x and not (phase^inv) else {x:('old',source,int(phase)^inv)})
            if level and pair_count<active_pair_limit:
                pair_count+=1
                def choices():
                    for ca in ac[x]:
                        for cb in bc[y]:
                            check();k=len(ca.leaves)
                            if k!=len(cb.leaves) or (ca.leaves==(x,) and cb.leaves==(y,)):continue
                            if canonical(ca.table,k)!=canonical(cb.table,k):continue
                            for perm,phase,out in alignments(ca.table,cb.table,k):
                                good=sum(anchors.get(cb.leaves[perm[i]])==(ca.leaves[i],bool(phase>>i&1)) for i in range(k))
                                structural=sum((ca.leaves[i] in a.driver_map())==(cb.leaves[perm[i]] in b.driver_map()) for i in range(k))
                                yield (-good,-structural,k,-ca.distance-cb.distance,ca.leaves,cb.leaves,perm,phase,out)
                for _,_,_,_,la,lb,perm,phase,out in heapq.nsmallest(16,choices()):
                    check();alignment_count+=1;joined=[{}]
                    for i,xx in enumerate(la):
                        yy=lb[perm[i]];iv=phase>>i&1
                        if xx==x and yy==y:joined=[];break
                        following=[]
                        for left in joined:
                            for right in solve(xx,yy,iv,level-1,borrow):
                                p=merge(left,right)
                                if p is not None:following.append(p)
                        joined=prune(following)
                        if not joined:break
                    result.extend(flip(p,x) if out^inv else p for p in joined)
                if donor_cap and borrow and pair_count<active_pair_limit:
                    if x not in unusable:unusable[x]=_forward_reachable(a,{x})|{x}
                    pool={}
                    for c in bc[y]:
                        check()
                        if len(c.leaves)<2:continue
                        for root,score in index.get((len(c.leaves),canonical(c.table,len(c.leaves))),{}).items():
                            if root not in unusable[x]:pool[root]=max(score,pool.get(root,0))
                    for donor in sorted(pool,key=lambda n:(-pool[n],n))[:donor_cap]:
                        check();donors+=1
                        for q in solve(donor,y,inv,level-1,False):
                            if x in q:continue
                            result.append({**q,x:('new' if donor in q else 'old',donor,0)})
            if _collect is not None:_collect(x,y,inv,[p.get(x) for p in result],anchors)
            value=prune(result)
            if len(memo)<20000:memo[key]=value
            return value
        output={w.name:w for w in b.out_words};plans=[{}];remaining_roots=sum(w.width for w in a.out_words)
        for w in a.out_words:
            for x,y in zip(w.bits,output[w.name].bits):
                check();following=[]
                if _fair_roots:
                    active_pair_limit=min(max_pairs,pair_count+max(1,(max_pairs-pair_count)//max(1,remaining_roots)));root_slices.append(active_pair_limit)
                remaining_roots-=1
                for p in plans:
                    for q in solve(x,y,0,depth):
                        r=merge(p,q)
                        if r is not None:following.append(r)
                plans=prune(following)
                if not plans:break
        seen=set()
        for plan in sorted(plans,key=rank):
            check()
            try:text,cost=_emit(a,b,anchors,plan)
            except (ValueError,KeyError,RecursionError):continue
            key=hashlib.sha256(text.encode()).hexdigest()
            if key in seen:continue
            seen.add(key);candidate.append({'patch_v':text,'cost':cost,'artifact_sha256':key,'rewires':len(plan),
                                          'plan':{str(n):list(v) for n,v in sorted(plan.items())},'status':'candidate','whole_artifact_proved':False})
        candidate.sort(key=lambda c:(c['cost'],c['artifact_sha256']));candidate=candidate[:max_candidates];check()
    except (ValueError,KeyError,RecursionError,MemoryError,TimeoutError) as exc:reason=type(exc).__name__+': '+str(exc)
    return {'status':'candidate' if candidate else 'unknown','candidates':candidate,'reason':reason,'seconds':time.monotonic()-started,
            'method':'bounded four-leaf NPN-guided all-fanout plan beam','statistics':dict(stats,pairs_expanded=pair_count,alignments_expanded=alignment_count,donors_considered=donors,pair_limit_reached=pair_count>=max_pairs,memo_entries=len(memo),fair_root_allocation=_fair_roots,root_pair_limits=root_slices),
            'limits':{'cut_cap':cut_cap,'beam':beam,'depth':depth,'max_pairs':max_pairs,'max_candidates':max_candidates,'donor_cap':donor_cap},
            'proof_admission':False,'scope':'G1/R2 structural proposals only, including originally equivalent POs. Local NPN/old-G1 anchor matches may change after simultaneous rewiring. Every candidate needs complete graph and independent raw-source proof; no optimality or full published-flow reproduction claim.'}
