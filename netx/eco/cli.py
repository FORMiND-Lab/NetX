"""Agent-drivable ECO flow: atomic operations over a pickled EcoSession, so an
LLM agent composes the patch search itself (proposing supports, validating
them formally, minimising resource cost) — the same NetX+agent form the
reverse-engineering flow uses, retargeted to functional ECO.

    python -m netx.eco.cli -s DIR load <impl.v> <golden.v>
    python -m netx.eco.cli -s DIR <op> '<json-args>'

Ops (JSON in/out):
  overview                              targets, PIs, POs, weights, diff POs
  rectify   {target}                    onset/offset/don't-care, feasibility
  candidates{target, top?, cheapest?}   reusable base signals + weights
  validate  {target, support}           SAT: is this a valid support? + a
                                        distinguishing cex pair and the
                                        candidate signals that separate it
  minimize  {target, support}           drop redundant signals (stays valid)
  patch     {target, support}           realise a function over the support,
                                        CEC vs golden; report resource cost
  commit    {target, support}           verify + register the patch
  status                                committed patches, total resource cost
"""

from __future__ import annotations

import argparse
import json
import os
import pickle
import sys

from .session import EcoSession
from .formal import RectifyFormal


def _state(d):
    return os.path.join(d, "eco.pkl")


def _weight_of(s, names):
    return {n: s.w(n) for n in names}


def overview(s) -> dict:
    diff = s.diff_outputs()
    return {"impl_gates": len(s.impl.gates), "golden_gates": len(s.golden.gates),
            "n_pi": len(s.impl.pis), "targets": s.targets,
            "differing_outputs": diff,
            "weights_given": bool(s.weights),
            "note": "cost = weight sum of the base signals a patch reads; "
                    "reuse cheap internal signals, avoid high-weight PIs"}


def rectify(s, target: str) -> dict:
    r = s.rectify(target)
    return {"target": target, "onset": r["n_on"], "offset": r["n_off"],
            "dont_care": r["n_dc"], "infeasible_samples": r["n_infeasible"],
            "single_target_feasible": r["feasible"]}


def candidates(s, target: str, top: int = 40, cheapest: bool = True) -> dict:
    c = s.candidate_nets(target)
    c = sorted(c, key=s.w) if cheapest else c
    c = c[:top]
    return {"target": target, "n_candidates_total": len(s.candidate_nets(target)),
            "candidates": [{"signal": n, "weight": s.w(n)} for n in c]}


def _rf(s, target):
    # z3 objects are not picklable, so build fresh each op (each CLI call is
    # its own process anyway)
    s._cur_target = target
    return RectifyFormal(s, target)


def validate(s, target: str, support: list, timeout_ms: int = 15000) -> dict:
    rf = _rf(s, target)
    feas, _ = rf.feasible(timeout_ms)
    valid, pair = rf.validate(support, timeout_ms)
    out = {"target": target, "support": support,
           "resource_cost": sum(s.w(x) for x in support),
           "single_target_feasible": feas, "valid": valid}
    if valid is False and pair is not None:
        vals = s._eval_two(pair[0], pair[1])
        dist = sorted((n for n, (a, b) in vals.items() if a != b), key=s.w)
        out["cex_pair"] = pair
        out["distinguishing_candidates"] = [
            {"signal": n, "weight": s.w(n)} for n in dist[:20]]
        out["hint"] = ("support invalid: add one of the distinguishing "
                       "candidates (cheapest first) and re-validate")
    return out


def minimize(s, target: str, support: list, timeout_ms: int = 15000) -> dict:
    rf = _rf(s, target)
    S = list(support)
    for x in sorted(support, key=s.w, reverse=True):
        trial = [y for y in S if y != x]
        v, _ = rf.validate(trial, timeout_ms)
        if v is True:
            S = trial
    return {"target": target, "minimized_support": S,
            "resource_cost": sum(s.w(x) for x in S)}


def patch(s, target: str, support: list, abc_timeout: float = 30.0) -> dict:
    rf = _rf(s, target)
    valid, _ = rf.validate(support)
    if valid is not True:
        return {"ok": False, "error": "support not SAT-valid; validate first"}
    for _ in range(30):
        p = s._realize(target, support)
        res = s.verify(p, abc_timeout)
        if res["ok"]:
            return {"ok": True, "target": target,
                    "resource_cost": sum(s.w(x) for x in support),
                    "support": support, "gates": p.cost,
                    "cec": res.get("cec"), "expr": p.expr[:200]}
        if not res.get("cex"):
            return {"ok": False, "cec": res.get("cec")}
        s._add_patterns([res["cex"]])
    return {"ok": False, "error": "function refine did not converge"}


def commit(s, target: str, support: list, abc_timeout: float = 30.0) -> dict:
    r = patch(s, target, support, abc_timeout)
    if r.get("ok"):
        if not hasattr(s, "committed"):
            s.committed = {}
        s.committed[target] = {"support": support,
                               "resource_cost": r["resource_cost"]}
    return r


def optimal(s, target: str, budget_s: float = 600.0, pool_cap: int = None) -> dict:
    """Minimum-weight valid support via CEGIS + weighted set-cover MILP."""
    from .optimal import optimal_support
    sup, cost, opt = optimal_support(s, target, budget_s=budget_s,
                                     pool_cap=pool_cap)
    if sup is None:
        return {"target": target, "ok": False,
                "reason": "single-target infeasible or pool cannot separate"}
    return {"target": target, "support": sup, "resource_cost": cost,
            "proven_optimal": opt, "n_support": len(sup)}


def status(s) -> dict:
    c = getattr(s, "committed", {})
    used = set()
    for d in c.values():
        used |= set(d["support"])
    return {"committed": {t: d["resource_cost"] for t, d in c.items()},
            "targets_total": len(s.targets),
            "total_resource_cost": sum(s.w(x) for x in used),
            "all_committed": len(c) == len(s.targets)}


_OPS = {"overview": overview, "rectify": rectify, "candidates": candidates,
        "validate": validate, "minimize": minimize, "patch": patch,
        "commit": commit, "status": status, "optimal": optimal}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netx.eco.cli")
    ap.add_argument("-s", "--session", default=".eco-session")
    ap.add_argument("op")
    ap.add_argument("args", nargs="*")
    ns = ap.parse_args(argv)
    if ns.op == "load":
        os.makedirs(ns.session, exist_ok=True)
        s = EcoSession(ns.args[0], ns.args[1])
        with open(_state(ns.session), "wb") as f:
            pickle.dump(s, f)
        print(json.dumps(overview(s), indent=1))
        return 0
    with open(_state(ns.session), "rb") as f:
        s = pickle.load(f)
    fn = _OPS.get(ns.op)
    if fn is None:
        print(json.dumps({"error": f"unknown op {ns.op}; {sorted(_OPS)}"}))
        return 1
    kw = json.loads(ns.args[0]) if ns.args else {}
    try:
        out = fn(s, **kw)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"error": f"{type(e).__name__}: {e}"}))
        return 1
    with open(_state(ns.session), "wb") as f:
        pickle.dump(s, f)
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
