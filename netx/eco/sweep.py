"""Proved implementation/golden equalities used as SAT lemmas.

ECO care queries put a copy of the implementation and of the golden design on
shared inputs. When the two are different syntheses of the same logic (an
adder, a comparator), a plain CNF solver has to rediscover every internal
correspondence in every query, and queries over arithmetic stall. This is the
SAT-sweeping (fraiging) idea: simulate both designs, pair each golden net with
an implementation net of the same signature (or its complement), and prove the
pairs bottom-up on one miter with a small conflict budget, adding each proved
equality as clauses so that later pairs are easy.

Only implementation nets outside the transitive fanout of every target are
paired: their function does not depend on any patch, so each equality holds in
every query, whatever earlier targets are patched with. Adding a proved
equality never changes satisfiability; it only shortens the search.
"""
from __future__ import annotations

import time

import numpy as np

from ..sat.engine import Cnf, SatSolver, Tseitin
from .functional import _forward_reachable
from .joint import net_names


def proved_equalities(session, conflicts=2000, budget_s=60.0):
    """[(impl net, golden net, inverted)] proved equal on all inputs. Cached per session."""
    cached = getattr(session, '_proved_equalities', None)
    if cached is not None:
        return cached
    started = time.monotonic()
    impl, golden = session.impl, session.golden
    names = net_names(impl)
    tnets = {names[t] for t in session.targets}
    forbid = _forward_reachable(impl, tnets) | tnets
    vf, vg = session._sim(impl), session._sim(golden)
    mask = np.full(session.n_lanes, np.uint64(0xFFFFFFFFFFFFFFFF), np.uint64)
    if session.n_pat % 64:
        mask[-1] = np.uint64((1 << (session.n_pat % 64)) - 1)
    # The first implementation net (topological order) of each signature.
    table = {}
    impl_pis = {b for w in impl.in_words for b in w.bits}
    order = [b for w in impl.in_words for b in w.bits] + [g.out for g in Tseitin._topo(impl)]
    for net in order:
        if net in forbid or net not in vf:
            continue
        table.setdefault((vf[net] & mask).tobytes(), net)
    solver = SatSolver(Cnf())
    enc = Tseitin(sink=solver)
    pis = {(w.name, i): solver.new_var() for w in impl.in_words for i in range(w.width)}
    flit = enc.encode(impl, {b: pis[(w.name, i)] for w in impl.in_words for i, b in enumerate(w.bits)},
                      {t: False for t in tnets})
    glit = enc.encode(golden, {b: pis[(w.name, i)] for w in golden.in_words for i, b in enumerate(w.bits)})
    golden_pis = {b for w in golden.in_words for b in w.bits}
    pairs, undecided = [], 0
    for g in Tseitin._topo(golden):
        if time.monotonic() - started > budget_s:
            break
        net = g.out
        if net not in vg:
            continue
        sig = vg[net] & mask
        for key, inv in ((sig.tobytes(), False), (((~sig) & mask).tobytes(), True)):
            a = table.get(key)
            if a is None:
                continue
            fa, gb = flit[a], glit[net]
            d = solver.new_var()
            solver.gate_xor2(d, fa, -gb if inv else gb)
            verdict = solver.solve([d], conflicts=conflicts)
            if verdict is False:
                solver.add([-d])
                pairs.append((a, net, inv))
                break
            if verdict is None:
                undecided += 1
    session._proved_equalities = pairs
    session._proved_equalities_report = {
        'pairs': len(pairs), 'undecided': undecided, 'golden_nets': len(golden.gates),
        'impl_pis_paired': sum(a in impl_pis for a, _g, _i in pairs), 'golden_pis': len(golden_pis),
        'seconds': round(time.monotonic() - started, 3)}
    return pairs


def add_equalities(cnf_sink, impl_lit, golden_lit, pairs, exclude=()):
    """Clauses impl_lit[a] == golden_lit[g] (negated when inverted) for each pair."""
    added = 0
    for a, g, inv in pairs:
        if a in exclude or a not in impl_lit or g not in golden_lit:
            continue
        x, y = impl_lit[a], golden_lit[g]
        if inv:
            y = -y
        cnf_sink.add([-x, y])
        cnf_sink.add([x, -y])
        added += 1
    return added
