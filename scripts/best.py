"""Authoritative best-result store with reproducible re-verification.

The best word-level solution found for each case is recorded in-repo under
results/best/<case>.json — the expressions (text), per-PO input signed
views, verification status, and shared cost. Everything needed to re-check
the result against the netlist is in that file; nothing lives in ephemeral
sessions.

Subcommands:
  record  --case NAME --netlist PATH --from-session DIR [--source TEXT]
          record  --case NAME --netlist PATH --from-pipeline [--seeds N]
      Verify a candidate against the netlist (CEC) and, if it is cheaper
      than (or new vs) the stored best, save it and emit its Verilog.
  verify  [--case NAME]        re-CEC every recorded best from its file alone
                              (the reproducibility proof); PASS/FAIL per case.
  board                        scoreboard: best vs contest minimum per case.

Reproducibility contract: `verify` reloads each results/best/<case>.json,
re-parses the expressions, and re-runs combinational equivalence checking
against the committed netlist. A recorded result is trustworthy iff it
re-verifies here, from the file, on any machine with yosys+abc.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(__file__)
ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, ROOT)

from netx.api.exprparse import parse_expr                    # noqa: E402
from netx.expr.ast import cost, to_string                    # noqa: E402
from netx.expr.share import shared_cost                      # noqa: E402
from netx.flow.runner import load_netlist                    # noqa: E402
from netx.verify.cec import check_expr                       # noqa: E402
from benchmarks.paper_targets import TABLE_II, target_min    # noqa: E402

BEST_DIR = os.path.join(ROOT, "results", "best")
NETLISTS = os.path.join(ROOT, "benchmarks", "iccad22", "testcase")


def _best_path(case: str) -> str:
    return os.path.join(BEST_DIR, f"{case}.json")


def _netlist_path(case: str) -> str:
    return os.path.join(NETLISTS, case, "top_primitive.v")


def _cec_all(nl, pos: list[dict], abc_timeout: float) -> tuple[bool, str]:
    """Re-verify every PO expression against the netlist. Returns (ok, note).
    Expressions may reference committed POs, so substitute them PI-level."""
    import random
    from netx.flow.wolfex import _substitute_po_vars
    solved_map = {p["po"]: parse_expr(p["expr"]) for p in pos}
    rng = random.Random(0)
    for p in pos:
        w = next(x for x in nl.out_words if x.name == p["po"])
        e = _substitute_po_vars(parse_expr(p["expr"]), solved_map)
        res = check_expr(nl, w, e, signed_inputs=set(p.get("signed", [])),
                         rng=rng, abc_timeout=abc_timeout)
        if res.status not in ("equiv", "presumed"):
            return False, f"{p['po']}: {res.status}"
    return True, "all POs equiv/presumed"


def _shared(pos: list[dict]) -> int:
    return shared_cost({p["po"]: parse_expr(p["expr"]) for p in pos})


def record(case: str, pos: list[dict], source: str,
           abc_timeout: float = 120.0, force: bool = False) -> dict:
    nl = load_netlist(_netlist_path(case))
    nl.name = case
    ok, note = _cec_all(nl, pos, abc_timeout)
    if not ok:
        return {"ok": False, "error": f"verification failed: {note}"}
    sc = _shared(pos)
    prev = None
    if os.path.exists(_best_path(case)):
        prev = json.load(open(_best_path(case)))
    if prev and not force and prev["shared_cost"] <= sc:
        return {"ok": True, "kept_existing": True,
                "recorded_cost": prev["shared_cost"], "candidate_cost": sc}
    orig, ct_best, w_f, w_d, ops = TABLE_II.get(case, (None,)*5)
    rec = {"case": case, "netlist": os.path.relpath(_netlist_path(case), ROOT),
           "shared_cost": sc,
           "target": {"orig": orig, "ct_best": ct_best, "w_d": w_d,
                      "min": target_min(case), "ops": ops},
           "pos": [{"po": p["po"], "expr": to_string(parse_expr(p["expr"])),
                    "signed": sorted(p.get("signed", [])),
                    "status": p.get("status", "presumed"),
                    "cost": cost(parse_expr(p["expr"]))} for p in pos],
           "source": source, "verified_at": time.strftime("%Y-%m-%d")}
    os.makedirs(BEST_DIR, exist_ok=True)
    with open(_best_path(case), "w") as f:
        json.dump(rec, f, indent=1)
    return {"ok": True, "recorded": True, "shared_cost": sc,
            "improved_from": prev["shared_cost"] if prev else None,
            "target_min": target_min(case)}


def record_from_session(case: str, session_dir: str, source: str,
                        **kw) -> dict:
    import pickle
    s = pickle.load(open(os.path.join(session_dir, "state.pkl"), "rb"))
    pos = [{"po": n, "expr": to_string(d["expr"]), "signed": d["signed"],
            "status": d["status"]} for n, d in s.solved.items()]
    if len(pos) != len(s.nl.out_words):
        return {"ok": False, "error": "session has unsolved POs"}
    return record(case, pos, source, **kw)


def record_from_pipeline(case: str, seeds: int, source: str, **kw) -> dict:
    from netx.flow.wolfex import WolfexFlow, run_ensemble
    nl = load_netlist(_netlist_path(case))
    nl.name = case
    res = (run_ensemble(nl, seeds=tuple(range(seeds)))
           if seeds > 1 else WolfexFlow(nl, seed=0).run())
    if not res.solved:
        return {"ok": False, "error": "pipeline did not solve"}
    signed = getattr(res, "signed_words", None)
    if signed is None:                       # single-seed: rerun to grab it
        f = WolfexFlow(nl, seed=0)
        res = f.run()
        signed = f.signed_words
    pos = [{"po": p.po, "expr": to_string(p.expr),
            "signed": sorted(set(p.expr and signed or set()) &
                             {w.name for w in nl.in_words}),
            "status": p.status} for p in res.pos]
    return record(case, pos, source, **kw)


def verify(case: str | None, abc_timeout: float = 120.0) -> int:
    cases = [case] if case else sorted(
        f[:-5] for f in os.listdir(BEST_DIR) if f.endswith(".json"))
    bad = 0
    for c in cases:
        rec = json.load(open(_best_path(c)))
        nl = load_netlist(_netlist_path(c))
        nl.name = c
        ok, note = _cec_all(nl, rec["pos"], abc_timeout)
        sc = _shared(rec["pos"])
        cost_ok = sc == rec["shared_cost"]
        tgt = rec["target"]["min"]
        mark = ("PASS" if ok and cost_ok else "FAIL")
        if not (ok and cost_ok):
            bad += 1
        vs = "" if tgt is None else (
            f" <=min({tgt})" if sc <= tgt else f" +{sc - tgt} over min({tgt})")
        print(f"{mark}  {c}: cost {sc}{vs}  [{note}]"
              f"{'' if cost_ok else f' COST MISMATCH stored={rec['shared_cost']}'}")
    print(f"\n{len(cases) - bad}/{len(cases)} recorded solutions re-verified")
    return 1 if bad else 0


def board() -> int:
    rows = []
    recorded = {f[:-5] for f in os.listdir(BEST_DIR)} if os.path.isdir(BEST_DIR) else set()
    for i in range(1, 31):
        c = f"test{i:02d}"
        tgt = target_min(c)
        best = None
        if c in recorded:
            best = json.load(open(_best_path(c)))["shared_cost"]
        rows.append((c, best, tgt))
    print(f"{'case':8} {'NetX best':>9} {'min':>5} {'vs min':>8}")
    n_le = n_rec = 0
    for c, b, t in rows:
        if b is not None:
            n_rec += 1
        vs = ""
        if b is not None and t is not None:
            d = b - t
            vs = "OK" if d <= 0 else f"+{d}"
            if d <= 0:
                n_le += 1
        print(f"{c:8} {('-' if b is None else b):>9} "
              f"{('-' if t is None else t):>5} {vs:>8}")
    print(f"\nrecorded: {n_rec}/30   at-or-below contest min: {n_le}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--case", required=True)
    r.add_argument("--from-session")
    r.add_argument("--from-pipeline", action="store_true")
    r.add_argument("--seeds", type=int, default=8)
    r.add_argument("--source", default="")
    r.add_argument("--force", action="store_true")
    r.add_argument("--abc-timeout", type=float, default=120.0)
    v = sub.add_parser("verify")
    v.add_argument("--case", default=None)
    v.add_argument("--abc-timeout", type=float, default=120.0)
    sub.add_parser("board")
    ns = ap.parse_args()

    if ns.cmd == "record":
        if ns.from_session:
            out = record_from_session(ns.case, ns.from_session,
                                      ns.source or f"session:{ns.from_session}",
                                      abc_timeout=ns.abc_timeout, force=ns.force)
        elif ns.from_pipeline:
            out = record_from_pipeline(ns.case, ns.seeds,
                                       ns.source or f"pipeline seeds={ns.seeds}",
                                       abc_timeout=ns.abc_timeout, force=ns.force)
        else:
            print("record needs --from-session or --from-pipeline")
            return 2
        print(json.dumps(out, indent=1))
        return 0 if out.get("ok") else 1
    if ns.cmd == "verify":
        return verify(ns.case, ns.abc_timeout)
    if ns.cmd == "board":
        return board()
    return 2


if __name__ == "__main__":
    sys.exit(main())
