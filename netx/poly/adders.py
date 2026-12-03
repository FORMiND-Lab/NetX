"""Fresh, view-scoped adder identities and exact PI Boolean polynomials.

Simulation proposes identities; only an exact cut truth table or UNSAT on the
same immutable input view admits one. These internal relations never enter the
word overlay. Each call reconstructs all facts, with bounded work and output.
"""

from __future__ import annotations
from dataclasses import dataclass
import collections
import itertools
import time
import numpy as np
from netx.circuit.netlist import Netlist, Gate, Word, GATE_TYPES
from netx.circuit.sim import simulate
from netx.domain.identity import digest
from netx.poly.poly import Poly
from netx.poly.rewrite import _IndexedPoly, _gate_poly
from netx.sat.engine import Tseitin, SatSolver


class ArithmeticLimit(ValueError):
    """A bounded method exhausted work; it established no missing identity."""


@dataclass(frozen=True)
class Budget:
    deadline: float

    def check(self):
        if time.monotonic() >= self.deadline:
            raise ArithmeticLimit("arithmetic deadline")


def _snapshot(nl):
    """Rebuild caches and reject ambiguous symbolic input/driver namespaces."""
    if len(nl.gates) > 500000:
        raise ArithmeticLimit("gate limit")
    words = nl.in_words + nl.out_words
    if not nl.out_words or any(not w.bits or len(w.bits) > 4096 for w in words):
        raise ValueError("unsupported word width")
    if len({w.name for w in words}) != len(words):
        raise ValueError("ambiguous word names")
    if len(set(nl.pis)) != len(nl.pis) or nl.pis != [b for w in nl.in_words for b in w.bits]:
        raise ValueError("ambiguous PI bit namespace")
    if nl.pos != [b for w in nl.out_words for b in w.bits]:
        raise ValueError("output bit ordering mismatch")
    constants = {n for n in (nl.const0, nl.const1) if n is not None}
    if nl.const0 is not None and nl.const0 == nl.const1:
        raise ValueError("aliased constants")
    outputs = [g.out for g in nl.gates]
    if (
        len(set(outputs)) != len(outputs)
        or (set(outputs) | constants) & set(nl.pis)
        or set(outputs) & constants
    ):
        raise ValueError("ambiguous drivers")
    known = set(outputs) | set(nl.pis) | constants
    if any(type(n) is not int or not 0 <= n < nl.n_nets for n in known | set(nl.pos)):
        raise ValueError("invalid bit identity")
    for g in nl.gates:
        if g.kind not in GATE_TYPES or not g.ins or g.kind in ("not", "buf") and len(g.ins) != 1:
            raise ValueError("unsupported primitive")
        if not set(g.ins) <= known:
            raise ValueError("undriven primitive input")
    if not set(nl.pos) <= known:
        raise ValueError("undriven output")
    fresh = Netlist(
        name=nl.name,
        n_nets=nl.n_nets,
        net_names=dict(nl.net_names),
        gates=[Gate(g.kind, g.out, tuple(g.ins)) for g in nl.gates],
        pis=list(nl.pis),
        pos=list(nl.pos),
        in_words=[Word(w.name, list(w.bits), True) for w in nl.in_words],
        out_words=[Word(w.name, list(w.bits), False) for w in nl.out_words],
        const0=nl.const0,
        const1=nl.const1,
    )
    # Validate every driver, including dead logic, independently of legacy
    # topology caches. A back edge must never become a free symbolic source.
    driver = fresh.driver_map()
    color = {}
    for root in driver:
        if color.get(root) == 2:
            continue
        color[root] = 1
        pending = [(root, iter(driver[root].ins))]
        while pending:
            current, children = pending[-1]
            try:
                child = next(children)
            except StopIteration:
                color[current] = 2
                pending.pop()
                continue
            if child not in driver or color.get(child) == 2:
                continue
            if color.get(child) == 1:
                raise ValueError("cyclic arithmetic input view")
            color[child] = 1
            pending.append((child, iter(driver[child].ins)))
    fresh.topo_gates()
    return fresh


