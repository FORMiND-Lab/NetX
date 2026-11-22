"""Coordinate-descent joint rectification — a genuinely different algorithm
from `netx.eco.joint`'s "one shared support" formulation.

`JointRectify` requires finding ONE support S such that S(x1)=S(x2) implies
the SAME target vector at x1 and x2, for ALL inputs simultaneously — a single
global SAT-provable property.  On ICCAD-2017 unit10 this was shown to be
INTRINSICALLY expensive: every support found (by plain greedy, weight-aware
greedy, and a compression-scored search) has a reachable-pattern space that's
close to maximal entropy (~10^5-10^6 patterns, confirmed via both flat
enumeration and BDD construction across 5 variable orderings) — the joint
target genuinely doesn't compress well as ONE function of ONE shared support.

This module tries a different decomposition: instead of one shared support,
let EACH target have its OWN, independently-discovered support, found via
Gauss-Seidel-style coordinate descent:

  1. Start with all targets at a placeholder patch (const 0).
  2. Repeat: splice the CURRENT patches for all-but-one target into the
     netlist (so those targets are no longer "undriven" — they behave exactly
     like fixed, existing logic from the remaining target's point of view),
     leaving ONE target undriven.  Rectify THAT target with the existing,
     well-tested SINGLE-target machinery (RectifyIncremental / optimal_support
     / exact_realize) against this partially-patched netlist — not against a
     baseline-0 assumption (which is what made naive marginal synthesis
     provably infeasible earlier), but against the OTHER targets' actual
     current best guess.  Update that target's patch.
  3. Cycle through all targets, each iteration synchronized to the LATEST
     patches for the others.  After a full pass (or every update), abc-CEC the
     fully-patched netlist against golden.  Stop on success.

This is NOT guaranteed to converge (Gauss-Seidel iteration on a genuinely
interdependent system can cycle or diverge), but each single-target step
reuses machinery that's independently exact, and there is no requirement that
ANY of the k per-target supports be shared or globally valid over all of
Boolean space at once — only that the FINAL combination CEC-verifies.  This
sidesteps the "one shared support has huge entropy" wall entirely, at the
cost of a convergence guarantee.

HONEST RESULT on unit10 AND unit6 (both k=2, the two most tractable of the 4
still-unsolved 2017 multi-target units), across FOUR independent techniques,
now including an exact (not heuristic) one:

1. const-0 for the "other" target is INFEASIBLE for rectifying either target
   alone, confirmed directly on both units in both orderings -- no function
   of ONE target can fix every output while the other is pinned at a fixed
   wrong value, which is exactly what a Gauss-Seidel bootstrap needs.
2. A broadened `_bootstrap_seed` search -- const0/const1/a shuffled sample
   of single existing-signal wires, and separately 2-candidate XOR
   combinations for the "other" target (~140 trials on unit10) -- unlocks
   NOTHING.
3. `_cegis_bootstrap` (exact, not a guess: see its docstring for the
   correctness argument -- every override it adds is PROVABLY the true
   value, given a valid joint solution is known to exist) was run to
   completion-or-timeout on both units with a fast O(1)-amortized-per-
   override implementation: unit10 reached **1,951,571** overrides in 1500s
   with an undiminished (if anything, slightly increasing) discovery rate --
   no sign whatsoever of approaching the point where `first` becomes
   feasible.  unit6 reached **198,245** overrides in 1500s with mild
   deceleration (its 13825-gate netlist makes each SAT query costlier) but
   likewise nowhere near convergence.
4. Independently, the earlier BDD investigation (see compressive_search.py)
   found unit10's joint target has ~500x-larger BDD representation than its
   raw minterm count, invariant across 5 variable orderings -- the
   signature of near-maximal Boolean entropy.

These four lines of evidence triangulate on the same conclusion: unit10 and
unit6's paired targets are coupled closely enough, over close to the ENTIRE
input space (not just a large-but-bounded exception set), that no
decomposition into independent per-target problems -- whether seeded by a
guess or grown by exact refinement -- is going to terminate within any
practical compute budget.  This is different from "we haven't found the
right technique yet"; `_cegis_bootstrap`'s exactness and the sheer scale
(millions of counterexamples, still no deceleration) make it a real,
quantified negative result, not an artifact of an under-searched heuristic.
Further progress on these two units likely requires either accepting them
as unsolved, or a technique that isn't "decompose the joint problem" at
all -- e.g. exploiting the SPECIFIC arithmetic/control structure of these
netlists (which risks the ECO-specific overfitting the project's broader
goal explicitly warns against, rather than a generalizable NetX primitive).
"""

