"""General formally-certified combinational cut tactics.

Two orthogonal, sound proof reductions for compositional verification:
  1. Additive Modular Bias Separation (`prove_additive_bias_separation`):
     Proves `orig(x, b) == cand(x, b) (mod 2^W)` by formally proving modular
     linearity `f(x, b) ≡ f(x, 0) + Δ(b) (mod 2^W)` on both `orig` and `cand`
     (using progressive `b`-free frontier abstraction depths `0, 1, 2, 3, full`
     so the nonlinear core is abstracted away during the linearity check),
     folding `b := 0`, and proving the lower-dimensional core `orig(x, 0) == cand(x, 0)`.
  2. Functional Cut Isomorphism Transfer (`prove_cut_isomorphism`):
     Finds a port-width-preserving bijection `π` between two active cut views via
     semantic word-role fingerprinting, then formally proves BOTH
     `dst_cand ≡ src_cand ∘ π` and `dst_orig ≡ src_orig ∘ π` via ABC CEC so any
     proof of `src` transfers soundly to `dst`.

Soundness invariant: Every reduction step is independently certified by ABC CEC
or complete-domain EPS/OMP-EPS; any failure or timeout degrades cleanly to `None`.
"""
from __future__ import annotations

import hashlib
import itertools
import math
import random
import tempfile
import time
from pathlib import Path

import numpy as np

from netx.circuit.netlist import Gate, Netlist, Word
from netx.circuit.sim import sim_words
from . import sca
from .cec import ABC
from .elaborate import run_cancellable_cmd
from .kernel import adaptive_cec_prove, eps_prove_pair, multi_density_sim_refute


def _abc_equiv_fast(
    oa: Path,
    ca: Path,
    timeout: float,
    *,
    try_variants: bool = True,
) -> str:
    """Run fast ABC CEC strategies (`&cec`, then `cec`, then `dcec`). Returns 'equiv'|'cex'|'unknown'."""
    if timeout <= 0.2:
        return "unknown"
    started = time.monotonic()
    deadline = started + timeout

    def _run_one(cmd_str: str, t_lim: float) -> str:
        if t_lim <= 0.15:
            return "unknown"
        try:
            outcome, _rc, out, err = run_cancellable_cmd([ABC, "-c", cmd_str], timeout=t_lim)
        except OSError:
            return "unknown"
        if outcome != "ok":
            return "unknown"
        txt = (out or "") + "\n" + (err or "")
        if "Networks are equivalent" in txt:
            return "equiv"
        if "Networks are NOT EQUIVALENT" in txt:
            return "cex"
        return "unknown"

    t_first = min(deadline - time.monotonic(), max(0.8, timeout * (0.40 if try_variants else 1.0)))
    st = _run_one(f"&cec {oa} {ca}", t_first)
    if st in ("equiv", "cex") or not try_variants:
        return st

    rem = deadline - time.monotonic()
    if rem > 0.4:
        t_cec = min(rem, max(0.8, rem * 0.55))
        t_int = max(1, int(math.ceil(t_cec)))
        st = _run_one(f"cec -T {t_int} {oa} {ca}", t_cec + 0.3)
        if st in ("equiv", "cex"):
            return st

    rem = deadline - time.monotonic()
    if rem > 0.4:
        t_int = max(1, int(math.ceil(rem)))
        st = _run_one(f"dcec -T {t_int} {oa} {ca}", rem + 0.3)
        if st in ("equiv", "cex"):
            return st
    return "unknown"


def _restrict_active_view(nl: Netlist) -> Netlist:
    """Restrict a single- or multi-output Netlist view to its active support PIs and fanin cone."""
    out_bits = [b for w in nl.out_words for b in w.bits]
    sup = nl.support_pis(out_bits)
    used_in = [Word(w.name, list(w.bits), True) for w in nl.in_words if set(w.bits) & sup]
    _, cone_gates = nl.fanin_cone(out_bits)
    return Netlist(
        name=nl.name,
        n_nets=nl.n_nets,
        net_names=dict(nl.net_names),
        gates=cone_gates,
        pis=[b for w in used_in for b in w.bits],
        pos=list(out_bits),
        in_words=used_in,
        out_words=[Word(w.name, list(w.bits), False) for w in nl.out_words],
        const0=nl.const0,
        const1=nl.const1,
    )


