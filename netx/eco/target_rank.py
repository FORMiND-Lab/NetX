"""Deterministic counterfactual simulation for single-target ECO ranking.

These scores propose trials; only later SAT/CEC checks can certify a repair.
"""
from __future__ import annotations
import numpy as np
from netx.circuit.sim import simulate


def rank(case, patterns=512, max_targets=256, limit=20, include_inputs=False, symbolic_seeds=False, logic_pool=0):
    if not 64<=patterns<=4096 or not 1<=max_targets<=2048 or not 1<=limit<=100:
        raise ValueError('patterns 64..4096, max_targets 1..2048 and limit 1..100 required')
    if type(include_inputs) is not bool:raise ValueError('include_inputs must be boolean')
    if type(symbolic_seeds) is not bool:raise ValueError('symbolic_seeds must be boolean')
    if type(logic_pool) is not int or not 0<=logic_pool<=32:raise ValueError('logic_pool must be an integer 0..32')
    a,b=case.g1,case.r2
    for field in ('in_words','out_words'):
        if {(w.name,w.width) for w in getattr(a,field)}!={(w.name,w.width) for w in getattr(b,field)}:
            raise ValueError('interface mismatch')
    amap={(w.name,i):bit for w in a.in_words for i,bit in enumerate(w.bits)}
    bmap={(w.name,i):bit for w in b.in_words for i,bit in enumerate(w.bits)}
    keys=list(amap);lanes=(patterns+63)//64
    stimulus=np.zeros((len(keys),lanes*64),dtype=np.uint8)
    stimulus[:,:patterns]=np.random.default_rng(0).integers(0,2,size=(len(keys),patterns),dtype=np.uint8)
    stimulus[:,0]=0;stimulus[:,1]=1
    for i in range(min(len(keys),(patterns-2)//2)):
        stimulus[:,2+2*i]=0;stimulus[i,2+2*i]=1
        stimulus[:,3+2*i]=1;stimulus[i,3+2*i]=0
    seed_info={'enabled':symbolic_seeds,'witnesses':[]}
    if symbolic_seeds:
        from netx.sat.equiv import sample_differences
        seed_info.update(sample_differences(a,b,max_witnesses=min(32,patterns-2),max_checks=64))
        for j,witness in enumerate(seed_info['witnesses']):
            for i,(name,bit) in enumerate(keys):stimulus[i,patterns-1-j]=(witness['inputs'][name]>>bit)&1
    packed=np.packbits(stimulus,axis=1,bitorder='little').view('<u8').astype(np.uint64)
    av={amap[key]:packed[i] for i,key in enumerate(keys)}
    bv={bmap[key]:packed[i] for i,key in enumerate(keys)}
    original,golden=simulate(a,av,lanes),simulate(b,bv,lanes)
    boutputs={(w.name,i):bit for w in b.out_words for i,bit in enumerate(w.bits)}
    outputs=[(bit,boutputs[w.name,i]) for w in a.out_words for i,bit in enumerate(w.bits)]
    valid=np.full(lanes,np.uint64(2**64-1))
    if patterns%64:valid[-1]=np.uint64((1<<(patterns%64))-1)
    count=lambda value:sum(int(v).bit_count() for v in value)
    def mismatch(values):
        result=np.zeros(lanes,dtype=np.uint64)
        for x,y in outputs:result|=values[x]^golden[y]
        return result&valid
    failed=mismatch(original);required=0;reach={}
    for i,(x,y) in enumerate(outputs):
        reach[x]=reach.get(x,0)|(1<<i)
        if ((original[x]^golden[y])&valid).any():required|=1<<i
    topo=a.topo_gates()
    for gate in reversed(topo):
        for inp in gate.ins:reach[inp]=reach.get(inp,0)|reach.get(gate.out,0)
    pool=([n for w in a.in_words for n in w.bits] if include_inputs else [])+[g.out for g in reversed(topo)]
    eligible=[n for n in pool if reach.get(n,0)&required==required] if required else []
    tested=eligible[:max_targets];rows=[];zero=np.zeros(lanes,dtype=np.uint64)
    from netx.eco.functional import _forward_reachable
    for target in tested:
        # simulate(forced=...) overrides gate outputs only. A PI repair must
        # replace its stimulus while reference inputs keep their original values.
        def forced(value):
            return simulate(a,av|{target:value},lanes) if target in a.pis else simulate(a,av,lanes,forced={target:value})
        good0=valid&~mismatch(forced(zero))
        good1=valid&~mismatch(forced(valid))
        impossible=valid&~(good0|good1);onset=good1&~good0;offset=good0&~good1
        reused=[]
        if not impossible.any():
            if target in a.pis:
                # The original PI remains available through the official old-value
                # target_in port; all original fanouts use the new target value.
                for inverted in (False,True):
                    value=~original[target] if inverted else original[target]
                    if not ((value&offset)|(~value&onset)).any():
                        reused.append({'signal':a.net_names[target]+'_in','inverted':inverted,'old_input_value':True})
            forbidden=_forward_reachable(a,{target})
            for net in sorted(original):
                if net in forbidden or net not in a.net_names:continue
                for inverted in (False,True):
                    value=~original[net] if inverted else original[net]
                    if not ((value&offset)|(~value&onset)).any():
                        reused.append({'signal':a.net_names[net],'inverted':inverted})
                        if len(reused)==4:break
                if len(reused)==4:break
        constant=0 if not onset.any() else 1 if not offset.any() else None
        logic={'hypotheses':[],'signals_considered':0,'signals_total':0,'pool_truncated':False,'hypotheses_truncated':False}
        if logic_pool and not impossible.any() and (onset|offset).any():
            from .logic_hypotheses import propose
            logic=propose(a,target,original,onset,offset,logic_pool)
        rows.append({'g1_bit':target,'name':a.net_names[target],
                     'sample_feasible':not bool(impossible.any()),'unrepairable_patterns':count(impossible),
                     'repairable_failing_patterns':count(failed&(good0|good1)),
                     'care_patterns':count(onset|offset),'constant_hypothesis':constant if not impossible.any() else None,
                     'reuse_hypotheses':reused,'logic_hypotheses':logic['hypotheses'],
                     'logic_search':{k:v for k,v in logic.items() if k!='hypotheses'},'is_output':target in a.pos,'is_input':target in a.pis})
    rows.sort(key=lambda r:(r['unrepairable_patterns'],r['constant_hypothesis'] is None,
                            not bool(r['reuse_hypotheses']),not bool(r['logic_hypotheses']) if logic_pool else False,r['care_patterns'],r['g1_bit']))
    return {'status':'candidate','symbolic_sampling':seed_info,'patterns':patterns,'failing_patterns':count(failed),
            'logic_pool_limit':logic_pool,'gate_targets_total':len(topo),'input_targets_included':include_inputs,'eligible_single_targets':len(eligible),'targets_tested':len(tested),
            'targets':rows[:limit],'truncated':len(tested)<len(eligible),
            'limitations':['simulation ranking is not a proof; zero observed failures does not establish equivalence',
                           'primary-input repair points require include_inputs=True; use propose_patch/combine to validate them',
                           'single-target feasibility only; excluded targets can still participate in multi-target repair',
                           'logic hypotheses are sampled single-gate proposals over a bounded stable pool, not verified repairs',
                           'final acceptance requires SAT/CEC and actual exported patch application']}
