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

import base64
from concurrent.futures import ThreadPoolExecutor
import difflib
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zlib
from pathlib import Path

import numpy as np

from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Gate, Netlist, Word
from netx.circuit.sim import pack_word_values, simulate
from . import arith, sca
from .cache import VerifyStore, canonical_cone_digest
from .cec import ABC, YOSYS, _abc_cec, _parse_cex, _to_aig, netlist_to_verilog
from .cofactor import _fold_circuit
from .kernel import (
    adaptive_cec_prove,
    auto_poly_sca_prove,
    eps_prove_pair,
    generate_multi_density_patterns,
    multi_density_sim_refute,
)
from .rtl_text import lower_text, validate_text
from .telemetry import _yosys_mod_to_netlist, elaborate_named_gates, elaborate_word_frontier_gates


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


_MAX_BRIDGE_STEPS = 64
_MAX_BRIDGE_DELTA_ZLIB_BYTES = 16_000_000
_MAX_BRIDGE_TOTAL_RTL_BYTES = 32_000_000


def encode_reverse_delta_chain(intermediates: list[str], final_verilog: str) -> dict:
    """Encode an ordered intermediate bridge chain `[V_0, ..., V_{k-1}]` backwards from `final_verilog`.

    Returns `{"reverse_deltas_b64": ..., "steps": len(intermediates)}` with 100% lossless line-level
    reconstruction. Each intermediate stays untrusted and is validated + proved fresh during replay.
    """
    if not intermediates or len(intermediates) > _MAX_BRIDGE_STEPS:
        raise ValueError(f"bridge chain requires 1..{_MAX_BRIDGE_STEPS} intermediate RTLs")
    full = list(intermediates) + [final_verilog]
    deltas: list[list] = []
    for i in range(len(full) - 1, 0, -1):
        a = full[i].splitlines(keepends=True)
        b = full[i - 1].splitlines(keepends=True)
        ops = []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            if tag == "delete":
                ops.append(["d", i1, i2])
            elif tag == "insert":
                ops.append(["i", i1, "".join(b[j1:j2])])
            elif tag == "replace":
                ops.append(["r", i1, i2, "".join(b[j1:j2])])
        deltas.append(ops)
    raw = json.dumps(deltas, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.b64encode(zlib.compress(raw, level=9)).decode("ascii")
    return {"reverse_deltas_b64": b64, "steps": len(intermediates)}


def decode_reverse_delta_chain(b64_payload: str, final_verilog: str) -> list[str]:
    """Safely reconstruct `[V_0, ..., V_{k-1}]` backwards from `final_verilog` with strict zip-bomb bounds."""
    if not isinstance(b64_payload, str) or not 1 <= len(b64_payload) <= 950_000:
        raise ValueError("invalid reverse_deltas_b64 payload size")
    try:
        comp = base64.b64decode(b64_payload.encode("ascii"), validate=True)
        decomp = zlib.decompressobj()
        raw = decomp.decompress(comp, _MAX_BRIDGE_DELTA_ZLIB_BYTES + 1)
        if len(raw) > _MAX_BRIDGE_DELTA_ZLIB_BYTES or decomp.unconsumed_tail:
            raise ValueError("bridge delta payload exceeds decompressed size bound")
        deltas = json.loads(raw.decode("utf-8"))
    except (ValueError, zlib.error, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid bridge delta encoding: {exc}") from exc
    if not isinstance(deltas, list) or not 1 <= len(deltas) <= _MAX_BRIDGE_STEPS:
        raise ValueError(f"bridge delta chain must have 1..{_MAX_BRIDGE_STEPS} steps")

    reconstructed_rev: list[str] = []
    cur = final_verilog
    total_bytes = 0
    for step_idx, ops in enumerate(deltas):
        if not isinstance(ops, list):
            raise ValueError(f"bridge delta step {step_idx} must be a list")
        lines = cur.splitlines(keepends=True)
        out: list[str] = []
        pos = 0
        for op in ops:
            if not isinstance(op, list) or not op:
                raise ValueError("malformed bridge delta opcode")
            kind = op[0]
            if kind == "d" and len(op) == 3 and isinstance(op[1], int) and isinstance(op[2], int):
                i1, i2 = op[1], op[2]
                if i1 < pos or i2 < i1 or i2 > len(lines):
                    raise ValueError("bridge delete indices out of range")
                out.extend(lines[pos:i1])
                pos = i2
            elif kind == "i" and len(op) == 3 and isinstance(op[1], int) and isinstance(op[2], str):
                i1 = op[1]
                if i1 < pos or i1 > len(lines):
                    raise ValueError("bridge insert index out of range")
                out.extend(lines[pos:i1])
                out.append(op[2])
                pos = i1
            elif kind == "r" and len(op) == 4 and isinstance(op[1], int) and isinstance(op[2], int) and isinstance(op[3], str):
                i1, i2 = op[1], op[2]
                if i1 < pos or i2 < i1 or i2 > len(lines):
                    raise ValueError("bridge replace indices out of range")
                out.extend(lines[pos:i1])
                out.append(op[3])
                pos = i2
            else:
                raise ValueError("unsupported bridge delta opcode")
        out.extend(lines[pos:])
        cur = "".join(out)
        validate_text(cur)
        total_bytes += len(cur.encode("utf-8"))
        if total_bytes > _MAX_BRIDGE_TOTAL_RTL_BYTES:
            raise ValueError("reconstructed bridge chain exceeds total size bound")
        reconstructed_rev.append(cur)
    reconstructed_rev.reverse()
    return reconstructed_rev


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
) -> tuple[list[int], list[int], list[tuple[int, int, bool]]] | None:
    """Untrusted multi-density simulation lookup finding matching bits (with polarity) in `orig`.

    Supports CEGAR exclusion of refuted `(cand_bit, orig_nid, inv)` pairings, PO-proximity
    tie-breaking among equivalent hits, and exact subset-bit alignment when `allow_partial=True`.
    """
    orig_pi_set = set(orig.pis)
    excluded = excluded or set()
    po_dist = po_dist or {}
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
        hits = orig_sig.get(a.tobytes()) or []
        if len(hits) > 1 and po_dist:
            hits = sorted(hits, key=lambda h: (po_dist.get(h[0], 10**9), h[0]))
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
        tail = f"hierarchy -check -top {top}; proc; flatten -noscopeinfo; opt_expr; opt_clean; write_json word.json"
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
    """Execute compositional cut DAG with Assume-and-Continue (Brugger'26)."""
    started = time.monotonic()
    deadline = started + timeout
    report = {
        "status": "unknown",
        "method": "compositional-signal-cuts-assume-and-continue",
        "cuts": [],
        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
    }

    mod = elaborate_named_gates(cand_verilog, min(timeout * 0.35, 45.0))
    if mod is None:
        report["reason"] = "could not elaborate named internal wires from candidate RTL"
        return report
    parsed = _yosys_mod_to_netlist(mod)
    if parsed is None:
        report["reason"] = "candidate elaborated cells unsupported for named-wire cut extraction"
        return report
    cand_nl, named_wires = parsed

    # Pre-simulate once if any cut omits `original_nets` (auto-location via multi-density sim!)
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

    # Work on a shallow copy of orig so inverted-tap helper gates don't mutate caller's orig
    orig_work = Netlist(
        orig.name, orig.n_nets, dict(orig.net_names), list(orig.gates),
        list(orig.pis), list(orig.pos), list(orig.in_words), list(orig.out_words),
        orig.const0, orig.const1,
    )
    orig_tap_map: dict[int, int] = {}  # tap_nid -> raw_nid for inverted cut bits

    # Optional fast word-level JSON for candidate-side PolynomialRTL cut proofs (when any cut has `spec`)
    cand_word_mod = _elaborate_word_json(cand_verilog, min(timeout * 0.15, 5.0)) if any(c.get("spec") for c in cuts_spec) else None
    cut_sig_map: dict[str, str] = {}

    active_orig_cuts: list[tuple[str, list[int]]] = []
    active_cand_cuts: list[tuple[str, list[int]]] = []
    cut_deps: dict[str, set[str]] = {}
    cut_rows: list[dict] = []
    n_obligations = len(cuts_spec) + 1  # cuts + final public residual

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

            # Select upstream cuts for this obligation (either explicit `inputs` or all prior cuts)
            if "inputs" in c:
                req = set(c["inputs"])
                used_orig = [(nm, bs) for nm, bs in active_orig_cuts if nm in req]
                used_cand = [(nm, bs) for nm, bs in active_cand_cuts if nm in req]
            else:
                used_orig = list(active_orig_cuts)
                used_cand = list(active_cand_cuts)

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
                        allow_partial=("spec" not in c or not c["spec"]),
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
                    c_view = _build_free_cut_view(cand_nl, [Word(cname, c_bits, False)], used_cand)
                    o_sup = o_view.support_pis(o_bits)
                    c_sup = c_view.support_pis(c_bits)
                    cut_deps[cname] = {
                        nm for (nm, ob), (_, cb) in zip(used_orig, used_cand)
                        if (set(ob) & o_sup) or (set(cb) & c_sup)
                    }
                    per_ob = max(1.0, rem / max(1, n_obligations - idx))
                    up_sigs = {nm: cut_sig_map[nm] for nm, _ in used_cand if nm in cut_sig_map}
                    local = _prove_local_obligation(
                        o_view, c_view, min(rem, per_ob * 1.4),
                        spec_expr=c.get("spec"), signed_inputs=c.get("signed"),
                        legal=legal, store=store, workdir=workdir,
                        cand_word_mod=cand_word_mod, cand_signal=sig_name,
                        upstream_cut_signals=up_sigs,
                    )
                    st = local["status"]
                    # CEGAR refinement: if auto-located cut has NO upstream cuts and was refuted
                    # by an exact CEX, add that CEX to the simulation signatures to eliminate the
                    # spurious net collision and retry auto-location!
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
                        # Also exclude any triple that disagreed on this CEX
                        for cb, onid, inv in chosen_triples:
                            cv = int(v_cand[cb][-1]) if cb in v_cand else 0
                            ov = int(v_orig[onid][-1]) if onid in v_orig else 0
                            bit_pos = (len(sim_pats) - 1) % 64
                            if ((cv >> bit_pos) & 1) != (((ov >> bit_pos) & 1) ^ int(inv)):
                                excluded_pairs.add((cb, onid, inv))
                        continue
                    if st == "refuted" and cut_deps[cname]:
                        local = dict(local, status="mismatch_under_free_cut",
                                     note="counterexample under free upstream cuts may be unreachable; not a whole-design refutation")
                    final_row = {
                        "name": cname, "signal": sig_name, "width": len(c_bits),
                        "signal_width": len(c_bits_raw),
                        "upstream_cuts": sorted(cut_deps[cname]),
                        "auto_located": auto_mode,
                        "cegar_rounds": cegar_round + 1,
                        **local,
                    }
                    break
                except ValueError as exc:
                    final_row = {"name": cname, "signal": sig_name, "width": len(c_bits), "status": "unknown", "reason": str(exc)[:300]}
                    o_bits = None
                    break

            if final_row is not None:
                cut_rows.append(final_row)
            if o_bits is None:
                continue

            # Brugger'26 Assume-and-Continue: add every non-PI, non-constant, non-aliasing bit pair
            # of this cut as a free cut for downstream obligations (skipping trivial PI/const/duplicate
            # bits is strictly sound — those bits stay driven by their exact PI/const/earlier cut,
            # while all internal non-trivial cut bits properly decouple downstream cones!).
            o_drv_map = orig_work.driver_map()
            c_drv_map = cand_nl.driver_map()
            existing_o = set(orig_work.pis) | {b for _, bs in active_orig_cuts for b in bs}
            existing_o_raw = set(orig_work.pis) | {orig_tap_map.get(b, b) for _, bs in active_orig_cuts for b in bs}
            existing_c = set(cand_nl.pis) | {b for _, bs in active_cand_cuts for b in bs}
            o_consts = {b for b in (orig_work.const0, orig_work.const1) if b is not None}
            c_consts = {b for b in (cand_nl.const0, cand_nl.const1) if b is not None}
            kept_o: list[int] = []
            kept_c: list[int] = []
            seen_o: set[int] = set()
            seen_o_raw: set[int] = set()
            seen_c: set[int] = set()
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
                if (
                    ob in existing_o or ob_raw in existing_o_raw or ob in o_consts or ob_raw in o_consts
                    or cb in existing_c or cb in c_consts
                    or ob_raw not in o_drv_map or cb not in c_drv_map
                    or ob in seen_o or ob_raw in seen_o_raw or cb in seen_c
                    or not orig_work.support_pis([ob_raw]) or not cand_nl.support_pis([cb])
                    or _sim_is_const(v_cand, cb) or _sim_is_const(v_orig, ob_raw)
                ):
                    continue
                kept_o.append(ob)
                kept_c.append(cb)
                seen_o.add(ob)
                seen_o_raw.add(ob_raw)
                seen_c.add(cb)
            if kept_o:
                active_orig_cuts.append((cname, kept_o))
                active_cand_cuts.append((cname, kept_c))
                cut_sig_map[cname] = sig_name
                if final_row is not None:
                    final_row["active_cut_bits"] = len(kept_o)

        # Final public-output residual check with all active cuts abstracted as free PIs
        rem = deadline - time.monotonic()
        po_deps: dict[str, set[str]] = {}
        residual_outputs: list[dict] = []
        if rem > 0.2 and active_orig_cuts:
            try:
                o_res = _build_free_cut_view(orig_work, orig_work.out_words, active_orig_cuts, tap_map=orig_tap_map)
                c_res = _build_free_cut_view(cand_nl, cand_nl.out_words, active_cand_cuts)
                c_out_map = {w.name: w for w in c_res.out_words}
                for w in o_res.out_words:
                    o_sup = o_res.support_pis(w.bits)
                    c_sup = c_res.support_pis(c_out_map[w.name].bits)
                    po_deps[w.name] = {
                        nm for (nm, ob), (_, cb) in zip(active_orig_cuts, active_cand_cuts)
                        if (set(ob) & o_sup) or (set(cb) & c_sup)
                    }
                if residual_split is not None:
                    res_check = _execute_split(o_res, c_res, residual_split, rem, legal=legal, store=store)
                else:
                    res_check = _prove_local_obligation(
                        o_res, c_res, rem, legal=legal, store=store, workdir=workdir
                    )
                if res_check["status"] == "proved":
                    residual_outputs = [{"po": w.name, "width": w.width, "status": "proved", "method": res_check["method"]} for w in orig.out_words]
                else:
                    # Report which original PIs still leak past the cuts into residual outputs
                    o_all_sup = o_res.support_pis(o_res.pos)
                    leaked_pis = {
                        w.name: len(set(w.bits) & o_all_sup)
                        for w in orig.in_words
                        if set(w.bits) & o_all_sup
                    }
                    res_check = dict(res_check, residual_orig_gates=len(o_res.gates), residual_leaked_orig_pis=leaked_pis)
                    if res_check["status"] == "refuted":
                        res_check["note"] = (
                            "Free-cut residual disagreed under unconstrained cut values (may be unreachable or "
                            "cuts did not separate orig outputs from primary inputs); inspect residual_leaked_orig_pis."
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

    all_cuts_proved = bool(cut_rows) and len(cut_rows) == len(cuts_spec) and all(r["status"] == "proved" for r in cut_rows)
    all_res_proved = bool(residual_outputs) and all(r["status"] == "proved" for r in residual_outputs)
    if all_cuts_proved and all_res_proved and time.monotonic() < deadline:
        report["status"] = "proved"
        report["outputs"] = residual_outputs
    else:
        # Strict soundness: an output proved ONLY under an unproved ASME assumption is NOT proved!
        asme = set(dep_graph["unproved_cuts_asme"])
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
        # Check if a root cut (zero upstream cuts!) was concretely refuted — that IS a real refutation?
        # Wait: even a root cut only asserts candidate_signal == orig_net, NOT whole-design mismatch!
        # So cuts NEVER falsely refute the whole design; only whole-output simulation/CEC refutes!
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
    # Restore original output word boundaries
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
    """Exhaustive bit/word cofactor partition with canonical cofactor reuse (Heule'12)."""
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
    straggler = None
    cex_found = None

    for case_idx in range(total):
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
        leaf_budget = min(rem, max(2.0, rem / max(1, total - case_idx) * 2.5))
        res = _prove_local_obligation(o_cf, c_cf, leaf_budget, legal=legal, store=store)
        if res["status"] == "proved":
            proved_cofactors[(o_sha, c_sha)] = case_idx
            proved_cases += 1
        elif res["status"] == "refuted":
            # Lift cofactor CEX back to full original PI assignment
            full_cex = {w.name: 0 for w in orig.in_words}
            sub_cex = res.get("counterexample") or {}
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
            cex_found = full_cex
            break
        else:
            straggler = {"case_index": case_idx, "assignment": {f"{w}[{i}]": v for (w, i), v in assigned.items()}, "reason": res.get("reason", "leaf undecided")}
            break

    if cex_found is not None:
        return {
            "status": "refuted",
            "method": "exhaustive-control-split",
            "planned_cases": total,
            "proved_cases": proved_cases,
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
            "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "exhaustive-control-split"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
    return {
        "status": "unknown",
        "method": "exhaustive-control-split",
        "planned_cases": total,
        "proved_cases": proved_cases,
        "reused_cases": reused_cases,
        "straggler": straggler,
        "reason": f"split proved {proved_cases}/{total} cases",
        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
        "seconds": round(time.monotonic() - started, 4),
    }


def _bitwuzla_rtl_equiv(rtl_a: str, rtl_b: str, in_words: list[Word], out_words: list[Word], timeout: float) -> dict:
    """Optional word-level Bitwuzla SMT equivalence check for compact closed RTL-to-RTL bridges."""
    bw = shutil.which("bitwuzla") or ("/opt/oss-cad-suite/bin/bitwuzla" if Path("/opt/oss-cad-suite/bin/bitwuzla").is_file() else None)
    if bw is None or timeout <= 0.5:
        return {"status": "unknown", "reason": "bitwuzla unavailable"}
    started = time.monotonic()
    deadline = started + timeout
    with tempfile.TemporaryDirectory(prefix="netx-bw-bridge-") as td:
        root = Path(td)
        # Rename modules to m_left and m_right inside a single miter wrapper
        (root / "left.v").write_text(rtl_a)
        (root / "right.v").write_text(rtl_b)
        ports = in_words + out_words
        span = lambda n: f"[{n-1}:0] " if n > 1 else ""
        esc = lambda n: "\\" + n + " "
        decls = [f"  input {span(w.width)}{esc(w.name)};" for w in in_words]
        out_wires = []
        diffs = []
        for w in out_words:
            out_wires.append(f"  wire {span(w.width)}l_{w.name}; wire {span(w.width)}r_{w.name};")
            diffs.append(f"(l_{w.name} !== r_{w.name})")
        in_conn = ", ".join(f".{esc(w.name)}({esc(w.name)})" for w in in_words)
        l_conn = ", ".join([in_conn] + [f".{esc(w.name)}(l_{w.name})" for w in out_words]) if in_conn else ", ".join(f".{esc(w.name)}(l_{w.name})" for w in out_words)
        r_conn = ", ".join([in_conn] + [f".{esc(w.name)}(r_{w.name})" for w in out_words]) if in_conn else ", ".join(f".{esc(w.name)}(r_{w.name})" for w in out_words)
        miter = "\n".join([
            f"module __miter({', '.join(esc(w.name) for w in in_words)});",
            *decls, *out_wires,
            f"  m_left u_l({l_conn});",
            f"  m_right u_r({r_conn});",
            f"  wire diff = {' | '.join(diffs)};",
            "  always @* assert(!diff);",
            "endmodule",
        ])
        (root / "miter.v").write_text(miter)
        try:
            r = None
            for flag in ("-sv", ""):
                ys = (
                    f"read_verilog {flag} left.v; hierarchy -check -top top; proc; flatten; rename top m_left; "
                    "design -stash left; "
                    f"read_verilog {flag} right.v; hierarchy -check -top top; proc; flatten; rename top m_right; "
                    "design -stash right; "
                    "design -copy-from left -as m_left m_left; design -copy-from right -as m_right m_right; "
                    "read_verilog -sv -formal miter.v; hierarchy -check -top __miter; proc; flatten; opt_clean; "
                    "write_smt2 -wires miter.smt2"
                )
                r = subprocess.run([YOSYS, "-Q", "-q", "-p", ys], cwd=root, capture_output=True, text=True, timeout=min(timeout * 0.4, 8.0))
                if r.returncode == 0 and (root / "miter.smt2").is_file():
                    break
                if "syntax error" not in (r.stderr + r.stdout) and "unexpected TOK_" not in (r.stderr + r.stdout):
                    break
            if r is None or r.returncode != 0 or not (root / "miter.smt2").is_file():
                return {"status": "unknown", "reason": "yosys smt2 export failed"}
            smt_txt = (root / "miter.smt2").read_text()
            # Append concrete check for assertion violation on state s0
            query = smt_txt + "\n(declare-const s0 |__miter_s|)\n(assert (not (|__miter_a| s0)))\n(check-sat)\n"
            (root / "query.smt2").write_text(query)
            left = deadline - time.monotonic()
            if left <= 0.1:
                return {"status": "unknown", "reason": "bitwuzla deadline"}
            rb = subprocess.run([bw, str(root / "query.smt2")], capture_output=True, text=True, timeout=left)
            ans = (rb.stdout or "").strip().splitlines()
            verdict = ans[0].strip() if ans else ""
            if verdict == "unsat" and time.monotonic() < deadline:
                return {"status": "proved", "method": "bitwuzla-word-smt2", "seconds": round(time.monotonic() - started, 4)}
            if verdict == "sat":
                return {"status": "refuted", "method": "bitwuzla-word-smt2", "seconds": round(time.monotonic() - started, 4)}
        except (OSError, subprocess.SubprocessError):
            pass
    return {"status": "unknown", "reason": "bitwuzla undecided", "seconds": round(time.monotonic() - started, 4)}


def bridge_leg_count(strategy: dict | None, _depth: int = 0) -> int:
    """Count total equivalence legs in a (possibly nested or delta-chained) bridge strategy."""
    if not isinstance(strategy, dict) or "bridge" not in strategy or _depth >= 6:
        return 1
    br = strategy["bridge"]
    if isinstance(br, dict) and "reverse_deltas_b64" in br:
        steps = br.get("steps")
        if type(steps) is not int or steps < 1:
            steps = 2
        return min(_MAX_BRIDGE_STEPS, steps) + bridge_leg_count(br.get("strategy"), _depth + 1)
    return 1 + bridge_leg_count(br.get("strategy") if isinstance(br, dict) else None, _depth + 1)


def _execute_bridge_chain(
    orig: Netlist,
    cand: Netlist,
    cand_verilog: str,
    orig_aig: Path | None,
    cand_aig: Path | None,
    bridge: dict,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
) -> dict:
    """Independently certify an untrusted multi-step rewrite chain `Orig ≡ V_0 ≡ ... ≡ V_{k-1} ≡ Cand`."""
    started = time.monotonic()
    deadline = started + timeout
    try:
        intermediates = decode_reverse_delta_chain(bridge["reverse_deltas_b64"], cand_verilog)
    except ValueError as exc:
        return {
            "status": "unknown", "method": "transitive-rtl-bridge-chain",
            "reason": str(exc)[:400],
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
        }

    iface = lambda nl: {(w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words}
    orig_iface = iface(orig)
    n_legs = len(intermediates) + 1
    leg_reports: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="netx-bridge-chain-") as td:
        root = Path(td)
        prev_nl = orig
        prev_aig = orig_aig
        prev_rtl = None

        for step_idx in range(n_legs):
            rem = deadline - time.monotonic()
            if rem <= 0.3:
                return {
                    "status": "unknown", "method": "transitive-rtl-bridge-chain",
                    "legs_total": n_legs, "legs_proved": len(leg_reports),
                    "legs": leg_reports, "reason": f"deadline before leg {step_idx}/{n_legs}",
                    "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                    "seconds": round(time.monotonic() - started, 4),
                }
            is_final = step_idx == len(intermediates)
            cur_rtl = cand_verilog if is_final else intermediates[step_idx]
            if is_final:
                cur_nl = cand
                cur_aig = cand_aig
            else:
                cur_aig = root / f"step_{step_idx}.aig"
                try:
                    cur_nl = lower_text(cur_rtl, cur_aig, min(rem * 0.5, 45.0))
                except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
                    return {
                        "status": "unknown", "method": "transitive-rtl-bridge-chain",
                        "legs_total": n_legs, "legs_proved": len(leg_reports),
                        "legs": leg_reports, "reason": f"bridge step {step_idx} lowering failed: {exc}"[:400],
                        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                        "seconds": round(time.monotonic() - started, 4),
                    }
                if iface(cur_nl) != orig_iface:
                    return {
                        "status": "unknown", "method": "transitive-rtl-bridge-chain",
                        "legs_total": n_legs, "legs_proved": len(leg_reports),
                        "legs": leg_reports, "reason": f"bridge step {step_idx} interface mismatch",
                        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                        "seconds": round(time.monotonic() - started, 4),
                    }

            rem = deadline - time.monotonic()
            rem_legs = n_legs - step_idx
            # Work-conserving dynamic slack sharing: each leg may borrow up to 120s (leaving >= 2s/remaining leg),
            # and unused time immediately rolls forward to harder legs!
            reserve_tail = max(0.0, (rem_legs - 1) * 2.0)
            leg_budget = max(0.5, min(rem - reserve_tail, max(120.0 if rem_legs > 1 else rem, (rem / rem_legs) * 3.0)))
            if leg_budget > rem:
                leg_budget = max(0.2, rem)

            t_leg = time.monotonic()
            if step_idx == 0 and bridge.get("strategy"):
                res = execute_strategy(
                    orig, cur_nl, cur_rtl, orig_aig, cur_aig, bridge["strategy"],
                    leg_budget, legal=legal, store=store,
                )
            else:
                res = {}
                if step_idx == 0 and len(cur_rtl) <= 32_000:
                    res = auto_poly_sca_prove(orig, cur_rtl, min(leg_budget * 0.25, 10.0)) or {}
                elif prev_rtl is not None and not legal and len(prev_rtl) <= 64_000 and len(cur_rtl) <= 64_000:
                    from .polynomial_pair import matching_outputs
                    matched = matching_outputs(prev_rtl, cur_rtl, orig.in_words, orig.out_words, min(leg_budget * 0.25, 5.0))
                    if len(matched) == len(orig.out_words):
                        res = {"status": "proved", "method": "bridge-polynomial-pair"}
                if res.get("status") != "proved":
                    res = adaptive_cec_prove(
                        prev_nl, cur_nl, prev_aig, cur_aig,
                        max(0.2, min(leg_budget, deadline - time.monotonic())),
                        legal=legal, store=store, deadline_monotonic=deadline,
                    )

            row = {
                "leg": step_idx,
                "status": res.get("status", "unknown"),
                "method": res.get("method", "unknown"),
                "seconds": round(time.monotonic() - t_leg, 3),
            }
            leg_reports.append(row)
            if row["status"] != "proved":
                # Sound refutation ONLY if all earlier legs proved AND the final leg (V_{k-1} vs Cand) refuted!
                final_status = "refuted" if (is_final and row["status"] == "refuted") else "unknown"
                out_dict = {
                    "status": final_status,
                    "method": "transitive-rtl-bridge-chain",
                    "legs_total": n_legs,
                    "legs_proved": step_idx,
                    "legs": leg_reports,
                    "reason": f"bridge leg {step_idx}/{n_legs} {row['status']}",
                    "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                    "seconds": round(time.monotonic() - started, 4),
                }
                if final_status == "refuted" and res.get("counterexample"):
                    out_dict["counterexample"] = res["counterexample"]
                return out_dict

            prev_nl, prev_aig, prev_rtl = cur_nl, cur_aig, cur_rtl

    if time.monotonic() < deadline:
        return {
            "status": "proved",
            "method": "transitive-rtl-bridge-chain",
            "legs_total": n_legs,
            "legs_proved": n_legs,
            "legs": leg_reports,
            "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "transitive-rtl-bridge-chain"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
    return {
        "status": "unknown", "method": "transitive-rtl-bridge-chain",
        "legs_total": n_legs, "legs_proved": n_legs, "legs": leg_reports,
        "reason": "deadline",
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

    # `bridge`: transitive intermediate RTL proof Orig ≡ Bridge ≡ Cand (single-hop or delta chain)
    bridge = strategy["bridge"]
    if "reverse_deltas_b64" in bridge:
        return _execute_bridge_chain(
            orig, cand, cand_verilog, orig_aig, cand_aig, bridge, timeout,
            legal=legal, store=store,
        )
    started = time.monotonic()
    deadline = started + timeout
    bridge_rtl = bridge["verilog"]
    n_legs = bridge_leg_count(strategy)
    with tempfile.TemporaryDirectory(prefix="netx-bridge-") as td:
        root = Path(td)
        br_aig = root / "bridge.aig"
        try:
            br_nl = lower_text(bridge_rtl, br_aig, min(timeout * 0.25, 45.0))
        except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
            return {
                "status": "unknown", "method": "transitive-rtl-bridge",
                "reason": f"bridge lowering failed: {exc}"[:400],
                "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            }
        iface = lambda nl: {(w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words}
        if iface(br_nl) != iface(orig):
            return {
                "status": "unknown", "method": "transitive-rtl-bridge",
                "reason": "bridge interface does not match original ports",
                "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            }

        # Step 1: Prove Orig ≡ Bridge (fair share across remaining transitive legs)
        left1 = (deadline - time.monotonic()) * max(0.5, (n_legs - 1) / max(1, n_legs))
        if bridge.get("strategy"):
            leg1 = execute_strategy(
                orig, br_nl, bridge_rtl, orig_aig, br_aig, bridge["strategy"],
                max(0.5, left1), legal=legal, store=store,
            )
        else:
            leg1 = (
                auto_poly_sca_prove(orig, bridge_rtl, min(left1 * 0.25, 10.0))
                if len(bridge_rtl) <= 32_000 else None
            ) or {}
            if leg1.get("status") != "proved":
                leg1 = adaptive_cec_prove(orig, br_nl, orig_aig, br_aig, max(0.5, left1), legal=legal, store=store)

        # Step 2: Prove Bridge ≡ Cand (cap diagnostic leg2 if leg1 already failed so outer deadline stays crisp)
        left2 = deadline - time.monotonic()
        if leg1.get("status") != "proved":
            left2 = min(left2, 15.0)
        leg2 = {"status": "unknown", "reason": "deadline"}
        if left2 > 0.4:
            leg2_deadline = time.monotonic() + left2
            from .polynomial_pair import matching_outputs
            matched = matching_outputs(bridge_rtl, cand_verilog, orig.in_words, orig.out_words, min(left2 * 0.25, 5.0)) if not legal else {}
            if len(matched) == len(orig.out_words):
                leg2 = {"status": "proved", "method": "bridge-polynomial-pair"}
            else:
                if not legal and len(bridge_rtl) <= 32_000 and len(cand_verilog) <= 32_000:
                    bw = _bitwuzla_rtl_equiv(bridge_rtl, cand_verilog, orig.in_words, orig.out_words, min(left2 * 0.35, 10.0))
                    if bw["status"] in ("proved", "refuted"):
                        leg2 = bw
                if leg2.get("status") != "proved" and (leg2_deadline - time.monotonic()) > 0.2:
                    leg2 = adaptive_cec_prove(br_nl, cand, br_aig, cand_aig, leg2_deadline - time.monotonic(), legal=legal, store=store)

        if leg1.get("status") == "proved" and leg2.get("status") == "proved" and time.monotonic() < deadline:
            return {
                "status": "proved",
                "method": "transitive-rtl-bridge",
                "bridge_sha256": hashlib.sha256(bridge_rtl.encode()).hexdigest(),
                "leg1_orig_vs_bridge": leg1,
                "leg2_bridge_vs_cand": leg2,
                "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "transitive-rtl-bridge"} for w in orig.out_words],
                "seconds": round(time.monotonic() - started, 4),
            }
        # Sound refutation ONLY if leg1 proved Orig≡Bridge AND leg2 refuted Bridge≡Cand!
        if leg1.get("status") == "proved" and leg2.get("status") == "refuted":
            return {
                "status": "refuted",
                "method": "transitive-rtl-bridge",
                "counterexample": leg2.get("counterexample"),
                "leg1_orig_vs_bridge": leg1,
                "leg2_bridge_vs_cand": leg2,
                "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                "seconds": round(time.monotonic() - started, 4),
            }
        return {
            "status": "unknown",
            "method": "transitive-rtl-bridge",
            "leg1_orig_vs_bridge": leg1,
            "leg2_bridge_vs_cand": leg2,
            "reason": f"bridge leg1={leg1.get('status')} leg2={leg2.get('status')}",
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }


# ---------------------------------------------------------------------------
# Automatic Topological Word-Frontier Compositional CEC (zero hints, 100% sound)
# ---------------------------------------------------------------------------

_MULTI_WIRE_DECL_RE = re.compile(r"\bwire\s+(?:signed\s+)?\[(\d+):(\d+)\]\s+([A-Za-z_]\w*)")


def has_multi_word_candidates(cand_verilog: str, *, min_wires: int = 4, min_width: int = 4) -> bool:
    """Fast O(n) pre-screen: does candidate RTL declare >= min_wires internal multi-bit buses?"""
    found: set[str] = set()
    for hi, lo, nm in _MULTI_WIRE_DECL_RE.findall(cand_verilog):
        if abs(int(hi) - int(lo)) + 1 >= min_width:
            found.add(nm)
            if len(found) >= min_wires:
                return True
    return False


class _SignedUF:
    """Signed Union-Find for merging overlapping proved (orig, cand, polarity) cut classes."""

    def __init__(self) -> None:
        self.parent: dict[tuple[str, int], tuple[str, int]] = {}
        self.parity: dict[tuple[str, int], int] = {}

    def find(self, x: tuple[str, int]) -> tuple[tuple[str, int], int]:
        if x not in self.parent:
            self.parent[x] = x
            self.parity[x] = 0
            return x, 0
        path: list[tuple[str, int]] = []
        cur = x
        while self.parent[cur] != cur:
            path.append(cur)
            cur = self.parent[cur]
        root_n = cur
        acc = 0
        for node in reversed(path):
            acc ^= self.parity[node]
            self.parent[node] = root_n
            self.parity[node] = acc
        return root_n, (self.parity[x] if x != root_n else 0)

    def union(self, x: tuple[str, int], y: tuple[str, int], pol: int) -> bool:
        rx, px = self.find(x)
        ry, py = self.find(y)
        if rx == ry:
            return (px ^ py) == (pol & 1)
        self.parent[ry] = rx
        self.parity[ry] = px ^ py ^ (pol & 1)
        return True


def _merge_cut_groups(
    up_names: list[str],
    proved_o: dict[str, list[list[tuple[int, bool]]]],
    proved_c: dict[str, list[int]],
) -> tuple[list[tuple[str, list[list[tuple[int, bool]]]]], list[tuple[str, list[list[tuple[int, bool]]]]]]:
    """Merge overlapping proved cuts into signed equivalence classes so shared nodes get one free PI."""
    uf = _SignedUF()
    active_nodes: set[tuple[str, int]] = set()
    for u in up_names:
        for o_targets, cb in zip(proved_o.get(u, ()), proved_c.get(u, ())):
            c_key = ("c", cb)
            active_nodes.add(c_key)
            for onid, inv in o_targets:
                o_key = ("o", onid)
                active_nodes.add(o_key)
                if not uf.union(c_key, o_key, 1 if inv else 0):
                    return [], []
    comps: dict[tuple[str, int], tuple[list[tuple[int, bool]], list[tuple[int, bool]]]] = {}
    for node in sorted(active_nodes):
        r, p = uf.find(node)
        comps.setdefault(r, ([], []))[0 if node[0] == "o" else 1].append((node[1], bool(p)))
    o_list: list[list[tuple[int, bool]]] = []
    c_list: list[list[tuple[int, bool]]] = []
    for r in sorted(comps):
        os_l, cs_l = comps[r]
        if os_l and cs_l:
            o_list.append(os_l)
            c_list.append(cs_l)
    return ([("merged", o_list)] if o_list else []), ([("merged", c_list)] if c_list else [])


def _build_multi_cut_view(
    nl: Netlist,
    target_words: list[Word],
    cut_groups: list[tuple[str, list[list[tuple[int, bool]]]]],
    exact_subs: dict[int, tuple] | None = None,
    *,
    drv: dict[int, Gate] | None = None,
    pi_words_ordered: list[Word] | None = None,
) -> Netlist:
    """Build an abstract miter view substituting proved cut equivalence classes and exact const/PIs."""
    if drv is None:
        drv = nl.driver_map()
    next_nid = nl.n_nets
    c0 = nl.const0 if nl.const0 is not None else next_nid
    if nl.const0 is None:
        next_nid += 1
    c1 = nl.const1 if nl.const1 is not None else next_nid
    if nl.const1 is None:
        next_nid += 1
    base_in_words = pi_words_ordered if pi_words_ordered is not None else nl.in_words
    in_words = [Word(w.name, list(w.bits), True) for w in base_in_words]
    node_to_cut: dict[int, tuple[int, bool]] = {}
    for nm, bit_targets in cut_groups:
        cut_pis: list[int] = []
        for targets in bit_targets:
            fpi = next_nid
            next_nid += 1
            cut_pis.append(fpi)
            for nid, inv in targets:
                if nid not in node_to_cut:
                    node_to_cut[nid] = (fpi, inv)
        in_words.append(Word(f"__cut_{nm}", cut_pis, True))
    exact_subs = exact_subs or {}
    state: dict[int, int] = {}
    local_gates: list[Gate] = []
    cut_needed: set[int] = set()
    exact_needed: set[int] = set()
    for w in target_words:
        for b in w.bits:
            if b in node_to_cut:
                cut_needed.add(b)
                continue
            if b in exact_subs:
                exact_needed.add(b)
                continue
            if state.get(b, 0) == 2 or b not in drv:
                continue
            stack = [b]
            while stack:
                u = stack[-1]
                st = state.get(u, 0)
                if st == 2:
                    stack.pop()
                    continue
                if st == 0:
                    state[u] = 1
                    for inp in drv[u].ins:
                        if inp in node_to_cut:
                            cut_needed.add(inp)
                        elif inp in exact_subs:
                            exact_needed.add(inp)
                        elif state.get(inp, 0) == 0 and inp in drv:
                            stack.append(inp)
                else:
                    stack.pop()
                    state[u] = 2
                    local_gates.append(drv[u])
    extra_gates: list[Gate] = [
        Gate("not" if node_to_cut[n][1] else "buf", n, (node_to_cut[n][0],))
        for n in sorted(cut_needed)
    ]
    for n in sorted(exact_needed):
        sub = exact_subs[n]
        if sub[0] == "const":
            extra_gates.append(Gate("buf", n, (c1 if sub[1] else c0,)))
        else:
            extra_gates.append(Gate("not" if sub[2] else "buf", n, (sub[1],)))
    pis = [b for w in in_words for b in w.bits]
    pos = [b for w in target_words for b in w.bits]
    return Netlist(
        "mcut", next_nid, dict(nl.net_names), extra_gates + local_gates,
        pis, pos, in_words, target_words, c0, c1,
    )


def _strip_not_buf(nid: int, drv: dict[int, Gate]) -> tuple[int, bool]:
    inv = False
    cur = nid
    while True:
        g = drv.get(cur)
        if g is None:
            break
        if g.kind == "not":
            inv = not inv
            cur = g.ins[0]
        elif g.kind == "buf":
            cur = g.ins[0]
        else:
            break
    return cur, inv


def _dedup_not_buf(hits: list[tuple[int, bool]], drv: dict[int, Gate]) -> list[tuple[int, bool]]:
    canon: dict[int, bool] = {}
    for nid, inv in hits:
        base, binv = _strip_not_buf(nid, drv)
        canon.setdefault(base, inv ^ binv)
    return list(canon.items())


def _filter_support_bounded(
    proved_hits: list[tuple[int, bool]],
    ov_ref: Netlist,
    orig_drv: dict[int, Gate],
    orig_level: dict[int, int],
) -> list[tuple[int, bool]]:
    """Retain Pareto-minimal support copies; discard downstream don't-care/cancellation ghosts."""
    canon = dict(_dedup_not_buf(proved_hits, orig_drv))
    if len(canon) <= 1:
        return list(canon.items())
    sups = {b: ov_ref.support_pis([b]) for b in canon}
    min_lvl = min(orig_level.get(b, 0) for b in canon)
    bases = sorted(canon.keys(), key=lambda b: (len(sups[b]), orig_level.get(b, 0)))
    kept: list[tuple[int, bool]] = []
    kept_set: set[int] = set()
    for b in bases:
        # Pareto-minimal support: drop if another proved copy computes the exact same function
        # on a strict subset of inputs (eliminates downstream algebraic-cancellation ghosts).
        if any(sups[u] < sups[b] for u in kept_set):
            continue
        if kept_set:
            drop = False
            seen = {b}
            stk = [b]
            while stk and not drop:
                u = stk.pop()
                g = orig_drv.get(u)
                if g is None:
                    continue
                for inp in g.ins:
                    if inp in kept_set:
                        if not (sups[b] <= sups[inp]):
                            drop = True
                            break
                    elif inp not in seen and orig_level.get(inp, 0) >= min_lvl:
                        seen.add(inp)
                        stk.append(inp)
            if drop:
                continue
        kept.append((b, canon[b]))
        kept_set.add(b)
    return kept


def auto_word_frontier_cec(
    orig: Netlist,
    cand_verilog: str,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    deadline_monotonic: float | None = None,
    cancel_event=None,
) -> dict:
    """Automatic zero-hint topological word-frontier compositional CEC.

    Discovers candidate multi-bit internal buses (`width >= 4`), orders them
    topologically by candidate DAG depth, formally proves equivalence classes of
    live PO-reaching bits against `orig` in local free-cut space (with Signed-UF
    merging, Pareto-minimal support filtering, exact global-const/PI promotion,
    pure-PI/trivial-cone filtering, and topological layer peel-back CEGAR), and
    certifies every public output bit strictly from formally proved cuts.

    Soundness invariant: returns `proved` ONLY if EVERY single public output bit
    is formally proved `equiv` by ABC `cec` using exclusively formally proved cuts
    and formally proved exact invariants within deadline. Never returns false
    `proved` or false `refuted`.
    """
    started = time.monotonic()
    deadline = started + timeout
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)

    def left() -> float:
        if cancel_event is not None and cancel_event.is_set():
            return 0.0
        return deadline - time.monotonic()

    def _unknown(reason: str, proved_n: int = 0, total_n: int = 0) -> dict:
        return {
            "status": "unknown",
            "method": "auto-word-frontier-cec",
            "reason": reason,
            "proved_cuts": proved_n,
            "total_candidate_cuts": total_n,
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }

    if legal:
        return _unknown("legal domain active")
    if left() < 3.0:
        return _unknown("insufficient budget")

    mod = elaborate_word_frontier_gates(
        cand_verilog, min(left() * 0.40, 35.0), cancel_event=cancel_event
    )
    if mod is None:
        return _unknown("word-frontier elaboration unavailable or fewer than 2 multi-bit wires")
    parsed = _yosys_mod_to_netlist(mod)
    if parsed is None:
        return _unknown("candidate elaborated cells unsupported for word-frontier extraction")
    cand, nw = parsed

    cand_in_by_name = {w.name: w for w in cand.in_words}
    cand_out_by_name = {w.name: w for w in cand.out_words}
    if any(w.name not in cand_in_by_name or cand_in_by_name[w.name].width != w.width for w in orig.in_words):
        return _unknown("input interface mismatch")
    if any(w.name not in cand_out_by_name or cand_out_by_name[w.name].width != w.width for w in orig.out_words):
        return _unknown("output interface mismatch")
    cand_in_ordered = [cand_in_by_name[w.name] for w in orig.in_words]
    orig_pos_aligned = [b for w in orig.out_words for b in w.bits]
    cand_pos_aligned = [b for w in orig.out_words for b in cand_out_by_name[w.name].bits]

    po_nets, _ = cand.fanin_cone(cand_pos_aligned)
    multi = {k: v["bits"] for k, v in nw.items() if len(v["bits"]) >= 4 and (set(v["bits"]) & po_nets)}
    if len(multi) < 2 or left() < 2.0:
        return _unknown("fewer than 2 live multi-bit candidate wires")

    orig_drv = orig.driver_map()
    cand_drv = cand.driver_map()
    orig_level: dict[int, int] = {p: 0 for p in orig.pis}
    if orig.const0 is not None:
        orig_level[orig.const0] = 0
    if orig.const1 is not None:
        orig_level[orig.const1] = 0
    for g in orig.gates:
        orig_level[g.out] = 1 + max((orig_level.get(i, 0) for i in g.ins), default=0)

    # Global multi-density simulation for candidate wire screening & global constant detection
    pats = generate_multi_density_patterns(orig.in_words, n_random=1024, seed=27182)
    lanes = (len(pats) + 63) // 64
    pv_orig: dict[int, np.ndarray] = {}
    pv_cand: dict[int, np.ndarray] = {}
    for w in orig.in_words:
        vals = [pt[w.name] for pt in pats]
        pv_orig.update(pack_word_values(w, vals, lanes))
        pv_cand.update(pack_word_values(cand_in_by_name[w.name], vals, lanes))
    vo_glob = simulate(orig, pv_orig, lanes)
    all_cb = [b for bs in multi.values() for b in bs]
    c_ext = Netlist(
        cand.name, cand.n_nets, cand.net_names, cand.gates, cand.pis,
        list(dict.fromkeys(list(cand_pos_aligned) + all_cb)),
        cand.in_words, cand.out_words, cand.const0, cand.const1,
    )
    vc_glob = simulate(c_ext, pv_cand, lanes)
    gmask = np.uint64((1 << (len(pats) % 64)) - 1) if len(pats) % 64 else np.uint64(0xFFFFFFFFFFFFFFFF)
    gmvec = np.array([0xFFFFFFFFFFFFFFFF] * (lanes - 1) + [int(gmask)], dtype=np.uint64)

    def const_val_vec(arr: np.ndarray, mv: np.ndarray) -> int | None:
        a = arr & mv
        if not np.any(a):
            return 0
        if not np.any(a ^ mv):
            return 1
        return None

    g_pi_sig: dict[bytes, tuple[int, int, bool]] = {}
    for w in orig.in_words:
        cw = cand_in_by_name[w.name]
        for ob, cb in zip(w.bits, cw.bits):
            a = vo_glob[ob] & gmvec
            g_pi_sig[a.tobytes()] = (ob, cb, False)
            g_pi_sig[(a ^ gmvec).tobytes()] = (ob, cb, True)

    orig_po_nets, _ = orig.fanin_cone(orig_pos_aligned)
    orig_pis = set(orig.pis)
    orig_sig_glob: dict[bytes, list[tuple[int, bool]]] = {}
    for nid, arr in vo_glob.items():
        if nid not in orig_po_nets or nid in orig_pis or const_val_vec(arr, gmvec) is not None:
            continue
        a = arr & gmvec
        kb = a.tobytes()
        if kb in g_pi_sig:
            continue
        orig_sig_glob.setdefault(kb, []).append((nid, False))
        orig_sig_glob.setdefault((a ^ gmvec).tobytes(), []).append((nid, True))

    cand_pis = set(cand.pis)
    cand_consts = {cand.const0, cand.const1}
    cand_wires: dict[str, list[int]] = {}
    for nm, bits in multi.items():
        live_bits = [b for b in bits if b in po_nets and b not in cand_pis and b not in cand_consts]
        non_triv = [
            b for b in live_bits
            if b in vc_glob
            and const_val_vec(vc_glob[b], gmvec) is None
            and (vc_glob[b] & gmvec).tobytes() not in g_pi_sig
        ]
        if len(non_triv) < 4:
            continue
        hits = sum(1 for b in non_triv if (vc_glob[b] & gmvec).tobytes() in orig_sig_glob)
        if hits * 10 >= len(non_triv) * 7:
            cand_wires[nm] = live_bits

    if len(cand_wires) < 2 or left() < 1.5:
        return _unknown("fewer than 2 matched multi-bit candidate wires", 0, len(cand_wires))

    # Build candidate wire dependency DAG and topological layers
    bit_owner: dict[int, set[str]] = {}
    for nm, bs in cand_wires.items():
        for b in bs:
            bit_owner.setdefault(b, set()).add(nm)
    deps: dict[str, set[str]] = {nm: set() for nm in cand_wires}
    for nm, bs in cand_wires.items():
        cone_nets, _ = cand.fanin_cone(bs)
        for n in cone_nets:
            for owner in bit_owner.get(n, ()):
                if owner != nm:
                    deps[nm].add(owner)

    order: list[str] = []
    rem = dict(deps)
    while rem:
        ready = sorted(k for k, ds in rem.items() if not (ds & rem.keys()))
        if not ready:
            ready = [min(rem.keys(), key=lambda k: len(rem[k] & rem.keys()))]
        for k in ready:
            order.append(k)
            del rem[k]

    dag_layer: dict[str, int] = {}
    for nm in order:
        parent_layers = [dag_layer[d] for d in deps[nm] if d in dag_layer]
        dag_layer[nm] = (1 + max(parent_layers)) if parent_layers else 0
    layer_groups: dict[int, list[str]] = {}
    for nm in order:
        layer_groups.setdefault(dag_layer[nm], []).append(nm)

    orig_work = Netlist(
        orig.name, orig.n_nets, dict(orig.net_names), list(orig.gates),
        list(orig.pis), list(orig.pos), list(orig.in_words), list(orig.out_words),
        orig.const0, orig.const1,
    )
    if orig_work.const0 is None:
        orig_work.get_const(0)
    if orig_work.const1 is None:
        orig_work.get_const(1)
    orig_work_drv = orig_work.driver_map()
    orig_pi_names = {w.name for w in orig.in_words}

    proved_o: dict[str, list[list[tuple[int, bool]]]] = {}
    proved_c: dict[str, list[int]] = {}
    proved_exact_c: dict[str, dict[int, tuple]] = {}
    proved_exact_o: dict[str, dict[int, tuple]] = {}
    local_sim_cache: dict[tuple[tuple[str, ...], int], tuple] = {}
    cache_lock = threading.Lock()

    def direct_proved_deps(target_bits: list[int]) -> set[str]:
        cut_b: dict[int, str] = {}
        for u in order:
            if u in proved_c:
                for b in proved_c[u]:
                    cut_b[b] = u
                for b in proved_exact_c.get(u, ()):
                    cut_b[b] = u
        found: set[str] = set()
        seen: set[int] = set()
        stk: list[int] = []
        for b in target_bits:
            g = cand_drv.get(b)
            if g:
                for inp in g.ins:
                    if inp not in seen:
                        seen.add(inp)
                        stk.append(inp)
        while stk:
            u = stk.pop()
            if u in cut_b:
                found.add(cut_b[u])
                continue
            g = cand_drv.get(u)
            if g:
                for inp in g.ins:
                    if inp not in seen:
                        seen.add(inp)
                        stk.append(inp)
        return found

    def eval_one_cex(nl: Netlist, cex_dict: dict[str, int]) -> dict[int, np.ndarray]:
        pv: dict[int, np.ndarray] = {}
        for w in nl.in_words:
            pv.update(pack_word_values(w, [int(cex_dict.get(w.name, 0))], 1))
        return simulate(nl, pv, 1)

    def get_local_sigs(
        up_names: list[str],
        use_o: list[tuple[str, list[list[tuple[int, bool]]]]],
        o_exact_subs: dict[int, tuple],
    ) -> tuple:
        key = (tuple(up_names), len(o_exact_subs))
        with cache_lock:
            cached = local_sim_cache.get(key)
        if cached is not None:
            return cached
        if not up_names and not o_exact_subs:
            res_t = (pats, lanes, gmvec, g_pi_sig, orig_sig_glob)
        else:
            o_full = _build_multi_cut_view(
                orig_work, orig_work.out_words, use_o, o_exact_subs, drv=orig_work_drv
            )
            lpats = generate_multi_density_patterns(o_full.in_words, n_random=512, seed=31415 + len(up_names))
            llanes = (len(lpats) + 63) // 64
            pv: dict[int, np.ndarray] = {}
            for w in o_full.in_words:
                pv.update(pack_word_values(w, [p[w.name] for p in lpats], llanes))
            vo_loc = simulate(o_full, pv, llanes)
            lmask = np.uint64((1 << (len(lpats) % 64)) - 1) if len(lpats) % 64 else np.uint64(0xFFFFFFFFFFFFFFFF)
            lmvec = np.array([0xFFFFFFFFFFFFFFFF] * (llanes - 1) + [int(lmask)], dtype=np.uint64)
            l_pi_sig: dict[bytes, tuple[int, int, bool]] = {}
            for w in orig.in_words:
                cw = cand_in_by_name[w.name]
                for ob, cb in zip(w.bits, cw.bits):
                    a = vo_loc[ob] & lmvec
                    l_pi_sig[a.tobytes()] = (ob, cb, False)
                    l_pi_sig[(a ^ lmvec).tobytes()] = (ob, cb, True)
            cut_onids = {n for _, grp in use_o for targets in grp for n, _ in targets} | set(o_exact_subs) | set(orig.pis)
            o_sig: dict[bytes, list[tuple[int, bool]]] = {}
            for nid, arr in vo_loc.items():
                if nid not in orig_po_nets or nid in cut_onids:
                    continue
                if const_val_vec(arr, lmvec) is not None:
                    continue
                a = arr & lmvec
                kb = a.tobytes()
                if kb in l_pi_sig:
                    continue
                o_sig.setdefault(kb, []).append((nid, False))
                o_sig.setdefault((a ^ lmvec).tobytes(), []).append((nid, True))
            res_t = (lpats, llanes, lmvec, l_pi_sig, o_sig)
        with cache_lock:
            local_sim_cache.setdefault(key, res_t)
            return local_sim_cache[key]

    with tempfile.TemporaryDirectory(prefix="netx-wfront-") as td:
        root = Path(td)

        def try_prove_local(
            cut_tag: str, nm: str, raw_cbits: list[int], up_names: list[str], cec_to: float = 12.0
        ) -> tuple[bool, list | None, list | None, dict | None, dict | None, int]:
            if left() <= 0.3:
                return False, None, None, None, None, 0
            use_o, use_c = _merge_cut_groups(up_names, proved_o, proved_c)
            c_exact_subs: dict[int, tuple] = {}
            o_exact_subs: dict[int, tuple] = {}
            for u in up_names:
                for cb, sub in proved_exact_c.get(u, {}).items():
                    c_exact_subs.setdefault(cb, sub)
                for on, sub in proved_exact_o.get(u, {}).items():
                    o_exact_subs.setdefault(on, sub)
            cut_cnids = {n for _, grp in use_c for targets in grp for n, _ in targets} | set(c_exact_subs) | set(cand.pis)
            target_cb = [b for b in raw_cbits if b not in cut_cnids]
            if not target_cb:
                return False, None, None, None, None, 0

            lpats, llanes, lmvec, l_pi_sig, l_orig_sig = get_local_sigs(up_names, use_o, o_exact_subs)

            pure_pi_cbs: set[int] = set()
            if not up_names and not c_exact_subs:
                vc_loc = vc_glob
            else:
                c_sim_view = _build_multi_cut_view(
                    cand, [Word(nm, target_cb, False)], use_c, c_exact_subs,
                    drv=cand_drv, pi_words_ordered=cand_in_ordered,
                )
                pv_c: dict[int, np.ndarray] = {}
                for w in c_sim_view.in_words:
                    pv_c.update(pack_word_values(w, [p[w.name] for p in lpats], llanes))
                vc_loc = simulate(c_sim_view, pv_c, llanes)
                if use_c:
                    # Skip bits semantically independent of ALL upstream free cuts (__cut_*):
                    # abstracting a pure-PI function f(a) destroys its algebraic link to PIs.
                    dep_pats = generate_multi_density_patterns(c_sim_view.in_words, n_random=128, seed=99173)
                    dep_pats2 = generate_multi_density_patterns(c_sim_view.in_words, n_random=128, seed=19937)
                    n_dp = min(len(dep_pats), len(dep_pats2))
                    d_lanes = (n_dp + 63) // 64
                    dmask = np.uint64((1 << (n_dp % 64)) - 1) if n_dp % 64 else np.uint64(0xFFFFFFFFFFFFFFFF)
                    dmvec = np.array([0xFFFFFFFFFFFFFFFF] * (d_lanes - 1) + [int(dmask)], dtype=np.uint64)
                    pv_a: dict[int, np.ndarray] = {}
                    pv_b: dict[int, np.ndarray] = {}
                    for w in c_sim_view.in_words:
                        va = [dep_pats[i][w.name] for i in range(n_dp)]
                        vb = va if w.name in orig_pi_names else [dep_pats2[i][w.name] for i in range(n_dp)]
                        pv_a.update(pack_word_values(w, va, d_lanes))
                        pv_b.update(pack_word_values(w, vb, d_lanes))
                    vd_a = simulate(c_sim_view, pv_a, d_lanes)
                    vd_b = simulate(c_sim_view, pv_b, d_lanes)
                    for cb in target_cb:
                        if cb in vd_a and cb in vd_b and not np.any((vd_a[cb] ^ vd_b[cb]) & dmvec):
                            pure_pi_cbs.add(cb)

            pairs: list[tuple] = []
            for cb in target_cb:
                if cb not in vc_loc:
                    continue
                cv_val = const_val_vec(vc_loc[cb], lmvec)
                if cv_val is not None:
                    pairs.append(("const", cb, cv_val, False))
                    continue
                sk = (vc_loc[cb] & lmvec).tobytes()
                if sk in l_pi_sig:
                    opi, cpi, pinv = l_pi_sig[sk]
                    pairs.append(("pi", cb, (opi, cpi), pinv))
                    continue
                if cb in pure_pi_cbs:
                    continue
                hits = l_orig_sig.get(sk) or []
                if hits and len(hits) <= 32:
                    for n, inv in _dedup_not_buf(hits, orig_drv):
                        pairs.append(("o", cb, n, inv))
            if not pairs:
                return False, None, None, None, None, len(target_cb)

            for rnd in range(15):
                if not pairs or left() <= 0.25:
                    return False, None, None, None, None, len(target_cb)
                o_nl = Netlist(
                    orig_work.name, orig_work.n_nets, dict(orig_work.net_names), list(orig_work.gates),
                    list(orig_work.pis), list(orig_work.pos), list(orig_work.in_words), list(orig_work.out_words),
                    orig_work.const0, orig_work.const1,
                )
                o_drv_local = dict(orig_work_drv)
                o_bits: list[int] = []
                c_bits: list[int] = []
                for kind, cb, val, inv in pairs:
                    if kind == "const":
                        o_bits.append(o_nl.const1 if val else o_nl.const0)
                    elif kind == "pi":
                        opi, _cpi = val
                        if inv:
                            t = o_nl.new_net()
                            g = Gate("not", t, (opi,))
                            o_nl.gates.append(g)
                            o_drv_local[t] = g
                            o_bits.append(t)
                        else:
                            o_bits.append(opi)
                    else:
                        if inv:
                            t = o_nl.new_net()
                            g = Gate("not", t, (val,))
                            o_nl.gates.append(g)
                            o_drv_local[t] = g
                            o_bits.append(t)
                        else:
                            o_bits.append(val)
                    c_bits.append(cb)
                ov = _build_multi_cut_view(
                    o_nl, [Word(nm, o_bits, False)], use_o, o_exact_subs, drv=o_drv_local
                )
                cv = _build_multi_cut_view(
                    cand, [Word(nm, c_bits, False)], use_c, c_exact_subs,
                    drv=cand_drv, pi_words_ordered=cand_in_ordered,
                )
                sim = multi_density_sim_refute(ov, cv, n_random=128, max_cexs=2)
                det = ""
                if sim["status"] == "cex":
                    cex = sim["cexs"][0]["inputs"]
                    st = "refuted"
                else:
                    oa = root / f"o_{cut_tag}_{len(up_names)}_{rnd}.aig"
                    ca = root / f"c_{cut_tag}_{len(up_names)}_{rnd}.aig"
                    sca.write_named_aig(ov, ov.in_words, ov.out_words, oa)
                    sca.write_named_aig(cv, cv.in_words, cv.out_words, ca)
                    abc_st, det = _abc_cec(
                        str(oa), str(ca), min(cec_to, max(0.1, left())), cancel_event=cancel_event
                    )
                    st = "proved" if abc_st == "equiv" else ("refuted" if abc_st == "cex" else "unknown")
                    cex = _parse_cex(det, ov.in_words) if st == "refuted" else None
                if st == "proved" and left() > 0:
                    by_cb: dict[int, list[tuple[int, bool]]] = {}
                    ex_c: dict[int, tuple] = {}
                    ex_o: dict[int, tuple] = {}
                    for kind, cb, val, inv in pairs:
                        if kind == "const":
                            ex_c[cb] = ("const", int(val))
                        elif kind == "pi":
                            ex_c[cb] = ("pi", val[1], bool(inv))
                        else:
                            by_cb.setdefault(cb, []).append((val, inv))
                    # Global constant invariant promotion (100% sound):
                    # if a proved cut bit is constant on global PI sim, prove `orig(n)^oinv == gcv`
                    # after peeling shallow-support upstream cuts so both sides get exact const!
                    glob_const_cbs = [
                        (cb, const_val_vec(vc_glob[cb], gmvec))
                        for cb in list(by_cb.keys())
                        if cb in vc_glob and const_val_vec(vc_glob[cb], gmvec) is not None
                    ]
                    if glob_const_cbs and up_names and left() > 0.5:
                        up_sups = {
                            u: len(orig.support_pis([n for ts in proved_o[u] for n, _ in ts]))
                            for u in up_names if proved_o.get(u)
                        }
                        distinct_sups = sorted(set(up_sups.values()))
                        cand_kept_sets: list[list[str]] = []
                        for thresh in distinct_sups[:3]:
                            ku = [u for u in up_names if up_sups.get(u, 0) > thresh]
                            if ku not in cand_kept_sets:
                                cand_kept_sets.append(ku)
                        if [] not in cand_kept_sets:
                            cand_kept_sets.append([])
                        o_chk_nl = Netlist(
                            orig_work.name, orig_work.n_nets, dict(orig_work.net_names), list(orig_work.gates),
                            list(orig_work.pis), list(orig_work.pos), list(orig_work.in_words), list(orig_work.out_words),
                            orig_work.const0, orig_work.const1,
                        )
                        o_chk_drv = dict(orig_work_drv)
                        for cb, gcv in glob_const_cbs:
                            if left() <= 0.3:
                                break
                            o_copies = _filter_support_bounded(by_cb[cb], ov, orig_drv, orig_level)
                            if not o_copies:
                                continue
                            on0, inv0 = o_copies[0]
                            if inv0:
                                t_lhs = o_chk_nl.new_net()
                                g = Gate("not", t_lhs, (on0,))
                                o_chk_nl.gates.append(g)
                                o_chk_drv[t_lhs] = g
                            else:
                                t_lhs = on0
                            t_rhs = o_chk_nl.const1 if gcv else o_chk_nl.const0
                            for ku in cand_kept_sets:
                                if left() <= 0.25:
                                    break
                                u_o2, _ = _merge_cut_groups(ku, proved_o, proved_c)
                                oe2: dict[int, tuple] = {}
                                for u in ku:
                                    for onn, sub in proved_exact_o.get(u, {}).items():
                                        oe2.setdefault(onn, sub)
                                ov_lhs = _build_multi_cut_view(
                                    o_chk_nl, [Word(f"k_{cb}", [t_lhs], False)], u_o2, oe2, drv=o_chk_drv
                                )
                                ov_rhs = _build_multi_cut_view(
                                    o_chk_nl, [Word(f"k_{cb}", [t_rhs], False)], u_o2, oe2, drv=o_chk_drv
                                )
                                if multi_density_sim_refute(ov_lhs, ov_rhs, n_random=64, max_cexs=1)["status"] != "no-cex":
                                    continue
                                ok_a = root / f"ok_{cut_tag}_{cb}_{len(ku)}.aig"
                                ck_a = root / f"ck_{cut_tag}_{cb}_{len(ku)}.aig"
                                sca.write_named_aig(ov_lhs, ov_lhs.in_words, ov_lhs.out_words, ok_a)
                                sca.write_named_aig(ov_rhs, ov_rhs.in_words, ov_rhs.out_words, ck_a)
                                st_k, _ = _abc_cec(
                                    str(ok_a), str(ck_a), min(4.0, max(0.1, left())), cancel_event=cancel_event
                                )
                                if st_k == "equiv" and left() > 0:
                                    ex_c[cb] = ("const", int(gcv))
                                    for onid, oinv in o_copies:
                                        ex_o[onid] = ("const", int(gcv) ^ (1 if oinv else 0))
                                    del by_cb[cb]
                                    break
                    cbs: list[int] = []
                    os_min: list[list[tuple[int, bool]]] = []
                    for cb in by_cb.keys():
                        oc = _filter_support_bounded(by_cb[cb], ov, orig_drv, orig_level)
                        if not oc:
                            continue
                        # Never abstract trivial <=4-PI Stage-0 subfunctions (zero SAT savings,
                        # risks severing PI correlations if the same small f(a) appears elsewhere).
                        if not up_names and min(len(orig.support_pis([n])) for n, _ in oc) <= 4:
                            continue
                        cbs.append(cb)
                        os_min.append(oc)
                    return True, os_min, cbs, ex_c, ex_o, len(target_cb)
                if st == "refuted":
                    kept = list(pairs)
                    if cex:
                        v_o1 = eval_one_cex(ov, cex)
                        v_c1 = eval_one_cex(cv, cex)
                        kept = [
                            p for p, ob, cb in zip(pairs, o_bits, c_bits)
                            if (int(v_o1[ob][0]) & 1) == (int(v_c1[cb][0]) & 1)
                        ]
                    if len(kept) == len(pairs) and det:
                        m_out = re.search(r"Output\s+\S+\[(\d+)\]", det)
                        if m_out:
                            bad_idx = int(m_out.group(1))
                            if 0 <= bad_idx < len(pairs):
                                kept = [p for idx, p in enumerate(pairs) if idx != bad_idx]
                    if len(kept) == len(pairs) or (use_o and len(kept) * 2 < len(pairs)):
                        return False, None, None, None, None, len(target_cb)
                    pairs = kept
                    continue
                return False, None, None, None, None, len(target_cb)
            return False, None, None, None, None, len(target_cb)

        def solve_one_cut(cut_idx: int, nm: str, direct_ups: list[str]) -> tuple[str, bool, list | None, list | None, dict | None, dict | None]:
            if left() <= 0.4:
                return nm, False, None, None, None, None
            raw_cbits = cand_wires[nm]
            ok, fo, fc, fex_c, fex_o, n_tgt = try_prove_local(f"c{cut_idx}a", nm, raw_cbits, direct_ups)
            cov = (len(fc or []) + len(fex_c or {})) if ok else 0
            # Topological Peel-Back: if multi-layer direct_ups left unmatched live bits,
            # peel the shallowest DAG layer to remove early-stage free-cut over-approximation.
            if direct_ups and (not ok or cov < n_tgt) and left() > 1.0:
                layers = sorted({dag_layer[u] for u in direct_ups})
                if len(layers) > 1:
                    peeled_ups = [u for u in direct_ups if dag_layer[u] > layers[0]]
                    ok2, fo2, fc2, fex_c2, fex_o2, _ = try_prove_local(f"c{cut_idx}p", nm, raw_cbits, peeled_ups)
                    cov2 = (len(fc2 or []) + len(fex_c2 or {})) if ok2 else 0
                    if ok2 and cov2 > cov:
                        ok, fo, fc, fex_c, fex_o = ok2, fo2, fc2, fex_c2, fex_o2
            if not ok and direct_ups and left() > 1.0:
                ok, fo, fc, fex_c, fex_o, _ = try_prove_local(f"c{cut_idx}f", nm, raw_cbits, [], cec_to=8.0)
            return nm, ok, fo, fc, fex_c, fex_o

        cut_counter = 0
        for lyr in sorted(layer_groups):
            if left() <= 0.5:
                break
            names_in_layer = layer_groups[lyr]
            jobs = []
            for nm in names_in_layer:
                cut_counter += 1
                dups = [u for u in order if u in direct_proved_deps(cand_wires[nm])]
                jobs.append((cut_counter, nm, dups))
            if len(jobs) == 1:
                _, nm, dups = jobs[0]
                _, ok, fo, fc, fex_c, fex_o = solve_one_cut(jobs[0][0], nm, dups)
                if ok and (fo or fex_c):
                    proved_o[nm] = fo or []
                    proved_c[nm] = fc or []
                    proved_exact_c[nm] = fex_c or {}
                    proved_exact_o[nm] = fex_o or {}
            else:
                # Pre-warm shared local orig sim cache once before parallel layer execution
                warmed_keys: set[tuple[str, ...]] = set()
                for _, _, dups in jobs:
                    tk = tuple(dups)
                    if tk not in warmed_keys and left() > 0.5:
                        warmed_keys.add(tk)
                        uo_w, _ = _merge_cut_groups(dups, proved_o, proved_c)
                        oe_w: dict[int, tuple] = {}
                        for u in dups:
                            for on, sub in proved_exact_o.get(u, {}).items():
                                oe_w.setdefault(on, sub)
                        get_local_sigs(dups, uo_w, oe_w)
                with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
                    futs = [pool.submit(solve_one_cut, ci, nm, dups) for ci, nm, dups in jobs]
                    for fut in futs:
                        nm, ok, fo, fc, fex_c, fex_o = fut.result()
                        if ok and (fo or fex_c):
                            proved_o[nm] = fo or []
                            proved_c[nm] = fc or []
                            proved_exact_c[nm] = fex_c or {}
                            proved_exact_o[nm] = fex_o or {}

        if not proved_o or left() <= 0.3:
            return _unknown("no cuts proved or deadline reached", len(proved_o), len(order))

        # Final residual with Topological-Layer Peel-Back (100% sound: every PO bit formally proved!)
        remaining = list(range(len(orig_pos_aligned)))
        active_ups = [u for u in order if u in direct_proved_deps(cand_pos_aligned)]
        step_idx = 0
        while remaining and active_ups and left() > 0.3:
            ro, rc = _merge_cut_groups(active_ups, proved_o, proved_c)
            rexc: dict[int, tuple] = {}
            rexo: dict[int, tuple] = {}
            for u in active_ups:
                for cb, sub in proved_exact_c.get(u, {}).items():
                    rexc.setdefault(cb, sub)
                for on, sub in proved_exact_o.get(u, {}).items():
                    rexo.setdefault(on, sub)
            o_sub = _build_multi_cut_view(
                orig_work, [Word("r", [orig_pos_aligned[i] for i in remaining], False)],
                ro, rexo, drv=orig_work_drv,
            )
            c_sub = _build_multi_cut_view(
                cand, [Word("r", [cand_pos_aligned[i] for i in remaining], False)],
                rc, rexc, drv=cand_drv, pi_words_ordered=cand_in_ordered,
            )
            rpats = generate_multi_density_patterns(o_sub.in_words, n_random=256, seed=7777 + step_idx)
            rlanes = (len(rpats) + 63) // 64
            rmask = np.uint64((1 << (len(rpats) % 64)) - 1) if len(rpats) % 64 else np.uint64(0xFFFFFFFFFFFFFFFF)
            rmvec = np.array([0xFFFFFFFFFFFFFFFF] * (rlanes - 1) + [int(rmask)], dtype=np.uint64)
            pv_ro: dict[int, np.ndarray] = {}
            pv_rc: dict[int, np.ndarray] = {}
            c_sub_in = {w.name: w for w in c_sub.in_words}
            for wo in o_sub.in_words:
                vals = [p[wo.name] for p in rpats]
                pv_ro.update(pack_word_values(wo, vals, rlanes))
                pv_rc.update(pack_word_values(c_sub_in[wo.name], vals, rlanes))
            vo_r = simulate(o_sub, pv_ro, rlanes)
            vc_r = simulate(c_sub, pv_rc, rlanes)
            clean = [
                idx for idx, ob, cb in zip(remaining, o_sub.pos, c_sub.pos)
                if not np.any((vo_r[ob] ^ vc_r[cb]) & rmvec)
            ]
            if clean and left() > 0.3:
                o_cl = o_sub if len(clean) == len(remaining) else _build_multi_cut_view(
                    orig_work, [Word("rc", [orig_pos_aligned[i] for i in clean], False)],
                    ro, rexo, drv=orig_work_drv,
                )
                c_cl = c_sub if len(clean) == len(remaining) else _build_multi_cut_view(
                    cand, [Word("rc", [cand_pos_aligned[i] for i in clean], False)],
                    rc, rexc, drv=cand_drv, pi_words_ordered=cand_in_ordered,
                )
                oa = root / f"o_res_{step_idx}.aig"
                ca = root / f"c_res_{step_idx}.aig"
                sca.write_named_aig(o_cl, o_cl.in_words, o_cl.out_words, oa)
                sca.write_named_aig(c_cl, c_cl.in_words, c_cl.out_words, ca)
                st_r, _ = _abc_cec(
                    str(oa), str(ca), min(25.0, max(0.1, left())), cancel_event=cancel_event
                )
                if st_r == "equiv" and left() > 0:
                    clean_set = set(clean)
                    remaining = [i for i in remaining if i not in clean_set]
                    if not remaining:
                        break
            layers = sorted({dag_layer[u] for u in active_ups})
            if len(layers) <= 1:
                break
            active_ups = [u for u in active_ups if dag_layer[u] > layers[0]]
            step_idx += 1

        if not remaining and left() > 0:
            if store is not None and store._db_path is not None:
                for w in orig.out_words:
                    o_sha = canonical_cone_digest(orig, w.bits)
                    c_sha = canonical_cone_digest(cand, cand_out_by_name[w.name].bits)
                    ckey = store.cert_key(o_sha, c_sha, {}, scope="po")
                    store.put_proved_cert(ckey, "auto-word-frontier-cec")
            return {
                "status": "proved",
                "method": "auto-word-frontier-cec",
                "proved_cuts": len(proved_o),
                "total_candidate_cuts": len(order),
                "outputs": [
                    {"po": w.name, "width": w.width, "status": "proved", "method": "auto-word-frontier-cec"}
                    for w in orig.out_words
                ],
                "seconds": round(time.monotonic() - started, 4),
            }
        return _unknown(
            f"residual unproved ({len(remaining)}/{len(orig_pos_aligned)} output bits remaining)",
            len(proved_o),
            len(order),
        )
