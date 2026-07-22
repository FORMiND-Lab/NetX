"""Gauss-Seidel coordinate-descent joint rectification driver.

Alternative to scripts/eco_joint.py's "one shared support" formulation --
see netx/eco/coordinate_descent.py for why: unit10's joint target was shown
(compression-aware greedy + BDD investigation) to have near-maximal entropy
over EVERY support found so far, an intrinsic wall for that approach.  This
driver instead lets each target discover its OWN, independently-sized
support, cycling target-by-target against a netlist where the others are
spliced in with their current best patch.

    python -m scripts.eco_coord <bench_dir> <unit ...>
"""

from __future__ import annotations

import json
import os
import sys
import time

from netx.eco.session import EcoSession
from netx.eco.coordinate_descent import coordinate_descent_solve

BEST = os.path.join("results", "eco_best")


def solve_unit(bench, unit, budget_s=240.0, per_target_budget_s=30.0,
              max_rounds=6):
    d = os.path.join(bench, unit)
    s = EcoSession(os.path.join(d, "F.v"), os.path.join(d, "G.v"))
    k = len(s.targets)
    t0 = time.time()
    r = coordinate_descent_solve(s, budget_s=budget_s,
                                 per_target_budget_s=per_target_budget_s,
                                 max_rounds=max_rounds)
    r["unit"] = unit
    r["k"] = k
    r["seconds"] = round(time.time() - t0, 1)
    if r.get("ok"):
        os.makedirs(BEST, exist_ok=True)
        existing = None
        p = os.path.join(BEST, f"{unit}.json")
        if os.path.exists(p):
            existing = json.load(open(p))
        if existing is None or not existing.get("cec") == "equiv" or \
                r["resource_cost"] < existing.get("cost", 1 << 30):
            rec = {"unit": unit, "targets": s.targets,
                   "per_target_support": {t: list(sup) for t, sup
                                          in r["supports"].items()},
                   "cost": r["resource_cost"], "cec": "equiv",
                   "multi_target": True, "n_targets": k,
                   "rounds": r["rounds"], "source": "coordinate_descent"}
            json.dump(rec, open(p, "w"), indent=1)
    return r


def main(argv):
    bench, units = argv[0], argv[1:]
    for u in units:
        try:
            r = solve_unit(bench, u)
        except Exception as e:      # noqa: BLE001
            print(f"{u}: ERROR {type(e).__name__}: {e}", flush=True)
            continue
        print(f"{u}: k={r.get('k')} ok={r.get('ok')} "
              f"weight={r.get('resource_cost','-')} rounds={r.get('rounds','-')} "
              f"({r.get('seconds','-')}s) {r.get('reason','')}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
