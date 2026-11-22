"""Bounded single-gate ECO proposals from counterfactual sampled care sets.

No result in this module establishes feasibility or equivalence. Consumers must
validate the actual exported patch against all original reference outputs.
"""
from itertools import combinations


# The ten genuinely two-variable Boolean functions. Constants and unary
# functions belong to rank_targets' existing constant/reuse proposal families.
_FAMILY = (("and",False,False),("nand",False,False),
           ("or",False,False),("nor",False,False),
           ("xor",False,False),("xnor",False,False),
           ("and",True,False),("and",False,True),
           ("nand",True,False),("nand",False,True))


def _patch(target, inputs, kind, inverted):
    from .functional import vid
    from ..domain.patch_cost import eco_patch_cost
    names=[item['signal'] for item in inputs]
    if len(set([target]+names))!=3:
        raise ValueError('patch target/support name collision')
    occupied=set([target]+names);internal=[];gates=[];args=[]
    for i,(name,inv) in enumerate(zip(names,inverted)):
        if inv:
            new=f'__netx_logic_{i}'
            while new in occupied:new+='_'
            occupied.add(new);internal.append(new)
            gates.append(f'not ({vid(new)}, {vid(name)});');args.append(new)
        else:args.append(name)
    lines=['module top_eco('+', '.join(vid(n) for n in names+[target])+');',
           'input '+', '.join(vid(n) for n in names)+';',
           'output '+vid(target)+';']
    if internal:lines.append('wire '+', '.join(vid(n) for n in internal)+';')
    lines+=gates+[kind+' ('+', '.join(vid(n) for n in [target]+args)+');','endmodule']
    text='\n'.join(lines)+'\n'
    return text,eco_patch_cost(text)['cost']


def propose(nl,target,values,onset,offset,pool_size,limit=8):
    """Return sampled hypotheses over a deterministic bounded stable pool.

    Immediate and second-level fanins precede primary inputs, then remaining
    stable nets. A selected PI can read its original value through target_in;
    its descendants cannot feed the patch. This is single-target only.
    """
    from .functional import _forward_reachable
    driver=nl.driver_map();forbidden=_forward_reachable(nl,{target})
    preferred=list(driver[target].ins) if target in driver else []
    second=[n for parent in preferred if parent in driver for n in driver[parent].ins]
    choices=preferred+second+([target] if target in nl.pis else [])+list(nl.pis)+sorted(values)
    pool=[];seen=set()
    for net in choices:
        old=net==target and net in nl.pis
        if net in seen or net not in values or net not in nl.net_names or net in (nl.const0,nl.const1):continue
        if net in forbidden and not old:continue
        seen.add(net);pool.append((net,{'signal':nl.net_names[net]+('_in' if old else ''),'old_input_value':old}))
    total=len(pool);pool=pool[:pool_size];hypotheses=[]
    for (left,ln),(right,rn) in combinations(pool,2):
        for kind,li,ri in _FAMILY:
            a=~values[left] if li else values[left];b=~values[right] if ri else values[right]
            value=a&b if kind in ('and','nand') else a|b if kind in ('or','nor') else a^b
            if kind in ('nand','nor','xnor'):value=~value
            if ((value&offset)|(~value&onset)).any():continue
            inputs=[dict(ln,inverted=li),dict(rn,inverted=ri)]
            try:text,cost=_patch(nl.net_names[target],inputs,kind,(li,ri))
            except ValueError:continue
            hypotheses.append({'kind':kind,'inputs':inputs,'patch_verilog':text,'cost_estimate':cost})
            if len(hypotheses)==limit:
                return {'hypotheses':hypotheses,'signals_considered':len(pool),'signals_total':total,'pool_truncated':total>len(pool),'hypotheses_truncated':True}
    return {'hypotheses':hypotheses,'signals_considered':len(pool),'signals_total':total,'pool_truncated':total>len(pool),'hypotheses_truncated':False}