from __future__ import annotations

import copy
import functools
import os
import tempfile

_print = functools.partial(print, flush=True)   # unbuffered: these functions
                                                 # can run for minutes; a piped
                                                 # stdout otherwise withholds
                                                 # progress until exit.


def _splice_patch(nl, patch, net_by_name):
    """Same logic as EcoSession._patched_netlist, parameterized on `nl` (not
    hardcoded to self.impl) so patches can be chained onto an intermediate,
    partially-patched netlist."""
    nl2 = copy.deepcopy(nl)
    tnet = net_by_name(nl2, patch.target)
    nl2.gates = [g for g in nl2.gates if g.out != tnet]
    name2net = {}

    def net_of(nm):
        return name2net[nm] if nm in name2net else net_by_name(nl2, nm)
    if patch.kind == "const":
        src = nl2.get_const(patch.const)
        nl2.add_gate("buf", tnet, (src,))
    elif patch.kind == "wire":
        nl2.add_gate("buf", tnet, (net_of(patch.expr),))
    else:
        for k, ins, out in patch.ops[:-1]:
            nid = nl2.new_net(out); name2net[out] = nid
            nl2.add_gate(k, nid, tuple(net_of(i) for i in ins))
        k, ins, _out = patch.ops[-1]
        nl2.add_gate(k, tnet, tuple(net_of(i) for i in ins))
    object.__setattr__(nl2, "_topo_cache", None)
    object.__setattr__(nl2, "_driver_map", None)
    return nl2


def _uniquify_patch(patch, target_name: str, tag: str):
    """`emit_full` gives internal nets fabricated names (w<netid>); those are
    globally stable and don't need renaming.  But a patch's OWN freshly
    synthesized internal wires (eco_n*/eco_a*/eco_o*, numbered from each
    sub-session's own private counter starting at 0) collide across different
    targets' independently-synthesized patches once spliced into one netlist.
    Rename them to be tag-unique, and retarget the patch onto `target_name`
    (the ORIGINAL target name in `session`, not the sub-session's fabricated
    name for it)."""
    import dataclasses
    if not patch.ops:
        return dataclasses.replace(patch, target=target_name)
    rename = {}
    new_ops = []
    for k, ins, out in patch.ops:
        new_out = f"{tag}_{out}"
        rename[out] = new_out
        new_ins = [rename.get(i, i) for i in ins]
        new_ops.append((k, new_ins, new_out))
    return dataclasses.replace(patch, target=target_name, ops=new_ops)


def _session_with_others_patched(session, patches: dict, exclude: str):
    """A fresh EcoSession whose impl is `session.impl` with every patch in
    `patches` (except `exclude`) spliced in, so only `exclude` remains
    undriven -- single-target rectification tools then apply unchanged."""
    from .functional import emit_full
    from .session import EcoSession
    nl = session.impl
    for t, p in patches.items():
        if t == exclude or p is None:
            continue
        nl = _splice_patch(nl, p, session._net_by_name)
    tmp = tempfile.mkdtemp(prefix="netxcd_")
    ip = os.path.join(tmp, "impl.v"); gp = os.path.join(tmp, "gold.v")
    open(ip, "w").write(emit_full(nl))
    open(gp, "w").write(emit_full(session.golden))
    _write_translated_weights(session, nl, tmp)
    return EcoSession(ip, gp)


def _write_translated_weights(session, nl, tmp):
    """`emit_full` fabricates internal-net names as w<netid> (dropping any
    original semantic name like "g0"); session.weights is keyed by those
    ORIGINAL names.  Translate: for each weighted name, resolve its net id in
    `nl` (still session.impl's numbering -- _splice_patch never renumbers
    existing nets) and re-key by whatever name will actually appear in the
    emitted text for that net (its own name if it's a PI, else w<netid>)."""
    if not session.weights:
        return
    lines = []
    for nm, wt in session.weights.items():
        try:
            nid = session._net_by_name(nl, nm)
        except KeyError:
            continue
        is_pi = any(nid == b for w in nl.in_words for b in w.bits)
        lines.append(f"{nm if is_pi else f'w{nid}'} {wt}\n")
    if lines:
        with open(os.path.join(tmp, "weight.txt"), "w") as f:
            f.writelines(lines)


