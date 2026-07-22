"""Diagnostic: is an ECO unit's golden circuit amenable to word-level
symbolic regression (netx.flow.wolfex), or is it dense/high-entropy logic
where only bit-level techniques apply?

Per-target ECO search (netx.eco.joint / coordinate_descent) treats F/G as
opaque bit-level netlists. If the golden circuit actually implements a clean
word-level function (an adder, a comparator, ...), the RIGHT support for a
target's patch is the operands of that word-level op -- something a
bit-level greedy/CEGIS search has no reason to prefer over any other
SAT-distinguishing signal set. This probe checks that hypothesis cheaply,
BEFORE sinking more compute into bit-level search on a new stuck unit:

  1. Group the differing-output bits (session.diff_outputs()) into
     contiguous words (a strong hint of a real word-level result, since a
     random-logic circuit has no reason to place related outputs
     contiguously) and check their PI support / fanin-cone size. A clean
     arithmetic function of a NARROW operand set has SMALL support relative
     to the total PI count; "depends on every PI, huge fanin cone" is the
     signature of dense/control logic, not arithmetic.
  2. Try running netx.flow.wolfex's regression (polynomial rewrite + SR) on
     those output words under a couple of plausible PI groupings (whole PI
     set as one word, split in half). A quick RewriteBlowup even at small
     truncation (netx.poly.rewrite.RewriteBlowup) plus SR failing to fit
     anything is a fast, cheap negative signal.

HONEST RESULT on unit10 and unit6 (2026-07-22): NEGATIVE on both. Their
differing-output groups (unit10: g81-96/g146-160, unit6: g134-142/g203-211)
depend on ALL 32 / 99 PI bits respectively with fanin cones covering ~65-95%
of the whole circuit's gates -- the "dense logic" signature, not "narrow
arithmetic op". Word-level polynomial rewriting blows up past 100K terms at
an 8-9 bit truncation (should stay small/linear for a real add/sub/cmp), and
symbolic regression finds nothing under several PI groupings (32-bit single
word, 16+16 split, reversed bit order for unit10; single 99-bit word for
unit6). This is CONSISTENT WITH, not contradicting, the separately-found BDD
near-maximal-entropy result for unit10's joint target (see
netx/eco/compressive_search.py) and the CEGIS bootstrap's ~2M-counterexample
non-convergence (see netx/eco/coordinate_descent.py): three independent
diagnostics (bit-level entropy, exact counterexample growth, word-level
regression) now agree these two units are genuinely high-complexity, not
"we haven't found the right technique yet".
"""

from __future__ import annotations

import copy
import os
import sys


def _contiguous_groups(names: list[str], gap: int = 1) -> list[list[str]]:
    """Split a diff_outputs()-style name list (e.g. "g81".."g96") into runs
    of consecutive integer suffixes -- a real word-level output is usually
    contiguous; scattered names are more likely independent control bits."""
    def key(n):
        digits = "".join(c for c in n if c.isdigit())
        return int(digits) if digits else None
    keyed = sorted((k, n) for n in names if (k := key(n)) is not None)
    groups, cur = [], []
    for k, n in keyed:
        if cur and k - key(cur[-1]) > gap:
            groups.append(cur); cur = []
        cur.append(n)
    if cur:
        groups.append(cur)
    return groups


def probe(bench: str, unit: str, sr_timeout: float = 15.0,
         abc_timeout: float = 10.0, verbose: bool = True) -> dict:
    from netx.eco.session import EcoSession
    from netx.circuit.netlist import Word
    from netx.flow.wolfex import run_case

    d = os.path.join(bench, unit)
    s = EcoSession(os.path.join(d, "F.v"), os.path.join(d, "G.v"))
    diffs = s.diff_outputs()
    groups = _contiguous_groups(diffs)
    G = s.golden
    byname = {w.name: w for w in G.out_words}
    n_pi = len(G.in_words)

    report = {"unit": unit, "n_diff": len(diffs), "n_groups": len(groups),
             "n_pi": n_pi, "groups": []}
    for g in groups:
        bits = [byname[n].bits[0] for n in g]
        sup = G.support_pis(bits)
        _nets, cone = G.fanin_cone(bits)
        report["groups"].append({
            "names": g, "width": len(g),
            "support_frac": round(len(sup) / n_pi, 2) if n_pi else None,
            "fanin_gates": len(cone), "fanin_frac":
                round(len(cone) / max(len(G.gates), 1), 2)})

    if verbose:
        print(f"{unit}: {len(diffs)} differing outputs in {len(groups)} "
              f"contiguous group(s), {n_pi} PIs")
        for gr in report["groups"]:
            print(f"  {gr['names'][0]}..{gr['names'][-1]} (width "
                  f"{gr['width']}): support {gr['support_frac']*100:.0f}% "
                  f"of PIs, fanin {gr['fanin_frac']*100:.0f}% of gates")

    pibits = [w.bits[0] for w in G.in_words]
    for gr, names in zip(report["groups"], groups):
        Gg = copy.deepcopy(G)
        Gg.in_words = [Word("a", pibits, is_input=True)]
        w = Word("y", [byname[n].bits[0] for n in names], is_input=False)
        Gg.out_words = [w]
        r = run_case(Gg, seed=0, sr_timeout=sr_timeout, abc_timeout=abc_timeout,
                    po_timeout=sr_timeout * 2, verbose=verbose)
        p = r.pos[0]
        gr["regression"] = {"status": p.status, "method": p.method}
        if verbose:
            print(f"  regression on {names[0]}..{names[-1]}: {p.status} "
                  f"({p.method or '-'})")
    return report


def main(argv):
    bench, unit = argv[0], argv[1]
    probe(bench, unit)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
