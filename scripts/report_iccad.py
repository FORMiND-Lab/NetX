"""Aggregate per-case runner JSONs for the real contest cases and compare
against the paper's reported numbers.

Usage: python scripts/report_iccad.py results/iccad22_wolfex [results/iccad22_netx]
"""

from __future__ import annotations

import glob
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from benchmarks.paper_ref import WOLFEX_PAPER  # noqa: E402


def load_dir(d: str) -> dict[str, dict]:
    out = {}
    for p in sorted(glob.glob(os.path.join(d, "*.json"))):
        with open(p) as f:
            rows = json.load(f)
        for r in rows:
            if "error" not in r:
                out[r["case"]] = r
    return out


def main():
    dirs = sys.argv[1:]
    runs = [(os.path.basename(d.rstrip("/")), load_dir(d)) for d in dirs]
    names = [n for n, _ in runs]
    hdr = ["case", "paper W-f", "paper W-d"] + \
        [f"{n} cost" for n in names] + [f"{n} #solved-POs" for n in names] + \
        [f"{n} s" for n in names]
    print("| " + " | ".join(hdr) + " |")
    print("|" + "---|" * len(hdr))
    tot = {n: [0, 0, 0.0] for n in names}   # solved, cost, time
    paper_solved = paper_cost = 0
    for case in sorted(WOLFEX_PAPER):
        wf, wd, _t = WOLFEX_PAPER[case]
        row = [case, str(wf), str(wd)]
        if wd is not None:
            paper_solved += 1
            paper_cost += wd
        for n, data in runs:
            r = data.get(case)
            if r is None:
                row.append("-")
                continue
            row.append(str(r["cost"]) if r["solved"] else
                       f"({sum(1 for p in r['pos'] if p['status'] != 'unsolved')}"
                       f"/{len(r['pos'])})")
            if r["solved"]:
                tot[n][0] += 1
                tot[n][1] += r["cost"]
        for n, data in runs:
            r = data.get(case)
            row.append("-" if r is None else
                       f"{sum(1 for p in r['pos'] if p['status'] != 'unsolved')}"
                       f"/{len(r['pos'])}")
        for n, data in runs:
            r = data.get(case)
            row.append("-" if r is None else f"{r['seconds']:.0f}")
            if r is not None:
                tot[n][2] += r["seconds"]
        print("| " + " | ".join(row) + " |")
    print()
    print(f"paper W-d: solved {paper_solved}/30, total cost on solved {paper_cost}")
    for n in names:
        s, c, t = tot[n]
        print(f"{n}: solved {s}/30, total cost on its solved {c}, "
              f"total time {t:.0f}s")


if __name__ == "__main__":
    main()