def _fold_word_to_zero(nl: Netlist, word_name: str) -> Netlist:
    """Exact combinational specialization setting all bits of `word_name` to constant 0."""
    target = next((w for w in nl.in_words if w.name == word_name), None)
    if target is None:
        return nl
    out_nl = Netlist(
        name=nl.name,
        n_nets=nl.n_nets,
        net_names=dict(nl.net_names),
        const0=nl.const0,
        const1=nl.const1,
    )
    c0 = out_nl.get_const(0)
    c1 = out_nl.get_const(1)
    consts = {c0: 0, c1: 1}
    alias: dict[int, int] = {b: c0 for b in target.bits}

    def ref(b: int) -> int:
        return alias.get(b, b)

    for g in nl.topo_gates():
        ins = [ref(b) for b in g.ins]
        k = g.kind
        if k == "mux" and len(ins) == 3:
            if ins[2] in consts:
                alias[g.out] = ins[1] if consts[ins[2]] else ins[0]
            elif ins[0] == ins[1]:
                alias[g.out] = ins[0]
            else:
                out_nl.gates.append(Gate("mux", g.out, (ins[0], ins[1], ins[2])))
            continue
        base = {"not": "buf", "nand": "and", "nor": "or", "xnor": "xor"}.get(k, k)
        inv = k in ("not", "nand", "nor", "xnor")
        val = None
        if base == "buf":
            if ins[0] in consts:
                val = consts[ins[0]]
        elif base in ("and", "or"):
            decisive = 0 if base == "and" else 1
            if any(consts.get(b) == decisive for b in ins):
                val = decisive
            else:
                ins = [b for b in ins if b not in consts]
                if not ins:
                    val = 1 - decisive
        elif base == "xor":
            inv ^= bool(sum(consts.get(b, 0) for b in ins) % 2)
            ins = [b for b in ins if b not in consts]
            if not ins:
                val = 0
        else:
            out_nl.gates.append(Gate(k, g.out, tuple(ins)))
            continue
        if val is not None:
            alias[g.out] = c1 if (val ^ int(inv)) else c0
        elif len(ins) == 1:
            if inv:
                out_nl.gates.append(Gate("not", g.out, (ins[0],)))
            else:
                alias[g.out] = ins[0]
        else:
            kind_out = {"and": "nand", "or": "nor", "xor": "xnor"}[base] if inv else base
            out_nl.gates.append(Gate(kind_out, g.out, tuple(ins)))

    out_words = [Word(w.name, [ref(b) for b in w.bits], False) for w in nl.out_words]
    out_bits = [b for w in out_words for b in w.bits]
    out_nl.out_words = out_words
    out_nl.pos = out_bits
    _, out_nl.gates = out_nl.fanin_cone(out_bits)
    rem_words = [Word(w.name, list(w.bits), True) for w in nl.in_words if w.name != word_name]
    out_nl.in_words = rem_words
    out_nl.pis = [b for w in rem_words for b in w.bits]
    return _restrict_active_view(out_nl)


def _eval_linear_delta(val: int, width: int, out_width: int, sign: int, is_signed: bool, shift: int) -> int:
    """Compute `(sign * (ext(val) << shift)) mod 2^out_width`."""
    if is_signed and width > 0 and (val >> (width - 1)) & 1:
        v = val - (1 << width)
    else:
        v = val
    return (sign * (v << shift)) & ((1 << out_width) - 1)


