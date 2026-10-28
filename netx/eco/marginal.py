"""Marginal (existential-over-other-targets) multi-target rectification.

`EcoSession.rectify()` / `netx.eco.formal_inc.RectifyCare` compute one
target's onset/offset by forcing every OTHER undriven target to a fixed
BASELINE (0) and checking whether THIS target's two forcings (0/1) make the
implementation match golden.  For genuinely coupled multi-target units this
is needlessly strong: it demands that baseline-0 happen to be a valid value
for every other target on every pattern, which frequently isn't true and is
exactly why `netx.eco.coordinate_descent`'s Gauss-Seidel bootstrap (built on
the same baseline-substitution idea) found unit6/unit10 intractable — see
that module's docstring.

This module computes the WEAKER, EXISTENTIAL version instead: target i's
onset is the set of inputs where EVERY globally-valid assignment of the k
targets has bit i = 1 (offset: = 0 for every valid assignment); everything
else -- including inputs where a valid assignment exists but disagrees with
another one on bit i, or where target i simply has no bearing on any PO for
that input -- is don't-care.  This is a strictly correct decomposition: if
each target's independently-synthesized patch satisfies its own onset/offset,
then at every input SOME globally-valid target vector is realized (each
target either lands on the value every valid vector agrees on, or -- when
free -- on a value that some valid vector containing the other targets'
actual values already accepts), so the combination is correct by
construction.  No coordination between the per-target patches is required
(the other targets need to be resimulated when the stimulus grows, but not
co-designed with this one).

Empirically (see the ECO structural-copy investigation this module was built
for) unit6's two targets turn out to NEVER be jointly, simultaneously
constrained across ~16k sampled inputs -- every input either leaves both
targets fully free, or pins exactly one of them while leaving the other
free -- which is precisely the shape this existential decomposition exploits
and the baseline-substitution one cannot see (baseline-0 fails on inputs that
require the FORCED-to-0 other target to actually be 1).

Reuses the EXISTING single-target synthesis tiers (`EcoSession.synthesize`,
now accepting a precomputed `rec` care dict) unmodified -- the only new part
is how the care set is computed, not how a function is realized over it.
"""

from __future__ import annotations

import time

import numpy as np

_ALL1 = np.uint64(0xFFFFFFFFFFFFFFFF)


def _combo_masks(session) -> list[np.ndarray]:
    """masks[v]: packed per-pattern mask, 1 where forcing the k targets to
    the bits of v makes every PO bit of impl match golden."""
    k = len(session.targets)
    tnets = [session._net_by_name(session.impl, t) for t in session.targets]
    z = np.zeros(session.n_lanes, np.uint64)
    g = session._golden_po
    masks = []
    for v in range(1 << k):
        forced = {tnets[i]: (z ^ _ALL1) if ((v >> i) & 1) else z
                  for i in range(k)}
        vals = session._sim_all(session.impl, forced)
        po = session._po_bits(vals, session.impl)
        masks.append(session._all_bits_equal(po, g))
    return masks


def marginal_care(session, masks: list[np.ndarray] | None = None) -> dict[str, dict]:
    """{target_name: rec} with rec shaped exactly like `EcoSession.rectify()`'s
    return value (onset/offset/dc/n_on/n_off/n_infeasible/feasible), but
    computed by existentially quantifying the OTHER targets instead of
    baseline-forcing them -- see module docstring."""
    k = len(session.targets)
    if masks is None:
        masks = _combo_masks(session)
    recs = {}
    for i, t in enumerate(session.targets):
        vset1 = [v for v in range(1 << k) if (v >> i) & 1]
        vset0 = [v for v in range(1 << k) if not (v >> i) & 1]
        any1 = masks[vset1[0]].copy()
        for v in vset1[1:]:
            any1 = any1 | masks[v]
        any0 = masks[vset0[0]].copy()
        for v in vset0[1:]:
            any0 = any0 | masks[v]
        onset = any1 & ~any0          # every valid vector has bit i = 1
        offset = any0 & ~any1         # every valid vector has bit i = 0
        dc = any1 & any0
        infeasible = ~(any1 | any0)
        recs[t] = {
            "target": t, "onset": onset, "offset": offset, "dc": dc,
            "n_on": session._popcount(onset), "n_off": session._popcount(offset),
            "n_dc": session._popcount(dc),
            "n_infeasible": session._popcount(infeasible),
            "feasible": session._popcount(infeasible) == 0,
        }
    return recs


def marginal_solve(session, max_iters: int = 40, abc_timeout: float = 180.0,
                   max_sop_terms: int = 6, max_support: int = 16,
                   support_pool: int = 800, verbose: bool = False) -> dict:
    """CEGIS-refined marginal rectification: recompute every target's
    existential care set, synthesize each target's patch independently
    (existing tiered machinery), splice all patches into one netlist, and
    abc-CEC it against golden.  On a counterexample, fold the failing
    pattern (+ jittered neighbours) into the shared stimulus and retry --
    the same CEGIS shape as `EcoSession.solve()`, generalized to k
    independently-patched targets sharing one care model per round."""
    t0 = time.time()
    for it in range(max_iters):
        recs = marginal_care(session)
        infeasible = [t for t, r in recs.items() if not r["feasible"]]
        if infeasible:
            return {"ok": False, "reason": f"marginally infeasible: {infeasible}",
                    "iters": it, "seconds": round(time.time() - t0, 1)}
        patches = {t: session.synthesize(t, rec=recs[t],
                                         max_sop_terms=max_sop_terms,
                                         max_support=max_support,
                                         support_pool=support_pool)
                   for t in session.targets}
        infeasible_p = [t for t, p in patches.items() if not p.feasible]
        if infeasible_p:
            return {"ok": False, "reason": f"no per-target patch: {infeasible_p}",
                    "iters": it, "seconds": round(time.time() - t0, 1)}
        res = session.verify_multi(patches, abc_timeout)
        if verbose:
            cost = sum(p.resource_cost for p in patches.values())
            print(f"  iter {it}: cost~={cost} cec={res.get('cec')}", flush=True)
        if res["ok"]:
            support = sorted({s for p in patches.values() for s in p.support})
            return {"ok": True, "patches": patches, "support": support,
                    "resource_cost": sum(session.w(s) for s in support),
                    "cec": res.get("cec"), "iters": it + 1,
                    "seconds": round(time.time() - t0, 1)}
        cex = res.get("cex")
        if not cex:
            return {"ok": False, "reason": f"cec {res.get('cec')} without cex",
                    "iters": it, "seconds": round(time.time() - t0, 1)}
        pats = [cex]
        for _ in range(8):
            p = dict(cex)
            for w in session.impl.in_words:
                if session.rng.random() < 0.2:
                    p[w.name] = p.get(w.name, 0) ^ \
                        (1 << session.rng.randrange(w.width))
            pats.append(p)
        session._add_patterns(pats)
    return {"ok": False, "reason": "max_iters", "iters": max_iters,
            "seconds": round(time.time() - t0, 1)}
