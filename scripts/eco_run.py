"""Run the ECO flow on an impl/golden pair: localize the difference, then
find the cheapest verified single-net patch (trying each differing PO net as
a target, reusing existing signals). Mirrors the extraction agent loop —
pick a point, abstract a minimal function, verify — for a different problem.

    python scripts/eco_run.py benchmarks/eco/<case>
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from netx.eco import EcoSession


def run(case_dir: str):
    s = EcoSession(os.path.join(case_dir, "impl.v"),
                   os.path.join(case_dir, "golden.v"))
    diff = s.diff_outputs()
    print(f"== {os.path.basename(case_dir)} ==  differing outputs: {diff}")
    total = 0
    for po in diff:
        # target candidates: each bit of the differing PO word
        w = next(x for x in s.impl.out_words if x.name == po)
        best = None
        for i, _b in enumerate(w.bits):
            tgt = po if w.width == 1 else f"{po}[{i}]"
            rec = s.rectify(tgt)
            if not rec["feasible"]:
                continue
            patch = s.synthesize(tgt)
            if not patch.feasible:
                continue
            res = s.verify(patch)
            if res["ok"] and (best is None or patch.cost < best[1].cost):
                best = (res, patch)
        if best is None:
            print(f"  {po}: no single-net patch (needs multi-signal ECO)")
            continue
        res, patch = best
        total += patch.cost
        print(f"  {po}: patch {patch.target} = {patch.expr}"
              f"  [{patch.cost} gate(s), reuses existing signals]  "
              f"CEC={res.get('cec','sim')}")
    print(f"  total patch cost: {total} gate(s)\n")
    return total


if __name__ == "__main__":
    dirs = sys.argv[1:] or [f"benchmarks/eco/{d}" for d in
                            sorted(os.listdir("benchmarks/eco"))]
    for d in dirs:
        run(d)