def _detect_additive_biases(
    orig_view: Netlist,
    cand_view: Netlist,
    used_in: list[Word],
    *,
    linear_hints: list[str] | None = None,
) -> list[tuple[str, int, bool, int]]:
    """Fast (<2ms) simulation screen detecting candidate modular-additive input words.

    Returns list of `(word_name, sign, is_signed, shift)` verified on both `cand_view` and `orig_view`.
    """
    if len(orig_view.out_words) != 1 or len(cand_view.out_words) != 1:
        return []
    out_w = orig_view.out_words[0]
    W = out_w.width
    if W < 2:
        return []
    mod_mask = (1 << W) - 1
    rng = random.Random(20261203)
    n_bg = 8
    hint_set = set(linear_hints or [])

    # Generate 8 random background assignments across all in_words
    all_names = [w.name for w in orig_view.in_words]
    widths = {w.name: w.width for w in orig_view.in_words}
    bgs = [{nm: rng.getrandbits(widths[nm]) for nm in all_names} for _ in range(n_bg)]

    # Restrict simulation checks to active words (width <= W)
    cands_to_test = [w for w in used_in if 1 <= w.width <= W]
    if hint_set:
        # Also accept short cut names (`foo` matching `__cut_foo`)
        expanded_hints = set(hint_set) | {f"__cut_{h}" for h in hint_set}
        cands_to_test.sort(key=lambda w: (0 if w.name in expanded_hints else 1, -w.width, w.name))
    else:
        cands_to_test.sort(key=lambda w: (-w.width, w.name))

    detected: list[tuple[str, int, bool, int]] = []
    for w in cands_to_test:
        k = w.width
        w_mask = (1 << k) - 1
        # Choose 3 distinct non-zero probe values including MSB=1 (to separate signed vs unsigned)
        p1 = 1 & w_mask
        p2 = (1 << (k - 1)) & w_mask
        p3 = (rng.getrandbits(k) | 1 | (1 << (k - 1))) & w_mask
        if k == 1:
            probes = [1]
        elif k == 2:
            probes = [1, 2, 3]
        else:
            probes = [p1, p2, p3]
        vals_seq = [0] + probes
        n_v = len(vals_seq)

        in_vals: dict[str, list[int]] = {nm: [] for nm in all_names}
        for bg in bgs:
            for pv in vals_seq:
                for nm in all_names:
                    in_vals[nm].append(pv if nm == w.name else bg[nm])

        c_outs = sim_words(cand_view, in_vals)[cand_view.out_words[0].name]
        # Compute observed deltas for background 0
        deltas0 = [(c_outs[t] - c_outs[0]) & mod_mask for t in range(1, n_v)]
        if all(d == 0 for d in deltas0):
            continue

        # Check all backgrounds produce identical deltas for each probe value
        bg_consistent = True
        for b_i in range(1, n_bg):
            base_idx = b_i * n_v
            y0 = c_outs[base_idx]
            for t in range(1, n_v):
                if ((c_outs[base_idx + t] - y0) & mod_mask) != deltas0[t - 1]:
                    bg_consistent = False
                    break
            if not bg_consistent:
                break
        if not bg_consistent:
            continue

        # Match (sign, is_signed, shift) against deltas0
        matched = None
        for shift in range(W):
            for sign in (1, -1):
                for is_signed in ((False,) if (k + shift >= W) else (False, True)):
                    if all(
                        _eval_linear_delta(probes[t], k, W, sign, is_signed, shift) == deltas0[t]
                        for t in range(len(probes))
                    ):
                        matched = (sign, is_signed, shift)
                        break
                if matched is not None:
                    break
            if matched is not None:
                break
        if matched is None:
            continue

        # Cross-check on orig_view with the exact same 32 patterns
        o_outs = sim_words(orig_view, in_vals)[out_w.name]
        orig_ok = True
        for b_i in range(n_bg):
            base_idx = b_i * n_v
            y0 = o_outs[base_idx]
            for t in range(1, n_v):
                if ((o_outs[base_idx + t] - y0) & mod_mask) != deltas0[t - 1]:
                    orig_ok = False
                    break
            if not orig_ok:
                break
        if orig_ok:
            detected.append((w.name, matched[0], matched[1], matched[2]))

    return detected


