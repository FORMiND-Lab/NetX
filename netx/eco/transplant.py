"""Patch a target with golden logic cut at proven-equal implementation signals.

For one target, a golden net g (or its complement) is a valid patch function
when it lies inside the target's required interval: it is 1 wherever the
target must be 1 and 0 wherever it must be 0 (TargetProblem gives both
conditions, with later targets free). Candidates come from sampled care
values and are then checked exactly by SAT.

The patch copies g's golden fanin cone. Any golden node in that cone that is
provably equal (or complementary) to an implementation signal can serve as a
leaf, read from the implementation. Picking the leaves is a minimum-weight
vertex cut between g and the golden inputs, with each node's capacity the
cheapest weight of an equal implementation signal (infinite when there is
none). Max-flow gives that cut exactly for the chosen g. Matches are found by
simulation signatures and proved by SAT only when they end up in a cut; a
disproved match is dropped and the cut recomputed.
"""
from __future__ import annotations

import networkx as nx
import numpy as np

from ..sat.engine import SatSolver, Tseitin, Cnf
from .joint import net_names

INF = float('inf')


class GoldenMatch:
    """Simulation-signature and SAT-proved equalities golden net -> impl signal."""

    def __init__(self, session, candidates, weighted):
        self.s = session
        impl, golden = session.impl, session.golden
        names = net_names(impl)
        vf = session._sim(impl)
        self.vg = session._sim(golden)
        mask = np.full(session.n_lanes, np.uint64(0xFFFFFFFFFFFFFFFF), np.uint64)
        tail = session.n_pat % 64
        if tail:
            mask[-1] = np.uint64((1 << tail) - 1)
        self.mask = mask
        self.table = {}
        for n in candidates:
            if n in weighted:
                self.table.setdefault((vf[names[n]] & mask).tobytes(), []).append(n)
        self.gpi = {b: (w.name if w.width == 1 else f'{w.name}[{i}]')
                    for w in golden.in_words for i, b in enumerate(w.bits)}
        self.weighted = weighted
        self.proved, self.refuted = {}, set()
        # one miter solver: implementation (targets at 0) and golden on shared inputs
        self.solver = SatSolver(Cnf())
        enc = Tseitin(sink=self.solver)
        pis = {(w.name, i): self.solver.new_var() for w in impl.in_words for i in range(w.width)}
        tnets = {names[t] for t in session.targets}
        self.flit = enc.encode(impl, {b: pis[(w.name, i)] for w in impl.in_words for i, b in enumerate(w.bits)},
                               {t: False for t in tnets})
        self.glit = enc.encode(golden, {b: pis[(w.name, i)] for w in golden.in_words for i, b in enumerate(w.bits)})
        from .sweep import add_equalities, proved_equalities
        from .sequential import LEMMAS
        if LEMMAS:
            add_equalities(self.solver, self.flit, self.glit, proved_equalities(session))
        self.fnet = names

    def options(self, g):
        """[(impl signal, inverted)] that simulate equal to golden net g."""
        if g in self.gpi:
            name = self.gpi[g]
            return [(name, False)] if name in self.weighted else []
        sig = self.vg[g] & self.mask
        out = [(n, False) for n in self.table.get(sig.tobytes(), ())]
        out += [(n, True) for n in self.table.get(((~sig) & self.mask).tobytes(), ())]
        return [o for o in out if (g, o) not in self.refuted]

    def prove(self, g, option):
        if g in self.gpi or (g, option) in self.proved:
            return True
        n, inv = option
        a, b = self.flit[self.fnet[n]], self.glit[g]
        d = self.solver.new_var()
        self.solver.gate_xor2(d, a, -b if inv else b)
        r = self.solver.solve([d])
        if r is False:
            self.solver.add([-d])          # keep the proved equality as a lemma
            self.proved[(g, option)] = True
            return True
        self.refuted.add((g, option))
        return False


def golden_cut(match, root, cost, max_rounds=50):
    """(total cost, {golden node: (impl signal, inverted)}) for the cheapest
    proven cut of root's golden cone, or None when no finite cut exists."""
    golden = match.s.golden
    driver = golden.driver_map()
    consts = {c for c in (golden.const0, golden.const1) if c is not None}
    cone, stack = set(), [root]
    while stack:
        n = stack.pop()
        if n in cone:
            continue
        cone.add(n)
        if n in driver:
            stack.extend(driver[n].ins)
    for _ in range(max_rounds):
        graph = nx.DiGraph()
        best = {}
        graph.add_node((root, 'o'))
        for v in cone - consts:
            opts = [o for o in match.options(v) if cost(o[0]) < INF]
            if opts:
                pick = min(opts, key=lambda o: cost(o[0]))
                best[v] = pick
                graph.add_edge((v, 'i'), (v, 'o'), capacity=cost(pick[0]))
            else:
                graph.add_edge((v, 'i'), (v, 'o'))
            if v in driver:
                for u in driver[v].ins:
                    if u not in consts:
                        graph.add_edge((u, 'o'), (v, 'i'))
            elif v not in consts:
                graph.add_edge('src', (v, 'i'))
        if 'src' not in graph:
            return 0.0, {}                   # the cone is constant
        try:
            value, (side, _) = nx.minimum_cut(graph, 'src', (root, 'o'))
        except nx.NetworkXUnbounded:
            return None
        if value == INF:
            return None
        cut = {v for v in cone if (v, 'i') in side and (v, 'o') not in side}
        bad = [v for v in cut if not match.prove(v, best[v])]
        if not bad:
            return value, {v: best[v] for v in cut}
    return None


def transplant_patch(session, target, root, inverted, cut):
    """A Patch copying golden logic from `root` down to the cut leaves."""
    from .session import Patch
    golden = session.golden
    driver = golden.driver_map()
    ops, ref, support = [], {}, set()

    def leaf(v):
        name, inv = cut[v]
        support.add(name)
        if not inv:
            return name
        out = session._fresh('eco_gi')
        ops.append(('not', [name], out))
        return out
    order, seen, stack = [], set(), [(root, False)]
    while stack:
        n, done = stack.pop()
        if n in cut or n in seen or n in (golden.const0, golden.const1):
            continue
        if done:
            seen.add(n)
            order.append(n)
            continue
        stack.append((n, True))
        if n not in driver:
            raise ValueError(f'golden net {n} is neither driven nor in the cut')
        for u in driver[n].ins:
            if u not in cut and u not in seen:
                stack.append((u, False))
    for v in cut:
        ref[v] = leaf(v)
    if golden.const0 is not None:
        ref[golden.const0] = "1'b0"
    if golden.const1 is not None:
        ref[golden.const1] = "1'b1"
    for v in order:
        g = driver[v]
        out = session._fresh('eco_g')
        ops.append((g.kind, [ref[u] for u in g.ins], out))
        ref[v] = out
    if inverted:
        out = session._fresh('eco_g')
        ops.append(('not', [ref[root]], out))
        ref[root] = out
    if not ops:
        return Patch(target, 'wire', ref[root], support=tuple(support))
    if ops[-1][2] != ref[root]:
        ops.append(('buf', [ref[root]], session._fresh('eco_g')))
    return Patch(target, 'gate', f'golden net {root}{" inverted" if inverted else ""}', ops=ops,
                 support=tuple(support))
