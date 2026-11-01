"""Join one actual module to exact physical words of an original proof view.

No prior expression semantics or saved proof labels are imported.
"""
from netx.circuit.netlist import Netlist,Gate,Word
from netx.poly.adders import _snapshot


def join_actual_module(original,target,actual,binding,output):
    """binding maps ACTUAL input port to an exact ORIGINAL Word vector."""
    original=_snapshot(original);actual=_snapshot(actual)
    if {w.name for w in actual.in_words}!=set(binding):
        raise ValueError('actual input ports do not match complete binding')
    if len(actual.out_words)!=1 or actual.out_words[0].name!=output:
        raise ValueError('actual output port mismatch')
    if actual.out_words[0].width!=target.width:
        raise ValueError('output width mismatch')
    if len(target.bits)!=len(set(target.bits)):
        raise ValueError('repeated original target bits')
    roots=list(target.bits)
    for word in actual.in_words:
        bound=binding[word.name]
        if word.width!=bound.width or len(bound.bits)!=len(set(bound.bits)):
            raise ValueError('original/actual word width or identity mismatch')
        roots.extend(bound.bits)
    support,cone=original.fanin_cone(roots)
    inputs=[w for w in original.in_words if set(w.bits)&support]
    left=Netlist(name='source_bound_actual_module',n_nets=original.n_nets,
        net_names=dict(original.net_names),gates=list(cone),
        in_words=[Word(w.name,list(w.bits),True) for w in inputs],
        pis=[b for w in inputs for b in w.bits],const0=original.const0,const1=original.const1)
    mapping={bit:binding[w.name].bits[i] for w in actual.in_words for i,bit in enumerate(w.bits)}
    if actual.const0 is not None:mapping[actual.const0]=left.get_const(0)
    if actual.const1 is not None:mapping[actual.const1]=left.get_const(1)
    for bit in range(actual.n_nets):
        if bit not in mapping:mapping[bit]=left.new_net()
    left.gates.extend(Gate(g.kind,mapping[g.out],tuple(mapping[b] for b in g.ins)) for g in actual.topo_gates())
    used={w.name for w in left.in_words}
    names=[]
    for stem in ('lhs','rhs'):
        while stem in used:stem+='x'
        used.add(stem);names.append(stem)
    left.out_words=[Word(names[0],list(target.bits),False),Word(names[1],[mapping[b] for b in actual.out_words[0].bits],False)]
    left.pos=[b for w in left.out_words for b in w.bits]
    return _snapshot(left)