def _build_bias_abstracted_pair(
    nl: Netlist,
    b_word: Word,
    sign: int,
    is_signed: bool,
    shift: int,
    depth: int | None,
) -> tuple[Netlist, Netlist] | None:
    """Build `(H_d(u, b), H_d(u, 0) + Δ(b))` for sound modular-linearity verification.

    Every net in the free cut `u` is strictly `b`-free (`dep_b[v] == False`), so universal
    equivalence `∀ u, b: H_d(u, b) == H_d(u, 0) + Δ(b)` implies `∀ x, b: nl(x, b) == nl(x, 0) + Δ(b)`.
    """
    out_w = nl.out_words[0]
    W = out_w.width
    _, cone_gates = nl.fanin_cone(out_w.bits)
    drv = {g.out: g for g in cone_gates}
    b_bits = set(b_word.bits)
    consts = {b for b in (nl.const0, nl.const1) if b is not None}

    dep_b: dict[int, bool] = {}
    for p in nl.pis:
        dep_b[p] = p in b_bits
    for c in consts:
        dep_b[c] = False
    for g in cone_gates:
        dep_b[g.out] = any(dep_b.get(i, False) for i in g.ins)

    if not any(dep_b.get(b, False) for b in out_w.bits):
        return None

    b_dep_gates = {g.out for g in cone_gates if dep_b.get(g.out, False)}

    if depth is None:
        # Full cone (no abstraction)
        retained_free = {g.out for g in cone_gates if not dep_b.get(g.out, False)}
    else:
        # Collect depth-0 b-free frontier feeding b-dependent gates or outputs
        frontier: set[int] = set()
        for g in cone_gates:
            if g.out in b_dep_gates:
                for inp in g.ins:
                    if not dep_b.get(inp, False) and inp not in consts:
                        frontier.add(inp)
        for ob in out_w.bits:
            if not dep_b.get(ob, False) and ob not in consts:
                frontier.add(ob)

        retained_free: set[int] = set()

        def _absorb_unary(fr: set[int]) -> set[int]:
            # Always keep `not`/`buf` layers on the retained side so `s` and `~s` never separate!
            changed = True
            cur = set(fr)
            while changed:
                changed = False
                nxt: set[int] = set()
                for v in cur:
                    g = drv.get(v)
                    if g is not None and g.kind in ("not", "buf") and not dep_b.get(v, False):
                        retained_free.add(v)
                        inp = g.ins[0]
                        if inp not in consts:
                            nxt.add(inp)
                        changed = True
                    else:
                        nxt.add(v)
                cur = nxt
            return cur

        frontier = _absorb_unary(frontier)
        for _ in range(depth):
            nxt_fr: set[int] = set()
            for v in frontier:
                g = drv.get(v)
                if g is not None and not dep_b.get(v, False):
                    retained_free.add(v)
                    for inp in g.ins:
                        if inp not in consts:
                            nxt_fr.add(inp)
                else:
                    nxt_fr.add(v)
            frontier = _absorb_unary(nxt_fr)

    # DFS from out_w.bits walking ONLY through `keep_gates = b_dep_gates | retained_free`
    keep_gates = b_dep_gates | retained_free
    sub_gates: list[Gate] = []
    free_leaves_set: set[int] = set()
    state: dict[int, int] = {}

    for root in out_w.bits:
        if root in consts or root in b_bits:
            continue
        if root not in keep_gates:
            free_leaves_set.add(root)
            continue
        if state.get(root) == 2:
            continue
        stk = [root]
        while stk:
            u = stk[-1]
            st = state.get(u, 0)
            if st == 2:
                stk.pop()
                continue
            if st == 0:
                state[u] = 1
                for inp in drv[u].ins:
                    if inp in consts or inp in b_bits:
                        continue
                    if inp not in keep_gates:
                        free_leaves_set.add(inp)
                    elif state.get(inp, 0) == 0:
                        stk.append(inp)
            else:
                stk.pop()
                state[u] = 2
                sub_gates.append(drv[u])

    # Sanity check: every free leaf must be strictly b-free
    if any(dep_b.get(v, False) for v in free_leaves_set):
        return None

    free_leaves = sorted(free_leaves_set)
    in_words_lhs: list[Word] = []
    if free_leaves:
        in_words_lhs.append(Word("__bias_u", free_leaves, True))
    in_words_lhs.append(Word(b_word.name, list(b_word.bits), True))
    lhs = Netlist(
        name="bias_lhs",
        n_nets=nl.n_nets,
        net_names=dict(nl.net_names),
        gates=sub_gates,
        pis=[b for w in in_words_lhs for b in w.bits],
        pos=list(out_w.bits),
        in_words=in_words_lhs,
        out_words=[Word(out_w.name, list(out_w.bits), False)],
        const0=nl.const0,
        const1=nl.const1,
    )

    # Build RHS: H_d(u, 0) + Δ(b) (mod 2^W) in pure Netlist gates
    rhs = Netlist(
        name="bias_rhs",
        n_nets=nl.n_nets,
        net_names=dict(nl.net_names),
        const0=nl.const0,
        const1=nl.const1,
    )
    c0 = rhs.get_const(0)
    c1 = rhs.get_const(1)
    zero_map: dict[int, int] = {b: c0 for b in b_word.bits}
    for v in free_leaves:
        zero_map[v] = v
    if nl.const0 is not None:
        zero_map[nl.const0] = c0
    if nl.const1 is not None:
        zero_map[nl.const1] = c1

    for g in sub_gates:
        mapped_ins = tuple(zero_map[i] for i in g.ins)
        nid = rhs.new_net()
        rhs.add_gate(g.kind, nid, mapped_ins)
        zero_map[g.out] = nid

    z_bits = [zero_map[ob] for ob in out_w.bits]

    # Allocate fresh PI bits for b_word on rhs
    b_rhs_bits = [rhs.new_net() for _ in b_word.bits]
    k_w = len(b_rhs_bits)
    d_bits: list[int] = []
    for i in range(W):
        if i < shift:
            db = c0
        else:
            j = i - shift
            if j < k_w:
                db = b_rhs_bits[j]
            elif is_signed and k_w > 0:
                db = b_rhs_bits[k_w - 1]
            else:
                db = c0
        if sign == -1:
            if db == c0:
                db = c1
            elif db == c1:
                db = c0
            else:
                nb = rhs.new_net()
                rhs.add_gate("not", nb, (db,))
                db = nb
        d_bits.append(db)

    # Ripple-carry adder: y = z + d (+ 1 if sign == -1) mod 2^W
    carry = c1 if sign == -1 else c0
    y_bits: list[int] = []
    for i in range(W):
        a_b = z_bits[i]
        d_b = d_bits[i]
        if carry == c0:
            if d_b == c0:
                y_bits.append(a_b)
                carry = c0
            else:
                s_b = rhs.new_net()
                rhs.add_gate("xor", s_b, (a_b, d_b))
                y_bits.append(s_b)
                if i + 1 < W:
                    c_next = rhs.new_net()
                    rhs.add_gate("and", c_next, (a_b, d_b))
                    carry = c_next
        else:
            axd = rhs.new_net()
            rhs.add_gate("xor", axd, (a_b, d_b))
            s_b = rhs.new_net()
            rhs.add_gate("xor", s_b, (axd, carry))
            y_bits.append(s_b)
            if i + 1 < W:
                g1 = rhs.new_net()
                rhs.add_gate("and", g1, (a_b, d_b))
                g2 = rhs.new_net()
                rhs.add_gate("and", g2, (axd, carry))
                c_next = rhs.new_net()
                rhs.add_gate("or", c_next, (g1, g2))
                carry = c_next

    in_words_rhs: list[Word] = []
    if free_leaves:
        in_words_rhs.append(Word("__bias_u", list(free_leaves), True))
    in_words_rhs.append(Word(b_word.name, b_rhs_bits, True))
    rhs.in_words = in_words_rhs
    rhs.pis = [b for w in in_words_rhs for b in w.bits]
    rhs.out_words = [Word(out_w.name, y_bits, False)]
    rhs.pos = list(y_bits)
    _, rhs.gates = rhs.fanin_cone(y_bits)
    return lhs, rhs


