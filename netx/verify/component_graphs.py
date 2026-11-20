"""Join one actual module to exact physical words of an original proof view.

No prior expression semantics or saved proof labels are imported.
"""
from collections import defaultdict
from itertools import permutations, product
from math import factorial, prod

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


class ComponentStructure:
    """Compare both ordered outputs under exact input-word permutations.

    Node identities intern exact operator and child tuples. Matches hold for
    every input assignment under the returned word order, lane for lane.
    """

    def __init__(self):
        self.nodes = {}

    def _ref(self, kind, children):
        key = kind, children
        return self.nodes.setdefault(key, 2 * (len(self.nodes) + 1))

    def match_key(self, pair, remaining):
        groups = defaultdict(list)
        for word in pair.in_words:
            groups[word.width].append(word)
        if len(pair.out_words) != 2 or not pair.in_words or len(pair.pis) > 256:
            return None
        sizes = sorted(groups)
        variants = prod(factorial(len(groups[size])) for size in sizes)
        if len(pair.gates) > 20_000 or variants > 8:
            return None
        bits = [bit for word in pair.in_words for bit in word.bits]
        if len(bits) != len(set(bits)) or set(bits) != set(pair.pis):
            return None
        widths = tuple(size for size in sizes for _ in groups[size])
        output_widths = tuple(word.width for word in pair.out_words)
        gates = pair.topo_gates()
        best = None
        for permuted in product(*(permutations(groups[size]) for size in sizes)):
            remaining()
            if len(self.nodes) + len(bits) + len(gates) > 250_000:
                return None
            order = [word for group in permuted for word in group]
            refs = {bit: self._ref('input', (index,))
                    for index, bit in enumerate(b for word in order for b in word.bits)}
            if pair.const0 is not None:
                refs[pair.const0] = 0
            if pair.const1 is not None:
                refs[pair.const1] = 1
            for gate in gates:
                kind = gate.kind
                if kind in ('buf', 'not'):
                    refs[gate.out] = refs[gate.ins[0]] ^ (kind == 'not')
                    continue
                operator = {'nand': 'and', 'nor': 'or', 'xnor': 'xor'}.get(kind, kind)
                if operator not in ('and', 'or', 'xor'):
                    return None
                children = tuple(sorted(refs[bit] for bit in gate.ins))
                refs[gate.out] = self._ref(operator, children) ^ (operator != kind)
            outputs = tuple(refs[b] for word in pair.out_words for b in word.bits)
            key = (widths, output_widths, outputs)
            if best is None or key < best[0]:
                best = key, tuple(word.name for word in order)
        remaining()
        return best
