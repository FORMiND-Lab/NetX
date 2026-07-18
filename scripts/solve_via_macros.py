"""Solve a mux-nest case end-to-end through registered ops only, counting
agent-visible op calls — the ablation the paper needs: derived-op layer
collapses hundreds of hand-driven probes into a handful of op calls.

    python scripts/solve_via_macros.py <case> [po1 po2 ...]
"""

from __future__ import annotations

import sys
import time

sys.path.insert(0, ".")
from netx.api.session import Session          # noqa: E402
from netx.api.ops import run_op               # noqa: E402


def main() -> int:
    case = sys.argv[1]
    path = f"benchmarks/iccad22/testcase/{case}/top_primitive.v"
    sess = Session(path, seed=1)
    pos = sys.argv[2:] or [w.name for w in sess.nl.out_words]
    calls = 0
    t0 = time.time()

    def op(name, **kw):
        nonlocal calls
        calls += 1
        r = run_op(sess, name, kw)
        tag = r.get("expr", r.get("status", r.get("active", r)))
        print(f"  op#{calls} {name}({','.join(kw)}) -> "
              f"{str(tag)[:70]}", flush=True)
        return r

    for po in pos:
        print(f"[{po}] width {sess._po(po).width}")
        d = op("decompile", po=po)
        if not d.get("ok"):
            print(f"  decompile declined: {d.get('error')}")
            continue
        if d["screen_mismatches"] > 0:
            print(f"  screen {d['screen_mismatches']} mismatch; residual:")
            op("residual", po=po, expr=d["expr"])
            continue
        c = op("commit", po=po, expr=d["expr"])
        print(f"  committed: ok={c.get('ok')} status={c.get('status')} "
              f"cost={c.get('cost')} shared={c.get('shared_cost')}")

    op("egraph")
    st = run_op(sess, "status", {})
    print(f"\n{case}: all_solved={st['all_solved']} "
          f"shared_cost={st['shared_cost']}")
    print(f"agent-visible op calls: {calls + 1}  "
          f"(engine sim batches: {sess.stats['sim_batches']}, "
          f"abc CEC: {sess.stats['abc_cec']})  {time.time()-t0:.0f}s")
    return 0 if st["all_solved"] else 1


if __name__ == "__main__":
    sys.exit(main())
