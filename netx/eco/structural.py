"""Structural (golden-copy) rectification for ICCAD-2017 multi-target
undriven-net ECO.

Every prior technique tried on unit6/unit10 (see `netx.eco.joint`,
`netx.eco.compressive_search`, `netx.eco.coordinate_descent`) searches for a
patch FUNCTION over some support of F's (the implementation's) OWN signals --
and, for these two units, that search is provably intractable: the required
joint target relation has near-maximal Boolean entropy over every support
tried (see `compressive_search`'s BDD blowup finding and
`coordinate_descent`'s multi-million-counterexample CEGIS runs).

This module instead exploits how these benchmarks were almost certainly
constructed: G (the golden/fully-specified circuit) had a sub-cone of its own
logic deleted, and the wire that sub-cone used to drive was left undriven as
the ECO "target" net(s) in F.  If so, G *itself* still contains, somewhere in
its own netlist, the exact function each target needs to compute -- not
merely something F's signals can be recombined into.  So instead of
searching for a function, this module SEARCHES FOR A MATCHING SIGNAL already
present in G, then copies its fan-in cone verbatim (re-expressed over F's own
base nodes wherever possible) as the patch.  No signal-selection search, no
function synthesis -- just find-and-copy, verified exactly by abc CEC.

Pipeline for each target t:

  1. `netx.eco.marginal.marginal_care` gives t's onset/offset EXISTENTIALLY
     over the other targets (see that module's docstring) -- the loosest
     correct care set for t alone.
  2. Simulate G on the SAME shared stimulus and look for a G-internal net
     whose value matches t's onset/offset EXACTLY (up to inversion) over the
     care set (not just approximately -- this is looking for the literal
     signal G used to drive the deleted cone, so an exact match is the
     signature of having found it; see `find_matching_g_signal`).
  3. If found, copy that G net's fan-in cone as new patch gates, stopping
     early (cost optimization, not a correctness requirement -- G's cone
     bottoms out at G's own PIs, which are F's PIs too by construction)
     whenever the cone hits a G net that's already `netx.sat.structural_match`
     -verified equal to an existing F (impl) signal -- reusing that signal
     instead of re-deriving it from scratch.  This is `frontier_copy_cone`,
     the ECO-2021 `frontier_copy_solve` idea generalized from "PO-diff bit"
     roots to arbitrary internal-signal roots.
  4. Splice every target's patch in at once and abc-CEC the whole netlist
     against golden -- the exact, non-negotiable proof this module's find
     is genuinely correct (sampling only proposes; verification decides).

If step 2 fails to find an exact match for some target, that target's
required function has NO G-internal counterpart at the sampled resolution --
a genuine negative result for this technique on that target (report the best
achievable agreement fraction so the gap is quantified, per this project's
standing evidentiary bar), not a bug to route around.

HONEST RESULT applying this same infrastructure to the 3 units it was NOT
originally built for (unit11 k=8, unit14 k=12, unit17 k=8 -- the remaining
open 2017 multi-target units after unit6/10/19/20 fell): genuine partial
progress, not a clean solve.

- `find_best_g_signal` + `_ConeBuilder.build_with_overrides` (near-match +
  exact per-point correction, for when `marginal_care`'s sampled onset/offset
  has no PERFECT single-signal match -- itself only checked over a sample,
  so this can be a genuine near-miss, not a real non-match) solved unit11's
  t_3 down to "disagrees on 1 of ~14000 sampled care patterns" immediately.
- `structural_solve_targeted` (CEGIS: on a real combined-circuit
  counterexample, diagnose EXACTLY which target's assignment is inconsistent
  with any globally-valid vector at that one input via `_valid_vectors_at`,
  and add a targeted per-point correction to only that target) fixed unit11's
  OTHER discovered issue (t_2's "exact-over-sample" match turned out to
  silently disagree elsewhere) within single-digit iterations.
- But unit11's t_3, unit14's {t_4, t_9, t_8, t_6}, and unit17's {t_3, t_4}
  each kept needing NEW, genuinely DISTINCT per-point corrections for
  hundreds of iterations with NO deceleration (verified: the recurring
  target-vector signatures printed during the search come from DIFFERENT
  underlying PI patterns each time, not a bug re-finding the same point --
  confirmed by hashing the raw counterexample dict, not just its target-
  vector projection).  This is the SAME near-maximal-entropy signature
  `coordinate_descent.py` found for unit10/unit6's WHOLE joint relation,
  now isolated to a SPECIFIC target (or handful of targets) inside a larger
  unit rather than the entire multi-target problem -- i.e. most targets in
  these harder units DO have a findable golden-signal correspondence
  (confirmed: 7/8 solved instantly for unit11), but one or a few do not, and
  no number of individual point-corrections found convergence within
  hundreds of iterations / tens of minutes.

A REAL BUG was found and fixed in the course of this: `build_with_overrides`
originally XORed in a "correction" bit assuming the base cone always
DISAGREES with the desired value at an override point -- true for
`find_best_g_signal`'s OWN overrides (derived directly from a measured
mismatch, so the assumption always holds) but FALSE for
`structural_solve_targeted`'s overrides (an externally-determined desired
value from `_valid_vectors_at`, which the base cone may already satisfy) --
blindly flipping then produced the WRONG value at points that didn't
actually need correction.  Fixed with a proper MUX construction (`final =
(any_match AND want1) OR (NOT any_match AND base)`), verified by a
regression test that checks BOTH directions (override matches an
already-correct base -> no-op; override contradicts the base -> flips) --
`tests/test_structural.py::test_build_with_overrides_is_a_mux_not_a_blind_flip`.
"""

