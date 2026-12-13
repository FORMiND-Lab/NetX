"""Fast general structural profiling for multi-output combinational control netlists.

Computes exact PI support bitmasks on an AIG Netlist to identify:
  - trivial outputs (constants, direct PI buffers, inverted PIs),
  - shared-control output lane groups (outputs sharing most of their input
    support and differing in at most a small number of private data pins).

Used purely as an advisory structural summary when automatic arithmetic/idiom
recovery returns `unknown` on large multi-output control/routing netlists.
"""
from __future__ import annotations

import time


def summarize_control_structure(nl, *, max_private_pins: int = 5, max_seconds: float = 2.0) -> dict | None:
    """Return a compact structural profile dict for multi-output combinational netlists, or None."""
    n_out_words = len(nl.out_words)
    n_pos = len(nl.pos)
    if n_out_words < 8 or n_pos < 16 or not nl.pis:
        return None
    deadline = time.monotonic() + max_seconds

    # Classify trivial outputs (const0, const1, direct PI, inverted PI) and compute exact PI support masks.
    lit_kind: dict[int, tuple[str, int]] = {}
    supp: dict[int, int] = {}
    if nl.const0 is not None:
        lit_kind[nl.const0] = ("const", 0)
        supp[nl.const0] = 0
    if nl.const1 is not None:
        lit_kind[nl.const1] = ("const", 1)
        supp[nl.const1] = 0
    for i, pi in enumerate(nl.pis):
        lit_kind[pi] = ("pi", pi)
        supp[pi] = 1 << i

    for idx, g in enumerate(nl.topo_gates()):
        if (idx & 0x3FFF) == 0 and time.monotonic() >= deadline:
            return None
        k = g.kind
        if k == "const0":
            lit_kind[g.out] = ("const", 0)
            supp[g.out] = 0
        elif k == "const1":
            lit_kind[g.out] = ("const", 1)
            supp[g.out] = 0
        elif k == "buf":
            a = g.ins[0]
            lit_kind[g.out] = lit_kind.get(a, ("gate", g.out))
            supp[g.out] = supp.get(a, 0)
        elif k == "not":
            a = g.ins[0]
            ak, av = lit_kind.get(a, ("gate", g.out))
            if ak == "const":
                lit_kind[g.out] = ("const", av ^ 1)
            elif ak == "pi":
                lit_kind[g.out] = ("pi", -av)
            else:
                lit_kind[g.out] = ("gate", g.out)
            supp[g.out] = supp.get(a, 0)
        elif k == "and":
            lit_kind[g.out] = ("gate", g.out)
            supp[g.out] = supp.get(g.ins[0], 0) | supp.get(g.ins[1], 0)
        else:
            lit_kind[g.out] = ("gate", g.out)
            m = 0
            for inp in g.ins:
                m |= supp.get(inp, 0)
            supp[g.out] = m

    trivial_const = 0
    trivial_pi = 0
    po_supps: list[int] = []
    nontriv_indices: list[int] = []
    for j, po in enumerate(nl.pos):
        pk, _ = lit_kind.get(po, ("gate", po))
        sm = supp.get(po, 0)
        po_supps.append(sm)
        if pk == "const":
            trivial_const += 1
        elif pk == "pi":
            trivial_pi += 1
        elif sm.bit_count() >= 4:
            nontriv_indices.append(j)

    # Greedy support-similarity clustering for outputs sharing >= 3 control pins
    # with <= max_private_pins private data pins per output.
    nontriv_indices.sort(key=lambda j: (-po_supps[j].bit_count(), j))
    clusters: list[list] = []  # [core_mask, [po_indices]]
    for step, j in enumerate(nontriv_indices):
        if (step & 0x3F) == 0 and time.monotonic() >= deadline:
            break
        sm = po_supps[j]
        best_c = None
        best_inter = -1
        for ci, (core, members) in enumerate(clusters):
            inter = core & sm
            ic = inter.bit_count()
            if ic < 3 or (sm & ~inter).bit_count() > max_private_pins:
                continue
            if ic == core.bit_count():
                if ic > best_inter:
                    best_inter = ic
                    best_c = (ci, inter)
            elif all((po_supps[m] & ~inter).bit_count() <= max_private_pins for m in members):
                if ic > best_inter:
                    best_inter = ic
                    best_c = (ci, inter)
        if best_c is not None:
            ci, new_core = best_c
            clusters[ci][0] = new_core
            clusters[ci][1].append(j)
        else:
            clusters.append([sm, [j]])

    multi = [(core, mems) for core, mems in clusters if len(mems) >= 2]
    multi.sort(key=lambda x: (-len(x[1]), -x[0].bit_count()))
    covered_outputs = sum(len(mems) for _, mems in multi)
    trivial_total = trivial_const + trivial_pi
    if not multi and trivial_total == 0:
        return None

    top_groups = [
        {"lanes": len(mems), "shared_control_pins": core.bit_count()}
        for core, mems in multi[:8]
    ]
    top_desc = ", ".join(f"{g['lanes']} lanes ({g['shared_control_pins']} ctrl pins)" for g in top_groups[:5])
    hint = (
        f"Multi-output control/routing profile: {trivial_total}/{n_pos} trivial pass-through/constant "
        f"outputs ({trivial_pi} wire/inv, {trivial_const} const), and {len(multi)} shared-control output "
        f"lane groups covering {covered_outputs}/{n_pos} outputs"
        + (f" (largest: {top_desc})" if top_desc else "")
        + ". Cofactor shared-control lane groups on their private data pins to share control logic, "
        "and emit shared `always @*` `if`/`case` control trees (or run "
        "`check_rtl_rewrite(..., refactor_control=True)` once a flat baseline is proved)."
    )
    return {
        "total_output_bits": n_pos,
        "trivial_const_outputs": trivial_const,
        "trivial_wire_outputs": trivial_pi,
        "shared_control_groups": len(multi),
        "grouped_output_bits": covered_outputs,
        "top_groups": top_groups,
        "hint": hint,
    }
