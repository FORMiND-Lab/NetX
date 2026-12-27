"""Untrusted search for gate-equation multiples and optional SAT carry lemmas."""

from __future__ import annotations

from collections import defaultdict
import random
import time

from netx.circuit.netlist import Netlist
from netx.poly import adders
from netx.poly.poly import Poly
from netx.poly.rewrite import _IndexedPoly

from .frontend import Pair, Problem
from .process import Budget

Trace = list[tuple[int, frozenset[int], int]]
Rule = tuple[Poly, Trace]


def _signatures(problem: Problem) -> list[int]:
    """Sample several densities to prune spurious carries before asking for LRAT."""
    rng = random.Random(0)
    values = [0, (1 << 3584) - 1]
    for _ in problem.inputs:
        v = rng.getrandbits(512)
        for density in (1, 2, 3, 6, 12, 24):
            r = rng.getrandbits(256)
            for _ in range(density - 1):
                r &= rng.getrandbits(256)
            v = (v << 512) | (r << 256) | (r ^ ((1 << 256) - 1))
        values.extend((v, v ^ values[1]))
    for l, r in problem.gates:
        v = values[l] & values[r]
        values.extend((v, v ^ values[1]))
    return values


def _schedule(problem: Problem, budget: adders.Budget) -> tuple[list[int], dict, dict, dict]:
    # Recover XOR cones for NetX's existing adder discovery. The proof trace
    # below expands through the actual ANDs including all complemented edges.
    first = len(problem.inputs) + 1
    nl = Netlist(n_nets=first + len(problem.gates), const0=0, pis=list(range(1, first)))
    alias = {n: 2 * n for n in range(nl.n_nets)}
    inv: dict[int, int] = {}

    def pin(lit: int) -> int:
        if lit % 2 == 0:
            return lit // 2
        if lit not in inv:
            inv[lit] = nl.new_net()
            alias[inv[lit]] = lit
            nl.add_gate("not", inv[lit], (lit // 2,))
        return inv[lit]

    deps = {}
    for i, (l, r) in enumerate(problem.gates, first):
        kind = "and"
        if l % 2 and r % 2 and min(l, r) // 2 >= first:
            a, b = problem.gates[l // 2 - first]
            if {a ^ 1, b ^ 1} == set(problem.gates[r // 2 - first]):
                l, r, kind = a, b, "xor"
        nl.add_gate(kind, i, (pin(l), pin(r)))
        deps[i] = [l // 2, r // 2]
    nl.pos = [pin(l) for pair in problem.outputs.values() for l in pair]

    matches, _ = adders._enumerate_cuts(nl, budget, 12)
    local = adders._local_relations(nl, matches)
    guesses = adders._proposals(nl, matches, local, budget, 72913)
    values = _signatures(problem)
    pairs: dict[int, dict] = {}
    carries: dict[int, dict] = {}
    used: set[int] = set()
    for q in local + guesses:
        budget.check()
        s, c = alias[q["sum"]], alias[q["carry"]]
        if s // 2 == c // 2 or s // 2 in used or c // 2 in used or min(s, c) // 2 < first:
            continue
        ls = [alias[n] ^ ph for n, ph in zip(q["leaves"], q["phases"])]
        leaves = [l // 2 for l in ls]
        if len(set(leaves)) != 3:
            continue
        a, b, d = (values[l] for l in ls)
        if ((a & b) | (a & d) | (b & d)) != values[c ^ q["carry_inverted"]]:
            continue
        macro = dict(
            sum=s // 2,
            carry=c // 2,
            leaves=leaves,
            literals=ls,
            si=s % 2 ^ q["sum_inverted"],
            ci=c % 2 ^ q["carry_inverted"],
        )
        pairs[s // 2] = carries[c // 2] = macro
        used.update((s // 2, c // 2))
    roots = [l // 2 for pair in problem.outputs.values() for l in pair]
    order, _ = adders._schedule_macros(roots, deps, pairs, carries, budget)
    return order, deps, pairs, carries


class _Search:
    def __init__(self, problem: Problem, budget: adders.Budget):
        self.problem = problem
        self.first = len(problem.inputs) + 1
        self.width = len(problem.outputs)
        self.budget = budget
        self.gates = problem.gates.copy()
        self.cuts: list[Pair] = []
        self.rules: dict[int, Rule] = {}

    def lit(self, l: int) -> Poly:
        v = Poly.var(l // 2, self.width)
        return Poly.const(1, self.width) - v if l % 2 else v

    def majority(self, carry: int, macro: dict) -> int:
        def gate(l: int, r: int) -> int:
            self.gates.append((l, r))
            return 2 * (self.first + len(self.gates) - 1)

        x, y, z = macro["literals"]
        ab, ac, bc = gate(x, y), gate(x, z), gate(y, z)
        maj = gate(gate(ab ^ 1, ac ^ 1), bc ^ 1) ^ 1
        rhs = maj ^ macro["ci"]
        self.cuts.append((2 * carry, rhs))
        return rhs

    def expand(self, i: int, leaves: list[int], carry: dict | None = None) -> Rule:
        if i in self.rules:
            return self.rules[i]
        todo = [i]
        nodes: set[int] = set()
        start = self.lit(2 * i)
        trace: Trace = []
        while todo:
            n = todo.pop()
            if n == 0 or n in nodes or n in leaves:
                continue
            if n < self.first or len(nodes) >= 20:
                if carry is None:
                    raise adders.ArithmeticLimit("unclosed local cone")
                start = self.lit(self.majority(i, carry))
                trace.append((2 * len(self.cuts) - 1, frozenset(), 1))
                nodes = set(range(self.first + len(self.gates) - 5, self.first + len(self.gates)))
                break
            nodes.add(n)
            todo.extend(l // 2 for l in self.gates[n - self.first])
        local = _IndexedPoly(start)
        for n in sorted(nodes, reverse=True):
            l, r = self.gates[n - self.first]
            trace.extend((2 * n, m - {n}, local.t[m]) for m in local.ix.get(n, ()))
            local.substitute(n, self.lit(l) * self.lit(r))
        if local.has_var(0):
            trace.extend((0, m - {0}, local.t[m]) for m in local.ix[0])
            local.substitute(0, Poly.const(0, self.width))
        self.rules[i] = local.to_poly(), trace
        return self.rules[i]

    def plan(self) -> list[dict] | None:
        order, deps, pairs, carries = _schedule(self.problem, self.budget)
        goal = Poly.const(0, self.width)
        for j, (l, r) in enumerate(self.problem.outputs.values()):
            goal.add_inplace(self.lit(l) - self.lit(r), 1 << j)
        poly = _IndexedPoly(goal)
        terms: dict[tuple[int, frozenset[int]], int] = defaultdict(int)
        work = 0
        for i in reversed(order):
            self.budget.check()
            if not poly.has_var(i):
                continue
            macro = pairs.get(i) or carries.get(i)
            q, trace = self.expand(i, macro["leaves"] if macro else deps[i], carries.get(i))
            if i in pairs:
                c = macro["carry"]
                cp, ct = self.expand(c, macro["leaves"], macro)
                # Replace the cubic part of the sum by twice its carry.
                factor = -2 if (macro["si"] ^ macro["ci"]) else 2
                q = q + (cp - self.lit(2 * c)).scale(factor)
                trace = trace + [(ref, m, factor * v) for ref, m, v in ct]
            work += len(trace) * len(poly.ix[i])
            if work > 250_000 or len(poly.t) > 5000:
                return None
            for m in poly.ix[i]:
                base = m - {i}
                for ref, other, v in trace:
                    terms[ref, base | other] += poly.t[m] * v
            poly.substitute(i, q)
        for m, v in poly.t.items():
            if 0 not in m:
                return None
            terms[0, m - {0}] += v
        multiples = [[ref, [sorted(m), v]] for (ref, m), v in terms.items() if v]
        extra = [list(p) for p in self.gates[len(self.problem.gates) :]]
        plan = [{"cuts": [list(p) for p in self.cuts]}] if self.cuts else []
        return plan + [{"algebra": [extra, multiples]}]


def propose(problem: Problem, budget: Budget) -> list[dict] | None:
    if (
        not 2 <= len(problem.outputs) <= 256
        or len(problem.gates) > 20_000
        or len({k.split("[")[0] for k in problem.outputs}) != 1
    ):
        return None
    # Reserve time for checked SAT fallback if elimination blows up.
    limit = min(4.0, 0.25 * budget.remaining())
    try:
        return _Search(problem, adders.Budget(time.monotonic() + limit)).plan()
    except adders.ArithmeticLimit:
        return None