def _prove_side_modular_additive(
    nl: Netlist,
    b_word: Word,
    sign: int,
    is_signed: bool,
    shift: int,
    timeout: float,
    workdir: Path,
) -> int | str | None:
    """Formally prove `∀ x, b: nl(x, b) ≡ nl(x, 0) + Δ(b) (mod 2^W)` via progressive frontier cuts."""
    started = time.monotonic()
    deadline = started + timeout
    depths: tuple[int | None, ...] = (0, 1, 2, 3, None)

    for d_idx, depth in enumerate(depths):
        rem = deadline - time.monotonic()
        if rem <= 0.25:
            break
        pair = _build_bias_abstracted_pair(nl, b_word, sign, is_signed, shift, depth)
        if pair is None:
            continue
        lhs, rhs = pair
        # Fast 0.5ms simulation filter: skip depths with spurious frontier correlation immediately!
        sim = multi_density_sim_refute(lhs, rhs, n_random=64, max_cexs=1)
        if sim["status"] == "cex":
            if depth is None:
                return None  # Genuine non-additivity
            continue

        oa = workdir / f"bias_lhs_d{d_idx}.aig"
        ca = workdir / f"bias_rhs_d{d_idx}.aig"
        try:
            sca.write_named_aig(lhs, lhs.in_words, lhs.out_words, oa)
            sca.write_named_aig(rhs, rhs.in_words, rhs.out_words, ca)
        except (OSError, ValueError):
            continue

        rem_after = deadline - time.monotonic()
        rem_slots = max(1, len(depths) - d_idx)
        d_to = min(rem_after, max(1.8, rem_after / rem_slots * 1.5), 6.0 if depth is not None else 4.0)
        st = _abc_equiv_fast(oa, ca, d_to, try_variants=True)
        oa.unlink(missing_ok=True)
        ca.unlink(missing_ok=True)
        if st == "equiv":
            return "full" if depth is None else depth
        if st == "cex" and depth is None:
            return None
    return None


