"""Benchmark runner: python -m netx.flow.runner [--flow wolfex] [--cases a,b]"""

from __future__ import annotations

import argparse
import json
import os
import time

from ..circuit.aiger import parse_aiger
from ..circuit.verilog import parse_verilog_file
from ..expr.ast import to_string

HERE = os.path.dirname(__file__)
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
GEN = os.path.join(ROOT, "benchmarks", "gen")
REAL = os.path.join(ROOT, "benchmarks", "real")


def load_netlist(path: str):
    if path.endswith(".v"):
        return parse_verilog_file(path)
    spec = None
    wpath = path.rsplit(".", 1)[0] + ".words"
    if os.path.exists(wpath):
        spec = open(wpath).read().strip()
    return parse_aiger(path, word_spec=spec)


def discover_cases(cases_filter: list[str] | None, case_dir: str | None = None):
    paths = []
    if case_dir:
        for d in sorted(os.listdir(case_dir)):
            v = os.path.join(case_dir, d, "top_primitive.v")
            if os.path.isfile(v):
                paths.append((d, v))
        if cases_filter:
            paths = [(n, p) for n, p in paths
                     if any(c in n for c in cases_filter)]
        return paths
    if os.path.isdir(GEN):
        for f in sorted(os.listdir(GEN)):
            if f.endswith(".aig"):
                paths.append((f[:-4], os.path.join(GEN, f)))
    if os.path.isdir(REAL):
        for f in sorted(os.listdir(REAL)):
            if f == "iccad22_test01.v" or f == "iccad22a_test17.aig":
                paths.append((f.rsplit(".", 1)[0], os.path.join(REAL, f)))
    if cases_filter:
        paths = [(n, p) for n, p in paths if any(c in n for c in cases_filter)]
    return paths


def true_cost_of(name: str) -> int | None:
    try:
        import sys
        sys.path.insert(0, ROOT)
        from benchmarks.cases import by_name
        return by_name(name).true_cost
    except Exception:
        known = {"iccad22_test01": 2, "iccad22a_test17": 10}
        return known.get(name)


def make_flow(kind: str, nl, verbose: bool):
    if kind == "wolfex":
        from .wolfex import WolfexFlow
        return WolfexFlow(nl, verbose=verbose)
    if kind == "netx":
        from .netxflow import NetxFlow
        return NetxFlow(nl, verbose=verbose)
    raise ValueError(kind)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--flow", default="wolfex")
    ap.add_argument("--cases", default=None,
                    help="comma-separated substrings to select cases")
    ap.add_argument("--dir", default=None,
                    help="directory of <case>/top_primitive.v subdirs")
    ap.add_argument("--out", default=None)
    ap.add_argument("--emit-verilog", default=None,
                    help="directory for per-case solved top.v modules")
    ap.add_argument("--seeds", type=int, default=1,
                    help="wolfex flow: run a deterministic best-of-N seed "
                         "ensemble (seeds 0..N-1) and keep the cheapest "
                         "result — removes single-run seed-value variance")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    sel = args.cases.split(",") if args.cases else None
    rows = []
    for name, path in discover_cases(sel, args.dir):
        nl = load_netlist(path)
        nl.name = name
        t0 = time.time()
        try:
            if args.seeds > 1 and args.flow == "wolfex":
                from .wolfex import run_ensemble
                res = run_ensemble(nl, seeds=tuple(range(args.seeds)),
                                   verbose=args.verbose)
                flow = None
            else:
                flow = make_flow(args.flow, nl, args.verbose)
                res = flow.run()
        except Exception as e:  # noqa: BLE001 - keep the batch going
            print(f"{name}: FLOW ERROR {type(e).__name__}: {e}", flush=True)
            rows.append({"case": name, "error": str(e)})
            continue
        tc = true_cost_of(name)
        row = {
            "case": name,
            "flow": args.flow,
            "solved": res.solved,
            "cost": res.total_cost,
            "cost_sum": res.cost_sum,
            "true_cost": tc,
            "seconds": round(res.seconds, 2),
            "stats": res.stats,
            "pos": [{
                "po": p.po, "method": p.method, "status": p.status,
                "cost": p.cost, "signed": p.signed, "seconds": round(p.seconds, 2),
                "expr": to_string(p.expr) if p.expr is not None else None,
            } for p in res.pos],
        }
        rows.append(row)
        if args.emit_verilog and res.solved:
            from ..expr.ast import expr_to_verilog
            from .wolfex import _substitute_po_vars
            os.makedirs(args.emit_verilog, exist_ok=True)
            solved_map = {p.po: p.expr for p in res.pos}
            out_exprs = {}
            for p in res.pos:
                w = next(x for x in nl.out_words if x.name == p.po)
                out_exprs[p.po] = (_substitute_po_vars(p.expr, solved_map),
                                   w.width, p.signed)
            hdr = [f"// case: {name}  flow: {args.flow}",
                   f"// shared_cost: {res.total_cost}"]
            hdr += [f"// {p.po} [{p.status}] cost={p.cost}" for p in res.pos]
            with open(os.path.join(args.emit_verilog, f"{name}.v"), "w") as f:
                f.write("\n".join(hdr) + "\n" + expr_to_verilog(
                    "top", nl.in_words, out_exprs,
                    flow.signed_words if flow is not None
                    else getattr(res, "signed_words", set())) + "\n")
        n_solved = sum(1 for p in res.pos if p.status != "unsolved")
        print(f"{name}: {'SOLVED' if res.solved else f'{n_solved}/{len(res.pos)} POs'}"
              f" cost={res.total_cost} true={tc} {res.seconds:.1f}s", flush=True)

    outp = args.out or os.path.join(ROOT, "results",
                                    f"{args.flow}_{int(time.time())}.json")
    os.makedirs(os.path.dirname(outp), exist_ok=True)
    with open(outp, "w") as f:
        json.dump(rows, f, indent=1)
    print("wrote", outp)


if __name__ == "__main__":
    main()
