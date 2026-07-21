"""Joint multi-output rectification for the ICCAD-2017 multi-target units.

    python -m scripts.eco_joint <bench_dir> <unit ...>

Records each solved unit to results/eco_best/<unit>.json (joint support + per-
target functions, resource weight, abc-CEC).  Only k <= 4 targets are tractable
(the validator encodes 2^k circuit copies).
"""

from __future__ import annotations

import json
import os
import sys
import time

from netx.eco.session import EcoSession
from netx.eco.joint import JointRectify

BEST = os.path.join("results", "eco_best")


def solve_unit(bench, unit, budget_s=180.0):
    d = os.path.join(bench, unit)
    s = EcoSession(os.path.join(d, "F.v"), os.path.join(d, "G.v"))
    k = len(s.targets)
    if k > 4:
        return {"unit": unit, "ok": False, "reason": f"k={k} > 4 (intractable)"}
    jr = JointRectify(s)
    t0 = time.time()
    r = jr.solve(budget_s=budget_s)
    r["unit"] = unit
    r["k"] = k
    r["seconds"] = round(time.time() - t0, 1)
    if r.get("ok"):
        os.makedirs(BEST, exist_ok=True)
        rec = {"unit": unit, "targets": s.targets, "support": r["support"],
               "cost": r["resource_cost"], "cec": "equiv", "multi_target": True,
               "n_targets": k, "source": "joint"}
        json.dump(rec, open(os.path.join(BEST, f"{unit}.json"), "w"), indent=1)
    return r


def main(argv):
    bench, units = argv[0], argv[1:]
    for u in units:
        try:
            r = solve_unit(bench, u)
        except Exception as e:      # noqa: BLE001
            print(f"{u}: ERROR {type(e).__name__}: {e}", flush=True)
            continue
        print(f"{u}: k={r.get('k')} ok={r.get('ok')} cec={r.get('cec','-')} "
              f"weight={r.get('resource_cost','-')} nsup={r.get('n_support','-')} "
              f"({r.get('seconds','-')}s) {r.get('reason','')}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