def view_digest(nl):
    return digest(
        {
            "gates": [(g.kind, g.out, g.ins) for g in nl.gates],
            "inputs": [(w.name, w.bits) for w in nl.in_words],
            "outputs": [(w.name, w.bits) for w in nl.out_words],
            "const0": nl.const0,
            "const1": nl.const1,
        }
    )


def _combine(kind, a, b):
    if kind in ("and", "nand"):
        return a & b
    if kind in ("or", "nor"):
        return a | b
    if kind in ("xor", "xnor"):
        return a ^ b
    raise ValueError(kind)


def _cut_table(nl, root, leaves):
    driver = nl.driver_map()
    mask = 0xff
    a, b, c = leaves
    values = {a: 0xaa, b: 0xcc, c: 0xf0}
    if nl.const0 is not None:
        values[nl.const0] = 0
    if nl.const1 is not None:
        values[nl.const1] = mask
    stack = [(root, False)]
    while stack:
        if len(values) > 20000:
            raise ArithmeticLimit("cut truth-table work limit")
        n, done = stack.pop()
        if n in values:
            continue
        g = driver[n]
        if not done:
            stack.append((n, True))
            stack.extend((d, False) for d in g.ins if d not in values)
            continue
        xs = [values[d] for d in g.ins]
        if g.kind in ("buf", "not"):
            v = xs[0]
        else:
            v = xs[0]
            for a in xs[1:]:
                v = _combine(g.kind, v, a)
        if g.kind in ("not", "nand", "nor", "xnor"):
            v ^= mask
        values[n] = v
    return values[root]


def _contains_subset(triple, cuts):
    a, b, c = triple
    return (triple in cuts or () in cuts or (a,) in cuts or (b,) in cuts or (c,) in cuts
            or (a, b) in cuts or (a, c) in cuts or (b, c) in cuts)


def _merge_cuts(left, right):
    """Return exactly the compatible unions of sorted cuts with at most three leaves."""
    merged = {cut for cut in left if len(cut) == 3 and _contains_subset(cut, right)}
    short_right = []
    for cut in right:
        if len(cut) < 3:
            short_right.append(cut)
        elif cut not in merged and _contains_subset(cut, left):
            merged.add(cut)
    # A union containing a full cut was handled by membership above. Only
    # smaller cuts can create a result that was absent from both operands.
    for cut in left:
        if len(cut) == 3:
            continue
        for other in short_right:
            leaves = {*cut, *other}
            if len(leaves) <= 3:
                merged.add(tuple(sorted(leaves)))
    return merged


def _enumerate_cuts(nl, budget, cap=24):
    start = time.monotonic()
    cuts = {n: {(n,)} for n in nl.pis}
    if nl.const0 is not None:
        cuts[nl.const0] = {()}
    if nl.const1 is not None:
        cuts[nl.const1] = {()}
    all_matches = {}
    hist = collections.Counter()
    records = 0
    for ix, g in enumerate(nl.fanin_cone(nl.pos)[1]):
        budget.check()
        out = set(cuts[g.ins[0]])
        for n in g.ins[1:]:
            merged = _merge_cuts(out, cuts[n])
            out = set(sorted(merged, key=lambda c: (len(c), c))[:cap])
        for c in out:
            if len(c) == 3:
                records += 1
                if records > 4000000:
                    raise ArithmeticLimit("cut record limit")
                all_matches.setdefault(c, []).append((g.out, _cut_table(nl, g.out, c)))
        cuts[g.out] = {(g.out,)} | set(sorted(out, key=lambda c: (len(c), c))[: cap - 1])
        hist[len(cuts[g.out])] += 1
    return all_matches, {
        "seconds": time.monotonic() - start,
        "cut_keys": len(all_matches),
        "hist": dict(hist),
    }