def prove_additive_bias_separation(
    orig_view: Netlist,
    cand_view: Netlist,
    used_in: list[Word],
    timeout: float,
    *,
    workdir: Path | None = None,
    omp_threads: int | None = None,
    linear_hints: list[str] | None = None,
) -> dict | None:
    """Attempt sound additive modular bias separation + reduced-core proof on a single-output cut."""
    started = time.monotonic()
    deadline = started + timeout
    if len(orig_view.out_words) != 1 or len(cand_view.out_words) != 1 or len(used_in) < 2:
        return None
    used_bits = sum(w.width for w in used_in)
    if used_bits <= 24 and not linear_hints:
        return None

    detected = _detect_additive_biases(orig_view, cand_view, used_in, linear_hints=linear_hints)
    if not detected:
        return None

    # Check if peeling detected biases meaningfully reduces dimensionality
    width_by_name = {w.name: w.width for w in used_in}
    peelable_bits = sum(width_by_name.get(nm, 0) for nm, _, _, _ in detected)
    rem_bits_est = used_bits - peelable_bits
    if not linear_hints and rem_bits_est > 32 and peelable_bits < 8:
        return None

    cur_o = _restrict_active_view(orig_view)
    cur_c = _restrict_active_view(cand_view)
    peeled: list[str] = []

    with tempfile.TemporaryDirectory(prefix="netx-bias-", dir=str(workdir) if workdir else None) as td:
        bdir = Path(td)
        for b_name, sign, is_signed, shift in detected:
            rem = deadline - time.monotonic()
            if rem <= 1.5:
                break
            ow = next((w for w in cur_o.in_words if w.name == b_name), None)
            cw = next((w for w in cur_c.in_words if w.name == b_name), None)
            if ow is None or cw is None:
                continue
            # Do not peel the very last remaining input word if removing it leaves 0 PIs
            cur_bits = sum(w.width for w in cur_o.in_words)
            if cur_bits <= ow.width:
                continue

            # Prove candidate linearity first (usually <0.05s on clean RTL)
            c_dir = bdir / f"c_{len(peeled)}"
            c_dir.mkdir(exist_ok=True)
            c_ok = _prove_side_modular_additive(
                cur_c, cw, sign, is_signed, shift, min(rem * 0.25, 4.0), c_dir
            )
            if c_ok is None:
                continue

            rem_o = deadline - time.monotonic()
            if rem_o <= 1.0:
                break
            o_dir = bdir / f"o_{len(peeled)}"
            o_dir.mkdir(exist_ok=True)
            o_ok = _prove_side_modular_additive(
                cur_o, ow, sign, is_signed, shift, min(rem_o * 0.50, 12.0), o_dir
            )
            if o_ok is None:
                continue

            # BOTH sides formally certified modularly additive in `b_name`: soundly fold `b_name := 0`!
            cur_o = _fold_word_to_zero(cur_o, b_name)
            cur_c = _fold_word_to_zero(cur_c, b_name)
            peeled.append(b_name)

        if not peeled:
            return None

        # Align input word lists of reduced core `cur_o` and `cur_c`
        o_in_map = {w.name: w for w in cur_o.in_words}
        c_in_map = {w.name: w for w in cur_c.in_words}
        common_names = sorted(set(o_in_map) | set(c_in_map))
        orig_in_map = {w.name: w for w in orig_view.in_words}
        cand_in_map = {w.name: w for w in cand_view.in_words}
        o_core_ins = [o_in_map.get(nm) or Word(nm, list(orig_in_map[nm].bits), True) for nm in common_names]
        c_core_ins = [c_in_map.get(nm) or Word(nm, list(cand_in_map[nm].bits), True) for nm in common_names]
        cur_o = Netlist(
            cur_o.name, cur_o.n_nets, dict(cur_o.net_names), cur_o.gates,
            [b for w in o_core_ins for b in w.bits], list(cur_o.pos),
            o_core_ins, cur_o.out_words, cur_o.const0, cur_o.const1,
        )
        cur_c = Netlist(
            cur_c.name, cur_c.n_nets, dict(cur_c.net_names), cur_c.gates,
            [b for w in c_core_ins for b in w.bits], list(cur_c.pos),
            c_core_ins, cur_c.out_words, cur_c.const0, cur_c.const1,
        )

        core_bits = sum(w.width for w in o_core_ins)
        rem_core = deadline - time.monotonic()
        if rem_core <= 0.3:
            return None

        def _confirm_lifted_cex(sub_cex: dict[str, int] | None) -> dict[str, int] | None:
            if not isinstance(sub_cex, dict):
                return None
            full = {w.name: int(sub_cex.get(w.name, 0)) for w in orig_view.in_words}
            for pnm in peeled:
                full[pnm] = 0
            in_v = {nm: [val] for nm, val in full.items()}
            ov = sim_words(orig_view, in_v)[orig_view.out_words[0].name][0]
            cv = sim_words(cand_view, in_v)[cand_view.out_words[0].name][0]
            return full if ov != cv else None

        core_res = None
        if core_bits == 0:
            # Constant core: check single evaluation
            ov = sim_words(cur_o, {})[cur_o.out_words[0].name][0]
            cv = sim_words(cur_c, {})[cur_c.out_words[0].name][0]
            if ov == cv:
                core_res = {"status": "proved", "method": "const-core"}
            else:
                lifted = _confirm_lifted_cex({})
                if lifted is not None:
                    core_res = {"status": "refuted", "method": "const-core", "counterexample": lifted}
        elif core_bits <= 20:
            core_res = eps_prove_pair(cur_o, cur_c, min(rem_core, 5.0), max_bits=20)
        elif core_bits <= 32:
            from .omp_eps import omp_eps_prove_pair

            core_res = omp_eps_prove_pair(
                cur_o, cur_c, rem_core, max_bits=32, threads=omp_threads, workdir=bdir
            )

        if (core_res is None or core_res.get("status") == "unknown") and (deadline - time.monotonic()) > 0.5:
            oa = bdir / "core_orig.aig"
            ca = bdir / "core_cand.aig"
            try:
                sca.write_named_aig(cur_o, cur_o.in_words, cur_o.out_words, oa)
                sca.write_named_aig(cur_c, cur_c.in_words, cur_c.out_words, ca)
                core_res = adaptive_cec_prove(
                    cur_o, cur_c, oa, ca, max(0.2, deadline - time.monotonic()),
                    deadline_monotonic=deadline,
                )
            except (OSError, ValueError):
                pass

        if core_res is None:
            return None
        if core_res.get("status") == "proved" and time.monotonic() < deadline:
            peeled_tag = ",".join(nm[6:] if nm.startswith("__cut_") else nm for nm in peeled)
            return {
                "status": "proved",
                "method": f"local-additive-bias-sep({peeled_tag}->{core_res.get('method', 'core')})",
                "peeled_biases": peeled,
                "core_bits": core_bits,
                "seconds": time.monotonic() - started,
            }
        if core_res.get("status") == "refuted":
            lifted = _confirm_lifted_cex(core_res.get("counterexample"))
            if lifted is not None:
                return {
                    "status": "refuted",
                    "method": f"local-additive-bias-sep({core_res.get('method', 'core')})",
                    "counterexample": lifted,
                    "seconds": time.monotonic() - started,
                }
    return None


