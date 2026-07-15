"""Build a markdown comparison table from two runner JSON outputs.

Usage: python scripts/compare.py results/wolfex_full2.json results/netx_full.json
"""

from __future__ import annotations

import json
import sys


def load(path):
    with open(path) as f:
        return {r["case"]: r for r in json.load(f) if "error" not in r}


def main():
    a_path, b_path = sys.argv[1], sys.argv[2]
    A, B = load(a_path), load(b_path)
    a_name = A[next(iter(A))]["flow"]
    b_name = B[next(iter(B))]["flow"]
    cases = sorted(set(A) | set(B))
    print(f"| case | true | {a_name} cost | {b_name} cost | "
          f"{a_name} s | {b_name} s | winner |")
    print("|---|---|---|---|---|---|---|")
    a_solved = b_solved = 0
    a_cost_sum = b_cost_sum = 0
    a_time = b_time = 0.0
    both_solved_cases = 0
    for c in cases:
        ra, rb = A.get(c), B.get(c)
        ca = ra["cost"] if ra and ra["solved"] else None
        cb = rb["cost"] if rb and rb["solved"] else None
        ta = ra["seconds"] if ra else float("nan")
        tb = rb["seconds"] if rb else float("nan")
        tc = (ra or rb).get("true_cost")
        if ca is not None:
            a_solved += 1
        if cb is not None:
            b_solved += 1
        if ca is not None and cb is not None:
            a_cost_sum += ca
            b_cost_sum += cb
            a_time += ta
            b_time += tb
            both_solved_cases += 1
        if ca is None and cb is None:
            win = "-"
        elif ca is None:
            win = b_name
        elif cb is None:
            win = a_name
        elif cb < ca or (cb == ca and tb < ta * 0.8):
            win = b_name
        elif ca < cb or (ca == cb and ta < tb * 0.8):
            win = a_name
        else:
            win = "tie"
        print(f"| {c} | {tc} | {ca} | {cb} | {ta:.1f} | {tb:.1f} | {win} |")
    n = len(cases)
    print()
    print(f"solved: {a_name} {a_solved}/{n}, {b_name} {b_solved}/{n}")
    print(f"on the {both_solved_cases} cases both solved: total cost "
          f"{a_name}={a_cost_sum} vs {b_name}={b_cost_sum}; total time "
          f"{a_name}={a_time:.0f}s vs {b_name}={b_time:.0f}s")
    sa = sum((A[c].get("stats") or {}).get("abc_cec", 0) for c in A)
    sb = sum((B[c].get("stats") or {}).get("abc_cec", 0) for c in B)
    print(f"CEC (abc) invocations: {a_name}={sa}, {b_name}={sb}")


if __name__ == "__main__":
    main()