from __future__ import annotations

import sys
import time

import numpy as np

from ..circuit.sim import simulate
from ..sat.structural_match import verified_matches
from .marginal import marginal_care
from .session import Patch

_ALL1 = np.uint64(0xFFFFFFFFFFFFFFFF)


def _packed_zero(a: np.ndarray) -> bool:
    return not np.any(a)


def find_matching_g_signal(session, rec: dict, gvals: dict[int, np.ndarray]):
    """Scan every golden-circuit net for an EXACT match (up to inversion) of
    `rec`'s onset/offset over its care set (onset | offset; don't-cares are
    unconstrained, matching either way).  Returns (g_net_id, inverted) for
    every exact match found, ordered by golden net id (stable, cheap default:
    callers can prefer whichever traces to the smallest/cheapest cone)."""
    onset, offset = rec["onset"], rec["offset"]
    care = onset | offset
    if _packed_zero(care):
        return []
    hits = []
    for gid, arr in gvals.items():
        if _packed_zero((arr ^ onset) & care):
            hits.append((gid, False))
        elif _packed_zero((arr ^ onset ^ _ALL1) & care):
            hits.append((gid, True))
    return hits


def find_best_g_signal(session, rec: dict, gvals: dict[int, np.ndarray]):
    """Like `find_matching_g_signal`, but when there's no EXACT match, return
    the closest one anyway: (g_net_id, inverted, mismatch_pattern_indices).

    `marginal_care`'s onset/offset is only checked over the session's SAMPLED
    stimulus (exhaustive coverage is impossible once a unit has more than a
    couple dozen PI bits), so a "no exact match" verdict can be a genuine
    near-miss -- a golden signal that disagrees on only a handful of the
    sampled care patterns, not on the true function anywhere else.  Returning
    those specific pattern indices lets a caller patch just the exceptions
    (see `_ConeBuilder.build`'s `overrides` param) instead of giving up."""
    onset, offset = rec["onset"], rec["offset"]
    care = onset | offset
    care_n = session._popcount(care)
    if care_n == 0:
        return None
    best = None    # (mismatch_count, gid, inverted)
    for gid, arr in gvals.items():
        m_direct = session._popcount((arr ^ onset) & care)
        m_inv = session._popcount((arr ^ onset ^ _ALL1) & care)
        m, inv = (m_direct, False) if m_direct <= m_inv else (m_inv, True)
        if best is None or m < best[0]:
            best = (m, gid, inv)
            if m == 0:
                break
    if best is None:
        return None
    m, gid, inv = best
    arr = gvals[gid]
    bad = (arr ^ onset) if not inv else (arr ^ onset ^ _ALL1)
    bad = bad & care
    onset_b = _unpack_bits(onset, session.n_pat)
    idx = np.where(_unpack_bits(bad, session.n_pat))[0]
    overrides = [(session._pattern_at(int(i)), bool(onset_b[i])) for i in idx]
    return gid, inv, overrides


