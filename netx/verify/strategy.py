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

import json
import math
import re
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from netx.circuit.netlist import Gate, Netlist, Word
from netx.circuit.sim import pack_word_values, simulate
from . import arith, sca
from .bridge import (
    MAX_BRIDGE_STEPS as _MAX_BRIDGE_STEPS,
    bitwuzla_rtl_equiv as _bitwuzla_rtl_equiv,
    bridge_leg_count,
    decode_reverse_delta_chain,
    encode_reverse_delta_chain,
    execute_bridge_chain as _execute_bridge_chain,
    execute_single_bridge as _execute_single_bridge,
)
from .cache import VerifyStore, canonical_cone_digest
from .cec import ABC, YOSYS, _parse_cex, _to_aig, netlist_to_verilog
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
    validate_predicate_expr,
)
from .kernel import (
    adaptive_cec_prove,
    eps_prove_pair,
    generate_multi_density_patterns,
    multi_density_sim_refute,
)
from .rtl_text import validate_text
from .telemetry import (
    _yosys_mod_to_netlist,
    elaborate_cut_aiger,
    elaborate_named_gates,
    elaborate_word_frontier_gates,
)
from .word_frontier import auto_word_frontier_cec


STRATEGY_SCHEMA = {
    "type": "object",
    "properties": {
        "cuts": {
            "type": "array",
            "minItems": 1,
            "maxItems": 128,
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 256},
                    "candidate_signal": {"type": "string", "minLength": 1, "maxLength": 256},
                    "original_nets": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 512,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    },
                    "inputs": {
                        "type": "array",
                        "maxItems": 64,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    },
                    "spec": {"type": "string", "minLength": 1, "maxLength": 65536},
                    "invariant": {"type": "string", "minLength": 1, "maxLength": 16384},
                    "signed": {
                        "type": "array",
                        "maxItems": 64,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    },
                },
                "required": ["candidate_signal"],
                "additionalProperties": False,
            },
        },
        "split": {
            "type": "object",
            "properties": {
                "controls": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {"type": "string", "minLength": 1, "maxLength": 256},
                },
                "max_cases": {"type": "integer", "minimum": 2, "maximum": 1024},
            },
            "required": ["controls"],
            "additionalProperties": False,
        },
        "bridge": {
            "type": "object",
            "properties": {
                "verilog": {"type": "string", "minLength": 1, "maxLength": 2000000},
                "reverse_deltas_b64": {"type": "string", "minLength": 1, "maxLength": 950000},
                "steps": {"type": "integer", "minimum": 1, "maximum": 64},
                "strategy": {"type": "object"},
            },
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


def validate_strategy(strategy: dict) -> dict:
    if not isinstance(strategy, dict) or not strategy:
        raise ValueError("strategy must be a non-empty JSON object")
    unknown = set(strategy) - {"cuts", "split", "bridge"}
    if unknown:
        raise ValueError(f"unsupported strategy keys: {sorted(unknown)}")
    keys = {k for k in ("cuts", "split", "bridge") if k in strategy}
    if keys not in ({"cuts"}, {"split"}, {"bridge"}, {"cuts", "split"}):
        raise ValueError("specify cuts, split, bridge, or cuts+split (nest inside bridge.strategy to compose with bridge)")
    if "cuts" in strategy:
        cuts = strategy["cuts"]
        if not isinstance(cuts, list) or not 1 <= len(cuts) <= 128:
            raise ValueError("strategy.cuts must contain 1..128 cut entries")
        seen_names = set()
        for idx, c in enumerate(cuts):
            if not isinstance(c, dict) or not isinstance(c.get("candidate_signal"), str) or not c["candidate_signal"]:
                raise ValueError(f"cut[{idx}] requires non-empty string candidate_signal")
            if "invariant" in c and c["invariant"] is not None:
                validate_predicate_expr(c["invariant"])
            nm = c.get("name") or c["candidate_signal"]
            if nm in seen_names:
                raise ValueError(f"duplicate cut name: {nm}")
            seen_names.add(nm)
    if "split" in strategy:
        sp = strategy["split"]
        if not isinstance(sp, dict) or not isinstance(sp.get("controls"), list) or not sp["controls"]:
            raise ValueError("strategy.split requires non-empty controls list")
    if "bridge" in strategy:
        br = strategy["bridge"]
        if not isinstance(br, dict):
            raise ValueError("strategy.bridge must be a JSON object")
        has_v = isinstance(br.get("verilog"), str) and bool(br["verilog"])
        has_d = isinstance(br.get("reverse_deltas_b64"), str) and bool(br["reverse_deltas_b64"])
        if has_v == has_d:
            raise ValueError("strategy.bridge requires exactly one of 'verilog' or 'reverse_deltas_b64'")
        if has_v:
            validate_text(br["verilog"])
        else:
            if len(br["reverse_deltas_b64"]) > 950_000:
                raise ValueError("strategy.bridge.reverse_deltas_b64 exceeds 950000 bytes")
            steps = br.get("steps")
            if steps is not None and (type(steps) is not int or not 1 <= steps <= _MAX_BRIDGE_STEPS):
                raise ValueError(f"strategy.bridge.steps must be 1..{_MAX_BRIDGE_STEPS}")
        if "strategy" in br and br["strategy"] is not None:
            validate_strategy(br["strategy"])
    return strategy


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
    clone: bool = True,
) -> Netlist:
    """Build a sound combinational subgraph where `active_cuts` bits become fresh independent PIs.

    Every gate driving a cut bit is disconnected in this local view so downstream
    equivalence holds for ALL 2^k values of the cut buses (universal free-cut abstraction).
    When a cut bit `tap` is an inverted tap of an internal net `raw` (`tap = not(raw)`),
    we cut `raw` from its upstream fanin and drive `raw = not(tap)` where `tap` is the free PI!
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

    # Direct post-order topological DFS from target_words stopping at cut bits (or their raw inverted nets).
    # O(|local cone|) instead of O(|whole netlist|) and includes non-PO inverted taps!
    drv = nl.driver_map()
    local_gates: list = []
    # Emit `raw = not(free_pi)` first so all downstream readers of `raw` see the free cut PI (inverted)!
    inv_needed: set[int] = set()
    state: dict[int, int] = {}  # 0 unvisited, 1 active, 2 done
    for root in (b for w in target_words for b in w.bits):
        if root in raw_to_inv_pi:
            inv_needed.add(root)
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
                    elif state.get(inp, 0) == 0 and inp not in cut_stop_set and inp in drv:
                        stack.append(inp)
            else:
                stack.pop()
                state[b] = 2
                local_gates.append(drv[b])

    if inv_needed:
        inv_gates = [Gate("not", raw, (raw_to_inv_pi[raw],)) for raw in sorted(inv_needed)]
        local_gates = inv_gates + local_gates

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
        n_nets=nl.n_nets,
        net_names=dict(nl.net_names),
        gates=local_gates,
        pis=pis,
        pos=pos,
        in_words=in_words,
        out_words=[Word(w.name, list(w.bits), False) for w in target_words],
        const0=nl.const0,
        const1=nl.const1,
    )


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
    o_matched: list[int] = []
    c_matched: list[int] = []
    chosen_triples: list[tuple[int, int, bool]] = []
    non_pi_hits = 0
    for cb in cand_bits:
        if cb not in v_cand:
            if not allow_partial:
                return None
            continue
        a = v_cand[cb].copy()
        a[-1] &= tail_mask
        raw_hits = orig_sig.get(a.tobytes()) or []
        hits = _dedup_not_buf(raw_hits, orig_drv) if raw_hits else []
        if len(hits) > 1:
            hits = sorted(
                hits,
                key=lambda h: (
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


def _elaborate_word_json(cand_verilog: str, timeout: float, top: str = "top") -> dict | None:
    """Fast word-level Yosys JSON elaboration (no techmap/aigmap) for PolynomialRTL cut checks."""
    if timeout <= 0.2:
        return None
    with tempfile.TemporaryDirectory(prefix="netx-word-cut-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        tail = f"hierarchy -check -top {top}; proc -norom; flatten -noscopeinfo; opt_expr; opt_clean -purge; setattr -unset src; write_json word.json"
        for flag in ("-sv -icells", "-icells"):
            try:
                r = subprocess.run(
                    [YOSYS, "-Q", "-q", "-p", f"read_verilog {flag} candidate.v; {tail}"],
                    cwd=root, capture_output=True, text=True, timeout=timeout,
                )
                if r.returncode == 0 and (root / "word.json").is_file():
                    data = json.loads((root / "word.json").read_bytes())
                    mod = data.get("modules", {}).get(top)
                    if mod is not None:
                        return mod
                if "syntax error" not in (r.stderr + r.stdout) and "unexpected TOK_" not in (r.stderr + r.stdout):
                    break
            except (OSError, ValueError, subprocess.SubprocessError):
                break
    return None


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
        actual = {k: v % mod_val for k, v in normal.wire(target_bits, width).items() if v % mod_val}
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


def _prove_local_obligation(
    orig_view: Netlist,
    cand_view: Netlist,
    timeout: float,
    *,
    spec_expr: str | None = None,
    signed_inputs: list[str] | None = None,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    workdir: Path | None = None,
    cand_word_mod: dict | None = None,
    cand_signal: str | None = None,
    upstream_cut_signals: dict[str, str] | None = None,
) -> dict:
    """Prove one local cut or residual obligation using the Unified Minimal Kernel."""
    started = time.monotonic()
    deadline = started + timeout

    def left() -> float:
        return deadline - time.monotonic()

    # 1. Incremental cone-hash certificate cache check (only for single-word or full outputs)
    all_o_bits = [b for w in orig_view.out_words for b in w.bits]
    all_c_bits = [b for w in cand_view.out_words for b in w.bits]
    o_sha = canonical_cone_digest(orig_view, all_o_bits)
    c_sha = canonical_cone_digest(cand_view, all_c_bits)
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

    # 3. L1 Complete-Domain EPS when support PIs <= 24 (fast in local obligations!)
    sup_o = orig_view.support_pis(all_o_bits)
    sup_c = cand_view.support_pis(all_c_bits)
    used_names = (
        {w.name for w in orig_view.in_words if set(w.bits) & sup_o}
        | {w.name for w in cand_view.in_words if set(w.bits) & sup_c}
    )
    used_in = [w for w in orig_view.in_words if w.name in used_names]
    eps_bit_cap = 24 if left() >= 12.0 else 22
    if sum(w.width for w in used_in) <= eps_bit_cap and not legal and left() > 0.3:
        c_in_map = {w.name: w for w in cand_view.in_words}
        c_used = [c_in_map[w.name] for w in used_in]
        sub_o = Netlist(orig_view.name, orig_view.n_nets, dict(orig_view.net_names),
                        orig_view.fanin_cone(all_o_bits)[1], [b for w in used_in for b in w.bits],
                        all_o_bits, used_in, orig_view.out_words, orig_view.const0, orig_view.const1)
        sub_c = Netlist(cand_view.name, cand_view.n_nets, dict(cand_view.net_names),
                        cand_view.fanin_cone(all_c_bits)[1], [b for w in c_used for b in w.bits],
                        all_c_bits, c_used, cand_view.out_words, cand_view.const0, cand_view.const1)
        eps_cap_s = min(left(), 25.0 if sum(w.width for w in used_in) > 22 else 5.0)
        eps = eps_prove_pair(sub_o, sub_c, eps_cap_s, max_bits=eps_bit_cap)
        if eps["status"] == "proved" and left() > 0:
            if ckey is not None:
                store.put_proved_cert(ckey, "local-eps")
            return {"status": "proved", "method": "local-eps", "seconds": time.monotonic() - started}
        if eps["status"] == "refuted":
            return {"status": "refuted", "method": "local-eps", "counterexample": eps["counterexample"], "seconds": time.monotonic() - started}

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
            m_o = sca.prove(o_sub, o_sub.out_words[0], expr, s_set, t_side, str(workdir) if workdir else None)
            if m_o is not None and left() > 0.1:
                if cand_poly_ok:
                    m_c = "PolynomialRTL"
                else:
                    m_c = sca.prove(cand_view, cand_view.out_words[0], expr, s_set, left(), str(workdir) if workdir else None)
                if m_c is not None and left() > 0:
                    method = f"local-sca({m_o}/{m_c})"
                    if ckey is not None:
                        store.put_proved_cert(ckey, method)
                    return {"status": "proved", "method": method, "seconds": time.monotonic() - started}
        except Exception:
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
                        sw = next(w for w in side_nl.in_words if w.name == target_w.name)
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

    # 5. L3 Adaptive CEC (direct + &dc2 + Disch'07 per-output)
    if left() <= 0.15:
        return {"status": "unknown", "method": "local-deadline", "reason": "deadline", "seconds": time.monotonic() - started}

    with tempfile.TemporaryDirectory(prefix="netx-local-cec-", dir=str(workdir) if workdir else None) as td:
        root = Path(td)
        oa, ca = root / "orig.aig", root / "cand.aig"
        try:
            # Direct pure-Python binary AIGER export (zero Yosys round-trip — ~50-200x faster!)
            if not legal:
                sca.write_named_aig(orig_view, orig_view.in_words, orig_view.out_words, oa)
                sca.write_named_aig(cand_view, cand_view.in_words, cand_view.out_words, ca)
            else:
                (root / "orig.v").write_text(netlist_to_verilog(orig_view, orig_view.out_words, "top"))
                (root / "cand.v").write_text(netlist_to_verilog(cand_view, cand_view.out_words, "top"))
                t_low = min(left() * 0.4, 15.0)
                _to_aig(str(root / "orig.v"), str(oa), "top", max(0.5, t_low))
                _to_aig(str(root / "cand.v"), str(ca), "top", max(0.5, min(left() * 0.5, 15.0)))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            return {"status": "unknown", "method": "local-aig-export", "reason": str(exc)[:300], "seconds": time.monotonic() - started}

        res = adaptive_cec_prove(
            orig_view, cand_view, oa, ca, max(0.1, left()),
            legal=legal, store=store, deadline_monotonic=deadline,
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
        return {"status": "unknown", "method": f"local-{res['method']}", "reason": "local obligation undecided", "seconds": time.monotonic() - started}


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
        r = subprocess.run(
            [ABC, "-c", script],
            capture_output=True, text=True, timeout=batch_timeout,
        )
        combined = (r.stdout or "") + "\n" + (r.stderr or "")
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode(errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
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
    elab_budget = min(max(timeout * 0.50, min(max(0.5, timeout - 0.5), 15.0)), 90.0)
    cand_nl = None
    named_wires: dict[str, dict] = {}
    cand_tap_map: dict[int, int] = {}

    cut_aig = elaborate_cut_aiger(
        cand_verilog, elab_budget,
        orig_out_names=orig_out_names,
        keep_wires=req_sigs,
        preserve_boundary=prefer_boundary,
    )
    if cut_aig is not None:
        cand_nl, named_wires, cand_tap_map = cut_aig
    if cand_nl is None:
        fb_rem = max(0.3, min(deadline - time.monotonic() - 0.3, elab_budget))
        mod = None
        if prefer_boundary:
            mod = elaborate_word_frontier_gates(cand_verilog, fb_rem, keep_wires=req_sigs)
            if mod is not None:
                parsed_chk = _yosys_mod_to_netlist(mod)
                if parsed_chk is None or not all(s in parsed_chk[1] for s in req_sigs):
                    mod = None
        if mod is None:
            fb_rem2 = max(0.3, min(deadline - time.monotonic() - 0.3, elab_budget))
            mod = elaborate_named_gates(cand_verilog, fb_rem2, keep_src=False)
        if mod is None:
            report["reason"] = "could not elaborate named internal wires from candidate RTL"
            return report
        parsed = _yosys_mod_to_netlist(mod)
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

        def _s(nl, extra_pos=()):
            pv = {}
            for w in nl.in_words:
                pv.update(pack_word_values(w, in_vals[w.name], n_lanes))
            if extra_pos:
                nl = Netlist(nl.name, nl.n_nets, nl.net_names, nl.gates, nl.pis,
                             list(dict.fromkeys(list(nl.pos) + list(extra_pos))),
                             nl.in_words, nl.out_words, nl.const0, nl.const1)
            return simulate(nl, pv, n_lanes)

        v_orig = _s(orig)
        v_cand = _s(cand_nl, all_cut_cbits)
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
    if need_auto:
        sim_pats = generate_multi_density_patterns(orig.in_words, legal=legal, n_random=384, seed=27182)
        all_cut_cbits = [b for c in cuts_spec if c["candidate_signal"] in named_wires for b in named_wires[c["candidate_signal"]]["bits"]]
        _rebuild_sim_signatures()

    orig_work = Netlist(
        orig.name, orig.n_nets, dict(orig.net_names), list(orig.gates),
        list(orig.pis), list(orig.pos), list(orig.in_words), list(orig.out_words),
        orig.const0, orig.const1,
    )
    orig_tap_map: dict[int, int] = {}

    cand_word_mod = _elaborate_word_json(cand_verilog, min(timeout * 0.20, 8.0)) if any(c.get("spec") for c in cuts_spec) else None
    cut_sig_map: dict[str, str] = {}

    # Exact Assume-Guarantee state: full-width bit descriptors + declared invariants
    o_pi_loc = {b: (w.name, i) for w in orig_work.in_words for i, b in enumerate(w.bits)}
    c_pi_loc = {b: (w.name, i) for w in cand_nl.in_words for i, b in enumerate(w.bits)}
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
                    resolved.append((w.bits[item[2]], False))
                elif kind == "const":
                    cn = c1 if item[1] else c0
                    if cn is None:
                        ok_d = False
                        break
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
    cut_deps: dict[str, set[str]] = {}
    cut_rows: list[dict] = []
    n_obligations = len(cuts_spec) + 1

    with tempfile.TemporaryDirectory(prefix="netx-cuts-") as td:
        workdir = Path(td)
        for idx, c in enumerate(cuts_spec):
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
            else:
                used_orig = list(active_orig_cuts)
                used_cand = list(active_cand_cuts)
            used_names = [nm for nm, _ in used_cand]
            up_guard = _active_guard_expr(used_names)

            o_bits = None
            c_bits = c_bits_raw
            final_row = None
            for cegar_round in range(max_cegar):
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
                    break
                try:
                    o_view = _build_free_cut_view(orig_work, [Word(cname, o_bits, False)], used_orig, tap_map=orig_tap_map)
                    c_view = _build_free_cut_view(cand_nl, [Word(cname, c_bits, False)], used_cand, tap_map=cand_tap_map)
                    o_sup = o_view.support_pis(o_bits)
                    c_sup = c_view.support_pis(c_bits)
                    cut_deps[cname] = {
                        nm for (nm, ob), (_, cb) in zip(used_orig, used_cand)
                        if (set(ob) & o_sup) or (set(cb) & c_sup)
                    }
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

                    per_ob = max(1.0, rem / max(1, n_obligations - idx))
                    up_sigs = {nm: cut_sig_map[nm] for nm, _ in used_cand if nm in cut_sig_map}
                    local = _prove_local_obligation(
                        o_check, c_check, min(rem, per_ob * 1.4),
                        spec_expr=c.get("spec") if up_guard is None else None,
                        signed_inputs=c.get("signed"),
                        legal=legal, store=store, workdir=workdir,
                        cand_word_mod=cand_word_mod, cand_signal=sig_name,
                        upstream_cut_signals=up_sigs,
                    )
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
                except ValueError as exc:
                    final_row = {"name": cname, "signal": sig_name, "width": len(c_bits), "status": "unknown", "reason": str(exc)[:300]}
                    o_bits = None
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
                        c_inv_cone = _build_free_cut_view(cand_nl, extra_targets, used_cand, tap_map=cand_tap_map)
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

            # Register non-trivial cut bits + exact full-width bit descriptors for downstream cuts/invariants
            o_drv_map = orig_work.driver_map()
            c_drv_map = cand_nl.driver_map()
            existing_o = set(orig_work.pis) | {b for _, bs in active_orig_cuts for b in bs}
            existing_o_raw = set(orig_work.pis) | {orig_tap_map.get(b, b) for _, bs in active_orig_cuts for b in bs}
            existing_c = set(cand_nl.pis) | {b for _, bs in active_cand_cuts for b in bs}
            existing_c_raw = set(cand_nl.pis) | {cand_tap_map.get(b, b) for _, bs in active_cand_cuts for b in bs}
            o_consts = {b for b in (orig_work.const0, orig_work.const1) if b is not None}
            c_consts = {b for b in (cand_nl.const0, cand_nl.const1) if b is not None}
            kept_o: list[int] = []
            kept_c: list[int] = []
            seen_o: set[int] = set()
            seen_o_raw: set[int] = set()
            seen_c: set[int] = set()
            seen_c_raw: set[int] = set()
            bit_descs: list[tuple] = []
            full_desc_ok = (len(o_bits) == len(c_bits_raw) == len(c_bits))

            def _sim_is_const(arr_map, nid):
                if arr_map is None or tail_mask is None or nid not in arr_map:
                    return False
                a = arr_map[nid].copy()
                a[-1] &= tail_mask
                if not np.any(a):
                    return True
                neg = arr_map[nid] ^ np.uint64(0xFFFFFFFFFFFFFFFF)
                neg[-1] &= tail_mask
                return not np.any(neg)

            for ob, cb in zip(o_bits, c_bits):
                ob_raw = orig_tap_map.get(ob, ob)
                cb_raw = cand_tap_map.get(cb, cb)
                if (
                    ob in existing_o or ob_raw in existing_o_raw or ob in o_consts or ob_raw in o_consts
                    or cb in existing_c or cb_raw in existing_c_raw or cb in c_consts or cb_raw in c_consts
                    or ob_raw not in o_drv_map or cb_raw not in c_drv_map
                    or ob in seen_o or ob_raw in seen_o_raw or cb in seen_c or cb_raw in seen_c_raw
                    or not orig_work.support_pis([ob_raw]) or not cand_nl.support_pis([cb_raw])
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
            if full_desc_ok and len(bit_descs) == len(c_bits_raw):
                cut_bit_descriptors[cname] = bit_descs
                if c.get("invariant"):
                    cut_invariants[cname] = c["invariant"]
            elif c.get("invariant") and final_row is not None:
                final_row["invariant_downstream_note"] = "cut matched partially or had unaligned constant/PI bits; invariant not exported downstream"

        # Final public-output residual check with all active cuts & Assume-Guarantee invariants
        rem = deadline - time.monotonic()
        po_deps: dict[str, set[str]] = {}
        residual_outputs: list[dict] = []
        if rem > 0.2 and active_orig_cuts:
            try:
                o_res = _build_free_cut_view(orig_work, orig_work.out_words, active_orig_cuts, tap_map=orig_tap_map)
                c_res = _build_free_cut_view(cand_nl, cand_nl.out_words, active_cand_cuts, tap_map=cand_tap_map)
                c_out_map = {w.name: w for w in c_res.out_words}
                active_cut_names = [nm for nm, _ in active_cand_cuts]
                res_guard = _active_guard_expr(active_cut_names)
                for w in o_res.out_words:
                    o_sup = o_res.support_pis(w.bits)
                    c_sup = c_res.support_pis(c_out_map[w.name].bits)
                    po_deps[w.name] = {
                        nm for (nm, ob), (_, cb) in zip(active_orig_cuts, active_cand_cuts)
                        if (set(ob) & o_sup) or (set(cb) & c_sup)
                    }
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

                if guard_failed:
                    res_check = {"status": "unknown", "method": "residual", "reason": "residual Assume-Guarantee guard failed to elaborate"}
                elif residual_split is not None:
                    res_check = _execute_split(o_res_check, c_res_check, residual_split, rem, legal=legal, store=store)
                else:
                    res_check = _prove_local_obligation(
                        o_res_check, c_res_check, rem, legal=legal, store=store, workdir=workdir
                    )
                if res_check["status"] == "proved":
                    residual_outputs = [{"po": w.name, "width": w.width, "status": "proved", "method": res_check["method"]} for w in orig.out_words]
                else:
                    o_all_sup = o_res.support_pis(o_res.pos)
                    leaked_pis = {
                        w.name: len(set(w.bits) & o_all_sup)
                        for w in orig.in_words
                        if set(w.bits) & o_all_sup
                    }
                    res_check = dict(res_check, residual_orig_gates=len(o_res.gates), residual_leaked_orig_pis=leaked_pis)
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

    all_cuts_proved = (
        bool(cut_rows)
        and len(cut_rows) == len(cuts_spec)
        and all(r["status"] == "proved" for r in cut_rows)
        and not unproved_invariants
    )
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


def _execute_split(
    orig: Netlist,
    cand: Netlist,
    split_spec: dict,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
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
    proved_cofactors: dict[tuple[str, str], int] = {}
    proved_cases = 0
    reused_cases = 0
    batched_proved_cases = 0
    eps_proved_cases = 0
    abc_batches_run = 0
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
            batch_meta: dict[int, tuple[dict, Netlist, Netlist, str, str, str | None]] = {}
            fallback_cases: list[tuple[int, dict, Netlist, Netlist, str, str]] = []

            for case_idx in range(batch_start, min(total, batch_start + batch_size)):
                rem = deadline - time.monotonic()
                if rem <= 0.15:
                    straggler = {"case_index": case_idx, "reason": "deadline"}
                    break
                assigned = {cb: (case_idx >> i) & 1 for i, cb in enumerate(ctrl_bits)}
                o_cf = _cofactor_bits_netlist(orig, assigned)
                c_cf = _cofactor_bits_netlist(cand, assigned)
                o_sha = canonical_cone_digest(o_cf, o_cf.pos)
                c_sha = canonical_cone_digest(c_cf, c_cf.pos)
                if (o_sha, c_sha) in proved_cofactors:
                    proved_cases += 1
                    reused_cases += 1
                    continue
                ckey = store.cert_key(o_sha, c_sha, legal, scope="cut") if (store is not None and store._db_path is not None) else None
                if ckey is not None and store.get_proved_cert(ckey) is not None:
                    proved_cofactors[(o_sha, c_sha)] = case_idx
                    proved_cases += 1
                    reused_cases += 1
                    continue

                # Fast L0 simulation filter
                sim = multi_density_sim_refute(o_cf, c_cf, legal=legal, n_random=32, max_cexs=1)
                if sim["status"] == "cex":
                    cex_found = _lift_split_cex(orig, assigned, sim["cexs"][0]["inputs"])
                    break

                # Inline fast compacted NativeCircuit EPS for <=16-bit cofactors (1-5ms per case)
                if not legal and len(o_cf.pis) <= 16:
                    eps = eps_prove_pair(o_cf, c_cf, min(rem, 1.5), max_bits=16)
                    if eps["status"] == "proved" and time.monotonic() < deadline:
                        proved_cofactors[(o_sha, c_sha)] = case_idx
                        if ckey is not None:
                            store.put_proved_cert(ckey, "split-inline-eps")
                        proved_cases += 1
                        eps_proved_cases += 1
                        continue
                    if eps["status"] == "refuted":
                        cex_found = _lift_split_cex(orig, assigned, eps.get("counterexample"))
                        break

                if not legal:
                    oa = root / f"o_{case_idx}.aig"
                    ca = root / f"c_{case_idx}.aig"
                    try:
                        sca.write_named_aig(o_cf, o_cf.in_words, o_cf.out_words, oa)
                        sca.write_named_aig(c_cf, c_cf.in_words, c_cf.out_words, ca)
                        abc_batch.append((case_idx, oa, ca))
                        batch_meta[case_idx] = (assigned, o_cf, c_cf, o_sha, c_sha, ckey)
                        continue
                    except (OSError, ValueError):
                        pass
                fallback_cases.append((case_idx, assigned, o_cf, c_cf, o_sha, c_sha))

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
                    assigned, o_cf, c_cf, o_sha, c_sha, ckey = batch_meta[case_idx]
                    st, seg = batch_res.get(case_idx, ("unknown", ""))
                    if st == "equiv" and time.monotonic() < deadline:
                        proved_cofactors[(o_sha, c_sha)] = case_idx
                        if ckey is not None:
                            store.put_proved_cert(ckey, "split-batched-abc-cec")
                        proved_cases += 1
                        batched_proved_cases += 1
                    elif st == "cex":
                        sub_cex = _parse_cex(seg, o_cf.in_words)
                        if sub_cex is not None:
                            cex_found = _lift_split_cex(orig, assigned, sub_cex)
                            break
                        fallback_cases.append((case_idx, assigned, o_cf, c_cf, o_sha, c_sha))
                    else:
                        fallback_cases.append((case_idx, assigned, o_cf, c_cf, o_sha, c_sha))
                if cex_found is not None:
                    break

            # Full local obligation fallback (NativeCircuit EPS up to 24-bit / &dc2 / ordered CEC) for stragglers
            for case_idx, assigned, o_cf, c_cf, o_sha, c_sha in fallback_cases:
                if (o_sha, c_sha) in proved_cofactors:
                    proved_cases += 1
                    reused_cases += 1
                    continue
                rem = deadline - time.monotonic()
                if rem <= 0.15:
                    straggler = {"case_index": case_idx, "reason": "deadline"}
                    break
                leaf_budget = min(rem, max(2.0, rem / max(1, total - proved_cases) * 2.5))
                res = _prove_local_obligation(o_cf, c_cf, leaf_budget, legal=legal, store=store, workdir=root)
                if res["status"] == "proved":
                    proved_cofactors[(o_sha, c_sha)] = case_idx
                    proved_cases += 1
                elif res["status"] == "refuted":
                    cex_found = _lift_split_cex(orig, assigned, res.get("counterexample"))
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

    if cex_found is not None:
        return {
            "status": "refuted",
            "method": "exhaustive-control-split",
            "planned_cases": total,
            "proved_cases": proved_cases,
            "abc_batches_run": abc_batches_run,
            "counterexample": cex_found,
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
    if proved_cases == total and time.monotonic() < deadline:
        return {
            "status": "proved",
            "method": "exhaustive-control-split",
            "planned_cases": total,
            "proved_cases": proved_cases,
            "reused_cases": reused_cases,
            "batched_proved_cases": batched_proved_cases,
            "eps_proved_cases": eps_proved_cases,
            "abc_batches_run": abc_batches_run,
            "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "exhaustive-control-split"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
    return {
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
) -> dict:
    """Execute one untrusted `netx.proof_strategy.v1` object with strict independent certification."""
    validate_strategy(strategy)
    if "cuts" in strategy:
        return _execute_cuts(
            orig, cand_verilog, strategy["cuts"], timeout,
            legal=legal, store=store, residual_split=strategy.get("split"),
        )
    if "split" in strategy:
        return _execute_split(orig, cand, strategy["split"], timeout, legal=legal, store=store)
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
