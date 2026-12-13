"""Minimal orthogonal combinational proof-strategy algebra (`netx.proof_strategy.v1`).

Three composable, untrusted tactics — every obligation is independently certified:
  1. `cuts`:   Compositional internal equivalence cut DAG with free-cut abstraction,
               optional auto-location of original nets via multi-density simulation,
               unified multi-engine component solving (EPS / &dc2-SCA / Adaptive CEC),
               and Brugger et al. (Nov 2026) Assume-and-Continue Dependency Graph +
               counterfactual Proof Quality Q_P ranking on cut timeouts.
  2. `split`:  Exhaustive PI-word / slice cofactor partition or SAT-certified exhaustive
               Boolean predicate partition, with canonical cofactor reuse.
  3. `bridge`: Transitive intermediate RTL chain (Orig ≡ Bridge ≡ Cand), using unified
               solver + optional Bitwuzla word-level SMT on compact RTL-to-RTL equivalence.

Soundness invariant: NO untrusted hint, unproved `ASME` cut, incomplete split, or
free-cut mismatch ever promotes to `proved` (or falsely refutes the whole artifact).
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import math
import re
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from netx.circuit.netlist import Gate, Netlist, Word
from netx.contracts.strategy import (
    MAX_BRIDGE_STEPS as _MAX_BRIDGE_STEPS,
    STRATEGY_SCHEMA,
    validate_predicate_expr,
    validate_strategy,
)
from . import arith, sca
from .bridge import (
    bitwuzla_rtl_equiv as _bitwuzla_rtl_equiv,
    bridge_leg_count,
    decode_reverse_delta_chain,
    encode_reverse_delta_chain,
    execute_bridge_chain as _execute_bridge_chain,
    execute_single_bridge as _execute_single_bridge,
)
from .cache import VerifyStore, canonical_cone_digest, canonical_outputs_digest
from .cec import ABC, _abc_cec, _parse_cex
from .cofactor import _fold_circuit
from .cut_utils import (
    SignedUF as _SignedUF,
    build_invariant_obligation_views,
    build_multi_cut_view as _build_multi_cut_view,
    dedup_not_buf as _dedup_not_buf,
    filter_support_bounded as _filter_support_bounded,
    gate_view_by_predicate,
    has_multi_word_candidates,
    merge_cut_groups as _merge_cut_groups,
    strip_not_buf as _strip_not_buf,
)
from .elaborate import (
    STAGE1_TERMINAL_STAGES,
    _yosys_mod_to_netlist,
    elaborate_cut_aiger,
    elaborate_named_gates,
    elaborate_word_frontier_gates,
    elaborate_word_json as _elaborate_word_json,
    run_cancellable_cmd,
    sim_netlist,
)
from .kernel import (
    adaptive_cec_prove,
    eps_prove_pair,
    generate_multi_density_patterns,
    multi_density_sim_refute,
)
from .word_frontier import auto_word_frontier_cec


def _add_inverted_tap(nl: Netlist, bit: int, tap_map: dict[int, int] | None = None) -> int:
    out = nl.new_net()
    nl.add_gate("not", out, (bit,))
    if tap_map is not None:
        tap_map[out] = bit
    return out


def _resolve_original_nets(
    orig: Netlist, refs: list[str], tap_map: dict[int, int] | None = None
) -> list[int]:
    """Resolve net names (supporting optional `~` prefix for complemented polarity) on `orig`."""
    name_to_id = {name: nid for nid, name in orig.net_names.items()}
    # Also map `word[i]` and scalar `word` names for PIs/POs
    for w in orig.in_words + orig.out_words:
        if w.width == 1:
            name_to_id.setdefault(w.name, w.bits[0])
        for i, b in enumerate(w.bits):
            name_to_id.setdefault(f"{w.name}[{i}]", b)
    resolved = []
    for raw in refs:
        inv = raw.startswith("~")
        nm = raw[1:].strip() if inv else raw.strip()
        if nm in ("1'b0", "0"):
            nid = orig.get_const(0)
        elif nm in ("1'b1", "1"):
            nid = orig.get_const(1)
        elif nm in name_to_id:
            nid = name_to_id[nm]
        elif nm.startswith("netx_n") and nm[6:].isdigit() and int(nm[6:]) < orig.n_nets:
            nid = int(nm[6:])
        else:
            raise ValueError(f"unknown original net reference: {raw!r}")
        resolved.append(_add_inverted_tap(orig, nid, tap_map) if inv else nid)
    return resolved


def _build_free_cut_view(
    nl: Netlist,
    target_words: list[Word],
    active_cuts: list[tuple[str, list[int]]],
    *,
    tap_map: dict[int, int] | None = None,
    exact_consts: dict[int, int] | None = None,
    exact_aliases: dict[int, tuple[int, bool]] | None = None,
    clone: bool = True,
) -> Netlist:
    """Build a sound combinational subgraph where `active_cuts` bits become fresh independent PIs.

    Every gate driving a cut bit is disconnected in this local view so downstream
    equivalence holds for ALL 2^k values of the cut buses (universal free-cut abstraction).
    When a cut bit `tap` is an inverted tap of an internal net `raw` (`tap = not(raw)`),
    we cut `raw` from its upstream fanin and drive `raw = not(tap)` where `tap` is the free PI!
    Any net in `exact_consts` (formally proved constant 0/1 from an earlier proved cut)
    is similarly disconnected from its upstream cone and driven directly by `const0`/`const1`.
    Any net in `exact_aliases` (formally proved equal to a PI literal `(pi_net, invert)` from an
    earlier proved cut) is similarly disconnected from its upstream cone and driven directly by
    `buf(pi_net)` or `not(pi_net)` so downstream logic reading the PI directly never sees a
    spurious free-cut/PI split.
    """
    from netx.circuit.netlist import Gate
    tap_map = tap_map or {}
    # Map each cut bit: if `b` is an inverted tap of `raw`, cutting at `raw` and adding `raw = not(b)`
    # disconnects `raw`'s original upstream cone and connects all downstream readers of `raw` to `~b`!
    raw_to_inv_pi: dict[int, int] = {}
    cut_stop_set: set[int] = set()
    for _nm, bits in active_cuts:
        for b in bits:
            cut_stop_set.add(b)
            if b in tap_map:
                raw = tap_map[b]
                cut_stop_set.add(raw)
                raw_to_inv_pi[raw] = b

    pi_set = set(nl.pis)
    active_exact_consts: dict[int, int] = {}
    if exact_consts:
        for raw_b, cval in exact_consts.items():
            if raw_b not in cut_stop_set and raw_b not in pi_set:
                active_exact_consts[raw_b] = int(cval) & 1
                cut_stop_set.add(raw_b)

    active_exact_aliases: dict[int, tuple[int, bool]] = {}
    if exact_aliases:
        for raw_b, (src_pi, inv) in exact_aliases.items():
            if raw_b not in cut_stop_set and raw_b not in pi_set and src_pi in pi_set:
                active_exact_aliases[raw_b] = (src_pi, bool(inv))
                cut_stop_set.add(raw_b)

    # Direct post-order topological DFS from target_words stopping at cut bits (or their raw inverted nets
    # or formally proved exact constants / PI aliases). O(|local cone|) instead of O(|whole netlist|)!
    drv = nl.driver_map()
    local_gates: list = []
    # Emit `raw = not(free_pi)`, `raw = buf(const)`, `raw = buf/not(pi)` first so all downstream readers see them cleanly!
    inv_needed: set[int] = set()
    const_needed: set[int] = set()
    alias_needed: set[int] = set()
    state: dict[int, int] = {}  # 0 unvisited, 1 active, 2 done
    for root in (b for w in target_words for b in w.bits):
        if root in raw_to_inv_pi:
            inv_needed.add(root)
            continue
        if root in active_exact_consts:
            const_needed.add(root)
            continue
        if root in active_exact_aliases:
            alias_needed.add(root)
            continue
        if root in cut_stop_set or root in (nl.const0, nl.const1) or root not in drv or state.get(root) == 2:
            continue
        stack = [root]
        while stack:
            b = stack[-1]
            st = state.get(b, 0)
            if st == 2 or b in cut_stop_set or b in (nl.const0, nl.const1) or b not in drv:
                if b in raw_to_inv_pi:
                    inv_needed.add(b)
                elif b in active_exact_consts:
                    const_needed.add(b)
                elif b in active_exact_aliases:
                    alias_needed.add(b)
                stack.pop()
                if st == 1:
                    state[b] = 2
                    local_gates.append(drv[b])
                continue
            if st == 0:
                state[b] = 1
                for inp in drv[b].ins:
                    if inp in raw_to_inv_pi:
                        inv_needed.add(inp)
                    elif inp in active_exact_consts:
                        const_needed.add(inp)
                    elif inp in active_exact_aliases:
                        alias_needed.add(inp)
                    elif state.get(inp, 0) == 0 and inp not in cut_stop_set and inp in drv:
                        stack.append(inp)
            else:
                stack.pop()
                state[b] = 2
                local_gates.append(drv[b])

    n_nets = nl.n_nets
    c0 = nl.const0
    c1 = nl.const1
    prefix_gates: list = []
    if inv_needed:
        prefix_gates.extend(Gate("not", raw, (raw_to_inv_pi[raw],)) for raw in sorted(inv_needed))
    if const_needed:
        if any(active_exact_consts[b] == 0 for b in const_needed) and c0 is None:
            c0 = n_nets
            n_nets += 1
        if any(active_exact_consts[b] == 1 for b in const_needed) and c1 is None:
            c1 = n_nets
            n_nets += 1
        prefix_gates.extend(
            Gate("buf", raw, (c1 if active_exact_consts[raw] else c0,))
            for raw in sorted(const_needed)
        )
    if alias_needed:
        prefix_gates.extend(
            Gate("not" if active_exact_aliases[raw][1] else "buf", raw, (active_exact_aliases[raw][0],))
            for raw in sorted(alias_needed)
        )
    if prefix_gates:
        local_gates = prefix_gates + local_gates

    in_words = [Word(w.name, list(w.bits), True) for w in nl.in_words]
    for nm, bits in active_cuts:
        # Ensure no aliasing with existing PIs or other cuts
        in_words.append(Word(f"__cut_{nm}", list(bits), True))
    pis = [b for w in in_words for b in w.bits]
    if len(set(pis)) != len(pis):
        raise ValueError("cut bits alias primary inputs or another active cut")
    pos = [b for w in target_words for b in w.bits]
    return Netlist(
        name="cut_view",
        n_nets=n_nets,
        net_names=dict(nl.net_names),
        gates=local_gates,
        pis=pis,
        pos=pos,
        in_words=in_words,
        out_words=[Word(w.name, list(w.bits), False) for w in target_words],
        const0=c0,
        const1=c1,
    )


def _build_stitched_residual_view(
    orig_work: Netlist,
    c_res: Netlist,
    active_orig_cuts: list[tuple[str, list[int]]],
) -> Netlist:
    """Stitch `c_res` onto `orig_work`'s proved internal cut nets (congruence substitution).

    Caller precondition: EVERY active cut bus in `active_orig_cuts` has been formally
    proved equal to the corresponding `__cut_<nm>` bus of `cand_nl` on all primary inputs
    (no unproved cuts or unproved Assume-Guarantee invariants). Under that precondition,
    feeding `orig_work`'s proved internal cut nets into `c_res` yields a circuit
    `stitched(PI) = c_res(PI, h_orig(PI))` identically equal to `cand(PI)` while sharing
    `orig_work`'s entire upstream AIG cone (closing proofs even when synthesis shared or
    bypassed internal carries around the cut boundary, or when free-cut abstraction hits
    unreachable states).
    """
    stitched = Netlist(
        name="stitched_residual",
        n_nets=orig_work.n_nets,
        net_names=dict(orig_work.net_names),
        gates=list(orig_work.gates),
        pis=list(orig_work.pis),
        pos=[],
        in_words=[Word(w.name, list(w.bits), True) for w in orig_work.in_words],
        out_words=[],
        const0=orig_work.const0,
        const1=orig_work.const1,
    )
    o_in_map = {w.name: w.bits for w in orig_work.in_words}
    o_cut_map = {f"__cut_{nm}": bits for nm, bits in active_orig_cuts}
    net_map: dict[int, int] = {}
    if c_res.const0 is not None:
        net_map[c_res.const0] = stitched.get_const(0)
    if c_res.const1 is not None:
        net_map[c_res.const1] = stitched.get_const(1)
    for w in c_res.in_words:
        if w.name in o_cut_map:
            target_bits = o_cut_map[w.name]
        elif w.name in o_in_map:
            target_bits = o_in_map[w.name]
        else:
            raise ValueError(f"stitched residual unknown input word: {w.name!r}")
        if len(target_bits) != len(w.bits):
            raise ValueError(f"stitched residual width mismatch on {w.name!r}")
        for cb, ob in zip(w.bits, target_bits):
            net_map[cb] = ob
    for g in c_res.topo_gates():
        mapped_ins = tuple(net_map[i] for i in g.ins)
        out = stitched.new_net()
        stitched.add_gate(g.kind, out, mapped_ins)
        net_map[g.out] = out
    c_out_map = {w.name: w for w in c_res.out_words}
    out_words: list[Word] = []
    pos: list[int] = []
    for ow in orig_work.out_words:
        cw = c_out_map.get(ow.name)
        if cw is None or len(cw.bits) != len(ow.bits):
            raise ValueError(f"stitched residual output mismatch on {ow.name!r}")
        mapped_bits = [net_map[b] for b in cw.bits]
        out_words.append(Word(ow.name, mapped_bits, False))
        pos.extend(mapped_bits)
    stitched.out_words = out_words
    stitched.pos = pos
    return stitched


def _nets_with_pi_support(nl: Netlist) -> set[int]:
    """Compute the exact set of nets reachable from any primary input across all gates in `nl`."""
    drv = nl.driver_map()
    supported: set[int] = set(nl.pis)
    state: dict[int, int] = {}  # 1 active, 2 done
    for g_root in nl.gates:
        root = g_root.out
        if state.get(root) == 2:
            continue
        stack = [root]
        while stack:
            net = stack[-1]
            st = state.get(net, 0)
            if st == 2 or net not in drv:
                stack.pop()
                continue
            if st == 0:
                state[net] = 1
                for inp in drv[net].ins:
                    if state.get(inp, 0) == 0 and inp in drv:
                        stack.append(inp)
            else:
                stack.pop()
                state[net] = 2
                if any(inp in supported for inp in drv[net].ins):
                    supported.add(net)
    return supported


def _po_distances(nl: Netlist) -> dict[int, int]:
    """Backwards BFS distance from POs (prefers cut hits closest to outputs)."""
    from collections import deque
    drv = nl.driver_map()
    dist: dict[int, int] = {}
    q: deque[int] = deque()
    for p in nl.pos:
        if p not in dist:
            dist[p] = 0
            q.append(p)
    while q:
        u = q.popleft()
        g = drv.get(u)
        if g is not None:
            nd = dist[u] + 1
            for inp in g.ins:
                if inp not in dist:
                    dist[inp] = nd
                    q.append(inp)
    return dist


def _auto_locate_original_bits(
    orig: Netlist,
    cand_nl: Netlist,
    cand_bits: list[int],
    v_orig: dict[int, np.ndarray],
    v_cand: dict[int, np.ndarray],
    orig_sig: dict[bytes, list[tuple[int, bool]]],
    tail_mask: np.uint64,
    tap_map: dict[int, int] | None = None,
    *,
    allow_partial: bool = True,
    excluded: set[tuple[int, int, bool]] | None = None,
    po_dist: dict[int, int] | None = None,
    orig_drv: dict[int, Gate] | None = None,
    orig_level: dict[int, int] | None = None,
    orig_fanout: dict[int, int] | None = None,
) -> tuple[list[int], list[int], list[tuple[int, int, bool]]] | None:
    """Untrusted multi-density simulation lookup finding matching bits (with polarity) in `orig`.

    Deduplicates `not`/`buf` chains and prefers upstream high-fanout canonical drivers
    so downstream copies do not bypass free/Assume-Guarantee cuts.
    """
    orig_pi_set = set(orig.pis)
    excluded = excluded or set()
    po_dist = po_dist or {}
    if orig_drv is None:
        orig_drv = orig.driver_map()
    if orig_level is None:
        orig_level = {p: 0 for p in orig.pis}
        for c in (orig.const0, orig.const1):
            if c is not None:
                orig_level[c] = 0
        for g in orig.gates:
            orig_level[g.out] = 1 + max((orig_level.get(i, 0) for i in g.ins), default=0)
    if orig_fanout is None:
        orig_fanout = {}
        for g in orig.gates:
            for inp in g.ins:
                orig_fanout[inp] = orig_fanout.get(inp, 0) + 1
    cand_drv = cand_nl.driver_map()
    cand_cut_sup = cand_nl.support_pis(cand_bits)
    cand_cut_pi_words = {w.name for w in cand_nl.in_words if set(w.bits) & cand_cut_sup}
    orig_allowed_pis = {b for w in orig.in_words if w.name in cand_cut_pi_words for b in w.bits}
    o_matched: list[int] = []
    c_matched: list[int] = []
    chosen_triples: list[tuple[int, int, bool]] = []
    non_pi_hits = 0
    for cb in cand_bits:
        # Structural constant in candidate (const0/const1 or buf/not chain of const):
        # map directly to `orig.get_const(val)` instead of matching an arbitrary downstream
        # redundant gate in `orig` whose fanin could leak unrelated PIs or break free-cut identities.
        cb_base, cb_inv = _strip_not_buf(cb, cand_drv)
        if cb_base == cand_nl.const0 or cb_base == cand_nl.const1:
            cval = (1 if cb_base == cand_nl.const1 else 0) ^ (1 if cb_inv else 0)
            cn = orig.get_const(cval)
            o_matched.append(cn)
            c_matched.append(cb)
            chosen_triples.append((cb, cn, False))
            continue
        if cb not in v_cand:
            if not allow_partial:
                return None
            continue
        a = v_cand[cb].copy()
        a[-1] &= tail_mask
        is_sim_zero = not np.any(a)
        neg_a = v_cand[cb] ^ np.uint64(0xFFFFFFFFFFFFFFFF)
        neg_a[-1] &= tail_mask
        is_sim_one = not np.any(neg_a)
        raw_hits = orig_sig.get(a.tobytes()) or []
        hits = _dedup_not_buf(raw_hits, orig_drv) if raw_hits else []
        if is_sim_zero or is_sim_one:
            # For a simulated-constant cut bit, reject any `orig` node whose PI support leaks
            # into PI words outside the candidate cut's own support (e.g. a downstream cross-cone
            # redundant gate); fall back cleanly to `orig.get_const(val)`.
            if hits:
                hits = [
                    h for h in hits
                    if orig_level.get(h[0], 10**9) == 0
                    or (orig.support_pis([h[0]]) <= orig_allowed_pis)
                ]
            if not hits:
                cn = orig.get_const(1 if is_sim_one else 0)
                o_matched.append(cn)
                c_matched.append(cb)
                chosen_triples.append((cb, cn, False))
                continue
        if len(hits) > 1:
            hits = sorted(
                hits,
                key=lambda h: (
                    0 if orig_level.get(h[0], 10**9) == 0 else 1,
                    -orig_fanout.get(h[0], 0),
                    orig_level.get(h[0], 10**9),
                    po_dist.get(h[0], 10**9),
                    h[0],
                ),
            )
        picked = None
        for onid, inv in hits:
            if (cb, onid, inv) not in excluded:
                picked = (onid, inv)
                break
        if picked is None:
            if not allow_partial:
                return None
            continue
        onid, inv = picked
        if onid not in orig_pi_set:
            non_pi_hits += 1
        o_matched.append(_add_inverted_tap(orig, onid, tap_map) if inv else onid)
        c_matched.append(cb)
        chosen_triples.append((cb, onid, inv))
    if not o_matched or non_pi_hits == 0:
        return None
    if len(o_matched) < len(cand_bits) and (not allow_partial or len(o_matched) * 2 < len(cand_bits)):
        return None
    return o_matched, c_matched, chosen_triples


def _prove_cand_cut_polynomial(
    word_mod: dict | None,
    cand_signal: str,
    width: int,
    spec_expr: str,
    signed_inputs: list[str] | None,
    upstream_cut_signals: dict[str, str],
) -> bool:
    """Algebraically prove candidate behavioral signal == spec_expr via PolynomialRTL in ~0.05s.

    Slices `word_mod` strictly to the fanin cone of `cand_signal` (stopping at any
    `upstream_cut_signals` which become free input ports), verifies total two-state
    polynomial cell closure via `PolynomialRTL`, and checks exact modular polynomial
    equality modulo 2^width. Returns False on any unsupported cell or mismatch (never
    false-positive!).
    """
    if word_mod is None:
        return False
    from . import polynomial_rtl
    from netx.expr.parse import parse_expr

    netnames = word_mod.get("netnames", {})
    ports = word_mod.get("ports", {})
    cells = word_mod.get("cells", {})
    sig_info = netnames.get(cand_signal) or ports.get(cand_signal)
    if sig_info is None:
        return False
    target_bits = list(sig_info.get("bits", []))
    if len(target_bits) != width:
        return False

    # Map upstream cuts and primary inputs to input ports of the sliced word sub-module
    sub_ports: dict[str, dict] = {}
    stop_bits: set[int] = set()
    widths: dict[str, int] = {}
    for pname, pinfo in ports.items():
        if pinfo.get("direction") == "input":
            pbits = list(pinfo["bits"])
            sub_ports[pname] = {"direction": "input", "bits": pbits}
            widths[pname] = len(pbits)
            stop_bits.update(b for b in pbits if isinstance(b, int))
    for cut_name, sig_nm in upstream_cut_signals.items():
        uinfo = netnames.get(sig_nm) or ports.get(sig_nm)
        if uinfo is None:
            return False
        ubits = list(uinfo["bits"])
        if any(not isinstance(b, int) or b in stop_bits for b in ubits):
            return False
        sub_ports[cut_name] = {"direction": "input", "bits": ubits}
        widths[cut_name] = len(ubits)
        stop_bits.update(ubits)

    # Backwards cone slice over word cells from target_bits stopping at stop_bits
    drv: dict[int, tuple[str, dict]] = {}
    for cname, cell in cells.items():
        for b in cell.get("connections", {}).get("Y", []):
            if isinstance(b, int):
                drv[b] = (cname, cell)

    sub_cells: dict[str, dict] = {}
    seen_bits: set[int] = set()
    stack = [b for b in target_bits if isinstance(b, int) and b not in stop_bits]
    while stack:
        b = stack.pop()
        if b in seen_bits or b in stop_bits:
            continue
        seen_bits.add(b)
        entry = drv.get(b)
        if entry is None:
            return False  # undriven non-input bit
        cname, cell = entry
        if cname in sub_cells:
            continue
        sub_cells[cname] = cell
        for pname, pdir in cell.get("port_directions", {}).items():
            if pdir == "input":
                for ib in cell.get("connections", {}).get(pname, []):
                    if isinstance(ib, int) and ib not in stop_bits and ib not in seen_bits:
                        stack.append(ib)

    sub_mod = {"ports": sub_ports, "cells": sub_cells, "netnames": {cand_signal: {"bits": target_bits}}}
    import sys
    old_limit = sys.getrecursionlimit()
    try:
        if len(sub_cells) + 256 > old_limit:
            sys.setrecursionlimit(min(50000, len(sub_cells) * 4 + 1000))
        mod_val = 1 << width
        normal = polynomial_rtl.PolynomialRTL(sub_mod, widths, cap=200_000)
        try:
            actual = {k: v % mod_val for k, v in normal.wire(target_bits, width).items() if v % mod_val}
        except Exception:
            # Exact carry-free right-shifted slice of a polynomial cell (e.g. `(in0 * in0)[255:2]`):
            # if `pre_poly = 2^k * Q + R` mod `2^(W+k)` with `R(x) = sum(r_m * m(x))` satisfying
            # `sum(r_m) < 2^k` (every `r_m >= 0`), then `0 <= R(x) < 2^k` universally and
            # `((pre_poly mod 2^(W+k)) >> k) == Q mod 2^W` identically for all inputs.
            driver = normal.drivers.get(target_bits[0]) if target_bits else None
            if driver is None or not 0 < driver[1] <= 64 or width + driver[1] > 512:
                return False
            shift = driver[1]
            pre_poly = normal.word_before_shift(target_bits, shift)
            if pre_poly is None:
                return False
            pre_mod = 1 << (width + shift)
            low_mask = (1 << shift) - 1
            rem_sum = 0
            actual = {}
            for mono, coeff in pre_poly.items():
                c_mod = coeff % pre_mod
                rem_sum += c_mod & low_mask
                if rem_sum >= (1 << shift):
                    return False
                q = (c_mod >> shift) % mod_val
                if q:
                    actual[mono] = q
        m_pop = re.fullmatch(r"\s*popcount\s*\(\s*([A-Za-z_][\w$]*)\s*\)\s*", spec_expr)
        if m_pop:
            wname = m_pop.group(1)
            if wname not in widths:
                return False
            expected = {frozenset({(wname, i)}): 1 for i in range(widths[wname])}
        else:
            expr = parse_expr(spec_expr, widths)
            s_set = set(signed_inputs or [])
            raw_exp = polynomial_rtl.specification(expr, widths, width, s_set, cap=200_000)
            expected = {k: v % mod_val for k, v in raw_exp.items() if v % mod_val}
        return actual == expected
    except Exception:
        return False
    finally:
        if sys.getrecursionlimit() != old_limit:
            sys.setrecursionlimit(old_limit)


def _extract_cand_cut_poly(
    word_mod: dict | None,
    cand_signal: str,
    width: int,
    upstream_cut_signals: dict[str, str],
) -> tuple[str, object] | None:
    """Extract exact `("poly", dict)` or `("shifted", (pre_poly, shift))` for `cand_signal` from `word_mod`."""
    if word_mod is None:
        return None
    from . import polynomial_rtl

    netnames = word_mod.get("netnames", {})
    ports = word_mod.get("ports", {})
    cells = word_mod.get("cells", {})
    sig_info = netnames.get(cand_signal) or ports.get(cand_signal)
    if sig_info is None:
        return None
    target_bits = list(sig_info.get("bits", []))
    if len(target_bits) != width:
        return None

    sub_ports: dict[str, dict] = {}
    stop_bits: set[int] = set()
    widths: dict[str, int] = {}
    for pname, pinfo in ports.items():
        if pinfo.get("direction") == "input":
            pbits = list(pinfo["bits"])
            sub_ports[pname] = {"direction": "input", "bits": pbits}
            widths[pname] = len(pbits)
            stop_bits.update(b for b in pbits if isinstance(b, int))
    for cut_name, sig_nm in upstream_cut_signals.items():
        uinfo = netnames.get(sig_nm) or ports.get(sig_nm)
        if uinfo is None:
            return None
        ubits = list(uinfo["bits"])
        if any(not isinstance(b, int) or b in stop_bits for b in ubits):
            return None
        sub_ports[cut_name] = {"direction": "input", "bits": ubits}
        widths[cut_name] = len(ubits)
        stop_bits.update(ubits)

    drv: dict[int, tuple[str, dict]] = {}
    for cname, cell in cells.items():
        for b in cell.get("connections", {}).get("Y", []):
            if isinstance(b, int):
                drv[b] = (cname, cell)

    sub_cells: dict[str, dict] = {}
    seen_bits: set[int] = set()
    stack = [b for b in target_bits if isinstance(b, int) and b not in stop_bits]
    while stack:
        b = stack.pop()
        if b in seen_bits or b in stop_bits:
            continue
        seen_bits.add(b)
        entry = drv.get(b)
        if entry is None:
            return None
        cname, cell = entry
        if cname in sub_cells:
            continue
        sub_cells[cname] = cell
        for pname, pdir in cell.get("port_directions", {}).items():
            if pdir == "input":
                for ib in cell.get("connections", {}).get(pname, []):
                    if isinstance(ib, int) and ib not in stop_bits and ib not in seen_bits:
                        stack.append(ib)

    sub_mod = {"ports": sub_ports, "cells": sub_cells, "netnames": {cand_signal: {"bits": target_bits}}}
    import sys
    old_limit = sys.getrecursionlimit()
    try:
        if len(sub_cells) + 256 > old_limit:
            sys.setrecursionlimit(min(50000, len(sub_cells) * 4 + 1000))
        normal = polynomial_rtl.PolynomialRTL(sub_mod, widths, cap=200_000)
        try:
            mod_val = 1 << width
            poly = {k: v % mod_val for k, v in normal.wire(target_bits, width).items() if v % mod_val}
            return ("poly", (poly, widths))
        except Exception:
            sh = normal.shifted_wire(target_bits)
            if sh is not None:
                return ("shifted", (sh[0], sh[1], widths))
            return None
    except Exception:
        return None
    finally:
        if sys.getrecursionlimit() != old_limit:
            sys.setrecursionlimit(old_limit)


def _prove_local_obligation(
    orig_view: Netlist,
    cand_view: Netlist,
    timeout: float,
    *,
    spec_expr: str | None = None,
    signed_inputs: list[str] | None = None,
    linear_inputs: list[str] | None = None,
    cut_split: dict | None = None,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    workdir: Path | None = None,
    cand_word_mod: dict | None = None,
    cand_signal: str | None = None,
    upstream_cut_signals: dict[str, str] | None = None,
    omp_threads: int | None = None,
    cand_named_wires: dict[str, dict] | None = None,
) -> dict:
    """Prove one local cut or residual obligation using the Unified Minimal Kernel."""
    started = time.monotonic()
    deadline = started + timeout

    def left() -> float:
        return deadline - time.monotonic()

    # 1. Name-aligned incremental cone-hash certificate cache check
    c_out_map = {w.name: w for w in cand_view.out_words}
    if set(c_out_map) != {w.name for w in orig_view.out_words}:
        return {"status": "unknown", "method": "local-obligation", "reason": "output word mismatch", "seconds": time.monotonic() - started}
    aligned_o_outs = list(orig_view.out_words)
    aligned_c_outs = [c_out_map[w.name] for w in aligned_o_outs]
    if any(ow.width != cw.width for ow, cw in zip(aligned_o_outs, aligned_c_outs)):
        return {"status": "unknown", "method": "local-obligation", "reason": "output width mismatch", "seconds": time.monotonic() - started}
    all_o_bits = [b for w in aligned_o_outs for b in w.bits]
    all_c_bits = [b for w in aligned_c_outs for b in w.bits]
    o_sha = canonical_outputs_digest(orig_view, aligned_o_outs)
    c_sha = canonical_outputs_digest(cand_view, aligned_c_outs)
    ckey = store.cert_key(o_sha, c_sha, legal, scope="cut") if (store is not None and store._db_path is not None) else None
    if ckey is not None:
        hit = store.get_proved_cert(ckey)
        if hit is not None:
            return {"status": "proved", "method": f"cut-cache({hit['method']})", "cached": True, "seconds": time.monotonic() - started}

    # 2. L0 Fast Multi-Density Simulation
    sim = multi_density_sim_refute(orig_view, cand_view, legal=legal, n_random=128, max_cexs=2)
    if sim["status"] == "cex":
        return {
            "status": "refuted",
            "method": "local-simulation",
            "counterexample": sim["cexs"][0]["inputs"],
            "failing_outputs": sim["cexs"][0]["failing_outputs"],
            "seconds": time.monotonic() - started,
        }

    # 3. L1 Complete-Domain EPS when support PIs <= 24 (NativeCircuit) or 25..28 (OpenMP SIMD)
    sup_o = orig_view.support_pis(all_o_bits)
    sup_c = cand_view.support_pis(all_c_bits)
    used_names = (
        {w.name for w in orig_view.in_words if set(w.bits) & sup_o}
        | {w.name for w in cand_view.in_words if set(w.bits) & sup_c}
    )
    used_in = [w for w in orig_view.in_words if w.name in used_names]
    used_bits = sum(w.width for w in used_in)

    def _build_used_sub_pair() -> tuple[Netlist, Netlist]:
        c_in_map = {w.name: w for w in cand_view.in_words}
        c_used = [c_in_map[w.name] for w in used_in]
        sub_o = Netlist(
            orig_view.name, orig_view.n_nets, dict(orig_view.net_names),
            orig_view.fanin_cone(all_o_bits)[1], [b for w in used_in for b in w.bits],
            all_o_bits, used_in, aligned_o_outs, orig_view.const0, orig_view.const1,
        )
        sub_c = Netlist(
            cand_view.name, cand_view.n_nets, dict(cand_view.net_names),
            cand_view.fanin_cone(all_c_bits)[1], [b for w in c_used for b in w.bits],
            all_c_bits, c_used, aligned_c_outs, cand_view.const0, cand_view.const1,
        )
        return sub_o, sub_c

    eps_bit_cap = 20
    omp_diag: str | None = None
    if used_bits <= eps_bit_cap and not legal and left() > 0.3:
        sub_o, sub_c = _build_used_sub_pair()
        eps_cap_s = min(left(), 5.0)
        eps = eps_prove_pair(sub_o, sub_c, eps_cap_s, max_bits=eps_bit_cap)
        if eps["status"] == "proved" and left() > 0:
            if ckey is not None:
                store.put_proved_cert(ckey, "local-eps")
            return {"status": "proved", "method": "local-eps", "seconds": time.monotonic() - started}
        if eps["status"] == "refuted":
            return {"status": "refuted", "method": "local-eps", "counterexample": eps["counterexample"], "seconds": time.monotonic() - started}
    elif eps_bit_cap < used_bits <= 28 and not legal and left() >= 1.0:
        from .omp_eps import omp_eps_prove_pair

        sub_o, sub_c = _build_used_sub_pair()
        omp_res = omp_eps_prove_pair(
            sub_o, sub_c, min(left() * 0.65, 12.0), max_bits=28, threads=omp_threads, workdir=workdir
        )
        if omp_res["status"] == "proved" and left() > 0:
            meth = f"local-{omp_res['method']}"
            if ckey is not None:
                store.put_proved_cert(ckey, meth)
            return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}
        if omp_res["status"] == "refuted":
            return {
                "status": "refuted",
                "method": f"local-{omp_res['method']}",
                "counterexample": omp_res["counterexample"],
                "seconds": time.monotonic() - started,
            }
        if omp_res.get("reason"):
            omp_diag = str(omp_res["reason"])
        # If the C++17 multi-threaded prover toolchain is unavailable, fall back to
        # in-process single-thread EPS for 21..24-bit cones before giving up on L1.
        if used_bits <= 24 and omp_diag and "toolchain unavailable" in omp_diag.lower() and left() > 0.5:
            eps_fb = eps_prove_pair(sub_o, sub_c, min(left() * 0.5, 5.0), max_bits=24)
            if eps_fb["status"] == "proved" and left() > 0:
                if ckey is not None:
                    store.put_proved_cert(ckey, "local-eps")
                return {"status": "proved", "method": "local-eps", "seconds": time.monotonic() - started}
            if eps_fb["status"] == "refuted":
                return {"status": "refuted", "method": "local-eps", "counterexample": eps_fb["counterexample"], "seconds": time.monotonic() - started}

    # 3b. Optional cut-scoped exhaustive control split (`cut.split`)
    if cut_split is not None and left() > 0.8:
        in_names_v = {w.name for w in orig_view.in_words}
        mapped_ctrls: list[str] = []
        for ctrl in cut_split.get("controls", []):
            m_c = re.match(r"^\s*([A-Za-z_][\w$]*)(.*)$", ctrl)
            if m_c and m_c.group(1) not in in_names_v and f"__cut_{m_c.group(1)}" in in_names_v:
                mapped_ctrls.append(f"__cut_{m_c.group(1)}{m_c.group(2)}")
            else:
                mapped_ctrls.append(ctrl)
        local_sp = dict(cut_split, controls=mapped_ctrls)
        sp_res = _execute_split(
            orig_view, cand_view, local_sp, left(), legal=legal, store=store
        )
        if sp_res["status"] == "proved" and left() > 0:
            meth = f"local-{sp_res.get('method', 'exhaustive-control-split')}"
            if ckey is not None:
                store.put_proved_cert(ckey, meth)
            return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}
        if sp_res["status"] == "refuted":
            return {
                "status": "refuted",
                "method": f"local-{sp_res.get('method', 'exhaustive-control-split')}",
                "counterexample": sp_res.get("counterexample"),
                "seconds": time.monotonic() - started,
            }

    # 4. L2 Optional Spec-Guided Normalized SCA (Arisca + &dc2 bridge) when single output word!
    if spec_expr is not None and len(orig_view.out_words) == 1 and left() > 0.8:
        from netx.expr.parse import parse_expr
        from netx.expr.ast import variables as expr_variables
        try:
            widths = {w.name: w.width for w in orig_view.in_words}
            alias_map = {}
            for w in orig_view.in_words:
                if w.name.startswith("__cut_"):
                    alias_map[w.name[6:]] = w.name
            spec_clean = spec_expr
            for short, full in sorted(alias_map.items(), key=lambda kv: -len(kv[0])):
                spec_clean = re.sub(rf"\b{re.escape(short)}\b", full, spec_clean)
            expr = parse_expr(spec_clean, widths)
            s_set = {alias_map.get(n, n) for n in (signed_inputs or [])}
            # Restrict orig_view to ONLY the referenced input words if its cone uses only them
            ref_names = expr_variables(expr)
            o_sup = orig_view.support_pis(orig_view.out_words[0].bits)
            o_used_words = [w for w in orig_view.in_words if w.name in ref_names or (set(w.bits) & o_sup)]
            o_sub = Netlist(orig_view.name, orig_view.n_nets, orig_view.net_names, orig_view.gates,
                            [b for w in o_used_words for b in w.bits], orig_view.pos,
                            o_used_words, orig_view.out_words, orig_view.const0, orig_view.const1)
            cand_poly_ok = bool(
                cand_word_mod is not None and cand_signal
                and _prove_cand_cut_polynomial(
                    cand_word_mod, cand_signal, orig_view.out_words[0].width,
                    spec_expr, signed_inputs, upstream_cut_signals or {},
                )
            )
            t_side = left() * (0.95 if cand_poly_ok else 0.48)
            o_sca_key = (
                store.sca_cert_key(
                    canonical_outputs_digest(o_sub, [o_sub.out_words[0]]),
                    repr(expr),
                    o_sub.out_words[0].width,
                    {w.name: w.width for w in o_sub.in_words},
                    s_set,
                )
                if (store is not None and store._db_path is not None)
                else None
            )
            o_sca_hit = store.get_proved_cert(o_sca_key) if o_sca_key is not None else None
            if o_sca_hit is not None:
                m_o = f"sca-cache({o_sca_hit['method']})"
            else:
                m_o = sca.prove(o_sub, o_sub.out_words[0], expr, s_set, t_side, str(workdir) if workdir else None)
                if m_o is not None and o_sca_key is not None:
                    store.put_proved_cert(o_sca_key, m_o)
            if m_o is not None and left() > 0.1:
                if cand_poly_ok:
                    m_c = "PolynomialRTL"
                else:
                    c_sup = cand_view.support_pis(cand_view.out_words[0].bits)
                    c_used_words = [w for w in cand_view.in_words if w.name in ref_names or (set(w.bits) & c_sup)]
                    c_sub = Netlist(
                        cand_view.name, cand_view.n_nets, dict(cand_view.net_names), cand_view.gates,
                        [b for w in c_used_words for b in w.bits], cand_view.pos,
                        c_used_words, cand_view.out_words, cand_view.const0, cand_view.const1,
                    )
                    c_sca_key = (
                        store.sca_cert_key(
                            canonical_outputs_digest(c_sub, [c_sub.out_words[0]]),
                            repr(expr),
                            c_sub.out_words[0].width,
                            {w.name: w.width for w in c_sub.in_words},
                            s_set,
                        )
                        if (store is not None and store._db_path is not None)
                        else None
                    )
                    c_sca_hit = store.get_proved_cert(c_sca_key) if c_sca_key is not None else None
                    if c_sca_hit is not None:
                        m_c = f"sca-cache({c_sca_hit['method']})"
                    else:
                        m_c = sca.prove(c_sub, c_sub.out_words[0], expr, s_set, left(), str(workdir) if workdir else None)
                        if m_c is not None and c_sca_key is not None:
                            store.put_proved_cert(c_sca_key, m_c)
                if m_c is not None and left() > 0:
                    method = f"local-sca({m_o}/{m_c})"
                    if ckey is not None:
                        store.put_proved_cert(ckey, method)
                    return {"status": "proved", "method": method, "seconds": time.monotonic() - started}
        except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError):
            pass

    # Support explicit `popcount(word)` spec cleanly (linear bit sum in Arisca + PolynomialRTL!)
    if spec_expr is not None and len(orig_view.out_words) == 1 and left() > 0.8:
        m_pop = re.fullmatch(r"\s*popcount\s*\(\s*([A-Za-z_][\w$]*)\s*\)\s*", spec_expr)
        if m_pop:
            wname = m_pop.group(1)
            target_w = next((w for w in orig_view.in_words if w.name in (wname, f"__cut_{wname}")), None)
            if target_w is not None:
                arisca_spec = "+".join(f"[1:{i}]" for i in range(target_w.width))
                cand_poly_ok = bool(
                    cand_word_mod is not None and cand_signal
                    and _prove_cand_cut_polynomial(
                        cand_word_mod, cand_signal, orig_view.out_words[0].width,
                        spec_expr, None, upstream_cut_signals or {},
                    )
                )
                with tempfile.TemporaryDirectory(prefix="netx-pop-sca-", dir=str(workdir) if workdir else None) as td:
                    root = Path(td)
                    ok_both = True
                    methods = []
                    sides = (("orig", orig_view),) if cand_poly_ok else (("orig", orig_view), ("cand", cand_view))
                    for side_nm, side_nl in sides:
                        sw = next((w for w in side_nl.in_words if w.name == target_w.name), None)
                        if sw is None:
                            ok_both = False
                            break
                        sdir = root / side_nm
                        sdir.mkdir()
                        aag = sdir / "pop.aag"
                        sca.write_aag(side_nl, [sw], side_nl.out_words[0], 0, aag)
                        div = 2 if (not cand_poly_ok and side_nm == "orig") else 1
                        r_sca = arith.prove_aig(aag, arisca_spec, False, sdir, max(0.2, left() / div), "arisca")
                        if r_sca["status"] != "equiv":
                            ok_both = False
                            break
                        methods.append(r_sca["backend"])
                    if ok_both and cand_poly_ok:
                        methods.append("PolynomialRTL")
                    if ok_both and left() > 0:
                        method = f"local-linear-sca({'/'.join(methods)})"
                        if ckey is not None:
                            store.put_proved_cert(ckey, method)
                        return {"status": "proved", "method": method, "seconds": time.monotonic() - started}

    # 4b. Spec-free automatic PolynomialRTL + Arisca / shifted-residual proof on arithmetic cuts
    if (
        spec_expr is None
        and not legal
        and cand_word_mod is not None
        and cand_signal
        and len(orig_view.out_words) == 1
        and left() > 1.2
    ):
        extracted = _extract_cand_cut_poly(
            cand_word_mod, cand_signal, orig_view.out_words[0].width, upstream_cut_signals or {}
        )
        if extracted is not None:
            kind_p, payload_p = extracted
            # Map upstream cut names (`foo` -> `__cut_foo`) and confirm exact port width alignment
            view_in_by_name = {w.name: w for w in orig_view.in_words}
            name_remap: dict[str, str] = {}
            up_names = set(upstream_cut_signals or {})
            remap_ok = True
            ex_widths = payload_p[-1]
            for nm, w_ex in ex_widths.items():
                if nm in up_names:
                    cname_v = f"__cut_{nm}"
                    if cname_v in view_in_by_name:
                        if view_in_by_name[cname_v].width != w_ex:
                            remap_ok = False
                            break
                        name_remap[nm] = cname_v
                elif nm in view_in_by_name:
                    if view_in_by_name[nm].width != w_ex:
                        remap_ok = False
                        break
                    name_remap[nm] = nm

            def _remap_poly(p_dict: dict) -> dict | None:
                out_p: dict = {}
                for mon, coeff in p_dict.items():
                    if mon is None:
                        out_p[None] = coeff
                    else:
                        new_mon = []
                        for vn, vb in mon:
                            if vn not in name_remap:
                                return None
                            new_mon.append((name_remap[vn], vb))
                        out_p[frozenset(new_mon)] = coeff
                return out_p

            if remap_ok:
                po_w = orig_view.out_words[0]
                if kind_p == "shifted":
                    pre_raw, shift_k, _ = payload_p
                    pre_poly = _remap_poly(pre_raw)
                    if pre_poly is not None and left() > 0.8:
                        from . import shifted as shifted_mod

                        sh_to = min(left() * 0.25, 6.0)
                        try:
                            cert = shifted_mod.prove_residual_poly(
                                orig_view, po_w, pre_poly, shift_k, time.monotonic() + sh_to
                            )
                        except Exception:
                            cert = None
                        if cert is not None and left() > 0:
                            meth = f"local-auto-shifted-poly(shift={shift_k},support={cert['support_bits']})"
                            if ckey is not None:
                                store.put_proved_cert(ckey, meth)
                            return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}
                elif kind_p == "poly":
                    poly_raw, _ = payload_p
                    poly_m = _remap_poly(poly_raw)
                    if poly_m is not None and left() > 0.8:
                        from .kernel import _poly_to_arisca_spec, re_match_nxn

                        o_sup_p = orig_view.support_pis(po_w.bits)
                        poly_words_p = {vn for mon in poly_m if mon is not None for (vn, _vb) in mon}
                        o_used_p = [w for w in orig_view.in_words if (set(w.bits) & o_sup_p) or w.name in poly_words_p]
                        spec_s, in_order_s, is_signed_s = _poly_to_arisca_spec(poly_m, o_used_p, po_w.width)
                        if spec_s is not None:
                            with tempfile.TemporaryDirectory(prefix="netx-cut-autosca-", dir=str(workdir) if workdir else None) as s_td:
                                s_dir = Path(s_td)
                                aag_s = s_dir / "cut.aag"
                                _, cone_s = orig_view.fanin_cone(po_w.bits)
                                sub_s = Netlist(
                                    orig_view.name, orig_view.n_nets, dict(orig_view.net_names), cone_s,
                                    [b for iw in in_order_s for b in iw.bits], list(po_w.bits),
                                    list(in_order_s), [po_w], orig_view.const0, orig_view.const1,
                                )
                                sca.write_aag(sub_s, in_order_s, po_w, 0, aag_s)
                                sca_to = min(left() * 0.45, 10.0)
                                bk_s = "auto" if re_match_nxn(spec_s) else "arisca"
                                r_sca_s = arith.prove_aig(aag_s, spec_s, is_signed_s, s_dir, sca_to, bk_s)
                                if r_sca_s["status"] == "equiv" and left() > 0:
                                    meth = f"local-auto-poly-sca({r_sca_s['backend']}/PolynomialRTL)"
                                    if ckey is not None:
                                        store.put_proved_cert(ckey, meth)
                                    return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}

    # 4c. Sound Additive Modular Bias Separation (`f(x, b) ≡ f(x, 0) + Δ(b) mod 2^W`)
    if (
        not legal
        and len(orig_view.out_words) == 1
        and (used_bits > 24 or bool(linear_inputs))
        and len(used_in) >= 2
        and left() > 1.5
    ):
        from .cut_tactics import prove_additive_bias_separation

        bias_budget = min(left() * 0.72, 35.0) if not linear_inputs else min(left() * 0.85, 45.0)
        bias_res = prove_additive_bias_separation(
            orig_view,
            cand_view,
            used_in,
            bias_budget,
            workdir=workdir,
            omp_threads=omp_threads,
            linear_hints=linear_inputs,
        )
        if bias_res is not None:
            if bias_res["status"] == "proved" and left() > 0:
                meth = bias_res["method"]
                if ckey is not None:
                    store.put_proved_cert(ckey, meth)
                return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}
            if bias_res["status"] == "refuted":
                return {
                    "status": "refuted",
                    "method": bias_res["method"],
                    "counterexample": bias_res.get("counterexample"),
                    "seconds": time.monotonic() - started,
                }

    # 5. L3 Structural SAT-Sweep + Adaptive CEC + Compositional Word-Frontier CEC
    if left() <= 0.15:
        return {"status": "unknown", "method": "local-deadline", "reason": "deadline", "seconds": time.monotonic() - started}

    # 5a. Fast general bounded-depth structural SAT-sweeping on large (>2k gate) cones
    wf_preferred = (
        not legal
        and cand_named_wires is not None
        and len(cand_named_wires) >= 8
        and len(orig_view.gates) >= 20_000
        and left() >= 12.0
    )
    if not legal and len(orig_view.gates) >= 2_000 and left() >= 4.0:
        from .sat_sweep import sat_sweep_prove

        # On huge multi-stage residual cones with rich named internal buses, run a short
        # SAT-sweep screen first so compositional word-frontier gets priority without 25s delay.
        if wf_preferred:
            sw_cap, sw_frac = 5.0, 0.12
        elif cand_named_wires is not None and len(orig_view.gates) >= 5_000:
            sw_cap, sw_frac = 12.0, 0.22
        else:
            sw_cap, sw_frac = 18.0, 0.35
        sw_to = min(max(left() * sw_frac, min(left() * 0.50, 4.0 if wf_preferred else 6.0)), sw_cap)
        sw_res = sat_sweep_prove(
            orig_view, cand_view, sw_to, legal=legal, deadline_monotonic=min(deadline, time.monotonic() + sw_to)
        )
        if sw_res["status"] == "proved" and left() > 0:
            meth = f"local-{sw_res['method']}"
            if ckey is not None:
                store.put_proved_cert(ckey, meth)
            return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}
        if sw_res["status"] == "refuted":
            return {
                "status": "refuted",
                "method": f"local-{sw_res['method']}",
                "counterexample": sw_res.get("counterexample"),
                "seconds": time.monotonic() - started,
            }

    # 5b-fast. Prioritize compositional word-frontier CEC BEFORE flat monolithic CEC on huge
    # (>=20k gate) multi-stage residual cones with >=8 named buses; fall through to flat CEC on unknown.
    wf_already_tried = False
    if wf_preferred and left() >= 6.0:
        from .word_frontier import prove_word_frontier_pair

        wf_already_tried = True
        wf_to = min(left() * 0.85, 150.0)
        wf_res = prove_word_frontier_pair(
            orig_view, cand_view, cand_named_wires, wf_to,
            legal=legal, store=store, deadline_monotonic=min(deadline, time.monotonic() + wf_to),
        )
        if wf_res["status"] == "proved" and left() > 0:
            meth = f"local-{wf_res['method']}"
            if ckey is not None:
                store.put_proved_cert(ckey, meth)
            return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}

    with tempfile.TemporaryDirectory(prefix="netx-local-cec-", dir=str(workdir) if workdir else None) as td:
        root = Path(td)
        oa: Path | None = None
        ca: Path | None = None
        if not legal:
            oa, ca = root / "orig.aig", root / "cand.aig"
            try:
                c_in_map = {w.name: w for w in cand_view.in_words}
                aligned_c_ins = [c_in_map[w.name] for w in orig_view.in_words if w.name in c_in_map]
                sca.write_named_aig(orig_view, orig_view.in_words, aligned_o_outs, oa)
                sca.write_named_aig(cand_view, aligned_c_ins, aligned_c_outs, ca)
            except (OSError, ValueError) as exc:
                return {"status": "unknown", "method": "local-aig-export", "reason": str(exc)[:300], "seconds": time.monotonic() - started}

        use_local_wf = (
            not wf_already_tried
            and not legal
            and cand_named_wires is not None
            and len(orig_view.gates) >= 2_000
            and left() >= 8.0
        )
        cec_reserve_omp = (not legal) and (29 <= used_bits <= 32) and (left() >= 12.0)
        if use_local_wf:
            cec_to = max(0.5, min(left() * 0.22, 15.0))
        elif cec_reserve_omp:
            cec_to = max(0.1, left() * 0.45)
        else:
            cec_to = max(0.1, left())
        res = adaptive_cec_prove(
            orig_view, cand_view, oa, ca, cec_to,
            legal=legal, store=store, deadline_monotonic=min(deadline, time.monotonic() + cec_to),
        )
        if res["status"] == "proved" and left() > 0:
            if ckey is not None:
                store.put_proved_cert(ckey, res["method"])
            return {"status": "proved", "method": f"local-{res['method']}", "seconds": time.monotonic() - started}
        if res["status"] == "refuted":
            return {
                "status": "refuted",
                "method": f"local-{res['method']}",
                "counterexample": res.get("counterexample"),
                "seconds": time.monotonic() - started,
            }
        # 5b. Automatic zero-hint word-frontier compositional CEC on large multi-stage residual cones
        if use_local_wf and left() >= 4.0:
            from .word_frontier import prove_word_frontier_pair

            wf_to = min(left() * 0.80, 120.0)
            wf_res = prove_word_frontier_pair(
                orig_view, cand_view, cand_named_wires, wf_to,
                legal=legal, store=store, deadline_monotonic=min(deadline, time.monotonic() + wf_to),
            )
            if wf_res["status"] == "proved" and left() > 0:
                meth = f"local-{wf_res['method']}"
                if ckey is not None:
                    store.put_proved_cert(ckey, meth)
                return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}
            if left() >= 2.0:
                res_tail = adaptive_cec_prove(
                    orig_view, cand_view, oa, ca, left(),
                    legal=legal, store=store, deadline_monotonic=deadline,
                )
                if res_tail["status"] == "proved" and left() > 0:
                    if ckey is not None:
                        store.put_proved_cert(ckey, res_tail["method"])
                    return {"status": "proved", "method": f"local-{res_tail['method']}", "seconds": time.monotonic() - started}
                if res_tail["status"] == "refuted":
                    return {
                        "status": "refuted",
                        "method": f"local-{res_tail['method']}",
                        "counterexample": res_tail.get("counterexample"),
                        "seconds": time.monotonic() - started,
                    }
        # Fallback to multi-threaded OpenMP SIMD exhaustive miter for 25..32 active PI cones
        if not legal and 25 <= used_bits <= 32 and left() >= 3.0:
            from .omp_eps import omp_eps_prove_pair

            sub_o, sub_c = _build_used_sub_pair()
            omp_res = omp_eps_prove_pair(
                sub_o, sub_c, left(), max_bits=32, threads=omp_threads, workdir=workdir
            )
            if omp_res["status"] == "proved" and left() > 0:
                meth = f"local-{omp_res['method']}"
                if ckey is not None:
                    store.put_proved_cert(ckey, meth)
                return {"status": "proved", "method": meth, "seconds": time.monotonic() - started}
            if omp_res["status"] == "refuted":
                return {
                    "status": "refuted",
                    "method": f"local-{omp_res['method']}",
                    "counterexample": omp_res["counterexample"],
                    "seconds": time.monotonic() - started,
                }
            if omp_res.get("reason"):
                omp_diag = str(omp_res["reason"])
        reason_out = f"local obligation undecided ({omp_diag})" if omp_diag else "local obligation undecided"
        out_unk = {"status": "unknown", "method": f"local-{res['method']}", "reason": reason_out, "seconds": time.monotonic() - started}
        if omp_diag:
            out_unk["omp_reason"] = omp_diag
        return out_unk


def _brugger_dependency_graph(
    cut_rows: list[dict],
    residual_outputs: list[dict],
    cut_deps: dict[str, set[str]],
    po_deps: dict[str, set[str]],
) -> dict:
    """Compute Brugger et al. (Nov 2026) Proof Dependency Graph, Q_P, Audit Q3, and counterfactual ranking."""
    asme = {r["name"] for r in cut_rows if r["status"] != "proved"}
    just = {r["name"] for r in cut_rows if r["status"] == "proved"}

    # Transitive upstream cuts reaching each PO
    def upstream(start_cuts: set[str]) -> set[str]:
        seen = set(start_cuts)
        stk = list(start_cuts)
        while stk:
            u = stk.pop()
            for p in cut_deps.get(u, ()):
                if p not in seen:
                    seen.add(p); stk.append(p)
        return seen

    po_upstream = {r["po"]: upstream(po_deps.get(r["po"], set())) for r in residual_outputs}

    def proof_quality(assumed_set: set[str]) -> float:
        if not residual_outputs:
            return 0.0
        total = 0.0
        for r in residual_outputs:
            if r["status"] != "proved":
                continue
            deps = po_upstream[r["po"]]
            if not deps:
                total += 1.0
            else:
                tainted = deps & assumed_set
                total += (len(deps) - len(tainted)) / len(deps)
        return total / len(residual_outputs)

    base_qp = proof_quality(asme)
    # Audit Q3: cuts that reach NO public output
    used_cuts = set().union(*po_upstream.values()) if po_upstream else set()
    unused_cuts = sorted((asme | just) - used_cuts)

    # Counterfactual Q_P gain per timed-out ASME cut (Brugger'26 Sec 5.1)
    priority = []
    for c in sorted(asme):
        gain = proof_quality(asme - {c}) - base_qp
        impact_pos = sorted(po for po, ups in po_upstream.items() if c in ups)
        priority.append({
            "cut": c,
            "counterfactual_qp_gain": round(gain, 4),
            "tainted_outputs": len(impact_pos),
            "sample_tainted_outputs": impact_pos[:6],
        })
    priority.sort(key=lambda r: (-r["counterfactual_qp_gain"], -r["tainted_outputs"], r["cut"]))
    return {
        "schema": "netx.brugger-dependency-graph.v1",
        "proof_quality_qp": round(base_qp, 4),
        "proved_cuts_just": sorted(just),
        "unproved_cuts_asme": sorted(asme),
        "unused_cuts_q3": unused_cuts,
        "priority_queue": priority,
    }


def _lift_split_cex(
    orig: Netlist,
    assigned: dict[tuple[str, int], int],
    sub_cex: dict[str, int] | None,
) -> dict[str, int]:
    """Lift a cofactor counterexample back to a full original PI word assignment."""
    full_cex = {w.name: 0 for w in orig.in_words}
    sub_cex = sub_cex or {}
    for w in orig.in_words:
        sub_pos = 0
        val = 0
        sub_v = int(sub_cex.get(w.name, 0))
        for i in range(w.width):
            if (w.name, i) in assigned:
                bit_v = assigned[(w.name, i)]
            else:
                bit_v = (sub_v >> sub_pos) & 1
                sub_pos += 1
            val |= bit_v << i
        full_cex[w.name] = val
    return full_cex


def _run_abc_split_batch(
    pairs: list[tuple[int, Path, Path]],
    per_case_timeout: float,
    batch_timeout: float,
) -> dict[int, tuple[str, str]]:
    """Run a batch of cofactor CEC checks in ONE `yosys-abc` subprocess."""
    if not pairs or batch_timeout <= 0.15:
        return {}
    per_t = max(1, int(math.ceil(min(per_case_timeout, 5.0))))
    script = "; ".join(
        f"echo __NETX_SPLIT_{k}__; cec -T {per_t} -C 20000 {oa} {ca}"
        for k, oa, ca in pairs
    )
    try:
        outcome, _rc, out, err = run_cancellable_cmd([ABC, "-c", script], timeout=batch_timeout)
        if outcome != "ok":
            return {}
        combined = out + "\n" + err
    except OSError:
        return {}
    results: dict[int, tuple[str, str]] = {}
    markers = list(re.finditer(r"__NETX_SPLIT_(\d+)__", combined))
    for i, m in enumerate(markers):
        k = int(m.group(1))
        start = m.end()
        end = markers[i + 1].start() if i + 1 < len(markers) else len(combined)
        seg = combined[start:end]
        if "Networks are equivalent" in seg:
            results[k] = ("equiv", seg)
        elif "Networks are NOT EQUIVALENT" in seg:
            results[k] = ("cex", seg)
        else:
            results[k] = ("unknown", seg)
    return results


def _execute_cuts(
    orig: Netlist,
    cand_verilog: str,
    cuts_spec: list[dict],
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    residual_split: dict | None = None,
) -> dict:
    """Execute compositional cut DAG with Assume-and-Continue (Brugger'26) & Assume-Guarantee invariants."""
    started = time.monotonic()
    deadline = started + timeout
    report = {
        "status": "unknown",
        "method": "compositional-signal-cuts-assume-and-continue",
        "cuts": [],
        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
    }

    req_sigs = list(dict.fromkeys(c["candidate_signal"] for c in cuts_spec))
    prefer_boundary = any(c.get("invariant") for c in cuts_spec) or len(cuts_spec) >= 2
    orig_out_names = {w.name for w in orig.out_words}
    elab_budget = min(max(timeout * 0.50, min(max(0.5, timeout - 0.5), 15.0)), 150.0)
    elab_deadline = min(deadline - 0.3, started + elab_budget)
    cand_nl = None
    named_wires: dict[str, dict] = {}
    cand_tap_map: dict[int, int] = {}

    elab_diag: dict[str, str] = {}
    cut_aig = elaborate_cut_aiger(
        cand_verilog, max(0.3, elab_deadline - time.monotonic()),
        orig_out_names=orig_out_names,
        keep_wires=req_sigs,
        include_auto_wires=len(orig.gates) >= 2_000,
        preserve_boundary=prefer_boundary,
        diag=elab_diag,
    )
    if cut_aig is not None:
        cand_nl, named_wires, cand_tap_map = cut_aig
    if cand_nl is None:
        if elab_diag.get("stage") in STAGE1_TERMINAL_STAGES:
            detail = elab_diag.get("error", "elaboration failed")
            if elab_diag["stage"] == "stage1-validate":
                report["reason"] = f"named-wire cut elaboration rejected candidate RTL: {detail}"
            else:
                report["reason"] = f"could not elaborate named internal wires from candidate RTL: {detail}"
            report["elaboration_diagnostics"] = {
                "stage": elab_diag["stage"],
                "cuts": req_sigs,
                "error": detail,
            }
            return report
        mod = None
        parsed_err: str | None = None
        fb_rem = elab_deadline - time.monotonic()
        if prefer_boundary and fb_rem > 0.5:
            wf_diag: dict[str, str] = {}
            mod = elaborate_word_frontier_gates(cand_verilog, fb_rem, keep_wires=req_sigs, diag=wf_diag)
            if wf_diag:
                elab_diag = wf_diag
            if mod is not None:
                try:
                    parsed_chk = _yosys_mod_to_netlist(mod)
                except ValueError as exc:
                    parsed_chk = None
                    parsed_err = str(exc)
                if parsed_chk is None or not all(s in parsed_chk[1] for s in req_sigs):
                    mod = None
        fb_rem2 = elab_deadline - time.monotonic()
        if mod is None and elab_diag.get("stage") not in STAGE1_TERMINAL_STAGES and fb_rem2 > 0.5:
            named_diag: dict[str, str] = {}
            mod = elaborate_named_gates(cand_verilog, fb_rem2, keep_src=False, diag=named_diag)
            if named_diag:
                elab_diag = named_diag
        if mod is None:
            detail = elab_diag.get("error") or parsed_err
            report["reason"] = (
                f"could not elaborate named internal wires from candidate RTL: {detail}"
                if detail else "could not elaborate named internal wires from candidate RTL"
            )
            if elab_diag or parsed_err:
                report["elaboration_diagnostics"] = {
                    "stage": elab_diag.get("stage", "netlist-parse"),
                    "cuts": req_sigs,
                    "error": detail or "",
                }
            return report
        try:
            parsed = _yosys_mod_to_netlist(mod)
        except ValueError as exc:
            report["reason"] = f"candidate named-wire elaboration produced unsupported netlist: {exc}"
            report["elaboration_diagnostics"] = {
                "stage": "netlist-parse",
                "cuts": req_sigs,
                "error": str(exc),
            }
            return report
        if parsed is None:
            report["reason"] = "candidate elaborated cells unsupported for named-wire cut extraction"
            return report
        cand_nl, named_wires = parsed

    need_auto = any("original_nets" not in c for c in cuts_spec)
    v_orig = v_cand = orig_sig = tail_mask = None
    sim_pats: list[dict[str, int]] = []
    all_cut_cbits: list[int] = []

    def _rebuild_sim_signatures(extra_pats: list[dict[str, int]] | None = None):
        nonlocal v_orig, v_cand, orig_sig, tail_mask, sim_pats
        if extra_pats:
            sim_pats = list(sim_pats) + list(extra_pats)
        n_pat = len(sim_pats)
        n_lanes = (n_pat + 63) // 64
        in_vals = {w.name: [p[w.name] for p in sim_pats] for w in orig.in_words}

        v_orig = sim_netlist(orig, in_vals, n_lanes)
        v_cand = sim_netlist(cand_nl, in_vals, n_lanes, extra_pos=all_cut_cbits)
        tail_mask = np.uint64((1 << (n_pat % 64)) - 1) if (n_pat % 64) else np.uint64(0xFFFFFFFFFFFFFFFF)
        orig_sig = {}
        for nid, arr in v_orig.items():
            a = arr.copy(); a[-1] &= tail_mask
            k_pos = a.tobytes()
            lst = orig_sig.setdefault(k_pos, [])
            if len(lst) < 8:
                lst.append((nid, False))
            neg = a ^ np.uint64(0xFFFFFFFFFFFFFFFF); neg[-1] &= tail_mask
            k_neg = neg.tobytes()
            lst_n = orig_sig.setdefault(k_neg, [])
            if len(lst_n) < 8:
                lst_n.append((nid, True))

    orig_po_dist = _po_distances(orig) if need_auto else {}
    all_cut_cbits = [b for c in cuts_spec if c["candidate_signal"] in named_wires for b in named_wires[c["candidate_signal"]]["bits"]]
    if need_auto:
        sim_pats = generate_multi_density_patterns(orig.in_words, legal=legal, n_random=1024, seed=27182)
        _rebuild_sim_signatures()
    elif all_cut_cbits and len(cand_nl.gates) <= 500_000:
        # Lightweight candidate-only simulation (128 patterns) so explicit `original_nets` cuts
        # can still spot gate-driven constant cut bits for formal constant promotion.
        sim_pats = generate_multi_density_patterns(orig.in_words, legal=legal, n_random=128, seed=27182)
        n_pat = len(sim_pats)
        n_lanes = (n_pat + 63) // 64
        in_vals = {w.name: [p[w.name] for p in sim_pats] for w in orig.in_words}
        v_cand = sim_netlist(cand_nl, in_vals, n_lanes, extra_pos=all_cut_cbits)
        tail_mask = np.uint64((1 << (n_pat % 64)) - 1) if (n_pat % 64) else np.uint64(0xFFFFFFFFFFFFFFFF)

    orig_work = Netlist(
        orig.name, orig.n_nets, dict(orig.net_names), list(orig.gates),
        list(orig.pis), list(orig.pos), list(orig.in_words), list(orig.out_words),
        orig.const0, orig.const1,
    )
    orig_tap_map: dict[int, int] = {}
    orig_has_pi = _nets_with_pi_support(orig_work)
    cand_has_pi = _nets_with_pi_support(cand_nl)

    all_cut_sigs = [c["candidate_signal"] for c in cuts_spec]
    cand_word_mod = _elaborate_word_json(cand_verilog, min(timeout * 0.25, 25.0), keep_wires=all_cut_sigs) if all_cut_sigs else None
    cut_sig_map: dict[str, str] = {}

    # Exact Assume-Guarantee state: full-width bit descriptors + declared invariants
    o_pi_loc = {b: (w.name, i) for w in orig_work.in_words for i, b in enumerate(w.bits)}
    c_pi_loc = {b: (w.name, i) for w in cand_nl.in_words for i, b in enumerate(w.bits)}
    o_pi_by_loc = {(w.name, i): b for w in orig_work.in_words for i, b in enumerate(w.bits)}
    c_pi_by_loc = {(w.name, i): b for w in cand_nl.in_words for i, b in enumerate(w.bits)}
    o_cut_loc: dict[int, tuple[str, int]] = {}
    c_cut_loc: dict[int, tuple[str, int]] = {}
    cut_bit_descriptors: dict[str, list[tuple]] = {}
    cut_invariants: dict[str, str] = {}
    unproved_invariants: set[str] = set()

    def _resolve_ag_bindings(view: Netlist, active_names: set[str]) -> dict[str, list[tuple[int, bool]]] | None:
        """Bind every original PI word and every active full-width cut word inside `view`."""
        in_by_name = {w.name: w for w in view.in_words}
        bindings: dict[str, list[tuple[int, bool]]] = {
            w.name: [(b, False) for b in in_by_name[w.name].bits]
            for w in orig.in_words if w.name in in_by_name
        }
        c0 = view.const0
        c1 = view.const1
        for nm in active_names:
            desc = cut_bit_descriptors.get(nm)
            if desc is None:
                continue
            resolved: list[tuple[int, bool]] = []
            ok_d = True
            for item in desc:
                kind = item[0]
                if kind == "cut":
                    w = in_by_name.get(f"__cut_{item[1]}")
                    if w is None or item[2] >= len(w.bits):
                        ok_d = False
                        break
                    resolved.append((w.bits[item[2]], False))
                elif kind == "pi":
                    w = in_by_name.get(item[1])
                    if w is None or item[2] >= len(w.bits):
                        ok_d = False
                        break
                    inv_p = bool(item[3]) if len(item) >= 4 else False
                    resolved.append((w.bits[item[2]], inv_p))
                elif kind == "const":
                    cn = view.get_const(1 if item[1] else 0)
                    resolved.append((cn, False))
                else:
                    ok_d = False
                    break
            if ok_d:
                bindings[nm] = resolved
        return bindings

    def _active_guard_expr(used_names: list[str]) -> str | None:
        preds = [cut_invariants[nm] for nm in used_names if nm in cut_invariants]
        if not preds:
            return None
        return " && ".join(f"({p})" for p in preds)

    active_orig_cuts: list[tuple[str, list[int]]] = []
    active_cand_cuts: list[tuple[str, list[int]]] = []
    active_orig_consts: dict[str, dict[int, int]] = {}
    active_cand_consts: dict[str, dict[int, int]] = {}
    active_orig_aliases: dict[str, dict[int, tuple[int, bool]]] = {}
    active_cand_aliases: dict[str, dict[int, tuple[int, bool]]] = {}
    registered_cuts: list[str] = []
    cut_deps: dict[str, set[str]] = {}
    cut_rows: list[dict] = []
    proved_cut_views: dict[str, tuple[Netlist, Netlist]] = {}

    def _merge_consts(const_map: dict[str, dict[int, int]], names: list[str]) -> dict[int, int]:
        merged: dict[int, int] = {}
        for nm in names:
            for nid, val in const_map.get(nm, {}).items():
                merged.setdefault(nid, val)
        return merged

    def _merge_aliases(alias_map: dict[str, dict[int, tuple[int, bool]]], names: list[str]) -> dict[int, tuple[int, bool]]:
        merged: dict[int, tuple[int, bool]] = {}
        for nm in names:
            for nid, val in alias_map.get(nm, {}).items():
                merged.setdefault(nid, val)
        return merged

    def _strip_pi_alias(nid: int, drv_map: dict[int, Gate], pi_loc: dict[int, tuple[str, int]]) -> tuple[str, int, bool] | None:
        """Follow pure `buf`/`not` chains to see if `nid` is structurally equal to a PI literal."""
        cur = nid
        inv = False
        seen_s: set[int] = set()
        while cur in drv_map and cur not in seen_s:
            seen_s.add(cur)
            g = drv_map[cur]
            if g.kind == "buf" and len(g.ins) == 1:
                cur = g.ins[0]
            elif g.kind == "not" and len(g.ins) == 1:
                cur = g.ins[0]
                inv = not inv
            else:
                break
        if cur in pi_loc:
            wn, bi = pi_loc[cur]
            return (wn, bi, inv)
        return None

    def _eval_structural_const(nl: Netlist, nid: int, drv_map: dict[int, Gate]) -> int | None:
        """Deterministically evaluate a PI-free combinational net to 0/1, or None if PI-dependent."""
        if nid == nl.const0:
            return 0
        if nid == nl.const1:
            return 1
        vals: dict[int, int] = {}
        if nl.const0 is not None:
            vals[nl.const0] = 0
        if nl.const1 is not None:
            vals[nl.const1] = 1
        stack: list[tuple[int, bool]] = [(nid, False)]
        while stack:
            u, ready = stack.pop()
            if u in vals:
                continue
            g = drv_map.get(u)
            if g is None:
                return None
            if not ready:
                stack.append((u, True))
                for inp in g.ins:
                    if inp not in vals:
                        stack.append((inp, False))
                continue
            ins = [vals[i] for i in g.ins]
            k = g.kind
            if k == "buf":
                v = ins[0]
            elif k == "not":
                v = ins[0] ^ 1
            elif k == "and":
                v = int(all(ins))
            elif k == "or":
                v = int(any(ins))
            elif k == "nand":
                v = int(not all(ins))
            elif k == "nor":
                v = int(not any(ins))
            elif k == "xor":
                v = 0
                for x in ins:
                    v ^= x
            elif k == "xnor":
                v = 1
                for x in ins:
                    v ^= x
            elif k == "mux" and len(ins) == 3:
                v = ins[1] if ins[2] else ins[0]
            else:
                return None
            vals[u] = v & 1
        return vals.get(nid)

    # Give wide (>=64-bit) arithmetic `spec` cuts higher budget weight (6x) so many light CEC cuts
    # do not starve cold Arisca/SCA proofs; unused time rolls forward automatically.
    cut_weights = [
        6.0 if (cs.get("spec") and cs["candidate_signal"] in named_wires and len(named_wires[cs["candidate_signal"]]["bits"]) >= 64) else 1.0
        for cs in cuts_spec
    ]

    # Partition cuts into independent topological DAG waves (up to 8 concurrent cuts per wave).
    # Any cut without explicit `inputs` or with an `invariant` acts as an exact sequential barrier,
    # while contiguous runs of explicit-`inputs` non-invariant cuts are grouped by true DAG level
    # so interleaved definitions like [tap1, term1(tap1), tap2, term2(tap2)] run all level-0 cuts
    # together in one wave and all level-1 cuts together in the next wave.
    waves: list[list[int]] = []
    block_start = 0
    n_cuts_spec = len(cuts_spec)
    while block_start < n_cuts_spec:
        cs0 = cuts_spec[block_start]
        if ("inputs" not in cs0) or cs0.get("invariant"):
            waves.append([block_start])
            block_start += 1
            continue
        block_end = block_start + 1
        seen_block_names = {cs0.get("name") or cs0["candidate_signal"]}
        while block_end < n_cuts_spec:
            cs_k = cuts_spec[block_end]
            nm_k = cs_k.get("name") or cs_k["candidate_signal"]
            if ("inputs" not in cs_k) or cs_k.get("invariant") or nm_k in seen_block_names:
                break
            seen_block_names.add(nm_k)
            block_end += 1
        # Topological levels inside [block_start, block_end)
        block_indices = list(range(block_start, block_end))
        name_to_idx = {(cuts_spec[j].get("name") or cuts_spec[j]["candidate_signal"]): j for j in block_indices}
        levels: dict[int, int] = {}
        for j in block_indices:
            deps_in_block = [name_to_idx[d] for d in cuts_spec[j]["inputs"] if d in name_to_idx and name_to_idx[d] < j]
            levels[j] = (1 + max(levels[d] for d in deps_in_block)) if deps_in_block else 0
        max_lvl = max(levels.values(), default=0)
        for lvl in range(max_lvl + 1):
            lvl_idxs = [j for j in block_indices if levels[j] == lvl]
            for chunk_s in range(0, len(lvl_idxs), 8):
                waves.append(lvl_idxs[chunk_s : chunk_s + 8])
        block_start = block_end

    with tempfile.TemporaryDirectory(prefix="netx-cuts-") as td:
        workdir = Path(td)
        for wave_pos, wave in enumerate(waves):
            rem_wave_weight = sum(max(cut_weights[j] for j in w) for w in waves[wave_pos:]) + 1.0
            prior_wave_timed_out = any(r.get("status") == "unknown" for r in cut_rows)
            prefetched: dict[int, tuple] = {}
            if len(wave) >= 2:
                # Phase A (main thread): prepare immutable cut views for all cuts in this wave.
                wave_jobs: list[tuple] = []
                for idx in wave:
                    c = cuts_spec[idx]
                    cname = c.get("name") or c["candidate_signal"]
                    sig_name = c["candidate_signal"]
                    if sig_name not in named_wires:
                        continue
                    c_bits_raw = list(named_wires[sig_name]["bits"])
                    auto_mode = "original_nets" not in c
                    req = set(c["inputs"])
                    used_orig = [(nm, bs) for nm, bs in active_orig_cuts if nm in req]
                    used_cand = [(nm, bs) for nm, bs in active_cand_cuts if nm in req]
                    used_names = [nm for nm in registered_cuts if nm in req]
                    used_o_consts = _merge_consts(active_orig_consts, used_names)
                    used_c_consts = _merge_consts(active_cand_consts, used_names)
                    used_o_aliases = _merge_aliases(active_orig_aliases, used_names)
                    used_c_aliases = _merge_aliases(active_cand_aliases, used_names)
                    up_guard = _active_guard_expr(used_names)
                    chosen_triples: list[tuple[int, int, bool]] = []
                    if not auto_mode:
                        try:
                            o_bits = _resolve_original_nets(orig_work, c["original_nets"], orig_tap_map)
                        except ValueError as exc:
                            prefetched[idx] = ("error", {"name": cname, "signal": sig_name, "status": "unknown", "reason": str(exc)}, None, c_bits_raw, [])
                            continue
                        if len(o_bits) != len(c_bits_raw):
                            prefetched[idx] = ("error", {"name": cname, "signal": sig_name, "status": "unknown", "reason": f"width mismatch: orig {len(o_bits)} vs cand {len(c_bits_raw)}"}, None, c_bits_raw, [])
                            continue
                        c_bits = c_bits_raw
                    else:
                        loc = _auto_locate_original_bits(
                            orig_work, cand_nl, c_bits_raw, v_orig, v_cand, orig_sig, tail_mask, orig_tap_map,
                            allow_partial=("spec" not in c or not c["spec"]),
                            excluded=set(),
                            po_dist=orig_po_dist,
                        )
                        if loc is None:
                            prefetched[idx] = ("error", {"name": cname, "signal": sig_name, "status": "unknown", "reason": f"auto-locate found no simulation-equivalent original bus for {sig_name!r}"}, None, c_bits_raw, [])
                            continue
                        o_bits, c_bits, chosen_triples = loc
                    rem_p = deadline - time.monotonic()
                    if rem_p <= 0.2:
                        err_row = {"name": cname, "signal": sig_name, "width": len(c_bits), "status": "unknown", "reason": "deadline"}
                        if c.get("spec") and len(c_bits) >= 64:
                            err_row["hint"] = (
                                "wide (>=64-bit) arithmetic cut reached deadline before solving; "
                                "retry with abc_timeout>=120..300 and outer invoke timeout>=360..480"
                            )
                        prefetched[idx] = ("error", err_row, o_bits, c_bits, chosen_triples)
                        continue
                    try:
                        o_view = _build_free_cut_view(
                            orig_work, [Word(cname, o_bits, False)], used_orig,
                            tap_map=orig_tap_map, exact_consts=used_o_consts,
                            exact_aliases=used_o_aliases,
                        )
                        c_view = _build_free_cut_view(
                            cand_nl, [Word(cname, c_bits, False)], used_cand,
                            tap_map=cand_tap_map, exact_consts=used_c_consts,
                            exact_aliases=used_c_aliases,
                        )
                        o_sup = o_view.support_pis(o_bits)
                        c_sup = c_view.support_pis(c_bits)
                        o_gate_outs = {g.out for g in o_view.gates} if (used_o_consts or used_o_aliases) else set()
                        c_gate_outs = {g.out for g in c_view.gates} if (used_c_consts or used_c_aliases) else set()
                        cut_deps[cname] = {
                            nm for (nm, ob), (_, cb) in zip(used_orig, used_cand)
                            if (set(ob) & o_sup) or (set(cb) & c_sup)
                        }
                        if o_gate_outs or c_gate_outs:
                            for nm in used_names:
                                if (
                                    (o_gate_outs & active_orig_consts.get(nm, {}).keys())
                                    or (c_gate_outs & active_cand_consts.get(nm, {}).keys())
                                    or (o_gate_outs & active_orig_aliases.get(nm, {}).keys())
                                    or (c_gate_outs & active_cand_aliases.get(nm, {}).keys())
                                ):
                                    cut_deps[cname].add(nm)
                        o_check, c_check = o_view, c_view
                        if up_guard is not None:
                            ag_set = set(used_names)
                            o_bind = _resolve_ag_bindings(o_view, ag_set)
                            c_bind = _resolve_ag_bindings(c_view, ag_set)
                            g_to = min(rem_p * 0.2, 8.0)
                            o_gated = gate_view_by_predicate(o_view, up_guard, o_bind, g_to) if o_bind is not None else None
                            c_gated = gate_view_by_predicate(c_view, up_guard, c_bind, g_to) if c_bind is not None else None
                            if o_gated is None or c_gated is None:
                                prefetched[idx] = ("error", {
                                    "name": cname, "signal": sig_name, "width": len(c_bits),
                                    "status": "unknown",
                                    "reason": "upstream Assume-Guarantee invariant failed to elaborate or referenced unrepresented cut",
                                }, o_bits, c_bits, chosen_triples)
                                continue
                            o_check, c_check = o_gated, c_gated
                            cut_deps[cname] |= {nm for nm in used_names if nm in cut_invariants}
                        up_sigs = {nm: cut_sig_map[nm] for nm, _ in used_cand if nm in cut_sig_map}
                        cut_dir = workdir / f"cut_{idx}"
                        cut_dir.mkdir(exist_ok=True)
                        wave_jobs.append((idx, c, o_bits, c_bits, chosen_triples, o_check, c_check, up_guard, up_sigs, cut_dir))
                    except ValueError as exc:
                        prefetched[idx] = ("error", {"name": cname, "signal": sig_name, "width": len(c_bits), "status": "unknown", "reason": str(exc)[:300]}, None, c_bits, chosen_triples)

                # Phase B (parallel): pre-cluster isomorphic cuts via formal ABC CEC symmetry
                # transfer so identical multi-lane cones solve ONCE, then run all unique cuts in
                # this wave concurrently with full wave budget and generous OpenMP threads.
                if wave_jobs:
                    from .cut_tactics import prove_cut_isomorphism

                    unique_jobs: list[tuple] = []
                    iso_followers: dict[int, list[tuple]] = {}
                    if not legal:
                        for job in wave_jobs:
                            j_idx, j_c, j_ob, j_cb, j_tr, j_o, j_ck, j_ug, _j_us, j_dir = job
                            j_name = j_c.get("name") or j_c["candidate_signal"]
                            if j_ug is not None or (deadline - time.monotonic()) <= 2.0:
                                unique_jobs.append(job)
                                continue
                            # 1. Check against previously proved cuts from earlier waves
                            matched_prev = None
                            t_iso0 = time.monotonic()
                            for p_nm, (p_o, p_c) in proved_cut_views.items():
                                if (deadline - time.monotonic()) <= 2.0:
                                    break
                                if prove_cut_isomorphism(p_o, p_c, j_o, j_ck, min(3.0, (deadline - time.monotonic()) * 0.15), j_dir):
                                    matched_prev = p_nm
                                    break
                            if matched_prev is not None:
                                prefetched[j_idx] = (
                                    "ok",
                                    {
                                        "status": "proved",
                                        "method": f"local-isomorphic-transfer({matched_prev})",
                                        "seconds": time.monotonic() - t_iso0,
                                    },
                                    j_ob,
                                    j_cb,
                                    j_tr,
                                )
                                proved_cut_views[j_name] = (j_o, j_ck)
                                continue
                            # 2. Check against earlier canonical representatives in this same wave
                            matched_rep = None
                            for rep in unique_jobs:
                                r_idx, r_c, _rob, _rcb, _rtr, r_o, r_ck, r_ug, _rus, _rdir = rep
                                if r_ug is not None or (deadline - time.monotonic()) <= 2.0:
                                    continue
                                if prove_cut_isomorphism(r_o, r_ck, j_o, j_ck, min(3.0, (deadline - time.monotonic()) * 0.15), j_dir):
                                    matched_rep = r_idx
                                    break
                            if matched_rep is not None:
                                iso_followers.setdefault(matched_rep, []).append(job)
                            else:
                                unique_jobs.append(job)
                    else:
                        unique_jobs = list(wave_jobs)

                    if unique_jobs:
                        rem_w = deadline - time.monotonic()
                        wave_w = max(cut_weights[j[0]] for j in unique_jobs)
                        per_wave = max(1.0, rem_w * (wave_w / rem_wave_weight))
                        cut_budget = min(rem_w, per_wave * 1.4)
                        if prior_wave_timed_out:
                            # An earlier wave already timed out (`unknown`), so overall proof cannot pass;
                            # bound downstream Assume-and-Continue telemetry instead of burning 100s+ per cut.
                            cut_budget = min(cut_budget, 8.0)
                        per_omp_threads = max(4, min(24, 64 // max(1, len(unique_jobs))))

                        def _solve_wave_job(job_item):
                            j_idx, j_c, _ob, _cb, _tr, j_o, j_ck, j_ug, j_us, j_dir = job_item
                            return _prove_local_obligation(
                                j_o, j_ck, cut_budget,
                                spec_expr=j_c.get("spec") if j_ug is None else None,
                                signed_inputs=j_c.get("signed"),
                                linear_inputs=j_c.get("linear_inputs"),
                                cut_split=j_c.get("split"),
                                legal=legal, store=store, workdir=j_dir,
                                cand_word_mod=cand_word_mod, cand_signal=j_c["candidate_signal"],
                                upstream_cut_signals=j_us,
                                omp_threads=per_omp_threads,
                            )

                        with ThreadPoolExecutor(max_workers=len(unique_jobs)) as pool:
                            futs = [(job, pool.submit(_solve_wave_job, job)) for job in unique_jobs]
                            for job, fut in futs:
                                j_idx, j_c, j_ob, j_cb, j_tr, j_o, j_ck, j_ug = (
                                    job[0], job[1], job[2], job[3], job[4], job[5], job[6], job[7]
                                )
                                rep_name = j_c.get("name") or j_c["candidate_signal"]
                                try:
                                    local_res = fut.result()
                                    prefetched[j_idx] = ("ok", local_res, j_ob, j_cb, j_tr)
                                    if local_res.get("status") == "proved" and j_ug is None and not legal:
                                        proved_cut_views[rep_name] = (j_o, j_ck)
                                    for fol in iso_followers.get(j_idx, ()):
                                        f_idx, f_c, f_ob, f_cb, f_tr, f_o, f_ck = (
                                            fol[0], fol[1], fol[2], fol[3], fol[4], fol[5], fol[6]
                                        )
                                        f_name = f_c.get("name") or f_c["candidate_signal"]
                                        if local_res.get("status") == "proved":
                                            prefetched[f_idx] = (
                                                "ok",
                                                {
                                                    "status": "proved",
                                                    "method": f"local-isomorphic-transfer({rep_name})",
                                                    "seconds": 0.0,
                                                },
                                                f_ob,
                                                f_cb,
                                                f_tr,
                                            )
                                            proved_cut_views[f_name] = (f_o, f_ck)
                                        else:
                                            prefetched[f_idx] = (
                                                "ok",
                                                {
                                                    "status": "unknown",
                                                    "method": f"local-isomorphic-to({rep_name})",
                                                    "reason": f"isomorphic to undecided representative {rep_name!r}",
                                                    "seconds": 0.0,
                                                },
                                                f_ob,
                                                f_cb,
                                                f_tr,
                                            )
                                except ValueError as exc:
                                    prefetched[j_idx] = ("error", {"name": rep_name, "signal": j_c["candidate_signal"], "width": len(j_cb), "status": "unknown", "reason": str(exc)[:300]}, None, j_cb, j_tr)

            for idx in wave:
                c = cuts_spec[idx]
                cname = c.get("name") or c["candidate_signal"]
                sig_name = c["candidate_signal"]
                if sig_name not in named_wires:
                    cut_rows.append({"name": cname, "signal": sig_name, "status": "unknown", "reason": f"candidate wire {sig_name!r} not found after elaboration"})
                    continue
                c_bits_raw = list(named_wires[sig_name]["bits"])
                auto_mode = "original_nets" not in c
                excluded_pairs: set[tuple[int, int, bool]] = set()
                chosen_triples: list[tuple[int, int, bool]] = []
                max_cegar = 3 if auto_mode else 1

                if "inputs" in c:
                    req = set(c["inputs"])
                    used_orig = [(nm, bs) for nm, bs in active_orig_cuts if nm in req]
                    used_cand = [(nm, bs) for nm, bs in active_cand_cuts if nm in req]
                    used_names = [nm for nm in registered_cuts if nm in req]
                else:
                    used_orig = list(active_orig_cuts)
                    used_cand = list(active_cand_cuts)
                    used_names = list(registered_cuts)
                used_o_consts = _merge_consts(active_orig_consts, used_names)
                used_c_consts = _merge_consts(active_cand_consts, used_names)
                used_o_aliases = _merge_aliases(active_orig_aliases, used_names)
                used_c_aliases = _merge_aliases(active_cand_aliases, used_names)
                up_guard = _active_guard_expr(used_names)

                o_bits = None
                c_bits = c_bits_raw
                final_row = None
                for cegar_round in range(max_cegar):
                    if cegar_round == 0 and idx in prefetched:
                        p_kind, p_val, o_bits, c_bits, chosen_triples = prefetched[idx]
                        if p_kind == "error":
                            final_row = p_val
                            break
                        local = p_val
                    else:
                        if not auto_mode:
                            try:
                                o_bits = _resolve_original_nets(orig_work, c["original_nets"], orig_tap_map)
                            except ValueError as exc:
                                final_row = {"name": cname, "signal": sig_name, "status": "unknown", "reason": str(exc)}
                                break
                            if len(o_bits) != len(c_bits_raw):
                                final_row = {"name": cname, "signal": sig_name, "status": "unknown", "reason": f"width mismatch: orig {len(o_bits)} vs cand {len(c_bits_raw)}"}
                                break
                            c_bits = c_bits_raw
                        else:
                            loc = _auto_locate_original_bits(
                                orig_work, cand_nl, c_bits_raw, v_orig, v_cand, orig_sig, tail_mask, orig_tap_map,
                                allow_partial=("spec" not in c or not c["spec"]) and ("invariant" not in c or not c["invariant"]),
                                excluded=excluded_pairs,
                                po_dist=orig_po_dist,
                            )
                            if loc is None:
                                final_row = {"name": cname, "signal": sig_name, "status": "unknown", "reason": f"auto-locate found no simulation-equivalent original bus for {sig_name!r}"}
                                o_bits = None
                                break
                            o_bits, c_bits, chosen_triples = loc

                        rem = deadline - time.monotonic()
                        if rem <= 0.2:
                            final_row = {"name": cname, "signal": sig_name, "width": len(c_bits), "status": "unknown", "reason": "deadline"}
                            if c.get("spec") and len(c_bits) >= 64:
                                final_row["hint"] = (
                                    "wide (>=64-bit) arithmetic cut reached deadline before solving; "
                                    "retry with abc_timeout>=120..300 and outer invoke timeout>=360..480"
                                )
                            break
                        try:
                            o_view = _build_free_cut_view(
                                orig_work, [Word(cname, o_bits, False)], used_orig,
                                tap_map=orig_tap_map, exact_consts=used_o_consts,
                                exact_aliases=used_o_aliases,
                            )
                            c_view = _build_free_cut_view(
                                cand_nl, [Word(cname, c_bits, False)], used_cand,
                                tap_map=cand_tap_map, exact_consts=used_c_consts,
                                exact_aliases=used_c_aliases,
                            )
                            o_sup = o_view.support_pis(o_bits)
                            c_sup = c_view.support_pis(c_bits)
                            o_gate_outs = {g.out for g in o_view.gates} if (used_o_consts or used_o_aliases) else set()
                            c_gate_outs = {g.out for g in c_view.gates} if (used_c_consts or used_c_aliases) else set()
                            cut_deps[cname] = {
                                nm for (nm, ob), (_, cb) in zip(used_orig, used_cand)
                                if (set(ob) & o_sup) or (set(cb) & c_sup)
                            }
                            if o_gate_outs or c_gate_outs:
                                for nm in used_names:
                                    if (
                                        (o_gate_outs & active_orig_consts.get(nm, {}).keys())
                                        or (c_gate_outs & active_cand_consts.get(nm, {}).keys())
                                        or (o_gate_outs & active_orig_aliases.get(nm, {}).keys())
                                        or (c_gate_outs & active_cand_aliases.get(nm, {}).keys())
                                    ):
                                        cut_deps[cname].add(nm)
                            # Obligation 1: If upstream cuts carry Assume-Guarantee invariants, gate BOTH views!
                            o_check = o_view
                            c_check = c_view
                            if up_guard is not None:
                                ag_set = set(used_names)
                                o_bind = _resolve_ag_bindings(o_view, ag_set)
                                c_bind = _resolve_ag_bindings(c_view, ag_set)
                                g_to = min(rem * 0.2, 8.0)
                                o_gated = gate_view_by_predicate(o_view, up_guard, o_bind, g_to) if o_bind is not None else None
                                c_gated = gate_view_by_predicate(c_view, up_guard, c_bind, g_to) if c_bind is not None else None
                                if o_gated is None or c_gated is None:
                                    final_row = {
                                        "name": cname, "signal": sig_name, "width": len(c_bits),
                                        "status": "unknown",
                                        "reason": "upstream Assume-Guarantee invariant failed to elaborate or referenced unrepresented cut",
                                    }
                                    break
                                o_check, c_check = o_gated, c_gated
                                cut_deps[cname] |= {nm for nm in used_names if nm in cut_invariants}

                            per_ob = max(1.0, rem * (cut_weights[idx] / rem_wave_weight))
                            if prior_wave_timed_out:
                                per_ob = min(per_ob, 8.0 / 1.4)
                            up_sigs = {nm: cut_sig_map[nm] for nm, _ in used_cand if nm in cut_sig_map}
                            local = None
                            if not legal and up_guard is None and proved_cut_views and (deadline - time.monotonic()) > 1.5:
                                from .cut_tactics import prove_cut_isomorphism

                                t_iso_s = time.monotonic()
                                for p_nm, (p_o, p_c) in proved_cut_views.items():
                                    if (deadline - time.monotonic()) <= 1.5:
                                        break
                                    if prove_cut_isomorphism(p_o, p_c, o_check, c_check, min(3.0, (deadline - time.monotonic()) * 0.2), workdir):
                                        local = {
                                            "status": "proved",
                                            "method": f"local-isomorphic-transfer({p_nm})",
                                            "seconds": time.monotonic() - t_iso_s,
                                        }
                                        break
                            if local is None:
                                local = _prove_local_obligation(
                                    o_check, c_check, min(rem, per_ob * 1.4),
                                    spec_expr=c.get("spec") if up_guard is None else None,
                                    signed_inputs=c.get("signed"),
                                    linear_inputs=c.get("linear_inputs"),
                                    cut_split=c.get("split"),
                                    legal=legal, store=store, workdir=workdir,
                                    cand_word_mod=cand_word_mod, cand_signal=sig_name,
                                    upstream_cut_signals=up_sigs,
                                )
                            if local.get("status") == "proved" and up_guard is None and not legal:
                                proved_cut_views[cname] = (o_check, c_check)
                        except ValueError as exc:
                            final_row = {"name": cname, "signal": sig_name, "width": len(c_bits), "status": "unknown", "reason": str(exc)[:300]}
                            o_bits = None
                            break

                    st = local["status"]
                    if (
                        auto_mode
                        and st == "refuted"
                        and not cut_deps[cname]
                        and local.get("counterexample")
                        and cegar_round + 1 < max_cegar
                        and (deadline - time.monotonic()) > 1.0
                    ):
                        cex_pat = {w.name: int(local["counterexample"].get(w.name, 0)) for w in orig.in_words}
                        _rebuild_sim_signatures([cex_pat])
                        for cb, onid, inv in chosen_triples:
                            cv = int(v_cand[cb][-1]) if cb in v_cand else 0
                            ov = int(v_orig[onid][-1]) if onid in v_orig else 0
                            bit_pos = (len(sim_pats) - 1) % 64
                            if ((cv >> bit_pos) & 1) != (((ov >> bit_pos) & 1) ^ int(inv)):
                                excluded_pairs.add((cb, onid, inv))
                        continue
                    if st == "refuted" and cut_deps[cname]:
                        local = dict(
                            local,
                            status="mismatch_under_free_cut",
                            note="counterexample under upstream cuts may be unreachable; tighten with cut `invariant` or adjust cut boundaries",
                        )
                    elif st == "refuted" and not auto_mode and not cut_deps[cname]:
                        local = dict(
                            local,
                            hint="explicit original_nets mismatched (check bit order/polarity); omit original_nets to let auto-locate match automatically",
                        )
                    elif st == "unknown" and c.get("spec") and len(c_bits) >= 64 and float(local.get("seconds", 0.0)) < 30.0:
                        local = dict(
                            local,
                            hint="wide (>=64-bit) arithmetic cut timed out with <30s elapsed; retry with abc_timeout>=120..300 and outer invoke timeout>=360..480 (128x128 SCA typically needs 15-60s)",
                        )
                    final_row = {
                        "name": cname, "signal": sig_name, "width": len(c_bits),
                        "signal_width": len(c_bits_raw),
                        "upstream_cuts": sorted(cut_deps[cname]),
                        "auto_located": auto_mode,
                        "cegar_rounds": cegar_round + 1,
                        **local,
                    }
                    if up_guard is not None:
                        final_row["assumed_upstream_invariants"] = [nm for nm in used_names if nm in cut_invariants]
                    break

                # Obligation 2: Formally prove this cut's declared Assume-Guarantee `invariant`
                if final_row is not None and c.get("invariant"):
                    inv_expr = c["invariant"]
                    inv_rem = deadline - time.monotonic()
                    inv_status = "unknown"
                    inv_detail: dict = {}
                    if inv_rem > 0.3:
                        # Include current signal + any earlier sibling cut signals referenced by `inv_expr`
                        # that were NOT abstracted in `used_cand` (computed directly from the same `used_cand`!)
                        extra_targets = [Word(cname, c_bits_raw, False)]
                        used_name_set = set(used_names)
                        sibling_names: list[str] = []
                        for prev_nm, prev_sig in cut_sig_map.items():
                            if prev_nm not in used_name_set and prev_nm != cname and re.search(rf"\b{re.escape(prev_nm)}\b", inv_expr):
                                if prev_sig in named_wires:
                                    extra_targets.append(Word(prev_nm, list(named_wires[prev_sig]["bits"]), False))
                                    sibling_names.append(prev_nm)
                        try:
                            c_inv_cone = _build_free_cut_view(
                                cand_nl, extra_targets, used_cand,
                                tap_map=cand_tap_map, exact_consts=used_c_consts,
                                exact_aliases=used_c_aliases,
                            )
                            inv_bind = _resolve_ag_bindings(c_inv_cone, used_name_set)
                            if inv_bind is not None:
                                for tw in c_inv_cone.out_words:
                                    inv_bind[tw.name] = [(b, False) for b in tw.bits]
                                inv_pair = build_invariant_obligation_views(
                                    c_inv_cone, inv_expr, up_guard, inv_bind, min(inv_rem * 0.3, 8.0),
                                )
                                if inv_pair is not None:
                                    inv_lhs, inv_rhs = inv_pair
                                    inv_res = _prove_local_obligation(
                                        inv_lhs, inv_rhs, max(0.2, min(inv_rem, deadline - time.monotonic())),
                                        legal=legal, store=store, workdir=workdir,
                                    )
                                    inv_status = inv_res["status"]
                                    inv_detail = {"invariant_method": inv_res.get("method"), "invariant_seconds": round(inv_res.get("seconds", 0.0), 4)}
                                    if inv_res.get("counterexample"):
                                        inv_detail["invariant_counterexample"] = inv_res["counterexample"]
                                else:
                                    inv_detail["invariant_reason"] = "invariant predicate failed to elaborate"
                            else:
                                inv_detail["invariant_reason"] = "could not resolve upstream cut bindings for invariant"
                        except ValueError as exc:
                            inv_detail["invariant_reason"] = str(exc)[:300]
                        if sibling_names:
                            cut_deps.setdefault(cname, set()).update(sibling_names)
                            final_row["upstream_cuts"] = sorted(cut_deps[cname])
                    final_row["invariant"] = inv_expr
                    final_row["invariant_status"] = inv_status
                    final_row.update(inv_detail)
                    if inv_status != "proved":
                        unproved_invariants.add(cname)
                        if final_row["status"] == "proved":
                            final_row["equiv_status"] = "proved"
                            final_row["status"] = "invariant_refuted" if inv_status == "refuted" else "invariant_unproved"

                if final_row is not None:
                    cut_rows.append(final_row)
                if o_bits is None:
                    continue

                # Register non-trivial cut bits + formally proved constant bits + formally proved PI-alias bits
                o_drv_map = orig_work.driver_map()
                c_drv_map = cand_nl.driver_map()
                orig_const_existing = _merge_consts(active_orig_consts, registered_cuts)
                cand_const_existing = _merge_consts(active_cand_consts, registered_cuts)
                orig_alias_existing = _merge_aliases(active_orig_aliases, registered_cuts)
                cand_alias_existing = _merge_aliases(active_cand_aliases, registered_cuts)
                existing_o = set(orig_work.pis) | {b for _, bs in active_orig_cuts for b in bs}
                existing_o_raw = (
                    set(orig_work.pis)
                    | {orig_tap_map.get(b, b) for _, bs in active_orig_cuts for b in bs}
                    | set(orig_const_existing)
                    | set(orig_alias_existing)
                )
                existing_c = set(cand_nl.pis) | {b for _, bs in active_cand_cuts for b in bs}
                existing_c_raw = (
                    set(cand_nl.pis)
                    | {cand_tap_map.get(b, b) for _, bs in active_cand_cuts for b in bs}
                    | set(cand_const_existing)
                    | set(cand_alias_existing)
                )
                o_consts = {b for b in (orig_work.const0, orig_work.const1) if b is not None}
                c_consts = {b for b in (cand_nl.const0, cand_nl.const1) if b is not None}
                kept_o: list[int] = []
                kept_c: list[int] = []
                cut_o_consts: dict[int, int] = {}
                cut_c_consts: dict[int, int] = {}
                cut_o_aliases: dict[int, tuple[int, bool]] = {}
                cut_c_aliases: dict[int, tuple[int, bool]] = {}
                seen_o: set[int] = set()
                seen_o_raw: set[int] = set()
                seen_c: set[int] = set()
                seen_c_raw: set[int] = set()
                bit_descs: list[tuple] = []
                full_desc_ok = (len(o_bits) == len(c_bits_raw) == len(c_bits))

                def _sim_const_val(arr_map, nid) -> int | None:
                    if arr_map is None or tail_mask is None or nid not in arr_map:
                        return None
                    a = arr_map[nid].copy()
                    a[-1] &= tail_mask
                    if not np.any(a):
                        return 0
                    neg = arr_map[nid] ^ np.uint64(0xFFFFFFFFFFFFFFFF)
                    neg[-1] &= tail_mask
                    if not np.any(neg):
                        return 1
                    return None

                def _sim_is_const(arr_map, nid):
                    return _sim_const_val(arr_map, nid) is not None

                # Sound constant-bit & PI-alias promotion for formally proved cuts:
                # 1) Structural constants or buf/not PI aliases in either side are ALREADY proved equal to the other side.
                # 2) Gate-driven simulated-constant bits (e.g. wide-bus high bits on popcount trees) or
                #    simulated PI-alias bits (e.g. LSB(x*x) == x[0]) are promoted ONLY after a fresh formal proof
                #    that `cand_nl` drives them identically under the same upstream cuts/guard.
                proved_const_bits: dict[int, int] = {}
                proved_pi_bits: dict[int, tuple[str, int, bool]] = {}
                cut_proved_ok = (
                    final_row is not None
                    and final_row.get("status") == "proved"
                    and cname not in unproved_invariants
                )
                if cut_proved_ok:
                    cand_pi_sig: dict[bytes, tuple[str, int, int, bool]] = {}
                    if v_cand is not None and tail_mask is not None:
                        for (wn_p, bi_p), c_pi_n in c_pi_by_loc.items():
                            if c_pi_n in v_cand:
                                a_p = v_cand[c_pi_n].copy()
                                a_p[-1] &= tail_mask
                                cand_pi_sig[a_p.tobytes()] = (wn_p, bi_p, c_pi_n, False)
                                na_p = v_cand[c_pi_n] ^ np.uint64(0xFFFFFFFFFFFFFFFF)
                                na_p[-1] &= tail_mask
                                cand_pi_sig[na_p.tobytes()] = (wn_p, bi_p, c_pi_n, True)
                    verify_const_cands: list[tuple[int, int, int]] = []  # (bit_idx, cb, expected_val)
                    verify_pi_cands: list[tuple[int, int, str, int, int, bool]] = []  # (bit_idx, cb, wn, bi, c_pi_n, inv)
                    for bit_i, (ob, cb) in enumerate(zip(o_bits, c_bits)):
                        ob_raw = orig_tap_map.get(ob, ob)
                        cb_raw = cand_tap_map.get(cb, cb)
                        if cb in c_consts or cb_raw in c_consts or cb_raw not in cand_has_pi:
                            sval = _eval_structural_const(cand_nl, cb, c_drv_map)
                            if sval is not None:
                                proved_const_bits[bit_i] = sval
                                continue
                        if ob in o_consts or ob_raw in o_consts or ob_raw not in orig_has_pi:
                            sval = _eval_structural_const(orig_work, ob, o_drv_map)
                            if sval is not None:
                                proved_const_bits[bit_i] = sval
                                continue
                        sp_c = _strip_pi_alias(cb, c_drv_map, c_pi_loc)
                        if sp_c is not None and (sp_c[0], sp_c[1]) in o_pi_by_loc:
                            proved_pi_bits[bit_i] = sp_c
                            continue
                        sp_o = _strip_pi_alias(ob, o_drv_map, o_pi_loc)
                        if sp_o is not None and (sp_o[0], sp_o[1]) in c_pi_by_loc:
                            proved_pi_bits[bit_i] = sp_o
                            continue
                        if (
                            (ob_raw in o_drv_map and ob_raw not in existing_o_raw and ob_raw not in o_consts)
                            or (cb_raw in c_drv_map and cb_raw not in existing_c_raw and cb_raw not in c_consts)
                        ):
                            sc = _sim_const_val(v_cand, cb)
                            if sc is not None:
                                so_raw = _sim_const_val(v_orig, ob_raw)
                                if so_raw is None or (so_raw ^ int(ob in orig_tap_map)) == sc:
                                    verify_const_cands.append((bit_i, cb, sc))
                                continue
                            if cand_pi_sig and v_cand is not None and tail_mask is not None and cb in v_cand:
                                a_cb = v_cand[cb].copy()
                                a_cb[-1] &= tail_mask
                                hit_pi = cand_pi_sig.get(a_cb.tobytes())
                                if hit_pi is not None:
                                    wn_p, bi_p, c_pi_n, inv_p = hit_pi
                                    if (wn_p, bi_p) in o_pi_by_loc:
                                        ok_orig_sim = True
                                        o_pi_n = o_pi_by_loc[(wn_p, bi_p)]
                                        if v_orig is not None and ob_raw in v_orig and o_pi_n in v_orig:
                                            eff_inv = inv_p ^ bool(ob in orig_tap_map)
                                            diff_o = (v_orig[ob_raw] ^ v_orig[o_pi_n]).copy()
                                            if eff_inv:
                                                diff_o ^= np.uint64(0xFFFFFFFFFFFFFFFF)
                                            diff_o[-1] &= tail_mask
                                            ok_orig_sim = not np.any(diff_o)
                                        if ok_orig_sim:
                                            verify_pi_cands.append((bit_i, cb, wn_p, bi_p, c_pi_n, inv_p))
                    if (verify_const_cands or verify_pi_cands) and (deadline - time.monotonic()) > 0.5:
                        try:
                            from netx.circuit.netlist import Gate as _Gate
                            k_out_words = [Word(f"__kbit_{bit_i}", [cb_i], False) for bit_i, cb_i, _ in verify_const_cands]
                            k_out_words.extend(
                                Word(f"__pbit_{bit_i}", [cb_i], False) for bit_i, cb_i, _, _, _, _ in verify_pi_cands
                            )
                            c_k_view = _build_free_cut_view(
                                cand_nl, k_out_words, used_cand,
                                tap_map=cand_tap_map, exact_consts=used_c_consts,
                                exact_aliases=used_c_aliases,
                            )
                            kn_nets = c_k_view.n_nets
                            kc0 = c_k_view.const0
                            kc1 = c_k_view.const1
                            if kc0 is None:
                                kc0 = kn_nets
                                kn_nets += 1
                            if kc1 is None:
                                kc1 = kn_nets
                                kn_nets += 1
                            k_ref_gates: list = []
                            k_ref_words = [
                                Word(f"__kbit_{bit_i}", [kc1 if val_i else kc0], False)
                                for bit_i, _, val_i in verify_const_cands
                            ]
                            for bit_i, _, _, _, c_pi_n, inv_p in verify_pi_cands:
                                if inv_p:
                                    inv_n = kn_nets
                                    kn_nets += 1
                                    k_ref_gates.append(_Gate("not", inv_n, (c_pi_n,)))
                                    k_ref_words.append(Word(f"__pbit_{bit_i}", [inv_n], False))
                                else:
                                    k_ref_words.append(Word(f"__pbit_{bit_i}", [c_pi_n], False))
                            k_ref_bits = [w.bits[0] for w in k_ref_words]
                            k_ref_view = Netlist(
                                name="const_pi_ref",
                                n_nets=kn_nets,
                                net_names=dict(c_k_view.net_names),
                                gates=k_ref_gates,
                                pis=list(c_k_view.pis),
                                pos=k_ref_bits,
                                in_words=[Word(w.name, list(w.bits), True) for w in c_k_view.in_words],
                                out_words=k_ref_words,
                                const0=kc0,
                                const1=kc1,
                            )
                            k_lhs, k_rhs = c_k_view, k_ref_view
                            k_ok_gate = True
                            if up_guard is not None:
                                ag_set = set(used_names)
                                kb_l = _resolve_ag_bindings(c_k_view, ag_set)
                                kb_r = _resolve_ag_bindings(k_ref_view, ag_set)
                                g_to_k = min(max(0.3, (deadline - time.monotonic()) * 0.15), 4.0)
                                k_lhs = gate_view_by_predicate(c_k_view, up_guard, kb_l, g_to_k) if kb_l is not None else None
                                k_rhs = gate_view_by_predicate(k_ref_view, up_guard, kb_r, g_to_k) if kb_r is not None else None
                                k_ok_gate = k_lhs is not None and k_rhs is not None
                            if k_ok_gate and k_lhs is not None and k_rhs is not None:
                                k_budget = min(max(0.5, (deadline - time.monotonic()) * 0.1), 3.0)
                                k_res = _prove_local_obligation(
                                    k_lhs, k_rhs, k_budget, legal=legal, store=store, workdir=workdir,
                                )
                                if k_res.get("status") == "proved":
                                    for bit_i, _cb_i, val_i in verify_const_cands:
                                        proved_const_bits[bit_i] = val_i
                                    for bit_i, _cb_i, wn_p, bi_p, _cpi, inv_p in verify_pi_cands:
                                        proved_pi_bits[bit_i] = (wn_p, bi_p, inv_p)
                                elif isinstance(k_res.get("outputs"), list):
                                    by_po_k = {f"__kbit_{bit_i}": (bit_i, val_i) for bit_i, _, val_i in verify_const_cands}
                                    by_po_p = {
                                        f"__pbit_{bit_i}": (bit_i, wn_p, bi_p, inv_p)
                                        for bit_i, _, wn_p, bi_p, _, inv_p in verify_pi_cands
                                    }
                                    for row in k_res["outputs"]:
                                        if row.get("status") == "proved":
                                            po_nm = row.get("po")
                                            if po_nm in by_po_k:
                                                bi, vi = by_po_k[po_nm]
                                                proved_const_bits[bi] = vi
                                            elif po_nm in by_po_p:
                                                bi, wn_p, bi_p, inv_p = by_po_p[po_nm]
                                                proved_pi_bits[bi] = (wn_p, bi_p, inv_p)
                        except ValueError:
                            pass

                for bit_i, (ob, cb) in enumerate(zip(o_bits, c_bits)):
                    ob_raw = orig_tap_map.get(ob, ob)
                    cb_raw = cand_tap_map.get(cb, cb)
                    if bit_i in proved_const_bits:
                        pval = proved_const_bits[bit_i]
                        if ob_raw in o_drv_map and ob_raw not in existing_o_raw and ob_raw not in o_consts and ob_raw not in seen_o_raw:
                            cut_o_consts[ob_raw] = pval ^ int(ob in orig_tap_map)
                        if cb_raw in c_drv_map and cb_raw not in existing_c_raw and cb_raw not in c_consts and cb_raw not in seen_c_raw:
                            cut_c_consts[cb_raw] = pval ^ int(cb in cand_tap_map)
                        if full_desc_ok:
                            bit_descs.append(("const", pval))
                        continue
                    if bit_i in proved_pi_bits:
                        wn_p, bi_p, inv_p = proved_pi_bits[bit_i]
                        o_pi_n = o_pi_by_loc[(wn_p, bi_p)]
                        c_pi_n = c_pi_by_loc[(wn_p, bi_p)]
                        if ob_raw in o_drv_map and ob_raw not in existing_o_raw and ob_raw not in o_consts and ob_raw not in seen_o_raw:
                            cut_o_aliases[ob_raw] = (o_pi_n, bool(inv_p) ^ bool(ob in orig_tap_map))
                        if cb_raw in c_drv_map and cb_raw not in existing_c_raw and cb_raw not in c_consts and cb_raw not in seen_c_raw:
                            cut_c_aliases[cb_raw] = (c_pi_n, bool(inv_p) ^ bool(cb in cand_tap_map))
                        if full_desc_ok:
                            bit_descs.append(("pi", wn_p, bi_p, bool(inv_p)))
                        continue
                    if (
                        ob in existing_o or ob_raw in existing_o_raw or ob in o_consts or ob_raw in o_consts
                        or cb in existing_c or cb_raw in existing_c_raw or cb in c_consts or cb_raw in c_consts
                        or ob_raw not in o_drv_map or cb_raw not in c_drv_map
                        or ob in seen_o or ob_raw in seen_o_raw or cb in seen_c or cb_raw in seen_c_raw
                        or ob_raw not in orig_has_pi or cb_raw not in cand_has_pi
                        or _sim_is_const(v_cand, cb) or _sim_is_const(v_orig, ob_raw)
                    ):
                        if full_desc_ok:
                            if ob in o_pi_loc and cb in c_pi_loc and o_pi_loc[ob] == c_pi_loc[cb]:
                                bit_descs.append(("pi", o_pi_loc[ob][0], o_pi_loc[ob][1]))
                            elif ob == orig_work.const0 and cb == cand_nl.const0:
                                bit_descs.append(("const", 0))
                            elif ob == orig_work.const1 and cb == cand_nl.const1:
                                bit_descs.append(("const", 1))
                            elif ob in o_cut_loc and cb in c_cut_loc and o_cut_loc[ob] == c_cut_loc[cb]:
                                bit_descs.append(("cut", o_cut_loc[ob][0], o_cut_loc[ob][1]))
                            else:
                                full_desc_ok = False
                        continue
                    k_idx = len(kept_o)
                    kept_o.append(ob)
                    kept_c.append(cb)
                    seen_o.add(ob)
                    seen_o_raw.add(ob_raw)
                    seen_c.add(cb)
                    seen_c_raw.add(cb_raw)
                    o_cut_loc[ob] = (cname, k_idx)
                    c_cut_loc[cb] = (cname, k_idx)
                    if full_desc_ok:
                        bit_descs.append(("cut", cname, k_idx))
                if kept_o:
                    active_orig_cuts.append((cname, kept_o))
                    active_cand_cuts.append((cname, kept_c))
                    cut_sig_map[cname] = sig_name
                    if final_row is not None:
                        final_row["active_cut_bits"] = len(kept_o)
                if cut_o_consts:
                    active_orig_consts[cname] = cut_o_consts
                    if final_row is not None:
                        final_row["proved_const_bits"] = len(cut_o_consts)
                if cut_c_consts:
                    active_cand_consts[cname] = cut_c_consts
                if cut_o_aliases:
                    active_orig_aliases[cname] = cut_o_aliases
                    if final_row is not None:
                        final_row["proved_pi_bits"] = len(cut_o_aliases)
                if cut_c_aliases:
                    active_cand_aliases[cname] = cut_c_aliases
                if kept_o or cut_o_consts or cut_c_consts or cut_o_aliases or cut_c_aliases:
                    registered_cuts.append(cname)
                    cut_sig_map.setdefault(cname, sig_name)
                if full_desc_ok and len(bit_descs) == len(c_bits_raw):
                    cut_bit_descriptors[cname] = bit_descs
                    if c.get("invariant"):
                        cut_invariants[cname] = c["invariant"]
                elif c.get("invariant") and final_row is not None:
                    final_row["invariant_downstream_note"] = "cut matched partially or had unaligned constant/PI bits; invariant not exported downstream"

        # Final public-output residual check with all active cuts & Assume-Guarantee invariants
        all_cuts_proved = (
            bool(cut_rows)
            and len(cut_rows) == len(cuts_spec)
            and all(r["status"] == "proved" for r in cut_rows)
            and not unproved_invariants
        )
        rem = deadline - time.monotonic()
        po_deps: dict[str, set[str]] = {}
        residual_outputs: list[dict] = []
        if rem > 0.2 and (active_orig_cuts or active_orig_consts or active_orig_aliases):
            try:
                all_o_consts = _merge_consts(active_orig_consts, registered_cuts)
                all_c_consts = _merge_consts(active_cand_consts, registered_cuts)
                all_o_aliases = _merge_aliases(active_orig_aliases, registered_cuts)
                all_c_aliases = _merge_aliases(active_cand_aliases, registered_cuts)
                o_res = _build_free_cut_view(
                    orig_work, orig_work.out_words, active_orig_cuts,
                    tap_map=orig_tap_map, exact_consts=all_o_consts,
                    exact_aliases=all_o_aliases,
                )
                c_res = _build_free_cut_view(
                    cand_nl, cand_nl.out_words, active_cand_cuts,
                    tap_map=cand_tap_map, exact_consts=all_c_consts,
                    exact_aliases=all_c_aliases,
                )
                c_out_map = {w.name: w for w in c_res.out_words}
                active_cut_names = list(registered_cuts)
                res_guard = _active_guard_expr(active_cut_names)
                for w in o_res.out_words:
                    o_sup = o_res.support_pis(w.bits)
                    c_sup = c_res.support_pis(c_out_map[w.name].bits)
                    po_deps[w.name] = {
                        nm for (nm, ob), (_, cb) in zip(active_orig_cuts, active_cand_cuts)
                        if (set(ob) & o_sup) or (set(cb) & c_sup)
                    }
                    if all_o_consts or all_c_consts or all_o_aliases or all_c_aliases:
                        o_cone_n, _ = o_res.fanin_cone(w.bits)
                        c_cone_n, _ = c_res.fanin_cone(c_out_map[w.name].bits)
                        for nm in registered_cuts:
                            if (
                                (o_cone_n & active_orig_consts.get(nm, {}).keys())
                                or (c_cone_n & active_cand_consts.get(nm, {}).keys())
                                or (o_cone_n & active_orig_aliases.get(nm, {}).keys())
                                or (c_cone_n & active_cand_aliases.get(nm, {}).keys())
                            ):
                                po_deps[w.name].add(nm)
                    if res_guard is not None:
                        po_deps[w.name] |= {nm for nm in active_cut_names if nm in cut_invariants}

                o_res_check, c_res_check = o_res, c_res
                guard_failed = False
                if res_guard is not None:
                    ag_set = set(active_cut_names)
                    o_bind = _resolve_ag_bindings(o_res, ag_set)
                    c_bind = _resolve_ag_bindings(c_res, ag_set)
                    g_to = min(rem * 0.2, 8.0)
                    o_g = gate_view_by_predicate(o_res, res_guard, o_bind, g_to) if o_bind is not None else None
                    c_g = gate_view_by_predicate(c_res, res_guard, c_bind, g_to) if c_bind is not None else None
                    if o_g is None or c_g is None:
                        guard_failed = True
                    else:
                        o_res_check, c_res_check = o_g, c_g

                o_all_sup = o_res.support_pis(o_res.pos)
                c_all_sup = c_res.support_pis(c_res.pos)
                c_in_map = {w.name: w.bits for w in cand_nl.in_words}
                leaked_pis = {
                    w.name: len(set(w.bits) & o_all_sup)
                    for w in orig.in_words
                    if set(w.bits) & o_all_sup
                }
                # Extra PIs read by `o_res` but NOT by `c_res` signify synthesis bypass/carry-sharing
                # around the cut boundary (which no free-cut abstraction can disconnect).
                extra_orig_pis = {
                    w.name: sum(
                        1 for idx_b, ob in enumerate(w.bits)
                        if ob in o_all_sup and (w.name not in c_in_map or idx_b >= len(c_in_map[w.name]) or c_in_map[w.name][idx_b] not in c_all_sup)
                    )
                    for w in orig.in_words
                }
                extra_orig_pis = {k: v for k, v in extra_orig_pis.items() if v > 0}
                free_rem = rem
                if not all_cuts_proved and len(orig.gates) >= 10_000:
                    # Overall verdict cannot become `proved` while upstream cuts remain unproved/refuted;
                    # keep Assume-and-Continue residual telemetry tightly bounded so the caller gets
                    # cut counterexamples/hints immediately instead of burning hundreds of seconds.
                    any_cut_refuted = any(r.get("status") in ("refuted", "invariant_refuted") for r in cut_rows)
                    free_rem = min(rem, 3.0 if any_cut_refuted else 15.0)
                elif (
                    all_cuts_proved
                    and not guard_failed
                    and residual_split is None
                    and extra_orig_pis
                    and len(o_res.gates) > 200
                ):
                    # Preserve budget for same-cone cut-stitching whenever synthesis leaked PIs past proved cuts,
                    # even if upstream cuts already removed >50% of original gates (e.g. hyp after sq_a/sq_b/sum).
                    free_rem = min(rem * 0.35, 10.0)

                if guard_failed:
                    res_check = {"status": "unknown", "method": "residual", "reason": "residual Assume-Guarantee guard failed to elaborate"}
                elif residual_split is not None:
                    res_check = _execute_split(o_res_check, c_res_check, residual_split, free_rem, legal=legal, store=store)
                else:
                    res_check = _prove_local_obligation(
                        o_res_check, c_res_check, free_rem, legal=legal, store=store, workdir=workdir,
                        cand_named_wires=named_wires if res_guard is None else None,
                    )
                if res_check["status"] == "proved":
                    residual_outputs = [{"po": w.name, "width": w.width, "status": "proved", "method": res_check["method"]} for w in orig.out_words]
                else:
                    res_check = dict(res_check, residual_orig_gates=len(o_res.gates), residual_leaked_orig_pis=leaked_pis)
                    stitch_proved = False
                    stitch_rem = deadline - time.monotonic()
                    has_sca_cut = any("sca" in str(r.get("method", "")).lower() for r in cut_rows)
                    if has_sca_cut and len(orig.gates) > 50_000:
                        # Avoid burning the entire proof budget re-stitching massive algebraic/multiplier
                        # cones back into monolithic bit-level CEC.
                        stitch_rem = min(stitch_rem, 20.0)
                    if all_cuts_proved and (extra_orig_pis or res_check["status"] == "refuted") and stitch_rem > 0.5:
                        try:
                            stitched = _build_stitched_residual_view(orig_work, c_res, active_orig_cuts)
                            stitch_res = _prove_local_obligation(
                                orig, stitched, stitch_rem, legal=legal, store=store, workdir=workdir
                            )
                            res_check["stitched_fallback"] = stitch_res
                            if stitch_res["status"] == "proved":
                                stitch_proved = True
                                stitch_method = f"same-cone-cut-stitching({stitch_res['method']})"
                                res_check["free_cut_status"] = res_check.get("status")
                                for stale_k in ("failing_outputs", "counterexample", "reason", "note"):
                                    res_check.pop(stale_k, None)
                                res_check["status"] = "proved"
                                res_check["method"] = stitch_method
                                residual_outputs = [
                                    {"po": w.name, "width": w.width, "status": "proved", "method": stitch_method}
                                    for w in orig.out_words
                                ]
                        except ValueError as exc:
                            res_check["stitched_fallback"] = {"status": "unknown", "reason": str(exc)[:300]}
                    if not stitch_proved:
                        if res_check["status"] == "refuted":
                            res_check["note"] = (
                                "Residual disagreed under upstream cuts (may be unreachable or missing a cut invariant); "
                                "inspect residual_leaked_orig_pis or add cut `invariant` predicates."
                            )
                        residual_outputs = [{"po": w.name, "width": w.width, "status": "unknown", "method": res_check.get("method", "residual"), "reason": res_check.get("reason")} for w in orig.out_words]
                report["residual_check"] = res_check
            except ValueError as exc:
                residual_outputs = [{"po": w.name, "width": w.width, "status": "unknown", "reason": str(exc)[:300]} for w in orig.out_words]
        else:
            residual_outputs = [{"po": w.name, "width": w.width, "status": "unknown", "reason": "no valid cuts or deadline"} for w in orig.out_words]

    dep_graph = _brugger_dependency_graph(cut_rows, residual_outputs, cut_deps, po_deps)
    report["cuts"] = cut_rows
    report["dependency_graph"] = dep_graph
    if unproved_invariants:
        report["unproved_invariants"] = sorted(unproved_invariants)

    all_res_proved = bool(residual_outputs) and all(r["status"] == "proved" for r in residual_outputs)
    if all_cuts_proved and all_res_proved and time.monotonic() < deadline:
        report["status"] = "proved"
        report["outputs"] = residual_outputs
    else:
        asme = set(dep_graph["unproved_cuts_asme"]) | set(unproved_invariants)
        final_outs = []
        for r in residual_outputs:
            tainted = bool(po_deps.get(r["po"], set()) & asme)
            if r["status"] == "proved" and not tainted and not asme:
                final_outs.append(r)
            else:
                final_outs.append({
                    "po": r["po"], "width": r["width"], "status": "unknown",
                    "residual_proved_assuming_asme": r["status"] == "proved",
                    "tainted_by_asme": sorted(po_deps.get(r["po"], set()) & asme),
                })
        report["outputs"] = final_outs
        report["reason"] = (
            f"cuts proved {len(dep_graph['proved_cuts_just'])}/{len(cuts_spec)}; "
            f"residual={'proved' if all_res_proved else 'unknown'}; Q_P={dep_graph['proof_quality_qp']}"
        )
    report["seconds"] = round(time.monotonic() - started, 4)
    return report


def _parse_control_bits(in_words: list[Word], controls: list[str]) -> list[tuple[str, int]]:
    """Parse control spec items (`word`, `word[i]`, or `word[hi:lo]`) into `(word_name, bit_idx)`."""
    by_name = {w.name: w for w in in_words}
    bits: list[tuple[str, int]] = []
    seen = set()
    for item in controls:
        m_rng = re.fullmatch(r"([A-Za-z_$][\w$]*)\[(\d+):(\d+)\]", item.strip())
        m_bit = re.fullmatch(r"([A-Za-z_$][\w$]*)\[(\d+)\]", item.strip())
        if m_rng:
            nm, hi, lo = m_rng.group(1), int(m_rng.group(2)), int(m_rng.group(3))
            if nm not in by_name or hi < lo or hi >= by_name[nm].width:
                raise ValueError(f"invalid control slice {item!r}")
            for i in range(lo, hi + 1):
                if (nm, i) not in seen:
                    seen.add((nm, i)); bits.append((nm, i))
        elif m_bit:
            nm, idx = m_bit.group(1), int(m_bit.group(2))
            if nm not in by_name or idx >= by_name[nm].width:
                raise ValueError(f"invalid control bit {item!r}")
            if (nm, idx) not in seen:
                seen.add((nm, idx)); bits.append((nm, idx))
        else:
            nm = item.strip()
            if nm not in by_name:
                raise ValueError(f"unknown control input {item!r}")
            for i in range(by_name[nm].width):
                if (nm, i) not in seen:
                    seen.add((nm, i)); bits.append((nm, i))
    return bits


def _cofactor_bits_netlist(nl: Netlist, assigned: dict[tuple[str, int], int]) -> Netlist:
    """Exact bit-level cofactor of a complete multi-output Netlist."""
    bit_values: dict[int, int] = {}
    rem_words: list[Word] = []
    for w in nl.in_words:
        kept = []
        for i, b in enumerate(w.bits):
            if (w.name, i) in assigned:
                bit_values[b] = assigned[(w.name, i)]
            else:
                kept.append(b)
        if kept:
            rem_words.append(Word(w.name, kept, True))
    all_out = Word("__all_po", [b for w in nl.out_words for b in w.bits], False)
    folded, folded_out = _fold_circuit(nl, all_out, bit_values, rem_words)
    out_words = []
    pos = 0
    for w in nl.out_words:
        out_words.append(Word(w.name, folded_out.bits[pos : pos + w.width], False))
        pos += w.width
    folded.out_words = out_words
    folded.pos = list(folded_out.bits)
    return folded


def _project_legal_for_split(
    orig_in_words: list[Word],
    assigned: dict[tuple[str, int], int],
    legal: dict[str, list[int]] | None,
) -> dict[str, list[int]] | None:
    """Filter and project `legal` onto remaining un-assigned bit positions of a split leaf.

    Returns:
      - `None` if ANY legal-constrained word has zero values compatible with `assigned`
        (the cofactor leaf is unreachable under `legal` and vacuously holds).
      - A projected `dict[str, list[int]]` whose keys are ONLY remaining words that
        are still genuinely restricted after bit compaction, with exact compacted
        values matching the remaining bit widths.
    """
    if not legal:
        return {}
    projected: dict[str, list[int]] = {}
    for w in orig_in_words:
        if w.name not in legal:
            continue
        fixed_bits = [(i, assigned[(w.name, i)]) for i in range(w.width) if (w.name, i) in assigned]
        kept_bits = [i for i in range(w.width) if (w.name, i) not in assigned]
        surviving = [
            v for v in legal[w.name]
            if all(((v >> i) & 1) == bv for i, bv in fixed_bits)
        ]
        if not surviving:
            return None
        if kept_bits:
            compacted = sorted({
                sum(((v >> orig_i) & 1) << new_i for new_i, orig_i in enumerate(kept_bits))
                for v in surviving
            })
            if len(compacted) < (1 << len(kept_bits)):
                projected[w.name] = compacted
    return projected


def _confirm_split_cex(
    orig: Netlist,
    cand: Netlist,
    full_cex: dict[str, int],
    legal: dict[str, list[int]] | None,
) -> bool:
    """Verify a lifted split CEX obeys `legal` and genuinely disagrees on `orig` vs `cand`."""
    for nm, allowed in (legal or {}).items():
        if nm in full_cex and full_cex[nm] not in allowed:
            return False
    in_vals = {w.name: [int(full_cex.get(w.name, 0))] for w in orig.in_words}
    vo = sim_netlist(orig, in_vals, 1, prefer_native=False)
    vc = sim_netlist(cand, in_vals, 1, prefer_native=False)
    c_outs = {w.name: w for w in cand.out_words}
    for w in orig.out_words:
        cw = c_outs.get(w.name)
        if cw is None or cw.width != w.width:
            return False
        for bo, bc in zip(w.bits, cw.bits):
            if (int(vo[bo][0]) & 1) != (int(vc[bc][0]) & 1):
                return True
    return False


def _build_split_wrapper_verilog(
    cand_verilog: str,
    orig_in_words: list[Word],
    orig_out_words: list[Word],
    assigned: dict[tuple[str, int], int],
) -> str | None:
    """Wrap `cand_verilog` (`module top`) with constant control bits fixed per `assigned`.

    The wrapper's remaining input ports match `_cofactor_bits_netlist(orig, assigned).in_words`
    bit-for-bit so `auto_poly_sca_prove` can algebraically prove arithmetic split branches.
    """
    inner = re.sub(r"\bmodule\s+top\b", "module _netx_split_inner", cand_verilog, count=1)
    if inner == cand_verilog:
        return None
    port_names: list[str] = []
    decls: list[str] = []
    wires: list[str] = []
    conns: list[str] = []
    for w in orig_in_words:
        kept = [i for i in range(w.width) if (w.name, i) not in assigned]
        if kept:
            port_names.append(w.name)
            if len(kept) == 1:
                decls.append(f"  input {w.name};")
            else:
                decls.append(f"  input [{len(kept) - 1}:0] {w.name};")
        wn = f"__netx_in_{w.name}"
        if w.width == 1:
            wires.append(f"  wire {wn};")
            val = assigned.get((w.name, 0))
            rhs = f"1'b{val}" if val is not None else w.name
            wires.append(f"  assign {wn} = {rhs};")
        else:
            wires.append(f"  wire [{w.width - 1}:0] {wn};")
            pos_map = {orig_i: new_i for new_i, orig_i in enumerate(kept)}
            msb_to_lsb = []
            for i in range(w.width - 1, -1, -1):
                if (w.name, i) in assigned:
                    msb_to_lsb.append(f"1'b{assigned[(w.name, i)]}")
                elif len(kept) == 1:
                    msb_to_lsb.append(w.name)
                else:
                    msb_to_lsb.append(f"{w.name}[{pos_map[i]}]")
            wires.append(f"  assign {wn} = {{{', '.join(msb_to_lsb)}}};")
        conns.append(f".{w.name}({wn})")
    for ow in orig_out_words:
        port_names.append(ow.name)
        if ow.width == 1:
            decls.append(f"  output {ow.name};")
        else:
            decls.append(f"  output [{ow.width - 1}:0] {ow.name};")
        conns.append(f".{ow.name}({ow.name})")
    wrapper = (
        f"\nmodule top({', '.join(port_names)});\n"
        + "\n".join(decls)
        + "\n"
        + "\n".join(wires)
        + f"\n  _netx_split_inner __u_split({', '.join(conns)});\n"
        + "endmodule\n"
    )
    return inner + "\n" + wrapper


def _prove_split_leaf_sca(
    o_cf: Netlist,
    c_cf: Netlist,
    orig: Netlist,
    assigned: dict[tuple[str, int], int],
    cand_verilog: str,
    timeout: float,
    workdir: Path,
) -> dict | None:
    """Sound SCA proof of one control-cofactor leaf when collapsing controls exposes polynomial RTL.

    Independently certifies BOTH:
      1) `o_cf == poly(wrap_v)` via `auto_poly_sca_prove` (Arisca / shifted-poly), AND
      2) `c_cf == wrap_v` via fast structural ABC CEC (or `auto_poly_sca_prove(c_cf, wrap_v)`),
    so the wrapper is purely an untrusted bridge with zero soundness assumption.
    """
    from .kernel import auto_poly_sca_prove
    from .rtl_text import lower_text

    if timeout <= 0.8:
        return None
    started = time.monotonic()
    deadline = started + timeout
    wrap_v = _build_split_wrapper_verilog(cand_verilog, orig.in_words, orig.out_words, assigned)
    if wrap_v is None:
        return None
    # 1. Prove orig cofactor against wrapper's exact polynomial
    o_sca = auto_poly_sca_prove(o_cf, wrap_v, max(0.3, (deadline - time.monotonic()) * 0.70), workdir=workdir, cand=c_cf)
    if o_sca is None or o_sca.get("status") != "proved":
        return None
    rem = deadline - time.monotonic()
    if rem <= 0.2:
        return None
    # 2. Independently bind wrapper to c_cf (usually <0.05s via ABC CEC structural hashing!)
    with tempfile.TemporaryDirectory(prefix="netx-split-bind-", dir=str(workdir)) as td:
        bdir = Path(td)
        try:
            wrap_aig = bdir / "wrap.aig"
            ccf_aig = bdir / "ccf.aig"
            lower_text(wrap_v, wrap_aig, min(rem * 0.5, 8.0))
            c_in_map = {w.name: w for w in c_cf.in_words}
            c_out_map = {w.name: w for w in c_cf.out_words}
            aligned_c_ins = [c_in_map[w.name] for w in o_cf.in_words]
            aligned_c_outs = [c_out_map[w.name] for w in o_cf.out_words]
            sca.write_named_aig(c_cf, aligned_c_ins, aligned_c_outs, ccf_aig)
            st, _ = _abc_cec(str(ccf_aig), str(wrap_aig), min(max(0.2, deadline - time.monotonic()), 6.0))
            if st == "equiv" and time.monotonic() < deadline:
                return {"status": "proved", "method": "split-leaf-auto-poly-sca", "seconds": time.monotonic() - started}
        except Exception:
            pass
    rem2 = deadline - time.monotonic()
    if rem2 > 0.5:
        c_sca = auto_poly_sca_prove(c_cf, wrap_v, rem2, workdir=workdir)
        if c_sca is not None and c_sca.get("status") == "proved" and time.monotonic() < deadline:
            return {"status": "proved", "method": "split-leaf-auto-poly-sca(both)", "seconds": time.monotonic() - started}
    return None


def _execute_split(
    orig: Netlist,
    cand: Netlist,
    split_spec: dict,
    timeout: float,
    *,
    cand_verilog: str | None = None,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    skip_whole_omp: bool = False,
) -> dict:
    """Exhaustive bit/word cofactor partition with single-process batched ABC + SIMD EPS."""
    started = time.monotonic()
    deadline = started + timeout
    ctrl_bits = _parse_control_bits(orig.in_words, split_spec["controls"])
    max_cases = min(int(split_spec.get("max_cases", 256)), 1024)
    if not ctrl_bits or (1 << len(ctrl_bits)) > max_cases:
        return {
            "status": "unknown",
            "method": "exhaustive-control-split",
            "reason": f"control bit count {len(ctrl_bits)} exceeds max_cases {max_cases}",
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
        }
    total = 1 << len(ctrl_bits)
    # Fast-path: when splitting a large (>=5000-gate) 25..32-PI unconstrained circuit into >=64 cases,
    # partition-pruned OpenMP SIMD exhaustive simulation closes all 2^I inputs directly.
    total_pi_bits = sum(w.width for w in orig.in_words)
    omp_top_reason: str | None = None
    if (
        not skip_whole_omp
        and not legal
        and len(orig.gates) >= 5000
        and total >= 64
        and 25 <= total_pi_bits <= 32
        and timeout >= 8.0
    ):
        from .omp_eps import omp_eps_prove_pair

        omp_res = omp_eps_prove_pair(orig, cand, min(timeout * 0.40, 30.0))
        if omp_res.get("status") == "proved" and time.monotonic() < deadline:
            return {
                "status": "proved",
                "method": omp_res["method"],
                "planned_cases": total,
                "proved_cases": total,
                "eps_proved_cases": total,
                "planned_patterns": omp_res.get("planned_patterns"),
                "covered_patterns": omp_res.get("covered_patterns"),
                "outputs": [
                    {"po": w.name, "width": w.width, "status": "proved", "method": omp_res["method"]}
                    for w in orig.out_words
                ],
                "seconds": round(time.monotonic() - started, 4),
            }
        if omp_res.get("status") == "refuted" and omp_res.get("counterexample"):
            fset = set(omp_res.get("failing_outputs") or [])
            return {
                "status": "refuted",
                "method": omp_res["method"],
                "planned_cases": total,
                "counterexample": omp_res["counterexample"],
                "outputs": [
                    {"po": w.name, "width": w.width, "status": "refuted" if w.name in fset else "unknown"}
                    for w in orig.out_words
                ],
                "seconds": round(time.monotonic() - started, 4),
            }
        if omp_res.get("reason") and "toolchain unavailable" in str(omp_res["reason"]).lower():
            omp_top_reason = str(omp_res["reason"])
    proved_cofactors: dict[tuple[str, str, tuple], int] = {}
    proved_cases = 0
    reused_cases = 0
    unreachable_cases = 0
    batched_proved_cases = 0
    eps_proved_cases = 0
    local_proved_methods: dict[str, int] = {}
    abc_batches_run = 0
    skip_abc_batches = False
    straggler = None
    cex_found = None
    batch_size = 32

    with tempfile.TemporaryDirectory(prefix="netx-split-batch-") as td:
        root = Path(td)
        for batch_start in range(0, total, batch_size):
            rem = deadline - time.monotonic()
            if rem <= 0.15:
                straggler = {"case_index": batch_start, "reason": "deadline"}
                break

            abc_batch: list[tuple[int, Path, Path]] = []
            batch_meta: dict[int, tuple[dict, Netlist, Netlist, str, str, tuple, str | None]] = {}
            fallback_cases: list[tuple[int, dict, Netlist, Netlist, str, str, dict[str, list[int]], tuple]] = []
            batch_abc_proved = 0
            batch_eps_proved = 0

            for case_idx in range(batch_start, min(total, batch_start + batch_size)):
                rem = deadline - time.monotonic()
                if rem <= 0.15:
                    straggler = {"case_index": case_idx, "reason": "deadline"}
                    break
                assigned = {cb: (case_idx >> i) & 1 for i, cb in enumerate(ctrl_bits)}
                leaf_legal = _project_legal_for_split(orig.in_words, assigned, legal)
                if leaf_legal is None:
                    proved_cases += 1
                    unreachable_cases += 1
                    continue
                leaf_legal_key = tuple(sorted((k, tuple(v)) for k, v in leaf_legal.items()))

                o_cf = _cofactor_bits_netlist(orig, assigned)
                c_cf = _cofactor_bits_netlist(cand, assigned)
                c_out_map = {w.name: w for w in c_cf.out_words}
                aligned_c_outs = [c_out_map[w.name] for w in o_cf.out_words]
                o_sha = canonical_outputs_digest(o_cf, o_cf.out_words)
                c_sha = canonical_outputs_digest(c_cf, aligned_c_outs)
                if (o_sha, c_sha, leaf_legal_key) in proved_cofactors:
                    proved_cases += 1
                    reused_cases += 1
                    continue
                ckey = (
                    store.cert_key(o_sha, c_sha, leaf_legal, scope="cut")
                    if (store is not None and store._db_path is not None)
                    else None
                )
                if ckey is not None and store.get_proved_cert(ckey) is not None:
                    proved_cofactors[(o_sha, c_sha, leaf_legal_key)] = case_idx
                    proved_cases += 1
                    reused_cases += 1
                    continue

                # Fast L0 simulation filter under exact projected legal domain
                sim = multi_density_sim_refute(o_cf, c_cf, legal=leaf_legal, n_random=32, max_cexs=1)
                if sim["status"] == "cex":
                    lifted = _lift_split_cex(orig, assigned, sim["cexs"][0]["inputs"])
                    if _confirm_split_cex(orig, cand, lifted, legal):
                        cex_found = lifted
                        break

                # Inline fast compacted NativeCircuit EPS for <=16-bit cofactors (works with projected legal!)
                if len(o_cf.pis) <= 16:
                    eps = eps_prove_pair(o_cf, c_cf, min(rem, 1.5), legal=leaf_legal, max_bits=16)
                    if eps["status"] == "proved" and time.monotonic() < deadline:
                        proved_cofactors[(o_sha, c_sha, leaf_legal_key)] = case_idx
                        if ckey is not None:
                            store.put_proved_cert(ckey, "split-inline-eps")
                        proved_cases += 1
                        eps_proved_cases += 1
                        continue
                    if eps["status"] == "refuted":
                        lifted = _lift_split_cex(orig, assigned, eps.get("counterexample"))
                        if _confirm_split_cex(orig, cand, lifted, legal):
                            cex_found = lifted
                            break

                if not leaf_legal and not skip_abc_batches:
                    # Arithmetic split fast-path: if candidate RTL contains `*`, try SCA first on
                    # the cofactor leaf before queuing a slow bit-blasted ABC CEC batch!
                    if (
                        cand_verilog is not None
                        and "*" in cand_verilog
                        and rem > 1.2
                        and not abc_batch
                    ):
                        sca_fast = _prove_split_leaf_sca(
                            o_cf, c_cf, orig, assigned, cand_verilog, min(rem * 0.4, 8.0), root
                        )
                        if sca_fast is not None and sca_fast.get("status") == "proved":
                            proved_cofactors[(o_sha, c_sha, leaf_legal_key)] = case_idx
                            if ckey is not None:
                                store.put_proved_cert(ckey, sca_fast["method"])
                            proved_cases += 1
                            continue
                    oa = root / f"o_{case_idx}.aig"
                    ca = root / f"c_{case_idx}.aig"
                    try:
                        c_in_map = {w.name: w for w in c_cf.in_words}
                        aligned_c_ins = [c_in_map[w.name] for w in o_cf.in_words]
                        sca.write_named_aig(o_cf, o_cf.in_words, o_cf.out_words, oa)
                        sca.write_named_aig(c_cf, aligned_c_ins, aligned_c_outs, ca)
                        abc_batch.append((case_idx, oa, ca))
                        batch_meta[case_idx] = (assigned, o_cf, c_cf, o_sha, c_sha, leaf_legal_key, ckey)
                        continue
                    except (OSError, ValueError, KeyError):
                        pass
                fallback_cases.append((case_idx, assigned, o_cf, c_cf, o_sha, c_sha, leaf_legal, leaf_legal_key))

            if cex_found is not None or straggler is not None:
                break

            # Execute ONE single `yosys-abc` subprocess for the entire cofactor batch!
            if abc_batch:
                rem = deadline - time.monotonic()
                per_case_t = max(1.0, min(4.0, rem / max(1, total - proved_cases) * 2.0))
                batch_to = min(rem, max(2.0, per_case_t * len(abc_batch)))
                abc_batches_run += 1
                batch_res = _run_abc_split_batch(abc_batch, per_case_t, batch_to)
                for case_idx, oa, ca in abc_batch:
                    oa.unlink(missing_ok=True)
                    ca.unlink(missing_ok=True)
                    assigned, o_cf, c_cf, o_sha, c_sha, leaf_legal_key, ckey = batch_meta[case_idx]
                    st, seg = batch_res.get(case_idx, ("unknown", ""))
                    if st == "equiv" and time.monotonic() < deadline:
                        proved_cofactors[(o_sha, c_sha, leaf_legal_key)] = case_idx
                        if ckey is not None:
                            store.put_proved_cert(ckey, "split-batched-abc-cec")
                        proved_cases += 1
                        batched_proved_cases += 1
                        batch_abc_proved += 1
                    elif st == "cex":
                        sub_cex = _parse_cex(seg, o_cf.in_words)
                        if sub_cex is not None:
                            lifted = _lift_split_cex(orig, assigned, sub_cex)
                            if _confirm_split_cex(orig, cand, lifted, legal):
                                cex_found = lifted
                                break
                        fallback_cases.append((case_idx, assigned, o_cf, c_cf, o_sha, c_sha, {}, leaf_legal_key))
                    else:
                        fallback_cases.append((case_idx, assigned, o_cf, c_cf, o_sha, c_sha, {}, leaf_legal_key))
                if cex_found is not None:
                    break

            # Full local obligation fallback (NativeCircuit EPS up to 24-bit / &dc2 / ordered CEC) for stragglers
            for case_idx, assigned, o_cf, c_cf, o_sha, c_sha, leaf_legal, leaf_legal_key in fallback_cases:
                if (o_sha, c_sha, leaf_legal_key) in proved_cofactors:
                    proved_cases += 1
                    reused_cases += 1
                    continue
                rem = deadline - time.monotonic()
                if rem <= 0.15:
                    straggler = {"case_index": case_idx, "reason": "deadline"}
                    break
                leaf_budget = min(rem, max(2.0, rem / max(1, total - proved_cases) * 2.5))
                res = None
                if cand_verilog is not None and not leaf_legal and leaf_budget > 1.0:
                    sca_leaf = _prove_split_leaf_sca(
                        o_cf, c_cf, orig, assigned, cand_verilog, min(leaf_budget * 0.65, 15.0), root
                    )
                    if sca_leaf is not None and sca_leaf.get("status") == "proved":
                        res = sca_leaf
                        if ckey := (
                            store.cert_key(o_sha, c_sha, leaf_legal, scope="cut")
                            if (store is not None and store._db_path is not None)
                            else None
                        ):
                            store.put_proved_cert(ckey, sca_leaf["method"])
                if res is None:
                    rem_after_sca = max(0.2, min(deadline - time.monotonic(), leaf_budget))
                    res = _prove_local_obligation(o_cf, c_cf, rem_after_sca, legal=leaf_legal, store=store, workdir=root)
                if res["status"] == "proved":
                    proved_cofactors[(o_sha, c_sha, leaf_legal_key)] = case_idx
                    proved_cases += 1
                    rmeth = str(res.get("method") or "local-unknown")
                    local_proved_methods[rmeth] = local_proved_methods.get(rmeth, 0) + 1
                    if rmeth == "local-eps" or "omp-simd-exhaustive" in rmeth or "exhaustive-aig" in rmeth:
                        eps_proved_cases += 1
                        batch_eps_proved += 1
                elif res["status"] == "refuted":
                    lifted = _lift_split_cex(orig, assigned, res.get("counterexample"))
                    if _confirm_split_cex(orig, cand, lifted, legal):
                        cex_found = lifted
                        break
                    straggler = {
                        "case_index": case_idx,
                        "assignment": {f"{w}[{i}]": v for (w, i), v in assigned.items()},
                        "reason": "lifted counterexample failed original replay",
                    }
                    break
                else:
                    straggler = {
                        "case_index": case_idx,
                        "assignment": {f"{w}[{i}]": v for (w, i), v in assigned.items()},
                        "reason": res.get("reason", "leaf undecided"),
                    }
                    break
            if cex_found is not None or straggler is not None:
                break
            if len(abc_batch) >= 16 and batch_abc_proved == 0 and batch_eps_proved >= 16:
                skip_abc_batches = True

    if cex_found is not None:
        return {
            "status": "refuted",
            "method": "exhaustive-control-split",
            "planned_cases": total,
            "proved_cases": proved_cases,
            "unreachable_cases": unreachable_cases,
            "abc_batches_run": abc_batches_run,
            "counterexample": cex_found,
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
    if proved_cases == total and time.monotonic() < deadline:
        proved_out = {
            "status": "proved",
            "method": "exhaustive-control-split",
            "planned_cases": total,
            "proved_cases": proved_cases,
            "reused_cases": reused_cases,
            "unreachable_cases": unreachable_cases,
            "batched_proved_cases": batched_proved_cases,
            "eps_proved_cases": eps_proved_cases,
            "abc_batches_run": abc_batches_run,
            "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "exhaustive-control-split"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
        if local_proved_methods:
            proved_out["local_proved_methods"] = local_proved_methods
        return proved_out
    unk_out = {
        "status": "unknown",
        "method": "exhaustive-control-split",
        "planned_cases": total,
        "proved_cases": proved_cases,
        "reused_cases": reused_cases,
        "batched_proved_cases": batched_proved_cases,
        "eps_proved_cases": eps_proved_cases,
        "abc_batches_run": abc_batches_run,
        "straggler": straggler,
        "reason": f"split proved {proved_cases}/{total} cases",
        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
        "seconds": round(time.monotonic() - started, 4),
    }
    if local_proved_methods:
        unk_out["local_proved_methods"] = local_proved_methods
    if omp_top_reason:
        unk_out["omp_eps_reason"] = omp_top_reason
    return unk_out


def execute_strategy(
    orig: Netlist,
    cand: Netlist,
    cand_verilog: str,
    orig_aig: Path | None,
    cand_aig: Path | None,
    strategy: dict,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    skip_whole_omp: bool = False,
) -> dict:
    """Execute one untrusted `netx.proof_strategy.v1` object with strict independent certification."""
    validate_strategy(strategy)
    if "cuts" in strategy:
        return _execute_cuts(
            orig, cand_verilog, strategy["cuts"], timeout,
            legal=legal, store=store, residual_split=strategy.get("split"),
        )
    if "split" in strategy:
        return _execute_split(
            orig, cand, strategy["split"], timeout,
            cand_verilog=cand_verilog, legal=legal, store=store,
            skip_whole_omp=skip_whole_omp,
        )
    bridge = strategy["bridge"]
    if "reverse_deltas_b64" in bridge:
        return _execute_bridge_chain(
            orig, cand, cand_verilog, orig_aig, cand_aig, bridge, timeout, execute_strategy,
            legal=legal, store=store,
        )
    return _execute_single_bridge(
        orig, cand, cand_verilog, orig_aig, cand_aig, strategy, timeout, execute_strategy,
        legal=legal, store=store,
    )