def _unpack_bits(arr: np.ndarray, n: int) -> np.ndarray:
    bits = np.unpackbits(arr.view(np.uint8), bitorder="little")
    return bits[:n].astype(bool)


class _ConeBuilder:
    """Builds Patch ops for one target's driver by walking a golden-circuit
    net's fan-in cone, re-expressed over F's (impl's) existing signals: stop
    recursing wherever a golden net is verified-equal to an impl net (reuse
    it directly); otherwise copy the golden gate and recurse into its inputs;
    bottom out at golden's own PI bits (== impl's, by the ECO PI/PO
    boundary contract)."""

    def __init__(self, session, verified: dict[int, tuple[int, bool]]):
        self.s = session
        self.g = session.golden
        self.verified = verified          # {g_net: (impl_net, inverted)}
        self.g_driver = {gt.out: gt for gt in self.g.gates}
        self.g_pi_name = {}
        for w in self.g.in_words:
            for i, b in enumerate(w.bits):
                self.g_pi_name[b] = w.name if w.width == 1 else f"{w.name}[{i}]"
        self._anchor = session.pi_names[0] if session.pi_names else None
        self._const_cache: dict[bool, str] = {}
        self.ops: list = []
        self._name_of: dict[int, str] = {}   # g_net -> already-emitted name

    def _const_ref(self, val: bool) -> str:
        if val in self._const_cache:
            return self._const_cache[val]
        out = self.s._fresh("eco_c")
        # self-(x)or of any existing signal is a constant regardless of x's
        # value: xor(a,a)=0, xnor(a,a)=1 -- avoids needing a real const net.
        self.ops.append(("xnor" if val else "xor", [self._anchor, self._anchor], out))
        self._const_cache[val] = out
        return out

    def _ref(self, g_net: int) -> str:
        """A name usable as a Patch op input for golden net `g_net`."""
        if g_net in self._name_of:
            return self._name_of[g_net]
        if g_net == self.g.const0:
            return self._const_ref(False)
        if g_net == self.g.const1:
            return self._const_ref(True)
        if g_net in self.verified:
            impl_net, inv = self.verified[g_net]
            base = self.s._name_net.get(impl_net)
            if base is None:
                raise KeyError(f"verified impl net {impl_net} has no readable name")
            if not inv:
                self._name_of[g_net] = base
                return base
            out = self.s._fresh("eco_ni")
            self.ops.append(("not", [base], out))
            self._name_of[g_net] = out
            return out
        if g_net in self.g_pi_name:
            nm = self.g_pi_name[g_net]
            self._name_of[g_net] = nm
            return nm
        gt = self.g_driver.get(g_net)
        if gt is None:
            raise KeyError(f"golden net {g_net} is neither a gate output, "
                           f"a PI, a const, nor structurally F-verified")
        ins = [self._ref(i) for i in gt.ins]
        out = self.s._fresh("eco_g")
        self.ops.append((gt.kind, ins, out))
        self._name_of[g_net] = out
        return out

    def _finalize(self, ref: str, target_name: str, label: str) -> Patch:
        if not self.ops:
            return Patch(target_name, "wire", ref, support=(ref,))
        # normalize: last op must drive the target (its out name is
        # discarded and replaced by the target net at splice time)
        k, ins, _out = self.ops[-1]
        self.ops[-1] = (k, ins, target_name)
        support = tuple(x for x in {a for _k, ins_, _o in self.ops for a in ins_}
                        if not x.startswith(("eco_g", "eco_ni", "eco_c", "eco_ov")))
        return Patch(target_name, "gate", label, ops=list(self.ops), support=support)

    def build(self, root: int, inverted: bool, target_name: str) -> Patch:
        ref = self._ref(root)
        if inverted:
            out = self.s._fresh("eco_ni")
            self.ops.append(("not", [ref], out))
            ref = out
        return self._finalize(ref, target_name,
                              f"copy(golden net {root}{'~' if inverted else ''})")

    def build_with_overrides(self, root: int, inverted: bool, target_name: str,
                             overrides: list, pi_words) -> Patch:
        """Like `build`, but MUXes in an exact value at each of `overrides`'
        PI patterns: `final = (any_match AND want1) OR (NOT any_match AND
        base)`, where `want1` is the OR of match cubes whose desired value
        is 1.  Correct regardless of what the base cone happens to compute
        at an override point -- deliberately NOT a blind XOR-flip (an
        earlier version assumed every override point is a base/desired
        disagreement, which holds for `find_best_g_signal`'s OWN overrides
        -- derived directly from a measured mismatch -- but broke silently
        when `structural_solve_targeted` passed in an externally-determined
        desired value that the base cone might already happen to satisfy,
        flipping it to the WRONG value; caught by re-simulating before/
        after adding an override and finding the combination didn't
        converge).  Overrides are still exact and mutually independent:
        distinct full-PI-width minterms can't overlap (same argument
        `coordinate_descent.py`'s `_lookup_patch` relies on), so `any_match`
        is 1 at exactly one override's cube whenever it's 1 at all."""
        base = self._ref(root)
        if inverted:
            out = self.s._fresh("eco_ni")
            self.ops.append(("not", [base], out))
            base = out
        if not overrides:
            return self._finalize(base, target_name,
                                  f"copy(golden net {root}{'~' if inverted else ''})")
        match_outs, want1_outs = [], []
        for pat, desired in overrides:
            lits = []
            for w in pi_words:
                for i in range(w.width):
                    key = w.name if w.width == 1 else f"{w.name}[{i}]"
                    val = (pat.get(w.name, 0) >> i) & 1
                    if val:
                        lits.append(key)
                    else:
                        nm = self.s._fresh("eco_ov_n")
                        self.ops.append(("not", [key], nm))
                        lits.append(nm)
            if len(lits) == 1:
                m = lits[0]
            else:
                m = self.s._fresh("eco_ov_m")
                self.ops.append(("and", lits, m))
            match_outs.append(m)
            if desired:
                want1_outs.append(m)
        any_match = match_outs[0] if len(match_outs) == 1 else self.s._fresh("eco_ov_any")
        if len(match_outs) > 1:
            self.ops.append(("or", match_outs, any_match))
        if want1_outs:
            want1 = want1_outs[0] if len(want1_outs) == 1 else self.s._fresh("eco_ov_w1")
            if len(want1_outs) > 1:
                self.ops.append(("or", want1_outs, want1))
        else:
            want1 = self._const_ref(False)
        not_any = self.s._fresh("eco_ov_nm")
        self.ops.append(("not", [any_match], not_any))
        t1 = self.s._fresh("eco_ov_t1")
        self.ops.append(("and", [any_match, want1], t1))
        t2 = self.s._fresh("eco_ov_t2")
        self.ops.append(("and", [not_any, base], t2))
        out = self.s._fresh("eco_ov_x")
        self.ops.append(("or", [t1, t2], out))
        label = (f"copy(golden net {root}{'~' if inverted else ''}) + "
                f"{len(overrides)} override(s)")
        return self._finalize(out, target_name, label)