def _local_relations(nl, all_matches):
    pairs = []
    used = set()
    patterns = {}
    for phases in itertools.product([0, 1], repeat=3):
        table = 0
        for a in range(8):
            bits = [((a >> i) & 1) ^ phases[i] for i in range(3)]
            table |= (sum(bits) >= 2) << a
        patterns[table] = (phases, False)
        patterns[table ^ 255] = (phases, True)
    for leaves, entries in all_matches.items():
        sums = [(n, t) for n, t in entries if t in (0x96, 0x69)]
        carries = [(n, t) for n, t in entries if t in patterns]
        for s, st in sums:
            for c, ct in carries:
                if s == c or s in used or c in used:
                    continue
                phases, cinv = patterns[ct]
                sinv = st != (0x96 if sum(phases) % 2 == 0 else 0x69)
                for x in range(8):
                    assert (((st >> x) & 1) ^ sinv) + 2 * (((ct >> x) & 1) ^ cinv) == sum(
                        ((x >> i) & 1) ^ p for i, p in enumerate(phases)
                    )
                pairs.append(
                    {
                        "sum": s,
                        "carry": c,
                        "leaves": leaves,
                        "phases": phases,
                        "sum_inverted": sinv,
                        "carry_inverted": cinv,
                    }
                )
                used.update((s, c))
                break
    return pairs


def _order_or_cycle(roots, deps, budget):
    """Return a dependency order or an actual directed cycle, without recursion."""
    order = []
    color = {}
    path = []
    positions = {}
    for root in roots:
        if root not in deps or color.get(root) == 2:
            continue
        color[root] = 1
        positions[root] = 0
        path = [root]
        pending = [(root, iter(deps[root]))]
        while pending:
            budget.check()
            current, children = pending[-1]
            try:
                child = next(children)
            except StopIteration:
                color[current] = 2
                order.append(current)
                pending.pop()
                positions.pop(current)
                path.pop()
                continue
            if child not in deps or color.get(child) == 2:
                continue
            if color.get(child) == 1:
                return None, path[positions[child] :] + [child]
            color[child] = 1
            positions[child] = len(path)
            path.append(child)
            pending.append((child, iter(deps[child])))
    return order, None


def _schedule_macros(roots, original_deps, pairs, carries, budget):
    """Remove cyclic optimizations, restoring both original endpoint drivers.

    Independently valid original-view identities can introduce rewrite cycles,
    especially after BUF/NOT aliasing. Discarding such a relation only removes
    an optimization; the remaining facts retain their original proof domain.
    The actual source DAG was separately validated before any relations exist.
    """
    discarded = []
    priority = {n: i for i, n in enumerate(pairs)}
    while True:
        budget.check()
        deps = dict(original_deps)
        for n, p in pairs.items():
            deps[n] = list(p["leaves"]) + [p["carry"]]
        for n, p in carries.items():
            deps[n] = list(p["leaves"])
        order, cycle = _order_or_cycle(roots, deps, budget)
        if cycle is None:
            return order, {
                "discarded_macros": len(discarded),
                "discarded_relation_digest": digest(discarded),
                "cycle_examples": discarded[:8],
            }
        owners = {
            n if n in pairs else carries[n]["sum"] for n in cycle if n in pairs or n in carries
        }
        if not owners:
            raise ValueError("cycle in original arithmetic dependencies")
        # Preserve earlier/higher-priority proved relations when possible.
        chosen = max(owners, key=lambda n: priority[n])
        relation = pairs.pop(chosen)
        del carries[relation["carry"]]
        discarded.append({"sum": chosen, "carry": relation["carry"], "cycle": cycle})