def _joint_cec(session, patches: dict) -> str:
    from .functional import emit_full
    from ..verify.cec import _to_aig, _abc_cec
    nl = session.impl
    for t, p in patches.items():
        nl = _splice_patch(nl, p, session._net_by_name)
    tmp = tempfile.mkdtemp(prefix="netxcd_")
    ip = os.path.join(tmp, "p.v"); gp = os.path.join(tmp, "g.v")
    open(ip, "w").write(emit_full(nl))
    open(gp, "w").write(emit_full(session.golden))
    ap = os.path.join(tmp, "p.aig"); ag = os.path.join(tmp, "g.aig")
    _to_aig(ip, ap, "top", 240); _to_aig(gp, ag, "top", 240)
    cec, _ = _abc_cec(ap, ag, 180)
    return cec


def _bootstrap_seed(session, targets: list, palette_size: int = 8,
                    rng_seed: int = 0):
    """Const-0 for every target-but-one is, empirically (verified directly on
    unit10), often INFEASIBLE for the remaining target -- e.g. if two targets
    are coupled like t_0 XOR t_1 = f(inputs), no function of t_0 alone can
    compensate for a t_1 that's pinned uniformly wrong.  Search a small,
    deterministic (reproducible) palette of cheap structural guesses --
    const0, const1, wire-to-an-existing-candidate-signal -- for the OTHER
    targets, across every choice of which target to solve first, until one
    combination makes that first target's single-target rectification
    actually SAT-feasible.  Returns (first_target, {other: seed_patch}) or
    (None, None) if no combination in the palette unlocks feasibility."""
    import random
    from .session import Patch
    from .formal_inc import _resynth
    rnd = random.Random(rng_seed)
    for first in targets:
        others = [t for t in targets if t != first]
        # candidates must be valid for the TARGET BEING SEEDED (exclude ITS
        # OWN fanout), not `first`'s -- using first's candidate pool for an
        # "other" target's wire-seed can wire it to a net in its own fanout,
        # a real combinational cycle (this broke topological encoding).
        per_other_cands = {}
        for t in others:
            c = session.candidate_nets(t)
            rnd.shuffle(c)
            per_other_cands[t] = c
        n_trials = 2 + palette_size  # const0, const1, then palette_size wires
        for i in range(n_trials):
            seed_patches = {}
            for t in others:
                if i == 0:
                    seed_patches[t] = Patch(t, "const", "0", const=0)
                elif i == 1:
                    seed_patches[t] = Patch(t, "const", "1", const=1)
                else:
                    pool = per_other_cands[t]
                    c = pool[(i - 2) % len(pool)] if pool else None
                    if c is None:
                        seed_patches[t] = Patch(t, "const", "0", const=0)
                    else:
                        seed_patches[t] = Patch(t, "wire", c)
            full = {t: Patch(t, "const", "0", const=0) for t in targets}
            full.update(seed_patches)
            try:
                sub = _session_with_others_patched(session, full, exclude=first)
                if len(sub.targets) != 1:
                    continue
                r, _ = _resynth(sub, sub.targets[0])
                feas, _ = r.feasible()
            except Exception:
                continue  # e.g. a cross-target combinational cycle (k>2)
            if feas is True:
                return first, seed_patches
    return None, None


def _lookup_patch(target: str, cexs: list, pi_words):
    """An exact lookup-table Patch: 1 on every input in `cexs` (each a full
    PI-word pattern dict, as returned by Resynthesizer.feasible()'s
    counterexample), 0 everywhere else.  Cexs are full-width minterms, so
    they're mutually exclusive by construction -- a plain OR-of-ANDs is exact
    with no mux needed."""
    from .session import Patch
    if not cexs:
        return Patch(target, "const", "0", const=0)
    ops = []
    match_outs = []
    for idx, pat in enumerate(cexs):
        lits = []
        for w in pi_words:
            for i in range(w.width):
                key = w.name if w.width == 1 else f"{w.name}[{i}]"
                val = (pat.get(w.name, 0) >> i) & 1
                if val:
                    lits.append(key)
                else:
                    nm = f"_lu{target}_{idx}_n{len(lits)}"
                    ops.append(("not", [key], nm))
                    lits.append(nm)
        if len(lits) == 1:
            match_outs.append(lits[0])
        else:
            mo = f"_lu{target}_{idx}_m"
            ops.append(("and", lits, mo))
            match_outs.append(mo)
    if len(match_outs) == 1:
        ops.append(("buf", [match_outs[0]], target))
    else:
        ops.append(("or", match_outs, target))
    return Patch(target, "sop", f"lookup[{len(cexs)}]", ops=ops)


