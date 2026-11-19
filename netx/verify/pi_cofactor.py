"""Exact PI-bit cofactors; no internal cut or functional word assumption."""
from netx.circuit.netlist import Word
from netx.poly.adders import _snapshot
from netx.verify.cofactor import _fold_circuit


def cofactor(nl,fixed):
    n=_snapshot(nl)
    if (not isinstance(fixed,dict) or any(type(b) is not int or b not in n.pis
        or type(v) is not int or v not in (0,1) for b,v in fixed.items())):
        raise ValueError('assign only existing independent PI bits to0/1')
    if len(n.out_words)!=2 or n.out_words[0].width!=n.out_words[1].width:
        raise ValueError('two complete equal-width actual words required')
    residual_words = []
    for word in n.in_words:
        bits = [bit for bit in word.bits if bit not in fixed]
        if bits:
            residual_words.append(Word(word.name, bits, True))
    view, target = _fold_circuit(n, Word('all_actual_pair_bits', list(n.pos), False), fixed, residual_words)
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
