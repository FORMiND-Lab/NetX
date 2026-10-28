"""Synthesizability-aware joint support search.

Plain greedy (always add the cheapest SAT-distinguishing candidate) optimizes
for *validity* (few conflicts) and *weight*, but not for *synthesizability*:
a support of near-independent signals can validate in seconds yet have a huge
reachable-pattern space (each pattern needs its own truth-table entry) —
confirmed on ICCAD-2017 unit10, where a 32-signal, cost-135 support validated
fast but had 228,970+ reachable patterns with no sign of slowing down.

The fix is to score candidates, at each greedy step, not just by weight but by
how much they'd actually GROW the reachable-pattern space — estimated cheaply
by SIMULATION rather than by SAT: a candidate whose value is already
determined by the support chosen so far (across the sampled care set) adds no
new reachable patterns; one that's independent of it roughly doubles the
count.  This reuses NetX's existing bit-parallel simulation
(`EcoSession._signal_bits`) — one simulation call gives every candidate's
value across the whole sampled input set at once.

Honest result on unit10 (the case that motivated this): `compressive_greedy`
DOES converge (46 signals, weight 271, ~10s) where plain greedy also converged
(32 signals, weight 135) — but `probe_synthesizable`-style checking shows BOTH
are still sprawling (didn't finish within 3000 patterns/30s). A follow-up
investigation asked whether a DIFFERENT representation (a BDD, which shares
isomorphic sub-structure and can be exponentially smaller than a flat cube
list when a function has any) would fare better: building a BDD (via the `dd`
package) from a bounded 2030-minterm sample of the SAME support gave ~1.05
MILLION BDD nodes — roughly 500x LARGER than the raw minterm list, and this
held across 5 different variable orderings (a real structural function would
show strong ordering-sensitivity; near-invariance across orderings is the
signature of a function close to maximal entropy over that support). This is
strong evidence the difficulty is INTRINSIC to unit10's joint target over any
support found so far — not an artifact of greedy's particular choices or of
flat-enumeration specifically. Solving unit10 well may require finding a
qualitatively different (much narrower or more structured) support that
neither plain nor compression-aware greedy discovers, or accepting a large
patch as the genuine cost of this instance.
"""

from __future__ import annotations

import numpy as np


def _unpack(arr: np.ndarray, n_pat: int) -> np.ndarray:
    """Packed uint64 lanes -> a (n_pat,) bool array (LSB-first per lane)."""
    bits = np.unpackbits(arr.view(np.uint8), bitorder="little")
    return bits[:n_pat].astype(bool)


def compression_scores(session, support_names: list, candidate_names: list,
                       sample_cap: int = 4096) -> dict:
    """For each candidate, estimate how much it would GROW the number of
    distinct reachable (support-value) combinations if added to `support`.

    Returns {name: growth_ratio}, where growth_ratio ~= 1.0 means the
    candidate is essentially determined by the existing support (free to add,
    doesn't grow the reachable space) and ~= 2.0 means it's independent of it
    (roughly doubles the reachable space).  Lower is better (more compressive).
    """
    names = list(dict.fromkeys(list(support_names) + list(candidate_names)))
    sig = session._signal_bits(names)
    n_pat = min(session.n_pat, sample_cap)

    if support_names:
        cols = [_unpack(sig[n], n_pat) for n in support_names]
        keys = np.zeros(n_pat, dtype=np.int64)
        for c in cols:
            keys = (keys << 1) | c.astype(np.int64)
    else:
        keys = np.zeros(n_pat, dtype=np.int64)
    base_distinct = len(np.unique(keys))
    base_distinct = max(base_distinct, 1)

    out = {}
    for n in candidate_names:
        cbit = _unpack(sig[n], n_pat).astype(np.int64)
        combo = (keys << 1) | cbit
        grown = len(np.unique(combo))
        out[n] = grown / base_distinct
    return out


def compressive_greedy(jr, session, budget_s: float = 120.0, forbid=None,
                       compress_weight: float = 8.0) -> list | None:
    """Like JointRectify's plain greedy_support, but breaks ties among
    SAT-valid distinguishing candidates by ESTIMATED reachable-pattern growth
    (via `compression_scores`), not just weight — pick

        argmin_c  weight(c) * (growth_ratio(c) ** compress_weight)

    so a slightly pricier but highly-correlated (growth ~1.0) candidate beats
    a cheap but independent (growth ~2.0) one once compress_weight is large
    enough to matter.  Returns a support (list of names), or None."""
    import time
    r = jr.r
    id2 = jr.id2name
    name2id = {v: k for k, v in id2.items()}
    forbid = forbid or set()
    t0 = time.time()
    sup: list = []
    while True:
        remaining = budget_s - (time.time() - t0)
        if remaining <= 0:
            return None
        cur_ids = [name2id[x] for x in sup if x in name2id]
        ok, cover, _pair = r.validate(cur_ids, budget_s=remaining)
        if ok is True:
            return sup
        if ok is None or not cover:
            return None
        cand_names = [id2[c] for c in cover if id2[c] not in forbid]
        if not cand_names:
            return None
        growth = compression_scores(session, sup, cand_names)
        def score(n):
            return session.w(n) * (growth[n] ** compress_weight)
        best = min(cand_names, key=score)
        sup.append(best)