def _rewrite(nl, bits, pairs, budget, cap=200000, *, backend="sparse"):
    if backend not in ("sparse", "weighted"):
        raise ValueError("invalid polynomial backend")
    start = time.monotonic()
    width = len(bits)
    one = Poly.const(1, width)
    alias = {n: (n, False) for n in nl.pis}
    for n in [nl.const0, nl.const1]:
        if n is not None:
            alias[n] = (n, False)
    gate = {}
    for g in nl.topo_gates():
        if g.kind in ("buf", "not"):
            root, phase = alias[g.ins[0]]
            alias[g.out] = (root, phase ^ (g.kind == "not"))
        else:
            alias[g.out] = (g.out, False)
            gate[g.out] = g
    pair = {}
    carries = {}
    used = set()
    for p in pairs:
        s, si = alias[p["sum"]]
        c, ci = alias[p["carry"]]
        if s == c or s in used or c in used or s not in gate or c not in gate:
            continue
        refs = [alias[n] for n in p["leaves"]]
        q = dict(
            p,
            sum=s,
            carry=c,
            sum_inverted=si ^ p["sum_inverted"],
            carry_inverted=ci ^ p["carry_inverted"],
            leaves=[n for n, i in refs],
            phases=[i ^ old for (n, i), old in zip(refs, p["phases"])],
        )
        pair[s] = q
        carries[c] = q
        used.update((s, c))

    def v(n):
        root, inv = alias[n]
        p = (
            Poly.const(0, width)
            if root == nl.const0
            else one if root == nl.const1 else Poly.var(root, width)
        )
        return one - p if inv else p

    original_deps = {n: [alias[i][0] for i in g.ins] for n, g in gate.items()}
    order, cycle_info = _schedule_macros(
        [alias[n][0] for n in bits], original_deps, pair, carries, budget
    )
    initial = Poly.const(0, width)
    for i, b in enumerate(bits):
        initial.add_inplace(v(b), 1 << i)
    weighted = backend == "weighted"
    if weighted:
        from .weighted_moment import WeightedPolynomial, WeightedLimit
        variables = list(dict.fromkeys(list(reversed(order)) + list(nl.pis)))
        poly = WeightedPolynomial(initial, variables, budget)
    else:
        poly = _IndexedPoly(initial)
    maximum = 0 if weighted else len(poly.t)
    used_count = 0
    processed = 0

    def weighted_row(result, reason=None):
        return {
            "status": "completed" if result is not None else (
                "term-cap" if reason and "explicit-term" in reason else "weighted-bound"
            ),
            "reason": reason, "terms": len(result.t) if result is not None else None,
            "processed": processed, "macros_used": used_count,
            "normalized_macros": len(pair), "cycle_pruning": cycle_info,
            "aliases_removed": len(alias) - len(gate) - len(nl.pis),
            "seconds": time.monotonic() - start, **poly.statistics(),
        }
    for n in reversed(order):
        budget.check()
        if not poly.has_var(n):
            continue
        if n in pair:
            p = pair[n]
            q = Poly.const(0, width)
            for leaf, inv in zip(p["leaves"], p["phases"]):
                q.add_inplace(one - v(leaf) if inv else v(leaf))
            carry = one - v(p["carry"]) if p["carry_inverted"] else v(p["carry"])
            q.add_inplace(carry, -2)
            if p["sum_inverted"]:
                q = one - q
            used_count += 1
        elif n in carries:
            p = carries[n]
            a, b, c = [
                one - v(leaf) if inv else v(leaf) for leaf, inv in zip(p["leaves"], p["phases"])
            ]
            q = a * b + a * c + b * c - (a * b * c).scale(2)
            if p["carry_inverted"]:
                q = one - q
        else:
            if len(gate[n].ins) > 8:
                raise ArithmeticLimit("primitive arithmetic fanin limit")
            q = _gate_poly(gate[n], width, v)
        if weighted:
            try:
                poly.substitute(n, q)
            except WeightedLimit as exc:
                return None, weighted_row(None, str(exc))
            processed += 1
            continue
        projected = len(poly.t) + len(poly.ix.get(n, ())) * max(0, len(q.t) - 1)
        if projected > cap:
            return None, {
                "status": "term-cap",
                "projected": projected,
                "terms": len(poly.t),
                "max_terms": maximum,
                "processed": processed,
                "macros_used": used_count,
                "normalized_macros": len(pair),
                "cycle_pruning": cycle_info,
                "aliases_removed": len(alias) - len(gate) - len(nl.pis),
                "seconds": time.monotonic() - start,
            }
        poly.substitute(n, q)
        maximum = max(maximum, len(poly.t))
        processed += 1
    if weighted:
        try:
            result = poly.to_poly(cap)
        except WeightedLimit as exc:
            return None, weighted_row(None, str(exc))
        return result, weighted_row(result)
    return poly.to_poly(), {
        "status": "completed",
        "terms": len(poly.t),
        "max_terms": maximum,
        "processed": processed,
        "macros_used": used_count,
        "normalized_macros": len(pair),
        "cycle_pruning": cycle_info,
        "aliases_removed": len(alias) - len(gate) - len(nl.pis),
        "seconds": time.monotonic() - start,
    }


