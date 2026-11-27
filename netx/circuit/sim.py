"""Bit-parallel netlist simulation.

Patterns are packed 64 per numpy uint64 lane. `simulate` evaluates all nets;
word helpers convert between integer word values and packed bit patterns.
"""

from __future__ import annotations

import numpy as np

from .netlist import Netlist, Word

_ALL1 = np.uint64(0xFFFFFFFFFFFFFFFF)
_NATIVE_KIND = {"not": 0, "buf": 1, "and": 2, "nand": 3, "or": 4, "nor": 5, "xor": 6, "xnor": 7}


def _simulate_native(nl: Netlist, pi_vals: dict[int, np.ndarray], n_lanes: int) -> dict[int, np.ndarray] | None:
    """Fast C++ NativeCircuit bit-parallel evaluator for medium/large unforced netlists."""
    try:
        import netx._native as native
    except Exception:
        return None
    gates = nl.topo_gates()
    live: dict[int, int] = {}

    def cid(n: int) -> int:
        v = live.get(n)
        if v is None:
            v = len(live)
            live[n] = v
        return v

    for b in nl.pis:
        cid(b)
    c0 = cid(nl.const0) if nl.const0 is not None else -1
    c1 = cid(nl.const1) if nl.const1 is not None else -1
    kinds: list[int] = []
    outs: list[int] = []
    offs: list[int] = [0]
    ins: list[int] = []
    for g in gates:
        code = _NATIVE_KIND.get(g.kind)
        if code is None:
            return None
        kinds.append(code)
        for x in g.ins:
            ins.append(cid(x))
        offs.append(len(ins))
        outs.append(cid(g.out))
    for b in nl.pos:
        cid(b)
    if not live:
        return None
    pis_present = [b for b in nl.pis if b in pi_vals]
    compact_pis = [live[b] for b in pis_present]
    if pis_present:
        pi_mat = np.ascontiguousarray(np.vstack([pi_vals[b] for b in pis_present]), dtype=np.uint64)
    else:
        pi_mat = np.zeros((0, n_lanes), dtype=np.uint64)
    try:
        nc = native.NativeCircuit(
            len(live), c0, c1, kinds, outs, offs, ins,
            [live[b] for b in nl.pis], [], [],
            [w.name for w in nl.in_words],
            [[live[b] for b in w.bits] for w in nl.in_words],
        )
        res = nc.eval_numpy_2state(compact_pis, pi_mat)
    except Exception:
        return None
    out = dict(pi_vals)
    for nid, c in live.items():
        out[nid] = res[c]
    return out


def simulate(nl: Netlist, pi_vals: dict[int, np.ndarray], n_lanes: int,
             forced: dict[int, np.ndarray] | None = None) -> dict[int, np.ndarray]:
    """pi_vals maps PI net -> uint64 array of shape (n_lanes,).

    `forced` overrides the value of specific nets (the gate that would drive
    the net is skipped): used by the ECO flow to evaluate the circuit with a
    patch target held at a candidate value, and to read the rectification
    function of any internal signal."""
    if not forced and len(nl.gates) >= 1024 and n_lanes >= 16:
        fast = _simulate_native(nl, pi_vals, n_lanes)
        if fast is not None:
            return fast
    vals: dict[int, np.ndarray] = dict(pi_vals)
    forced = forced or {}
    zero = np.zeros(n_lanes, dtype=np.uint64)
    if nl.const0 is not None:
        vals[nl.const0] = zero
    if nl.const1 is not None:
        vals[nl.const1] = zero ^ _ALL1
    for g in nl.topo_gates():
        if g.out in forced:
            vals[g.out] = forced[g.out]
            continue
        ins = [vals[i] for i in g.ins]
        k = g.kind
        if k == "not":
            v = ins[0] ^ _ALL1
        elif k == "buf":
            v = ins[0].copy()
        elif k in ("and", "nand"):
            v = ins[0]
            for x in ins[1:]:
                v = v & x
            if k == "nand":
                v = v ^ _ALL1
        elif k in ("or", "nor"):
            v = ins[0]
            for x in ins[1:]:
                v = v | x
            if k == "nor":
                v = v ^ _ALL1
        elif k in ("xor", "xnor"):
            v = ins[0]
            for x in ins[1:]:
                v = v ^ x
            if k == "xnor":
                v = v ^ _ALL1
        else:
            raise ValueError(k)
        vals[g.out] = v
    return vals


def pack_word_values(word: Word, values: list[int], n_lanes: int) -> dict[int, np.ndarray]:
    """Pack per-pattern integer values of `word` into bit lanes.

    values has up to n_lanes*64 entries; pattern p goes to lane p//64 bit p%64.
    """
    out = {b: np.zeros(n_lanes, dtype=np.uint64) for b in word.bits}
    for p, v in enumerate(values):
        lane, bit = divmod(p, 64)
        mask = np.uint64(1 << bit)
        for i, b in enumerate(word.bits):
            if (v >> i) & 1:
                out[b][lane] |= mask
    return out


def unpack_word_values(word: Word, vals: dict[int, np.ndarray], n_patterns: int) -> list[int]:
    out = []
    for p in range(n_patterns):
        lane, bit = divmod(p, 64)
        v = 0
        for i, b in enumerate(word.bits):
            v |= ((int(vals[b][lane]) >> bit) & 1) << i
        out.append(v)
    return out


def sim_words(nl: Netlist, in_values: dict[str, list[int]]) -> dict[str, list[int]]:
    """Simulate with per-word integer inputs; returns per-word integer outputs.

    All input words must be given with equal-length value lists.
    """
    n_pat = len(next(iter(in_values.values())))
    n_lanes = (n_pat + 63) // 64
    pi_vals: dict[int, np.ndarray] = {}
    for w in nl.in_words:
        pi_vals.update(pack_word_values(w, in_values[w.name], n_lanes))
    vals = simulate(nl, pi_vals, n_lanes)
    return {w.name: unpack_word_values(w, vals, n_pat) for w in nl.out_words}


def to_signed(v: int, width: int) -> int:
    return v - (1 << width) if v >> (width - 1) else v


def to_unsigned(v: int, width: int) -> int:
    return v & ((1 << width) - 1)
