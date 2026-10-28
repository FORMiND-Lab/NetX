"""Agent-drivable JOINT multi-target ECO rectification — atomic operations
over a pickled EcoSession, mirroring netx.eco.cli/cli21.  For a unit with
several undriven targets that are mutually interdependent (no single-target
patch works — see netx.eco.joint.JointRectify), this exposes the primitives
so an LLM agent can compose its OWN support-search strategy: propose a
candidate support from domain reasoning (signal names, weights, closeness to
targets), `validate` it (SAT — exact, tells you exactly which signals you're
missing if it's wrong), adjust, retry — rather than being stuck with one
hardcoded greedy/MILP heuristic.

    python -m netx.eco.joint_cli -s DIR load <F.v> <G.v>
    python -m netx.eco.joint_cli -s DIR <op> '<json-args>'

Ops (JSON in/out):
  overview                          targets, k, #candidates, weight summary
  candidates {top?, cheapest?}      candidate base signals + weights
  feasible   {budget_s?}            is the joint problem feasible at all
  validate   {support}              SAT: is this AGENT-PROPOSED support valid?
                                    on SAT, the distinguishing input pair +
                                    which candidates separate it (add one)
  greedy_support {budget_s?, forbid?}   a fast valid support (baseline/fallback)
  min_support    {budget_s?}        weight-minimal support if it converges
  probe_synthesizable {support, max_patterns?, budget_s?}
                                    CHEAP check before paying full synthesize()
                                    cost: is this valid support's reachable-
                                    pattern space small (fast) or sprawling
                                    (would take a long time)?  A support can be
                                    SAT-valid yet have a huge reachable space
                                    (near-independent signals) — run this
                                    BEFORE synthesize()/commit() on anything
                                    you're not already confident about.
  synthesize {support, budget_s?}   realise + abc-CEC a patch over `support`
                                    (does not persist)
  commit     {support, budget_s?}   synthesize + record to results/eco_best
                                    if CEC-equiv and cheaper than the current
                                    best on file
  status                            current best-on-record for this unit

Every op runs in a hard-killed subprocess capped at (its budget_s + 60s grace):
CaDiCaL's python-sat binding can't be interrupted mid-solve, so this is what
makes `budget_s` an ACTUAL wall-clock guarantee instead of an internal-only
accounting hint that a single slow SAT call could blow past silently.  On
timeout you get a clean {"error": "timed out..."} and the session is
untouched — always safe to retry with a smaller ask.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing as mp
import os
import pickle
import sys

BEST = os.path.join("results", "eco_best")


def _state(d):
    return os.path.join(d, "joint.pkl")


def _jr(session):
    from .joint import JointRectify
    return JointRectify(session)


def overview(session) -> dict:
    jr = _jr(session)
    weights = [session.w(jr.id2name[n]) for n in jr.cand]
    return {"unit": getattr(session, "_unit_name", None), "targets": jr.targets,
            "k": jr.k, "n_candidates": len(jr.cand),
            "weight_min": min(weights) if weights else None,
            "weight_max": max(weights) if weights else None,
            "note": "targets are mutually interdependent (no single-target "
                    "patch works) -- propose a SHARED support that must "
                    "jointly determine all targets at once"}


def candidates(session, top: int = 60, cheapest: bool = True) -> dict:
    jr = _jr(session)
    names = [jr.id2name[n] for n in jr.cand]
    items = [{"signal": n, "weight": session.w(n)} for n in names]
    if cheapest:
        items.sort(key=lambda x: x["weight"])
    return {"n_total": len(items), "candidates": items[:top]}


def feasible(session, budget_s: float = 30.0) -> dict:
    jr = _jr(session)
    f = jr.feasible(budget_s=budget_s)
    return {"feasible": f, "note": "None means unknown/timeout, not infeasible "
            "-- a stuck search doesn't prove the problem is unsolvable"}


def validate(session, support: list, budget_s: float = 60.0) -> dict:
    jr = _jr(session)
    id2 = {v: k for k, v in jr.id2name.items()}
    try:
        sup_ids = [id2[n] for n in support]
    except KeyError as e:
        return {"ok": False, "reason": f"unknown candidate {e}"}
    ok, cover, pair = jr.r.validate(sup_ids, budget_s=budget_s)
    out = {"support": support, "valid": ok,
          "resource_cost": sum(session.w(x) for x in support)}
    if ok is False and cover is not None:
        names = sorted((jr.id2name[n] for n in cover),
                       key=lambda n: session.w(n))
        out["distinguishing_candidates"] = [
            {"signal": n, "weight": session.w(n)} for n in names[:20]]
        out["hint"] = ("support invalid: some input pair agrees on every "
                       "signal in `support` but needs DIFFERENT target "
                       "vectors -- add one of the distinguishing candidates "
                       "(cheapest first) and re-validate")
    elif ok is None:
        out["hint"] = "unknown/timeout -- try a smaller support or more budget"
    return out


def greedy_support(session, budget_s: float = 120.0, forbid: list = None) -> dict:
    jr = _jr(session)
    id2 = {v: k for k, v in jr.id2name.items()}
    forbid_ids = {id2[n] for n in (forbid or []) if n in id2}
    sup = jr.r.greedy_support(budget_s=budget_s, forbid=forbid_ids)
    if sup is None:
        return {"ok": False, "reason": "no valid support found in budget"}
    names = [jr.id2name[n] for n in sup]
    return {"ok": True, "support": names,
            "resource_cost": sum(session.w(x) for x in names)}


def min_support(session, budget_s: float = 300.0) -> dict:
    jr = _jr(session)
    sup, opt = jr.r.min_support(budget_s=budget_s)
    if sup is None:
        return {"ok": False, "reason": "no valid support found in budget"}
    names = [jr.id2name[n] for n in sup]
    return {"ok": True, "support": names, "proven_optimal": opt,
            "resource_cost": sum(session.w(x) for x in names)}


def probe_synthesizable(session, support: list, max_patterns: int = 3000,
                        budget_s: float = 20.0) -> dict:
    """Cheap check BEFORE spending a large budget on synthesize()/commit():
    is this SAT-valid support's reachable-pattern space actually SMALL enough
    to synthesize quickly, or does it SPRAWL?

    A support being SAT-valid (few conflicts) does NOT imply it is cheap to
    SYNTHESIZE — those are different properties.  A support built of cheap,
    near-independent signals (e.g. many raw-ish primary-input-adjacent bits)
    can validate fast yet have a huge number of distinct reachable
    combinations, each needing its own truth-table entry — real case: a
    32-signal support on one unit validated in seconds but its full synthesis
    enumerated 228,970 reachable patterns after 550s with no sign of slowing.
    This op runs the SAME enumeration but capped at `max_patterns`/`budget_s`
    (small/cheap) — if it doesn't finish within that small cap, the support is
    "sprawling": don't pay full synthesis cost, go back and try a different
    support (e.g. swap the most recently-added or most PI-like signal for an
    alternative, or try a support built from signals structurally closer to
    each other / to the targets, which tends to compress better)."""
    jr = _jr(session)
    id2 = {v: k for k, v in jr.id2name.items()}
    try:
        sup_ids = [id2[n] for n in support]
    except KeyError as e:
        return {"compact": None, "reason": f"unknown candidate {e}"}
    ok, _cover, _pair = jr.r.validate(sup_ids, budget_s=budget_s)
    if ok is not True:
        return {"compact": None, "reason": "support not valid yet; call "
                "validate first"}
    onsets = jr.r.synthesize(sup_ids, max_patterns=max_patterns, budget_s=budget_s)
    if onsets is None:
        return {"compact": False, "note": f"did not finish within "
                f"{max_patterns} patterns / {budget_s}s -- likely sprawling; "
                "try a different support rather than paying full synthesize() "
                "cost on this one"}
    total = sum(len(o) for o in onsets)
    return {"compact": True, "onset_size_total": total,
            "note": "small reachable space -- safe to run full synthesize()/"
            "commit() on this support"}


def synthesize(session, support: list, budget_s: float = 120.0) -> dict:
    jr = _jr(session)
    id2 = {v: k for k, v in jr.id2name.items()}
    try:
        sup_ids = [id2[n] for n in support]
    except KeyError as e:
        return {"ok": False, "reason": f"unknown candidate {e}"}
    ok, cover, _pair = jr.r.validate(sup_ids, budget_s=budget_s)
    if ok is not True:
        return {"ok": False, "reason": "support not valid; call validate first"}
    onsets = jr.r.synthesize(sup_ids, budget_s=budget_s)
    if onsets is None:
        return {"ok": False, "reason": "synth timed out / support unrealizable "
                "in budget"}
    from .session import Patch
    patches = {}
    for t, mt in zip(jr.targets, onsets):
        if not mt:
            patches[t] = session._finish(Patch(t, "const", "0", const=0))
            continue
        cubes = [(None, "&".join(f"{'~' if b[j] == 0 else ''}{support[j]}"
                                 for j in range(len(b))),
                  [(support[j], b[j] == 0) for j in range(len(b))]) for b in mt]
        patches[t] = session._finish(session._build_sop_patch(t, cubes))
    cec = jr._verify(patches)
    return {"ok": cec == "equiv", "cec": cec, "support": support,
            "resource_cost": sum(session.w(x) for x in support),
            "_patches": patches if cec == "equiv" else None}


def commit(session, support: list, budget_s: float = 120.0) -> dict:
    r = synthesize(session, support, budget_s)
    if not r.get("ok"):
        return {k: v for k, v in r.items() if k != "_patches"}
    unit = getattr(session, "_unit_name", None)
    if unit is None:
        return {"ok": True, "cec": "equiv",
                "resource_cost": r["resource_cost"],
               "note": "no unit name bound to this session; not recorded"}
    os.makedirs(BEST, exist_ok=True)
    path = os.path.join(BEST, f"{unit}.json")
    prev = json.load(open(path)) if os.path.exists(path) else None
    if prev and prev.get("cec") == "equiv" and prev["cost"] <= r["resource_cost"]:
        return {"ok": True, "cec": "equiv", "resource_cost": r["resource_cost"],
                "recorded": False,
                "note": f"kept existing record cost {prev['cost']}"}
    jr = _jr(session)
    rec = {"unit": unit, "targets": jr.targets, "support": support,
          "cost": r["resource_cost"], "cec": "equiv", "multi_target": True,
          "n_targets": jr.k, "source": "joint-agent"}
    json.dump(rec, open(path, "w"), indent=1)
    return {"ok": True, "cec": "equiv", "resource_cost": r["resource_cost"],
            "recorded": True}


def status(session) -> dict:
    unit = getattr(session, "_unit_name", None)
    if unit is None:
        return {"recorded": None}
    path = os.path.join(BEST, f"{unit}.json")
    if not os.path.exists(path):
        return {"recorded": None}
    rec = json.load(open(path))
    return {"recorded": True, "cost": rec["cost"], "support": rec["support"],
            "cec": rec["cec"]}


_OPS = {"overview": overview, "candidates": candidates, "feasible": feasible,
        "validate": validate, "greedy_support": greedy_support,
        "min_support": min_support, "probe_synthesizable": probe_synthesizable,
        "synthesize": synthesize, "commit": commit, "status": status}


# --------------------------------------------------------------------------- #
#  Hard process-level timeout                                                  #
# --------------------------------------------------------------------------- #
# CaDiCaL's python-sat binding does NOT support in-process interruption of a
# running solve() (Cadical195.clear_interrupt raises NotImplementedError) --
# a single SAT call is an un-preemptible blocking C call.  So a `budget_s` an
# op *asks* CaDiCaL to respect can still block far longer in practice if one
# underlying solve() call is itself slow (this bit real agent runs on large
# circuits: ops "timed out" at 5x their budget with zero output).  The only
# reliable way to make `budget_s` an ACTUAL wall-clock guarantee is to run the
# op in a separate OS process and hard-kill it if it overruns.
def _worker(fn, s, kw, session_path, q) -> None:
    try:
        out = fn(s, **kw)
        out.pop("_patches", None)
        with open(session_path, "wb") as f:
            pickle.dump(s, f)
        q.put(("ok", out))
    except Exception as e:      # noqa: BLE001
        q.put(("err", f"{type(e).__name__}: {e}"))


def _run_bounded(fn, s, kw, session_path: str, hard_timeout: float) -> dict:
    """Run fn(s, **kw) in a forked subprocess; hard-kill it if it overruns
    hard_timeout.  On timeout, the session file is left UNTOUCHED (the worker
    only rewrites it after finishing), so a timed-out call is always safe to
    retry with a smaller/different request."""
    ctx = mp.get_context("fork")
    q = ctx.Queue()
    p = ctx.Process(target=_worker, args=(fn, s, kw, session_path, q))
    p.start()
    p.join(hard_timeout)
    if p.is_alive():
        p.terminate()
        p.join(3)
        if p.is_alive():
            p.kill()
            p.join(2)
        return {"error": f"timed out after {hard_timeout:.0f}s (hard process "
                "kill -- CaDiCaL can't be interrupted in-process, so this is "
                "an OS-level cutoff); session state is UNCHANGED -- safe to "
                "retry with a smaller budget_s or a different/smaller support"}
    if not q.empty():
        tag, val = q.get()
        return val if tag == "ok" else {"error": val}
    return {"error": "worker exited without a result (crashed?)"}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netx.eco.joint_cli")
    ap.add_argument("-s", "--session", default=".joint-session")
    ap.add_argument("op")
    ap.add_argument("args", nargs="*")
    ns = ap.parse_args(argv)
    if ns.op == "load":
        from .session import EcoSession
        os.makedirs(ns.session, exist_ok=True)
        impl_path, golden_path = ns.args[0], ns.args[1]
        s = EcoSession(impl_path, golden_path)
        s._unit_name = (json.loads(ns.args[2]) if len(ns.args) > 2 else
                        os.path.basename(os.path.dirname(impl_path.rstrip("/"))))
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
    # hard wall-clock cap = whatever budget_s the op was given (if any) + a
    # grace margin for _build()/serialization overhead not covered by the
    # op's own internal budget accounting
    hard_timeout = kw.get("budget_s", 60.0) + 60.0
    out = _run_bounded(fn, s, kw, _state(ns.session), hard_timeout)
    print(json.dumps(out, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