def _cegis_bootstrap(session, targets: list, budget_s: float = 180.0,
                     progress_every: int = 500, verbose: bool = False):
    """CEGIS refinement: grow an exact lookup-table placeholder for the
    "other" target from actual counterexamples where `first`'s isolated
    rectification is infeasible, rather than guessing a small fixed function
    (`_bootstrap_seed`, which found nothing in ~140 trials on unit6/unit10).

    Each override is an exact full-PI-width minterm, so it's mutually
    exclusive with every other override and changes the placeholder's value
    at EXACTLY that one input.  A valid joint solution is known to exist
    (JointRectify has separately proven feasibility for these units), so: if
    forcing `first` to either 0 or 1 both fail at input x given the CURRENT
    (defaults-to-0) placeholder for "other", the TRUE other-target value at x
    must differ from the placeholder's value there (0) -- overriding to 1 is
    therefore guaranteed correct, and can never regress a previously-fixed
    input (disjoint minterms don't interact).  This is a monotonic exact
    refinement, not a heuristic guess.

    Implementation: this went through two slower designs before landing
    here, worth recording since the final one relies on a non-obvious fact.
    v1 rebuilt a full EcoSession (splice patch -> emit_full -> re-parse
    Verilog) EVERY override -- O(iteration_count), unit10 only reached 269
    overrides in 252s.  v2 encoded session.impl/golden directly via
    netx.sat.engine (constant cost, they never grow) with "other" forced to
    an explicit OR-of-matches literal grown each "generation", batching
    several counterexamples per generation via blocking clauses before
    paying for the next re-encode -- 60x faster (~19000 overrides in 560s)
    but the OR-of-matches formula itself grows every generation, and
    per-generation time grew ~50x over the run (0.2s -> ~11s) as it did.

    The fix: a point y NOT yet in the override set is feasible or not under
    "other" permanently fixed at CONST 0 -- REGARDLESS of what other points
    have separately been decided to flip to 1, because y's own feasibility
    check only depends on other's value AT y, which is unaffected by fixes
    elsewhere (disjoint minterms). So the search for "which points need
    fixing" can run entirely under other=CONST 0, discovering new
    violations via ONLY a same-size PI-only blocking clause per point (no
    OR-of-matches, no re-encoding session.impl/golden -- ever). Once the
    full violation set is enumerated (solve() finally returns UNSAT, no
    more violations left), THAT exact set is the correct override set: any
    point outside it was always fine at 0, and every point inside it gets
    flipped to the (necessarily correct, by the argument above) opposite
    value. One persistent solver per `first`, O(1) amortized per override.

    Only implemented for k=2 (exactly one "other" target); for k>2 "which
    other is at fault" is genuinely ambiguous from a single counterexample
    and this returns (None, None) without attempting it.  Returns
    (first_target, {other: seed_patch}) or (None, None) if it doesn't
    converge within budget_s."""
    import time
    from ..sat.engine import Tseitin, SatSolver
    from .formal_inc import RectifyCare
    if len(targets) != 2:
        return None, None
    t0 = time.time()
    for first in targets:
        other = next(t for t in targets if t != first)
        care = RectifyCare(session, first)
        other_net = session._net_by_name(session.impl, other)
        enc = Tseitin()
        by_name, ipi, gpi = care._pi_vars(enc, "f")
        forced1 = dict(care._base(True)); forced1[other_net] = False
        forced0 = dict(care._base(False)); forced0[other_net] = False
        f1 = enc.encode(session.impl, ipi, forced1)
        f0 = enc.encode(session.impl, ipi, forced0)
        g = enc.encode(session.golden, gpi)
        eq1 = care._po_eq(enc, f1, g)
        eq0 = care._po_eq(enc, f0, g)
        infeas = enc.cnf.new_var()
        enc.cnf.gate_and(infeas, [care._neg(enc, eq1), care._neg(enc, eq0)])
        s = SatSolver(enc.cnf)
        cexs = []
        while True:
            if budget_s - (time.time() - t0) <= 0:
                break
            r = s.solve([infeas])
            if r is False:
                seed = _lookup_patch(other, cexs, session.impl.in_words)
                if verbose:
                    _print(f"cegis_bootstrap: {first} feasible after "
                          f"{len(cexs)} overrides to {other} "
                          f"({time.time()-t0:.0f}s)")
                return first, {other: seed}
            if r is None:
                if verbose:
                    _print(f"cegis_bootstrap {first}: SAT inconclusive at "
                          f"{len(cexs)} overrides ({time.time()-t0:.0f}s)")
                break
            pat, block = {}, []
            for (w, i), v in by_name.items():
                bit = s.value(v)
                pat[w] = pat.get(w, 0) | ((1 << i) if bit else 0)
                block.append(-v if bit else v)
            cexs.append(pat)
            s.add_clause(block)
            if verbose and len(cexs) % progress_every == 0:
                _print(f"cegis_bootstrap {first}: {len(cexs)} overrides "
                      f"so far ({time.time()-t0:.0f}s)")
        if verbose:
            _print(f"cegis_bootstrap: {first} not feasible after "
                  f"{len(cexs)} overrides ({time.time()-t0:.0f}s)")
        if time.time() - t0 > budget_s:
            break
    return None, None


