"""Low-cost ECO proposals with globally shared old-driver sources.

A source selector is shared across every rectification. The target count need
not be eight: buf/not outputs cancel their wire cost in the contest formula.
Original old drivers, all-fanout new target values and source-selection values
have disjoint SAT namespaces. Reachability excludes combinational cycles.
Search results remain unproved proposals; the application independently checks
the exact emitted patch on the original G1/R2 before accepting any improvement.
"""

from __future__ import annotations
import math
import time
from netx.sat.engine import Cnf, Tseitin, SatSolver
from netx.eco.constant_repair import _atmost, _values
from netx.eco.joint_resubstitution import _gate, _patch, _cycle_clause
from netx.sat.equiv import differing_outputs, _shared_pi, sample_differences
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.patch_artifact import apply, logical
from netx.eco.functional import vid


def _selectors(c, a, known, targets, max_cost, max_targets, allowed):
    """Exact finite program/cost constraints, including source-dependency DAGs.

    An original G1 DAG can acquire a cycle only through a selected copy of a
    global old source. Follow original fanins, stop at selected constants and
    record dependencies at selected copies. There are at most two sources, so
    excluding self edges and their two-source cycle suffices. Implications admit
    the least reachable set; a further original cut may still break a path.
    """
    slots = [[c.new_var() for n in known] for i in range(max_cost)]
    enabled = []
    for ss in slots:
        for n, v in zip(known, ss):
            if allowed is not None and n not in allowed:
                c.add([-v])
        _atmost(c, ss, 1)
        v = c.new_var()
        c.gate_or(v, ss)
        enabled.append(v)
    if max_cost == 2:
        c.add([-enabled[1], enabled[0]])
        for i, v in enumerate(slots[1]):
            c.add([-v] + slots[0][:i])
    labels = {t: [c.new_var() for i in range(2 + 2 * max_cost)] for t in targets}
    selected = {}
    for t, vs in labels.items():
        _atmost(c, vs, 1)
        v = c.new_var()
        c.gate_or(v, vs)
        selected[t] = v
        for j in range(max_cost):
            for z in vs[2 + 2 * j : 4 + 2 * j]:
                c.add([-z, enabled[j]])
    if max_targets is not None:
        _atmost(c, list(selected.values()), max_targets)
    # Both truth values share a single physical literal source. Unary
    # inversion is free in the contest formula; _shared_patch materializes it.
    constant_used = c.new_var()
    c.gate_or(constant_used, [v for t in targets for v in labels[t][:2]])
    _atmost(c, enabled + [constant_used], max_cost)
    dependencies = {(i, j): c.new_var() for i in range(max_cost) for j in range(max_cost) if i != j}
    for i, ss in enumerate(slots):
        reach_old = {n: c.new_var() for n in known}
        reach_new = {t: c.new_var() for t in targets}
        reach_actual = {n: reach_new[n] if n in reach_new else v for n, v in reach_old.items()}
        for n, flag in zip(known, ss):
            c.add([-flag, reach_old[n]])
        for g in a.gates:
            if g.out in reach_old:
                for n in g.ins:
                    if n in reach_actual:
                        c.add([-reach_old[g.out], reach_actual[n]])
        for t, vs in labels.items():
            c.add([-reach_new[t], selected[t], reach_old[t]])
            for j in range(max_cost):
                for flag in vs[2 + 2 * j : 4 + 2 * j]:
                    clause = [-reach_new[t], -flag]
                    if i != j:
                        clause.append(dependencies[i, j])
                    c.add(clause)
    if max_cost == 2:
        c.add([-dependencies[0, 1], -dependencies[1, 0]])
    choices = [v for ss in slots for v in ss] + [v for vs in labels.values() for v in vs]
    return {"slots": slots, "labels": labels, "selected": selected, "choices": choices}


def _encode(c, p, inputs, a, known, targets):
    old = {n: inputs[n] if n in inputs else c.new_var() for n in range(a.n_nets)}
    if a.const0 is not None:
        c.set_const(old[a.const0], False)
    if a.const1 is not None:
        c.set_const(old[a.const1], True)
    actual = dict(old)
    actual.update({t: c.new_var() for t in targets})
    for g in a.gates:
        _gate(c, g.kind, old[g.out], [actual[n] for n in g.ins])
    values = [c.new_var() for ss in p["slots"]]
    for value, ss in zip(values, p["slots"]):
        for sel, n in zip(ss, known):
            c.add([-sel, -value, old[n]])
            c.add([-sel, value, -old[n]])
    for t, vs in p["labels"].items():
        r = actual[t]
        z = old[t]
        sel = p["selected"][t]
        c.add([sel, -r, z])
        c.add([sel, r, -z])
        c.add([-vs[0], -r])
        c.add([-vs[1], r])
        for j, value in enumerate(values):
            for flag, f in [(vs[2 + 2 * j], value), (vs[3 + 2 * j], -value)]:
                c.add([-flag, -r, f])
                c.add([-flag, r, -f])
    return actual


