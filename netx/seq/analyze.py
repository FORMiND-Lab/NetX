"""0-token deterministic structural & algebraic sequential netlist analyzer.

Given an anonymized gate-level sequential Verilog netlist, produces in <1-2s:
  1. `dossier.md`: ultra-compact architectural summary (port table, DANA/WordRev
     ordered register groups with reset values, enables, behavioral hints such as
     counter/shift/copy/FSM, inter-group dataflow graph, shared control signals
     with auto-decoded word predicates like `rg0 == 4'd0`, and direct PO map).
  2. `folded_cones.v`: algebraically folded next-state & PO expressions (mux
     reconstruction `sel ? hi : lo`, double-negation & De Morgan simplification,
     bounded single-fanout wire inlining, shared control factoring) — typically
     4x-10x more compact and readable than raw 2-input gate netlists.
  3. `cones/` + `manifest.json`: bit-exact combinational cones for instant 0.1s
     local formal CEC (`check-cone`) and truth-table probing (`table`).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import random
import re
import tempfile

from netx.loca.cones import (
    COMB_GATES,
    FF_TYPES,
    _eval_gate,
    _extract_shallow_controls,
    _fanin_cone,
    _gate_inputs,
    extract_cones,
    FFNode,
)
from netx.loca.resources import resolve_tool, run_safe


@dataclass
class SequentialDossier:
    top: str
    clock_port: str
    reset_port: str | None
    reset_active: int | None
    n_ffs: int
    n_unique_gates: int
    n_groups: int
    n_cones: int
    n_shared_controls: int
    raw_lines: int
    folded_lines: int
    dossier_md_path: str
    folded_cones_path: str
    manifest_path: str
    converted_verilog: str
    summary_json_path: str
    arch_map_path: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _strip_outer_parens(s: str) -> str:
    s = s.strip()
    while s.startswith("(") and s.endswith(")"):
        depth = 0
        ok = True
        for i, ch in enumerate(s):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i != len(s) - 1:
                    ok = False
                    break
        if ok:
            s = s[1:-1].strip()
        else:
            break
    return s


def _negate_expr(e: str) -> str:
    e = _strip_outer_parens(e)
    if e == "1'b0":
        return "1'b1"
    if e == "1'b1":
        return "1'b0"
    if e.startswith("~"):
        inner = e[1:]
        if inner.startswith("(") and inner.endswith(")") and _strip_outer_parens(inner) == inner[1:-1]:
            return inner[1:-1]
        if all(c.isalnum() or c in "_[]" for c in inner):
            return inner
    if all(c.isalnum() or c in "_[]" for c in e):
        return f"~{e}"
    return f"~({e})"


def _is_atom(e: str) -> bool:
    return bool(e) and all(c.isalnum() or c in "_[]'~" for c in e) and not any(op in e for op in (" ", "&", "|", "^", "?"))


def _wrap(e: str) -> str:
    return e if _is_atom(e) else f"({e})"


def _match_mux2(
    bit: int,
    driver_of: dict[int, dict],
) -> tuple[int | str, int | str, bool, int | str, bool, bool] | None:
    """Detect 2:1 mux patterns encoded in 2-input gate primitives:
      - `$_MUX_(A, B, S)` -> `S ? B : A`
      - SOP form: `(a & ~s) | (b & s)` via `$_OR_`/`$_NOR_` of `$_AND_`/`$_ANDNOT_`
      - NAND-NAND dual: `~(~(a & ~s) & ~(b & s))` via `$_NAND_` of `$_NAND_`/`$_ORNOT_`
      - POS form: `(s | a) & (~s | b)` via `$_AND_`/`$_NAND_` of `$_OR_`/`$_ORNOT_`
      - NOR-NOR dual: `~(~(s | a) | ~(~s | b))` via `$_NOR_` of `$_NOR_`/`$_ANDNOT_`
    Supports inverted data branches `hi_inv`/`lo_inv`.
    Returns `(sel_bit, hi_bit, hi_inv, lo_bit, lo_inv, invert_out)` or `None`.
    """
    cell = driver_of.get(bit)
    if cell is None:
        return None
    ct = cell["type"]
    conns = cell["connections"]
    if ct == "$_MUX_":
        return conns["S"][0], conns["B"][0], False, conns["A"][0], False, False
    if ct == "$_NMUX_":
        return conns["S"][0], conns["B"][0], False, conns["A"][0], False, True

    def _unwrap_not(b: int | str) -> tuple[int | str, bool]:
        if isinstance(b, int) and b in driver_of and driver_of[b]["type"] == "$_NOT_":
            return driver_of[b]["connections"]["A"][0], True
        return b, False

    def _norm_pair(x: int | str, xi: bool, y: int | str, yi: bool) -> list[tuple[int | str, bool]]:
        ux, uxi = _unwrap_not(x)
        uy, uyi = _unwrap_not(y)
        return [(ux, xi ^ uxi), (uy, yi ^ uyi)]

    def _as_conj(b: int | str, want_inv: bool = False) -> list[tuple[int | str, bool]] | None:
        """If `b` (or `~b` if want_inv) represents a conjunction `(l1 & l2)`, return `[(bit1, inv1), (bit2, inv2)]`."""
        b, inv = _unwrap_not(b)
        need_inv = want_inv ^ inv
        if not isinstance(b, int) or b not in driver_of:
            return None
        c = driver_of[b]
        t = c["type"]
        cc = c["connections"]
        if not need_inv:
            if t == "$_AND_":
                return _norm_pair(cc["A"][0], False, cc["B"][0], False)
            if t == "$_ANDNOT_":
                return _norm_pair(cc["A"][0], False, cc["B"][0], True)
            if t == "$_NOR_":
                return _norm_pair(cc["A"][0], True, cc["B"][0], True)
        else:
            if t == "$_NAND_":
                return _norm_pair(cc["A"][0], False, cc["B"][0], False)
            if t == "$_ORNOT_":
                # ~(A | ~B) = ~A & B
                return _norm_pair(cc["A"][0], True, cc["B"][0], False)
            if t == "$_OR_":
                return _norm_pair(cc["A"][0], True, cc["B"][0], True)
        return None

    def _as_disj(b: int | str, want_inv: bool = False) -> list[tuple[int | str, bool]] | None:
        """If `b` (or `~b` if want_inv) represents a disjunction `(l1 | l2)`, return `[(bit1, inv1), (bit2, inv2)]`."""
        b, inv = _unwrap_not(b)
        need_inv = want_inv ^ inv
        if not isinstance(b, int) or b not in driver_of:
            return None
        c = driver_of[b]
        t = c["type"]
        cc = c["connections"]
        if not need_inv:
            if t == "$_OR_":
                return _norm_pair(cc["A"][0], False, cc["B"][0], False)
            if t == "$_ORNOT_":
                return _norm_pair(cc["A"][0], False, cc["B"][0], True)
            if t == "$_NAND_":
                return _norm_pair(cc["A"][0], True, cc["B"][0], True)
        else:
            if t == "$_NOR_":
                return _norm_pair(cc["A"][0], False, cc["B"][0], False)
            if t == "$_ANDNOT_":
                # ~(A & ~B) = ~A | B
                return _norm_pair(cc["A"][0], True, cc["B"][0], False)
            if t == "$_AND_":
                return _norm_pair(cc["A"][0], True, cc["B"][0], True)
        return None

    # Form 1 (SOP): t1 | t2 (or ~(t1 | t2)) where t1, t2 are conjunctions
    sop_pair: tuple[list[tuple[int | str, bool]] | None, list[tuple[int | str, bool]] | None, bool] | None = None
    if ct in ("$_OR_", "$_NOR_"):
        sop_pair = (_as_conj(conns["A"][0], False), _as_conj(conns["B"][0], False), ct == "$_NOR_")
    elif ct == "$_ORNOT_":
        sop_pair = (_as_conj(conns["A"][0], False), _as_conj(conns["B"][0], True), False)
    elif ct == "$_NAND_":
        # ~(A & B) = ~A | ~B
        sop_pair = (_as_conj(conns["A"][0], True), _as_conj(conns["B"][0], True), False)

    if sop_pair is not None and sop_pair[0] and sop_pair[1]:
        nt1, nt2, inv_out = sop_pair
        for i in (0, 1):
            for j in (0, 1):
                if nt1[i][0] == nt2[j][0] and nt1[i][1] != nt2[j][1]:
                    sel = nt1[i][0]
                    o1, inv1 = nt1[1 - i]
                    o2, inv2 = nt2[1 - j]
                    if not nt1[i][1]:
                        return sel, o1, inv1, o2, inv2, inv_out
                    return sel, o2, inv2, o1, inv1, inv_out

    # Form 2 (POS): (s | lo) & (~s | hi) == (s ? hi : lo)
    pos_pair: tuple[list[tuple[int | str, bool]] | None, list[tuple[int | str, bool]] | None, bool] | None = None
    if ct in ("$_AND_", "$_NAND_"):
        pos_pair = (_as_disj(conns["A"][0], False), _as_disj(conns["B"][0], False), ct == "$_NAND_")
    elif ct == "$_ANDNOT_":
        pos_pair = (_as_disj(conns["A"][0], False), _as_disj(conns["B"][0], True), False)
    elif ct == "$_NOR_":
        pos_pair = (_as_disj(conns["A"][0], True), _as_disj(conns["B"][0], True), False)

    if pos_pair is not None and pos_pair[0] and pos_pair[1]:
        nt1, nt2, inv_out = pos_pair
        for i in (0, 1):
            for j in (0, 1):
                if nt1[i][0] == nt2[j][0] and nt1[i][1] != nt2[j][1]:
                    sel = nt1[i][0]
                    o1, inv1 = nt1[1 - i]
                    o2, inv2 = nt2[1 - j]
                    # In (sel | o1) & (~sel | o2): when sel=1 -> o2 (hi); when sel=0 -> o1 (lo)
                    if not nt1[i][1]:
                        return sel, o2, inv2, o1, inv1, inv_out
                    return sel, o1, inv1, o2, inv2, inv_out

    return None


def _eval_cone_bits(
    topo: list[int],
    driver_of: dict[int, dict],
    env: dict[int, int],
) -> dict[int, int]:
    vals = dict(env)
    for gbit in topo:
        cell = driver_of[gbit]
        inps = _gate_inputs(cell)
        iv = [0 if x == "0" else 1 if x == "1" else vals.get(x, 0) for x in inps]
        vals[gbit] = _eval_gate(
            cell["type"],
            iv[0],
            iv[1] if len(iv) > 1 else 0,
            iv[2] if len(iv) > 2 else 0,
        )
    return vals


def _decode_single_word_predicate(
    net_bit: int,
    driver_of: dict[int, dict],
    bit_to_source: dict[int, tuple[str, int, int]],
) -> str | None:
    """If `net_bit` depends solely on one multi-bit signal `S[W-1:0]` (2 <= W <= 10),
    evaluate its exact Boolean function and return a concise word-level predicate
    like `rg0 == 4'd0`, `rg0 != 4'd0`, `rg0 == 4'd15`, `rg0 < 4'd6`, `rg0 >= 4'd10`,
    `rg0 inside {1, 3, 5}`, or `None` if complex.
    """
    topo, leaves = _fanin_cone([net_bit], driver_of)
    if not topo or not leaves:
        return None
    sigs = {bit_to_source[b][0] for b in leaves if b in bit_to_source}
    if len(sigs) != 1:
        return None
    sname = next(iter(sigs))
    used_pos = sorted(bit_to_source[b][1] for b in leaves if b in bit_to_source)
    sw = next(bit_to_source[b][2] for b in leaves if b in bit_to_source)
    if sw < 2 or len(used_pos) > 8:
        return None
    # Check full-word support or contiguous slice
    lo, hi = used_pos[0], used_pos[-1]
    if len(used_pos) != (hi - lo + 1):
        return None
    w = len(used_pos)
    pos_to_bit = {bit_to_source[b][1]: b for b in leaves if b in bit_to_source}
    sig_ref = sname if (lo == 0 and hi == sw - 1) else f"{sname}[{hi}:{lo}]"

    ones: list[int] = []
    n_states = 1 << w
    for val in range(n_states):
        env = {pos_to_bit[lo + k]: (val >> k) & 1 for k in range(w)}
        out = _eval_cone_bits(topo, driver_of, env).get(net_bit, 0)
        if out:
            ones.append(val)

    if len(ones) == 0:
        return "1'b0"
    if len(ones) == n_states:
        return "1'b1"
    if len(ones) == 1:
        return f"({sig_ref} == {w}'d{ones[0]})"
    if len(ones) == n_states - 1:
        missing = next(v for v in range(n_states) if v not in set(ones))
        return f"({sig_ref} != {w}'d{missing})"
    # Contiguous range checks: `< K`, `>= K`, `lo <= x <= hi`
    if ones == list(range(0, len(ones))):
        return f"({sig_ref} < {w}'d{len(ones)})"
    if ones == list(range(ones[0], n_states)):
        return f"({sig_ref} >= {w}'d{ones[0]})"
    if ones == list(range(ones[0], ones[-1] + 1)):
        return f"({sig_ref} >= {w}'d{ones[0]} && {sig_ref} <= {w}'d{ones[-1]})"
    if len(ones) <= 4:
        vals_s = ", ".join(f"{w}'d{v}" for v in ones)
        return f"({sig_ref} in {{{vals_s}}})"
    zeros = [v for v in range(n_states) if v not in set(ones)]
    if len(zeros) <= 3:
        vals_s = ", ".join(f"{w}'d{v}" for v in zeros)
        return f"({sig_ref} not in {{{vals_s}}})"
    return None


def _probe_group_behavior(
    g: dict,
    ffs: list[FFNode],
    driver_of: dict[int, dict],
    bit_to_source: dict[int, tuple[str, int, int]],
    seed: int = 42,
    n_trials: int = 48,
) -> list[str]:
    """Fast 0-token functional probing of a register group's next-state logic.

    Checks across 48 random assignments whether the group exhibits clean
    high-level idioms: hold/enable, increment (+1), decrement (-1), shift-left,
    shift-right, parallel load from another register/port, or clear-to-const.
    """
    w = g["width"]
    if w < 2 or w > 32:
        return []
    ff_indices = g["ff_indices"]
    d_bits = [ffs[i].d_bit for i in ff_indices]
    q_bits = [ffs[i].q_bit for i in ff_indices]
    topo, leaves = _fanin_cone(d_bits, driver_of)
    if not topo or len(topo) > 800:
        return []

    rng = random.Random(seed + g["group_id"])
    mask = (1 << w) - 1

    n_hold = 0
    n_inc = 0
    n_dec = 0
    n_shl = 0
    n_shr = 0
    n_zero = 0
    # Also check if next-state equals another same-width signal on some trials
    same_w_sources: dict[str, list[int]] = defaultdict(list)
    for lb in leaves:
        if lb in bit_to_source:
            sn, bi, sw = bit_to_source[lb]
            if sn != g["name"] and sw == w:
                same_w_sources[sn].append((bi, lb))
    cand_copies: dict[str, int] = {
        sn: 0 for sn, items in same_w_sources.items() if len(items) == w
    }
    cand_copy_bits = {
        sn: [lb for _, lb in sorted(items)] for sn, items in same_w_sources.items() if len(items) == w
    }

    for _ in range(n_trials):
        env = {lb: rng.getrandbits(1) for lb in leaves}
        vals = _eval_cone_bits(topo, driver_of, env)
        cur_q = 0
        nxt_d = 0
        for k in range(w):
            cur_q |= (env.get(q_bits[k], 0) << k)
            db = d_bits[k]
            dv = 0 if db == "0" else 1 if db == "1" else vals.get(db, 0)
            nxt_d |= (dv << k)
        if nxt_d == cur_q:
            n_hold += 1
        elif nxt_d == ((cur_q + 1) & mask):
            n_inc += 1
        elif nxt_d == ((cur_q - 1) & mask):
            n_dec += 1
        elif (nxt_d >> 1) == (cur_q & (mask >> 1)) and w >= 3:
            n_shl += 1
        elif (nxt_d & (mask >> 1)) == (cur_q >> 1) and w >= 3:
            n_shr += 1
        elif nxt_d == 0:
            n_zero += 1
        for sn, bits_s in cand_copy_bits.items():
            sv = 0
            for k, sb in enumerate(bits_s):
                sv |= (env.get(sb, 0) << k)
            if nxt_d == sv and sv != cur_q:
                cand_copies[sn] += 1

    hints: list[str] = []
    if n_hold >= 4:
        hints.append(f"hold({n_hold}/{n_trials})")
    if n_inc >= 3:
        hints.append(f"inc+1({n_inc}/{n_trials})")
    if n_dec >= 3:
        hints.append(f"dec-1({n_dec}/{n_trials})")
    if n_shl >= 4:
        hints.append(f"shl({n_shl}/{n_trials})")
    if n_shr >= 4:
        hints.append(f"shr({n_shr}/{n_trials})")
    if n_zero >= 4:
        hints.append(f"clear0({n_zero}/{n_trials})")
    for sn, cnt in sorted(cand_copies.items(), key=lambda kv: -kv[1]):
        if cnt >= 4:
            hints.append(f"load_from:{sn}({cnt}/{n_trials})")
    return hints


_INDEX_RE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\[(\d+)\]")


def _collapse_vector_runs(
    lhs_prefix: str,
    indices: list[int],
    exprs: list[str],
    *,
    min_run: int = 3,
) -> list[str]:
    """Collapse consecutive linearly-indexed bit equations into vector slices or loops.

    Example 1 (all deltas in {0, +1}):
        rg1_next[1] = c3 ? rg1[0] : rg1[1]; ... rg1_next[30] = c3 ? rg1[29] : rg1[30];
      -> `rg1_next[30:1] = c3 ? rg1[29:0] : rg1[30:1];`
    Example 2 (some deltas == -1, e.g. bit-reversed load):
        rg0_next[1] = c42 ? x588d[7] : rg0[1]; ... rg0_next[8] = c42 ? x588d[0] : rg0[8];
      -> `// for (k = 1; k <= 8; k = k + 1) rg0_next[k] = c42 ? x588d[8-k] : rg0[k];`
    """
    if len(indices) < min_run:
        return [f"  {lhs_prefix}[{idx}] = {e};" for idx, e in zip(indices, exprs)]

    parsed: list[tuple[int, str, list[str], list[int]]] = []
    for idx, e in zip(indices, exprs):
        names: list[str] = []
        nums: list[int] = []

        def _repl(m: re.Match) -> str:
            names.append(m.group(1))
            nums.append(int(m.group(2)))
            return f"{m.group(1)}[#{len(nums) - 1}]"

        tmpl = _INDEX_RE.sub(_repl, e)
        parsed.append((idx, tmpl, names, nums))

    out: list[str] = []
    i = 0
    n = len(parsed)
    while i < n:
        idx0, tmpl0, names0, nums0 = parsed[i]
        # Try to extend a run starting at i with constant step +1 on lhs index
        if i + 1 < n and parsed[i + 1][0] == idx0 + 1 and parsed[i + 1][1] == tmpl0:
            deltas = [b - a for a, b in zip(nums0, parsed[i + 1][3])]
            if all(d in (-1, 0, 1) for d in deltas):
                j = i + 2
                while j < n:
                    idxj, tmplj, _, numsj = parsed[j]
                    if idxj != idx0 + (j - i) or tmplj != tmpl0:
                        break
                    if any(numsj[k] != nums0[k] + deltas[k] * (j - i) for k in range(len(deltas))):
                        break
                    j += 1
                run_len = j - i
                if run_len >= min_run:
                    end_idx = parsed[j - 1][0]
                    if all(d in (0, 1) for d in deltas):
                        # Pure Verilog vector slice!
                        def _sub_vec(m: re.Match) -> str:
                            slot = int(m.group(1))
                            a = nums0[slot]
                            d = deltas[slot]
                            if d == 0:
                                return f"[{a}]"
                            return f"[{a + run_len - 1}:{a}]"

                        vec_expr = re.sub(r"\[#(\d+)\]", _sub_vec, tmpl0)
                        out.append(f"  {lhs_prefix}[{end_idx}:{idx0}] = {vec_expr};")
                    else:
                        # Parameterized linear formula (exact for bit-reversed runs)
                        def _sub_k(m: re.Match) -> str:
                            slot = int(m.group(1))
                            a = nums0[slot]
                            d = deltas[slot]
                            if d == 0:
                                return f"[{a}]"
                            if d == 1:
                                off = a - idx0
                                return "[k]" if off == 0 else (f"[k+{off}]" if off > 0 else f"[k-{abs(off)}]")
                            # d == -1: val = a - (k - idx0) = (a + idx0) - k
                            c = a + idx0
                            return f"[{c}-k]"

                        loop_expr = re.sub(r"\[#(\d+)\]", _sub_k, tmpl0)
                        out.append(
                            f"  // for k = {idx0}..{end_idx}: {lhs_prefix}[k] = {loop_expr};"
                        )
                    i = j
                    continue
        out.append(f"  {lhs_prefix}[{idx0}] = {exprs[i]};")
        i += 1
    return out


def _extract_small_fsm_table(
    g: dict,
    ffs: list[FFNode],
    driver_of: dict[int, dict],
    leaf_name: dict[int, str],
    folded_stmt_count: int = 0,
) -> list[str] | None:
    """If a small complex/FSM register group (`2 <= width <= 4`, `cone_gates >= 12`)
    has `<= 6` total distinct input bits in its next-state cone (and its folded form
    is not already trivially short), emit a compact, exact state-transition table.
    """
    w = g["width"]
    if w < 2 or w > 4:
        return None
    if g["kind_hint"] != "fsm_scc" and folded_stmt_count <= 5:
        return None
    d_bits = [ffs[i].d_bit for i in g["ff_indices"]]
    q_bits = [ffs[i].q_bit for i in g["ff_indices"]]
    topo, leaves = _fanin_cone(d_bits, driver_of)
    if len(topo) < 12 or len(leaves) == 0 or len(leaves) > 6:
        return None
    q_set = set(q_bits)
    if not any(qb in q_set and qb in set(leaves) for qb in q_bits):
        return None

    other_bits = sorted([lb for lb in leaves if lb not in q_set], key=lambda b: leaf_name.get(b, str(b)))
    if len(other_bits) > 3:
        return None
    other_names = [leaf_name.get(b, f"b{b}") for b in other_bits]
    n_states = 1 << w
    n_in = 1 << len(other_bits)

    lines = [
        f"  // Auto-extracted EXACT transition table for {g['name']}[{w-1}:0]"
        + (f" (inputs MSB..LSB: {{{', '.join(reversed(other_names))}}})" if other_names else " (autonomous)")
    ]
    for st in range(n_states):
        trans: list[tuple[int, int]] = []
        for iv in range(n_in):
            env: dict[int, int] = {}
            for k in range(w):
                env[q_bits[k]] = (st >> k) & 1
            for k, ob in enumerate(other_bits):
                env[ob] = (iv >> k) & 1
            vals = _eval_cone_bits(topo, driver_of, env)
            nxt = 0
            for k in range(w):
                db = d_bits[k]
                dv = 0 if db == "0" else 1 if db == "1" else vals.get(db, 0)
                nxt |= dv << k
            trans.append((iv, nxt))
        unique_nxts = {nxt for _, nxt in trans}
        if len(unique_nxts) == 1:
            lines.append(f"  //   {g['name']}={w}'d{st} -> {w}'d{next(iter(unique_nxts))} (always)")
        else:
            iw = len(other_bits)
            entries = ", ".join(f"{iv:0{iw}b}->{nxt}" for iv, nxt in trans)
            lines.append(f"  //   {g['name']}={w}'d{st}: {entries}")
    return lines


def _extract_single_reg_luts(
    *,
    driver_of: dict[int, dict],
    bit_to_source: dict[int, tuple[str, int, int]],
    leaf_name: dict[int, str],
    ffs: list[FFNode],
    mod_ports: dict[str, dict],
    max_tables: int = 6,
) -> list[str]:
    """Detect non-trivial single-register-indexed ROM/LUT/decoder boundaries (3..5 index bits)
    and emit exact exhaustive value tables in <0.01s so the agent never writes decode scripts.
    """
    if not driver_of or len(driver_of) > 6000:
        return []

    topo_all: list[int] = []
    vis: set[int] = set()
    for root_b in driver_of:
        if root_b in vis:
            continue
        stack: list[tuple[int, bool]] = [(root_b, False)]
        while stack:
            node, post = stack.pop()
            if post:
                topo_all.append(node)
                continue
            if node in vis or node not in driver_of:
                continue
            vis.add(node)
            stack.append((node, True))
            for inp in _gate_inputs(driver_of[node]):
                if isinstance(inp, int) and inp in driver_of and inp not in vis:
                    stack.append((inp, False))

    leaf_list = sorted(leaf_name.keys())
    leaf_idx = {b: i for i, b in enumerate(leaf_list)}
    supp: dict[int, int] = {}
    depth: dict[int, int] = {}
    parents: dict[int, list[int]] = defaultdict(list)
    for b in topo_all:
        sm = 0
        dm = 0
        for inp in _gate_inputs(driver_of[b]):
            if isinstance(inp, int):
                if inp in leaf_idx:
                    sm |= 1 << leaf_idx[inp]
                elif inp in supp:
                    sm |= supp[inp]
                    if depth[inp] > dm:
                        dm = depth[inp]
                    parents[inp].append(b)
        supp[b] = sm
        depth[b] = dm + 1

    # Check both direct multi-bit combinational POs and internal maximal boundaries
    roots = {ff.d_bit for ff in ffs if isinstance(ff.d_bit, int)}
    po_name_of_bit: dict[int, str] = {}
    for pname, pinfo in sorted(mod_ports.items()):
        if pinfo["direction"] == "output":
            bits = pinfo["bits"]
            for i, b in enumerate(bits):
                if isinstance(b, int):
                    roots.add(b)
                    po_name_of_bit[b] = pname if len(bits) == 1 else f"{pname}[{i}]"

    by_supp: dict[int, list[int]] = defaultdict(list)
    for b in topo_all:
        sm = supp[b]
        pc = sm.bit_count()
        if 3 <= pc <= 5 and depth[b] >= 3:
            is_boundary = (b in roots) or any(supp.get(p, 0) != sm for p in parents.get(b, ()))
            if is_boundary:
                by_supp[sm].append(b)

    tables: list[tuple[int, list[str]]] = []
    for sm, nodes in by_supp.items():
        if len(nodes) < 4 or len(nodes) > 16:
            continue
        in_bits = [leaf_list[i] for i in range(len(leaf_list)) if (sm >> i) & 1]
        sigs = {bit_to_source[b][0] for b in in_bits if b in bit_to_source}
        if len(sigs) != 1:
            continue
        sig_name = next(iter(sigs))
        pos_map = {bit_to_source[b][1]: b for b in in_bits if b in bit_to_source}
        positions = sorted(pos_map.keys())
        sw = bit_to_source[in_bits[0]][2]
        if positions[-1] - positions[0] + 1 != len(positions):
            continue
        tc, _ = _fanin_cone(nodes, driver_of)
        if len(tc) < 20:
            continue

        lo, hi = positions[0], positions[-1]
        iw = len(positions)
        sig_ref = sig_name if (lo == 0 and hi == sw - 1) else f"{sig_name}[{hi}:{lo}]"
        # Prefer PO bit ordering when outputs are PO bits; else stable bit ID order
        out_bits = sorted(nodes, key=lambda b: (0, po_name_of_bit[b]) if b in po_name_of_bit else (1, b))
        ow = len(out_bits)
        vals: list[int] = []
        for idx_v in range(1 << iw):
            env = {pos_map[lo + k]: (idx_v >> k) & 1 for k in range(iw)}
            ev = _eval_cone_bits(tc, driver_of, env)
            ov = 0
            for k, ob in enumerate(out_bits):
                ov |= (ev.get(ob, 0) << k)
            vals.append(ov)
        if len(set(vals)) <= 2:
            continue

        po_tags = [po_name_of_bit[b] for b in out_bits if b in po_name_of_bit]
        dst_desc = (
            f"POs {po_tags[0]}..{po_tags[-1]}" if len(po_tags) == ow else f"{ow}-bit internal LUT ({len(tc)} gates)"
        )
        hex_w = (ow + 3) // 4
        lines_t = [f"// LUT({sig_ref}) -> {dst_desc} ({1 << iw}x{ow}b):"]
        for row in range(0, len(vals), 8):
            chunk = " ".join(f"{row + j:02d}:{v:0{hex_w}x}" for j, v in enumerate(vals[row : row + 8]))
            lines_t.append(f"//   {chunk}")
        tables.append((-len(tc), lines_t))

    if not tables:
        return []
    tables.sort(key=lambda x: x[0])
    out_lines = ["// === Auto-Extracted Single-Register ROM / LUT Tables ==="]
    for _, tlines in tables[:max_tables]:
        out_lines.extend(tlines)
    out_lines.append("")
    return out_lines


def _build_folded_exprs(
    *,
    roots: list[int | str],
    driver_of: dict[int, dict],
    leaf_name: dict[int, str],
    shared_ctrl_name: dict[int, str],
    prefix: str = "",
    max_inline_len: int = 120,
    max_inline_depth: int = 6,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Algebraically fold a cone into compact local definitions + root expressions.

    - Reconstructs 2:1 muxes `sel ? hi : lo` across SOP/POS/NAND-NAND/NOR-NOR patterns.
    - Simplifies `~(~x) -> x`, degenerate muxes, and constant identities.
    - Keeps shared controls (`shared_ctrl_name`) as atomic references so common
      decoders/enables are NOT duplicated across equations.
    - Computes exact fanout on the mux-collapsed DAG and inlines single-use wires
      while keeping line length <= `max_inline_len`.
    """
    topo, _ = _fanin_cone(roots, driver_of)

    # Detect mux patterns first so their internal AND/OR/NOT nodes aren't emitted separately
    mux_cache: dict[int, tuple[int | str, int | str, bool, int | str, bool, bool] | None] = {}
    for b in topo:
        mux_cache[b] = _match_mux2(b, driver_of)

    # Compute exact fanout on the EFFECTIVE mux-collapsed DAG reachable from roots
    fanout: dict[int, int] = defaultdict(int)
    seen_fanout: set[int] = set()

    def _effective_children(b: int) -> list[int | str]:
        m = mux_cache.get(b)
        if m is not None:
            return [m[0], m[1], m[3]]
        return _gate_inputs(driver_of[b])

    def _walk_fanout(b: int | str, is_root: bool = False) -> None:
        if not isinstance(b, int):
            return
        if b in leaf_name:
            return
        if not is_root and b in shared_ctrl_name:
            return
        if b not in driver_of:
            return
        fanout[b] += 1
        if b in seen_fanout:
            return
        seen_fanout.add(b)
        for ch in _effective_children(b):
            _walk_fanout(ch, is_root=False)

    root_set = {r for r in roots if isinstance(r, int)}
    for r in roots:
        _walk_fanout(r, is_root=True)

    expr_cache: dict[int, tuple[str, int]] = {}  # bit -> (expr, depth)
    local_defs: list[tuple[str, str]] = []
    local_idx = 0

    def _simplify_mux(se: str, he: str, le: str) -> str:
        if he == le:
            return he
        if he == "1'b1" and le == "1'b0":
            return se
        if he == "1'b0" and le == "1'b1":
            return _negate_expr(se)
        if he == "1'b1":
            return f"{_wrap(se)} | {_wrap(le)}"
        if le == "1'b0":
            return f"{_wrap(se)} & {_wrap(he)}"
        if he == "1'b0":
            return f"{_negate_expr(se)} & {_wrap(le)}"
        if le == "1'b1":
            return f"{_negate_expr(se)} | {_wrap(he)}"
        return f"{_wrap(se)} ? {_wrap(he)} : {_wrap(le)}"

    def _resolve_leaf(b: int | str, is_root: bool = False) -> tuple[str, int] | None:
        if b == "0":
            return "1'b0", 0
        if b == "1":
            return "1'b1", 0
        if b in ("x", "z"):
            return "1'b0", 0
        assert isinstance(b, int)
        if b in leaf_name:
            return leaf_name[b], 0
        if not is_root and b in shared_ctrl_name:
            return shared_ctrl_name[b], 0
        if b in expr_cache:
            return expr_cache[b]
        return None

    def _compute_bottom_up(root_bit: int | str) -> tuple[str, int]:
        nonlocal local_idx
        res = _resolve_leaf(root_bit, is_root=True)
        if res is not None:
            return res
        assert isinstance(root_bit, int)
        stack: list[tuple[int, bool, bool]] = [(root_bit, True, False)]
        while stack:
            b, is_root, ready = stack.pop()
            if not is_root and b in expr_cache:
                continue
            if not ready:
                stack.append((b, is_root, True))
                m = mux_cache.get(b)
                if m is not None:
                    deps = [m[0], m[1], m[3]]
                else:
                    deps = _gate_inputs(driver_of[b])
                for x in reversed(deps):
                    if isinstance(x, int) and _resolve_leaf(x, is_root=False) is None:
                        stack.append((x, False, False))
                continue

            m = mux_cache.get(b)
            if m is not None:
                sel_b, hi_b, hi_inv, lo_b, lo_inv, inv_o = m
                se, sd = _resolve_leaf(sel_b, is_root=False)  # type: ignore[misc]
                he, hd = _resolve_leaf(hi_b, is_root=False)   # type: ignore[misc]
                le, ld = _resolve_leaf(lo_b, is_root=False)   # type: ignore[misc]
                if hi_inv:
                    he = _negate_expr(he)
                if lo_inv:
                    le = _negate_expr(le)
                if inv_o:
                    he = _negate_expr(he)
                    le = _negate_expr(le)
                e = _simplify_mux(se, he, le)
                d = 1 + max(sd, hd, ld)
            else:
                cell = driver_of[b]
                ct = cell["type"]
                inps = _gate_inputs(cell)
                es = [_resolve_leaf(x, is_root=False) for x in inps]
                d = 1 + max(x[1] for x in es)  # type: ignore[index]
                a_e = es[0][0]  # type: ignore[index]
                if ct == "$_BUF_":
                    e = a_e
                elif ct == "$_NOT_":
                    e = _negate_expr(a_e)
                elif ct == "$_AND_":
                    e = f"{_wrap(a_e)} & {_wrap(es[1][0])}"  # type: ignore[index]
                elif ct == "$_NAND_":
                    e = f"~({_wrap(a_e)} & {_wrap(es[1][0])})"  # type: ignore[index]
                elif ct == "$_OR_":
                    e = f"{_wrap(a_e)} | {_wrap(es[1][0])}"  # type: ignore[index]
                elif ct == "$_NOR_":
                    e = f"~({_wrap(a_e)} | {_wrap(es[1][0])})"  # type: ignore[index]
                elif ct == "$_XOR_":
                    e = f"{_wrap(a_e)} ^ {_wrap(es[1][0])}"  # type: ignore[index]
                elif ct == "$_XNOR_":
                    e = f"~({_wrap(a_e)} ^ {_wrap(es[1][0])})"  # type: ignore[index]
                elif ct == "$_ANDNOT_":
                    e = f"{_wrap(a_e)} & {_negate_expr(es[1][0])}"  # type: ignore[index]
                elif ct == "$_ORNOT_":
                    e = f"{_wrap(a_e)} | {_negate_expr(es[1][0])}"  # type: ignore[index]
                else:
                    e = f"{ct}({', '.join(x[0] for x in es)})"  # type: ignore[index]

            if not is_root and b not in root_set and (
                (fanout[b] >= 2 and (len(e) > 22 or d >= 2)) or len(e) > max_inline_len or d > max_inline_depth
            ):
                tname = f"{prefix}t{local_idx}"
                local_idx += 1
                local_defs.append((tname, e))
                expr_cache[b] = (tname, 0)
            else:
                expr_cache[b] = (e, d)
        return expr_cache[root_bit]

    root_exprs = [_compute_bottom_up(r)[0] for r in roots]
    return local_defs, root_exprs