def structural_solve(session, lanes: int = 64, seed: int = 0,
                     abc_timeout: float = 300.0, max_overrides: int = 64,
                     verbose: bool = False) -> dict:
    """Attempt the full find-and-copy pipeline for every undriven target.
    Returns a result dict; on success ("ok": True) `patches`/`support`/
    `resource_cost`/`cec` are populated and CEC-verified.

    `marginal_care`'s onset/offset is only checked over the session's
    SAMPLED stimulus (exhaustive coverage is impossible once a unit has more
    than a couple dozen PI bits) -- so "no golden signal exactly matches"
    can be a genuine near-miss: a candidate that disagrees on only a handful
    of the sampled care patterns, not the true function anywhere else (this
    is a REAL, quantified finding, not a hypothetical: unit11's t_3 matched
    3 golden nets -- all the same underlying signal -- everywhere except one
    specific sampled pattern).  When a target has no exact match but its
    single best candidate disagrees on at most `max_overrides` patterns, use
    `_ConeBuilder.build_with_overrides` to copy that cone AND exactly patch
    the disagreements (mutually-exclusive full-PI minterms, so each
    correction is provably confined to its own input -- see that method's
    docstring).  Only when even the best candidate disagrees on MORE than
    `max_overrides` patterns is the target reported `unmatched` (the
    evidentiary bar this project's negative results are held to:
    `best_agreement` quantifies exactly how close the nearest signal came)."""
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))
    t0 = time.time()
    recs = marginal_care(session)
    infeasible = [t for t, r in recs.items() if not r["feasible"]]
    if infeasible:
        return {"ok": False, "reason": f"marginally infeasible: {infeasible}",
                "seconds": round(time.time() - t0, 1)}
    gvals = simulate(session.golden, session._pi_vals(session.golden),
                     session.n_lanes)
    matches, overrides_by_t, unmatched, best_agreement = {}, {}, [], {}
    for t in session.targets:
        hits = find_matching_g_signal(session, recs[t], gvals)
        if hits:
            matches[t] = hits[0]
            if verbose:
                print(f"  {t}: {len(hits)} exact G-signal match(es), "
                      f"using net {hits[0][0]} inv={hits[0][1]}", flush=True)
            continue
        best = find_best_g_signal(session, recs[t], gvals)
        if best is None:
            unmatched.append(t)
            continue
        gid, inv, overrides = best
        care_n = session._popcount(recs[t]["onset"] | recs[t]["offset"])
        if len(overrides) > max_overrides:
            unmatched.append(t)
            best_agreement[t] = {"care_patterns": care_n,
                                 "best_matching_patterns": care_n - len(overrides)}
            continue
        matches[t] = (gid, inv)
        overrides_by_t[t] = overrides
        if verbose:
            print(f"  {t}: no exact match, best candidate net {gid} inv={inv} "
                  f"disagrees on {len(overrides)}/{care_n} care patterns -- "
                  f"patching exactly those", flush=True)
    if unmatched:
        return {"ok": False, "reason": f"no exact/near G-signal match: {unmatched}",
                "best_agreement": best_agreement, "matched": list(matches),
                "seconds": round(time.time() - t0, 1)}

    # baseline every target to 0 in impl (their current, actual behaviour)
    # before computing the F<->G structural-frontier matches used to trim
    # each copied cone back onto F's own existing signals.
    tnets = [session._net_by_name(session.impl, t) for t in session.targets]
    verified = verified_matches(session.impl, session.golden, lanes=lanes,
                                seed=seed, forced_a={n: False for n in tnets})
    if verbose:
        print(f"  {len(verified)} golden signals structurally verified-equal "
              f"to an existing F signal", flush=True)
    # Stopping a copied cone early at a verified F-match is a COST choice, not
    # a correctness one: whichever leaves it bottoms out at (F-matched
    # signals, or golden's own PIs == F's PIs), the copied cone computes the
    # exact SAME function (the match was SAT-proved equal), so both variants
    # CEC-verify identically -- only their resource_cost (support weight)
    # differs.  In this benchmark family internal-net weights routinely
    # dwarf PI weights (see structural.py's module docstring / the ECO
    # investigation this came from), so frontier-stopping is NOT always
    # cheaper; build both variants per target and keep whichever is.
    patches = {}
    for t in session.targets:
        gid, inv = matches[t]
        ov = overrides_by_t.get(t, [])
        pi_words = session.impl.in_words

        def _build(cb):
            return cb.build_with_overrides(gid, inv, t, ov, pi_words) if ov \
                else cb.build(gid, inv, t)
        frontier = session._finish(_build(_ConeBuilder(session, verified)))
        plain = session._finish(_build(_ConeBuilder(session, {})))
        patches[t] = frontier if frontier.resource_cost <= plain.resource_cost \
            else plain
        if verbose:
            print(f"  {t}: frontier cost={frontier.resource_cost} "
                  f"(|S|={len(frontier.support)}) vs plain-PI cost="
                  f"{plain.resource_cost} (|S|={len(plain.support)}) "
                  f"-> using {'frontier' if patches[t] is frontier else 'plain'}",
                  flush=True)
    res = session.verify_multi(patches, abc_timeout)
    support = sorted({s for p in patches.values() for s in p.support})
    out = {"ok": res["ok"], "cec": res.get("cec"), "patches": patches,
           "support": support, "resource_cost": sum(session.w(s) for s in support),
           "n_verified_matches": len(verified),
           "seconds": round(time.time() - t0, 1)}
    if not res["ok"]:
        out["cex"] = res.get("cex")
        out["verify"] = res
    return out


