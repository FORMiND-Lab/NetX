"""Run the NetX ICCAD-2021 Problem A ECO flow over the benchmark cases.

    python -m scripts.eco21_run [case_dir ...]     # default: benchmarks/iccad21/test*

Writes patch.v next to each solved case and prints a scoreboard (patch size =
optimized AIG nodes, the paper's axis).
"""

from __future__ import annotations

import os
import sys
import time

from netx.eco.iccad21 import Case2021, multi_solve_case

ROOT = os.path.join("benchmarks", "iccad21")


def main(argv):
    dirs = argv or sorted(
        os.path.join(ROOT, d) for d in os.listdir(ROOT)
        if d.startswith("test") and os.path.isdir(os.path.join(ROOT, d)))
    print(f"{'case':8} {'status':18} {'#targets':>8} {'patchAIG':>8} "
          f"{'CEC':>7} {'sec':>5}")
    for d in dirs:
        c = Case2021(d)
        t0 = time.time()
        r = multi_solve_case(c, budget_s=150)
        dt = time.time() - t0
        print(f"{c.name:8} {r['status']:18} {str(r.get('n_targets','-')):>8} "
              f"{str(r.get('aig_nodes')):>8} {str(r.get('cec','-')):>7} {dt:>5.0f}")
        if r["status"] == "patched" and r.get("patch_v"):
            open(os.path.join(d, "patch.v"), "w").write(r["patch_v"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