def _extract_fa_carry_chains(
    converted_json_path: Path,
    *,
    top: str,
    ff_cell_to_group: dict[str, tuple[str, int]],
    timeout: float = 25.0,
) -> tuple[list[dict], dict[str, tuple[int, int]]]:
    """Run Yosys `extract_fa` (~2s on 25k gates) to recover ripple-carry & CSA adder/counter chains.

    Returns `(chains, bit_name_to_chain_pos)` where `chains` lists maximal `$fa` carry chains
    of length >= 4 with target registers/ports and operand summaries.
    """
    try:
        yosys = resolve_tool("yosys")
    except FileNotFoundError:
        return [], {}
    with tempfile.TemporaryDirectory(prefix="netx-fa-") as td:
        tdir = Path(td)
        fa_json = tdir / "fa.json"
        r = run_safe(
            [yosys, "-q", "-p", f"read_json {converted_json_path}; extract_fa; write_json {fa_json}"],
            cwd=tdir,
            timeout=timeout,
            mem_limit_mb=4096.0,
        )
        if r.returncode != 0 or not fa_json.is_file():
            return [], {}
        mod = json.loads(fa_json.read_text(encoding="utf-8"))["modules"][top]

    # Map bit -> readable label (ports and FF Qs/Ds via exact FF cell names)
    bit_label: dict[int, str] = {}
    d_bit_to_target: dict[int, list[str]] = defaultdict(list)
    for pname, pinfo in sorted(mod.get("ports", {}).items()):
        bits = pinfo["bits"]
        w = len(bits)
        for i, b in enumerate(bits):
            if isinstance(b, int):
                lbl = pname if w == 1 else f"{pname}[{i}]"
                if pinfo["direction"] == "input":
                    bit_label[b] = lbl
                else:
                    d_bit_to_target[b].append(f"PO:{lbl}")

    fa_cells: list[dict] = []
    # Also trace 1-hop `$_MUX_` / `$_NOT_` / `$_BUF_` forward from $fa sum outputs to FF Ds
    fwd_1hop: dict[int, list[int]] = defaultdict(list)
    for cname, cell in sorted(mod.get("cells", {}).items()):
        ct = cell["type"]
        conns = cell["connections"]
        if ct in FF_TYPES:
            clean_c = cname.lstrip("\\")
            ginfo = ff_cell_to_group.get(clean_c)
            lbl = f"{ginfo[0]}[{ginfo[1]}]" if ginfo else clean_c
            qb = conns["Q"][0]
            db = conns["D"][0]
            if isinstance(qb, int):
                bit_label[qb] = lbl
            if isinstance(db, int):
                d_bit_to_target[db].append(lbl)
        elif ct == "$fa":
            a_b = conns["A"][0]
            b_b = conns["B"][0]
            c_b = conns["C"][0]
            x_b = conns["X"][0]  # carry out
            y_b = conns["Y"][0]  # sum out
            if isinstance(x_b, int) and isinstance(y_b, int):
                fa_cells.append({
                    "id": len(fa_cells),
                    "inps": [a_b, b_b, c_b],
                    "cout": x_b,
                    "sum": y_b,
                })
        elif ct in ("$_MUX_", "$_NMUX_", "$_NOT_", "$_BUF_"):
            yb = conns["Y"][0]
            if isinstance(yb, int):
                for k in ("A", "B"):
                    if k in conns and isinstance(conns[k][0], int):
                        fwd_1hop[conns[k][0]].append(yb)

    if not fa_cells:
        return [], {}

    # Build carry graph: fa_u -> fa_v whenever fa_u.cout (or ~fa_u.cout) feeds an input of fa_v
    not_src: dict[int, int] = {}
    for cell in mod.get("cells", {}).values():
        if cell["type"] == "$_NOT_":
            yb = cell["connections"]["Y"][0]
            ab = cell["connections"]["A"][0]
            if isinstance(yb, int) and isinstance(ab, int):
                not_src[yb] = ab

    cout_to_fa: dict[int, int] = {fc["cout"]: fc["id"] for fc in fa_cells}
    next_fa: dict[int, list[int]] = defaultdict(list)
    prev_fa: dict[int, list[int]] = defaultdict(list)
    for fc in fa_cells:
        vid = fc["id"]
        for inp in fc["inps"]:
            if not isinstance(inp, int):
                continue
            uid = cout_to_fa.get(inp)
            if uid is None and inp in not_src:
                uid = cout_to_fa.get(not_src[inp])
            if uid is not None and uid != vid:
                next_fa[uid].append(vid)
                prev_fa[vid].append(uid)

    # Extract maximal linear/tree carry chains starting from heads (in-degree 0)
    visited_fa: set[int] = set()
    raw_chains: list[list[int]] = []
    heads = [fc["id"] for fc in fa_cells if not prev_fa[fc["id"]] and next_fa[fc["id"]]]
    for h in heads:
        if h in visited_fa:
            continue
        chain: list[int] = []
        cur: int | None = h
        while cur is not None and cur not in visited_fa:
            visited_fa.add(cur)
            chain.append(cur)
            nxts = [v for v in next_fa[cur] if v not in visited_fa]
            cur = nxts[0] if nxts else None
        if len(chain) >= 4:
            raw_chains.append(chain)

    raw_chains.sort(key=lambda ch: (-len(ch), ch[0]))
    chains_out: list[dict] = []
    ff_cell_pos: dict[str, tuple[int, int]] = {}

    for cid, ch in enumerate(raw_chains[:24]):
        target_regs: dict[str, int] = defaultdict(int)
        src_sigs: dict[str, int] = defaultdict(int)
        for pos, fid in enumerate(ch):
            fc = fa_cells[fid]
            # Check inputs (excluding carry-in from predecessor)
            prev_c = fa_cells[ch[pos - 1]]["cout"] if pos > 0 else None
            for inp in fc["inps"]:
                if not isinstance(inp, int) or inp == prev_c or not_src.get(inp) == prev_c:
                    continue
                lbl = bit_label.get(inp) or bit_label.get(not_src.get(inp, -1))
                if lbl:
                    src_sigs[lbl.split("[", 1)[0]] += 1
            # Check sum output (0-hop or 1-hop through enable mux/not) -> target register/PO
            s_b = fc["sum"]
            cand_bs = [s_b] + fwd_1hop.get(s_b, [])
            for cb in cand_bs:
                for tgt in d_bit_to_target.get(cb, ()):
                    target_regs[tgt.split("[", 1)[0]] += 1
                    ff_cell_pos.setdefault(tgt, (cid, pos))
        top_tgts = [f"{k}({v}b)" for k, v in sorted(target_regs.items(), key=lambda kv: -kv[1])[:4]]
        top_srcs = [f"{k}({v}b)" for k, v in sorted(src_sigs.items(), key=lambda kv: -kv[1])[:4]]
        # Classify counter/inc vs general adder
        is_self = bool(target_regs and src_sigs and set(target_regs.keys()) & set(src_sigs.keys()))
        chains_out.append({
            "chain_id": f"fa_chain_{cid}",
            "width": len(ch),
            "kind": "counter_or_accum" if is_self else "adder_or_csa",
            "sources": top_srcs,
            "targets": top_tgts,
        })
    return chains_out, ff_cell_pos


