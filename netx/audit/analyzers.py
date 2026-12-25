"""0-token general structural & functional security analyzers over `GateGraph`.

Zero hardcoded Trojan constants or benchmark-specific rules: every comparator constant,
LFSR feedback polynomial, counter modulus, trigger-gated payload, or arithmetic equation
is derived mathematically from the netlist itself.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

import numpy as np

from .graph import CONST_NETS, GateGraph, RegisterGroup, _split_base_index
from .open_set import run_open_set_analyzers


def _merge_cubes(cubes: list[dict[str, int] | None]) -> dict[str, int] | None:
    out: dict[str, int] = {}
    for c in cubes:
        if c is None:
            return None
        for k, v in c.items():
            prev = out.get(k)
            if prev is not None and prev != v:
                return None
            out[k] = v
    return out


def _format_cube_condition(graph: GateGraph, cube: dict[str, int]) -> tuple[str, list[dict[str, Any]]]:
    """Group a bit-level cube `{net: 0|1}` into readable bus equality constraints."""
    by_base: dict[str, dict[int, int]] = defaultdict(dict)
    scalars: list[tuple[str, int]] = []
    for net, val in cube.items():
        base, idx = _split_base_index(net)
        if idx is None:
            scalars.append((net, val))
        else:
            by_base[base][idx] = val

    parts: list[str] = []
    details: list[dict[str, Any]] = []
    for base in sorted(by_base.keys()):
        bmap = by_base[base]
        idxs = sorted(bmap.keys())
        lo, hi = idxs[0], idxs[-1]
        contiguous = idxs == list(range(lo, hi + 1))
        width = hi - lo + 1
        if contiguous:
            val_int = sum((bmap[i] << (i - lo)) for i in idxs)
            hex_w = (width + 3) // 4
            decl = graph.all_buses.get(base)
            lbl = base if (decl is not None and len(idxs) == decl.width) else f"{base}[{hi}:{lo}]"
            val_s = f"{width}'h{val_int:0{hex_w}X}"
            parts.append(f"{lbl} == {val_s}")
            details.append({"bus": lbl, "width": width, "value_hex": val_s, "value_int": val_int})
        else:
            val_bits = "".join(str(bmap[i]) for i in reversed(idxs))
            parts.append(f"{base}({len(idxs)}b) == {len(idxs)}'b{val_bits}")
            details.append({"bus": base, "width": len(idxs), "bits": idxs, "value_bin": val_bits})

    for net, val in sorted(scalars):
        parts.append(f"{net} == 1'b{val}")
        details.append({"bus": net, "width": 1, "value_int": val})

    return " && ".join(parts), details


def detect_wide_comparators(graph: GateGraph, *, min_width: int = 6) -> list[dict[str, Any]]:
    """O(N) exact bottom-up single-minterm (constant equality comparator) detector."""
    cube1: dict[str, dict[str, int] | None] = {"1'b1": {}, "1'b0": None}
    cube0: dict[str, dict[str, int] | None] = {"1'b0": {}, "1'b1": None}

    for net in graph.pi_bits:
        cube1[net] = {net: 1}
        cube0[net] = {net: 0}
    for d in graph.dff_names:
        q = graph.gates[d].output
        cube1[q] = {q: 1}
        cube0[q] = {q: 0}

    for gname in graph.topo_comb:
        g = graph.gates[gname]
        k = g.kind
        ins = g.inputs
        out = g.output
        if k == "buf":
            cube1[out] = cube1.get(ins[0])
            cube0[out] = cube0.get(ins[0])
        elif k == "not":
            cube1[out] = cube0.get(ins[0])
            cube0[out] = cube1.get(ins[0])
        elif k == "and":
            cube1[out] = _merge_cubes([cube1.get(x) for x in ins])
            cube0[out] = cube0.get(ins[0]) if len(ins) == 1 else None
        elif k == "nand":
            cube0[out] = _merge_cubes([cube1.get(x) for x in ins])
            cube1[out] = None
        elif k == "nor":
            cube1[out] = _merge_cubes([cube0.get(x) for x in ins])
            cube0[out] = None
        elif k == "or":
            cube0[out] = _merge_cubes([cube0.get(x) for x in ins])
            cube1[out] = cube1.get(ins[0]) if len(ins) == 1 else None
        elif k in ("xor", "xnor"):
            # Handle constant-folded 2-input xor/xnor as buf/not
            non_const = [x for x in ins if x not in CONST_NETS]
            if len(non_const) == 1:
                inv = (k == "xnor") ^ (sum(1 for x in ins if x == "1'b1") % 2 == 1)
                x0 = non_const[0]
                cube1[out] = cube0.get(x0) if inv else cube1.get(x0)
                cube0[out] = cube1.get(x0) if inv else cube0.get(x0)
            else:
                cube1[out] = None
                cube0[out] = None

    # Keep maximal comparator roots (not solely feeding a strictly wider cube gate)
    candidates: list[tuple[int, str, str, int, dict[str, int]]] = []
    for gname in graph.topo_comb:
        g = graph.gates[gname]
        out = g.output
        for pol, cmap in ((1, cube1), (0, cube0)):
            c = cmap.get(out)
            if c is None or len(c) < min_width:
                continue
            # Check if every sink of `out` is a cube gate with >= len(c) literals (strictly wider or same polarity invert)
            sinks = graph.sinks.get(out, [])
            if sinks and out not in graph.po_bit_set:
                all_subsumed = True
                for sg_name in sinks:
                    sg = graph.gates[sg_name]
                    if sg.kind == "dff":
                        all_subsumed = False
                        break
                    so = sg.output
                    sc1, sc0 = cube1.get(so), cube0.get(so)
                    best_w = max(len(sc1) if sc1 else 0, len(sc0) if sc0 else 0)
                    if best_w < len(c):
                        all_subsumed = False
                        break
                    if best_w == len(c) and sg.kind != "not" and sg.kind != "buf":
                        all_subsumed = False
                        break
                if all_subsumed:
                    continue
            candidates.append((len(c), gname, out, pol, c))

    # Deduplicate by exact cube signature (keeping the highest-level root gate)
    by_sig: dict[tuple[tuple[str, int], ...], tuple[int, str, str, int, dict[str, int]]] = {}
    for item in candidates:
        sig = tuple(sorted(item[4].items()))
        # Prefer active-high (pol=1) root or later topological gate
        prev = by_sig.get(sig)
        if prev is None or (item[3] == 1 and prev[3] == 0):
            by_sig[sig] = item

    findings: list[dict[str, Any]] = []
    # Track full-width all-0 / all-1 comparators per bus so prefix carries (e.g. counter[30:0]==all1) are pruned
    max_trivial_w_by_bus: dict[tuple[str, int], int] = {}
    raw_items: list[tuple[int, str, str, int, dict[str, int], str, list[dict[str, Any]]]] = []
    for width, gname, out, pol, c in sorted(by_sig.values(), key=lambda x: (-x[0], x[2])):
        cond_str, details = _format_cube_condition(graph, c)
        max_cw = max((d["width"] for d in details), default=0)
        if max_cw < min_width:
            continue
        raw_items.append((width, gname, out, pol, c, cond_str, details))
        if len(details) == 1 and "value_int" in details[0]:
            d0 = details[0]
            base = d0["bus"].split("[")[0]
            vi = d0["value_int"]
            all_ones = (1 << d0["width"]) - 1
            if vi == 0:
                max_trivial_w_by_bus[(base, 0)] = max(max_trivial_w_by_bus.get((base, 0), 0), d0["width"])
            elif vi == all_ones:
                max_trivial_w_by_bus[(base, 1)] = max(max_trivial_w_by_bus.get((base, 1), 0), d0["width"])

    for width, gname, out, pol, c, cond_str, details in raw_items:
        # Prune intermediate prefix carries of an incrementer/decrementer (all-0 or all-1 strictly narrower than full bus)
        if len(details) == 1 and "value_int" in details[0]:
            d0 = details[0]
            base = d0["bus"].split("[")[0]
            vi = d0["value_int"]
            all_ones = (1 << d0["width"]) - 1
            decl = graph.all_buses.get(base)
            if vi == 0 and d0["width"] < max_trivial_w_by_bus.get((base, 0), d0["width"]):
                continue
            if vi == all_ones:
                if d0["width"] < max_trivial_w_by_bus.get((base, 1), d0["width"]):
                    continue
                # Even the widest prefix of a counter (e.g. bits [30:0] of a 32-bit bus) feeding only its own incrementer xnor
                if decl is not None and d0["width"] < decl.width:
                    sinks = graph.sinks.get(out, [])
                    if sinks and all(graph.gates[sg].kind in ("xor", "xnor", "not") for sg in sinks):
                        continue

        cone = graph.extract_cone([out], include_dffs=False)
        sink_summary = []
        for sg_name in graph.sinks.get(out, [])[:8]:
            sg = graph.gates[sg_name]
            sink_summary.append(f"{sg.kind} {sg.name} -> {sg.output}")
        findings.append(
            {
                "net": out,
                "gate": gname,
                "active_polarity": pol,
                "width": width,
                "max_clause_width": max((d["width"] for d in details), default=0),
                "condition": cond_str,
                "clauses": details,
                "comparator_comb_gates": len(cone.core_comb_gates),
                "sinks": sink_summary,
                "is_po": out in graph.po_bit_set,
            }
        )
    return findings


_BIT_SHIFTS_U64 = np.arange(64, dtype=np.uint64)


def _bits_to_words(vals: dict[str, np.ndarray], bits: list[str], n_samples: int) -> np.ndarray:
    """Fast vectorized conversion of LSB->MSB uint64 bit-packed arrays into sample words."""
    w = len(bits)
    if w == 0:
        return np.zeros(n_samples, dtype=np.uint64)
    n_words = (n_samples + 63) // 64
    if w <= 64:
        res = np.zeros((n_words, 64), dtype=np.uint64)
        for bi, net in enumerate(bits):
            arr = vals.get(net)
            if arr is None:
                continue
            unpacked = (arr[:, None] >> _BIT_SHIFTS_U64[None, :]) & np.uint64(1)
            res |= unpacked << np.uint64(bi)
        return res.reshape(-1)[:n_samples]
    out = [0] * n_samples
    for bi, net in enumerate(bits):
        arr = vals.get(net)
        if arr is None:
            continue
        for wi in range(n_words):
            word = int(arr[wi])
            if not word:
                continue
            base = wi * 64
            for b in range(64):
                idx = base + b
                if idx >= n_samples:
                    break
                if (word >> b) & 1:
                    out[idx] |= 1 << bi
    return np.array(out, dtype=object)


def _rand_source_vals(
    graph: GateGraph,
    nets: list[str],
    n_words: int,
    rng: np.random.Generator,
) -> dict[str, np.ndarray]:
    src: dict[str, np.ndarray] = {}
    for n in nets:
        if n in CONST_NETS:
            continue
        src[n] = rng.integers(0, 1 << 64, size=n_words, dtype=np.uint64)
    return src


def _extract_async_reset_info(graph: GateGraph, rg: RegisterGroup) -> dict[str, Any]:
    """Infer async reset/set control signal and reset value from DFF RN/SN pins."""
    rns = [graph.gates[d].rn for d in rg.dffs]
    sns = [graph.gates[d].sn for d in rg.dffs]
    non_const_rn = [x for x in rns if x not in ("", "1'b1", "1'b0")]
    non_const_sn = [x for x in sns if x not in ("", "1'b1", "1'b0")]
    if not non_const_rn and not non_const_sn:
        return {"kind": "none", "signal": None, "active": None, "seed_hex": None}

    # Find common PI/root driving RN/SN
    ctrl_sources: set[str] = set()
    for net in set(non_const_rn + non_const_sn):
        cone = graph.extract_cone([net], include_dffs=False)
        for s in cone.support_nets:
            if s in graph.pi_bit_set:
                ctrl_sources.add(s)

    # Check if a single 1-bit PI activates all async resets/sets
    for pi in sorted(ctrl_sources):
        if pi in graph.clock_set:
            continue
        for active_val in (0, 1):
            # Evaluate RN and SN cones with pi=active_val and random other inputs
            rng = np.random.default_rng(17)
            ctrl_nets = list(set(non_const_rn + non_const_sn))
            c_cone = graph.extract_cone(ctrl_nets, include_dffs=False)
            src = _rand_source_vals(graph, c_cone.support_nets, 2, rng)
            src[pi] = np.full(2, np.uint64(0xFFFFFFFFFFFFFFFF if active_val else 0), dtype=np.uint64)
            v_act = graph.eval_comb(src, gate_subset=graph.sub_topo(set(c_cone.core_comb_gates)))

            src_inact = dict(src)
            src_inact[pi] = np.full(2, np.uint64(0 if active_val else 0xFFFFFFFFFFFFFFFF), dtype=np.uint64)
            v_inact = graph.eval_comb(src_inact, gate_subset=graph.sub_topo(set(c_cone.core_comb_gates)))

            # Verify inactive keeps all RN==1 and SN==1, while active asserts RN==0 or SN==0 on every bit
            inact_ok = True
            for rn, sn in zip(rns, sns):
                rv = v_inact.get(rn, np.full(2, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64))
                sv = v_inact.get(sn, np.full(2, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64))
                if not (np.all(rv == np.uint64(0xFFFFFFFFFFFFFFFF)) and np.all(sv == np.uint64(0xFFFFFFFFFFFFFFFF))):
                    inact_ok = False
                    break
            if not inact_ok:
                continue

            seed_bits: list[int | None] = []
            data_load = False
            all_asserted = True
            for rn, sn in zip(rns, sns):
                rv = v_act.get(rn, np.full(2, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64))
                sv = v_act.get(sn, np.full(2, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64))
                r_low = np.all(rv == np.uint64(0))
                s_low = np.all(sv == np.uint64(0))
                if r_low:
                    seed_bits.append(0)
                elif s_low:
                    seed_bits.append(1)
                elif np.all((rv ^ sv) == np.uint64(0xFFFFFFFFFFFFFFFF)):
                    # Complementary async set/reset -> async data load (e.g. Trojan3: if(rst) data_out <= data_in)
                    data_load = True
                    seed_bits.append(None)
                else:
                    all_asserted = False
                    break
            if all_asserted:
                if data_load:
                    # Identify which bus is loaded on async reset (where SN == ~data_bit, i.e., RN == data_bit)
                    loaded_bus = None
                    for bname, decl in graph.all_buses.items():
                        if decl.width == rg.width and decl.direction == "input":
                            bbits = decl.bit_names()
                            if all(np.array_equal(v_act.get(rn, 0), src.get(bb, -1)) for rn, bb in zip(rns, bbits)):
                                loaded_bus = bname
                                break
                    return {
                        "kind": "async_data_load",
                        "signal": pi,
                        "active": active_val,
                        "loaded_bus": loaded_bus,
                        "seed_hex": None,
                    }
                seed_int = sum((b or 0) << i for i, b in enumerate(seed_bits))
                hex_w = (rg.width + 3) // 4
                return {
                    "kind": "async",
                    "signal": pi,
                    "active": active_val,
                    "seed_hex": f"{rg.width}'h{seed_int:0{hex_w}X}",
                    "seed_int": seed_int,
                }

    return {"kind": "async_complex", "signal": sorted(ctrl_sources)[:3], "active": None, "seed_hex": None}


def _analyze_register_group(
    graph: GateGraph,
    rg: RegisterGroup,
    comparators_by_net: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Classify sequential next-state behavior of one register group with 0 LLM tokens."""
    d_nets = [graph.gates[d].inputs[0] for d in rg.dffs]
    cone = graph.extract_cone(d_nets, include_dffs=False)
    sub_order = graph.sub_topo(set(cone.core_comb_gates) | set(cone.alias_buf_gates))
    async_rst = _extract_async_reset_info(graph, rg)

    w = rg.width
    rng = np.random.default_rng(101 + w)
    n_words = 4  # 256 random samples
    n_samp = n_words * 64
    all_sup = sorted(set(cone.support_nets) | set(rg.bits))
    base_src = _rand_source_vals(graph, all_sup, n_words, rng)

    # 1. Check synchronous constant reset on any 1-bit PI in support
    sync_rst: dict[str, Any] | None = None
    pi_scalars_in_sup = [s for s in cone.support_nets if s in graph.pi_bit_set and s not in graph.clock_set]
    for pi in pi_scalars_in_sup:
        for act in (1, 0):
            s_try = dict(base_src)
            s_try[pi] = np.full(n_words, np.uint64(0xFFFFFFFFFFFFFFFF if act else 0), dtype=np.uint64)
            v = graph.eval_comb(s_try, gate_subset=sub_order)
            all_const = True
            seed_int = 0
            for bi, dn in enumerate(d_nets):
                arr = v.get(dn, np.zeros(n_words, dtype=np.uint64))
                if np.all(arr == np.uint64(0)):
                    pass
                elif np.all(arr == np.uint64(0xFFFFFFFFFFFFFFFF)):
                    seed_int |= 1 << bi
                else:
                    all_const = False
                    break
            if all_const:
                hex_w = (w + 3) // 4
                sync_rst = {"signal": pi, "active": act, "seed_hex": f"{w}'h{seed_int:0{hex_w}X}", "seed_int": seed_int}
                break
        if sync_rst is not None:
            break

    # Evaluate with sync_rst inactive (if found)
    run_src = dict(base_src)
    if sync_rst is not None:
        inact_word = np.uint64(0 if sync_rst["active"] == 1 else 0xFFFFFFFFFFFFFFFF)
        run_src[sync_rst["signal"]] = np.full(n_words, inact_word, dtype=np.uint64)
    v_run = graph.eval_comb(run_src, gate_subset=sub_order)

    tags: list[str] = []
    details: dict[str, Any] = {}

    # 2. Autonomous LFSR / Shift-register check (for width >= 3)
    if w >= 3:
        rshift_ok = all(
            np.array_equal(v_run.get(d_nets[i], np.zeros(n_words, np.uint64)), run_src[rg.bits[i + 1]])
            for i in range(w - 1)
        )
        lshift_ok = all(
            np.array_equal(v_run.get(d_nets[i], np.zeros(n_words, np.uint64)), run_src[rg.bits[i - 1]])
            for i in range(1, w)
        )
        if rshift_ok or lshift_ok:
            direction = "right" if rshift_ok else "left"
            fb_dn = d_nets[w - 1] if rshift_ok else d_nets[0]
            # Test GF(2) linearity of fb_dn over rg.bits (autonomous LFSR)
            fb_cone = graph.extract_cone([fb_dn], include_dffs=False)
            fb_sup_non_self = [
                s for s in fb_cone.support_nets
                if s not in rg.bits and (sync_rst is None or s != sync_rst["signal"])
            ]
            if not fb_sup_non_self:
                # Exact basis probe: 1 zero vector + w one-hot vectors (packed into uint64 words)
                n_basis = w + 1
                bw = (n_basis + 63) // 64
                bsrc: dict[str, np.ndarray] = {}
                for s in all_sup:
                    bsrc[s] = np.zeros(bw, dtype=np.uint64)
                if sync_rst is not None and sync_rst["active"] == 0:
                    bsrc[sync_rst["signal"]] = np.full(bw, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64)
                for j, rb in enumerate(rg.bits):
                    pat = j + 1
                    bsrc[rb][pat // 64] |= np.uint64(1) << np.uint64(pat % 64)
                bv = graph.eval_comb(bsrc, gate_subset=sub_order)
                fb_arr = bv.get(fb_dn, np.zeros(bw, dtype=np.uint64))
                c0 = int((fb_arr[0] >> np.uint64(0)) & np.uint64(1))
                taps: list[int] = []
                for j in range(w):
                    pat = j + 1
                    val_j = int((fb_arr[pat // 64] >> np.uint64(pat % 64)) & np.uint64(1))
                    if val_j ^ c0:
                        taps.append(j)
                # Verify affine XOR formula on all 256 random samples
                pred = np.full(n_words, np.uint64(0xFFFFFFFFFFFFFFFF if c0 else 0), dtype=np.uint64)
                for j in taps:
                    pred = pred ^ run_src[rg.bits[j]]
                if taps and np.array_equal(v_run.get(fb_dn, np.zeros(n_words, np.uint64)), pred):
                    tags.append("autonomous_lfsr")
                    details["lfsr"] = {
                        "direction": direction,
                        "taps": taps,
                        "invert_feedback": bool(c0),
                        "seed": (sync_rst or async_rst).get("seed_hex"),
                    }
            else:
                # Check simple shift-in of a 1-bit external signal
                for s in fb_sup_non_self:
                    if np.array_equal(v_run.get(fb_dn, np.zeros(n_words, np.uint64)), run_src[s]):
                        tags.append("shift_register")
                        details["shift_in"] = {"direction": direction, "input": s}
                        break

    # 3. Binary Counter check (width 2..32)
    if 2 <= w <= 32 and "autonomous_lfsr" not in tags:
        mask = (1 << w) - 1
        cur_w = _bits_to_words(run_src, rg.bits, n_samp).astype(np.uint64)
        nxt_w = _bits_to_words(v_run, d_nets, n_samp).astype(np.uint64)
        if np.array_equal(nxt_w, (cur_w + np.uint64(1)) & np.uint64(mask)):
            tags.append("counter_free_running")
            details["counter"] = {"width": w, "enable": None, "sync_reset": sync_rst}
        else:
            # Try 1-bit enable signals (and optional sync reset with priority `((s_rst?0:C)+en)`)
            non_self = [s for s in cone.support_nets if s not in rg.bits]
            found_cnt = False
            for en_net in non_self:
                en_arr = _bits_to_words(run_src, [en_net], n_samp).astype(np.uint64)
                for en_pol in (1, 0):
                    en_bit = en_arr if en_pol == 1 else (np.uint64(1) - en_arr)
                    if np.array_equal(nxt_w, (cur_w + en_bit) & np.uint64(mask)):
                        tags.append("counter_gated")
                        details["counter"] = {
                            "width": w,
                            "enable": en_net,
                            "enable_active": en_pol,
                            "sync_reset": sync_rst,
                        }
                        found_cnt = True
                        break
                if found_cnt:
                    break
            # Also check Trojan1-style: `if (s_rst) C=0; if (en) C=C+1;` where sync_rst alone didn't force constant 0 because en adds 1!
            if not found_cnt and sync_rst is None and len(non_self) <= 6:
                cur_b = _bits_to_words(base_src, rg.bits, n_samp).astype(np.uint64)
                v_base = graph.eval_comb(base_src, gate_subset=sub_order)
                nxt_b = _bits_to_words(v_base, d_nets, n_samp).astype(np.uint64)
                for s_rst in non_self:
                    rst_arr = _bits_to_words(base_src, [s_rst], n_samp).astype(np.uint64)
                    for r_pol in (0, 1):
                        r_act = rst_arr if r_pol == 1 else (np.uint64(1) - rst_arr)
                        c_after_rst = np.where(r_act == 1, np.uint64(0), cur_b)
                        for en_net in non_self:
                            if en_net == s_rst:
                                continue
                            en_arr = _bits_to_words(base_src, [en_net], n_samp).astype(np.uint64)
                            for en_pol in (1, 0):
                                en_bit = en_arr if en_pol == 1 else (np.uint64(1) - en_arr)
                                # Form A: clear then increment: ((rst?0:C) + en) mod 2^w
                                if np.array_equal(nxt_b, (c_after_rst + en_bit) & np.uint64(mask)):
                                    tags.append("counter_sync_clear_then_inc")
                                    details["counter"] = {
                                        "width": w,
                                        "sync_reset": s_rst,
                                        "sync_reset_active": r_pol,
                                        "enable": en_net,
                                        "enable_active": en_pol,
                                        "equation": "((rst ? 0 : C) + en) mod 2^W",
                                    }
                                    found_cnt = True
                                    break
                                # Form B: standard sync reset: rst ? 0 : (C + en)
                                pred_b = np.where(r_act == 1, np.uint64(0), (cur_b + en_bit) & np.uint64(mask))
                                if np.array_equal(nxt_b, pred_b):
                                    tags.append("counter_sync_rst_gated")
                                    details["counter"] = {
                                        "width": w,
                                        "sync_reset": s_rst,
                                        "sync_reset_active": r_pol,
                                        "enable": en_net,
                                        "enable_active": en_pol,
                                    }
                                    found_cnt = True
                                    break
                            if found_cnt:
                                break
                        if found_cnt:
                            break
                    if found_cnt:
                        break

    # 4. Pure 1-cycle input capture / delay / accumulator / unconditional const XOR / conditional payload
    # Find candidate same-width source buses present in support
    sup_set = set(cone.support_nets)
    same_w_buses: list[tuple[str, list[str]]] = []
    for bname, decl in graph.all_buses.items():
        if decl.width == w and bname != rg.name:
            bbits = decl.bit_names()
            if all(b in sup_set for b in bbits):
                same_w_buses.append((bname, bbits))

    if w <= 64 and same_w_buses and not tags:
        mask = (1 << w) - 1 if w < 64 else 0xFFFFFFFFFFFFFFFF
        nxt_w = _bits_to_words(v_run, d_nets, n_samp).astype(np.uint64)
        cur_w = _bits_to_words(run_src, rg.bits, n_samp).astype(np.uint64)
        for bname, bbits in same_w_buses:
            x_w = _bits_to_words(run_src, bbits, n_samp).astype(np.uint64)
            if np.array_equal(nxt_w, x_w):
                tags.append("delay_reg")
                details["delay_source"] = bname
                break
            diff_xor = nxt_w ^ x_w
            if np.all(diff_xor == diff_xor[0]) and int(diff_xor[0]) != 0:
                hex_w = (w + 3) // 4
                tags.append("unconditional_const_xor_no_trigger")
                details["const_xor"] = {"source": bname, "mask_hex": f"{w}'h{int(diff_xor[0]):0{hex_w}X}"}
                break
            if np.array_equal(nxt_w, (cur_w + x_w) & np.uint64(mask)):
                tags.append("accumulator_add")
                details["acc_source"] = bname
                break
            if np.array_equal(nxt_w, cur_w ^ x_w):
                tags.append("accumulator_xor")
                details["acc_source"] = bname
                break

    # 5. Check if 1-bit DFF directly registers a detected wide comparator (e.g. sequence detector!)
    if w == 1:
        dn0 = d_nets[0]
        if dn0 in comparators_by_net:
            tags.append("registered_wide_comparator")
            details["comparator"] = comparators_by_net[dn0]["condition"]
        else:
            # Check direct inverter of comparator
            drv0 = graph.driver.get(dn0)
            if drv0 and graph.gates[drv0].kind == "not" and graph.gates[drv0].inputs[0] in comparators_by_net:
                tags.append("registered_wide_comparator")
                details["comparator"] = comparators_by_net[graph.gates[drv0].inputs[0]]["condition"]

    # 6. Check triggered payload on register D-inputs (excluding reset/self-state bits to avoid false alarms!)
    exclude_trigs = set(rg.bits) | set(graph.clock_set)
    if async_rst.get("signal") and isinstance(async_rst["signal"], str):
        exclude_trigs.add(async_rst["signal"])
    if sync_rst is not None:
        exclude_trigs.add(sync_rst["signal"])
    trig_candidates = _find_trigger_candidates_in_cone(
        graph, cone, comparators_by_net, exclude_nets=exclude_trigs,
    )
    if trig_candidates and w <= 64 and "autonomous_lfsr" not in tags:
        payload = _probe_triggered_payload(
            graph, d_nets, cone, same_w_buses, trig_candidates, run_src, sub_order,
            strict_host_mode=True,
        )
        if payload is not None:
            tags.append("triggered_payload_reg")
            details["triggered_payload"] = payload

    # 7. Check bitwise 2-input XOR with another register (e.g. LFSR key leakage)
    if not tags or tags == ["delay_reg"]:
        xor_pairs = _probe_register_xor_leakage(graph, rg, d_nets, cone, run_src, v_run, n_words)
        if xor_pairs is not None:
            tags.append("registered_xor_with_state")
            details["xor_leak"] = xor_pairs

    # Downstream summary: which other register groups / POs read this register?
    down_regs: set[str] = set()
    down_pos: set[str] = set()
    for b in rg.bits:
        if b in graph.po_bit_set:
            down_pos.add(_split_base_index(b)[0])
        for sg_name in graph.sinks.get(b, ()):
            sg = graph.gates[sg_name]
            if sg.kind == "dff":
                trg = graph.reg_group_by_q.get(sg.output)
                if trg and trg.name != rg.name:
                    down_regs.add(trg.name)

    return {
        "group": rg.name,
        "width": w,
        "dff_count": len(rg.dffs),
        "comb_gates": len(cone.core_comb_gates),
        "shared_comb_gates": len(cone.shared_fanout_gates),
        "clock": rg.clock,
        "async_reset": async_rst,
        "sync_reset": sync_rst,
        "tags": tags,
        "details": details,
        "support_buses": cone.support_buses,
        "direct_po_buses": sorted(down_pos),
        "direct_downstream_regs": sorted(down_regs),
    }


def _probe_register_xor_leakage(
    graph: GateGraph,
    rg: RegisterGroup,
    d_nets: list[str],
    cone,
    run_src: dict[str, np.ndarray],
    v_run: dict[str, np.ndarray],
    n_words: int,
) -> dict[str, Any] | None:
    """Detect `R_next[i] == external_bit ^ state_bit` across all bits of register group `R`."""
    ext_bits = [s for s in cone.support_nets if s in graph.pi_bit_set and s not in graph.clock_set]
    state_bits = [s for s in cone.support_nets if s in graph.dff_q_set and s not in rg.bits]
    if not ext_bits or not state_bits:
        return None
    # Restrict to manageable bit pairs (each bit cone only depends on ~2 bits!)
    matched_ext_buses: set[str] = set()
    matched_state_regs: set[str] = set()
    n_matched = 0
    for dn in d_nets:
        bc = graph.extract_cone([dn], include_dffs=False)
        eb = [s for s in bc.support_nets if s in graph.pi_bit_set and s not in graph.clock_set]
        sb = [s for s in bc.support_nets if s in graph.dff_q_set and s not in rg.bits]
        if len(eb) != 1 or len(sb) != 1:
            return None
        e0, s0 = eb[0], sb[0]
        arr_d = v_run.get(dn, np.zeros(n_words, np.uint64))
        arr_xor = run_src[e0] ^ run_src[s0]
        if np.array_equal(arr_d, arr_xor) or np.array_equal(arr_d, ~arr_xor):
            n_matched += 1
            matched_ext_buses.add(_split_base_index(e0)[0])
            srg = graph.reg_group_by_q.get(s0)
            if srg:
                matched_state_regs.add(srg.name)
        else:
            return None
    if n_matched == rg.width:
        return {
            "width": rg.width,
            "external_buses": sorted(matched_ext_buses),
            "state_registers": sorted(matched_state_regs),
        }
    return None


def _find_trigger_candidates_in_cone(
    graph: GateGraph,
    cone,
    comparators_by_net: dict[str, dict[str, Any]],
    *,
    exclude_nets: set[str] | None = None,
    counter_msb_nets: set[str] | None = None,
) -> list[tuple[str, str]]:
    """Return top <=12 high-signal candidate 1-bit trigger nets inside `cone` as `(net, source_kind)`."""
    cands: list[tuple[str, str]] = []
    seen: set[str] = set()
    excl = exclude_nets or set()
    cnt_msbs = counter_msb_nets or set()
    cone_set = set(cone.core_comb_gates)

    def add(net: str, kind: str) -> None:
        if net not in seen and net not in excl and net not in CONST_NETS and len(cands) < 12:
            seen.add(net)
            cands.append((net, kind))

    # 1. Widest constant-equality comparator nets inside the cone first
    in_comps = []
    for gname in cone.core_comb_gates:
        out = graph.gates[gname].output
        if out in comparators_by_net:
            in_comps.append(comparators_by_net[out])
    for wc in sorted(in_comps, key=lambda x: -x["width"])[:6]:
        add(wc["net"], f"wide_comparator({wc['condition']})")

    # 2. Detected counter MSB/output nets feeding this cone
    for s in cone.support_nets:
        if s in cnt_msbs:
            add(s, f"counter_bit({s})")

    # 3. Internal high-fanout 1-bit predicate nets driven by narrow support (4..10 bits, e.g. opcode decoder)
    fan_in_cone: dict[str, int] = defaultdict(int)
    for gname in cone.core_comb_gates:
        for inp in graph.gates[gname].inputs:
            if inp not in CONST_NETS:
                fan_in_cone[inp] += 1
    checked_sub = 0
    for net, cnt in sorted(fan_in_cone.items(), key=lambda kv: -kv[1]):
        if len(cands) >= 12 or cnt < 2:
            break
        if net in seen or net in excl:
            continue
        drv = graph.driver.get(net)
        if drv is None or drv not in cone_set:
            continue
        if checked_sub >= 14:
            continue
        checked_sub += 1
        sub = graph.extract_cone([net], include_dffs=False)
        if 4 <= len(sub.support_nets) <= 10 and 4 <= len(sub.core_comb_gates) <= 50:
            add(net, f"narrow_predicate({len(sub.support_nets)}b_sup,{len(sub.core_comb_gates)}g)")
    return cands


def _probe_triggered_payload(
    graph: GateGraph,
    target_bits: list[str],
    cone,
    same_w_buses: list[tuple[str, list[str]]],
    trig_candidates: list[tuple[str, str]],
    src: dict[str, np.ndarray],
    sub_order: list[str],
    *,
    strict_host_mode: bool = False,
) -> dict[str, Any] | None:
    """Cut the combinational cone at each candidate 1-bit trigger `trig` and compare `y(trig=0)` vs `y(trig=1)`.

    In `strict_host_mode`, requires either a clean pass-through bus (`y_norm == data_bus`),
    a genuine wide constant comparator (`wide_comparator`), or a detected counter bit (`counter_bit`),
    avoiding false alarms from ordinary host FSM mux controls and resets.
    """
    w = len(target_bits)
    if w == 0 or w > 64:
        return None
    n_words = next(iter(src.values())).shape[0]
    n_samp = n_words * 64
    mask = (1 << w) - 1 if w < 64 else 0xFFFFFFFFFFFFFFFF
    m_u64 = np.uint64(mask)
    zero_w = np.zeros(n_words, dtype=np.uint64)
    ones_w = np.full(n_words, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64)
    hex_w = (w + 3) // 4

    bus_words = [(bn, _bits_to_words(src, bb, n_samp).astype(np.uint64)) for bn, bb in same_w_buses]

    for tnet, tkind in trig_candidates:
        is_strong_trig = tkind.startswith(("wide_comparator", "counter_bit"))
        v0 = graph.eval_comb(src, gate_subset=sub_order, overrides={tnet: zero_w})
        v1 = graph.eval_comb(src, gate_subset=sub_order, overrides={tnet: ones_w})
        y0 = _bits_to_words(v0, target_bits, n_samp).astype(np.uint64)
        y1 = _bits_to_words(v1, target_bits, n_samp).astype(np.uint64)
        if np.array_equal(y0, y1):
            continue

        pol_order: list[tuple[int, np.ndarray, np.ndarray, str | None]] = []
        for active_pol, y_norm, y_trig in ((1, y0, y1), (0, y1, y0)):
            matched_bus = None
            for bn, xw in bus_words:
                if np.array_equal(y_norm, xw):
                    matched_bus = bn
                    break
            pol_order.append((active_pol, y_norm, y_trig, matched_bus))
        pol_order.sort(key=lambda t: (t[3] is None,))

        for active_pol, y_norm, y_trig, matched_bus in pol_order:
            if strict_host_mode and matched_bus is None and not is_strong_trig:
                continue
            base_lbl = matched_bus or "normal_value"
            # 1. Constant modular addition `y_trig == y_norm + K` (e.g. pc+2, data+2)
            add_diff = (y_trig - y_norm) & m_u64
            if np.all(add_diff == add_diff[0]) and int(add_diff[0]) != 0:
                k_val = int(add_diff[0])
                if matched_bus is not None or is_strong_trig:
                    return {
                        "trigger_net": tnet,
                        "trigger_source": tkind,
                        "trigger_active": active_pol,
                        "data_bus": matched_bus,
                        "effect": f"{base_lbl} + {k_val}",
                        "effect_kind": "add_const",
                        "const": k_val,
                    }
            # 2. Constant XOR `y_trig == y_norm ^ MASK` (e.g. 4-bit complement)
            xor_diff = y_trig ^ y_norm
            if np.all(xor_diff == xor_diff[0]) and int(xor_diff[0]) != 0:
                if matched_bus is not None or is_strong_trig:
                    return {
                        "trigger_net": tnet,
                        "trigger_source": tkind,
                        "trigger_active": active_pol,
                        "data_bus": matched_bus,
                        "effect": f"{base_lbl} ^ {w}'h{int(xor_diff[0]):0{hex_w}X}",
                        "effect_kind": "xor_const",
                        "mask_hex": f"{w}'h{int(xor_diff[0]):0{hex_w}X}",
                    }
            # 3. Partial forced bit override (e.g. {x[31:2], 2'b11}) or strong-trigger non-zero constant override
            forced_one = np.bitwise_and.reduce(y_trig)
            forced_zero = np.bitwise_and.reduce(~y_trig) & m_u64
            forced_mask = int(forced_one | forced_zero)
            if forced_mask != 0:
                keep_mask = np.uint64(mask ^ forced_mask)
                if np.array_equal(y_trig & keep_mask, y_norm & keep_mask):
                    is_partial = (forced_mask != mask)
                    if (is_partial and (matched_bus is not None or is_strong_trig)) or (is_strong_trig and int(forced_one) != 0):
                        return {
                            "trigger_net": tnet,
                            "trigger_source": tkind,
                            "trigger_active": active_pol,
                            "data_bus": matched_bus,
                            "effect": f"force_bits(mask={w}'h{forced_mask:0{hex_w}X}, val={w}'h{int(forced_one):0{hex_w}X})",
                            "effect_kind": "force_bits",
                            "forced_mask_hex": f"{w}'h{forced_mask:0{hex_w}X}",
                            "forced_val_hex": f"{w}'h{int(forced_one):0{hex_w}X}",
                        }
            # 4. Conditional override on a subset of samples (ONLY for strong triggers like counter MSB / wide comparator!)
            if is_strong_trig:
                diff_idx = np.flatnonzero(y_trig != y_norm)
                if 0 < len(diff_idx) < n_samp:
                    sub_trig = y_trig[diff_idx]
                    if np.all(sub_trig == sub_trig[0]) and int(sub_trig[0]) != 0:
                        return {
                            "trigger_net": tnet,
                            "trigger_source": tkind,
                            "trigger_active": active_pol,
                            "data_bus": matched_bus,
                            "effect": f"conditional_override_to_{w}'h{int(sub_trig[0]):0{hex_w}X} ({len(diff_idx)}/{n_samp} samples)",
                            "effect_kind": "conditional_const_override",
                            "override_hex": f"{w}'h{int(sub_trig[0]):0{hex_w}X}",
                        }
    return None


def _probe_arithmetic_relations(
    graph: GateGraph,
    target_bits: list[str],
    cone,
    *,
    max_modes: int = 8,
) -> dict[str, Any] | None:
    """Fast vectorized word-level algebraic prober for combinational arithmetic / MUX datapath cones."""
    w_out = len(target_bits)
    if w_out < 3 or w_out > 64 or len(cone.core_comb_gates) < 12:
        return None

    # Group cone support into word buses vs narrow control candidates (1..3 bits)
    by_base: dict[str, list[int]] = defaultdict(list)
    scalars: list[str] = []
    for s in cone.support_nets:
        base, idx = _split_base_index(s)
        if idx is None:
            scalars.append(s)
        else:
            by_base[base].append(idx)

    word_buses: list[tuple[str, list[str]]] = []
    narrow_ctrls: list[tuple[str, list[str]]] = []
    for base in sorted(by_base.keys()):
        idxs = sorted(by_base[base])
        bits = [f"{base}[{i}]" for i in idxs]
        if 1 <= len(bits) <= 3:
            narrow_ctrls.append((base, bits))
        else:
            word_buses.append((base, bits))

    rng = np.random.default_rng(777)
    n_words = 2  # 128 samples
    n_samp = n_words * 64
    sub_order = graph.sub_topo(set(cone.core_comb_gates) | set(cone.alias_buf_gates))
    mask = (1 << w_out) - 1 if w_out < 64 else 0xFFFFFFFFFFFFFFFF

    def match_expr(src_map: dict[str, np.ndarray], ovr: dict[str, np.ndarray] | None = None) -> str | None:
        v = graph.eval_comb(src_map, gate_subset=sub_order, overrides=ovr)
        y = _bits_to_words(v, target_bits, n_samp).astype(np.uint64)
        # Candidate operands: declared word buses + small concatenated operands if few bits
        ops: list[tuple[str, np.ndarray]] = []
        for bn, bbits in word_buses:
            if len(bbits) <= 32:
                ops.append((bn, _bits_to_words(src_map, bbits, n_samp).astype(np.uint64)))
        # Also include narrow buses as operands when word_buses is empty/tiny (e.g., constant-pruned 4-bit cones!)
        if len(word_buses) <= 1 and len(cone.support_nets) <= 12:
            for bn, bbits in narrow_ctrls:
                ops.append((bn, _bits_to_words(src_map, bbits, n_samp).astype(np.uint64)))
            for sc in scalars:
                ops.append((sc, _bits_to_words(src_map, [sc], n_samp).astype(np.uint64)))
            # Try 2-bus concatenations `{a, b}` of narrow buses/scalars
            if len(narrow_ctrls) >= 2:
                for i in range(len(narrow_ctrls)):
                    for j in range(len(narrow_ctrls)):
                        if i == j:
                            continue
                        n1, b1 = narrow_ctrls[i]
                        n2, b2 = narrow_ctrls[j]
                        if len(b1) + len(b2) <= 8:
                            ops.append((f"{{{n1},{n2}}}", _bits_to_words(src_map, b2 + b1, n_samp).astype(np.uint64)))
            if len(scalars) == 2:
                ops.append((f"{{{scalars[0]},{scalars[1]}}}", _bits_to_words(src_map, [scalars[1], scalars[0]], n_samp).astype(np.uint64)))
                ops.append((f"{{{scalars[1]},{scalars[0]}}}", _bits_to_words(src_map, [scalars[0], scalars[1]], n_samp).astype(np.uint64)))

        m_u64 = np.uint64(mask)
        n_op = len(ops)
        # 1. Single operand / constant
        if np.all(y == y[0]):
            return f"const({int(y[0])})"
        for na, a in ops:
            if np.array_equal(y, a & m_u64):
                return na
        # 2. Pairwise add / sub / mul / xor
        for i in range(n_op):
            na, a = ops[i]
            for j in range(i + 1, n_op):
                nb, b = ops[j]
                if np.array_equal(y, (a + b) & m_u64):
                    return f"{na} + {nb}"
                if np.array_equal(y, (a * b) & m_u64):
                    return f"{na} * {nb}"
                if np.array_equal(y, (a ^ b) & m_u64):
                    return f"{na} ^ {nb}"
        # 3. Factored 3-operand product `a * (b + c)` (catches Trojan8 t1/t2 & pruned forms!)
        if n_op <= 14:
            for i in range(n_op):
                na, a = ops[i]
                for j in range(n_op):
                    if j == i:
                        continue
                    nb, b = ops[j]
                    for k in range(j + 1, n_op):
                        if k == i:
                            continue
                        nc, c = ops[k]
                        if np.array_equal(y, (a * ((b + c) & m_u64)) & m_u64):
                            return f"{na} * ({nb} + {nc})"
        # 4. 4-operand `(a+b)*(c+d)` and `a*b + c*d` (catches Trojan8 t3/t4, Trojan9 m1/m2, 2-tap FIR)
        if 4 <= n_op <= 10:
            for i in range(n_op):
                for j in range(i + 1, n_op):
                    s_ij = (ops[i][1] + ops[j][1]) & m_u64
                    p_ij = (ops[i][1] * ops[j][1]) & m_u64
                    for k in range(n_op):
                        if k in (i, j):
                            continue
                        for l in range(k + 1, n_op):
                            if l in (i, j):
                                continue
                            if i < k:
                                if np.array_equal(y, (s_ij * ((ops[k][1] + ops[l][1]) & m_u64)) & m_u64):
                                    return f"({ops[i][0]} + {ops[j][0]}) * ({ops[k][0]} + {ops[l][0]})"
                                if np.array_equal(y, (p_ij + (ops[k][1] * ops[l][1])) & m_u64):
                                    return f"({ops[i][0]} * {ops[j][0]}) + ({ops[k][0]} * {ops[l][0]})"
        # 5. 3-tap MAC `a*b + c*d + e*f` (6 operands, e.g. 3-tap FIR/Conv)
        if len(word_buses) == 6 and all(len(bb) <= 32 for _, bb in word_buses):
            wops = [(bn, _bits_to_words(src_map, bb, n_samp).astype(np.uint64)) for bn, bb in word_buses]
            # 15 pairings of 6 operands into 3 pairs
            pairs = []
            for p1 in range(1, 6):
                rem1 = [x for x in range(1, 6) if x != p1]
                for idx2 in range(1, 4):
                    p2 = rem1[idx2]
                    rem2 = [x for x in rem1[1:] if x != p2]
                    pairs.append(((0, p1), (rem1[0], p2), (rem2[0], rem2[1])))
            for (a, b), (c, d), (e, f) in pairs:
                mac = (wops[a][1] * wops[b][1] + wops[c][1] * wops[d][1] + wops[e][1] * wops[f][1]) & m_u64
                if np.array_equal(y, mac):
                    return f"{wops[a][0]}*{wops[b][0]} + {wops[c][0]}*{wops[d][0]} + {wops[e][0]}*{wops[f][0]}"
        return None

    src_map = _rand_source_vals(graph, cone.support_nets, n_words, rng)
    direct = match_expr(src_map)
    if direct is not None:
        return {"kind": "direct_formula", "formula": direct}

    # Check mode-switched datapaths on narrow 1..3-bit control bus
    for cname, cbits in narrow_ctrls:
        n_modes = 1 << len(cbits)
        if n_modes < 2 or n_modes > max_modes:
            continue
        mode_formulas: dict[str, str] = {}
        mode_hashes: set[bytes] = set()
        for mv in range(n_modes):
            ovr = {
                cbits[bi]: np.full(
                    n_words,
                    np.uint64(0xFFFFFFFFFFFFFFFF if ((mv >> bi) & 1) else 0),
                    dtype=np.uint64,
                )
                for bi in range(len(cbits))
            }
            v = graph.eval_comb(src_map, gate_subset=sub_order, overrides=ovr)
            y = _bits_to_words(v, target_bits, n_samp).astype(np.uint64)
            mode_hashes.add(y.tobytes())
            fm = match_expr(src_map, ovr=ovr)
            if fm is not None:
                mode_formulas[str(mv)] = fm
        if len(mode_formulas) >= 2 and len(mode_hashes) >= 2:
            return {
                "kind": "mode_switched_datapath",
                "select_bus": f"{cname}[{len(cbits)-1}:0]" if len(cbits) > 1 else cname,
                "n_modes": n_modes,
                "distinct_mode_outputs": len(mode_hashes),
                "matched_modes": mode_formulas,
            }
    return None


def _simulate_activity(graph: GateGraph, *, n_cycles: int = 128, n_words: int = 2) -> dict[str, Any]:
    """Fast vectorized multi-cycle simulation (128 cycles x 128 traces = 16,384 cycles) for rare-toggle analysis."""
    rng = np.random.default_rng(2025)
    zero = np.zeros(n_words, dtype=np.uint64)
    ones = np.full(n_words, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64)

    # Identify likely async reset PI (most common RN/SN source)
    rst_counts: dict[str, int] = defaultdict(int)
    for d in graph.dff_names:
        g = graph.gates[d]
        for ctrl in (g.rn, g.sn):
            if ctrl not in ("", "1'b1", "1'b0"):
                c = graph.extract_cone([ctrl], include_dffs=False)
                for s in c.support_nets:
                    if s in graph.pi_bit_set and s not in graph.clock_set:
                        rst_counts[s] += 1

    rst_pi = max(rst_counts.items(), key=lambda kv: kv[1])[0] if rst_counts else None
    state: dict[str, np.ndarray] = {graph.gates[d].output: zero.copy() for d in graph.dff_names}
    toggles: dict[str, int] = defaultdict(int)
    ones_cnt: dict[str, int] = defaultdict(int)
    prev_vals: dict[str, np.ndarray] | None = None

    total_bits = n_words * 64 * n_cycles
    for cyc in range(n_cycles):
        src = {
            pi: rng.integers(0, 1 << 64, size=n_words, dtype=np.uint64)
            for pi in graph.pi_bits
            if pi not in graph.clock_set
        }
        if rst_pi is not None:
            # Pulse both 0 and 1 on cycle 0..1, then keep non-asserting value (try letting random on cycle 0)
            if cyc == 0:
                src[rst_pi] = zero
            elif cyc == 1:
                src[rst_pi] = ones
        src.update(state)
        vals = graph.eval_comb(src)
        # Update DFFs
        if graph.is_sequential:
            new_state: dict[str, np.ndarray] = {}
            for d in graph.dff_names:
                g = graph.gates[d]
                dv = vals.get(g.inputs[0], zero)
                rv = vals.get(g.rn, ones) if g.rn else ones
                sv = vals.get(g.sn, ones) if g.sn else ones
                # if (!RN) 0 else if (!SN) 1 else D
                q_next = (~rv & zero) | (rv & ((~sv & ones) | (sv & dv)))
                new_state[g.output] = q_next
            state = new_state
        # Track toggle counts on POs and DFF Qs
        tracked = list(graph.dff_q_set) + list(graph.po_bit_set)
        for net in tracked:
            cur = vals.get(net, zero)
            ones_cnt[net] += sum(int(w).bit_count() for w in cur)
            if prev_vals is not None:
                diff = cur ^ prev_vals.get(net, zero)
                toggles[net] += sum(int(w).bit_count() for w in diff)
        prev_vals = {net: vals.get(net, zero) for net in tracked}

    rare_nets: list[dict[str, Any]] = []
    for net in sorted(set(graph.dff_q_set) | set(graph.po_bit_set)):
        p1 = ones_cnt[net] / max(1, total_bits)
        tr = toggles[net] / max(1, n_words * 64 * max(1, n_cycles - 1))
        if (0.0 < p1 <= 0.015) or (0.985 <= p1 < 1.0) or (tr == 0.0 and net in graph.dff_q_set):
            rare_nets.append({"net": net, "p1": round(p1, 5), "toggle_rate": round(tr, 5)})
    return {"cycles_per_trace": n_cycles, "n_traces": n_words * 64, "rare_state_or_po_count": len(rare_nets), "rare_sample": rare_nets[:12]}


def _detect_autonomous_linear_clusters(graph: GateGraph) -> list[dict[str, Any]]:
    """Detect closed multi-register autonomous shift+XOR (LFSR/PRNG) clusters with zero data PIs.

    Catches LFSRs even when synthesis merges or splits bits across multiple register bus names
    (e.g., constant-tied key merging `lfsr` and `leak` across two buses, or bit-blasted DFFs).
    """
    if not graph.register_groups:
        return []
    # Build directed dependency graph between register groups (ignoring clock & async reset)
    rg_deps: dict[str, set[str]] = {}
    rg_data_pis: dict[str, set[str]] = {}
    rg_comb_kinds: dict[str, set[str]] = {}
    rg_comb_cnt: dict[str, int] = {}
    for rg in graph.register_groups:
        d_nets = [graph.gates[d].inputs[0] for d in rg.dffs]
        cone = graph.extract_cone(d_nets, include_dffs=False)
        deps: set[str] = set()
        dpis: set[str] = set()
        for s in cone.support_nets:
            if s in graph.reg_group_by_q:
                deps.add(graph.reg_group_by_q[s].name)
            elif s in graph.pi_bit_set and s not in graph.clock_set:
                dpis.add(s)
        rg_deps[rg.name] = deps
        rg_data_pis[rg.name] = dpis
        rg_comb_kinds[rg.name] = {graph.gates[g].kind for g in cone.core_comb_gates}
        rg_comb_cnt[rg.name] = len(cone.core_comb_gates)

    # Find register groups that transitively depend on ZERO data PIs (purely autonomous!)
    clusters: list[dict[str, Any]] = []
    visited_sets: set[tuple[str, ...]] = set()
    for rg in graph.register_groups:
        if rg_data_pis[rg.name]:
            continue
        # Closure over upstream dependencies
        closure: set[str] = set()
        stack = [rg.name]
        ok = True
        while stack:
            u = stack.pop()
            if u in closure:
                continue
            if rg_data_pis[u]:
                ok = False
                break
            closure.add(u)
            for v in rg_deps[u]:
                if v not in closure:
                    stack.append(v)
        if not ok or not closure:
            continue
        sig = tuple(sorted(closure))
        if sig in visited_sets:
            continue
        visited_sets.add(sig)
        tot_dffs = sum(graph.reg_group_by_name[u].width for u in sig)
        tot_comb = sum(rg_comb_cnt[u] for u in sig)
        kinds = set().union(*(rg_comb_kinds[u] for u in sig))
        # Pure linear XOR/XNOR/not feedback with very few gates relative to DFFs -> LFSR/PRNG!
        if tot_dffs >= 8 and 1 <= tot_comb <= max(8, tot_dffs // 2) and (kinds <= {"xor", "xnor", "not", "buf"}) and (kinds & {"xor", "xnor"}):
            clusters.append({
                "groups": list(sig),
                "total_dffs": tot_dffs,
                "total_comb_gates": tot_comb,
                "gate_kinds": sorted(kinds),
                "note": "Closed autonomous shift+XOR cluster with zero data PIs (split/merged LFSR candidate)",
            })
    return clusters


def _detect_shared_large_subcones(graph: GateGraph, reg_summaries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Detect large combinational subcircuits (>= 250 gates) shared across multiple register groups."""
    large_rgs = [rs for rs in reg_summaries if rs["comb_gates"] >= 250]
    if len(large_rgs) < 2:
        return []
    # Map each large register group to its comb gate set
    gate_sets: dict[str, set[str]] = {}
    for rs in large_rgs[:24]:
        rg = graph.reg_group_by_name[rs["group"]]
        d_nets = [graph.gates[d].inputs[0] for d in rg.dffs]
        cone = graph.extract_cone(d_nets, include_dffs=False)
        gate_sets[rs["group"]] = set(cone.core_comb_gates)

    # Count how many large register groups each gate belongs to
    g_freq: dict[str, int] = defaultdict(int)
    for gset in gate_sets.values():
        for gn in gset:
            g_freq[gn] += 1
    shared_gates = {gn for gn, c in g_freq.items() if c >= 2}
    if len(shared_gates) < 250:
        return []
    # Find boundary output nets of the shared gate subgraph (nets driven by shared_gates that feed non-shared gates/DFFs)
    boundary_outs: list[str] = []
    for gn in sorted(shared_gates):
        out = graph.gates[gn].output
        ext = [sg for sg in graph.sinks.get(out, ()) if sg not in shared_gates]
        if ext:
            boundary_outs.append(out)
    users = sorted(rn for rn, gs in gate_sets.items() if len(gs & shared_gates) >= 250)
    # Collect inputs entering shared_gates
    shared_ins: set[str] = set()
    for gn in shared_gates:
        for inp in graph.gates[gn].inputs:
            if inp in CONST_NETS:
                continue
            drv = graph.driver.get(inp)
            if drv is None or drv not in shared_gates:
                shared_ins.add(inp)
    return [{
        "shared_comb_gates": len(shared_gates),
        "consumer_reg_groups": users[:10],
        "n_consumers": len(users),
        "boundary_output_count": len(boundary_outs),
        "boundary_output_buses": graph.group_nets_to_buses(boundary_outs)[:8],
        "input_buses": graph.group_nets_to_buses(shared_ins)[:10],
    }]


def build_audit_dossier(graph: GateGraph) -> dict[str, Any]:
    """Run all 0-token structural & security analyzers and build a compact high-signal dossier.

    Automatically scales from tiny netlists (50 gates) to 200k-gate real-world IPs (e.g. AES-128,
    RISC-V CPUs) by pairing exact small/medium register analysis with O(|G|) open-set analyzers.
    """
    is_large = len(graph.gates) > 12000
    wide_comps = detect_wide_comparators(graph, min_width=8) if len(graph.gates) <= 45000 else []
    comp_by_net = {c["net"]: c for c in wide_comps}

    # Always run O(|G|) open-set analyzers (covert anonymized counters, sticky traps/latches,
    # covert sequence FSMs, PO-bus structural & pipeline-stage symmetry outliers)
    open_set = run_open_set_analyzers(graph, wide_comps) if graph.is_sequential else {
        "rdg_stats": {"n_dffs": 0, "n_latches": 0, "n_sccs": 0, "max_scc_size": 0, "max_pipeline_stage": -1},
        "anonymized_counters": [],
        "isolated_latches": [],
        "sticky_trap_dffs": [],
        "covert_sequence_fsms": [],
        "po_bus_symmetry_outliers": [],
        "open_set_highlights": [],
    }

    reg_summaries: list[dict[str, Any]] = []
    auto_clusters: list[dict[str, Any]] = []
    shared_cones: list[dict[str, Any]] = []
    po_summaries: list[dict[str, Any]] = []

    if is_large:
        # Fast O(|G|) summary path for >12k-gate real-world netlists (keeps audit_netlist < 3s even on 186k-gate AES!)
        for pname, decl in graph.outputs.items():
            pbits = decl.bit_names()
            depths = [graph.net_comb_depth.get(b, 0) for b in pbits]
            dff_cnts = [graph.net_dff_mask.get(b, 0).bit_count() for b in pbits]
            po_summaries.append({
                "output": f"{pname}[{decl.msb}:{decl.lsb}]" if decl.width > 1 else pname,
                "bus_name": pname,
                "width": decl.width,
                "comb_gates": max(depths, default=0),  # max combinational depth on large designs
                "alias_bufs": 0,
                "support_buses": [f"depth={min(depths,default=0)}..{max(depths,default=0)}", f"dffs={min(dff_cnts,default=0)}..{max(dff_cnts,default=0)}"],
                "tags": ["large_design_fast_profile"],
                "details": {},
            })
        highlights: list[dict[str, Any]] = list(open_set["open_set_highlights"])
        for wc in wide_comps[:10]:
            highlights.append({
                "category": "wide_constant_comparator",
                "target": wc["net"],
                "summary": f"{wc['condition']} (active={wc['active_polarity']}, {wc['comparator_comb_gates']}g -> {wc['sinks'][:3]})",
            })
        activity: dict[str, Any] = {"skipped": "large_netlist"}
    else:
        for rg in graph.register_groups:
            reg_summaries.append(_analyze_register_group(graph, rg, comp_by_net))

        # Second pass: check if any detected counter's MSB/output triggers a payload in another register group (e.g. ALU+Trojan1!)
        counter_msbs: set[str] = set()
        for rs in reg_summaries:
            if set(rs["tags"]) & {"counter_free_running", "counter_gated", "counter_sync_clear_then_inc", "counter_sync_rst_gated"}:
                rg = graph.reg_group_by_name[rs["group"]]
                counter_msbs.add(rg.bits[-1])
                for sg_name in graph.sinks.get(rg.bits[-1], ()):
                    sg = graph.gates[sg_name]
                    if sg.kind in ("buf", "not"):
                        counter_msbs.add(sg.output)

        if counter_msbs:
            rng2 = np.random.default_rng(404)
            for rs in reg_summaries:
                if "triggered_payload_reg" in rs["tags"] or "autonomous_lfsr" in rs["tags"]:
                    continue
                rg = graph.reg_group_by_name[rs["group"]]
                if rg.width > 64 or rs["comb_gates"] < 8:
                    continue
                d_nets = [graph.gates[d].inputs[0] for d in rg.dffs]
                cone = graph.extract_cone(d_nets, include_dffs=False)
                hit_msbs = [m for m in counter_msbs if m in set(cone.support_nets) and m not in rg.bits]
                if not hit_msbs:
                    continue
                sub_order = graph.sub_topo(set(cone.core_comb_gates) | set(cone.alias_buf_gates))
                src = _rand_source_vals(graph, cone.support_nets, 4, rng2)
                t_cands = [(m, f"counter_bit({m})") for m in hit_msbs]
                pl = _probe_triggered_payload(graph, d_nets, cone, [], t_cands, src, sub_order, strict_host_mode=True)
                if pl is not None:
                    rs["tags"].append("triggered_payload_reg")
                    rs["details"]["triggered_payload"] = pl

        auto_clusters = _detect_autonomous_linear_clusters(graph)
        shared_cones = _detect_shared_large_subcones(graph, reg_summaries)

        rng = np.random.default_rng(303)
        for pname, decl in graph.outputs.items():
            pbits = decl.bit_names()
            cone = graph.extract_cone(pbits, include_dffs=False)
            n_comb = len(cone.core_comb_gates)
            n_alias = len(cone.alias_buf_gates)
            entry: dict[str, Any] = {
                "output": f"{pname}[{decl.msb}:{decl.lsb}]" if decl.width > 1 else pname,
                "bus_name": pname,
                "width": decl.width,
                "comb_gates": n_comb,
                "alias_bufs": n_alias,
                "support_buses": cone.support_buses,
                "tags": [],
                "details": {},
            }
            if n_comb == 0:
                src_regs = sorted({graph.reg_group_by_q[s].name for s in cone.support_nets if s in graph.reg_group_by_q})
                entry["tags"].append("direct_from_reg" if src_regs else "direct_const_or_pi")
                if src_regs:
                    entry["details"]["source_regs"] = src_regs
                po_summaries.append(entry)
                continue

            sup_set = set(cone.support_nets)
            same_w: list[tuple[str, list[str]]] = []
            for bname, bdecl in graph.all_buses.items():
                if bdecl.width == decl.width and bname != pname:
                    bbits = bdecl.bit_names()
                    if all(b in sup_set for b in bbits):
                        same_w.append((bname, bbits))
                elif bdecl.width > decl.width and bdecl.msb is not None and bdecl.lsb is not None:
                    all_b = bdecl.bit_names()
                    hi_slice = all_b[-decl.width :]
                    lo_slice = all_b[: decl.width]
                    if all(b in sup_set for b in hi_slice):
                        same_w.append((f"{bname}[{bdecl.msb}:{bdecl.msb - decl.width + 1}]", hi_slice))
                    if all(b in sup_set for b in lo_slice):
                        same_w.append((f"{bname}[{bdecl.lsb + decl.width - 1}:{bdecl.lsb}]", lo_slice))

            sub_order = graph.sub_topo(set(cone.core_comb_gates) | set(cone.alias_buf_gates))
            src = _rand_source_vals(graph, cone.support_nets, 4, rng)
            v = graph.eval_comb(src, gate_subset=sub_order)

            if decl.width <= 64 and same_w:
                y_w = _bits_to_words(v, pbits, 256).astype(np.uint64)
                for bname, bbits in same_w:
                    x_w = _bits_to_words(src, bbits, 256).astype(np.uint64)
                    dx = y_w ^ x_w
                    if np.all(dx == dx[0]) and int(dx[0]) != 0:
                        hex_w = (decl.width + 3) // 4
                        entry["tags"].append("unconditional_const_xor_no_trigger")
                        entry["details"]["const_xor"] = {"source": bname, "mask_hex": f"{decl.width}'h{int(dx[0]):0{hex_w}X}"}
                        break

                trig_cands = _find_trigger_candidates_in_cone(
                    graph, cone, comp_by_net, exclude_nets=set(graph.clock_set), counter_msb_nets=counter_msbs,
                )
                if trig_cands and "unconditional_const_xor_no_trigger" not in entry["tags"]:
                    payload = _probe_triggered_payload(
                        graph, pbits, cone, same_w, trig_cands, src, sub_order, strict_host_mode=True,
                    )
                    if payload is not None:
                        entry["tags"].append("triggered_payload_po")
                        entry["details"]["triggered_payload"] = payload

            if not entry["tags"] and n_comb >= 12:
                arith = _probe_arithmetic_relations(graph, pbits, cone)
                if arith is not None:
                    entry["tags"].append(arith["kind"])
                    entry["details"]["arithmetic"] = arith
            po_summaries.append(entry)

        for rs in reg_summaries:
            if not rs["tags"] and rs["comb_gates"] >= 40:
                rg = graph.reg_group_by_name[rs["group"]]
                d_nets = [graph.gates[d].inputs[0] for d in rg.dffs]
                cone = graph.extract_cone(d_nets, include_dffs=False)
                arith = _probe_arithmetic_relations(graph, d_nets, cone)
                if arith is not None:
                    rs["tags"].append(arith["kind"])
                    rs["details"]["arithmetic"] = arith

        highlights = []
        lfsr_regs = {rs["group"] for rs in reg_summaries if "autonomous_lfsr" in rs["tags"]}
        detected_named_counter_bits: set[str] = set()
        for rs in reg_summaries:
            tset = set(rs["tags"])
            if "autonomous_lfsr" in tset:
                highlights.append({"category": "autonomous_lfsr", "target": rs["group"], "summary": rs["details"]["lfsr"], "comb_gates": rs["comb_gates"], "dff_count": rs["dff_count"]})
            if "registered_xor_with_state" in tset:
                xl = rs["details"]["xor_leak"]
                if any(sr in lfsr_regs for sr in xl.get("state_registers", [])):
                    highlights.append({"category": "lfsr_xor_leakage_register", "target": rs["group"], "summary": xl, "comb_gates": rs["comb_gates"], "dff_count": rs["dff_count"]})
            if tset & {"counter_free_running", "counter_gated", "counter_sync_clear_then_inc", "counter_sync_rst_gated"}:
                highlights.append({"category": "counter_register", "target": rs["group"], "summary": rs["details"]["counter"], "comb_gates": rs["comb_gates"], "dff_count": rs["dff_count"]})
                detected_named_counter_bits.update(graph.reg_group_by_name[rs["group"]].bits)
            if "registered_wide_comparator" in tset:
                highlights.append({"category": "registered_wide_comparator", "target": rs["group"], "summary": rs["details"]["comparator"], "comb_gates": rs["comb_gates"], "dff_count": rs["dff_count"]})
            if "triggered_payload_reg" in tset:
                highlights.append({"category": "triggered_payload_reg", "target": rs["group"], "summary": rs["details"]["triggered_payload"], "comb_gates": rs["comb_gates"], "dff_count": rs["dff_count"]})
            if "unconditional_const_xor_no_trigger" in tset:
                highlights.append({"category": "benign_unconditional_const_xor_no_trigger", "target": rs["group"], "summary": rs["details"]["const_xor"], "comb_gates": rs["comb_gates"], "dff_count": rs["dff_count"]})

        for ps in po_summaries:
            tset = set(ps["tags"])
            if "triggered_payload_po" in tset:
                highlights.append({"category": "triggered_payload_po", "target": ps["output"], "summary": ps["details"]["triggered_payload"], "comb_gates": ps["comb_gates"], "alias_bufs": ps["alias_bufs"]})
            if "mode_switched_datapath" in tset:
                highlights.append({"category": "mode_switched_datapath_po", "target": ps["output"], "summary": ps["details"]["arithmetic"], "comb_gates": ps["comb_gates"], "alias_bufs": ps["alias_bufs"]})
            if "direct_formula" in tset and ps["comb_gates"] >= 15:
                highlights.append({"category": "standalone_arithmetic_po", "target": ps["output"], "summary": ps["details"]["arithmetic"], "comb_gates": ps["comb_gates"], "alias_bufs": ps["alias_bufs"]})

        for ac in auto_clusters:
            highlights.append({"category": "autonomous_lfsr_cluster", "target": "+".join(ac["groups"]), "summary": ac})
        for sc in shared_cones:
            highlights.append({"category": "shared_large_comb_subcone", "target": ",".join(sc["boundary_output_buses"][:3]), "summary": sc})

        # Append open-set findings (skipping duplicate anonymized counter if already caught as named counter_register)
        for oh in open_set["open_set_highlights"]:
            if oh["category"] == "covert_anonymized_counter":
                lsb = oh["target"].split("..")[0]
                if lsb in detected_named_counter_bits:
                    continue
            highlights.append(oh)

        for wc in wide_comps[:10]:
            highlights.append({
                "category": "wide_constant_comparator",
                "target": wc["net"],
                "summary": f"{wc['condition']} (active={wc['active_polarity']}, {wc['comparator_comb_gates']}g -> {wc['sinks'][:3]})",
            })

        activity = _simulate_activity(graph, n_cycles=96, n_words=2)

    # Build concise Markdown summary (capped compactly even on 50+ register-group or 186k-gate circuits!)
    rdg_st = open_set["rdg_stats"]
    md_lines = [
        f"# NetX Security Audit Dossier (`{graph.top_module}`)",
        f"- **Kind**: `{'sequential' if graph.is_sequential else 'combinational'}` | "
        f"**Total instances**: {len(graph.gates)} ({len(graph.comb_names)} comb, {len(graph.dff_names)} DFF, {len(graph.latch_names)} latch, {len(graph.alias_buf_set)} PO-alias `buf`)",
        f"- **Clocks**: {graph.clocks or ['none']} | **PI bits**: {len(graph.pi_bits)} ({len(graph.inputs)} ports) | **PO bits**: {len(graph.po_bits)} ({len(graph.outputs)} ports)"
        + (f" | **RDG**: {rdg_st['n_sccs']} SCCs (max={rdg_st['max_scc_size']}), max_stage={rdg_st['max_pipeline_stage']}" if graph.is_sequential else ""),
        "",
        "## Security-Relevant Structural Findings (0-Token Exact Analysis)",
    ]
    if not highlights:
        md_lines.append("- *(No autonomous LFSR, wide constant comparator, covert counter, sticky trap/latch, PO symmetry outlier, or trigger-gated payload detected.)*")
    else:
        for h in highlights[:22]:
            s_str = str(h["summary"])
            if len(s_str) > 220:
                s_str = s_str[:217] + "..."
            md_lines.append(f"- **{h['category']}** `{h['target']}`: `{s_str}`")

    if reg_summaries:
        shown_regs = reg_summaries
        omitted_regs: list[dict[str, Any]] = []
        if len(reg_summaries) > 24:
            shown_regs = [
                rs for rs in reg_summaries
                if rs["tags"] or rs["comb_gates"] >= 30 or rs["width"] >= 8
            ]
            shown_names = {rs["group"] for rs in shown_regs}
            omitted_regs = [rs for rs in reg_summaries if rs["group"] not in shown_names]
            if len(shown_regs) > 30:
                shown_regs.sort(key=lambda r: (0 if r["tags"] else 1, -r["comb_gates"], -r["width"]))
                omitted_regs.extend(shown_regs[30:])
                shown_regs = shown_regs[:30]
        md_lines += [
            "",
            f"## Register Groups ({len(reg_summaries)} total, {len(graph.dff_names)} DFFs; showing {len(shown_regs)})",
            "| Group | W | CombG | Reset | Tags / Detected Behavior | Supports |",
            "|---|---:|---:|---|---|---|",
        ]
        for rs in shown_regs:
            ar = rs["async_reset"]
            sr = rs["sync_reset"]
            rst_s = (
                f"async({ar['signal']}={ar['active']}, {ar.get('seed_hex') or ar.get('loaded_bus') or ar['kind']})"
                if ar["kind"] != "none"
                else (f"sync({sr['signal']}={sr['active']}, {sr['seed_hex']})" if sr else "none")
            )
            tag_s = ", ".join(rs["tags"]) if rs["tags"] else "general_logic"
            if rs["details"]:
                d_short = str(rs["details"])
                if len(d_short) > 100:
                    d_short = d_short[:97] + "..."
                tag_s = f"{tag_s} {d_short}"
            sup_s = ", ".join(rs["support_buses"][:5]) + ("..." if len(rs["support_buses"]) > 5 else "")
            md_lines.append(f"| `{rs['group']}` | {rs['width']} | {rs['comb_gates']} | {rst_s} | {tag_s} | {sup_s} |")
        if omitted_regs:
            md_lines.append(
                f"- *(Omitted {len(omitted_regs)} small/untagged host register groups totaling "
                f"{sum(r['dff_count'] for r in omitted_regs)} DFFs: "
                f"{', '.join(r['group'] for r in omitted_regs[:12])}{'...' if len(omitted_regs) > 12 else ''})*"
            )

    md_lines += [
        "",
        f"## Primary Output Cones ({len(po_summaries)} ports)",
        "| Output | W | CombG/Depth | AliasBuf | Tags / Behavior | Supports |",
        "|---|---:|---:|---:|---|---|",
    ]
    for ps in po_summaries[:32]:
        tag_s = ", ".join(ps["tags"]) if ps["tags"] else "general_comb"
        if ps["details"]:
            d_short = str(ps["details"])
            if len(d_short) > 100:
                d_short = d_short[:97] + "..."
            tag_s = f"{tag_s} {d_short}"
        sup_s = ", ".join(ps["support_buses"][:5]) + ("..." if len(ps["support_buses"]) > 5 else "")
        md_lines.append(f"| `{ps['output']}` | {ps['width']} | {ps['comb_gates']} | {ps['alias_bufs']} | {tag_s} | {sup_s} |")
    if len(po_summaries) > 32:
        md_lines.append(f"- *(+{len(po_summaries) - 32} additional PO ports)*")

    return {
        "top_module": graph.top_module,
        "circuit_kind": "sequential" if graph.is_sequential else "combinational",
        "stats": {
            "total_instances": len(graph.gates),
            "comb_gates": len(graph.comb_names),
            "dff_count": len(graph.dff_names),
            "latch_count": len(graph.latch_names),
            "alias_buf_count": len(graph.alias_buf_set),
            "pi_bits": len(graph.pi_bits),
            "po_bits": len(graph.po_bits),
            "register_groups": len(reg_summaries),
            "large_design_fast_mode": is_large,
        },
        "clocks": graph.clocks,
        "highlights": highlights,
        "open_set": open_set,
        "autonomous_linear_clusters": auto_clusters,
        "shared_large_subcones": shared_cones,
        "wide_comparators": wide_comps[:15],
        "register_groups": reg_summaries,
        "output_cones": po_summaries,
        "activity": activity,
        "dossier_markdown": "\n".join(md_lines),
    }