def _shared_patch(nl, chosen):
    """Materialize one literal source and its free complementary polarity.

    The general joint emitter retains its own literal-value cost model. First
    use it to validate names, old-driver imports and the unshared DAG. Then
    replace the opposite literal by the first constant target's NEW value.
    That root has no dependencies, so sharing cannot introduce a cycle.
    Reapply and audit the exact new text before returning it.
    """
    text, composed, cost = _patch(nl, chosen)
    constants = [o for o in chosen if o["kind"] == "const"]
    if len({o["value"] for o in constants}) < 2:
        return text, composed, cost
    root = constants[0]
    root_name = vid(logical(nl.net_names[root["target"]]))
    for option in constants:
        if option["value"] == root["value"]:
            continue
        out = vid(logical(nl.net_names[option["target"]]))
        old = f"buf ({out},1'b{option['value']});"
        if text.count(old) != 1:
            raise ValueError("shared constant emitter statement mismatch")
        text = text.replace(old, f"not ({out},{root_name});", 1)
    expected = cost - 1
    if eco_patch_cost(text)["cost"] != expected:
        raise ValueError("shared constant source cost disagrees with materialized patch")
    return text, apply(nl, text), expected


def search(
    case,
    max_cost=2,
    max_targets=None,
    pool_cap=512,
    max_iterations=256,
    budget_s=600,
    support_bits=None,
):
    """Propose constants/copies/complements with actual source cost1 or2.

    pool_cap bounds considered original targets; max_targets=None permits all
    those points together. Optional support_bits restricts global old sources.
    The budget is cooperative between SAT calls; the owned worker is the hard
    deadline. Candidate/unknown never asserts full-artifact proof or optimality.
    """
    for name, value, cap in [
        ("max_cost", max_cost, 2),
        ("pool_cap", pool_cap, 512),
        ("max_iterations", max_iterations, 256),
    ]:
        if type(value) is not int or not 1 <= value <= cap:
            raise ValueError(f"{name} must be an integer1..{cap}")
    if max_targets is not None and (type(max_targets) is not int or not 1 <= max_targets <= 512):
        raise ValueError("max_targets must be null or an integer1..512")
    if (
        type(budget_s) not in (int, float)
        or not math.isfinite(budget_s)
        or not 0 < budget_s <= 1800
    ):
        raise ValueError("budget_s must be finite and in(0,1800]")
    start = time.monotonic()
    a, b = (case.g1, case.r2)
    for field in ("in_words", "out_words"):
        if {(w.name, w.width) for w in getattr(a, field)} != {
            (w.name, w.width) for w in getattr(b, field)
        }:
            raise ValueError("source-sharing public interface mismatch")
    diff = differing_outputs(a, b)
    roots = [n for w in a.out_words if w.name in diff for n in w.bits]
    cone, _ = a.fanin_cone(roots)
    eligible = list(dict.fromkeys([n for n in a.pis if n in cone] + case.candidate_targets(diff)))
    targets = eligible[:pool_cap]
    known = sorted((set(a.pis) | set(a.driver_map())) - {a.const0, a.const1})
    known = [n for n in known if n in a.net_names]
    if support_bits is not None and (
        not isinstance(support_bits, (list, tuple))
        or len(support_bits) > 512
        or any(type(n) is not int for n in support_bits)
        or len(set(support_bits)) != len(support_bits)
        or set(support_bits) - set(known)
    ):
        raise ValueError("support_bits must be at most512 unique original signal IDs")
    allowed = set(known[:512]) if support_bits is None else set(support_bits)
    base = Cnf()
    lp = _selectors(base, a, known, targets, max_cost, max_targets, allowed)
    learn = SatSolver(base)
    enc = Tseitin()
    names, ap, bp = _shared_pi(enc, a, b)
    vp = _selectors(enc.cnf, a, known, targets, max_cost, max_targets, allowed)
    actual = _encode(enc.cnf, vp, ap, a, known, targets)
    gold = enc.encode(b, bp)
    bg = {w.name: w for w in b.out_words}
    ds = []
    for w in a.out_words:
        for x, y in zip(w.bits, bg[w.name].bits):
            v = enc.cnf.new_var()
            enc.cnf.gate_xor2(v, actual[x], gold[y])
            ds.append(v)
    different = enc.cnf.new_var()
    enc.cnf.gate_or(different, ds)
    verify = SatSolver(enc.cnf)
    seen = set()
    history = []
    witnesses = []

    def trace(inputs, origin):
        key = tuple(sorted(inputs.items()))
        if key in seen:
            raise ValueError("repeated counterexample; program/learner mismatch")
        seen.add(key)
        pi = {}
        for w in a.in_words:
            for i, n in enumerate(w.bits):
                v = learn.new_var()
                learn.set_const(v, bool(inputs[w.name] >> i & 1))
                pi[n] = v
        actual = _encode(learn, lp, pi, a, known, targets)
        gold = _values(b, inputs)
        for w in a.out_words:
            for i, n in enumerate(w.bits):
                learn.set_const(actual[n], bool(gold[w.name][0] >> i & 1))
        witnesses.append({"inputs": inputs, "origin": origin})

    def finish(ok, reason, **extra):
        return dict(
            ok=ok,
            status="candidate" if ok else "unknown",
            reason=reason,
            seconds=time.monotonic() - start,
            history=history,
            witnesses=witnesses,
            target_pool_size=len(targets),
            target_total=len(eligible),
            support_pool_size=len(known) if allowed is None else len(allowed),
            original_signal_universe_size=len(known),
            max_cost=max_cost,
            max_targets=max_targets,
            method="factored global-old-driver unary CEGIS",
            scope="Unproved bounded proposal; no global optimum/infeasibility claim; exact artifact requires independent graph and raw-source proof",
            **extra,
        )

    if not targets:
        return finish(False, "no eligible differing-output target pool")
    if time.monotonic() - start >= budget_s:
        return finish(False, "budget exhausted in localization")
    seeds = [
        ("zero", {w.name: 0 for w in a.in_words}),
        ("one", {w.name: (1 << w.width) - 1 for w in a.in_words}),
    ] + [
        ("original-difference", w["inputs"])
        for w in (
            sample_differences(a, b, max_witnesses=8, max_checks=64)["witnesses"]
            if a.in_words
            else []
        )
    ]
    for origin, inputs in seeds:
        if tuple(sorted(inputs.items())) not in seen:
            trace(inputs, origin)
    for step in range(max_iterations):
        if time.monotonic() - start > budget_s:
            return finish(False, "budget exhausted")
        ok = learn.solve()
        row = {"query": step + 1, "learner_status": ok}
        history.append(row)
        if ok is not True:
            return finish(False, "bounded library exhausted" if ok is False else "learner unknown")
        mask = [learn.value(v) for v in lp["choices"]]
        supports = [
            next((n for n, v in zip(known, ss) if learn.value(v)), None) for ss in lp["slots"]
        ]
        chosen = []
        for t, vs in lp["labels"].items():
            label = next((i for i, v in enumerate(vs) if learn.value(v)), None)
            if label is None:
                continue
            if label < 2:
                o = {"target": t, "kind": "const", "inputs": [], "inverted": [], "value": label}
            else:
                o = {
                    "target": t,
                    "kind": "buf" if label % 2 == 0 else "not",
                    "inputs": [supports[(label - 2) // 2]],
                    "inverted": [False],
                }
            chosen.append(o)
        row["repairs"] = chosen

        def block():
            learn.add_clause([-v if on else v for v, on in zip(lp["choices"], mask)])

        label_ids = []
        slot_flags = {}
        for option in chosen:
            t = option["target"]
            label = next((i for i, v in enumerate(lp["labels"][t]) if learn.value(v)))
            label_ids.append(lp["labels"][t][label])
            if label >= 2:
                slot_flags[t] = lp["slots"][(label - 2) // 2][known.index(option["inputs"][0])]
        clause, cycle = _cycle_clause(a, chosen, label_ids, lp["selected"])
        if cycle is not None:
            clause += [-slot_flags[n] for kind, n in cycle if kind == "new" and n in slot_flags]
            row.update(invalid="cycle", cycle=cycle, blocking_clause=clause)
            learn.add_clause(list(dict.fromkeys(clause)))
            continue
        try:
            if chosen:
                text, composed, cost = _shared_patch(a, chosen)
            else:
                text, composed, cost = (None, a, 0)
        except ValueError as e:
            row["invalid"] = str(e)
            block()
            continue
        if cost > max_cost or max_targets is not None and len(chosen) > max_targets:
            raise RuntimeError("source/target cost encoding mismatch")
        ok = verify.solve([v if on else -v for v, on in zip(vp["choices"], mask)] + [different])
        row["counterexample_found"] = ok
        if ok is False:
            if not chosen:
                return finish(False, "unchanged graph")
            return finish(True, None, patch_verilog=text, cost=cost, repairs=chosen)
        if ok is None:
            return finish(False, "verifier unknown")
        inputs = {
            w.name: sum((int(verify.value(names[w.name, i])) << i for i in range(w.width)))
            for w in a.in_words
        }
        if _values(composed, inputs) == _values(b, inputs):
            raise ValueError("counterexample failed independent actual-patch replay")
        row.update(inputs=inputs, resimulation_checked=True)
        trace(inputs, "actual-patch-counterexample")
    return finish(False, "iteration cap")


def propose(case, text, *, max_cost=None, pool_cap=512, max_iterations=128, budget_s=60.0):
    """Use incumbent imports, two fanin levels, then a bounded global pool.

    Only the strict cost1/2 specialization is supported. It may move and add
    target points independently of the incumbent's output list. Every stage
    retains its own failure/unknown trace, not an inferred infeasibility result.
    """
    for name, value, cap in [("pool_cap", pool_cap, 512), ("max_iterations", max_iterations, 256)]:
        if type(value) is not int or not 1 <= value <= cap:
            raise ValueError(f"{name} must be an integer1..{cap}")
    if (
        type(budget_s) not in (int, float)
        or not math.isfinite(budget_s)
        or not 0 < budget_s <= 1800
    ):
        raise ValueError("budget_s must be finite and in(0,1800]")
    incumbent = eco_patch_cost(text)["cost"]
    if max_cost is None:
        max_cost = incumbent - 1
    if type(max_cost) is not int or not 1 <= max_cost <= 2 or max_cost >= incumbent:
        raise ValueError("strict incumbent-derived cost bound must be1 or2")
    start = time.monotonic()
    patch = parse_verilog_netlist(text)
    _, mapping = apply(case.g1, text, return_mapping=True)
    imports = sorted({mapping[w.bits[0]] for w in patch.in_words})
    drivers = case.g1.driver_map()
    known = (set(case.g1.pis) | set(drivers)) - {case.g1.const0, case.g1.const1}
    imports = [n for n in imports if n in known]
    expanded = set(imports)
    front = set(imports)
    for _ in range(2):
        front = {n for b in front if b in drivers for n in drivers[b].ins}
        expanded |= front
    expanded = sorted(expanded & known)
    all_sources = list(dict.fromkeys(imports + expanded + sorted(known)))
    phases = [
        ("incumbent-imports", imports),
        ("imports-plus-two-fanin-levels", expanded),
        ("all-original-signals", all_sources),
    ]
    history = []
    candidate = None
    for index, (name, support) in enumerate(phases):
        left = budget_s - (time.monotonic() - start)
        if left <= 0.01:
            break
        selected = support[:pool_cap]
        result = search(
            case,
            max_cost=max_cost,
            max_targets=None,
            pool_cap=pool_cap,
            max_iterations=max_iterations,
            budget_s=left / (len(phases) - index),
            support_bits=selected,
        )
        history.append(
            {
                "mode": name,
                "support_pool": selected,
                "support_total": len(support),
                "support_truncated": len(selected) < len(support),
                "result": result,
            }
        )
        if result.get("ok"):
            candidate = result
            break
    return {
        "ok": candidate is not None,
        "status": "candidate" if candidate else "unknown",
        "candidates": [candidate] if candidate else [],
        "method": "global shared old-driver unary source resynthesis",
        "incumbent_cost": incumbent,
        "max_cost": max_cost,
        "max_targets": None,
        "pool_cap": pool_cap,
        "max_iterations_per_phase": max_iterations,
        "phases": history,
        "seconds": time.monotonic() - start,
        "reason": None if candidate else "bounded source-sharing phases exhausted or timed out",
        "scope": "candidate only; up to pool_cap original targets together, bounded global support pools and cost1/2 unary library; actual full-artifact proof and global optimality are unproved",
        "budget_scope": "cooperative between phases and SAT calls; owned worker hard deadline is authoritative",
    }