def _detect_register_arrays(
    groups: list[dict],
    ffs: list[FFNode],
    driver_of: dict[int, dict],
    topo_all: list[int],
    bit_to_source: dict[int, tuple[str, int, int]],
    leaf_name: dict[int, str],
) -> tuple[list[dict], set[str]]:
    """0-token 2D Register Array / Register-File detector (shared `data_in` bus across enabled words).

    1. Groups same-width (`>= 4`-bit) enabled register groups that share the exact same
       `data_in_bits` set (e.g. `31 x 32b` register file or `4 x 32b` FIFO buffer).
    2. Aligns all words in lockstep across bit lanes `0..W-1` (ordered by PI/PO bus bit or
       `data_in` fan-in cone size so bit 0 -> MSB is consistent across the entire array).
    3. Decodes the write-enable decoder (`en_0 .. en_{N-1}`) to identify write-address & global-we
       support signals (and sorts words by decoded write address when unique).
    4. Runs an O(E) forward bitmask pass over `driver_of` to detect read-port MUX trees selecting
       across the array words on each bit lane, grouping lanes into multi-bit read ports.
    """
    by_dbus: dict[tuple[int, frozenset], list[dict]] = defaultdict(list)
    for g in groups:
        w = int(g["width"])
        dbits = g.get("data_in_bits")
        if w >= 4 and "en_bit" in g and dbits and len(dbits) == w and len(set(dbits)) == w:
            by_dbus[(w, frozenset(dbits))].append(g)

    arrays_out: list[dict] = []
    array_member_names: set[str] = set()

    cand_arrays = sorted(
        [(w, dset, gl) for (w, dset), gl in by_dbus.items() if len(gl) >= 2],
        key=lambda x: (-len(x[2]) * x[0], -x[0]),
    )

    for arr_idx, (w, _dset, gl) in enumerate(cand_arrays):
        # 1. Order the `w` shared data_in lanes consistently (cone size ascending -> LSB..MSB for ALU/adders)
        sample_dbits = list(gl[0]["data_in_bits"])
        cone_sz = {
            db: (len(_fanin_cone([db], driver_of)[0]) if isinstance(db, int) else 0)
            for db in sample_dbits
        }
        # Prefer direct PI bit index if >=75% of data_in bits come from a single multi-bit PI
        pi_hits: dict[str, list[tuple[int, int | str]]] = defaultdict(list)
        for db in sample_dbits:
            if isinstance(db, int) and db in bit_to_source:
                sn, bi, sw = bit_to_source[db]
                if sw >= w:
                    pi_hits[sn].append((bi, db))
        ordered_dbits: list[int | str]
        if pi_hits:
            best_sn, pairs = max(pi_hits.items(), key=lambda kv: len(kv[1]))
            if len(pairs) * 4 >= w * 3 and len({bi for bi, _ in pairs}) == len(pairs):
                bmap = {db: bi for bi, db in pairs}
                ordered_dbits = sorted(sample_dbits, key=lambda db: (0 if db in bmap else 1, bmap.get(db, 10**9), cone_sz[db]))
            else:
                ordered_dbits = sorted(sample_dbits, key=lambda db: (cone_sz[db], str(db)))
        else:
            ordered_dbits = sorted(sample_dbits, key=lambda db: (cone_sz[db], str(db)))

        # Re-index every word in lockstep with `ordered_dbits`
        lane_of_dbit = {db: k for k, db in enumerate(ordered_dbits)}
        for g in gl:
            perm = [None] * w
            for old_pos, db in enumerate(g["data_in_bits"]):
                perm[lane_of_dbit[db]] = old_pos
            if all(p is not None for p in perm):
                g["ff_indices"] = [g["ff_indices"][p] for p in perm]  # type: ignore[index]
                g["rst_bits"] = [g["rst_bits"][p] for p in perm]      # type: ignore[index]
                g["data_in_bits"] = [g["data_in_bits"][p] for p in perm]  # type: ignore[index]
                if "ff_cell_names" in g:
                    g["ff_cell_names"] = [g["ff_cell_names"][p] for p in perm]  # type: ignore[index]
                for pos, ffi in enumerate(g["ff_indices"]):
                    qb = ffs[ffi].q_bit
                    bit_to_source[qb] = (g["name"], pos, w)
                    leaf_name[qb] = f"{g['name']}[{pos}]"

        # 2. Decode write-enable support & order words by write-address when decodable
        en_bits = [int(g["en_bit"]) for g in gl]
        en_acts = [int(g["en_active"]) for g in gl]
        en_cones = [_fanin_cone([eb], driver_of) for eb in en_bits]
        all_en_leaves: set[int] = set()
        leaf_freq: dict[int, int] = defaultdict(int)
        for _t, lvs in en_cones:
            all_en_leaves |= lvs
            for lv in lvs:
                leaf_freq[lv] += 1
        n_words = len(gl)
        shared_en_leaves = sorted(
            [lv for lv, cnt in leaf_freq.items() if cnt * 2 >= n_words],
            key=lambda b: leaf_name.get(b, str(b)),
        )
        word_order = list(range(n_words))
        write_addr_desc = [leaf_name.get(b, f"b{b}") for b in shared_en_leaves[:10]]
        if 1 <= len(all_en_leaves) <= 10:
            all_lv_list = sorted(all_en_leaves)
            k_lv = len(all_lv_list)
            # For each word, find which assignments make its enable active
            active_masks: list[set[int]] = []
            for idx_w, (eb, act, (t_e, _)) in enumerate(zip(en_bits, en_acts, en_cones)):
                aset: set[int] = set()
                for msk in range(1 << k_lv):
                    env = {all_lv_list[j]: (msk >> j) & 1 for j in range(k_lv)}
                    ev = _eval_cone_bits(t_e, driver_of, env)
                    if ev.get(eb, 0) == act:
                        aset.add(msk)
                active_masks.append(aset)
            # Identify address bits (those that take constant value within each word's active set, differing across words)
            addr_idx: list[int] = []
            glob_en_idx: list[int] = []
            for j in range(k_lv):
                vals_per_word = []
                ok_const = True
                for aset in active_masks:
                    if not aset:
                        ok_const = False
                        break
                    vs = {(msk >> j) & 1 for msk in aset}
                    if len(vs) != 1:
                        ok_const = False
                        break
                    vals_per_word.append(next(iter(vs)))
                if ok_const:
                    if len(set(vals_per_word)) == 1:
                        glob_en_idx.append(j)
                    else:
                        addr_idx.append(j)
            if addr_idx:
                codes = []
                for idx_w, aset in enumerate(active_masks):
                    m0 = next(iter(aset))
                    code = sum((((m0 >> j) & 1) << bit_k) for bit_k, j in enumerate(addr_idx))
                    codes.append((code, idx_w))
                if len({c for c, _ in codes}) == n_words:
                    codes.sort()
                    word_order = [iw for _, iw in codes]
                write_addr_desc = (
                    [f"addr:{leaf_name.get(all_lv_list[j], f'b{all_lv_list[j]}')}" for j in addr_idx]
                    + [f"we:{leaf_name.get(all_lv_list[j], f'b{all_lv_list[j]}')}" for j in glob_en_idx]
                )

        ordered_gl = [gl[i] for i in word_order]
        for g in ordered_gl:
            array_member_names.add(g["name"])

        # 3. O(E) forward bitmask pass to detect read-port MUX trees over this array!
        wmask_of: dict[int, int] = {}
        lmask_of: dict[int, int] = {}
        for w_i, g in enumerate(ordered_gl):
            wm = 1 << w_i
            for lane_k, ffi in enumerate(g["ff_indices"]):
                qb = ffs[ffi].q_bit
                wmask_of[qb] = wm
                lmask_of[qb] = 1 << lane_k

        # Propagate single-lane array-word masks forward
        min_read_words = max(3, (n_words * 3) // 4)
        for b in topo_all:
            wm = 0
            lm = 0
            for inp in _gate_inputs(driver_of[b]):
                if isinstance(inp, int):
                    iw = wmask_of.get(inp, 0)
                    if iw:
                        wm |= iw
                        lm |= lmask_of[inp]
            if wm and lm.bit_count() == 1:
                wmask_of[b] = wm
                lmask_of[b] = lm

        # Find maximal single-lane read-mux outputs (fanout leaves the single-lane array tree)
        has_same_lane_child: set[int] = set()
        for b in topo_all:
            if b not in wmask_of:
                continue
            blm = lmask_of[b]
            for inp in _gate_inputs(driver_of[b]):
                if isinstance(inp, int) and lmask_of.get(inp) == blm and wmask_of.get(inp, 0) < wmask_of[b]:
                    has_same_lane_child.add(inp)

        # Group detected read-port bit nodes by their non-array control leaf support
        arr_q_bits = {ffs[ffi].q_bit for g in ordered_gl for ffi in g["ff_indices"]}
        rp_by_ctrl: dict[frozenset[int], dict[int, int]] = defaultdict(dict)
        for b, wm in wmask_of.items():
            if b in driver_of and b not in has_same_lane_child and wm.bit_count() >= min_read_words:
                lane_k = lmask_of[b].bit_length() - 1
                # Collect non-array leaves (capped shallow support of this read mux)
                _, lvs = _fanin_cone([b], driver_of)
                ctrl_lvs = frozenset(lv for lv in lvs if lv not in arr_q_bits)
                if 1 <= len(ctrl_lvs) <= 12:
                    rp_by_ctrl[ctrl_lvs].setdefault(lane_k, b)

        read_ports: list[dict] = []
        seen_rp_ctrl: set[tuple[str, ...]] = set()
        for clvs, lane_map in sorted(rp_by_ctrl.items(), key=lambda kv: -len(kv[1])):
            if len(lane_map) * 2 >= w:
                ctrl_names = [leaf_name.get(lv, f"b{lv}") for lv in sorted(clvs)[:8]]
                sig_rp = tuple(sorted(ctrl_names))
                if sig_rp in seen_rp_ctrl:
                    continue
                seen_rp_ctrl.add(sig_rp)
                read_ports.append({
                    "port_id": f"rport{len(read_ports)}",
                    "width": len(lane_map),
                    "ctrl_leaves": ctrl_names,
                })

        rst_vals = {
            ("none" if g["rst_bit"] is None else f"{w}'b" + "".join(str(b) for b in reversed(g["rst_bits"])))
            for g in ordered_gl
        }
        arrays_out.append({
            "array_id": f"arr{arr_idx}",
            "n_words": n_words,
            "width": w,
            "total_ffs": n_words * w,
            "rst_summary": next(iter(rst_vals)) if len(rst_vals) == 1 else "mixed",
            "write_ctrl": write_addr_desc[:10],
            "read_ports": read_ports[:4],
            "member_groups": [g["name"] for g in ordered_gl],
            "words_ff_cells": [g.get("ff_cell_names", []) for g in ordered_gl],
        })

    return arrays_out, array_member_names


def analyze_sequential_netlist(
    netlist_path: str | Path,
    *,
    out_dir: str | Path,
    top: str = "dut",
    cand_top: str | None = None,
    cells_path: str | Path | None = None,
    clock_port: str | None = None,
    reset_port: str | None = None,
    reset_active: int | None = None,
    max_cone_gates: int = 600,
) -> SequentialDossier:
    """Run 0-token NetX-Seq structural/algebraic analysis and emit dossier + folded view."""
    netlist_p = Path(netlist_path).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_lines = len(netlist_p.read_text(encoding="utf-8", errors="replace").splitlines())

    # 1. Reuse proven LOCA Stage-A conversion + 4-phase DANA/WordRev register grouping
    decomp = extract_cones(
        netlist_p,
        out_dir=out_dir / "stage_a",
        top=top,
        cells_path=cells_path,
        clock_port=clock_port,
        reset_port=reset_port,
        reset_active=reset_active,
        max_cone_gates=max_cone_gates,
        max_emitted_cones=96,
    )
    manifest = json.loads(Path(decomp.manifest_path).read_text(encoding="utf-8"))
    conv_data = json.loads((out_dir / "stage_a/converted.json").read_text(encoding="utf-8"))
    mod = conv_data["modules"][top]

    # Rebuild bit_to_source, leaf_name, driver_of, and FF list from converted.json
    bit_to_source: dict[int, tuple[str, int, int]] = {}
    leaf_name: dict[int, str] = {}
    for pname, pinfo in sorted(mod["ports"].items()):
        if pinfo["direction"] != "input":
            continue
        bits = pinfo["bits"]
        w = len(bits)
        for i, b in enumerate(bits):
            if isinstance(b, int):
                bit_to_source[b] = (pname, i, w)
                leaf_name[b] = pname if w == 1 else f"{pname}[{i}]"

    driver_of: dict[int, dict] = {}
    ffs: list[FFNode] = []
    for cname, cell in sorted(mod.get("cells", {}).items()):
        ct = cell["type"]
        if ct == "$scopeinfo":
            continue
        if ct in FF_TYPES:
            c = cell["connections"]
            r_bit = c["R"][0] if "R" in c and isinstance(c["R"][0], int) else None
            ffs.append(
                FFNode(
                    ff_idx=len(ffs),
                    cell_name=cname,
                    cell_type=ct,
                    q_bit=c["Q"][0],
                    d_bit=c["D"][0],
                    clk_bit=c["C"][0],
                    rst_bit=r_bit,
                    rst_active=(1 if ct[7] == "P" else 0) if r_bit is not None else None,
                    rst_val=int(ct[8]) if r_bit is not None else None,
                    q_name=cname,
                )
            )
        elif ct in COMB_GATES:
            y = cell["connections"]["Y"][0]
            if isinstance(y, int):
                driver_of[y] = cell

    groups = manifest["groups"]
    ff_to_group: dict[int, str] = {}
    for g in groups:
        gw = g["width"]
        for pos, ffi in enumerate(g["ff_indices"]):
            qb = ffs[ffi].q_bit
            bit_to_source[qb] = (g["name"], pos, gw)
            leaf_name[qb] = g["name"] if gw == 1 else f"{g['name']}[{pos}]"
            ff_to_group[ffi] = g["name"]

    # O(E) single reverse-topological propagation for FF-user counts & group-user bitmasks
    # (100% equivalent to per-FF cone DFS, ~100x faster on >10k-gate / >1k-FF circuits!)
    gate_fanouts: dict[int, list[int]] = defaultdict(list)
    net_gate_fanout: dict[int, int] = defaultdict(int)
    for ybit, cell in driver_of.items():
        for inp in _gate_inputs(cell):
            if isinstance(inp, int) and inp in driver_of:
                net_gate_fanout[inp] += 1
                gate_fanouts[inp].append(ybit)

    topo_all: list[int] = []
    vis_t: set[int] = set()
    for root_b in driver_of:
        if root_b in vis_t:
            continue
        stk: list[tuple[int, bool]] = [(root_b, False)]
        while stk:
            nb, post = stk.pop()
            if post:
                topo_all.append(nb)
                continue
            if nb in vis_t or nb not in driver_of:
                continue
            vis_t.add(nb)
            stk.append((nb, True))
            for inp in _gate_inputs(driver_of[nb]):
                if isinstance(inp, int) and inp in driver_of and inp not in vis_t:
                    stk.append((inp, False))

    group_name_by_idx = [g["name"] for g in groups]
    ff_to_gidx: dict[int, int] = {
        ffi: gi for gi, g in enumerate(groups) for ffi in g["ff_indices"]
    }
    first_ff: dict[int, int] = {}  # -2 means >= 2 distinct FFs
    net_group_mask: dict[int, int] = {}
    for ff in ffs:
        db = ff.d_bit
        if isinstance(db, int) and db in driver_of:
            prev = first_ff.get(db)
            if prev is None:
                first_ff[db] = ff.ff_idx
            elif prev != ff.ff_idx:
                first_ff[db] = -2
            gi = ff_to_gidx.get(ff.ff_idx)
            if gi is not None:
                net_group_mask[db] = net_group_mask.get(db, 0) | (1 << gi)
    for b in reversed(topo_all):
        cur_f = first_ff.get(b)
        cur_m = net_group_mask.get(b, 0)
        for fo_b in gate_fanouts.get(b, ()):
            cf = first_ff.get(fo_b)
            if cf is not None:
                if cur_f is None:
                    cur_f = cf
                elif cur_f != cf:
                    cur_f = -2
            cm = net_group_mask.get(fo_b, 0)
            if cm:
                cur_m |= cm
        if cur_f is not None:
            first_ff[b] = cur_f
        if cur_m:
            net_group_mask[b] = cur_m

    # 2a. 0-token 2D Register Array / Register-File detection (consistent cross-word bit alignment)
    reg_arrays, array_member_names = _detect_register_arrays(
        groups, ffs, driver_of, topo_all, bit_to_source, leaf_name
    )

    # 2b. 0-token Full-Adder / Carry-Chain extraction (`extract_fa`, ~2s on large netlists)
    fa_chains: list[dict] = []
    if len(ffs) >= 64 or len(driver_of) >= 1000:
        ff_cell_to_grp = {
            ffs[ffi].cell_name.lstrip("\\"): (g["name"], pos)
            for g in groups
            for pos, ffi in enumerate(g["ff_indices"])
        }
        fa_chains, _ = _extract_fa_carry_chains(
            out_dir / "stage_a/converted.json",
            top=top,
            ff_cell_to_group=ff_cell_to_grp,
        )

    # Extract hold-enable and sync-clear nets per FF (these are prime shared control candidates!)
    hold_ctrl_bits: dict[int, set[int]] = defaultdict(set)
    for ff in ffs:
        hc, cc = _extract_shallow_controls(ff, driver_of, max_depth=4)
        for cb, _ in hc:
            if cb in driver_of:
                hold_ctrl_bits[cb].add(ff.ff_idx)
        for cb, _, _ in cc:
            if cb in driver_of:
                hold_ctrl_bits[cb].add(ff.ff_idx)

    # Rank shared control nets: high gate fanout (>= 4) or explicit hold/sync-rst feeding >= 2 FFs
    # Exclude trivial single inverters of PIs/FFs
    shared_candidates: list[tuple[int, int, int]] = []
    for b, cell in driver_of.items():
        if cell["type"] in ("$_BUF_", "$_NOT_"):
            inp0 = cell["connections"]["A"][0]
            if isinstance(inp0, int) and inp0 in leaf_name:
                continue
        fo = net_gate_fanout[b]
        n_hold = len(hold_ctrl_bits.get(b, set()))
        has_multi_ff = first_ff.get(b) == -2
        if n_hold >= 2 or (fo >= 5 and has_multi_ff) or fo >= 8:
            shared_candidates.append((-(n_hold * 10 + fo), b, fo))
    shared_candidates.sort()
    # Cap shared controls at 48 cleanest top-ranked signals so dossier stays ultra-readable
    selected_ctrls = [b for _, b, _ in shared_candidates[:48]]
    # Order selected controls topologically so earlier controls can feed later controls
    ctrl_set = set(selected_ctrls)
    ctrl_topo: list[int] = []
    visited_c: set[int] = set()

    def _dfs_c(b: int) -> None:
        if b in visited_c:
            return
        visited_c.add(b)
        cell = driver_of.get(b)
        if cell:
            for inp in _gate_inputs(cell):
                if isinstance(inp, int) and inp in driver_of:
                    _dfs_c(inp)
        if b in ctrl_set:
            ctrl_topo.append(b)

    for b in selected_ctrls:
        _dfs_c(b)

    shared_ctrl_name: dict[int, str] = {}
    ctrl_records: list[dict] = []
    for idx, cb in enumerate(ctrl_topo):
        cname = f"c{idx}"
        # Fold definition of `cb` using ONLY earlier controls (so definitions are acyclic!)
        defs, [expr] = _build_folded_exprs(
            roots=[cb],
            driver_of=driver_of,
            leaf_name=leaf_name,
            shared_ctrl_name=shared_ctrl_name,
            prefix=f"{cname}_",
            max_inline_len=140,
            max_inline_depth=7,
        )
        pred = _decode_single_word_predicate(cb, driver_of, bit_to_source)
        gm = net_group_mask.get(cb, 0)
        used_groups = sorted(
            group_name_by_idx[gi] for gi in range(len(group_name_by_idx)) if (gm >> gi) & 1
        )
        ctrl_records.append({
            "name": cname,
            "bit": cb,
            "fanout": net_gate_fanout[cb],
            "predicate": pred,
            "expr": expr,
            "local_defs": defs,
            "used_by_groups": used_groups,
        })
        shared_ctrl_name[cb] = cname

    # 3. Analyze each register group: reset literal, behavioral hints, upstream/downstream groups
    group_summaries: list[dict] = []
    q_bit_to_group = {ffs[i].q_bit: g["name"] for g in groups for i in g["ff_indices"]}
    group_out_edges: dict[str, set[str]] = defaultdict(set)
    for g in groups:
        d_bits = [ffs[i].d_bit for i in g["ff_indices"]]
        topo, leaves = _fanin_cone(d_bits, driver_of)
        in_grps = sorted({q_bit_to_group[b] for b in leaves if b in q_bit_to_group and q_bit_to_group[b] != g["name"]})
        in_pis = sorted({bit_to_source[b][0] for b in leaves if b in bit_to_source and b not in q_bit_to_group})
        for src_g in in_grps:
            group_out_edges[src_g].add(g["name"])

        w = g["width"]
        if g["rst_bit"] is not None:
            rst_lit = f"{w}'b" + "".join(str(b) for b in reversed(g["rst_bits"]))
        else:
            rst_lit = "none"

        hints = _probe_group_behavior(
            g, ffs, driver_of, bit_to_source, n_trials=(16 if len(groups) > 80 else 48)
        )
        # Check which shared controls appear in this group's cone
        used_ctrls = [cr["name"] for cr in ctrl_records if g["name"] in cr["used_by_groups"]]
        group_summaries.append({
            "name": g["name"],
            "width": w,
            "kind_hint": g["kind_hint"],
            "rst_lit": rst_lit,
            "cone_gates": len(topo),
            "in_groups": in_grps,
            "in_pis": in_pis,
            "hints": hints,
            "controls": used_ctrls[:8],
        })
    for gs in group_summaries:
        gs["out_groups"] = sorted(group_out_edges.get(gs["name"], set()))

    # 4. Emit `folded_cones.v`: compact algebraic-folded next-state & PO expressions
    f_lines = [
        f"// NetX-Seq 0-token algebraic folded view of `{top}`",
        f"// Clock: {manifest['clock_port']} | Reset: {manifest['reset_port']} (active={manifest['reset_active']})",
        f"// Register groups: {len(groups)} ({len(ffs)} FFs) | Shared controls: {len(ctrl_records)}",
        "",
    ]
    if ctrl_records:
        f_lines.append("// === Shared Control / Subexpression Signals ===")
        for cr in ctrl_records:
            for tn, te in cr["local_defs"]:
                f_lines.append(f"wire {tn} = {te};")
            rhs = cr["predicate"] if cr["predicate"] else cr["expr"]
            note = f"  // raw: {cr['expr']}" if (cr["predicate"] and len(cr["expr"]) <= 90) else ""
            f_lines.append(f"wire {cr['name']} = {rhs};  // fanout={cr['fanout']} -> {','.join(cr['used_by_groups'][:6])}{note}")
        f_lines.append("")

    # Emit each register group's folded next-state equations (bounded cleanly on mega-circuits!)
    f_lines.append("// === Register Group Next-State Equations (ordered LSB -> MSB) ===")
    max_folded_total = 8000
    omitted_groups = 0
    for g, gs in zip(groups, group_summaries):
        w = g["width"]
        rname = g["name"]
        hint_s = f" hints=[{', '.join(gs['hints'])}]" if gs["hints"] else ""
        if len(f_lines) >= max_folded_total or (len(f_lines) >= 2500 and gs["cone_gates"] > 350):
            omitted_groups += 1
            if omitted_groups <= 40:
                f_lines.append(
                    f"// {rname}[{w-1}:0] ({g['kind_hint']}, rst={gs['rst_lit']}, gates={gs['cone_gates']}){hint_s}  [omitted: inspect netlist.v or cone {rname}]"
                )
            continue
        d_bits = [ffs[i].d_bit for i in g["ff_indices"]]
        defs, rexprs = _build_folded_exprs(
            roots=d_bits,
            driver_of=driver_of,
            leaf_name=leaf_name,
            shared_ctrl_name=shared_ctrl_name,
            prefix=f"{rname}_",
            max_inline_len=120,
            max_inline_depth=6,
        )
        f_lines.append(
            f"// {rname}[{w-1}:0] ({g['kind_hint']}, rst={gs['rst_lit']}, gates={gs['cone_gates']}){hint_s}"
        )
        collapsed = (
            [f"  {rname}_next = {rexprs[0]};"]
            if w == 1
            else _collapse_vector_runs(f"{rname}_next", list(range(w)), rexprs)
        )
        if len(defs) + len(collapsed) > 400 and len(groups) > 80:
            omitted_groups += 1
            f_lines.append(
                f"  // ... large folded cone ({len(defs) + len(collapsed)} lines, {gs['cone_gates']} gates) omitted; inspect netlist.v or `cone {rname}`"
            )
            f_lines.append("")
            continue
        fsm_tbl = _extract_small_fsm_table(
            g, ffs, driver_of, leaf_name, folded_stmt_count=len(defs) + len(collapsed)
        )
        if fsm_tbl is not None:
            f_lines.extend(fsm_tbl)
        for tn, te in defs:
            f_lines.append(f"  wire {tn} = {te};")
        f_lines.extend(collapsed)
        f_lines.append("")
    if omitted_groups > 40:
        f_lines.append(f"// ... plus {omitted_groups - 40} more register groups omitted (see dossier.md / netlist.v)")
        f_lines.append("")

    # Emit primary output assignments (direct + folded combinational POs)
    f_lines.append("// === Primary Output Equations ===")
    # Group direct vector POs cleanly for vector-run folding too
    direct_by_port: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for dpo in manifest["direct_pos"]:
        if "[" in dpo["lhs"]:
            pn, rest = dpo["lhs"].split("[", 1)
            direct_by_port[pn].append((int(rest.rstrip("]")), dpo["rhs"]))
        else:
            f_lines.append(f"  {dpo['lhs']} = {dpo['rhs']};  // direct")
    for pn, items in sorted(direct_by_port.items()):
        items.sort()
        idxs = [it[0] for it in items]
        rhss = [it[1] for it in items]
        for ln in _collapse_vector_runs(pn, idxs, rhss):
            f_lines.append(f"{ln}  // direct")
    # Reconstruct combinational POs directly from mod["ports"]
    direct_lhs = {dpo["lhs"] for dpo in manifest["direct_pos"]}
    for pname in sorted(mod["ports"].keys()):
        pinfo = mod["ports"][pname]
        if pinfo["direction"] != "output":
            continue
        bits = pinfo["bits"]
        w = len(bits)
        comb_indices = []
        comb_bits = []
        for i, b in enumerate(bits):
            lhs = pname if w == 1 else f"{pname}[{i}]"
            if lhs not in direct_lhs:
                comb_indices.append(i)
                comb_bits.append(b)
        if comb_bits:
            defs, rexprs = _build_folded_exprs(
                roots=comb_bits,
                driver_of=driver_of,
                leaf_name=leaf_name,
                shared_ctrl_name=shared_ctrl_name,
                prefix=f"po_{pname}_",
                max_inline_len=120,
                max_inline_depth=6,
            )
            for tn, te in defs:
                f_lines.append(f"  wire {tn} = {te};")
            if w == 1:
                f_lines.append(f"  {pname} = {rexprs[0]};")
            else:
                f_lines.extend(_collapse_vector_runs(pname, comb_indices, rexprs))

    lut_lines = _extract_single_reg_luts(
        driver_of=driver_of,
        bit_to_source=bit_to_source,
        leaf_name=leaf_name,
        ffs=ffs,
        mod_ports=mod["ports"],
    )
    if lut_lines:
        f_lines.extend(lut_lines)

    folded_path = out_dir / "folded_cones.v"
    folded_text = "\n".join(f_lines) + "\n"
    folded_path.write_text(folded_text, encoding="utf-8")
    folded_lines = len(f_lines)

    # 5. Emit `dossier.md`: crisp high-signal architectural map for Turn 1
    in_ports = [p for p in manifest["ports"] if p["direction"] == "input"]
    out_ports = [p for p in manifest["ports"] if p["direction"] == "output"]
    data_pi_bits = sum(
        int(p["width"])
        for p in in_ports
        if p["name"] not in (manifest["clock_port"], manifest.get("reset_port"))
    )
    rst_desc = (
        "none"
        if manifest["reset_port"] is None
        else f"`{manifest['reset_port']}` (active-{'high' if manifest['reset_active'] == 1 else 'low'})"
    )
    # Summarize exact FF clock/reset sensitivity directly from Stage-A FF cells
    ff_sens_counts: dict[str, int] = defaultdict(int)
    for ff in ffs:
        clk_e = "posedge" if ff.cell_type[6] == "P" else "negedge"
        if ff.rst_bit is not None and manifest["reset_port"] is not None:
            rst_e = "posedge" if manifest["reset_active"] == 1 else "negedge"
            sig = f"always @({clk_e} {manifest['clock_port']} or {rst_e} {manifest['reset_port']})  // async reset"
        else:
            sig = f"always @({clk_e} {manifest['clock_port']})  // no async reset"
        ff_sens_counts[sig] += 1
    ff_sens_summary = "; ".join(f"{cnt} FFs: `{sig}`" for sig, cnt in sorted(ff_sens_counts.items(), key=lambda kv: -kv[1]))

    # Exact copy-pasteable module port header so the agent never needs to inspect netlist.v / design_meta.json
    port_decls: list[str] = []
    for p in manifest["ports"]:
        rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
        port_decls.append(f"    {p['direction']:<6} {rng}{p['name']}")
    header_block = [f"module {cand_top or top} ("]
    for idx_p, decl in enumerate(port_decls):
        comma = "," if idx_p < len(port_decls) - 1 else ""
        header_block.append(f"{decl}{comma}")
    header_block.append(");")

    # Extract explicit FF power-on initializers (preserved by Stage-A converted.json)
    bit_init: dict[int, str] = {}
    for winfo in mod.get("netnames", {}).values():
        iv = winfo.get("attributes", {}).get("init", "")
        if iv:
            for b, ch in zip(winfo["bits"], reversed(iv)):
                if isinstance(b, int) and ch in "01":
                    bit_init[b] = ch
    n_init_0 = sum(1 for ff in ffs if bit_init.get(ff.q_bit) == "0")
    n_init_1 = sum(1 for ff in ffs if bit_init.get(ff.q_bit) == "1")
    n_init_x = len(ffs) - n_init_0 - n_init_1
    init_note = (
        f"**{n_init_0} FFs have explicit `.INIT(1'b0)`"
        + (f", {n_init_1} have `.INIT(1'b1)`" if n_init_1 else "")
        + f"** ({n_init_x} unconstrained `INIT=x`) — preserve matching `reg ... = 0;` initializers on unreset registers!"
        if (n_init_0 or n_init_1)
        else f"none explicit (`INIT=x` on all {len(ffs)} FFs)"
    )

    d_lines = [
        f"# NetX-Seq Structural Dossier (`{top}`)",
        "",
        f"- **Clock**: `{manifest['clock_port']}` | **Reset**: {rst_desc}",
        f"- **FF Sensitivity**: {ff_sens_summary}",
        f"- **Power-On Initializers**: {init_note}",
        f"- **Stats**: {len(ffs)} FFs ({len(driver_of)} unique 2-input gates) -> **{len(groups)} register groups** ({decomp.n_cones} cones), **{data_pi_bits} data PI bits**; raw {raw_lines} -> folded **{folded_lines} lines** ({100.0 * (1.0 - folded_lines / max(1, raw_lines)):+.1f}%)",
        "",
        "## Exact Module Interface (copy verbatim)",
        "```verilog",
        *header_block,
        "```",
        "",
    ]

    if reg_arrays:
        d_lines += [
            "## Detected 2D Register Arrays / Register Files (shared write-data bus)",
            "",
            "| Array | Geometry | Reset | Read Ports | Write Enable / Address Support | Member Groups (ordered) |",
            "|---|---|---|---|---|---|",
        ]
        for arr in reg_arrays:
            rps = (
                ", ".join(
                    f"{rp['port_id']}({rp['width']}b via {','.join(rp['ctrl_leaves'][:5])})"
                    for rp in arr["read_ports"]
                )
                or "-"
            )
            wctrl = ", ".join(arr["write_ctrl"][:6]) or "-"
            mems = ", ".join(arr["member_groups"][:5]) + (f" ... ({arr['n_words']} total)" if arr["n_words"] > 5 else "")
            d_lines.append(
                f"| `{arr['array_id']}` | **{arr['n_words']} × {arr['width']}b** ({arr['total_ffs']} FFs) | "
                f"`{arr['rst_summary']}` | {rps} | `{wctrl}` | {mems} |"
            )
        d_lines.append("")

    if fa_chains:
        d_lines += [
            "## Detected Arithmetic / Carry Chains (`extract_fa`, >= 4 bits)",
            "",
            "| Chain | Width | Kind | Input Sources | Target Registers / Signals |",
            "|---|---:|---|---|---|",
        ]
        for ch in fa_chains[:18]:
            d_lines.append(
                f"| `{ch['chain_id']}` | {ch['width']} | `{ch['kind']}` | "
                f"{', '.join(ch['sources']) or '-'} | {', '.join(ch['targets']) or '-'} |"
            )
        if len(fa_chains) > 18:
            d_lines.append(f"\n*(+ {len(fa_chains) - 18} more carry chains in `arch_map.json`)*")
        d_lines.append("")

    d_lines += [
        "## Register Groups (ordered LSB -> MSB)",
        "",
        "| Group | Width | Reset | Archetype | Gates | Detected Behavior Hints | Upstream Groups | Downstream Groups | PIs Read |",
        "|---|---:|---|---|---:|---|---|---|---|",
    ]
    # When 2D arrays are summarized above and there are many groups, prioritize non-array registers in the table
    non_arr_summaries = [gs for gs in group_summaries if gs["name"] not in array_member_names]
    if len(group_summaries) <= 96:
        show_groups = group_summaries
    elif reg_arrays:
        show_groups = sorted(
            non_arr_summaries, key=lambda x: (-x["width"], -x["cone_gates"], x["name"])
        )[:72]
    else:
        show_groups = sorted(
            group_summaries, key=lambda x: (-x["width"], -x["cone_gates"], x["name"])
        )[:80]
    for gs in show_groups:
        d_lines.append(
            f"| `{gs['name']}` | {gs['width']} | `{gs['rst_lit']}` | `{gs['kind_hint']}` | {gs['cone_gates']} | "
            f"{', '.join(gs['hints']) or '-'} | {', '.join(gs['in_groups'][:6]) or '-'} | "
            f"{', '.join(gs['out_groups'][:6]) or '-'} | {', '.join(gs['in_pis'][:5]) or '0 (autonomous)'} |"
        )
    shown_names = {gs["name"] for gs in show_groups}
    rem_non_arr = [gs for gs in non_arr_summaries if gs["name"] not in shown_names]
    if rem_non_arr or (reg_arrays and len(group_summaries) > 96):
        arr_note = (
            f"{len(array_member_names)} 2D-array word groups shown in table above; "
            if (reg_arrays and len(group_summaries) > 96)
            else ""
        )
        rem_g = len(rem_non_arr)
        rem_ffs = sum(gs["width"] for gs in rem_non_arr)
        d_lines.append(
            f"\n*({arr_note}+ {rem_g} smaller register groups totaling {rem_ffs} FFs omitted for brevity; full FF cell map in `arch_map.json` / `dossier_summary.json`)*"
        )

    if ctrl_records:
        d_lines += [
            "",
            "## Shared Control Signals (Factored Across Registers)",
            "",
            "| Signal | Fanout | Auto-Decoded Predicate / Expression | Used By |",
            "|---|---:|---|---|",
        ]
        for cr in ctrl_records[:28]:
            show = cr["predicate"] if cr["predicate"] else (cr["expr"][:85] + ("..." if len(cr["expr"]) > 85 else ""))
            d_lines.append(
                f"| `{cr['name']}` | {cr['fanout']} | `{show}` | {', '.join(cr['used_by_groups'][:6])} |"
            )

    if manifest["direct_pos"]:
        d_lines += [
            "",
            f"## Direct Primary Outputs ({len(manifest['direct_pos'])} bits wired directly from registers/inputs)",
            "",
        ]
        # Group consecutive port bits cleanly
        by_port: dict[str, list[tuple[int, str]]] = defaultdict(list)
        scalar_direct: list[str] = []
        for dpo in manifest["direct_pos"]:
            if "[" in dpo["lhs"]:
                pn, rest = dpo["lhs"].split("[", 1)
                by_port[pn].append((int(rest.rstrip("]")), dpo["rhs"]))
            else:
                scalar_direct.append(f"`{dpo['lhs']} = {dpo['rhs']}`")
        if scalar_direct:
            d_lines.append("- " + ", ".join(scalar_direct))
        for pn, items in sorted(by_port.items()):
            items.sort()
            sample = ", ".join(f"[{i}]={r}" for i, r in items[:4]) + (" ..." if len(items) > 4 else "")
            d_lines.append(f"- `{pn}` ({len(items)} bits): {sample}")

    d_lines += [
        "",
        "## Available Local Cones (for instant 0.1s `check-cone` or `table` inspection)",
        "",
        ", ".join(f"`{c.cone_id}`({c.n_gates}g)" for c in decomp.cones[:30])
        + (" ..." if len(decomp.cones) > 30 else ""),
        "",
    ]

    dossier_path = out_dir / "dossier.md"
    dossier_path.write_text("\n".join(d_lines), encoding="utf-8")

    # Keep dossier_summary.json compact (prevent O(N^2) multi-MB bloat on mega-circuits!)
    compact_groups = [
        {
            **gs,
            "in_groups": gs["in_groups"][:24],
            "out_groups": gs["out_groups"][:24],
            "in_pis": gs["in_pis"][:24],
        }
        for gs in group_summaries
    ]
    compact_ctrls = [
        {
            **cr,
            "used_by_groups": cr["used_by_groups"][:24],
        }
        for cr in ctrl_records
    ]
    summary = {
        "top": top,
        "clock_port": manifest["clock_port"],
        "reset_port": manifest["reset_port"],
        "reset_active": manifest["reset_active"],
        "n_ffs": len(ffs),
        "n_unique_gates": len(driver_of),
        "n_groups": len(groups),
        "n_cones": decomp.n_cones,
        "n_shared_controls": len(ctrl_records),
        "raw_lines": raw_lines,
        "folded_lines": folded_lines,
        "register_arrays": [
            {k: v for k, v in arr.items() if k != "words_ff_cells"} for arr in reg_arrays
        ],
        "fa_chains": fa_chains,
        "groups": compact_groups,
        "controls": compact_ctrls,
    }
    summary_path = out_dir / "dossier_summary.json"
    if len(groups) > 64:
        summary_path.write_text(json.dumps(summary, separators=(",", ":")) + "\n", encoding="utf-8")
    else:
        summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    # Emit compact host-path-free `arch_map.json` on larger designs (>= 64 FFs) for effortless `--state-map`
    arch_map_path_str: str | None = None
    if len(ffs) >= 64:
        arch_map = {
            "top": top,
            "n_ffs": len(ffs),
            "n_groups": len(groups),
            "register_arrays": reg_arrays,
            "fa_chains": fa_chains,
            "groups": [
                {
                    "name": g["name"],
                    "width": g["width"],
                    "kind_hint": g["kind_hint"],
                    "rst": (
                        "none"
                        if g["rst_bit"] is None
                        else f"{g['width']}'b" + "".join(str(b) for b in reversed(g["rst_bits"]))
                    ),
                    "has_direct_enable": ("en_bit" in g),
                    "ff_cells": g.get("ff_cell_names", []),
                }
                for g in groups
            ],
        }
        arch_p = out_dir / "arch_map.json"
        arch_p.write_text(json.dumps(arch_map, separators=(",", ":")) + "\n", encoding="utf-8")
        arch_map_path_str = str(arch_p)

    return SequentialDossier(
        top=top,
        clock_port=manifest["clock_port"],
        reset_port=manifest["reset_port"],
        reset_active=manifest["reset_active"],
        n_ffs=len(ffs),
        n_unique_gates=len(driver_of),
        n_groups=len(groups),
        n_cones=decomp.n_cones,
        n_shared_controls=len(ctrl_records),
        raw_lines=raw_lines,
        folded_lines=folded_lines,
        dossier_md_path=str(dossier_path),
        folded_cones_path=str(folded_path),
        manifest_path=decomp.manifest_path,
        converted_verilog=decomp.converted_verilog,
        summary_json_path=str(summary_path),
        arch_map_path=arch_map_path_str,
    )
