"""Automatic zero-hint topological word-frontier compositional CEC.

Discovers candidate multi-bit internal buses (`width >= 4`), orders them
topologically by candidate DAG depth, formally proves equivalence classes of
live PO-reaching bits against `orig` in local free-cut space (with Signed-UF
merging, Pareto-minimal support filtering, exact global-const/PI promotion,
and topological layer peel-back), and certifies every public output bit strictly
from formally proved cuts.

Respects `effective_verify_workers()`: executes layers strictly sequentially
under single-core constraints (`taskset -c 0`, `NETX_VERIFY_WORKERS=1`, or
`NETX_ARISCA_MODE=single`) and uses bounded parallelism when multiple cores are
explicitly permitted.

Soundness invariant: returns `proved` ONLY if EVERY single public output bit is
formally proved `equiv` by ABC `cec` using exclusively formally proved cuts and
formally proved exact invariants within deadline.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import tempfile
import threading
import time

import numpy as np

from netx.circuit.netlist import Gate, Netlist, Word
from netx.circuit.sim import pack_word_values, simulate
from . import sca
from .cache import VerifyStore, canonical_cone_digest
from .cec import _abc_cec, _parse_cex
from .cut_utils import (
    build_multi_cut_view,
    build_rewired_orig_view,
    dedup_not_buf,
    filter_support_bounded,
    merge_cut_groups,
    strip_not_buf,
)
from .kernel import (
    effective_verify_workers,
    generate_multi_density_patterns,
    multi_density_sim_refute,
)
from .elaborate import (
    STAGE1_TERMINAL_STAGES,
    elaborate_cut_aiger,
    elaborate_word_frontier_gates,
    sim_netlist,
    yosys_mod_to_netlist,
)


def _const_val_vec(arr: np.ndarray, mv: np.ndarray) -> int | None:
    a = arr & mv
    if not np.any(a):
        return 0
    if not np.any(a ^ mv):
        return 1
    return None


def _mask_vec(n_pat: int, lanes: int) -> np.ndarray:
    mask = np.uint64((1 << (n_pat % 64)) - 1) if n_pat % 64 else np.uint64(0xFFFFFFFFFFFFFFFF)
    return np.array([0xFFFFFFFFFFFFFFFF] * (lanes - 1) + [int(mask)], dtype=np.uint64)


def _eval_one_cex(nl: Netlist, cex_dict: dict[str, int]) -> dict[int, np.ndarray]:
    in_vals = {w.name: [int(cex_dict.get(w.name, 0))] for w in nl.in_words}
    return sim_netlist(nl, in_vals, 1, prefer_native=False)


def _fast_sim_screen_64(
    ov: Netlist, cv: Netlist, o_bits: list[int], c_bits: list[int], seed: int
) -> list[int] | None:
    """Ultra-fast 64-lane vectorized random+corner simulation screen on a local miter pair.

    Returns `None` when all output pairs match on all 64 lanes, or a list of matching
    pair indices (filtering out any pair that disagreed on the first failing lane).
    Strictly an untrusted pre-filter before ABC CEC.
    """
    c_in_map = {w.name: w for w in cv.in_words}
    rng = np.random.default_rng(seed & 0xFFFFFFFF)
    all_o_pis = [b for w in ov.in_words for b in w.bits]
    all_c_pis = [b for w in ov.in_words for b in c_in_map[w.name].bits]
    n_p = len(all_o_pis)
    if n_p == 0:
        return None
    # Lane bit 0 = all-0 corner, bit 1 = all-1 corner, bits 2..63 = independent random bits
    rand_u64 = rng.integers(0, 1 << 64, size=n_p, dtype=np.uint64)
    rand_u64 = (rand_u64 & np.uint64(0xFFFFFFFFFFFFFFFC)) | np.uint64(2)
    pv_o = {ob: rand_u64[i : i + 1] for i, ob in enumerate(all_o_pis)}
    pv_c = {cb: rand_u64[i : i + 1] for i, cb in enumerate(all_c_pis)}
    vo = simulate(ov, pv_o, 1)
    vc = simulate(cv, pv_c, 1)
    fail_mask = np.uint64(0)
    diffs: list[np.uint64] = []
    for ob, cb in zip(o_bits, c_bits):
        d = vo[ob][0] ^ vc[cb][0]
        diffs.append(d)
        fail_mask |= d
    if fail_mask == 0:
        return None
    # Keep only pairs that agree on ALL 64 simulated lanes in this exact free-cut view
    return [i for i, d in enumerate(diffs) if d == 0]


def _node_levels(nl: Netlist) -> dict[int, int]:
    lvl: dict[int, int] = {p: 0 for p in nl.pis}
    if nl.const0 is not None:
        lvl[nl.const0] = 0
    if nl.const1 is not None:
        lvl[nl.const1] = 0
    for g in nl.gates:
        lvl[g.out] = 1 + max((lvl.get(i, 0) for i in g.ins), default=0)
    return lvl


def _clone_netlist(nl: Netlist) -> Netlist:
    return Netlist(
        nl.name, nl.n_nets, dict(nl.net_names), list(nl.gates),
        list(nl.pis), list(nl.pos), list(nl.in_words), list(nl.out_words),
        nl.const0, nl.const1,
    )


def _discover_matched_wires(
    orig: Netlist,
    cand: Netlist,
    multi: dict[str, list[int]],
    cand_in_by_name: dict[str, Word],
    orig_pos_aligned: list[int],
    cand_pos_aligned: list[int],
    po_nets: set[int],
    po_gates: list[Gate],
) -> tuple[dict[str, list[int]], list[str], dict[str, int], dict[int, list[str]], tuple]:
    """Run global multi-density screen, select matched candidate buses, and build DAG layers."""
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
    gmvec = _mask_vec(len(pats), lanes)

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
        if nid not in orig_po_nets or nid in orig_pis or _const_val_vec(arr, gmvec) is not None:
            continue
        a = arr & gmvec
        kb = a.tobytes()
        if kb in g_pi_sig:
            continue
        orig_sig_glob.setdefault(kb, []).append((nid, False))
        orig_sig_glob.setdefault((a ^ gmvec).tobytes(), []).append((nid, True))

    cand_pis = set(cand.pis)
    cand_consts = {cand.const0, cand.const1}
    cand_wires_raw: dict[str, list[int]] = {}
    for nm, bits in multi.items():
        live_bits = [b for b in bits if b in po_nets and b not in cand_pis and b not in cand_consts]
        non_triv = [
            b for b in live_bits
            if b in vc_glob
            and _const_val_vec(vc_glob[b], gmvec) is None
            and (vc_glob[b] & gmvec).tobytes() not in g_pi_sig
        ]
        if len(non_triv) < 4:
            continue
        hits = sum(1 for b in non_triv if (vc_glob[b] & gmvec).tobytes() in orig_sig_glob)
        if hits * 10 >= len(non_triv) * 7:
            cand_wires_raw[nm] = live_bits

    # Deduplicate alias/concatenation buses that expose the exact same canonical live bit set
    seen_bit_sets: dict[tuple[int, ...], str] = {}
    cand_wires: dict[str, list[int]] = {}
    for nm in sorted(cand_wires_raw, key=lambda s: (len(s), s)):
        bs = cand_wires_raw[nm]
        key = tuple(sorted(set(bs)))
        if key in seen_bit_sets:
            continue
        seen_bit_sets[key] = nm
        cand_wires[nm] = bs

    # Single O(|po_gates|) topological bitmask pass for exact wire dependency DAG
    wire_names = sorted(cand_wires)
    name_to_bit = {nm: (1 << idx) for idx, nm in enumerate(wire_names)}
    owner_mask: dict[int, int] = {}
    for nm in wire_names:
        m = name_to_bit[nm]
        for b in cand_wires[nm]:
            owner_mask[b] = owner_mask.get(b, 0) | m

    reach_strict: dict[int, int] = {}
    for g in po_gates:
        acc = 0
        for inp in g.ins:
            acc |= reach_strict.get(inp, 0) | owner_mask.get(inp, 0)
        if acc:
            reach_strict[g.out] = acc

    deps: dict[str, set[str]] = {}
    for idx, nm in enumerate(wire_names):
        acc = 0
        for b in cand_wires[nm]:
            acc |= reach_strict.get(b, 0)
        acc &= ~(1 << idx)
        ds: set[str] = set()
        m = acc
        while m:
            lsb = m & -m
            ds.add(wire_names[lsb.bit_length() - 1])
            m ^= lsb
        deps[nm] = ds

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

    glob_bundle = (pats, lanes, gmvec, g_pi_sig, orig_sig_glob, vc_glob, orig_po_nets)
    return cand_wires, order, dag_layer, layer_groups, glob_bundle


def _promote_global_constants(
    orig: Netlist,
    orig_work: Netlist,
    orig_work_drv: dict[int, Gate],
    orig_drv: dict[int, Gate],
    orig_level: dict[int, int],
    ov: Netlist,
    up_names: list[str],
    proved_o: dict[str, list[list[tuple[int, bool]]]],
    proved_c: dict[str, list[int]],
    proved_exact_o: dict[str, dict[int, tuple]],
    by_cb: dict[int, list[tuple[int, bool]]],
    vc_glob: dict[int, np.ndarray],
    gmvec: np.ndarray,
    ex_c: dict[int, tuple],
    ex_o: dict[int, tuple],
    cut_tag: str,
    root: Path,
    left_fn,
    cancel_event=None,
) -> None:
    """Soundly promote proved cut bits that are globally constant by peeling shallow upstream cuts."""
    glob_const_cbs = [
        (cb, _const_val_vec(vc_glob[cb], gmvec))
        for cb in list(by_cb.keys())
        if cb in vc_glob and _const_val_vec(vc_glob[cb], gmvec) is not None
    ]
    if not glob_const_cbs or not up_names or left_fn() <= 0.5:
        return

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

    for cb, gcv in glob_const_cbs:
        if left_fn() <= 0.3:
            break
        o_copies = filter_support_bounded(by_cb[cb], ov, orig_drv, orig_level)
        if not o_copies:
            continue
        on0, inv0 = o_copies[0]
        extra_d: dict[int, Gate] = {}
        n_over = orig_work.n_nets
        if inv0:
            t_lhs = n_over
            n_over += 1
            extra_d[t_lhs] = Gate("not", t_lhs, (on0,))
        else:
            t_lhs = on0
        t_rhs = orig_work.const1 if gcv else orig_work.const0
        for ku in cand_kept_sets:
            if left_fn() <= 0.25:
                break
            u_o2, _ = merge_cut_groups(ku, proved_o, proved_c)
            oe2: dict[int, tuple] = {}
            for u in ku:
                for onn, sub in proved_exact_o.get(u, {}).items():
                    oe2.setdefault(onn, sub)
            ov_lhs = build_multi_cut_view(
                orig_work, [Word(f"k_{cb}", [t_lhs], False)], u_o2, oe2,
                drv=orig_work_drv, extra_drv=extra_d or None, n_nets_override=n_over,
            )
            ov_rhs = build_multi_cut_view(
                orig_work, [Word(f"k_{cb}", [t_rhs], False)], u_o2, oe2,
                drv=orig_work_drv,
            )
            if multi_density_sim_refute(ov_lhs, ov_rhs, n_random=64, max_cexs=1)["status"] != "no-cex":
                continue
            ok_a = root / f"ok_{cut_tag}_{cb}_{len(ku)}.aig"
            ck_a = root / f"ck_{cut_tag}_{cb}_{len(ku)}.aig"
            sca.write_named_aig(ov_lhs, ov_lhs.in_words, ov_lhs.out_words, ok_a)
            sca.write_named_aig(ov_rhs, ov_rhs.in_words, ov_rhs.out_words, ck_a)
            st_k, _ = _abc_cec(
                str(ok_a), str(ck_a), min(4.0, max(0.1, left_fn())), cancel_event=cancel_event
            )
            if st_k == "equiv" and left_fn() > 0:
                ex_c[cb] = ("const", int(gcv))
                for onid, oinv in o_copies:
                    ex_o[onid] = ("const", int(gcv) ^ (1 if oinv else 0))
                del by_cb[cb]
                break


def _prove_residual_peelback(
    orig_work: Netlist,
    orig_work_drv: dict[int, Gate],
    cand: Netlist,
    cand_drv: dict[int, Gate],
    cand_in_ordered: list[Word],
    orig_pos_aligned: list[int],
    cand_pos_aligned: list[int],
    active_ups: list[str],
    dag_layer: dict[str, int],
    proved_o: dict[str, list[list[tuple[int, bool]]]],
    proved_c: dict[str, list[int]],
    proved_exact_c: dict[str, dict[int, tuple]],
    proved_exact_o: dict[str, dict[int, tuple]],
    root: Path,
    left_fn,
    cancel_event=None,
) -> list[int]:
    """Certify public output bits via topological-layer peel-back; returns remaining unproved bit indices."""
    remaining = list(range(len(orig_pos_aligned)))
    step_idx = 0
    while remaining and active_ups and left_fn() > 0.3:
        ro, rc = merge_cut_groups(active_ups, proved_o, proved_c)
        rexc: dict[int, tuple] = {}
        rexo: dict[int, tuple] = {}
        for u in active_ups:
            for cb, sub in proved_exact_c.get(u, {}).items():
                rexc.setdefault(cb, sub)
            for on, sub in proved_exact_o.get(u, {}).items():
                rexo.setdefault(on, sub)
        o_sub = build_multi_cut_view(
            orig_work, [Word("r", [orig_pos_aligned[i] for i in remaining], False)],
            ro, rexo, drv=orig_work_drv,
        )
        c_sub = build_multi_cut_view(
            cand, [Word("r", [cand_pos_aligned[i] for i in remaining], False)],
            rc, rexc, drv=cand_drv, pi_words_ordered=cand_in_ordered,
        )
        rpats = generate_multi_density_patterns(o_sub.in_words, n_random=256, seed=7777 + step_idx)
        rlanes = (len(rpats) + 63) // 64
        rmvec = _mask_vec(len(rpats), rlanes)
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
        if clean and left_fn() > 0.3:
            o_cl = o_sub if len(clean) == len(remaining) else build_multi_cut_view(
                orig_work, [Word("rc", [orig_pos_aligned[i] for i in clean], False)],
                ro, rexo, drv=orig_work_drv,
            )
            c_cl = c_sub if len(clean) == len(remaining) else build_multi_cut_view(
                cand, [Word("rc", [cand_pos_aligned[i] for i in clean], False)],
                rc, rexc, drv=cand_drv, pi_words_ordered=cand_in_ordered,
            )
            oa = root / f"o_res_{step_idx}.aig"
            ca = root / f"c_res_{step_idx}.aig"
            sca.write_named_aig(o_cl, o_cl.in_words, o_cl.out_words, oa)
            sca.write_named_aig(c_cl, c_cl.in_words, c_cl.out_words, ca)
            st_r, _ = _abc_cec(
                str(oa), str(ca), min(25.0, max(0.1, left_fn())), cancel_event=cancel_event
            )
            if st_r != "equiv" and len(o_cl.gates) >= 2_000 and left_fn() >= 4.0:
                from .sat_sweep import sat_sweep_prove

                sw_to = min(15.0, max(1.0, left_fn() * 0.5))
                sw_r = sat_sweep_prove(o_cl, c_cl, sw_to, cancel_event=cancel_event)
                if sw_r["status"] == "proved" and left_fn() > 0:
                    st_r = "equiv"
            if st_r == "equiv" and left_fn() > 0:
                clean_set = set(clean)
                remaining = [i for i in remaining if i not in clean_set]
                if not remaining:
                    break
        layers = sorted({dag_layer[u] for u in active_ups})
        if len(layers) <= 1:
            break
        # When no output bit passed simulation on this frontier, peel multiple bottom layers
        # at once (up to ~1/4 of remaining layers) instead of simulating 100+ identical steps.
        drop_n = 1 if clean else max(1, len(layers) // 4)
        cutoff = layers[min(drop_n - 1, len(layers) - 2)]
        active_ups = [u for u in active_ups if dag_layer[u] > cutoff]
        step_idx += 1
    return remaining


def prove_word_frontier_pair(
    orig: Netlist,
    cand: Netlist,
    nw: dict[str, dict],
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    deadline_monotonic: float | None = None,
    cancel_event=None,
    max_workers: int | None = None,
) -> dict:
    """Automatic zero-hint topological word-frontier compositional CEC on a pre-elaborated pair."""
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
    if left() < 2.0:
        return _unknown("insufficient budget")

    cand_in_by_name = {w.name: w for w in cand.in_words}
    cand_out_by_name = {w.name: w for w in cand.out_words}
    if any(w.name not in cand_in_by_name or cand_in_by_name[w.name].width != w.width for w in orig.in_words):
        return _unknown("input interface mismatch")
    if any(w.name not in cand_out_by_name or cand_out_by_name[w.name].width != w.width for w in orig.out_words):
        return _unknown("output interface mismatch")
    cand_in_ordered = [cand_in_by_name[w.name] for w in orig.in_words]
    orig_pos_aligned = [b for w in orig.out_words for b in w.bits]
    cand_pos_aligned = [b for w in orig.out_words for b in cand_out_by_name[w.name].bits]

    cand_drv = cand.driver_map()
    po_nets, po_gates = cand.fanin_cone(cand_pos_aligned)
    multi: dict[str, list[int]] = {}
    for k, v in nw.items():
        bits_raw = v.get("bits") or []
        if len(bits_raw) < 4:
            continue
        # Filter to nets present in this candidate view (handles cut-residual views cleanly)
        live_in_view = [b for b in bits_raw if isinstance(b, int) and 0 <= b < cand.n_nets]
        if len(live_in_view) < 4:
            continue
        # Canonicalize inverted/buffered AIGER cut taps to underlying internal gate outputs
        # so cutting at `base` cleanly cuts both positive and negative downstream uses.
        canon_bits = [strip_not_buf(b, cand_drv)[0] for b in live_in_view]
        if set(canon_bits) & po_nets:
            multi[k] = canon_bits
    if len(multi) < 2 or left() < 1.5:
        return _unknown("fewer than 2 live multi-bit candidate wires")

    cand_wires, order, dag_layer, layer_groups, glob_bundle = _discover_matched_wires(
        orig, cand, multi, cand_in_by_name, orig_pos_aligned, cand_pos_aligned, po_nets, po_gates
    )
    pats, lanes, gmvec, g_pi_sig, orig_sig_glob, vc_glob, orig_po_nets = glob_bundle
    if len(cand_wires) < 2 or left() < 1.2:
        return _unknown("fewer than 2 matched multi-bit candidate wires", 0, len(cand_wires))

    orig_drv = orig.driver_map()
    orig_level = _node_levels(orig)
    orig_work = _clone_netlist(orig)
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
    proved_order: list[str] = []
    proved_deps: dict[str, set[str]] = {}
    cut_bit_owner: dict[int, str] = {}
    orig_cut_bit_owner: dict[int, str] = {}
    local_sim_cache: dict[tuple[tuple[str, ...], int], tuple] = {}
    cache_lock = threading.Lock()
    workers = effective_verify_workers(4) if max_workers is None else max(1, int(max_workers))
    last_good_peel_lvl: int | None = None

    def compute_rewirable(base_ups: list[str]) -> list[str]:
        """Return proved cuts (in commit order) inductively proved strictly over `base_ups`.

        Every returned cut `w` holds identically for ALL free valuations of `(PIs, base_ups)`,
        making congruent rewiring `orig_nid <- cand_nid ^ inv` 100% sound over `base_ups`.
        """
        closed: set[str] = set(base_ups)
        rewirable: list[str] = []
        for u in proved_order:
            if u in closed:
                continue
            deps_u = proved_deps.get(u)
            if deps_u is not None and deps_u <= closed:
                closed.add(u)
                rewirable.append(u)
        return rewirable

    def direct_orig_proved_deps(target_cbits: list[int], exclude_ups: set[str]) -> set[str]:
        """Find already-proved cuts hit directly in `orig`'s fanin cone of matched `orig` targets."""
        if not orig_cut_bit_owner:
            return set()
        roots: list[int] = []
        for cb in target_cbits:
            if cb not in vc_glob:
                continue
            sk = (vc_glob[cb] & gmvec).tobytes()
            for n, _ in (orig_sig_glob.get(sk) or ())[:4]:
                roots.append(n)
        if not roots:
            return set()
        found: set[str] = set()
        seen: set[int] = set()
        stk: list[int] = []
        for r in roots:
            if r in orig_cut_bit_owner and orig_cut_bit_owner[r] not in exclude_ups:
                continue
            g = orig_work_drv.get(r)
            if g:
                for inp in g.ins:
                    if inp not in seen:
                        seen.add(inp)
                        stk.append(inp)
        while stk:
            u = stk.pop()
            ow = orig_cut_bit_owner.get(u)
            if ow is not None:
                found.add(ow)
                continue
            g = orig_work_drv.get(u)
            if g:
                for inp in g.ins:
                    if inp not in seen:
                        seen.add(inp)
                        stk.append(inp)
        return found

    def direct_proved_deps(target_bits: list[int], max_layer: int | None = None) -> set[str]:
        if not cut_bit_owner:
            return set()
        found: set[str] = set()
        seen: set[int] = set()
        stk: list[int] = []
        for b in target_bits:
            ow_b = cut_bit_owner.get(b)
            if ow_b is not None and (max_layer is None or dag_layer[ow_b] <= max_layer):
                continue
            g = cand_drv.get(b)
            if g:
                for inp in g.ins:
                    if inp not in seen:
                        seen.add(inp)
                        stk.append(inp)
        while stk:
            u = stk.pop()
            owner_u = cut_bit_owner.get(u)
            if owner_u is not None and (max_layer is None or dag_layer[owner_u] <= max_layer):
                found.add(owner_u)
                continue
            g = cand_drv.get(u)
            if g:
                for inp in g.ins:
                    if inp not in seen:
                        seen.add(inp)
                        stk.append(inp)
        return found

    _FULL_U64_2 = np.array([0xFFFFFFFFFFFFFFFF, 0xFFFFFFFFFFFFFFFF], dtype=np.uint64)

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
            res_t = (None, lanes, gmvec, g_pi_sig, orig_sig_glob)
        else:
            o_full = build_multi_cut_view(
                orig_work, orig_work.out_words, use_o, o_exact_subs, drv=orig_work_drv
            )
            llanes = 2
            rng = np.random.default_rng((314159 + len(up_names) * 1009 + len(o_exact_subs)) & 0xFFFFFFFF)
            word_vecs: dict[str, np.ndarray] = {}
            pv: dict[int, np.ndarray] = {}
            for w in o_full.in_words:
                arr_w = rng.integers(0, 1 << 64, size=(w.width, llanes), dtype=np.uint64)
                # Lane 0 bit 0 = all-0 corner, bit 1 = all-1 corner
                arr_w[:, 0] = (arr_w[:, 0] & np.uint64(0xFFFFFFFFFFFFFFFC)) | np.uint64(2)
                word_vecs[w.name] = arr_w
                for bi, b in enumerate(w.bits):
                    pv[b] = arr_w[bi]
            vo_loc = simulate(o_full, pv, llanes)
            lmvec = _FULL_U64_2
            l_pi_sig: dict[bytes, tuple[int, int, bool]] = {}
            for w in orig.in_words:
                cw = cand_in_by_name[w.name]
                for ob, cb in zip(w.bits, cw.bits):
                    a = vo_loc[ob]
                    l_pi_sig[a.tobytes()] = (ob, cb, False)
                    l_pi_sig[(a ^ lmvec).tobytes()] = (ob, cb, True)
            cut_onids = {n for _, grp in use_o for targets in grp for n, _ in targets} | set(o_exact_subs) | set(orig.pis)
            # Store raw `vo_loc` + `cut_onids` without materializing a 150k-entry signature dict;
            # callers filter by the tiny set of target lane-0 words in O(|vo_loc|) integer checks.
            res_t = (word_vecs, llanes, lmvec, l_pi_sig, (vo_loc, cut_onids))
        with cache_lock:
            local_sim_cache.setdefault(key, res_t)
            return local_sim_cache[key]

    with tempfile.TemporaryDirectory(prefix="netx-wfront-") as td:
        root = Path(td)

        def try_prove_local(
            cut_tag: str,
            nm: str,
            raw_cbits: list[int],
            up_names: list[str],
            cec_to: float = 12.0,
            use_global_sigs: bool = True,
            rewire_cuts: list[str] | None = None,
        ) -> tuple[bool, list | None, list | None, dict | None, dict | None, int]:
            if left() <= 0.3:
                return False, None, None, None, None, 0
            use_o, use_c = merge_cut_groups(up_names, proved_o, proved_c)
            c_exact_subs: dict[int, tuple] = {}
            o_exact_subs: dict[int, tuple] = {}
            for u in up_names:
                for cb, sub in proved_exact_c.get(u, {}).items():
                    c_exact_subs.setdefault(cb, sub)
                for on, sub in proved_exact_o.get(u, {}).items():
                    o_exact_subs.setdefault(on, sub)
            rewire_map: dict[int, tuple[int, bool]] = {}
            rw_o_exact = dict(o_exact_subs)
            if rewire_cuts:
                for u in rewire_cuts:
                    for o_targets, cb_u in zip(proved_o.get(u, ()), proved_c.get(u, ())):
                        for onid, inv_u in o_targets:
                            rewire_map.setdefault(onid, (cb_u, inv_u))
                    for on, sub in proved_exact_o.get(u, {}).items():
                        rw_o_exact.setdefault(on, sub)
            cut_cnids = {n for _, grp in use_c for targets in grp for n, _ in targets} | set(c_exact_subs) | set(cand.pis)
            target_cb = list(dict.fromkeys(b for b in raw_cbits if b not in cut_cnids))
            if not target_cb:
                return False, None, None, None, None, 0

            cut_onids_set = {n for _, grp in use_o for targets in grp for n, _ in targets} | set(o_exact_subs) | set(orig.pis)
            pairs: list[tuple] = []
            if use_global_sigs or (not up_names and not c_exact_subs):
                # O(|target_cb|) fast path: match directly from precomputed global simulation signatures
                # (zero re-simulation of orig_work!). Soundness is enforced by ABC CEC under exact free cuts below.
                for cb in target_cb:
                    if cb not in vc_glob:
                        continue
                    cv_val = _const_val_vec(vc_glob[cb], gmvec)
                    if cv_val is not None:
                        pairs.append(("const", cb, cv_val, False))
                        continue
                    sk = (vc_glob[cb] & gmvec).tobytes()
                    if sk in g_pi_sig:
                        opi, cpi, pinv = g_pi_sig[sk]
                        pairs.append(("pi", cb, (opi, cpi), pinv))
                        continue
                    hits = orig_sig_glob.get(sk) or []
                    if hits and len(hits) <= 32:
                        for n, inv in dedup_not_buf(hits, orig_drv):
                            if n not in cut_onids_set:
                                pairs.append(("o", cb, n, inv))
            else:
                word_vecs, llanes, lmvec, l_pi_sig, l_orig_sig = get_local_sigs(up_names, use_o, o_exact_subs)
                pure_pi_cbs: set[int] = set()
                c_sim_view = build_multi_cut_view(
                    cand, [Word(nm, target_cb, False)], use_c, c_exact_subs,
                    drv=cand_drv, pi_words_ordered=cand_in_ordered,
                )
                pv_c: dict[int, np.ndarray] = {}
                for w in c_sim_view.in_words:
                    arr_w = word_vecs[w.name]
                    for bi, b in enumerate(w.bits):
                        pv_c[b] = arr_w[bi]
                vc_loc = simulate(c_sim_view, pv_c, llanes)
                if use_c:
                    rng_d = np.random.default_rng(99173)
                    pv_a: dict[int, np.ndarray] = {}
                    pv_b: dict[int, np.ndarray] = {}
                    for w in c_sim_view.in_words:
                        va = rng_d.integers(0, 1 << 64, size=(w.width, 1), dtype=np.uint64)
                        vb = va if w.name in orig_pi_names else rng_d.integers(0, 1 << 64, size=(w.width, 1), dtype=np.uint64)
                        for bi, b in enumerate(w.bits):
                            pv_a[b] = va[bi]
                            pv_b[b] = vb[bi]
                    vd_a = simulate(c_sim_view, pv_a, 1)
                    vd_b = simulate(c_sim_view, pv_b, 1)
                    for cb in target_cb:
                        if cb in vd_a and cb in vd_b and int(vd_a[cb][0] ^ vd_b[cb][0]) == 0:
                            pure_pi_cbs.add(cb)
                # Fast targeted match against raw `vo_loc` without building a full 150k-entry dict
                if isinstance(l_orig_sig, tuple):
                    vo_loc_raw, loc_cut_onids = l_orig_sig
                    full_mask = 0xFFFFFFFFFFFFFFFF
                    want_v0: set[int] = set()
                    for cb in target_cb:
                        if cb in vc_loc and cb not in pure_pi_cbs:
                            a_c = vc_loc[cb]
                            v0_c = int(a_c[0])
                            v1_c = int(a_c[1])
                            if not ((v0_c == 0 and v1_c == 0) or (v0_c == full_mask and v1_c == full_mask)):
                                want_v0.add(v0_c)
                                want_v0.add(v0_c ^ full_mask)
                    matched_sig: dict[bytes, list[tuple[int, bool]]] = {}
                    if want_v0:
                        for nid, arr in vo_loc_raw.items():
                            v0_n = int(arr[0])
                            if v0_n not in want_v0 or nid not in orig_po_nets or nid in loc_cut_onids:
                                continue
                            kb = arr.tobytes()
                            if kb in l_pi_sig:
                                continue
                            matched_sig.setdefault(kb, []).append((nid, False))
                            matched_sig.setdefault((arr ^ lmvec).tobytes(), []).append((nid, True))
                else:
                    matched_sig = l_orig_sig
                for cb in target_cb:
                    if cb not in vc_loc:
                        continue
                    cv_val = _const_val_vec(vc_loc[cb], lmvec)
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
                    hits = matched_sig.get(sk) or []
                    if hits and len(hits) <= 32:
                        for n, inv in dedup_not_buf(hits, orig_drv):
                            pairs.append(("o", cb, n, inv))

            if not pairs:
                return False, None, None, None, None, len(target_cb)

            for rnd in range(15):
                if not pairs or left() <= 0.25:
                    return False, None, None, None, None, len(target_cb)
                o_bits: list[int] = []
                c_bits: list[int] = []
                extra_o_drv: dict[int, Gate] = {}
                next_o_nid = orig_work.n_nets
                for kind, cb, val, inv in pairs:
                    if kind == "const":
                        o_bits.append(orig_work.const1 if val else orig_work.const0)
                    else:
                        src_n = val[0] if kind == "pi" else val
                        if inv:
                            t = next_o_nid
                            next_o_nid += 1
                            extra_o_drv[t] = Gate("not", t, (src_n,))
                            o_bits.append(t)
                        else:
                            o_bits.append(src_n)
                    c_bits.append(cb)
                if rewire_map:
                    ov = build_rewired_orig_view(
                        orig_work, [Word(nm, o_bits, False)], use_o, use_c, cand, rewire_map,
                        rw_o_exact, c_exact_subs,
                        orig_drv=orig_work_drv, cand_drv=cand_drv,
                        cand_in_ordered=cand_in_ordered,
                        extra_orig_drv=extra_o_drv or None, n_nets_override=next_o_nid,
                    )
                else:
                    ov = build_multi_cut_view(
                        orig_work, [Word(nm, o_bits, False)], use_o, o_exact_subs,
                        drv=orig_work_drv, extra_drv=extra_o_drv or None, n_nets_override=next_o_nid,
                    )
                cv = build_multi_cut_view(
                    cand, [Word(nm, c_bits, False)], use_c, c_exact_subs,
                    drv=cand_drv, pi_words_ordered=cand_in_ordered,
                )
                keep_idxs = _fast_sim_screen_64(ov, cv, o_bits, c_bits, seed=104729 + rnd * 97 + len(pairs))
                det = ""
                if keep_idxs is not None:
                    if len(keep_idxs) == len(pairs) or (use_o and len(keep_idxs) * 2 < len(pairs)):
                        return False, None, None, None, None, len(target_cb)
                    pairs = [pairs[i] for i in keep_idxs]
                    continue
                oa = root / f"o_{cut_tag}_{len(up_names)}_{rnd}.aig"
                ca = root / f"c_{cut_tag}_{len(up_names)}_{rnd}.aig"
                sca.write_named_aig(ov, ov.in_words, ov.out_words, oa)
                sca.write_named_aig(cv, cv.in_words, cv.out_words, ca)
                abc_st, det = _abc_cec(
                    str(oa), str(ca), min(cec_to, max(0.1, left())), cancel_event=cancel_event
                )
                st = "proved" if abc_st == "equiv" else ("refuted" if abc_st == "cex" else "unknown")
                cex = _parse_cex(det, ov.in_words) if st == "refuted" else None
                # Fallback for wide modular-additive / prefix-vs-ripple buses (e.g. wide `+`/`-`)
                # where flat bit-level ABC CEC times out: run sound additive bias separation on
                # a clean 1-to-1 LSB-first word view!
                if st == "unknown" and len(target_cb) >= 24 and left() >= 2.0:
                    from .cut_tactics import prove_additive_bias_separation

                    first_by_cb: dict[int, tuple] = {}
                    for p in pairs:
                        if p[1] not in first_by_cb:
                            first_by_cb[p[1]] = p
                    pairs_1 = [first_by_cb[cb] for cb in target_cb if cb in first_by_cb]
                    if len(pairs_1) >= 24:
                        if len(pairs_1) == len(pairs):
                            ov_1, cv_1 = ov, cv
                        else:
                            o_bits_1: list[int] = []
                            c_bits_1: list[int] = []
                            extra_1: dict[int, Gate] = {}
                            next_1 = orig_work.n_nets
                            for kind, cb, val, inv in pairs_1:
                                if kind == "const":
                                    o_bits_1.append(orig_work.const1 if val else orig_work.const0)
                                else:
                                    src_n = val[0] if kind == "pi" else val
                                    if inv:
                                        t = next_1
                                        next_1 += 1
                                        extra_1[t] = Gate("not", t, (src_n,))
                                        o_bits_1.append(t)
                                    else:
                                        o_bits_1.append(src_n)
                                c_bits_1.append(cb)
                            ov_1 = build_multi_cut_view(
                                orig_work, [Word(nm, o_bits_1, False)], use_o, o_exact_subs,
                                drv=orig_work_drv, extra_drv=extra_1 or None, n_nets_override=next_1,
                            )
                            cv_1 = build_multi_cut_view(
                                cand, [Word(nm, c_bits_1, False)], use_c, c_exact_subs,
                                drv=cand_drv, pi_words_ordered=cand_in_ordered,
                            )
                        o_sup_1 = ov_1.support_pis(ov_1.pos)
                        used_in_1 = [w for w in ov_1.in_words if set(w.bits) & o_sup_1]
                        bias_res = prove_additive_bias_separation(
                            ov_1, cv_1, used_in_1, min(15.0, left() * 0.5), workdir=root,
                        )
                        if bias_res is not None:
                            if bias_res["status"] == "proved" and left() > 0:
                                pairs = pairs_1
                                ov, cv = ov_1, cv_1
                                st = "proved"
                            elif bias_res["status"] == "refuted":
                                st = "refuted"
                                cex = bias_res.get("counterexample")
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
                    _promote_global_constants(
                        orig, orig_work, orig_work_drv, orig_drv, orig_level, ov,
                        up_names, proved_o, proved_c, proved_exact_o,
                        by_cb, vc_glob, gmvec, ex_c, ex_o, cut_tag, root, left, cancel_event,
                    )
                    cbs: list[int] = []
                    os_min: list[list[tuple[int, bool]]] = []
                    for cb in by_cb.keys():
                        oc = filter_support_bounded(by_cb[cb], ov, orig_drv, orig_level)
                        if not oc:
                            continue
                        if not up_names and len(by_cb) < 16 and min(len(orig.support_pis([n])) for n, _ in oc) <= 4:
                            continue
                        cbs.append(cb)
                        os_min.append(oc)
                    return True, os_min, cbs, ex_c, ex_o, len(target_cb)
                if st == "refuted":
                    kept = list(pairs)
                    if cex:
                        v_o1 = _eval_one_cex(ov, cex)
                        v_c1 = _eval_one_cex(cv, cex)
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

        def solve_one_cut(cut_idx: int, nm: str, raw_cbits: list[int], direct_ups: list[str], rem_cuts: int):
            nonlocal last_good_peel_lvl
            if left() <= 0.4:
                return nm, False, None, None, None, None, []
            if workers <= 1:
                per_to = min(4.0, max(1.0, left() / max(3, rem_cuts) * 1.5))
                fb_to = min(2.0, per_to)
            else:
                per_to = 12.0
                fb_to = 8.0
            used_deps: list[str] = list(direct_ups)
            ok, fo, fc, fex_c, fex_o, n_tgt = try_prove_local(
                f"c{cut_idx}g", nm, raw_cbits, direct_ups, cec_to=per_to, use_global_sigs=True
            )
            cov = (len(fc or []) + len(fex_c or {})) if ok else 0
            # If a recent clean anti-chain peel-back level already succeeded on an earlier layer
            # in this pipeline, try that exact rewired frontier immediately before full-cone DFS.
            tried_sticky_key: tuple[str, ...] | None = None
            if (
                not ok
                and direct_ups
                and last_good_peel_lvl is not None
                and left() > 1.2
                and last_good_peel_lvl < max(dag_layer[u] for u in direct_ups)
            ):
                dep_sticky = direct_proved_deps(raw_cbits, max_layer=last_good_peel_lvl)
                if dep_sticky:
                    sticky_ups = [u for u in order if u in dep_sticky]
                    if sticky_ups != direct_ups:
                        tried_sticky_key = tuple(sticky_ups)
                        rw_s = compute_rewirable(sticky_ups)
                        ok_s, fo_s, fc_s, fex_cs, fex_os, _ = try_prove_local(
                            f"c{cut_idx}s", nm, raw_cbits, sticky_ups,
                            cec_to=min(6.0, per_to), use_global_sigs=True, rewire_cuts=rw_s or None,
                        )
                        if ok_s:
                            ok, fo, fc, fex_c, fex_o = ok_s, fo_s, fc_s, fex_cs, fex_os
                            cov = len(fc or []) + len(fex_c or {})
                            used_deps = sticky_ups
            # If `orig` cone bypassed a partial cut in `direct_ups` and reached an earlier proved cut:
            # 1) Try adding disjoint sibling deps (`union_ups`);
            # 2) If correlated free cuts across dependent layers cause spurious CEXs, peel back
            #    to a clean single-frontier anti-chain (`dag_layer <= cut_lvl`) with sound congruent
            #    rewiring of all inductively-closed downstream proved cuts (`compute_rewirable`).
            extra_o: set[str] = set()
            if not ok and direct_ups and left() > 1.5:
                o_deps = direct_orig_proved_deps(raw_cbits, set(direct_ups))
                extra_o = o_deps - set(direct_ups)
                if extra_o:
                    union_ups = [u for u in order if u in (set(direct_ups) | extra_o)]
                    ok_u, fo_u, fc_u, fex_cu, fex_ou, _ = try_prove_local(
                        f"c{cut_idx}u", nm, raw_cbits, union_ups, cec_to=per_to, use_global_sigs=True
                    )
                    if ok_u:
                        ok, fo, fc, fex_c, fex_o = ok_u, fo_u, fc_u, fex_cu, fex_ou
                        cov = len(fc or []) + len(fex_c or {})
                        used_deps = union_ups
            if direct_ups and (not ok or cov * 4 < n_tgt * 3) and left() > 1.0:
                base_pool = [u for u in order if u in (set(direct_ups) | extra_o)] if extra_o else direct_ups
                layers = sorted({dag_layer[u] for u in base_pool})
                large_net = len(orig.gates) >= 5_000
                peel_to = min(6.0, per_to) if large_net else per_to
                # Try clean top-frontier anti-chain peel-back FIRST when `not ok`:
                # recompute the exact maximal proved frontier at `dag_layer <= cut_lvl`
                # via `direct_proved_deps(raw_cbits, max_layer=cut_lvl)` and rewire all
                # inductively closed downstream proved cuts (`o_i <- c_i`) so ABC keeps
                # linear O(1) stage work even across deep partially-leaking pipelines.
                if not ok and len(layers) > 1:
                    proved_layers_desc = sorted(
                        {dag_layer[u] for u in proved_o if dag_layer[u] < layers[-1]},
                        reverse=True,
                    )
                    target_lvls: list[int] = []
                    if last_good_peel_lvl is not None and last_good_peel_lvl < layers[-1]:
                        target_lvls.append(last_good_peel_lvl)
                    if extra_o:
                        for ex_lvl in (
                            min(dag_layer[u] for u in extra_o),
                            max(dag_layer[u] for u in extra_o),
                        ):
                            if ex_lvl < layers[-1] and ex_lvl not in target_lvls:
                                target_lvls.append(ex_lvl)
                    for lvl_b in proved_layers_desc[:6]:
                        if lvl_b not in target_lvls and (not large_net or lvl_b >= layers[-1] - 12):
                            target_lvls.append(lvl_b)
                    seen_frontiers: set[tuple[str, ...]] = {tuple(direct_ups)}
                    if tried_sticky_key is not None:
                        seen_frontiers.add(tried_sticky_key)
                    for idx_p, cut_lvl in enumerate(target_lvls):
                        if left() <= 1.0:
                            break
                        dep_at_lvl = direct_proved_deps(raw_cbits, max_layer=cut_lvl)
                        if not dep_at_lvl:
                            continue
                        top_peeled = [u for u in order if u in dep_at_lvl]
                        fkey = tuple(top_peeled)
                        if fkey in seen_frontiers:
                            continue
                        seen_frontiers.add(fkey)
                        rw_cuts = compute_rewirable(top_peeled)
                        ok3, fo3, fc3, fex_c3, fex_o3, _ = try_prove_local(
                            f"c{cut_idx}t{idx_p}", nm, raw_cbits, top_peeled,
                            cec_to=peel_to, use_global_sigs=True, rewire_cuts=rw_cuts or None,
                        )
                        if ok3:
                            ok, fo, fc, fex_c, fex_o = ok3, fo3, fc3, fex_c3, fex_o3
                            cov = len(fc or []) + len(fex_c or {})
                            used_deps = top_peeled
                            last_good_peel_lvl = cut_lvl
                            break
                # Bottom-layer peel (drop shallowest upstream layer) when still incomplete
                allow_peel = (not large_net) or (len(layers) >= 3) or (len(layers) == 2 and layers[-1] - layers[0] <= 2)
                if (not ok or cov * 4 < n_tgt * 3) and len(layers) > 1 and allow_peel and left() > 1.0:
                    peeled_ups = [u for u in direct_ups if dag_layer[u] > layers[0]]
                    if peeled_ups:
                        ok2, fo2, fc2, fex_c2, fex_o2, _ = try_prove_local(
                            f"c{cut_idx}p", nm, raw_cbits, peeled_ups, cec_to=min(2.5, per_to), use_global_sigs=True
                        )
                        cov2 = (len(fc2 or []) + len(fex_c2 or {})) if ok2 else 0
                        if ok2 and cov2 > cov:
                            ok, fo, fc, fex_c, fex_o, cov = ok2, fo2, fc2, fex_c2, fex_o2, cov2
                            used_deps = peeled_ups
            # Fall back to local free-cut re-simulation ONLY if global signatures + anti-chain peel
            # still did not close this cut (and cap tightly on huge nets to avoid burning 12s/layer).
            if direct_ups and (not ok or cov * 2 < n_tgt) and left() > 1.5 and (len(orig.gates) < 25_000 or not ok):
                loc_to = min(3.0, per_to) if len(orig.gates) >= 25_000 else per_to
                ok_l, fo_l, fc_l, fex_c_l, fex_o_l, _ = try_prove_local(
                    f"c{cut_idx}a", nm, raw_cbits, direct_ups, cec_to=loc_to, use_global_sigs=False
                )
                cov_l = (len(fc_l or []) + len(fex_c_l or {})) if ok_l else 0
                if ok_l and (not ok or cov_l > cov):
                    ok, fo, fc, fex_c, fex_o, cov = ok_l, fo_l, fc_l, fex_c_l, fex_o_l, cov_l
                    used_deps = list(direct_ups)
            # Never drop ALL upstream cuts to monolithic full-cone CEC (`up_names=[]`) on deep
            # layers of large netlists — that causes exponential blowup on auxiliary non-frontier wires.
            if not ok and direct_ups and left() > 1.0 and (len(orig.gates) < 5_000 or dag_layer.get(nm, 0) <= 2):
                ok, fo, fc, fex_c, fex_o, _ = try_prove_local(
                    f"c{cut_idx}f", nm, raw_cbits, [], cec_to=fb_to, use_global_sigs=True
                )
                if ok:
                    used_deps = []
            return nm, ok, fo, fc, fex_c, fex_o, used_deps

        def _commit_cut(nm: str, ok: bool, fo, fc, fex_c, fex_o, used_deps: list[str] | None = None) -> None:
            if ok and (fo or fex_c):
                if nm in proved_o:
                    proved_o[nm] = list(proved_o[nm]) + list(fo or [])
                    proved_c[nm] = list(proved_c[nm]) + list(fc or [])
                    proved_exact_c[nm].update(fex_c or {})
                    proved_exact_o[nm].update(fex_o or {})
                    if used_deps is not None:
                        proved_deps.setdefault(nm, set()).update(used_deps)
                else:
                    proved_o[nm] = fo or []
                    proved_c[nm] = fc or []
                    proved_exact_c[nm] = fex_c or {}
                    proved_exact_o[nm] = fex_o or {}
                    proved_order.append(nm)
                    proved_deps[nm] = set(used_deps or ())
                for b in (fc or []):
                    cut_bit_owner[b] = nm
                for b in (fex_c or {}):
                    cut_bit_owner[b] = nm
                for targets in (fo or []):
                    for onid, _ in targets:
                        orig_cut_bit_owner[onid] = nm
                for onid in (fex_o or {}):
                    orig_cut_bit_owner[onid] = nm

        incomplete_cuts: dict[str, tuple[list[int], list[str]]] = {}  # nm -> (missing_cb, dups)

        def _record_incomplete(bnms: list[str], bbits: list[int], dups: list[str], fc, fex_c) -> None:
            covered = set(fc or ()) | set(fex_c or ())
            for nm in bnms:
                miss = [b for b in cand_wires[nm] if b in bbits and b not in covered and b not in cut_bit_owner]
                if miss:
                    incomplete_cuts[nm] = (miss, list(dups))
                else:
                    incomplete_cuts.pop(nm, None)

        def _patch_upstream_incomplete(dups: list[str], tag_id: int) -> bool:
            patched = False
            for u in dups:
                info = incomplete_cuts.pop(u, None)
                if info is None or left() <= 1.0:
                    continue
                miss_cb, u_dups = info
                miss_cb = [b for b in miss_cb if b not in cut_bit_owner]
                if not miss_cb:
                    continue
                ok_m, fo_m, fc_m, fex_cm, fex_om, _ = try_prove_local(
                    f"p{tag_id}_{u[:8]}", u, miss_cb, u_dups, cec_to=min(4.0, max(0.5, left())), use_global_sigs=False
                )
                if ok_m and (fc_m or fex_cm):
                    _commit_cut(u, True, fo_m, fc_m, fex_cm, fex_om, u_dups)
                    patched = True
            return patched

        def _commit_batch(batch_nms: list[str], ok: bool, fo, fc, fex_c, fex_o, used_deps: list[str] | None = None) -> None:
            if not ok or not (fo or fex_c):
                return
            if len(batch_nms) == 1:
                _commit_cut(batch_nms[0], ok, fo, fc, fex_c, fex_o, used_deps)
                return
            c_to_o = dict(zip(fc or [], fo or []))
            fex_c = fex_c or {}
            fex_o = fex_o or {}
            assigned_c: set[int] = set()
            for nm in batch_nms:
                wset = set(cand_wires[nm])
                sub_c = [b for b in (fc or []) if b in wset and b not in assigned_c]
                sub_o = [c_to_o[b] for b in sub_c]
                sub_exc = {b: fex_c[b] for b in fex_c if b in wset and b not in assigned_c}
                assigned_c.update(sub_c)
                assigned_c.update(sub_exc)
                if sub_o or sub_exc:
                    _commit_cut(nm, True, sub_o, sub_c, sub_exc, fex_o if nm == batch_nms[0] else {}, used_deps)

        cut_counter = 0
        total_cuts = len(order)
        sorted_layers = sorted(layer_groups)

        def _process_layer(lyr: int) -> bool:
            nonlocal cut_counter
            if left() <= 0.5:
                return False
            # Group sibling wires in this DAG layer that share identical proved upstream deps
            # (e.g. multi-output stage boundaries) into combined CEC batches up to 512 bits.
            grouped: dict[tuple[str, ...], list[str]] = {}
            for nm in layer_groups[lyr]:
                dep_set = direct_proved_deps(cand_wires[nm])
                dups = tuple(u for u in order if u in dep_set)
                grouped.setdefault(dups, []).append(nm)
            batches: list[tuple[int, list[str], list[int], list[str], int]] = []
            for dups_t, nms in grouped.items():
                cur_nms: list[str] = []
                cur_bits: list[int] = []
                cur_seen: set[int] = set()
                for nm in nms:
                    new_b = [b for b in cand_wires[nm] if b not in cur_seen and b not in cut_bit_owner]
                    if cur_nms and len(cur_bits) + len(new_b) > 512:
                        cut_counter += len(cur_nms)
                        batches.append((cut_counter, cur_nms, cur_bits, list(dups_t), max(1, total_cuts - cut_counter + 1)))
                        cur_nms, cur_bits, cur_seen = [], [], set()
                        new_b = [b for b in cand_wires[nm] if b not in cut_bit_owner]
                    if new_b:
                        cur_nms.append(nm)
                        cur_bits.extend(new_b)
                        cur_seen.update(new_b)
                if cur_nms:
                    cut_counter += len(cur_nms)
                    batches.append((cut_counter, cur_nms, cur_bits, list(dups_t), max(1, total_cuts - cut_counter + 1)))

            if not batches:
                return True
            any_proved = False
            if workers <= 1 or len(batches) == 1:
                for ci, bnms, bbits, dups, rem_c in batches:
                    if left() <= 0.4:
                        break
                    _, ok, fo, fc, fex_c, fex_o, used_d = solve_one_cut(ci, bnms[0], bbits, dups, rem_c)
                    if not ok and dups and _patch_upstream_incomplete(dups, ci):
                        _, ok, fo, fc, fex_c, fex_o, used_d = solve_one_cut(ci * 10 + 9, bnms[0], bbits, dups, rem_c)
                    if ok:
                        _commit_batch(bnms, ok, fo, fc, fex_c, fex_o, used_d)
                        _record_incomplete(bnms, bbits, dups, fc, fex_c)
                        any_proved = True
                    elif len(bnms) > 1 and left() > 1.0:
                        for j_i, nm in enumerate(bnms):
                            if left() <= 0.4:
                                break
                            r_one = solve_one_cut(ci * 100 + j_i, nm, cand_wires[nm], dups, rem_c)
                            if r_one[1]:
                                any_proved = True
                            _commit_cut(*r_one)
                            if r_one[1]:
                                _record_incomplete([nm], cand_wires[nm], dups, r_one[3], r_one[4])
            else:
                with ThreadPoolExecutor(max_workers=min(workers, len(batches))) as pool:
                    futs = [
                        (bnms, bbits, dups, ci, rem_c, pool.submit(solve_one_cut, ci, bnms[0], bbits, dups, rem_c))
                        for ci, bnms, bbits, dups, rem_c in batches
                    ]
                    for bnms, bbits, dups, ci, rem_c, fut in futs:
                        _, ok, fo, fc, fex_c, fex_o, used_d = fut.result()
                        if not ok and dups and _patch_upstream_incomplete(dups, ci):
                            _, ok, fo, fc, fex_c, fex_o, used_d = solve_one_cut(ci * 10 + 9, bnms[0], bbits, dups, rem_c)
                        if ok:
                            _commit_batch(bnms, ok, fo, fc, fex_c, fex_o, used_d)
                            _record_incomplete(bnms, bbits, dups, fc, fex_c)
                            any_proved = True
                        elif len(bnms) > 1 and left() > 1.0:
                            for j_i, nm in enumerate(bnms):
                                if left() <= 0.4:
                                    break
                                r_one = solve_one_cut(ci * 100 + j_i, nm, cand_wires[nm], dups, rem_c)
                                if r_one[1]:
                                    any_proved = True
                                _commit_cut(*r_one)
                                if r_one[1]:
                                    _record_incomplete([nm], cand_wires[nm], dups, r_one[3], r_one[4])
            return any_proved

        def _try_sat_sweep_residual(active_list: list[str], budget_cap: float) -> bool:
            if not active_list or len(orig.gates) < 2_000 or left() < 4.0:
                return False
            from .sat_sweep import sat_sweep_prove

            ro, rc = merge_cut_groups(active_list, proved_o, proved_c)
            if not ro or not rc:
                return False
            rexc: dict[int, tuple] = {}
            rexo: dict[int, tuple] = {}
            for u in active_list:
                for cb, sub in proved_exact_c.get(u, {}).items():
                    rexc.setdefault(cb, sub)
                for on, sub in proved_exact_o.get(u, {}).items():
                    rexo.setdefault(on, sub)
            o_sub = build_multi_cut_view(
                orig_work, [Word("r", orig_pos_aligned, False)],
                ro, rexo, drv=orig_work_drv,
            )
            c_sub = build_multi_cut_view(
                cand, [Word("r", cand_pos_aligned, False)],
                rc, rexc, drv=cand_drv, pi_words_ordered=cand_in_ordered,
            )
            if len(o_sub.gates) < 2_000 or left() < 3.0:
                return False
            sw_to = min(budget_cap, max(1.0, left() * 0.45))
            sw_res = sat_sweep_prove(
                o_sub, c_sub, sw_to,
                deadline_monotonic=min(deadline, time.monotonic() + sw_to),
                cancel_event=cancel_event,
            )
            return sw_res["status"] == "proved" and left() > 0

        def _return_proved(method_name: str) -> dict:
            if store is not None and store._db_path is not None:
                for w in orig.out_words:
                    o_sha = canonical_cone_digest(orig, w.bits)
                    c_sha = canonical_cone_digest(cand, cand_out_by_name[w.name].bits)
                    ckey = store.cert_key(o_sha, c_sha, {}, scope="po")
                    store.put_proved_cert(ckey, method_name)
            return {
                "status": "proved",
                "method": method_name,
                "proved_cuts": len(proved_o),
                "total_candidate_cuts": len(order),
                "workers_used": workers,
                "outputs": [
                    {"po": w.name, "width": w.width, "status": "proved", "method": method_name}
                    for w in orig.out_words
                ],
                "seconds": round(time.monotonic() - started, 4),
            }

        consec_failed = 0
        tried_early_sweep = False
        for lyr_pos, lyr in enumerate(sorted_layers):
            if left() <= 0.5:
                break
            proved_here = _process_layer(lyr)
            if proved_here:
                consec_failed = 0
            else:
                consec_failed += 1
            # For shallow-frontier circuits (<16 layers), try fast SAT-sweeping once after layer 0;
            # for deep pipelines (>=16 layers) that are proving layer-by-layer, defer SAT-sweeping
            # until a layer actually stalls so we don't waste 18-36s mid-ladder.
            should_try_sweep = (
                not tried_early_sweep
                and proved_o
                and len(sorted_layers) >= 4
                and len(orig.gates) >= 5_000
                and (
                    (proved_here and lyr_pos == 0 and len(sorted_layers) < 16)
                    or (not proved_here and lyr_pos <= 2)
                )
            )
            if should_try_sweep:
                tried_early_sweep = True
                active_now = [u for u in order if u in proved_o]
                if _try_sat_sweep_residual(active_now, 15.0):
                    return _return_proved("auto-word-frontier-sat-sweep")
            # Bail out of deep stalled ladders early so `_prove_residual_peelback` gets full budget
            if consec_failed >= 6 and len(proved_o) >= 4 and len(orig.gates) >= 5_000:
                break

        if not proved_o or left() <= 0.3:
            return _unknown("no cuts proved or deadline reached", len(proved_o), len(order))

        po_dep_set = direct_proved_deps(cand_pos_aligned)
        # Also include any proved cut directly owning a PO bit (when a PO bit itself is in cut_bit_owner)
        for b in cand_pos_aligned:
            ow = cut_bit_owner.get(b)
            if ow is not None:
                po_dep_set.add(ow)
        active_ups = [u for u in order if u in po_dep_set]
        remaining = _prove_residual_peelback(
            orig_work, orig_work_drv, cand, cand_drv, cand_in_ordered,
            orig_pos_aligned, cand_pos_aligned, active_ups, dag_layer,
            proved_o, proved_c, proved_exact_c, proved_exact_o,
            root, left, cancel_event,
        )

        if not remaining and left() > 0:
            return _return_proved("auto-word-frontier-cec")
        return _unknown(
            f"residual unproved ({len(remaining)}/{len(orig_pos_aligned)} output bits remaining)",
            len(proved_o),
            len(order),
        )


