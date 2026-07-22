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

    def build(self, root: int, inverted: bool, target_name: str) -> Patch:
        ref = self._ref(root)
        if inverted:
            out = self.s._fresh("eco_ni")
            self.ops.append(("not", [ref], out))
            ref = out
        if not self.ops:
            return Patch(target_name, "wire", ref, support=(ref,))
        # normalize: last op must drive the target (its out name is
        # discarded and replaced by the target net at splice time)
        k, ins, _out = self.ops[-1]
        self.ops[-1] = (k, ins, target_name)
        support = tuple(x for x in {a for _k, ins_, _o in self.ops for a in ins_}
                        if not x.startswith(("eco_g", "eco_ni", "eco_c")))
        return Patch(target_name, "gate",
                     f"copy(golden net {root}{'~' if inverted else ''})",
                     ops=list(self.ops), support=support)


def structural_solve(session, lanes: int = 64, seed: int = 0,
                     abc_timeout: float = 300.0, verbose: bool = False) -> dict:
    """Attempt the full find-and-copy pipeline for every undriven target.
    Returns a result dict; on success ("ok": True) `patches`/`support`/
    `resource_cost`/`cec` are populated and CEC-verified.  On partial
    failure, `unmatched` lists targets with no exact G-signal match and
    `best_agreement` quantifies how close the nearest G signal came (the
    evidentiary bar this project's negative results are held to)."""
    sys.setrecursionlimit(max(sys.getrecursionlimit(), 20000))
    t0 = time.time()
    recs = marginal_care(session)
    infeasible = [t for t, r in recs.items() if not r["feasible"]]
    if infeasible:
        return {"ok": False, "reason": f"marginally infeasible: {infeasible}",
                "seconds": round(time.time() - t0, 1)}
    gvals = simulate(session.golden, session._pi_vals(session.golden),
                     session.n_lanes)
    matches, unmatched, best_agreement = {}, [], {}
    n_pat = session.n_pat
    for t in session.targets:
        hits = find_matching_g_signal(session, recs[t], gvals)
        if not hits:
            unmatched.append(t)
            onset, offset = recs[t]["onset"], recs[t]["offset"]
            care = onset | offset
            care_n = session._popcount(care)
            best = 0
            for gid, arr in gvals.items():
                mismatch = session._popcount((arr ^ onset) & care)
                mismatch_inv = session._popcount((arr ^ onset ^ _ALL1) & care)
                agree = care_n - min(mismatch, mismatch_inv)
                best = max(best, agree)
            best_agreement[t] = {"care_patterns": care_n,
                                 "best_matching_patterns": best}
            continue
        matches[t] = hits[0]
        if verbose:
            print(f"  {t}: {len(hits)} exact G-signal match(es), "
                  f"using net {hits[0][0]} inv={hits[0][1]}", flush=True)
    if unmatched:
        return {"ok": False, "reason": f"no exact G-signal match: {unmatched}",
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
        frontier = session._finish(_ConeBuilder(session, verified).build(gid, inv, t))
        plain = session._finish(_ConeBuilder(session, {}).build(gid, inv, t))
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
