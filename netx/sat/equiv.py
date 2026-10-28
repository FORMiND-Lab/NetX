"""SAT-based combinational equivalence between two netlists.

Domain-agnostic symbolic operations built on the SAT engine: given two netlists
that share primary-input word names, decide per-output(-bit) equivalence via a
miter.  Used by CEC, functional-ECO diff localisation, and any task that must
compare two gate-level functions exactly (where simulation can miss rare-input
differences).
"""

from __future__ import annotations

from ..circuit.netlist import Netlist
from .engine import Tseitin, SatSolver


def _shared_pi(enc: Tseitin, a: Netlist, b: Netlist):
    """Fresh CNF var per (input word, bit); map each netlist's PI nets to them
    so a and b are evaluated over the *same* inputs."""
    by_name = {}
    for w in a.in_words:
        for i in range(w.width):
            by_name[(w.name, i)] = enc.cnf.new_var()
    a_pi = {bit: by_name[(w.name, i)]
            for w in a.in_words for i, bit in enumerate(w.bits)}
    b_pi = {bit: by_name[(w.name, i)]
            for w in b.in_words for i, bit in enumerate(w.bits)
            if (w.name, i) in by_name}
    return by_name, a_pi, b_pi


def differing_bits(a: Netlist, b: Netlist):
    """List of (word_name, bit_index, a_net, b_net) output bits on which `a`
    and `b` can differ — exact, one miter, one SAT call per bit."""
    for field in ("in_words", "out_words"):
        left = {(w.name, w.width) for w in getattr(a, field)}
        right = {(w.name, w.width) for w in getattr(b, field)}
        if left != right:
            raise ValueError(f"interface mismatch in {field}: {left ^ right}")
    enc = Tseitin()
    _n, a_pi, b_pi = _shared_pi(enc, a, b)
    al = enc.encode(a, a_pi)
    bl = enc.encode(b, b_pi)
    bmap = {w.name: w for w in b.out_words}
    checks = []
    for w in a.out_words:
        wb = bmap.get(w.name)
        if wb is None:
            continue
        for i, (ba, bb) in enumerate(zip(w.bits, wb.bits)):
            d = enc.cnf.new_var()
            enc.cnf.gate_xor2(d, al[ba], bl[bb])
            checks.append((w.name, i, ba, bb, d))
    solver = SatSolver(enc.cnf)
    different = []
    for nm, i, ba, bb, d in checks:
        verdict = solver.solve([d])
        if verdict is None:
            raise TimeoutError("SAT equivalence is unknown")
        if verdict:
            different.append((nm, i, ba, bb))
    return different


def differing_outputs(a: Netlist, b: Netlist) -> list[str]:
    """Output *word* names on which `a` and `b` can differ."""
    seen = []
    for (nm, _i, _ba, _bb) in differing_bits(a, b):
        if nm not in seen:
            seen.append(nm)
    return seen


def equivalent(a: Netlist, b: Netlist) -> bool:
    """True iff `a` and `b` are combinationally equivalent on shared outputs."""
    return not differing_bits(a, b)