def auto_word_frontier_cec(
    orig: Netlist,
    cand_verilog: str,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
    deadline_monotonic: float | None = None,
    cancel_event=None,
    max_workers: int | None = None,
) -> dict:
    """Automatic zero-hint topological word-frontier compositional CEC."""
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

    orig_out_names = {w.name for w in orig.out_words}
    wf_diag: dict[str, str] = {}
    cut_aig = elaborate_cut_aiger(
        cand_verilog, min(left() * 0.45, 45.0),
        orig_out_names=orig_out_names,
        preserve_boundary=True,
        cancel_event=cancel_event,
        diag=wf_diag,
    )
    if cut_aig is not None:
        cand, nw, _ = cut_aig
    else:
        if wf_diag.get("stage") in STAGE1_TERMINAL_STAGES:
            return _unknown(f"word-frontier elaboration failed at {wf_diag['stage']}: {wf_diag.get('error', '')}")
        mod = elaborate_word_frontier_gates(
            cand_verilog, min(left() * 0.40, 35.0), cancel_event=cancel_event
        )
        if mod is None:
            return _unknown("word-frontier elaboration unavailable or fewer than 2 multi-bit wires")
        try:
            parsed = yosys_mod_to_netlist(mod)
        except ValueError as exc:
            return _unknown(f"candidate word-frontier netlist rejected: {exc}")
        if parsed is None:
            return _unknown("candidate elaborated cells unsupported for word-frontier extraction")
        cand, nw = parsed

    return prove_word_frontier_pair(
        orig, cand, nw, max(0.1, left()),
        legal=legal, store=store, deadline_monotonic=deadline,
        cancel_event=cancel_event, max_workers=max_workers,
    )
