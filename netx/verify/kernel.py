"""Unified minimal-kernel combinational equivalence solver.

One compact 4-level obligation solver shared by whole-design checks, individual
outputs, compositional cuts, and split leaves:
  L0: CEX regression bank + multi-density bit-parallel simulation (fast refutation)
  L1: Chunked 64-lane SIMD Complete-Domain Exact Evaluation (EPS, Chen'25, <=2^24)
  L2: Auto-Polynomial RTL spec extraction + &dc2-normalized SCA (Kaufmann'19 / Evans'26)
  L3: Adaptive multi-engine CEC (&dc2-normalized + Disch'07 ordered per-output + cache)

Soundness invariant: ONLY complete formal decisions promote to `proved`; any
timeout, bound, or incomplete simulation stays `unknown`.
"""
from __future__ import annotations

import hashlib
import os
import random
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Netlist, Word
from netx.circuit.sim import pack_word_values, simulate, unpack_word_values
from . import arith, sca
from .bit_pair import _counter_inputs
from .cache import VerifyStore, canonical_cone_digest
from .cec import ABC, EXHAUSTIVE_CASES, _abc_cec, _abc_dcec, _gated, _parse_cex, _to_aig, netlist_to_verilog


_SIM_DENSITIES = (0.02, 0.1, 0.25, 0.5, 0.75, 0.9, 0.98)
_NATIVE_KIND_CODE = {
    "not": 0, "buf": 1, "and": 2, "nand": 3,
    "or": 4, "nor": 5, "xor": 6, "xnor": 7,
}