def _proposals(nl, matches, base, budget, seed):
    rank = {g.out: i for i, g in enumerate(nl.topo_gates())}
    driver = nl.driver_map()
    rng = np.random.default_rng(seed)
    values = simulate(nl, {n: rng.integers(0, 1 << 64, size=4, dtype=np.uint64) for n in nl.pis}, 4)
    mask = (1 << 256) - 1
    sigs = {n: int.from_bytes(a.tobytes(), "little") for n, a in values.items()}
    index = {}
    for n, s in sigs.items():
        index.setdefault(s, []).append(n)
    existing = {(tuple(p["leaves"]), p["sum"], p["carry"]) for p in base}
    seen = set()
    proposals = []

    po_set = set(nl.pos)
    base_sums = {p["sum"] for p in base}

    def ordered():
        proposals.sort(
            key=lambda p: (
                0 if p["sum"] in po_set else (1 if p["sum"] not in base_sums else 2),
                -rank[p["sum"]],
                abs(rank[p["sum"]] - rank[p["carry"]]),
                int(driver[p["carry"]].kind in ("not", "buf")),
            )
        )
        return proposals

    for leaves, entries in matches.items():
        budget.check()
        for s, st in entries:
            if st not in (0x96, 0x69):
                continue
            low = max(rank.get(n, -1) for n in leaves)
            for phase in itertools.product([0, 1], repeat=3):
                if phase[0]:
                    continue
                a, b, c = [sigs[n] ^ mask if inv else sigs[n] for n, inv in zip(leaves, phase)]
                want = (a & b) | (a & c) | (b & c)
                for ci in (False, True):
                    for carry in index.get(want ^ mask if ci else want, []):
                        if (
                            carry == s
                            or rank.get(carry, -1) <= low
                            or (leaves, s, carry) in existing
                        ):
                            continue
                        key = (leaves, s, carry, phase, ci)
                        if key in seen:
                            continue
                        seen.add(key)
                        proposals.append(
                            {
                                "sum": s,
                                "carry": carry,
                                "leaves": leaves,
                                "phases": phase,
                                "sum_inverted": st != (0x96 if sum(phase) % 2 == 0 else 0x69),
                                "carry_inverted": ci,
                            }
                        )
                        if len(proposals) >= 250000:
                            return ordered()
    return ordered()


def _certify_carry(solver, lits, p, conflicts):
    a, b, c = [-lits[n] if inv else lits[n] for n, inv in zip(p["leaves"], p["phases"])]
    terms = []
    for x, y in ((a, b), (a, c), (b, c)):
        v = solver.new_var()
        solver.gate_and(v, [x, y])
        terms.append(v)
    expected = solver.new_var()
    solver.gate_or(expected, terms)
    actual = -lits[p["carry"]] if p["carry_inverted"] else lits[p["carry"]]
    diff = solver.new_var()
    solver.gate_xor2(diff, expected, actual)
    return solver.solve([diff], conflicts=conflicts)


