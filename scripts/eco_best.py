"""Durable best-known ECO patches, re-verifiable (reproducibility).

results/eco_best/<unit>.json holds, per single-target unit, the cheapest
CEC-verified rectification support an agent (or the greedy baseline) has found.
Record keeps a result only if it CEC-passes AND is cheaper than the stored one.

    python -m scripts.eco_best baseline <bench_dir> [unit ...]   # greedy seed
    python -m scripts.eco_best record  <bench_dir> <unit> <s1,s2,...>
    python -m scripts.eco_best verify  <bench_dir> [unit ...]     # re-CEC store
    python -m scripts.eco_best board   <bench_dir>
"""

from __future__ import annotations

import json
import os
import sys
import time

from netx.eco.session import EcoSession
from netx.eco.formal import RectifyFormal

BEST = os.path.join("results", "eco_best")


def _path(unit):
    return os.path.join(BEST, f"{unit}.json")


def _load(unit):
    p = _path(unit)
    return json.load(open(p)) if os.path.exists(p) else None


def _units(bench, args):
    if args:
        return args
    return sorted(d for d in os.listdir(bench)
                  if d.startswith("unit") and
                  os.path.exists(os.path.join(bench, d, "F.v")))


def _session(bench, unit):
    d = os.path.join(bench, unit)
    return EcoSession(os.path.join(d, "F.v"), os.path.join(d, "G.v"))


def _cec(s, target, support, abc_timeout=60.0):
    """Realise a function over `support` (refining on cex) and CEC it."""
    for _ in range(40):
        p = s._realize(target, support)
        res = s.verify(p, abc_timeout)
        if res["ok"]:
            return True, p
        if not res.get("cex"):
            return False, None
        s._add_patterns([res["cex"]])
    return False, None


def greedy(s, target, budget_s=180.0, max_steps=60):
    """Grow a support by adding the cheapest SAT-distinguisher each step."""
    s._cur_target = target
    rf = RectifyFormal(s, target)
    sup: list[str] = []
    t0 = time.time()
    for _ in range(max_steps):
        if time.time() - t0 > budget_s:
            return None
        ok, pair = rf.validate(sup)
        if ok is True:
            break
        if pair is None:
            return None
        vals = s._eval_two(pair[0], pair[1])
        cand = sorted((n for n, (a, b) in vals.items() if a != b), key=s.w)
        if not cand:
            return None
        sup.append(cand[0])
    # minimize
    for x in sorted(sup, key=s.w, reverse=True):
        trial = [y for y in sup if y != x]
        v, _ = rf.validate(trial)
        if v is True:
            sup = trial
    return sup


def _target(s):
    return s.targets[0]


def record(bench, unit, support, source="agent"):
    s = _session(bench, unit)
    t = _target(s)
    ok, p = _cec(s, t, support)
    if not ok:
        print(f"{unit}: REJECT (CEC failed) support={support}")
        return False
    cost = sum(s.w(x) for x in support)
    prev = _load(unit)
    if prev and prev.get("cec") == "equiv" and prev["cost"] <= cost:
        print(f"{unit}: keep existing cost {prev['cost']} (<= {cost})")
        return False
    os.makedirs(BEST, exist_ok=True)
    json.dump({"unit": unit, "target": t, "support": list(support),
               "cost": cost, "cec": "equiv", "gates": p.cost,
               "source": source, "n_pi": len(s.impl.pis)},
              open(_path(unit), "w"), indent=1)
    print(f"{unit}: RECORDED cost {cost} (prev {prev['cost'] if prev else '-'})")
    return True


def baseline(bench, units):
    for u in units:
        s = _session(bench, u)
        if len(s.targets) != 1:
            print(f"{u}: multi-target ({len(s.targets)}) — skip"); continue
        t = _target(s)
        try:
            sup = greedy(s, t)
        except Exception as e:  # noqa: BLE001
            print(f"{u}: greedy error {type(e).__name__}: {e}"); continue
        if sup is None:
            print(f"{u}: greedy did not converge in budget"); continue
        record(bench, u, sup, source="greedy-baseline")


def optimal(bench, units, budget_s=600.0):
    from netx.eco.optimal import optimal_support
    for u in units:
        s = _session(bench, u)
        if len(s.targets) != 1:
            print(f"{u}: multi-target ({len(s.targets)}) — skip"); continue
        t = _target(s)
        t0 = time.time()
        try:
            sup, cost, opt = optimal_support(s, t, budget_s=budget_s)
        except Exception as e:  # noqa: BLE001
            print(f"{u}: optimal error {type(e).__name__}: {e}"); continue
        dt = time.time() - t0
        if sup is None:
            print(f"{u}: infeasible/uncoverable ({dt:.0f}s)"); continue
        tag = "OPTIMAL" if opt else "best-so-far"
        print(f"{u}: {tag} support cost {cost} n={len(sup)} ({dt:.0f}s)")
        record(bench, u, sup, source=("milp-optimal" if opt else "milp-partial"))


def sizes(bench, units):
    """Measure each record's patch in the paper's axis (optimized AIG size) and
    annotate the record, so board shows both the 2017 weight and the patch size."""
    from netx.eco.patchgen import patch_size
    for u in units:
        rec = _load(u)
        if not rec:
            continue
        s = _session(bench, u)
        ps = patch_size(s, rec["target"], rec["support"])
        rec["aig_nodes"] = ps.get("aig_nodes")
        rec["patch_gates_raw"] = ps.get("patch_gates_raw")
        json.dump(rec, open(_path(u), "w"), indent=1)
        print(f"{u}: weight {rec['cost']}  aig_nodes {ps.get('aig_nodes')}  "
              f"raw {ps.get('patch_gates_raw')}")


def verify(bench, units):
    for u in units:
        rec = _load(u)
        if not rec:
            print(f"{u}: no record"); continue
        s = _session(bench, u)
        ok, p = _cec(s, rec["target"], rec["support"])
        print(f"{u}: {'OK' if ok else 'FAIL'} cost {rec['cost']} "
              f"support={rec['support']}")


def board(bench, _units_ignored=None):
    us = sorted(os.listdir(BEST)) if os.path.exists(BEST) else []
    print(f"{'unit':8} {'cost':>7} {'cec':>6} {'#sup':>5} {'source'}")
    for f in us:
        if not f.endswith(".json"):
            continue
        r = json.load(open(os.path.join(BEST, f)))
        print(f"{r['unit']:8} {r['cost']:>7} {r['cec']:>6} "
              f"{len(r['support']):>5} {r.get('source','')}")


def main(argv):
    cmd, bench, rest = argv[0], argv[1], argv[2:]
    if cmd == "baseline":
        baseline(bench, _units(bench, rest))
    elif cmd == "optimal":
        bs = 600.0
        if rest and rest[0].startswith("budget="):
            bs = float(rest[0].split("=")[1]); rest = rest[1:]
        optimal(bench, _units(bench, rest), bs)
    elif cmd == "record":
        record(bench, rest[0], rest[1].split(","))
    elif cmd == "verify":
        verify(bench, _units(bench, rest))
    elif cmd == "sizes":
        sizes(bench, _units(bench, rest))
    elif cmd == "board":
        board(bench)
    else:
        print(__doc__); return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