def effective_verify_workers(max_workers: int = 4) -> int:
    """Return allowed verifier concurrency respecting explicit knobs & single-core affinity.

    Precedence:
      1. `NETX_VERIFY_WORKERS` env var (positive integer, clamped to `[1, max_workers]`).
      2. `NETX_ARISCA_MODE=single` (single-core evaluation mode) -> `1`.
      3. OS CPU affinity (`os.sched_getaffinity(0)`, e.g. `taskset -c 0`) -> `min(len, max_workers)`.
      4. Fallback: `1`.
    """
    cap = max(1, int(max_workers))
    raw = os.environ.get("NETX_VERIFY_WORKERS", "").strip()
    if raw:
        try:
            val = int(raw)
            if val >= 1:
                return min(cap, val)
        except ValueError:
            pass
    if os.environ.get("NETX_ARISCA_MODE", "").strip().lower() == "single":
        return 1
    try:
        aff = os.sched_getaffinity(0)
        return min(cap, max(1, len(aff)))
    except (AttributeError, OSError):
        return min(cap, max(1, (os.cpu_count() or 1) // 2))


def compile_native_circuit(nl: Netlist):
    """Compile a combinational Netlist into a compacted C++ `NativeCircuit` for SIMD evaluation.

    Returns `(native_circuit, net_id_to_compact_id)` or `None` if native extension is
    unavailable or a gate kind is unsupported. Compacts sparse net IDs to `0..N-1` so
    cofactor/cut sub-netlists keep minimal L1/L2 cache footprint.
    """
    try:
        import netx._native as native
    except Exception:
        return None
    try:
        gates = nl.topo_gates()
    except Exception:
        return None
    live: dict[int, int] = {}

    def cid(n: int) -> int:
        v = live.get(n)
        if v is None:
            v = len(live)
            live[n] = v
        return v

    for b in nl.pis:
        cid(b)
    c0 = cid(nl.const0) if nl.const0 is not None else -1
    c1 = cid(nl.const1) if nl.const1 is not None else -1
    kinds: list[int] = []
    outs: list[int] = []
    offs: list[int] = [0]
    ins: list[int] = []
    for g in gates:
        code = _NATIVE_KIND_CODE.get(g.kind)
        if code is None:
            return None
        kinds.append(code)
        for x in g.ins:
            ins.append(cid(x))
        offs.append(len(ins))
        outs.append(cid(g.out))
    for b in nl.pos:
        cid(b)
    if not live:
        return None
    try:
        nc = native.NativeCircuit(
            len(live), c0, c1, kinds, outs, offs, ins,
            [live[b] for b in nl.pis], [], [],
            [w.name for w in nl.in_words],
            [[live[b] for b in w.bits] for w in nl.in_words],
        )
    except Exception:
        return None
    return nc, live


def _corner_values(width: int) -> list[int]:
    m = (1 << width) - 1
    vs = {0, 1, 2, m, m - 1, 1 << (width - 1), (1 << (width - 1)) - 1}
    if width > 1:
        vs.add((1 << (width - 1)) + 1)
    return [v & m for v in sorted(vs)]


def _random_density_int(width: int, prob: float, rng: random.Random) -> int:
    if width <= 64:
        val = 0
        for i in range(width):
            if rng.random() < prob:
                val |= 1 << i
        return val
    # Fast exact-density generator for wide buses (e.g. 1001-bit voter, 256-bit hyp)
    k = max(0, min(width, int(round(prob * width)) + rng.randint(-2, 2)))
    if k == 0:
        return 0
    if k == width:
        return (1 << width) - 1
    val = 0
    for idx in rng.sample(range(width), k):
        val |= 1 << idx
    return val


def generate_multi_density_patterns(
    in_words: list[Word],
    *,
    legal: dict[str, list[int]] | None = None,
    cex_bank: list[dict[str, int]] | tuple[dict[str, int], ...] = (),
    n_random: int = 256,
    seed: int = 12345,
) -> list[dict[str, int]]:
    """Build compact pattern batch: CEX bank -> corners -> multi-density -> uniform random."""
    rng = random.Random(seed)
    legal = legal or {}
    names = [w.name for w in in_words]
    widths = {w.name: w.width for w in in_words}
    pats: list[dict[str, int]] = []

    def valid(p: dict[str, int]) -> bool:
        if set(p) != set(names):
            return False
        for nm, values in legal.items():
            if nm in p and p[nm] not in values:
                return False
        return True

    for p in cex_bank:
        if isinstance(p, dict) and valid(p):
            pats.append({nm: int(p[nm]) & ((1 << widths[nm]) - 1) for nm in names})

    # Corners (all-0, all-1, alternating, one-hot edge cases)
    corners = {nm: (legal[nm] if nm in legal else _corner_values(widths[nm])) for nm in names}
    for idx in range(min(32, max((len(v) for v in corners.values()), default=0))):
        pats.append({nm: corners[nm][idx % len(corners[nm])] for nm in names})
    for _ in range(32):
        pats.append({nm: rng.choice(corners[nm]) for nm in names})

    # Varied Hamming-weight densities (crucial for popcount/threshold/priority/sparse logic)
    n_per_density = max(8, n_random // (2 * len(_SIM_DENSITIES)))
    for prob in _SIM_DENSITIES:
        for _ in range(n_per_density):
            pats.append({
                nm: (rng.choice(legal[nm]) if nm in legal else _random_density_int(widths[nm], prob, rng))
                for nm in names
            })

    # Uniform random + small-magnitude random
    for _ in range(max(64, n_random // 2)):
        pats.append({
            nm: (rng.choice(legal[nm]) if nm in legal else rng.getrandbits(widths[nm]))
            for nm in names
        })
    for _ in range(32):
        pats.append({
            nm: (rng.choice(legal[nm]) if nm in legal else rng.getrandbits(min(8, widths[nm])))
            for nm in names
        })
    return pats


def multi_density_sim_refute(
    orig: Netlist,
    cand: Netlist,
    *,
    legal: dict[str, list[int]] | None = None,
    cex_bank: list[dict[str, int]] | tuple[dict[str, int], ...] = (),
    n_random: int = 256,
    max_cexs: int = 4,
    seed: int = 12345,
) -> dict:
    """L0 fast bit-parallel simulation filter across all public outputs.

    Returns dict with keys:
      status: 'cex' | 'no-cex'
      cexs: list of up to `max_cexs` distinct failing records
      patterns_tested: int
      seconds: float
    """
    started = time.monotonic()
    pats = generate_multi_density_patterns(
        orig.in_words, legal=legal, cex_bank=cex_bank, n_random=n_random, seed=seed
    )
    if not pats:
        return {"status": "no-cex", "cexs": [], "patterns_tested": 0, "seconds": time.monotonic() - started}
    n_pat = len(pats)
    n_lanes = (n_pat + 63) // 64
    in_vals = {w.name: [p[w.name] for p in pats] for w in orig.in_words}

    from .elaborate import sim_netlist

    v_orig = sim_netlist(orig, in_vals, n_lanes, prefer_native=False)
    v_cand = sim_netlist(cand, in_vals, n_lanes, prefer_native=False)
    cand_outs = {w.name: w for w in cand.out_words}

    diff_lanes = np.zeros(n_lanes, dtype=np.uint64)
    per_po_diff: dict[str, np.ndarray] = {}
    for w in orig.out_words:
        cw = cand_outs[w.name]
        d = np.zeros(n_lanes, dtype=np.uint64)
        for bo, bc in zip(w.bits, cw.bits):
            d |= v_orig[bo] ^ v_cand[bc]
        if n_pat % 64:
            d[-1] &= np.uint64((1 << (n_pat % 64)) - 1)
        per_po_diff[w.name] = d
        diff_lanes |= d

    bad_lanes = np.flatnonzero(diff_lanes)
    if len(bad_lanes) == 0:
        return {"status": "no-cex", "cexs": [], "patterns_tested": n_pat, "seconds": time.monotonic() - started}

    # Collect up to `max_cexs` distinct failing patterns (with exact orig/cand outputs)
    cexs = []
    seen_idx = set()
    for lane in bad_lanes:
        lane = int(lane)
        mask = int(diff_lanes[lane])
        while mask and len(cexs) < max_cexs:
            low = mask & -mask
            bit = low.bit_length() - 1
            mask ^= low
            pidx = lane * 64 + bit
            if pidx >= n_pat or pidx in seen_idx:
                continue
            seen_idx.add(pidx)
            failing = []
            orig_out = {}
            cand_out = {}
            for w in orig.out_words:
                if (int(per_po_diff[w.name][lane]) >> bit) & 1:
                    failing.append(w.name)
                    cw = cand_outs[w.name]
                    vo = sum(((int(v_orig[b][lane]) >> bit) & 1) << i for i, b in enumerate(w.bits))
                    vc = sum(((int(v_cand[b][lane]) >> bit) & 1) << i for i, b in enumerate(cw.bits))
                    orig_out[w.name] = vo
                    cand_out[w.name] = vc
            cexs.append({
                "inputs": pats[pidx],
                "failing_outputs": failing,
                "original_outputs": orig_out,
                "candidate_outputs": cand_out,
                "from_cex_bank": pidx < len(cex_bank),
            })
        if len(cexs) >= max_cexs:
            break
    return {
        "status": "cex",
        "cexs": cexs,
        "patterns_tested": n_pat,
        "seconds": time.monotonic() - started,
    }


def _legal_case_count(in_words: list[Word], legal: dict[str, list[int]] | None, cap: int) -> int:
    legal = legal or {}
    total = 1
    for w in in_words:
        total *= len(legal[w.name]) if w.name in legal else (1 << w.width)
        if total > cap:
            return total
    return total


def eps_prove_pair(
    orig: Netlist,
    cand: Netlist,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    max_bits: int = 24,
    chunk_patterns: int = 1 << 16,
) -> dict:
    """L1 Chunked 64-lane SIMD Complete-Domain Exact Evaluator (EPS, Chen'25 Alg. 1).

    Exhaustively simulates BOTH lowered AIGs over every legal assignment when
    the complete domain fits within 2^max_bits (default 2^24 = 16,777,216).
    """
    started = time.monotonic()
    deadline = started + timeout
    max_cases = min(EXHAUSTIVE_CASES, 1 << max_bits)
    legal = {nm: v for nm, v in (legal or {}).items() if nm in {w.name for w in orig.in_words}}
    total = _legal_case_count(orig.in_words, legal, max_cases)
    report = {
        "status": "unknown",
        "method": "chunked-simd-exhaustive-aig-pair",
        "planned_patterns": total,
        "covered_patterns": 0,
        "counterexample": None,
    }
    if total > max_cases or total <= 0:
        report["reason"] = f"domain {total} exceeds exact simulation bound {max_cases}"
        report["seconds"] = time.monotonic() - started
        return report

    # Align input word order between orig and cand
    cand_in = {w.name: w for w in cand.in_words}
    cand_out = {w.name: w for w in cand.out_words}
    orig_pis = [b for w in orig.in_words for b in w.bits]
    cand_pis = [b for w in orig.in_words for b in cand_in[w.name].bits]
    if len(orig_pis) != len(cand_pis):
        report["reason"] = "PI bit count mismatch"
        report["seconds"] = time.monotonic() - started
        return report

    use_counter = not legal
    radices = [len(legal[w.name]) if w.name in legal else (1 << w.width) for w in orig.in_words]
    widths_by_name = {w.name: w.width for w in orig.in_words}
    tables_u64 = {
        nm: np.array(vals, dtype=np.uint64)
        for nm, vals in legal.items()
        if widths_by_name.get(nm, 0) <= 64 and all(0 <= int(v) < (1 << 64) for v in vals)
    }
    tables_py = {nm: [int(v) for v in vals] for nm, vals in legal.items() if nm not in tables_u64}
    chain = "0" * 64

    # Prefer compacted C++ NativeCircuit SIMD evaluation (4x-10x faster, L1/L2 cache tuned)
    nat_o = compile_native_circuit(orig)
    nat_c = compile_native_circuit(cand) if nat_o is not None else None
    use_native = nat_o is not None and nat_c is not None
    if use_native:
        nc_o, live_o = nat_o
        nc_c, live_c = nat_c
        nat_orig_pis = [live_o[b] for b in orig_pis]
        nat_cand_pis = [live_c[b] for b in cand_pis]
        nat_orig_pos = [live_o[b] for w in orig.out_words for b in w.bits]
        nat_cand_pos = [live_c[b] for w in orig.out_words for b in cand_out[w.name].bits]
        eff_chunk = min(chunk_patterns, 8192)
    else:
        eff_chunk = chunk_patterns

    from .cec import _pack
    for start in range(0, total, eff_chunk):
        if time.monotonic() >= deadline:
            report["reason"] = "EPS exhaustive deadline"
            report["seconds"] = time.monotonic() - started
            return report
        count = min(eff_chunk, total - start)
        lanes = (count + 63) // 64
        if use_counter:
            orig_inputs = _counter_inputs(orig_pis, start, count)
            if not use_native:
                cand_inputs = {cb: orig_inputs[ob] for ob, cb in zip(orig_pis, cand_pis)}
        else:
            index = np.arange(start, start + count, dtype=np.uint64)
            orig_inputs = {}
            cand_inputs = {}
            for w, radix in zip(orig.in_words, radices):
                digit = index % np.uint64(radix)
                index = index // np.uint64(radix)
                cw = cand_in[w.name]
                if w.name in tables_py:
                    vals_py = tables_py[w.name]
                    raw_py = [vals_py[d] for d in digit.tolist()]
                    for i, (ob, cb) in enumerate(zip(w.bits, cw.bits)):
                        bit_arr = np.fromiter(((v >> i) & 1 for v in raw_py), dtype=np.int64, count=count)
                        packed = _pack(bit_arr, lanes)
                        orig_inputs[ob] = packed
                        if not use_native:
                            cand_inputs[cb] = packed
                else:
                    raw = tables_u64[w.name][digit] if w.name in tables_u64 else digit
                    for i, (ob, cb) in enumerate(zip(w.bits, cw.bits)):
                        packed = _pack(((raw >> np.uint64(i)) & np.uint64(1)).astype(np.int64), lanes)
                        orig_inputs[ob] = packed
                        if not use_native:
                            cand_inputs[cb] = packed

        if use_native:
            if orig_pis:
                pi_mat = np.ascontiguousarray(np.vstack([orig_inputs[ob] for ob in orig_pis]), dtype=np.uint64)
            else:
                pi_mat = np.zeros((0, lanes), dtype=np.uint64)
            res_o = nc_o.eval_numpy_2state(nat_orig_pis, pi_mat)
            if time.monotonic() >= deadline:
                report["reason"] = "EPS exhaustive deadline"
                report["seconds"] = time.monotonic() - started
                return report
            res_c = nc_c.eval_numpy_2state(nat_cand_pis, pi_mat)
            po_o = res_o[nat_orig_pos]
            po_c = res_c[nat_cand_pos]
            diff = np.bitwise_or.reduce(po_o ^ po_c, axis=0) if len(nat_orig_pos) else np.zeros(lanes, dtype=np.uint64)
            out_hash = hashlib.sha256(np.ascontiguousarray(po_o).tobytes())
        else:
            v_orig = simulate(orig, orig_inputs, lanes)
            if time.monotonic() >= deadline:
                report["reason"] = "EPS exhaustive deadline"
                report["seconds"] = time.monotonic() - started
                return report
            v_cand = simulate(cand, cand_inputs, lanes)
            diff = np.zeros(lanes, dtype=np.uint64)
            out_hash = hashlib.sha256()
            for w in orig.out_words:
                cw = cand_out[w.name]
                for bo, bc in zip(w.bits, cw.bits):
                    diff |= v_orig[bo] ^ v_cand[bc]
                    out_hash.update(v_orig[bo].tobytes())
        if count % 64:
            diff[-1] &= np.uint64((1 << (count % 64)) - 1)
        wrong = np.flatnonzero(diff)
        if len(wrong):
            lane = int(wrong[0])
            bits = int(diff[lane])
            offset = (bits & -bits).bit_length() - 1
            pattern = start + lane * 64 + offset
            cex = {}
            if use_counter:
                pos = 0
                for w in orig.in_words:
                    cex[w.name] = (pattern >> pos) & ((1 << w.width) - 1)
                    pos += w.width
            else:
                idx_val = pattern
                for w, radix in zip(orig.in_words, radices):
                    d = idx_val % radix
                    idx_val //= radix
                    cex[w.name] = int(legal[w.name][d]) if w.name in legal else int(d)
            failing = []
            for w in orig.out_words:
                cw = cand_out[w.name]
                if use_native:
                    vo = sum(((int(res_o[live_o[b], lane]) >> offset) & 1) << i for i, b in enumerate(w.bits))
                    vc = sum(((int(res_c[live_c[b], lane]) >> offset) & 1) << i for i, b in enumerate(cw.bits))
                else:
                    vo = sum(((int(v_orig[b][lane]) >> offset) & 1) << i for i, b in enumerate(w.bits))
                    vc = sum(((int(v_cand[b][lane]) >> offset) & 1) << i for i, b in enumerate(cw.bits))
                if vo != vc:
                    failing.append(w.name)
            report.update(
                status="refuted",
                counterexample=cex,
                failing_outputs=failing,
                covered_patterns=start + count,
                seconds=time.monotonic() - started,
            )
            return report
        report["covered_patterns"] += count
        chain = hashlib.sha256(f"{chain}:{start}:{count}:{out_hash.hexdigest()}".encode()).hexdigest()

    if report["covered_patterns"] == total and time.monotonic() < deadline:
        report.update(status="proved", complete=True, coverage_digest=chain)
    else:
        report["reason"] = "EPS deadline or incomplete coverage"
    report["seconds"] = time.monotonic() - started
    return report


def _poly_to_arisca_spec(
    poly: dict,
    in_words: list[Word],
    width: int,
) -> tuple[str | None, list[Word], bool]:
    """Convert an exact PolynomialRTL bit-monomial map into a compact Arisca spec.

    Recognizes common word-level factorizations (a*b, a*a, linear sums / popcounts,
    sum of squares) for fast Arisca parsing while falling back cleanly to exact
    bit-monomial sum when small enough. Always verifies exact polynomial equality
    modulo 2^width before returning a spec!
    """
    from . import polynomial_rtl

    widths = {w.name: w.width for w in in_words}
    mod = 1 << width
    norm = {k: v % mod for k, v in poly.items() if v % mod}

    def check_word_expr(expr, signed=None):
        signed = signed or set()
        try:
            expected = polynomial_rtl.specification(expr, widths, width, signed, cap=200_000)
        except Exception:
            return False
        return {k: v % mod for k, v in expected.items() if v % mod} == norm

    from netx.expr import ast

    # Fast exact algebraic structural checks (0 overfitting — general polynomial identities)
    used_words = sorted({nm for k in norm if k is not None for (nm, _bit) in k})
    offsets = {}
    pos = 0
    for w in in_words:
        offsets[w.name] = (pos, w.width)
        pos += w.width

    # 1. Exact n x n product a * b (unsigned or signed)
    if len(used_words) == 2:
        a, b = used_words
        wa, wb = widths[a], widths[b]
        for signed_pair in (set(), {a, b}):
            if check_word_expr(ast.Mul(ast.Var(a), ast.Var(b)), signed_pair):
                in_order = [w for w in in_words if w.name in (a, b)]
                if wa == wb and width == 2 * wa:
                    return f"[{wa}]*[{wb}]", in_order, bool(signed_pair)
                oa, _ = offsets[a]
                ob, _ = offsets[b]
                if not signed_pair:
                    return f"[{wa}:{oa}]*[{wb}:{ob}]", list(in_words), False

    # 2. Exact squarer a * a (unsigned or signed)
    if len(used_words) == 1:
        a = used_words[0]
        wa = widths[a]
        oa, _ = offsets[a]
        for signed_set in (set(), {a}):
            if check_word_expr(ast.Mul(ast.Var(a), ast.Var(a)), signed_set):
                if not signed_set:
                    return f"[{wa}:{oa}]*[{wa}:{oa}]", list(in_words), False
                return f"([{wa}:{oa}]-{1<<wa}*[1:{oa+wa-1}])*([{wa}:{oa}]-{1<<wa}*[1:{oa+wa-1}])", list(in_words), False

    # 3. Exact sum of squares a*a + b*b
    if len(used_words) == 2:
        a, b = used_words
        wa, wb = widths[a], widths[b]
        oa, _ = offsets[a]
        ob, _ = offsets[b]
        if check_word_expr(ast.Add(ast.Mul(ast.Var(a), ast.Var(a)), ast.Mul(ast.Var(b), ast.Var(b)))):
            return f"([{wa}:{oa}]*[{wa}:{oa}])+([{wb}:{ob}]*[{wb}:{ob}])", list(in_words), False

    # 3b. Exact word-level affine / weighted linear combination: c0 + sum(c_i * word_i)
    if used_words and all(mon is None or len(mon) == 1 for mon in norm):
        lin_terms = []
        expr_nodes = []
        half = mod >> 1
        const_val = norm.get(None, 0)
        if const_val:
            c0 = const_val - mod if const_val >= half else const_val
            lin_terms.append(f"({c0})" if c0 < 0 else str(c0))
            expr_nodes.append(ast.Const(const_val))
        word_ok = True
        for nm in used_words:
            wn = widths[nm]
            on, _ = offsets[nm]
            c_lsb = norm.get(frozenset({(nm, 0)}), 0)
            # Every bit b of word nm must carry coefficient (c_lsb * 2^b) mod 2^width
            if c_lsb == 0:
                word_ok = False
                break
            for b in range(wn):
                expected_c = (c_lsb << b) % mod
                actual_c = norm.get(frozenset({(nm, b)}), 0)
                if actual_c != expected_c:
                    word_ok = False
                    break
            if not word_ok:
                break
            cs = c_lsb - mod if c_lsb >= half else c_lsb
            wtok = f"[{wn}:{on}]"
            if cs == 1:
                lin_terms.append(wtok)
            elif cs == -1:
                lin_terms.append(f"(-{wtok})")
            else:
                lin_terms.append(f"({cs}*{wtok})")
            expr_nodes.append(ast.Mul(ast.Const(c_lsb), ast.Var(nm)) if c_lsb != 1 else ast.Var(nm))
        if word_ok and lin_terms and expr_nodes:
            lin_expr = expr_nodes[0]
            for nxt in expr_nodes[1:]:
                lin_expr = ast.Add(lin_expr, nxt)
            if check_word_expr(lin_expr):
                spec = "+".join(lin_terms)
                if len(spec) <= 65536:
                    return spec, list(in_words), False

    # 3c. General word-level degree-<=2 polynomial:
    #     c0 + sum(c_i * s(w_i)) + sum(c_ij * s(w_i) * s(w_j))
    # Supports arbitrary mixes of unsigned and two's-complement signed words (MACs, dot products, FIRs).
    # Verified by exact modular bit-polynomial subtraction (`rem == {}`) + `check_word_expr`.
    if used_words and all(mon is None or len(mon) <= 2 for mon in norm):
        half = mod >> 1

        def _signed_coeff(v: int) -> int:
            v %= mod
            return v - mod if v >= half else v

        def _w_tok(nm: str, is_s: bool) -> str:
            wn, on = widths[nm], offsets[nm][0]
            if is_s and wn > 1:
                return f"([{wn}:{on}]-{1 << wn}*[1:{on + wn - 1}])"
            return f"[{wn}:{on}]"

        def _w_ast(nm: str, is_s: bool):
            wn = widths[nm]
            if is_s and wn > 1:
                return ast.Mod2k(ast.Var(nm), wn, True)
            return ast.Var(nm)

        def _w_bit_weights(wn: int, is_s: bool) -> list[int]:
            return [-(1 << (wn - 1)) if (is_s and wn > 1 and i == wn - 1) else (1 << i) for i in range(wn)]

        rem = dict(norm)
        quad_specs: list[str] = []
        quad_asts = []
        # Group degree-2 monomials by word pair (u, v) with u <= v
        pair_mons: dict[tuple[str, str], dict[tuple[int, int], int]] = {}
        for mon, coeff in norm.items():
            if mon is not None and len(mon) == 2:
                (n1, b1), (n2, b2) = sorted(mon)
                pair_mons.setdefault((n1, n2), {})[(b1, b2)] = coeff

        quad_ok = True
        for (u, v), bmap in sorted(pair_mons.items()):
            wu, wv = widths[u], widths[v]
            if u != v:
                c00 = bmap.get((0, 0), 0)
                if c00 == 0:
                    quad_ok = False
                    break
                matched_s = None
                s_opts_u = (False, True) if wu > 1 else (False,)
                s_opts_v = (False, True) if wv > 1 else (False,)
                for su in s_opts_u:
                    bw_u = _w_bit_weights(wu, su)
                    for sv in s_opts_v:
                        bw_v = _w_bit_weights(wv, sv)
                        ok_pair = True
                        for a in range(wu):
                            ca = (c00 * bw_u[a]) % mod
                            for b in range(wv):
                                exp_c = (ca * bw_v[b]) % mod
                                if bmap.get((a, b), 0) != exp_c:
                                    ok_pair = False
                                    break
                            if not ok_pair:
                                break
                        if ok_pair:
                            matched_s = (su, sv)
                            break
                    if matched_s is not None:
                        break
                if matched_s is None:
                    quad_ok = False
                    break
                su, sv = matched_s
                bw_u = _w_bit_weights(wu, su)
                bw_v = _w_bit_weights(wv, sv)
                for a in range(wu):
                    for b in range(wv):
                        k = frozenset({(u, a), (v, b)})
                        nv = (rem.get(k, 0) - c00 * bw_u[a] * bw_v[b]) % mod
                        if nv:
                            rem[k] = nv
                        else:
                            rem.pop(k, None)
                cs = _signed_coeff(c00)
                ptok = f"({_w_tok(u, su)}*{_w_tok(v, sv)})"
                if cs == 1:
                    quad_specs.append(ptok)
                    quad_asts.append(ast.Mul(_w_ast(u, su), _w_ast(v, sv)))
                elif cs == -1:
                    quad_specs.append(f"(-{ptok})")
                    quad_asts.append(ast.Neg(ast.Mul(_w_ast(u, su), _w_ast(v, sv))))
                else:
                    quad_specs.append(f"({cs}*{ptok})")
                    quad_asts.append(ast.Mul(ast.Const(c00), ast.Mul(_w_ast(u, su), _w_ast(v, sv))))
            else:
                # Square term c * u * u: cross term (0, 1) has coeff (4 * c) mod 2^width
                c01 = bmap.get((0, 1), 0)
                if wu < 2 or (c01 & 3) != 0:
                    quad_ok = False
                    break
                base_c = c01 >> 2
                step_c = 1 << max(0, width - 2)
                cands_c = [(base_c + k * step_c) % mod for k in range(4)]
                matched_sq = None
                for su in ((False, True) if wu > 1 else (False,)):
                    bw_u = _w_bit_weights(wu, su)
                    for cc in cands_c:
                        if cc == 0:
                            continue
                        ok_sq = True
                        for a in range(wu):
                            for b in range(a + 1, wu):
                                exp_c = (2 * cc * bw_u[a] * bw_u[b]) % mod
                                if bmap.get((a, b), 0) != exp_c:
                                    ok_sq = False
                                    break
                            if not ok_sq:
                                break
                        if ok_sq:
                            # Prefer cc whose diagonal matches linear bit 0 (leaves smallest residual)
                            if (rem.get(frozenset({(u, 0)}), 0) - cc) % mod == 0 or matched_sq is None:
                                matched_sq = (cc, su)
                                if (rem.get(frozenset({(u, 0)}), 0) - cc) % mod == 0:
                                    break
                    if matched_sq is not None and (rem.get(frozenset({(u, 0)}), 0) - matched_sq[0]) % mod == 0:
                        break
                if matched_sq is None:
                    quad_ok = False
                    break
                cc, su = matched_sq
                bw_u = _w_bit_weights(wu, su)
                for a in range(wu):
                    k1 = frozenset({(u, a)})
                    nv1 = (rem.get(k1, 0) - cc * bw_u[a] * bw_u[a]) % mod
                    if nv1:
                        rem[k1] = nv1
                    else:
                        rem.pop(k1, None)
                    for b in range(a + 1, wu):
                        k2 = frozenset({(u, a), (u, b)})
                        nv2 = (rem.get(k2, 0) - 2 * cc * bw_u[a] * bw_u[b]) % mod
                        if nv2:
                            rem[k2] = nv2
                        else:
                            rem.pop(k2, None)
                cs = _signed_coeff(cc)
                utok = _w_tok(u, su)
                ptok = f"({utok}*{utok})"
                if cs == 1:
                    quad_specs.append(ptok)
                    quad_asts.append(ast.Mul(_w_ast(u, su), _w_ast(u, su)))
                elif cs == -1:
                    quad_specs.append(f"(-{ptok})")
                    quad_asts.append(ast.Neg(ast.Mul(_w_ast(u, su), _w_ast(u, su))))
                else:
                    quad_specs.append(f"({cs}*{ptok})")
                    quad_asts.append(ast.Mul(ast.Const(cc), ast.Mul(_w_ast(u, su), _w_ast(u, su))))

        if quad_ok and quad_specs:
            # Remaining terms must be purely constant + degree-1 linear words
            lin_specs: list[str] = []
            lin_asts = []
            c0_rem = rem.pop(None, 0) % mod
            if c0_rem:
                c0s = _signed_coeff(c0_rem)
                lin_specs.append(f"({c0s})" if c0s < 0 else str(c0s))
                lin_asts.append(ast.Const(c0_rem))
            rem_words = sorted({nm for k in rem if k is not None for (nm, _b) in k})
            lin_ok = all(k is not None and len(k) == 1 for k in rem)
            if lin_ok:
                for nm in rem_words:
                    wn = widths[nm]
                    c_lsb = rem.get(frozenset({(nm, 0)}), 0)
                    if c_lsb == 0:
                        lin_ok = False
                        break
                    matched_ls = None
                    for sw in ((False, True) if wn > 1 else (False,)):
                        bw = _w_bit_weights(wn, sw)
                        if all(rem.get(frozenset({(nm, b)}), 0) == (c_lsb * bw[b]) % mod for b in range(wn)):
                            matched_ls = sw
                            break
                    if matched_ls is None:
                        lin_ok = False
                        break
                    for b in range(wn):
                        rem.pop(frozenset({(nm, b)}), None)
                    cs = _signed_coeff(c_lsb)
                    wtok = _w_tok(nm, matched_ls)
                    if cs == 1:
                        lin_specs.append(wtok)
                        lin_asts.append(_w_ast(nm, matched_ls))
                    elif cs == -1:
                        lin_specs.append(f"(-{wtok})")
                        lin_asts.append(ast.Neg(_w_ast(nm, matched_ls)))
                    else:
                        lin_specs.append(f"({cs}*{wtok})")
                        lin_asts.append(ast.Mul(ast.Const(c_lsb), _w_ast(nm, matched_ls)))
            if lin_ok and not rem:
                all_specs = quad_specs + lin_specs
                all_asts = quad_asts + lin_asts
                full_ast = all_asts[0]
                for nxt in all_asts[1:]:
                    full_ast = ast.Add(full_ast, nxt)
                if check_word_expr(full_ast):
                    spec = "+".join(all_specs)
                    if len(spec) <= 65536:
                        return spec, list(in_words), False

    # 4. General low-term / linear / degree-2 bit polynomial (e.g. popcount sum(A[i]), weighted sums)
    if 1 <= len(norm) <= 4096:
        terms = []
        half = mod >> 1
        for mon, coeff in sorted(norm.items(), key=lambda kv: (len(kv[0]) if kv[0] else 0, sorted(kv[0]) if kv[0] else [])):
            c = coeff - mod if coeff >= half else coeff
            if mon is None:
                terms.append(f"({c})" if c < 0 else str(c))
            else:
                factors = [f"[1:{offsets[nm][0] + bit}]" for nm, bit in sorted(mon)]
                prod = "*".join(factors)
                if c == 1:
                    terms.append(prod)
                elif c == -1:
                    terms.append(f"(-{prod})")
                else:
                    terms.append(f"({c}*{prod})")
        if terms:
            spec = "+".join(terms)
            if len(spec) <= 65536:
                return spec, list(in_words), False
    return None, list(in_words), False


def _detect_effective_low_width(
    poly: dict,
    width: int,
    cand_w: Word | None,
    cand_vals: dict[int, np.ndarray] | None,
    tail_mask: np.uint64 | None,
) -> int | None:
    """Detect if high output bits `[k..width-1]` are padding (constant 0/1 or sign-extension).

    Returns `k` with `1 <= k < width` as an untrusted hint; soundness is always
    established by formally proving `orig[k:] == cand[k:]` via ABC CEC AND
    `orig[:k] == poly mod 2^k` via Arisca SCA.
    """
    if width <= 2:
        return None
    mod = 1 << width
    half = mod >> 1
    norm = {k: v % mod for k, v in poly.items() if v % mod}

    # 1. Exact non-negative polynomial range bound (zero-extended high bits guaranteed)
    if norm and all(v < half for v in norm.values()):
        max_val = sum(norm.values())
        eff = max(1, max_val.bit_length())
        if eff < width:
            return eff

    # 2. Empirical constant-0 / constant-1 / sign-extension suffix on candidate simulation
    if cand_w is not None and cand_vals is not None and tail_mask is not None and len(cand_w.bits) == width:
        def _masked(b: int) -> np.ndarray:
            arr = cand_vals[b].copy()
            arr[-1] &= tail_mask
            return arr

        def _is_const(arr: np.ndarray) -> bool:
            if not np.any(arr):
                return True
            ones = np.full_like(arr, np.uint64(0xFFFFFFFFFFFFFFFF))
            ones[-1] &= tail_mask
            return bool(np.array_equal(arr, ones))

        # Suffix of constant high bits
        k_const = width
        while k_const > 1 and _is_const(_masked(cand_w.bits[k_const - 1])):
            k_const -= 1
        if k_const < width:
            return k_const

        # Suffix of sign-extended high bits (all equal to bit k-1)
        msb_vec = _masked(cand_w.bits[width - 1])
        k_sign = width
        while k_sign > 1 and np.array_equal(_masked(cand_w.bits[k_sign - 2]), msb_vec):
            k_sign -= 1
        if k_sign < width:
            return k_sign
    return None


def _prove_high_slice_abc(
    orig: Netlist,
    cand: Netlist,
    orig_bits: list[int],
    cand_bits: list[int],
    po_name: str,
    workdir: Path,
    timeout: float,
) -> str:
    """Formally prove `orig_bits == cand_bits` (bit-for-bit) via fast ABC CEC."""
    if not orig_bits or len(orig_bits) != len(cand_bits) or timeout <= 0.1:
        return "unknown"
    cand_in_by_name = {w.name: w for w in cand.in_words}
    cand_in_order = [cand_in_by_name[w.name] for w in orig.in_words if w.name in cand_in_by_name]
    if len(cand_in_order) != len(orig.in_words):
        return "unknown"
    o_word = Word(f"{po_name}_hi", list(orig_bits), False)
    c_word = Word(f"{po_name}_hi", list(cand_bits), False)
    _, o_cone = orig.fanin_cone(o_word.bits)
    _, c_cone = cand.fanin_cone(c_word.bits)
    o_sub = Netlist(
        orig.name, orig.n_nets, dict(orig.net_names), o_cone,
        [b for iw in orig.in_words for b in iw.bits], list(o_word.bits),
        list(orig.in_words), [o_word], orig.const0, orig.const1,
    )
    c_sub = Netlist(
        cand.name, cand.n_nets, dict(cand.net_names), c_cone,
        [b for iw in cand_in_order for b in iw.bits], list(c_word.bits),
        list(cand_in_order), [c_word], cand.const0, cand.const1,
    )
    oa = workdir / "hi_orig.aig"
    ca = workdir / "hi_cand.aig"
    sca.write_named_aig(o_sub, orig.in_words, [o_word], oa)
    sca.write_named_aig(c_sub, cand_in_order, [c_word], ca)
    st, _det = _abc_cec(str(oa), str(ca), timeout)
    return st


def auto_poly_sca_prove(
    orig: Netlist,
    cand_verilog: str,
    timeout: float,
    *,
    workdir: Path | None = None,
    cand: Netlist | None = None,
) -> dict | None:
    """L2 Automatic Polynomial-RTL + Normalized SCA (Arisca/AMulet) Prover.

    Extracts exact polynomial output specs directly from closed candidate RTL
    using `PolynomialRTL` (ZERO LLM witness required), then proves each output
    of `orig` against that exact polynomial via Arisca (with sound &dc2+cec
    normalization) / AMulet2. When an output has zero/constant/sign-extended
    high bits above active width `k < W`, formally proves the high bits via
    ABC CEC and the active low `k`-bit slice via SCA. Returns full output proof
    dict if ALL outputs prove, or partial dict if some prove, or None if
    candidate is not polynomial RTL.
    """
    from . import polynomial_rtl

    started = time.monotonic()
    deadline = started + timeout
    if timeout <= 0.5:
        return None
    try:
        mod_budget = min(timeout * 0.25, 8.0)
        module = polynomial_rtl._checked_polynomial_module(
            cand_verilog, orig.in_words, orig.out_words, mod_budget
        )
        widths = {w.name: w.width for w in orig.in_words}
        normal = polynomial_rtl.PolynomialRTL(module, widths, cap=200_000)
        actual_polys: dict[str, dict] = {}
        shifted_polys: dict[str, tuple[dict, int]] = {}
        for w in orig.out_words:
            out_bits = module["ports"][w.name]["bits"]
            try:
                actual_polys[w.name] = normal.wire(out_bits, w.width)
            except Exception:
                # General right-shifted / high-sliced polynomial output (`P >> k` or `(P >> k) ± Q`)
                sh_res = normal.shifted_wire(out_bits)
                if sh_res is not None:
                    shifted_polys[w.name] = sh_res
                    continue
                return None
    except Exception:
        return None

    cand_outs = {w.name: w for w in cand.out_words} if cand is not None else {}
    cand_vals = None
    tail_mask = None
    if cand is not None and any(w.width > 2 for w in orig.out_words):
        try:
            from .elaborate import sim_netlist

            pats = generate_multi_density_patterns(orig.in_words, n_random=128, seed=13579)
            n_pat = len(pats)
            if n_pat > 0:
                n_lanes = (n_pat + 63) // 64
                in_vals = {w.name: [p[w.name] for p in pats] for w in orig.in_words}
                cand_vals = sim_netlist(cand, in_vals, n_lanes)
                tail_mask = np.uint64((1 << (n_pat % 64)) - 1) if (n_pat % 64) else np.uint64(0xFFFFFFFFFFFFFFFF)
        except Exception:
            cand_vals = None

    outputs = []
    with tempfile.TemporaryDirectory(prefix="netx-autosca-", dir=str(workdir) if workdir else None) as td:
        root = Path(td)
        for idx, w in enumerate(orig.out_words):
            left = deadline - time.monotonic()
            if left <= 0.2:
                outputs.append({"po": w.name, "width": w.width, "status": "unknown", "reason": "autosca deadline"})
                continue
            per_po = left / max(1, len(orig.out_words) - idx)
            po_dir = root / f"po_{idx}"
            po_dir.mkdir(exist_ok=True)

            # Right-shifted / high-sliced polynomial output: certify via exact weighted residual zeta transform
            if w.name in shifted_polys:
                from . import shifted as shifted_mod

                pre_poly, shift = shifted_polys[w.name]
                sh_budget = min(30.0, per_po * 0.85, max(0.2, deadline - time.monotonic()))
                t_sh = time.monotonic()
                cert = None
                try:
                    cert = shifted_mod.prove_residual_poly(
                        orig, w, pre_poly, shift, time.monotonic() + sh_budget
                    )
                except Exception:
                    cert = None
                if cert is not None and time.monotonic() < deadline:
                    outputs.append({
                        "po": w.name,
                        "width": w.width,
                        "status": "proved",
                        "method": f"auto-shifted-poly-residual(shift={shift},support={cert['support_bits']})",
                        "seconds": round(time.monotonic() - t_sh, 4),
                    })
                else:
                    outputs.append({
                        "po": w.name,
                        "width": w.width,
                        "status": "unknown",
                        "method": "auto-shifted-poly-residual",
                        "reason": f"shifted residual proof undecided (shift={shift})",
                    })
                continue

            # Restrict PI words to this output's fanin cone + polynomial support so Arisca gets a tight AIG
            cone_pis, cone = orig.fanin_cone(w.bits)
            poly_words = {nm for mon in actual_polys[w.name] if mon is not None for (nm, _b) in mon}
            po_in_words = [iw for iw in orig.in_words if (set(iw.bits) & cone_pis) or iw.name in poly_words]
            if not po_in_words:
                po_in_words = list(orig.in_words)

            # Fast effective bit-width auto-cut: prove padded high bits via ABC CEC + active low k bits via SCA
            cw = cand_outs.get(w.name)
            eff_k = _detect_effective_low_width(actual_polys[w.name], w.width, cw, cand_vals, tail_mask)
            proved_eff = False
            if eff_k is not None and cand is not None and cw is not None and len(cw.bits) == w.width:
                hi_budget = min(per_po * 0.30, 8.0, max(0.2, deadline - time.monotonic()))
                hi_st = _prove_high_slice_abc(orig, cand, list(w.bits[eff_k:]), list(cw.bits[eff_k:]), w.name, po_dir, hi_budget)
                if hi_st == "equiv" and (deadline - time.monotonic()) > 0.3:
                    try:
                        p_k = normal.wire(module["ports"][w.name]["bits"][:eff_k], eff_k)
                        spec_k, in_order_k, is_signed_k = _poly_to_arisca_spec(p_k, po_in_words, eff_k)
                    except Exception:
                        spec_k, in_order_k, is_signed_k = None, list(po_in_words), False
                    if spec_k is not None:
                        eff_dir = po_dir / "eff_lo"
                        eff_dir.mkdir(exist_ok=True)
                        sub_w = Word(w.name, list(w.bits[:eff_k]), False)
                        _, cone_k = orig.fanin_cone(sub_w.bits)
                        sub_k = Netlist(
                            orig.name, orig.n_nets, dict(orig.net_names), cone_k,
                            [b for iw in in_order_k for b in iw.bits], list(sub_w.bits),
                            list(in_order_k), [sub_w], orig.const0, orig.const1,
                        )
                        aag_k = eff_dir / "block.aag"
                        sca.write_aag(sub_k, in_order_k, sub_w, 0, aag_k)
                        lo_budget = min(per_po * 0.65, max(0.2, deadline - time.monotonic()))
                        backend_k = "auto" if re_match_nxn(spec_k) else "arisca"
                        res_k = arith.prove_aig(aag_k, spec_k, is_signed_k, eff_dir, lo_budget, backend_k)
                        if res_k["status"] == "equiv" and time.monotonic() < deadline:
                            outputs.append({
                                "po": w.name,
                                "width": w.width,
                                "effective_width": eff_k,
                                "status": "proved",
                                "method": f"auto-poly-sca-effwidth({res_k['backend']},k={eff_k}/{w.width})",
                                "seconds": round(res_k["seconds"], 4),
                            })
                            proved_eff = True
            if proved_eff:
                continue

            spec, in_order, is_signed = _poly_to_arisca_spec(actual_polys[w.name], po_in_words, w.width)
            if spec is None:
                outputs.append({"po": w.name, "width": w.width, "status": "unknown", "reason": "non-encodable polynomial spec"})
                continue
            aag = po_dir / "block.aag"
            sub = Netlist(
                orig.name, orig.n_nets, dict(orig.net_names), cone,
                [b for iw in in_order for b in iw.bits], list(w.bits),
                list(in_order), [w], orig.const0, orig.const1,
            )
            sca.write_aag(sub, in_order, w, 0, aag)
            rem_po = min(per_po, max(0.2, deadline - time.monotonic()))
            backend = "auto" if re_match_nxn(spec) else "arisca"
            res = arith.prove_aig(aag, spec, is_signed, po_dir, rem_po, backend)
            if res["status"] == "equiv" and time.monotonic() < deadline:
                outputs.append({
                    "po": w.name,
                    "width": w.width,
                    "status": "proved",
                    "method": f"auto-poly-sca({res['backend']})",
                    "seconds": round(res["seconds"], 4),
                })
            else:
                outputs.append({
                    "po": w.name,
                    "width": w.width,
                    "status": "unknown",
                    "method": "auto-poly-sca",
                    "attempts": res.get("attempts", []),
                })
    all_proved = bool(outputs) and all(o["status"] == "proved" for o in outputs)
    return {
        "status": "proved" if all_proved else "unknown",
        "method": "auto-polynomial-rtl-sca",
        "outputs": outputs,
        "seconds": time.monotonic() - started,
    }


def re_match_nxn(spec: str) -> bool:
    import re
    m = re.fullmatch(r"\[(\d+)\]\*\[(\d+)\]", spec.replace(" ", ""))
    return bool(m and m.group(1) == m.group(2))


def _clip_detail(det: str, limit: int = 1600) -> str:
    """Keep both head (Output/INPUT CEX header) and tail of long ABC output."""
    if len(det) <= limit:
        return det
    half = limit // 2
    return det[:half] + "\n...\n" + det[-half:]


def _abc_run_cec(
    a1: str, a2: str, timeout: float, *, normalize_dc2: bool = False, cancel_event=None
) -> tuple[str, str]:
    """Run ABC cec (optionally preceded by sound &dc2 normalization)."""
    from .elaborate import run_cancellable_cmd

    if cancel_event is not None and cancel_event.is_set():
        return "presumed", "cancelled"
    if not normalize_dc2:
        return _abc_cec(a1, a2, timeout, cancel_event=cancel_event)
    started = time.monotonic()
    deadline = started + timeout
    with tempfile.TemporaryDirectory(prefix="netx-dc2cec-") as td:
        root = Path(td)
        b1, b2 = str(root / "n1.aig"), str(root / "n2.aig")
        for src, dst in ((a1, b1), (a2, b2)):
            if cancel_event is not None and cancel_event.is_set():
                return "presumed", "cancelled"
            left = deadline - time.monotonic()
            if left <= 0.1:
                return "presumed", "dc2 normalize timeout"
            try:
                outcome, rc, out, err = run_cancellable_cmd(
                    [ABC, "-c", f"&r {src}; &dc2; &w {dst}"],
                    timeout=left, cancel_event=cancel_event,
                )
            except OSError as exc:
                return "error", f"abc &dc2 launch failed: {exc}"
            if outcome != "ok":
                return "presumed", "cancelled" if outcome == "cancelled" else "abc &dc2 timeout"
            if rc != 0 or not Path(dst).is_file():
                return "error", f"abc &dc2 failed: {(out + err)[-400:]}"
            # Independently verify normalization preserves exact semantics using fast &cec
            if cancel_event is not None and cancel_event.is_set():
                return "presumed", "cancelled"
            left = deadline - time.monotonic()
            if left <= 0.1:
                return "presumed", "dc2 bridge timeout"
            try:
                outcome_b, rc_b, out_b, err_b = run_cancellable_cmd(
                    [ABC, "-c", f"&cec {src} {dst}"],
                    timeout=left, cancel_event=cancel_event,
                )
            except OSError as exc:
                return "error", f"abc &cec launch failed: {exc}"
            if outcome_b != "ok":
                return "presumed", "cancelled" if outcome_b == "cancelled" else "dc2 bridge timeout"
            b_out = out_b + err_b
            if rc_b != 0 or "Networks are equivalent" not in b_out:
                return "presumed", f"dc2 bridge unproved: {b_out[-300:]}"
        if cancel_event is not None and cancel_event.is_set():
            return "presumed", "cancelled"
        left = deadline - time.monotonic()
        if left <= 0.1:
            return "presumed", "dc2 cec timeout"
        return _abc_cec(b1, b2, left, cancel_event=cancel_event)


def _cone_aig_file(nl: Netlist, po: Word, path: Path, legal: dict | None, timeout: float) -> None:
    """Emit one PO cone (optionally legal-gated) to binary AIGER cleanly."""
    if not legal:
        sca.write_named_aig(nl, nl.in_words, [po], path)
        return
    vpath = path.with_suffix(".v")
    text = netlist_to_verilog(nl, [po], "top")
    if legal:
        text = _gated(text, nl.in_words, po, legal)
    vpath.write_text(text)
    _to_aig(str(vpath), str(path), "top", timeout)


def adaptive_cec_prove(
    orig: Netlist,
    cand: Netlist,
    orig_aig: Path | None,
    cand_aig: Path | None,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    deadline_monotonic: float | None = None,
    cancel_event=None,
    cand_verilog: str | None = None,
) -> dict:
    r"""L3 Adaptive Multi-Engine CEC + Disch'07 Greedy Ordered Per-Output Sweeping + Cache.

    1. Checks VerifyStore per-output canonical cone-hash cache first (Pillar 3).
    2. If all outputs hit cache -> immediate `proved`!
    3. If whole-design `orig_aig`/`cand_aig` available and no legal restriction:
       tries a fail-fast whole-design ABC `cec` (capped when multi-output so
       ordered per-output proving always gets a fair share!).
    4. On multi-output timeout/undecided: orders remaining outputs by Disch'07
       greedy minimum marginal cone size `|C_f \ C_prev|`, proving and caching
       each proved output cone immediately so partial progress is NEVER lost!
    """
    started = time.monotonic()
    deadline = started + timeout
    if deadline_monotonic is not None:
        deadline = min(deadline, deadline_monotonic)

    def left() -> float:
        if cancel_event is not None and cancel_event.is_set():
            return 0.0
        return deadline - time.monotonic()

    cand_outs = {w.name: w for w in cand.out_words}
    legal = {nm: v for nm, v in (legal or {}).items() if nm in {w.name for w in orig.in_words}}

    # Step 1: Per-output canonical cone-hash cache check (only if store is enabled)
    rows: dict[str, dict] = {}
    cone_keys: dict[str, str] = {}
    cache_hits = 0
    if store is not None and store._db_path is not None:
        for w in orig.out_words:
            if left() <= 0:
                break
            o_sha = canonical_cone_digest(orig, w.bits)
            c_sha = canonical_cone_digest(cand, cand_outs[w.name].bits)
            ckey = store.cert_key(o_sha, c_sha, legal, scope="po")
            cone_keys[w.name] = ckey
            hit = store.get_proved_cert(ckey)
            if hit is not None:
                cache_hits += 1
                rows[w.name] = {
                    "po": w.name, "width": w.width, "status": "proved",
                    "method": f"incremental-cone-cache({hit['method']})", "cached": True,
                }

    unproved = [w for w in orig.out_words if w.name not in rows]
    if not unproved and len(rows) == len(orig.out_words):
        return {
            "status": "proved",
            "method": "incremental-cone-certificate-cache",
            "cache_hits": cache_hits,
            "outputs": [rows[w.name] for w in orig.out_words],
            "seconds": time.monotonic() - started,
        }

    # Step 2: Fast whole-design ABC CEC when no legal mask and AIG files exist
    whole_tried = False
    if (
        orig_aig is not None
        and cand_aig is not None
        and not legal
        and (len(orig.out_words) == 1 or len(unproved) >= max(2, len(orig.out_words) // 2))
        and left() > 0.2
    ):
        whole_tried = True
        # Split whole-AIG budget across complementary ABC engines:
        # `cec` (fast_alu) -> `cec` (default Yosys techmap for prefix/LCU adders) -> `dcec` -> `&dc2+cec`.
        # Reserve >=50% for Disch'07 per-output proving on multi-output designs.
        if len(orig.out_words) == 1:
            whole_budget = left() if left() <= 20.0 else min(left() * 0.35, 25.0)
        else:
            whole_budget = min(left() * 0.25, 18.0)
        st, det = _abc_run_cec(
            str(orig_aig), str(cand_aig), whole_budget, normalize_dc2=False, cancel_event=cancel_event
        )
        if st == "equiv" and left() > 0:
            for w in unproved:
                rows[w.name] = {"po": w.name, "width": w.width, "status": "proved", "method": "direct-whole-aig-cec"}
                if store is not None and w.name in cone_keys:
                    store.put_proved_cert(cone_keys[w.name], "direct-whole-aig-cec")
            return {
                "status": "proved",
                "method": "direct-whole-aig-cec",
                "cache_hits": cache_hits,
                "outputs": [rows[w.name] for w in orig.out_words],
                "detail": _clip_detail(det),
                "seconds": time.monotonic() - started,
            }
        if st == "cex":
            cex = _parse_cex(det, orig.in_words)
            return {
                "status": "refuted",
                "method": "direct-whole-aig-cec",
                "counterexample": cex,
                "cache_hits": cache_hits,
                "outputs": [rows.get(w.name, {"po": w.name, "width": w.width, "status": "unknown"}) for w in orig.out_words],
                "detail": _clip_detail(det),
                "seconds": time.monotonic() - started,
            }
        # Alternative lowering probe: when primary `fast_alu` (ripple-carry) timed out on a
        # candidate containing arithmetic, retry with Yosys's default techmap (prefix/LCU adders)
        # which structurally aligns with prefix-adder gate netlists.
        if (
            cand_verilog is not None
            and left() >= 4.0
            and any(op in cand_verilog for op in ("+", "-", "<", ">"))
        ):
            from .rtl_text import lower_text as _lower_alt_text

            lower_alt_budget = max(2.0, min(20.0, left() * 0.25))
            try:
                with tempfile.TemporaryDirectory(prefix="netx-alt-techmap-") as alt_td:
                    alt_aig = Path(alt_td) / "cand_default_techmap.aig"
                    _lower_alt_text(
                        cand_verilog,
                        alt_aig,
                        lower_alt_budget,
                        use_fast_alu=False,
                    )
                    cec_alt_rem = (
                        min(left() * 0.35, 25.0)
                        if len(orig.out_words) == 1
                        else min(left() * 0.20, 15.0)
                    )
                    if cec_alt_rem >= 1.0:
                        st_alt, det_alt = _abc_run_cec(
                            str(orig_aig), str(alt_aig), cec_alt_rem, normalize_dc2=False, cancel_event=cancel_event
                        )
                        if st_alt == "equiv" and left() > 0:
                            meth_alt = "direct-whole-aig-cec(default-techmap)"
                            for w in unproved:
                                rows[w.name] = {"po": w.name, "width": w.width, "status": "proved", "method": meth_alt}
                                if store is not None and w.name in cone_keys:
                                    store.put_proved_cert(cone_keys[w.name], meth_alt)
                            return {
                                "status": "proved",
                                "method": meth_alt,
                                "cache_hits": cache_hits,
                                "outputs": [rows[w.name] for w in orig.out_words],
                                "detail": _clip_detail(det_alt),
                                "seconds": time.monotonic() - started,
                            }
                        if st_alt == "cex":
                            cex = _parse_cex(det_alt, orig.in_words)
                            return {
                                "status": "refuted",
                                "method": "direct-whole-aig-cec(default-techmap)",
                                "counterexample": cex,
                                "cache_hits": cache_hits,
                                "outputs": [rows.get(w.name, {"po": w.name, "width": w.width, "status": "unknown"}) for w in orig.out_words],
                                "detail": _clip_detail(det_alt),
                                "seconds": time.monotonic() - started,
                            }
            except (OSError, ValueError, TimeoutError, subprocess.SubprocessError):
                pass
        # Fallback to ABC `dcec` (deep SAT-sweeping CEC) when direct `cec` timed out
        dcec_min = 3.0 if len(orig.out_words) == 1 else 15.0
        if left() >= dcec_min:
            if len(orig.out_words) == 1:
                dcec_budget = left() if left() <= 15.0 else max(left() * 0.70, left() - 15.0)
            else:
                dcec_budget = min(left() * 0.25, 20.0)
            st_d, det_d = _abc_dcec(str(orig_aig), str(cand_aig), dcec_budget, cancel_event=cancel_event)
            if st_d == "equiv" and left() > 0:
                for w in unproved:
                    rows[w.name] = {"po": w.name, "width": w.width, "status": "proved", "method": "direct-whole-aig-dcec"}
                    if store is not None and w.name in cone_keys:
                        store.put_proved_cert(cone_keys[w.name], "direct-whole-aig-dcec")
                return {
                    "status": "proved",
                    "method": "direct-whole-aig-dcec",
                    "cache_hits": cache_hits,
                    "outputs": [rows[w.name] for w in orig.out_words],
                    "detail": _clip_detail(det_d),
                    "seconds": time.monotonic() - started,
                }
            if st_d == "cex":
                cex = _parse_cex(det_d, orig.in_words)
                if cex is None and left() >= 0.5:
                    # `dcec` reports NOT EQUIVALENT without printing an input pattern; harvest one via quick `cec`.
                    st_c, det_c = _abc_cec(str(orig_aig), str(cand_aig), min(3.0, left()), cancel_event=cancel_event)
                    if st_c == "cex":
                        cex = _parse_cex(det_c, orig.in_words)
                return {
                    "status": "refuted",
                    "method": "direct-whole-aig-dcec",
                    "counterexample": cex,
                    "cache_hits": cache_hits,
                    "outputs": [rows.get(w.name, {"po": w.name, "width": w.width, "status": "unknown"}) for w in orig.out_words],
                    "detail": _clip_detail(det_d),
                    "seconds": time.monotonic() - started,
                }
        # Single-output timeout: try sound &dc2 normalization probe if budget remains (Evans'26)
        if len(orig.out_words) == 1 and left() >= 2.0:
            st2, det2 = _abc_run_cec(
                str(orig_aig), str(cand_aig), left(), normalize_dc2=True, cancel_event=cancel_event
            )
            if st2 == "equiv" and left() > 0:
                w = orig.out_words[0]
                rows[w.name] = {"po": w.name, "width": w.width, "status": "proved", "method": "dc2-normalized-cec"}
                if store is not None and w.name in cone_keys:
                    store.put_proved_cert(cone_keys[w.name], "dc2-normalized-cec")
                return {
                    "status": "proved",
                    "method": "dc2-normalized-cec",
                    "cache_hits": cache_hits,
                    "outputs": [rows[w.name]],
                    "detail": _clip_detail(det2),
                    "seconds": time.monotonic() - started,
                }
            if st2 == "cex":
                cex = _parse_cex(det2, orig.in_words)
                return {
                    "status": "refuted",
                    "method": "dc2-normalized-cec",
                    "counterexample": cex,
                    "cache_hits": cache_hits,
                    "outputs": [{"po": orig.out_words[0].name, "width": orig.out_words[0].width, "status": "refuted"}],
                    "detail": _clip_detail(det2),
                    "seconds": time.monotonic() - started,
                }

    # Step 3: Disch'07 Greedy Minimum-Marginal-Cone Ordered Per-Output Proving
    # Order remaining outputs by ascending marginal new gates |C_f \ C_prev| so
    # cheap/shared outputs certify fast and get cached before hitting hard cones!
    if len(unproved) > 1 and left() > 0.2:
        cone_sets = {w.name: orig.fanin_cone(w.bits)[0] for w in unproved}
        ordered: list[Word] = []
        covered: set[int] = set()
        rem = list(unproved)
        while rem:
            best = min(rem, key=lambda w: (len(cone_sets[w.name] - covered), len(cone_sets[w.name]), w.name))
            ordered.append(best)
            covered |= cone_sets[best.name]
            rem.remove(best)
        unproved = ordered

    refuted_cex = None
    with tempfile.TemporaryDirectory(prefix="netx-po-cec-") as td:
        root = Path(td)
        for idx, w in enumerate(unproved):
            rem_t = left()
            if rem_t <= 0.15:
                rows[w.name] = {"po": w.name, "width": w.width, "status": "unknown", "method": "disch-ordered-po-cec", "reason": "deadline"}
                continue
            # Give small cones quick timeout; share remaining budget fairly across remaining outputs
            per_po = min(rem_t, max(1.5, rem_t / max(1, len(unproved) - idx) * 2.0))
            cw = cand_outs[w.name]
            # Fast single-PO EPS check if this specific PO cone has <= 20 support PIs!
            sup_o = orig.support_pis(w.bits)
            sup_c = cand.support_pis(cw.bits)
            if len(sup_o) <= 20 and len(sup_c) <= 20 and not legal:
                # Extract sub-netlist restricted to union of support input words on both sides
                used_names = (
                    {iw.name for iw in orig.in_words if set(iw.bits) & sup_o}
                    | {iw.name for iw in cand.in_words if set(iw.bits) & sup_c}
                )
                used_words = [iw for iw in orig.in_words if iw.name in used_names]
                if sum(iw.width for iw in used_words) <= 20:
                    _, oc = orig.fanin_cone(w.bits)
                    _, cc = cand.fanin_cone(cw.bits)
                    c_in_map = {iw.name: iw for iw in cand.in_words}
                    c_used = [c_in_map[iw.name] for iw in used_words]
                    sub_o = Netlist(orig.name, orig.n_nets, dict(orig.net_names), oc,
                                    [b for iw in used_words for b in iw.bits], list(w.bits),
                                    used_words, [w], orig.const0, orig.const1)
                    sub_c = Netlist(cand.name, cand.n_nets, dict(cand.net_names), cc,
                                    [b for iw in c_used for b in iw.bits], list(cw.bits),
                                    c_used, [cw], cand.const0, cand.const1)
                    eps_r = eps_prove_pair(sub_o, sub_c, min(per_po, 3.0), max_bits=20)
                    if eps_r["status"] == "proved":
                        rows[w.name] = {"po": w.name, "width": w.width, "status": "proved", "method": "po-cone-eps"}
                        if store is not None and w.name in cone_keys:
                            store.put_proved_cert(cone_keys[w.name], "po-cone-eps")
                        continue
                    if eps_r["status"] == "refuted":
                        # Pad unused PI words with 0 to form full assignment
                        full_cex = {iw.name: eps_r["counterexample"].get(iw.name, 0) for iw in orig.in_words}
                        refuted_cex = full_cex
                        rows[w.name] = {"po": w.name, "width": w.width, "status": "refuted", "method": "po-cone-eps", "counterexample": full_cex}
                        break

            oa = root / f"o_{idx}.aig"
            ca = root / f"c_{idx}.aig"
            try:
                _cone_aig_file(orig, w, oa, legal, min(rem_t, max(10.0, per_po)))
                _cone_aig_file(cand, cw, ca, legal, min(left(), max(10.0, per_po)))
                st, det = _abc_cec(str(oa), str(ca), max(0.1, min(per_po, left())), cancel_event=cancel_event)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                st, det = "error", f"{type(exc).__name__}: {exc}"
            if st == "equiv" and left() > 0:
                rows[w.name] = {"po": w.name, "width": w.width, "status": "proved", "method": "direct-output-miter"}
                if store is not None and w.name in cone_keys:
                    store.put_proved_cert(cone_keys[w.name], "direct-output-miter")
            elif st == "cex":
                cex = _parse_cex(det, orig.in_words)
                refuted_cex = cex
                rows[w.name] = {"po": w.name, "width": w.width, "status": "refuted", "method": "direct-output-miter", "counterexample": cex}
                break
            else:
                rows[w.name] = {"po": w.name, "width": w.width, "status": "unknown", "method": "direct-output-miter", "detail": det[-400:]}

    out_list = [rows.get(w.name, {"po": w.name, "width": w.width, "status": "unknown"}) for w in orig.out_words]
    if refuted_cex is not None or any(r["status"] == "refuted" for r in out_list):
        status = "refuted"
    elif out_list and all(r["status"] == "proved" for r in out_list) and left() > 0:
        status = "proved"
    else:
        status = "unknown"
    return {
        "status": status,
        "method": "adaptive-ordered-output-cec",
        "cache_hits": cache_hits,
        "whole_tried": whole_tried,
        "counterexample": refuted_cex,
        "outputs": out_list,
        "seconds": time.monotonic() - started,
    }