# ---------------------------------------------------------------------------
# Tactic 2: Functional Cut Isomorphism Transfer
# ---------------------------------------------------------------------------

def _word_role_fingerprints(view: Netlist) -> tuple[tuple[int, ...], dict[str, tuple[int, str]]]:
    """Compute permutation-invariant semantic role fingerprints for every active input word."""
    active = _restrict_active_view(view)
    out_widths = tuple(w.width for w in active.out_words)
    names = [w.name for w in active.in_words]
    widths = {w.name: w.width for w in active.in_words}
    fps: dict[str, tuple[int, str]] = {}

    for target in active.in_words:
        k = target.width
        mask = (1 << k) - 1
        probes = [
            0,
            1 & mask,
            2 & mask,
            (1 << (k - 1)) & mask,
            mask,
            0x5555555555555555 & mask,
            0x3333333333333333 & mask,
            0x123456789ABCDEF1 & mask,
        ]
        # 2 backgrounds: all-0 and all-1s (16 patterns total = 1 single 64-bit lane!)
        in_vals: dict[str, list[int]] = {nm: [] for nm in names}
        for bg_ones in (False, True):
            for pv in probes:
                for nm in names:
                    if nm == target.name:
                        in_vals[nm].append(pv)
                    else:
                        in_vals[nm].append(((1 << widths[nm]) - 1) if bg_ones else 0)
        outs = sim_words(active, in_vals)
        h = hashlib.sha256()
        for ow in active.out_words:
            h.update(repr(outs[ow.name]).encode())
        fps[target.name] = (k, h.hexdigest()[:16])
    return out_widths, fps


def _find_port_bijection(
    src_o: Netlist,
    src_c: Netlist,
    dst_o: Netlist,
    dst_c: Netlist,
) -> dict[str, str] | None:
    """Find bijection `dst_word_name -> src_word_name` verified on 32 random vectors on BOTH sides."""
    so = _restrict_active_view(src_o)
    sc = _restrict_active_view(src_c)
    do = _restrict_active_view(dst_o)
    dc = _restrict_active_view(dst_c)

    if len(sc.in_words) != len(dc.in_words) or not sc.in_words:
        return None
    if tuple(w.width for w in sc.out_words) != tuple(w.width for w in dc.out_words):
        return None
    if sorted(w.width for w in sc.in_words) != sorted(w.width for w in dc.in_words):
        return None

    s_out_w, s_fps = _word_role_fingerprints(sc)
    d_out_w, d_fps = _word_role_fingerprints(dc)
    if s_out_w != d_out_w:
        return None

    # Group by (width, role_hash)
    s_groups: dict[tuple[int, str], list[str]] = {}
    d_groups: dict[tuple[int, str], list[str]] = {}
    for nm, fp in s_fps.items():
        s_groups.setdefault(fp, []).append(nm)
    for nm, fp in d_fps.items():
        d_groups.setdefault(fp, []).append(nm)
    if set(s_groups.keys()) != set(d_groups.keys()):
        return None
    if any(len(s_groups[k]) != len(d_groups[k]) for k in s_groups):
        return None

    # Build candidate bijections (exact if all groups size 1; bounded permutations for commutative ties)
    keys_sorted = sorted(s_groups.keys())
    group_choices: list[list[list[tuple[str, str]]]] = []
    total_combos = 1
    for k in keys_sorted:
        ds = sorted(d_groups[k])
        ss = sorted(s_groups[k])
        if len(ds) == 1:
            group_choices.append([[(ds[0], ss[0])]])
        elif len(ds) <= 3:
            perms = [list(zip(ds, p)) for p in itertools.permutations(ss)]
            group_choices.append(perms)
            total_combos *= len(perms)
        else:
            # Keep deterministic order for large symmetric fan-in groups
            group_choices.append([list(zip(ds, ss))])
        if total_combos > 12:
            return None

    rng = random.Random(314159)
    n_test = 32
    d_widths = {w.name: w.width for w in dc.in_words}
    d_in_vals = {nm: [rng.getrandbits(w) for _ in range(n_test)] for nm, w in d_widths.items()}
    dc_outs = sim_words(dc, d_in_vals)
    do_in_vals = {w.name: d_in_vals.get(w.name, [0] * n_test) for w in do.in_words}
    do_outs = sim_words(do, do_in_vals)

    for combo in itertools.product(*group_choices):
        mapping = {d_nm: s_nm for grp in combo for d_nm, s_nm in grp}
        s_in_vals = {s_nm: d_in_vals[d_nm] for d_nm, s_nm in mapping.items()}
        sc_outs = sim_words(sc, s_in_vals)
        if any(sc_outs[sw.name] != dc_outs[dw.name] for sw, dw in zip(sc.out_words, dc.out_words)):
            continue
        so_in_vals = {w.name: s_in_vals.get(w.name, [0] * n_test) for w in so.in_words}
        so_outs = sim_words(so, so_in_vals)
        if all(so_outs[sw.name] == do_outs[dw.name] for sw, dw in zip(so.out_words, do.out_words)):
            return mapping
    return None