def structural_solve_cegis(session, max_iters: int = 20, lanes: int = 64,
                           seed: int = 0, abc_timeout: float = 180.0,
                           max_overrides: int = 64, verbose: bool = False) -> dict:
    """CEGIS-refine `structural_solve`.

    `marginal_care`'s feasibility/matching is checked only over the
    session's SAMPLED stimulus -- for units with many undriven targets
    (more opportunity for a rare cross-target interaction the existential
    per-target decomposition can't see, per `marginal.py`'s documented
    theoretical gap) the sample can miss a real requirement that only
    `verify_multi`'s EXACT abc CEC catches.  On a genuine CEC
    counterexample, fold it (+ jittered neighbours, matching
    `netx.eco.marginal.marginal_solve`'s CEGIS shape) into the shared
    stimulus and retry `structural_solve` from scratch: `marginal_care`'s
    masks and the exact/near-match search both widen to cover the new
    point, so a target's candidate is either confirmed to survive the wider
    care set (with a few more override corrections if needed) or correctly
    re-matched against a different golden signal -- never silently missed.
    """
    t0 = time.time()
    last = None
    for it in range(max_iters):
        r = structural_solve(session, lanes=lanes, seed=seed,
                             abc_timeout=abc_timeout, max_overrides=max_overrides,
                             verbose=verbose)
        last = r
        if r.get("ok"):
            r["iters"] = it + 1
            r["seconds"] = round(time.time() - t0, 1)
            return r
        cex = r.get("cex")
        if not cex:
            break
        if verbose:
            print(f"  iter {it}: cec={r.get('cec')} -- folding counterexample "
                  f"into stimulus", flush=True)
        pats = [cex]
        for _ in range(8):
            p = dict(cex)
            for w in session.impl.in_words:
                if session.rng.random() < 0.2:
                    p[w.name] = p.get(w.name, 0) ^ \
                        (1 << session.rng.randrange(w.width))
            pats.append(p)
        session._add_patterns(pats)
    last = last or {}
    last["ok"] = False
    last.setdefault("reason", "max_iters" if last.get("cex") else last.get("reason"))
    last["iters"] = it + 1
    last["seconds"] = round(time.time() - t0, 1)
    return last


