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
    cand_wires: dict[str, list[int]] = {}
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
            cand_wires[nm] = live_bits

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

    o_chk_nl = _clone_netlist(orig_work)
    o_chk_drv = dict(orig_work_drv)
    for cb, gcv in glob_const_cbs:
        if left_fn() <= 0.3:
            break
        o_copies = filter_support_bounded(by_cb[cb], ov, orig_drv, orig_level)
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
            if left_fn() <= 0.25:
                break
            u_o2, _ = merge_cut_groups(ku, proved_o, proved_c)
            oe2: dict[int, tuple] = {}
            for u in ku:
                for onn, sub in proved_exact_o.get(u, {}).items():
                    oe2.setdefault(onn, sub)
            ov_lhs = build_multi_cut_view(
                o_chk_nl, [Word(f"k_{cb}", [t_lhs], False)], u_o2, oe2, drv=o_chk_drv
            )
            ov_rhs = build_multi_cut_view(
                o_chk_nl, [Word(f"k_{cb}", [t_rhs], False)], u_o2, oe2, drv=o_chk_drv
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
            if st_r == "equiv" and left_fn() > 0:
                clean_set = set(clean)
                remaining = [i for i in remaining if i not in clean_set]
                if not remaining:
                    break
        layers = sorted({dag_layer[u] for u in active_ups})
        if len(layers) <= 1:
            break
        active_ups = [u for u in active_ups if dag_layer[u] > layers[0]]
        step_idx += 1
    return remaining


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
    po_nets, _ = cand.fanin_cone(cand_pos_aligned)
    multi: dict[str, list[int]] = {}
    for k, v in nw.items():
        if len(v["bits"]) < 4:
            continue
        # Canonicalize inverted/buffered AIGER cut taps to underlying internal gate outputs
        # so cutting at `base` cleanly cuts both positive and negative downstream uses.
        canon_bits = [strip_not_buf(b, cand_drv)[0] for b in v["bits"]]
        if set(canon_bits) & po_nets:
            multi[k] = canon_bits
    if len(multi) < 2 or left() < 2.0:
        return _unknown("fewer than 2 live multi-bit candidate wires")

    cand_wires, order, dag_layer, layer_groups, glob_bundle = _discover_matched_wires(
        orig, cand, multi, cand_in_by_name, orig_pos_aligned, cand_pos_aligned, po_nets
    )
    pats, lanes, gmvec, g_pi_sig, orig_sig_glob, vc_glob, orig_po_nets = glob_bundle
    if len(cand_wires) < 2 or left() < 1.5:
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
    local_sim_cache: dict[tuple[tuple[str, ...], int], tuple] = {}
    cache_lock = threading.Lock()
    workers = effective_verify_workers(4) if max_workers is None else max(1, int(max_workers))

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
            o_full = build_multi_cut_view(
                orig_work, orig_work.out_words, use_o, o_exact_subs, drv=orig_work_drv
            )
            lpats = generate_multi_density_patterns(o_full.in_words, n_random=512, seed=31415 + len(up_names))
            llanes = (len(lpats) + 63) // 64
            pv: dict[int, np.ndarray] = {}
            for w in o_full.in_words:
                pv.update(pack_word_values(w, [p[w.name] for p in lpats], llanes))
            vo_loc = simulate(o_full, pv, llanes)
            lmvec = _mask_vec(len(lpats), llanes)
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
                if nid not in orig_po_nets or nid in cut_onids or _const_val_vec(arr, lmvec) is not None:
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
            use_o, use_c = merge_cut_groups(up_names, proved_o, proved_c)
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
                c_sim_view = build_multi_cut_view(
                    cand, [Word(nm, target_cb, False)], use_c, c_exact_subs,
                    drv=cand_drv, pi_words_ordered=cand_in_ordered,
                )
                pv_c: dict[int, np.ndarray] = {}
                for w in c_sim_view.in_words:
                    pv_c.update(pack_word_values(w, [p[w.name] for p in lpats], llanes))
                vc_loc = simulate(c_sim_view, pv_c, llanes)
                if use_c:
                    dep_pats = generate_multi_density_patterns(c_sim_view.in_words, n_random=128, seed=99173)
                    dep_pats2 = generate_multi_density_patterns(c_sim_view.in_words, n_random=128, seed=19937)
                    n_dp = min(len(dep_pats), len(dep_pats2))
                    d_lanes = (n_dp + 63) // 64
                    dmvec = _mask_vec(n_dp, d_lanes)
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
                hits = l_orig_sig.get(sk) or []
                if hits and len(hits) <= 32:
                    for n, inv in dedup_not_buf(hits, orig_drv):
                        pairs.append(("o", cb, n, inv))
            if not pairs:
                return False, None, None, None, None, len(target_cb)

            for rnd in range(15):
                if not pairs or left() <= 0.25:
                    return False, None, None, None, None, len(target_cb)
                o_nl = _clone_netlist(orig_work)
                o_drv_local = dict(orig_work_drv)
                o_bits: list[int] = []
                c_bits: list[int] = []
                for kind, cb, val, inv in pairs:
                    if kind == "const":
                        o_bits.append(o_nl.const1 if val else o_nl.const0)
                    else:
                        src_n = val[0] if kind == "pi" else val
                        if inv:
                            t = o_nl.new_net()
                            g = Gate("not", t, (src_n,))
                            o_nl.gates.append(g)
                            o_drv_local[t] = g
                            o_bits.append(t)
                        else:
                            o_bits.append(src_n)
                    c_bits.append(cb)
                ov = build_multi_cut_view(o_nl, [Word(nm, o_bits, False)], use_o, o_exact_subs, drv=o_drv_local)
                cv = build_multi_cut_view(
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
                        if not up_names and min(len(orig.support_pis([n])) for n, _ in oc) <= 4:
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

        def solve_one_cut(cut_idx: int, nm: str, direct_ups: list[str], rem_cuts: int):
            if left() <= 0.4:
                return nm, False, None, None, None, None
            raw_cbits = cand_wires[nm]
            if workers <= 1:
                per_to = min(4.0, max(1.0, left() / max(3, rem_cuts) * 1.5))
                fb_to = min(2.0, per_to)
            else:
                per_to = 12.0
                fb_to = 8.0
            ok, fo, fc, fex_c, fex_o, n_tgt = try_prove_local(f"c{cut_idx}a", nm, raw_cbits, direct_ups, cec_to=per_to)
            cov = (len(fc or []) + len(fex_c or {})) if ok else 0
            if direct_ups and (not ok or cov < n_tgt) and left() > 1.0:
                layers = sorted({dag_layer[u] for u in direct_ups})
                if len(layers) > 1:
                    peeled_ups = [u for u in direct_ups if dag_layer[u] > layers[0]]
                    ok2, fo2, fc2, fex_c2, fex_o2, _ = try_prove_local(f"c{cut_idx}p", nm, raw_cbits, peeled_ups, cec_to=per_to)
                    cov2 = (len(fc2 or []) + len(fex_c2 or {})) if ok2 else 0
                    if ok2 and cov2 > cov:
                        ok, fo, fc, fex_c, fex_o = ok2, fo2, fc2, fex_c2, fex_o2
            if not ok and direct_ups and left() > 1.0:
                ok, fo, fc, fex_c, fex_o, _ = try_prove_local(f"c{cut_idx}f", nm, raw_cbits, [], cec_to=fb_to)
            return nm, ok, fo, fc, fex_c, fex_o

        def _commit_cut(nm: str, ok: bool, fo, fc, fex_c, fex_o) -> None:
            if ok and (fo or fex_c):
                proved_o[nm] = fo or []
                proved_c[nm] = fc or []
                proved_exact_c[nm] = fex_c or {}
                proved_exact_o[nm] = fex_o or {}

        cut_counter = 0
        total_cuts = len(order)
        for lyr in sorted(layer_groups):
            if left() <= 0.5:
                break
            jobs = []
            for nm in layer_groups[lyr]:
                cut_counter += 1
                dups = [u for u in order if u in direct_proved_deps(cand_wires[nm])]
                jobs.append((cut_counter, nm, dups, max(1, total_cuts - cut_counter + 1)))
            if workers <= 1 or len(jobs) == 1:
                for ci, nm, dups, rem_c in jobs:
                    if left() <= 0.4:
                        break
                    _commit_cut(*solve_one_cut(ci, nm, dups, rem_c))
            else:
                warmed_keys: set[tuple[str, ...]] = set()
                for _, _, dups, _ in jobs:
                    tk = tuple(dups)
                    if tk not in warmed_keys and left() > 0.5:
                        warmed_keys.add(tk)
                        uo_w, _ = merge_cut_groups(dups, proved_o, proved_c)
                        oe_w: dict[int, tuple] = {}
                        for u in dups:
                            for on, sub in proved_exact_o.get(u, {}).items():
                                oe_w.setdefault(on, sub)
                        get_local_sigs(dups, uo_w, oe_w)
                with ThreadPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
                    futs = [pool.submit(solve_one_cut, ci, nm, dups, rem_c) for ci, nm, dups, rem_c in jobs]
                    for fut in futs:
                        _commit_cut(*fut.result())

        if not proved_o or left() <= 0.3:
            return _unknown("no cuts proved or deadline reached", len(proved_o), len(order))

        active_ups = [u for u in order if u in direct_proved_deps(cand_pos_aligned)]
        remaining = _prove_residual_peelback(
            orig_work, orig_work_drv, cand, cand_drv, cand_in_ordered,
            orig_pos_aligned, cand_pos_aligned, active_ups, dag_layer,
            proved_o, proved_c, proved_exact_c, proved_exact_o,
            root, left, cancel_event,
        )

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
                "workers_used": workers,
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
