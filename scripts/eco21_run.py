"""Run the NetX ICCAD-2021 Problem A ECO flow over the benchmark cases.

    python -m scripts.eco21_run [case_dir ...]     # default: benchmarks/iccad21/test*

Writes patch.v next to each solved case and prints a scoreboard (patch size =
optimized AIG nodes, the paper's axis).
"""

from __future__ import annotations

import os
import sys
import time

from netx.eco.iccad21 import Case2021, solve_case

ROOT = os.path.join("benchmarks", "iccad21")


def main(argv):
    dirs = argv or sorted(
        os.path.join(ROOT, d) for d in os.listdir(ROOT)
        if d.startswith("test") and os.path.isdir(os.path.join(ROOT, d)))
    print(f"{'case':8} {'status':22} {'#diffPO':>7} {'target':>10} "
          f"{'aig':>5} {'sec':>5}")
    for d in dirs:
        c = Case2021(d)
        t0 = time.time()
        r = solve_case(c, max_targets=60, budget_s=60)
        dt = time.time() - t0
        tgt = str(r.get("target") or "-")
        aig = r.get("aig_nodes")
        print(f"{c.name:8} {r['status']:22} "
              f"{len(r.get('differing_pos', [])):>7} {tgt:>10} "
              f"{str(aig):>5} {dt:>5.0f}")
        if r["status"] == "patched" and r.get("patch_v"):
            open(os.path.join(d, "patch.v"), "w").write(r["patch_v"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
