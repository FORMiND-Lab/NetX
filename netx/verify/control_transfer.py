"""Exact residual-circuit classes for an exhaustive raw control domain."""

from functools import reduce
from operator import and_, or_, xor


_COMBINE = {'and': and_, 'nand': and_, 'or': or_, 'nor': or_, 'xor': xor, 'xnor': xor}
_INVERT = {'not', 'nand', 'nor', 'xnor'}


def transfer_signatures(pair, controls):
    """Classify indexes by constants sent from control-only logic to the rest.

    All control valuations are represented in parallel, one valuation per bit.
    Two valuations with the same frontier constants produce the same folded
    pair. Every remaining gate sees the same constants or residual wires by
    topological induction. Control-only public outputs are also frontier bits.
    """
    words = {w.name: w for w in pair.in_words}
    # assignment() numbers the last word's LSB as the least significant bit.
    bits = [bit for control in reversed(controls) for bit in words[control['name']].bits]
    count = 1 << len(bits)
    if not 256 <= count <= 16384:
        return None
    mask = (1 << count) - 1
    values = {}
    for i, bit in enumerate(bits):
        stride = 1 << i
        # Repeat a block of stride zeroes followed by stride ones.
        values[bit] = (mask // ((1 << stride) + 1)) << stride
    if pair.const0 is not None:
        values[pair.const0] = 0
    if pair.const1 is not None:
        values[pair.const1] = mask
    frontier = set()
    for gate in pair.topo_gates():
        inputs = [values.get(bit) for bit in gate.ins]
        if None in inputs:
            frontier.update(value for value in inputs if value is not None)
            continue
        value = inputs[0] if gate.kind in ('not', 'buf') else reduce(_COMBINE[gate.kind], inputs)
        values[gate.out] = value ^ mask if gate.kind in _INVERT else value
    frontier.update(values[bit] for bit in pair.pos if bit in values)
    # Fixed columns and complementary duplicates cannot distinguish contexts.
    columns = {min(value, value ^ mask) for value in frontier} - {0}
    if len(columns) > 128:
        return None
    packed = [value.to_bytes(count // 8, 'little') for value in sorted(columns)]
    signatures = [
        sum(((column[index >> 3] >> (index & 7)) & 1) << i for i, column in enumerate(packed))
        for index in range(count)
    ]
    return signatures if len(set(signatures)) < count else None
