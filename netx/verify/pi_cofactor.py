"""Exact PI-bit cofactors; no internal cut or functional word assumption."""
from netx.circuit.netlist import Netlist,Word
from netx.poly.adders import _snapshot
from netx.verify.cofactor import circuit


def cofactor(nl,fixed):
    n=_snapshot(nl)
    if (not isinstance(fixed,dict) or any(type(b) is not int or b not in n.pis
        or type(v) is not int or v not in (0,1) for b,v in fixed.items())):
        raise ValueError('assign only existing independent PI bits to0/1')
    if len(n.out_words)!=2 or n.out_words[0].width!=n.out_words[1].width:
        raise ValueError('two complete equal-width actual words required')
    # Repacking only names and groups the SAME independent physical bits.
    used=set(n.net_names.values())|{w.name for w in n.in_words+n.out_words}
    words=[];assignments={}
    for bit,value in fixed.items():
        name='netx_fixed_pi_'+str(bit)
        while name in used:name+='x'
        used.add(name);words.append(Word(name,[bit],True));assignments[name]=value
    for word in n.in_words:
        bits=[b for b in word.bits if b not in fixed]
        if bits:words.append(Word(word.name,bits,True))
    packed=Netlist(name=n.name,n_nets=n.n_nets,net_names=dict(n.net_names),gates=list(n.gates),
        pis=[b for w in words for b in w.bits],pos=list(n.pos),in_words=words,
        out_words=[Word(w.name,list(w.bits),False) for w in n.out_words],const0=n.const0,const1=n.const1)
    packed=_snapshot(packed)
    view,target=circuit(packed,Word('all_actual_pair_bits',list(n.pos),False),assignments)
    width=n.out_words[0].width
    view.out_words=[Word(n.out_words[0].name,target.bits[:width],False),Word(n.out_words[1].name,target.bits[width:],False)]
    view.pos=list(target.bits);view=_snapshot(view)
    assert set(view.pis)==set(n.pis)-set(fixed)
    return view


def restore(nl,view,fixed,values):
    """Undo compressed remaining-word positions when replaying a local CEX."""
    n=_snapshot(nl);view=_snapshot(view)
    if not isinstance(fixed,dict) or any(type(b) is not int or b not in n.pis or type(v) is not int or v not in (0,1) for b,v in fixed.items()):raise ValueError('invalid original fixed PI bits')
    expected={w.name:[b for b in w.bits if b not in fixed] for w in n.in_words if any(b not in fixed for b in w.bits)}
    if {w.name:w.bits for w in view.in_words}!=expected:raise ValueError('residual physical input positions differ')
    if set(values)!={w.name for w in view.in_words}:raise ValueError('incomplete residual input values')
    bits=dict(fixed)
    for word in view.in_words:
        value=values[word.name]
        if type(value) is not int or not 0<=value<(1<<word.width):raise ValueError('invalid residual input word')
        for i,bit in enumerate(word.bits):
            if bit in bits:raise ValueError('overlapping fixed/residual input bit')
            bits[bit]=(value>>i)&1
    if set(bits)!=set(n.pis):raise ValueError('missing or extra original input bits')
    return {w.name:sum(bits[b]<<i for i,b in enumerate(w.bits)) for w in n.in_words}
