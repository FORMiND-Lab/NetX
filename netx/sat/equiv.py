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


def sample_differences(a: Netlist, b: Netlist, max_witnesses=32, max_checks=64):
    """Bounded SAT-guided samples, never an equivalence verdict.

    Query at most max_checks output bits and retain distinct raw-input models.
    SAT calls run within the enclosing application worker deadline. Every model
    is independently simulated before it can become a ranking sample.
    """
    if (type(max_witnesses) is not int or not 1 <= max_witnesses <= 256 or
            type(max_checks) is not int or not 1 <= max_checks <= 256):
        raise ValueError('witness and output-check limits must be in 1..256')
    for field in ('in_words','out_words'):
        if {(w.name,w.width) for w in getattr(a,field)} != {(w.name,w.width) for w in getattr(b,field)}:
            raise ValueError('interface mismatch')
    enc=Tseitin();names,api,bpi=_shared_pi(enc,a,b)
    al,bl=enc.encode(a,api),enc.encode(b,bpi)
    bmap={w.name:w for w in b.out_words};checks=[]
    for w in a.out_words:
        for i,(x,y) in enumerate(zip(w.bits,bmap[w.name].bits)):
            d=enc.cnf.new_var();enc.cnf.gate_xor2(d,al[x],bl[y]);checks.append((w.name,i,d))
    solver=SatSolver(enc.cnf);witnesses=[];seen=set();checked=0;unknown=0
    from netx.circuit.sim import sim_words
    for name,bit,d in checks[:max_checks]:
        verdict=solver.solve([d]);checked+=1
        if verdict is None:unknown+=1;continue
        if not verdict:continue
        inputs={w.name:sum(int(solver.value(names[w.name,i]))<<i for i in range(w.width)) for w in a.in_words}
        key=tuple(sorted(inputs.items()))
        if key in seen:continue
        av=sim_words(a,{n:[v] for n,v in inputs.items()})
        bv=sim_words(b,{n:[v] for n,v in inputs.items()})
        if ((av[name][0]^bv[name][0])>>bit)&1 != 1:
            raise ValueError('SAT difference model failed independent simulation')
        seen.add(key);witnesses.append({'inputs':inputs,'output_bit':[name,bit]})
        if len(witnesses)>=max_witnesses:break
    return {'status':'candidate','witnesses':witnesses,'checked_output_bits':checked,
            'total_output_bits':len(checks),'unknown_checks':unknown,
            'truncated':checked<len(checks),'resimulation_checked':True,
            'scope':'SAT-guided concrete samples only; no equivalence or patch-feasibility proof'}