def recover_polynomials(
    nl, *, deadline, max_terms=200000, max_queries=16384, cut_cap=24, conflicts=1000, seed=72913,
    backend="sparse"
):
    """Return exact original-view polynomials, never a sampled approximation.

    ``None`` outputs mean bounded failure. Facts hold for every independent PI
    of THIS nl, including free cuts if this is a focused view. No facts or
    proof labels from another view/session are accepted. The host worker must
    enforce the hard wall-clock limit around individual native solver calls.
    """
    started = time.monotonic()
    budget = Budget(deadline)
    budget.check()
    for n, lo, hi in (
        (max_terms, 1, 1000000),
        (max_queries, 0, 65536),
        (cut_cap, 2, 64),
        (conflicts, 1, 1000000),
    ):
        if isinstance(n, bool) or not isinstance(n, int) or not lo <= n <= hi:
            raise ValueError("invalid arithmetic bound")
    if type(backend) is not str or backend not in ("sparse", "weighted"):
        raise ValueError("invalid polynomial backend")
    nl = _snapshot(nl)
    report = {
        "method": "certified-adder-boolean-polynomial",
        "view_digest": view_digest(nl),
        "domain": "every independent bit of the current input view; no legal-input restriction needed",
        "simulation_policy": "256 deterministic proposals only; never proof",
        "seed": seed,
        "max_terms": max_terms,
        "polynomial_backend": backend,
        "max_queries": max_queries,
        "cut_cap": cut_cap,
        "conflicts_per_query": conflicts,
    }
    matches, report["cuts"] = _enumerate_cuts(nl, budget, cut_cap)
    base = _local_relations(nl, matches)
    report["bounded_sat_available"] = SatSolver.supports_conflict_budget()
    proposals = (
        _proposals(nl, matches, base, budget, seed)
        if max_queries and report["bounded_sat_available"]
        else []
    )
    accepted = []
    used = set()
    counts = {"proved": 0, "refuted": 0, "unknown": 0}
    if proposals:
        budget.check()
        po_set = set(nl.pos)
        base_sums = {p["sum"] for p in base}
        now_sat = time.monotonic()
        rem_sat = max(0.0, deadline - now_sat)
        # Reserve >=45% of remaining budget for polynomial rewriting so large circuits
        # with thousands of internal CSA proposals never starve `_rewrite`.
        po_sat_deadline = now_sat + rem_sat * 0.55
        internal_sat_deadline = now_sat + min(rem_sat * 0.35, 6.0)
        enc = Tseitin()
        lits = enc.encode(nl, {n: enc.cnf.new_var() for n in nl.pis})
        solver = SatSolver(enc.cnf)
        try:
            for p in proposals:
                budget.check()
                is_po = p["sum"] in po_set
                t_now = time.monotonic()
                if is_po:
                    if t_now >= po_sat_deadline:
                        break
                else:
                    if t_now >= internal_sat_deadline:
                        break
                    # Skip redundant SAT queries on internal nodes already locally certified
                    # once we've spent >2s certifying non-local proposals.
                    if p["sum"] in base_sums and (t_now - now_sat) > 2.0:
                        break
                if sum(counts.values()) >= max_queries:
                    break
                if p["sum"] in used or p["carry"] in used:
                    continue
                answer = _certify_carry(solver, lits, p, conflicts)
                status = "proved" if answer is False else "refuted" if answer is True else "unknown"
                counts[status] += 1
                if answer is False:
                    accepted.append(p)
                    used.update((p["sum"], p["carry"]))
        finally:
            solver.close()
        del solver, enc, lits
    selected = list(accepted)
    for p in base:
        if p["sum"] not in used and p["carry"] not in used:
            selected.append(p)
            used.update((p["sum"], p["carry"]))
    report.update(
        local_relations=len(base),
        proposals=len(proposals),
        queries=counts,
        selected_relations=len(selected),
        relation_digest=digest(selected),
    )
    outputs = {}
    rows = []
    for w in nl.out_words:
        budget.check()
        poly, row = _rewrite(nl, w.bits, selected, budget, max_terms, backend=backend)
        if poly is not None and poly.variables() - set(nl.pis):
            raise ValueError("uneliminated non-input variables")
        outputs[w.name] = poly
        rows.append(
            dict(
                row,
                po=w.name,
                width=w.width,
                polynomial_digest=(
                    digest(sorted((sorted(k), v) for k, v in poly.t.items()))
                    if poly is not None
                    else None
                ),
            )
        )
    report.update(outputs=rows, seconds=time.monotonic() - started)
    return outputs, report
