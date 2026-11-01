"""Observed impulse/pair priority orders: proposals, never word semantics proof."""
from itertools import combinations
from ..circuit.sim import sim_words
from ..domain.identity import digest


def _responses(nl,assignments):
    values=sim_words(nl,{w.name:[p[w.name] for p in assignments] for w in nl.in_words});words=sorted(nl.out_words,key=lambda w:w.name);out=[]
    for i in range(len(assignments)):
        code=shift=0
        for w in words:code|=values[w.name][i]<<shift;shift+=w.width
        out.append(code)
    return out


def observe(nl,word,active,background,check=lambda:None):
    width=word.width;mask=(1<<width)-1
    base={w.name:((1<<w.width)-1 if background else 0) for w in nl.in_words};base[word.name]=0 if active else mask
    def assignment(bits):
        p=dict(base);v=sum(1<<i for i in bits);p[word.name]=v if active else mask^v;return p
    singles=[assignment([i]) for i in range(width)];check();codes=_responses(nl,[base]+singles);check()
    if len(set(codes[1:]))!=width or codes[0] in codes[1:]:return None
    pairs=list(combinations(range(width),2));assignments=[assignment(pair) for pair in pairs];observed=_responses(nl,assignments);check();wins=[0]*width;winner=[]
    for (i,j),value in zip(pairs,observed):
        if value==codes[1+i]:wins[i]+=1;winner.append(i)
        elif value==codes[1+j]:wins[j]+=1;winner.append(j)
        else:return None
    if sorted(wins)!=list(range(width)):return None
    order=sorted(range(width),key=lambda i:-wins[i]);rank={n:i for i,n in enumerate(order)}
    if any(rank[w]>=rank[j if w==i else i] for (i,j),w in zip(pairs,winner)):return None
    return {'word':word.name,'width':width,'active':active,'other_background':background,'priority_order':order,'single_codes':codes[1:],'baseline_code':codes[0],'pair_count':len(pairs),'pair_responses_sha256':digest(observed),'probe_assignments_sha256':digest([base]+singles+assignments),'scope':'Unique impulse codes and transitive pair winners observed on these finite original input assignments; no universal priority/word semantics admission.'}


def propose(a,b,*,max_words=8,check=lambda:None):
    target={w.name:w for w in b.in_words};words=sorted((w for w in a.in_words if 3<=w.width<=64),key=lambda w:(-w.width,w.name));facts=[];profiles=[];seen=set()
    for word in words[:max_words]:
        for background in ([0] if len(a.in_words)==1 else [0,1]):
            left=[];right=[]
            for active in [0,1]:
                check();x=observe(a,word,active,background,check)
                if x is not None:left.append(x)
                check();y=observe(b,target[word.name],active,background,check)
                if y is not None:right.append(y)
            for x in left:
                for y in right:
                    perm=list(range(word.width))
                    for destination,source in zip(x['priority_order'],y['priority_order']):perm[destination]=source
                    inv=x['active']!=y['active'];mapping={n:(word.bits[perm[i]],inv) for i,n in enumerate(word.bits) if word.bits[perm[i]]!=n or inv};key=tuple(sorted(mapping.items()))
                    if key in seen:continue
                    seen.add(key);fact={'g1':x,'r2':y,'map_sha256':digest({str(n):v for n,v in mapping.items()})};facts.append(fact)
                    profiles.append({'label':'observed-priority-order','mapping':mapping,'words':{word.name:{'source':word.name,'permutation':perm,'complement':inv}},'priority_observation_digest':digest(fact)})
    return profiles,{'word_limit':max_words,'eligible_words':len(words),'word_search_truncated':len(words)>max_words,'observations':facts,'scope':'Original G1/R2-only observed word-order hypotheses. No incumbent or expression semantics proof.'}