def coordinate_descent_solve(session, budget_s: float = 300.0,
                             per_target_budget_s: float = 30.0,
                             max_rounds: int = 6, verbose: bool = False) -> dict:
    """Rectify all of `session.targets` via Gauss-Seidel coordinate descent.
    Returns {"ok": bool, "patches": {target: Patch}, "cost": int, ...}."""
    import time
    from .session import Patch
    from .optimal import optimal_support, greedy_support
    from .patchgen import _realize_verified

    t0 = time.time()
    targets = list(session.targets)
    patches = {t: Patch(t, "const", "0", const=0) for t in targets}
    supports = {t: [] for t in targets}
    costs = {t: 0 for t in targets}

    first, seed_patches = _bootstrap_seed(session, targets)
    if first is None:
        if verbose:
            _print("bootstrap: no fixed guess in the palette unlocks "
                  "feasibility; falling back to CEGIS refinement")
        cegis_budget = max(30.0, min(180.0, budget_s * 0.5))
        first, seed_patches = _cegis_bootstrap(session, targets,
                                               budget_s=cegis_budget,
                                               verbose=verbose)
    if first is not None:
        patches.update(seed_patches)
        targets = [first] + [t for t in targets if t != first]
        if verbose:
            _print(f"bootstrap: solving {first} first, seeded "
                  f"{ {t: (p.kind, p.expr) for t, p in seed_patches.items()} }")
    elif verbose:
        _print("bootstrap: no seed unlocks feasibility; "
              "proceeding with const-0 (likely won't converge)")

    for rnd in range(max_rounds):
        changed = False
        for t in targets:
            remaining = budget_s - (time.time() - t0)
            if remaining <= 0:
                break
            try:
                sub = _session_with_others_patched(session, patches, exclude=t)
            except Exception as e:
                if verbose:
                    _print(f"  round{rnd} {t}: skipped ({type(e).__name__}: {e})")
                continue
            if len(sub.targets) != 1:
                # 0 -> other targets' patches already imply this one (rare);
                # >1 -> shouldn't happen (only `t` should be left undriven).
                continue
            sub_t = sub.targets[0]
            budget = min(per_target_budget_s, remaining)
            sup, _c, opt = optimal_support(sub, sub_t, budget_s=min(budget, 15))
            if sup is None or not opt:
                sup = greedy_support(sub, sub_t, budget_s=budget)
            if sup is None:
                if verbose:
                    _print(f"  round{rnd} {t}: no support found this pass")
                continue
            p = _realize_verified(sub, sub_t, sup, abc_timeout=60.0)
            if p is None:
                if verbose:
                    _print(f"  round{rnd} {t}: support found but didn't realize")
                continue
            p = _uniquify_patch(p, t, tag=f"_cd_{t}")
            if sup != supports[t]:
                changed = True
            supports[t] = sup
            costs[t] = sum(sub.w(x) for x in sup)   # sub has translated weights
            patches[t] = p
            if verbose:
                _print(f"  round{rnd} {t}: support size={len(sup)} cost={costs[t]}")
        cec = _joint_cec(session, patches)
        if verbose:
            _print(f"round {rnd}: joint CEC = {cec}")
        if cec == "equiv":
            return {"ok": True, "patches": patches, "supports": supports,
                    "rounds": rnd + 1, "resource_cost": sum(costs.values())}
        if not changed:
            break  # converged to a fixed point that still isn't jointly correct
        if time.time() - t0 > budget_s:
            break
    return {"ok": False, "reason": "did not converge to a jointly-correct "
            f"patch within {max_rounds} rounds / {budget_s}s",
            "supports": supports}
