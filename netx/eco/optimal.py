"""Minimum-weight rectification support by CEGIS + weighted set cover.

The greedy support search (session / cli) is fast but not weight-optimal.  The
reference paper instead *validates all feasible rectification sets* and takes
the optimum.  This module reaches the same optimum with a counterexample-guided
loop over an exact integer program:

  A valid single-target support must, for every conflicting care pair (x1, x2)
  (target must be 1 at x1, 0 at x2), contain at least one signal that separates
  them.  So the minimum-weight valid support is a **weighted minimum set
  cover**: choose signals of least total weight so every conflict pair is
  covered.  We never enumerate all pairs; we discover them by SAT:

    1. cover = min-weight set cover over the pairs found so far   (MILP)
    2. SAT-validate `cover`  (RectifyFormal):
         UNSAT -> `cover` separates *every* real pair, so it is valid; and it
                  is the least-weight cover of a subset of all real pairs, so
                  no valid support is cheaper -> **provably optimal**.
         SAT   -> the model is a new conflict pair the cover missed; add it
                  (with the set of candidate signals that separate it) and loop.

This is exactly the paper's optimal validation, expressed on NetX's atomic ops
(candidate_nets, _eval_two, RectifyFormal.validate).  It converges because each
SAT iteration adds a pair no previous cover separated, and the pair set is
finite.
"""

from __future__ import annotations

import time

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

try:
    from .formal_inc import RectifyIncremental as _Rectify   # CaDiCaL (fast)
except Exception:                                             # noqa: BLE001
    from .formal import RectifyFormal as _Rectify            # z3 fallback


def _set_cover(cands, weights, pair_covers, time_limit=10.0):
    """Min-weight set cover: pick candidates so each pair_cover (a set of
    candidate indices) has >=1 chosen.  Returns list of chosen candidate names."""
    n = len(cands)
    if not pair_covers:
        return []
    cost = np.array([weights[c] for c in cands], dtype=float)
    rows = []
    for cover in pair_covers:
        row = np.zeros(n)
        for i in cover:
            row[i] = 1.0
        rows.append(row)
    A = np.vstack(rows)
    cons = LinearConstraint(A, lb=np.ones(len(rows)), ub=np.full(len(rows), np.inf))
    res = milp(c=cost, constraints=[cons], integrality=np.ones(n),
               bounds=Bounds(0, 1),
               options={"time_limit": time_limit})
    if res.x is None:
        return None
    return [cands[i] for i in range(n) if res.x[i] > 0.5]


def greedy_support(session, target, budget_s=120.0, forbid=None,
                   timeout_ms=20000):
    """A *valid* support fast: grow by the cheapest SAT distinguisher of each
    conflict pair until UNSAT, then drop redundant signals.  Not minimum-weight
    (use optimal_support for that), but always converges — good when patch size,
    not support weight, is the objective (ICCAD-2021)."""
    session._cur_target = target
    rf = _Rectify(session, target)
    feas, _ = rf.feasible(timeout_ms)
    if feas is False:
        return None
    forbid = forbid or set()
    sup: list = []
    t0 = time.time()
    while time.time() - t0 < budget_s:
        ok, pair = rf.validate(sup, timeout_ms)
        if ok is True:
            break
        if pair is None:
            return None
        vals = session._eval_two(pair[0], pair[1])
        cand = sorted((n for n, (a, b) in vals.items()
                       if a != b and n not in forbid), key=session.w)
        if not cand:
            return None
        sup.append(cand[0])
    else:
        return None
    for x in sorted(sup, key=session.w, reverse=True):
        trial = [y for y in sup if y != x]
        v, _ = rf.validate(trial, timeout_ms)
        if v is True:
            sup = trial
    return sup


def optimal_support(session, target, budget_s=600.0, pool_cap=None,
                    timeout_ms=20000, verbose=False, forbid=None):
    """Return (support, cost, optimal_bool) — minimum-weight valid support.

    optimal_bool is True when the MILP+SAT loop converged (proved optimal over
    the candidate pool); False if it stopped on the time budget (best-so-far).
    `forbid` (a set of signal names) is excluded from the candidate pool — used
    for multi-target rectification, where signals that are themselves rectified
    (or depend on a rectified net) must not be reused as support."""
    session._cur_target = target
    rf = _Rectify(session, target)
    feas, _ = rf.feasible(timeout_ms)
    if feas is False:
        return None, None, False           # needs a multi-net patch

    forbid = forbid or set()
    pool = [c for c in session.candidate_nets(target) if c not in forbid]
    pool.sort(key=session.w)
    if pool_cap:
        pool = pool[:pool_cap]
    idx = {c: i for i, c in enumerate(pool)}
    weights = {c: session.w(c) for c in pool}

    pair_covers: list[set] = []
    t0 = time.time()
    support: list = []
    while time.time() - t0 < budget_s:
        support = _set_cover(pool, weights, pair_covers)
        if support is None:
            return None, None, False       # a pair no pool signal can cover
        ok, pair = rf.validate(support, timeout_ms)
        if ok is True:
            cost = sum(weights[c] for c in support)
            if verbose:
                print(f"  OPTIMAL cost {cost} n={len(support)} "
                      f"pairs={len(pair_covers)}")
            return support, cost, True
        if pair is None:                   # timeout/unknown on validate
            break
        vals = session._eval_two(pair[0], pair[1])
        cover = {idx[n] for n, (a, b) in vals.items()
                 if a != b and n in idx}
        if not cover:
            return None, None, False       # feasible but pool can't separate
        pair_covers.append(cover)
        if verbose and len(pair_covers) % 10 == 0:
            print(f"  pairs={len(pair_covers)} cur cost="
                  f"{sum(weights[c] for c in support)}")
    cost = sum(weights[c] for c in support) if support else None
    return support, cost, False