def _valid_vectors_at(session, pat: dict) -> list[int]:
    """Which of the 2**k target-vectors make (unpatched) F match golden at
    this ONE PI pattern -- k single-lane simulations, cheap even for the
    higher-k units this is meant for (k<=12 here -> <=4096 sims of one
    pattern each)."""
    k = len(session.targets)
    z = np.zeros(session.n_lanes, np.uint64)
    forced_pi = session._forced_from_pat(pat)
    g_po = session._po_bits(session._sim(session.golden, forced_pi), session.golden)
    valid = []
    for v in range(1 << k):
        tf = dict(forced_pi)
        for i, t in enumerate(session.targets):
            tf[t] = (z ^ _ALL1) if (v >> i) & 1 else z
        f_po = session._po_bits(session._sim(session.impl, tf), session.impl)
        if f_po.shape[0]:
            eq0 = int(session._all_bits_equal(f_po, g_po)[0])
        else:
            eq0 = int(_ALL1)
        if eq0 & 1:
            valid.append(v)
    return valid


def structural_solve_targeted(session, max_iters: int = 200, lanes: int = 64,
                              seed: int = 0, abc_timeout: float = 180.0,
                              max_overrides: int = 200,
                              verbose: bool = False) -> dict:
    """A more surgical CEGIS than `structural_solve_cegis`: on a real
    counterexample, don't just fold it into the shared stimulus and
    re-derive everything from scratch (which can loop -- if a DIFFERENT
    target's "exact-over-sample" match is the actual problem, re-running
    `find_matching_g_signal` on the SAME sample-derived care set picks the
    SAME candidate again, since nothing about that target's own onset/
    offset changed).  Instead: at each failing input, work out EXACTLY
    which target(s) the current combination disagrees with by comparing the
    current patched values against `_valid_vectors_at`'s ground truth
    (unpatched F re-simulated at just this one input, k<=12 target-forcings
    -- cheap and exact, no sampling), and add an override to only THOSE
    target(s)' patch, matching `_ConeBuilder.build_with_overrides`'s exact,
    monotonic, mutually-exclusive-minterm correction.

    This was needed empirically: on unit11 (k=8), a target with 5 "exact"
    matches over the original sample turned out to disagree with the true
    combination at a point the sample never covered -- `structural_solve_
    cegis`'s blind refold-and-re-derive looped for 15 iterations re-picking
    the SAME candidates every time and never converged; this targeted
    version fixes the actually-at-fault target directly."""
    t0 = time.time()
    recs = marginal_care(session)
    infeasible = [t for t, r in recs.items() if not r["feasible"]]
    if infeasible:
        return {"ok": False, "reason": f"marginally infeasible: {infeasible}",
                "seconds": round(time.time() - t0, 1)}
    gvals = simulate(session.golden, session._pi_vals(session.golden),
                     session.n_lanes)
    matches, overrides_by_t, unmatched = {}, {}, []
    for t in session.targets:
        hits = find_matching_g_signal(session, recs[t], gvals)
        if hits:
            matches[t] = hits[0]
            overrides_by_t[t] = []
            continue
        best = find_best_g_signal(session, recs[t], gvals)
        if best is None:
            unmatched.append(t)
            continue
        gid, inv, ov = best
        matches[t] = (gid, inv)
        overrides_by_t[t] = list(ov)
    if unmatched:
        return {"ok": False, "reason": f"no exact/near G-signal match: {unmatched}",
                "seconds": round(time.time() - t0, 1)}

    tnets = [session._net_by_name(session.impl, t) for t in session.targets]
    verified = verified_matches(session.impl, session.golden, lanes=lanes,
                               seed=seed, forced_a={n: False for n in tnets})
    if verbose:
        print(f"  {len(verified)} golden signals structurally verified-equal "
              f"to an existing F signal", flush=True)

    def build_patches():
        pi_words = session.impl.in_words
        patches = {}
        for t in session.targets:
            gid, inv = matches[t]
            ov = overrides_by_t[t]

            def _build(cb):
                return cb.build_with_overrides(gid, inv, t, ov, pi_words) if ov \
                    else cb.build(gid, inv, t)
            frontier = session._finish(_build(_ConeBuilder(session, verified)))
            plain = session._finish(_build(_ConeBuilder(session, {})))
            patches[t] = frontier if frontier.resource_cost <= plain.resource_cost \
                else plain
        return patches

    for it in range(max_iters):
        patches = build_patches()
        res = session.verify_multi(patches, abc_timeout)
        if res["ok"]:
            support = sorted({s for p in patches.values() for s in p.support})
            return {"ok": True, "cec": res.get("cec"), "patches": patches,
                    "support": support,
                    "resource_cost": sum(session.w(s) for s in support),
                    "n_verified_matches": len(verified), "iters": it + 1,
                    "seconds": round(time.time() - t0, 1)}
        cex = res.get("cex")
        if not cex:
            return {"ok": False, "reason": f"cec {res.get('cec')} without cex",
                    "iters": it, "seconds": round(time.time() - t0, 1)}
        valid = _valid_vectors_at(session, cex)
        if not valid:
            return {"ok": False, "reason": "genuinely infeasible input found "
                    "(no target vector fixes it, independent of decomposition)",
                    "cex": cex, "iters": it, "seconds": round(time.time() - t0, 1)}
        nl = session._patched_netlist_multi(patches)
        forced = session._forced_from_pat(cex)
        cur_vals = session._sim(nl, forced)
        cur_v = 0
        for i, t in enumerate(session.targets):
            tid = session._net_by_name(nl, t)
            if bool(int(cur_vals[tid][0]) & 1):
                cur_v |= 1 << i
        best_valid = min(valid, key=lambda v: bin(v ^ cur_v).count("1"))
        diff_bits = [i for i in range(len(session.targets))
                    if (best_valid >> i) & 1 != (cur_v >> i) & 1]
        if verbose:
            print(f"  iter {it}: cec={res.get('cec')} cur_v={cur_v:0{len(session.targets)}b} "
                  f"nearest_valid={best_valid:0{len(session.targets)}b} "
                  f"blaming target(s) {[session.targets[i] for i in diff_bits]}",
                  flush=True)
        for i in diff_bits:
            t = session.targets[i]
            desired = bool((best_valid >> i) & 1)
            overrides_by_t[t].append((cex, desired))
        if any(len(overrides_by_t[t]) > max_overrides for t in session.targets):
            return {"ok": False, "reason": "exceeded max_overrides on at least "
                    "one target -- this is no longer a rare near-miss",
                    "iters": it, "seconds": round(time.time() - t0, 1)}
    return {"ok": False, "reason": "max_iters", "iters": max_iters,
            "seconds": round(time.time() - t0, 1)}