def prove_cut_isomorphism(
    src_o: Netlist,
    src_c: Netlist,
    dst_o: Netlist,
    dst_c: Netlist,
    timeout: float,
    workdir: Path,
) -> bool:
    """Formally prove `(dst_c ≡ src_c ∘ π) ∧ (dst_o ≡ src_o ∘ π)` under a port bijection `π`."""
    if timeout <= 0.4:
        return False
    started = time.monotonic()
    deadline = started + timeout

    mapping = _find_port_bijection(src_o, src_c, dst_o, dst_c)
    if mapping is None:
        return False

    so = _restrict_active_view(src_o)
    sc = _restrict_active_view(src_c)
    do = _restrict_active_view(dst_o)
    dc = _restrict_active_view(dst_c)

    # Align input word orders on both src and dst (including any inactive words in one side)
    d_order = list(dc.in_words)
    sc_in_map = {w.name: w for w in sc.in_words}
    so_in_map = {w.name: w for w in so.in_words}
    do_in_map = {w.name: w for w in do.in_words}
    if any(mapping[dw.name] not in sc_in_map for dw in d_order):
        return False
    # Check active orig words are subsets of mapped cand words
    if any(w.name not in do_in_map for w in d_order):
        # Pad inactive orig words with fresh dummy bits so PI layouts match exactly
        pass

    def _align_inputs(nl: Netlist, target_names: list[tuple[str, int]]) -> Netlist:
        by_name = {w.name: w for w in nl.in_words}
        n_nets = nl.n_nets
        in_ws: list[Word] = []
        for idx_w, (nm, w_len) in enumerate(target_names):
            canon_nm = f"__iso_in_{idx_w}"
            if nm in by_name and by_name[nm].width == w_len:
                in_ws.append(Word(canon_nm, list(by_name[nm].bits), True))
            else:
                dummy = list(range(n_nets, n_nets + w_len))
                n_nets += w_len
                in_ws.append(Word(canon_nm, dummy, True))
        out_ws = [Word(f"__iso_out_{idx_o}", list(ow.bits), False) for idx_o, ow in enumerate(nl.out_words)]
        return Netlist(
            nl.name, n_nets, dict(nl.net_names), nl.gates,
            [b for w in in_ws for b in w.bits], list(nl.pos),
            in_ws, out_ws, nl.const0, nl.const1,
        )

    dst_layout = [(w.name, w.width) for w in d_order]
    src_layout = [(mapping[w.name], w.width) for w in d_order]
    # Also ensure every active input of `do` and `so` is included in the layout!
    d_set = {nm for nm, _ in dst_layout}
    s_set = {nm for nm, _ in src_layout}
    if any(w.name not in d_set for w in do.in_words) or any(w.name not in s_set for w in so.in_words):
        return False

    dc_al = _align_inputs(dc, dst_layout)
    sc_al = _align_inputs(sc, src_layout)
    do_al = _align_inputs(do, dst_layout)
    so_al = _align_inputs(so, src_layout)

    with tempfile.TemporaryDirectory(prefix="netx-iso-", dir=str(workdir)) as td:
        idir = Path(td)
        dc_a = idir / "dc.aig"
        sc_a = idir / "sc.aig"
        do_a = idir / "do.aig"
        so_a = idir / "so.aig"
        try:
            sca.write_named_aig(dc_al, dc_al.in_words, dc_al.out_words, dc_a)
            sca.write_named_aig(sc_al, sc_al.in_words, sc_al.out_words, sc_a)
            sca.write_named_aig(do_al, do_al.in_words, do_al.out_words, do_a)
            sca.write_named_aig(so_al, so_al.in_words, so_al.out_words, so_a)
        except (OSError, ValueError):
            return False

        # 1. Prove candidate isomorphism: dst_cand ≡ src_cand ∘ π (usually <0.05s)
        rem1 = deadline - time.monotonic()
        if _abc_equiv_fast(dc_a, sc_a, min(rem1 * 0.40, 2.0), try_variants=True) != "equiv":
            return False
        # 2. Prove original isomorphism: dst_orig ≡ src_orig ∘ π (usually <0.1s)
        rem2 = deadline - time.monotonic()
        if _abc_equiv_fast(do_a, so_a, min(rem2, 3.0), try_variants=True) != "equiv":
            return False
    return True
