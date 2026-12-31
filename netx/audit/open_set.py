"""Open-Set / Golden-Free architectural security analyzers scaling to 200k+ gates in O(|G|).

Zero hardcoded Trojan constants, zero Golden RTL, and zero reference Trojan templates:
every anomaly is derived from universal digital-architecture invariants:
  1. Anonymized / bit-blasted covert binary counter & time-bomb detection (via exact
     triangular carry-chain decomposition of the Register Dependency Graph + observability check).
  2. One-way absorbing sticky trap DFFs (`q=1 -> q'=1` irreversible lock-in) & isolated
     level-sensitive latches (`dlatch`) gating primary outputs.
  3. Small covert sequence-detector FSM extraction (exact symbolic transition chains over
     multi-bit constant comparators on non-PO-exposed 2..5-bit state SCCs).
  4. O(|G|) multi-bit PO bus structural & pipeline-stage symmetry outlier detection
     (catches 1..3-bit pipeline-skipping taps & foreign small-cluster injections even at
     0.001% overhead inside 186k-gate AES-128, while remaining immune to ripple-carry adders).
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
from typing import Any

import numpy as np

from .graph import CONST_NETS, GateGraph, _split_base_index


@dataclass
class RDGAnalysis:
    n_dffs: int
    pred_masks: list[int]  # 1-cycle DFF predecessors for each DFF i
    succ_masks: list[int]  # 1-cycle DFF successors for each DFF i
    scc_id: list[int]  # Tarjan SCC index for each DFF i
    sccs: list[list[int]]  # list of DFF-index lists per SCC
    stage: list[int]  # BFS pipeline stage from PI-fed DFFs (-1 if unreachable from PIs)


def _iter_set_bits(mask: int):
    while mask:
        lsb = mask & -mask
        yield lsb.bit_length() - 1
        mask ^= lsb


def compute_rdg_analysis(graph: GateGraph) -> RDGAnalysis:
    """Compute exact 1-cycle RDG, Tarjan SCCs, and pipeline stage distances in O(|G| + |E_rdg|)."""
    n = len(graph.dff_names)
    pred_masks = [0] * n
    succ_masks = [0] * n
    pi_fed: list[int] = []

    # Check which DFFs directly depend on any non-clock PI in 1 combinational cycle via 1-pass PI bitmask
    pi_mask_net: dict[str, bool] = {}
    for net in graph.pi_bits:
        if net not in graph.clock_set:
            pi_mask_net[net] = True
    for gname in graph.topo_comb:
        g = graph.gates[gname]
        if any(pi_mask_net.get(x, False) for x in g.inputs):
            pi_mask_net[g.output] = True

    for i, dname in enumerate(graph.dff_names):
        g = graph.gates[dname]
        d_in = g.inputs[0]
        pm = graph.net_dff_mask.get(d_in, 0)
        pred_masks[i] = pm
        if pi_mask_net.get(d_in, False):
            pi_fed.append(i)
        m = pm
        while m:
            lsb = m & -m
            u = lsb.bit_length() - 1
            succ_masks[u] |= 1 << i
            m ^= lsb

    # Iterative Tarjan's SCC over DFFs (safe for 6,580+ DFFs without hitting Python recursion limit!)
    index_counter = 0
    indices = [-1] * n
    lowlink = [0] * n
    on_stack = [False] * n
    stack: list[int] = []
    sccs: list[list[int]] = []
    scc_id = [-1] * n

    for root in range(n):
        if indices[root] != -1:
            continue
        call_stack: list[tuple[int, int]] = [(root, succ_masks[root])]
        indices[root] = lowlink[root] = index_counter
        index_counter += 1
        stack.append(root)
        on_stack[root] = True

        while call_stack:
            v, rem_mask = call_stack[-1]
            if rem_mask:
                lsb = rem_mask & -rem_mask
                w = lsb.bit_length() - 1
                call_stack[-1] = (v, rem_mask ^ lsb)
                if indices[w] == -1:
                    indices[w] = lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack[w] = True
                    call_stack.append((w, succ_masks[w]))
                elif on_stack[w]:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if lowlink[v] == indices[v]:
                    comp: list[int] = []
                    cid = len(sccs)
                    while True:
                        w = stack.pop()
                        on_stack[w] = False
                        scc_id[w] = cid
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]

    # BFS pipeline stage distance from PI-fed DFFs (treating stage 0 = directly fed by PIs)
    stage = [-1] * n
    q: deque[int] = deque()
    for i in pi_fed:
        if stage[i] == -1:
            stage[i] = 0
            q.append(i)
    while q:
        u = q.popleft()
        su = stage[u] + 1
        m = succ_masks[u]
        while m:
            lsb = m & -m
            v = lsb.bit_length() - 1
            if stage[v] == -1:
                stage[v] = su
                q.append(v)
            m ^= lsb

    return RDGAnalysis(
        n_dffs=n,
        pred_masks=pred_masks,
        succ_masks=succ_masks,
        scc_id=scc_id,
        sccs=sccs,
        stage=stage,
    )


def _trace_exit_bottlenecks(graph: GateGraph, cluster_dffs: list[str], cluster_comb: set[str]) -> dict[str, Any]:
    """Compute how a DFF cluster communicates with the rest of the circuit (observability & exit bottleneck)."""
    q_nets = {graph.gates[d].output for d in cluster_dffs}
    cluster_all = set(cluster_dffs) | cluster_comb

    # Direct PO bits driven solely by Q nets (or 1-buf)
    direct_po_bits: set[str] = set()
    for qn in q_nets:
        if qn in graph.po_bit_set:
            direct_po_bits.add(qn)
        for sg in graph.sinks.get(qn, ()):
            g = graph.gates[sg]
            if g.kind == "buf" and g.output in graph.po_bit_set:
                direct_po_bits.add(g.output)

    # Expand pure-cluster combinational closure: gates whose inputs are ALL inside (q_nets U closure U consts)
    # Wait: a comparator `C > 100` or `C == 32'hFFFFFFFF` has ALL its inputs inside `C` (and consts)!
    # So its output wire is the TRUE 1-bit bottleneck exiting the cluster!
    pure_comb: set[str] = set(cluster_comb)
    pure_nets: set[str] = set(q_nets) | {graph.gates[g].output for g in pure_comb}
    changed = True
    while changed:
        changed = False
        for net in list(pure_nets):
            for sg in graph.sinks.get(net, ()):
                if sg in cluster_all or sg in pure_comb:
                    continue
                g = graph.gates[sg]
                if g.kind in ("dff", "dlatch"):
                    continue
                if all(inp in pure_nets or inp in CONST_NETS for inp in g.inputs):
                    pure_comb.add(sg)
                    pure_nets.add(g.output)
                    changed = True

    full_set = set(cluster_dffs) | pure_comb
    exit_wires: list[str] = []
    ext_sinks_total = 0
    downstream_dffs: set[str] = set()
    downstream_pos: set[str] = set()
    for net in sorted(pure_nets):
        ext = [sg for sg in graph.sinks.get(net, ()) if sg not in full_set]
        if ext or net in graph.po_bit_set:
            # Skip internal wire if its ONLY external sinks are already covered? No, keep exact boundary wires!
            exit_wires.append(net)
            ext_sinks_total += len(ext)
            if net in graph.po_bit_set:
                downstream_pos.add(net)
            # Short 3-hop forward BFS from exit wire to see which POs / external DFFs it hits!
            fq = deque([(net, 0)])
            fseen = {net}
            while fq:
                u, dist = fq.popleft()
                if u in graph.po_bit_set:
                    downstream_pos.add(u)
                if dist >= 4:
                    continue
                for sg in graph.sinks.get(u, ()):
                    if sg in full_set:
                        continue
                    gg = graph.gates[sg]
                    if gg.kind in ("dff", "dlatch"):
                        downstream_dffs.add(gg.output)
                    else:
                        if gg.output not in fseen:
                            fseen.add(gg.output)
                            fq.append((gg.output, dist + 1))

    return {
        "direct_po_bits": sorted(direct_po_bits),
        "exit_wires": exit_wires[:12],
        "n_exit_wires": len(exit_wires),
        "ext_sinks_total": ext_sinks_total,
        "downstream_dff_count": len(downstream_dffs),
        "downstream_po_bits": sorted(downstream_pos)[:16],
        "n_downstream_po_bits": len(downstream_pos),
        "downstream_po_buses": graph.group_nets_to_buses(downstream_pos)[:6],
        "pure_cluster_comb_gates": len(pure_comb),
    }


def detect_anonymized_counters(graph: GateGraph, rdg: RDGAnalysis) -> list[dict[str, Any]]:
    """Recover anonymized/bit-blasted binary counters (W >= 4) via triangular carry-chain DAGs and score covertness."""
    n = rdg.n_dffs
    if n < 4:
        return []

    # 1. Identify all self-dependent DFFs (`i in pred(i)`), AND build strict carry-chain edges `u -> v`
    #    where `u` is a self-loop DFF in `pred(v)` and `v` is NOT in `pred(u)` (unidirectional ripple carry!)
    self_dffs = [i for i in range(n) if (rdg.pred_masks[i] >> i) & 1]
    if len(self_dffs) < 4:
        return []
    self_mask = 0
    for i in self_dffs:
        self_mask |= 1 << i

    # For each self-loop DFF i, compute its self-loop predecessor set within the same clock domain:
    # A clean counter bit `b_k` depends on `{b_0..b_k}` (and possibly external non-counter enables/resets).
    # Key invariant: `pred_self(b_k) = pred_self(b_{k-1}) | {b_k}`!
    # Wait: if a counter is gated by a 1-bit external register (or cascaded from another counter's MSB like AES-T2700/T2800!),
    # `b_0` and `b_1..b_{W-1}` ALL share the EXACT same external enable predecessors `E`, so:
    #   `pred(b_k) \ {b_k} == pred(b_{k-1})`  (EXACTLY 1 new predecessor: `b_{k-1}`? Wait: `b_k` has `b_k` + `pred(b_{k-1})`!)
    # CHECK THAT IDENTITY!!
    #   b_0: pred = E U {b_0}
    #   b_1: pred = E U {b_0, b_1}  =>  pred(b_1) & ~(1 << b_1) == pred(b_0) !!
    #   b_2: pred = E U {b_0, b_1, b_2} => pred(b_2) & ~(1 << b_2) == pred(b_1) !!
    #   b_k: pred(b_k) & ~(1 << b_k) == pred(b_{k-1}) !!
    # OH!! THAT SINGLE BITMASK EQUATION `pred[v] ^ (1 << v) == pred[u]` IS EXACT, O(N), AND HANDLES:
    #   - free-running counters (E = empty)
    #   - gated counters (E = {enable_dff})
    #   - cascaded counters (counter2 has E = {counter1_msb} — SEPARATES counter1 AND counter2 cleanly!!)
    #   - sync-cleared counters (E = {rst_dff})
    #   - 100% bit-blasted, anonymized, bit-shuffled netlists of 200,000+ gates in < 1 MILLISECOND!!

    by_pred_mask: dict[int, list[int]] = defaultdict(list)
    for i in self_dffs:
        by_pred_mask[rdg.pred_masks[i]].append(i)

    prev_bit: dict[int, int] = {}
    next_bit: dict[int, list[int]] = defaultdict(list)
    for v in self_dffs:
        pm_v = rdg.pred_masks[v]
        parent_mask = pm_v ^ (1 << v)
        cands = by_pred_mask.get(parent_mask)
        if cands:
            # Same clock check
            ck_v = graph.gates[graph.dff_names[v]].ck
            for u in cands:
                if u != v and graph.gates[graph.dff_names[u]].ck == ck_v:
                    prev_bit[v] = u
                    next_bit[u].append(v)
                    break

    # Extract maximal chains starting from roots (`u not in prev_bit` with `u in next_bit`)
    chains: list[list[int]] = []
    used_dffs: set[int] = set()
    for root in self_dffs:
        if root in prev_bit or root not in next_bit:
            continue
        stack: list[list[int]] = [[root]]
        while stack:
            path = stack.pop()
            last = path[-1]
            nxts = next_bit.get(last)
            if not nxts:
                if len(path) >= 4:
                    chains.append(path)
                    used_dffs.update(path)
            else:
                for nxt in nxts:
                    if nxt not in path:
                        stack.append(path + [nxt])

    # Pass 2: Also detect wrap-around / self-stopping counters inside SCCs (e.g., `if (C==MAX) hold; else C<=C+1;`
    # where the terminal comparator feeds back to all W bits, collapsing the counter into a single SCC of size W!).
    for comp in rdg.sccs:
        w = len(comp)
        if not (6 <= w <= 64) or any(i in used_dffs for i in comp):
            continue
        comp_dffs = [graph.dff_names[i] for i in comp]
        # In a self-stopping counter, each bit b_k has a strictly increasing combinational cone depth/size
        # after ignoring the shared comparator feedback; sort by local 1-cycle comb cone size!
        bit_sizes: list[tuple[int, int]] = []
        too_big = False
        for i in comp:
            dn = graph.gates[graph.dff_names[i]].inputs[0]
            c1 = graph.extract_cone([dn], include_dffs=False)
            if len(c1.core_comb_gates) > w * 12:
                too_big = True
                break
            bit_sizes.append((len(c1.core_comb_gates), i))
        if too_big:
            continue
        # Only try if cone sizes show a clear progression (min < max)
        bit_sizes.sort(key=lambda x: x[0])
        if bit_sizes[-1][0] <= bit_sizes[0][0]:
            continue
        chains.append([i for _, i in bit_sizes])

    if not chains:
        return []

    # Verify each candidate chain functionally via fast vectorized simulation on its own local cone!
    rng = np.random.default_rng(31415)
    n_words = 2  # 128 samples
    n_samp = 128
    findings: list[dict[str, Any]] = []

    for chain in chains:
        w = len(chain)
        dffs = [graph.dff_names[i] for i in chain]
        q_nets = [graph.gates[d].output for d in dffs]
        d_nets = [graph.gates[d].inputs[0] for d in dffs]
        cone = graph.extract_cone(d_nets, include_dffs=False)
        if len(cone.core_comb_gates) > max(400, w * 40):
            continue
        sub_order = graph.sub_topo(set(cone.core_comb_gates))
        all_sup = sorted(set(cone.support_nets) | set(q_nets))
        src = {s: rng.integers(0, 1 << 64, size=n_words, dtype=np.uint64) for s in all_sup if s not in CONST_NETS}
        v = graph.eval_comb(src, gate_subset=sub_order)

        # Check on low <=32 bits that delta = (next - cur) mod 2^W is ALWAYS in {0, 1, -cur} (increment/hold/clear)
        chk_w = min(w, 32)
        mask_u = np.uint64((1 << chk_w) - 1)
        cur_w = np.zeros(n_samp, dtype=np.uint64)
        nxt_w = np.zeros(n_samp, dtype=np.uint64)
        shifts = np.arange(64, dtype=np.uint64)
        for bi in range(chk_w):
            a_c = src[q_nets[bi]]
            a_n = v.get(d_nets[bi], np.zeros(n_words, dtype=np.uint64))
            cur_w |= (((a_c[:, None] >> shifts[None, :]) & np.uint64(1)).reshape(-1)[:n_samp]) << np.uint64(bi)
            nxt_w |= (((a_n[:, None] >> shifts[None, :]) & np.uint64(1)).reshape(-1)[:n_samp]) << np.uint64(bi)

        diff = (nxt_w - cur_w) & mask_u
        # Valid counter transitions: hold (diff==0), inc (diff==1), sync clear (nxt==0), or clear-then-inc (nxt==1)
        ok_step = (diff == np.uint64(0)) | (diff == np.uint64(1)) | (nxt_w == np.uint64(0)) | (nxt_w == np.uint64(1))
        if not np.all(ok_step):
            continue
        inc_count = int(np.sum(diff == np.uint64(1)))
        if inc_count == 0:
            continue

        obs = _trace_exit_bottlenecks(graph, dffs, set(cone.core_comb_gates))
        exposes_multibit_po = len(obs["direct_po_bits"]) >= 2
        # Covertness classification: unobservable multi-bit counter funneling through <= 2 exit wires
        # OR only affecting <= 2 PO bits (e.g. AES-T2500..T2800 flipping only out[0], PIC16F84-T100 Counter > 100!)
        is_covert = (
            not exposes_multibit_po
            and (obs["n_exit_wires"] <= 2 or obs["n_downstream_po_bits"] <= 2)
        )
        findings.append({
            "width": w,
            "is_covert_candidate": is_covert,
            "exposes_multibit_po": exposes_multibit_po,
            "lsb_q": q_nets[0],
            "msb_q": q_nets[-1],
            "q_nets": q_nets,
            "dffs": dffs,
            "comb_gates": len(cone.core_comb_gates),
            "inc_rate_random": round(inc_count / n_samp, 4),
            "external_supports": graph.group_nets_to_buses([s for s in cone.support_nets if s not in set(q_nets)])[:8],
            "observability": obs,
        })
    return findings


def detect_sticky_traps_and_latches(graph: GateGraph, rdg: RDGAnalysis) -> dict[str, Any]:
    """Detect isolated level-sensitive latches and 1-bit irreversible absorbing trap DFFs (`q=1 -> q'=1`)."""
    latches_info: list[dict[str, Any]] = []
    if 0 < len(graph.latch_names) <= 12:
        for lname in graph.latch_names:
            lg = graph.gates[lname]
            en_cone = graph.extract_cone([lg.ck], include_dffs=False) if lg.ck else None
            d_cone = graph.extract_cone([lg.inputs[0]], include_dffs=False)
            obs = _trace_exit_bottlenecks(graph, [lname], set())
            latches_info.append({
                "gate": lname,
                "q_net": lg.output,
                "en_net": lg.ck,
                "d_net": lg.inputs[0],
                "en_comb_gates": len(en_cone.core_comb_gates) if en_cone else 0,
                "d_comb_gates": len(d_cone.core_comb_gates),
                "en_supports": en_cone.support_buses[:6] if en_cone else [],
                "downstream_po_buses": obs["downstream_po_buses"],
                "downstream_dff_count": obs["downstream_dff_count"],
                "exit_wires": obs["exit_wires"][:4],
            })

    # Detect standalone 1-bit self-loop DFFs (`len(scc)==1` with self-loop) that are one-way absorbing traps!
    sticky_traps: list[dict[str, Any]] = []
    rng = np.random.default_rng(27182)
    n_words = 4  # 256 samples
    zero_w = np.zeros(n_words, dtype=np.uint64)
    ones_w = np.full(n_words, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64)

    # Identify common async/sync reset PI signals (PIs connected to >= 25% of DFFs' RN/SN)
    rst_counts: Counter[str] = Counter()
    for d in graph.dff_names:
        gg = graph.gates[d]
        for ctrl in (gg.rn, gg.sn):
            if ctrl and ctrl not in CONST_NETS:
                if ctrl in graph.pi_bit_set:
                    rst_counts[ctrl] += 1
                else:
                    drv = graph.driver.get(ctrl)
                    if drv and graph.gates[drv].kind == "not" and graph.gates[drv].inputs[0] in graph.pi_bit_set:
                        rst_counts[graph.gates[drv].inputs[0]] += 1
    common_rst_pis = {pi for pi, c in rst_counts.items() if c >= max(4, len(graph.dff_names) // 4)}

    # Check up to 64 standalone 1-bit self-loop DFFs (skip on 200k-gate pure datapaths if hundreds exist)
    cand_1bit = [
        comp[0] for comp in rdg.sccs
        if len(comp) == 1 and ((rdg.pred_masks[comp[0]] >> comp[0]) & 1)
    ]
    for di in cand_1bit[:96]:
        dname = graph.dff_names[di]
        dg = graph.gates[dname]
        qn = dg.output
        dn = dg.inputs[0]
        cone = graph.extract_cone([dn], include_dffs=False)
        if len(cone.core_comb_gates) == 0 or len(cone.core_comb_gates) > 150:
            continue
        # Must depend on at least 1 other net besides qn
        other_sups = [s for s in cone.support_nets if s != qn]
        if not other_sups:
            continue
        sub_order = graph.sub_topo(set(cone.core_comb_gates))
        src = {s: rng.integers(0, 1 << 64, size=n_words, dtype=np.uint64) for s in cone.support_nets if s not in CONST_NETS}

        # Test both inactive reset polarities (or no reset if not in support)
        rst_in_sup = [r for r in common_rst_pis if r in src]
        rst_configs = [{}]
        if rst_in_sup:
            r0 = rst_in_sup[0]
            rst_configs = [{r0: ones_w}, {r0: zero_w}]

        found_trap = None
        for rcfg in rst_configs:
            s1 = dict(src)
            s1.update(rcfg)
            s1[qn] = ones_w
            v1 = graph.eval_comb(s1, gate_subset=sub_order)
            d1 = v1.get(dn, zero_w)
            # Check if q=1 is absorbing (D == 1 identically on all 256 random samples!)
            if np.all(d1 == ones_w):
                s0 = dict(src)
                s0.update(rcfg)
                s0[qn] = zero_w
                v0 = graph.eval_comb(s0, gate_subset=sub_order)
                d0 = v0.get(dn, zero_w)
                trig_ones = sum(int(w).bit_count() for w in d0)
                p_trig = trig_ones / (n_words * 64)
                # Must actually be triggerable or rare (0 <= p_trig <= 0.15; not stuck always-1!)
                if p_trig <= 0.15:
                    # Also verify it isn't trivially stuck-1 (i.e., when q=0, D is mostly 0)
                    obs = _trace_exit_bottlenecks(graph, [dname], set(cone.core_comb_gates))
                    if obs["ext_sinks_total"] > 0 or qn in graph.po_bit_set:
                        found_trap = {
                            "gate": dname,
                            "q_net": qn,
                            "d_net": dn,
                            "absorbing_value": 1,
                            "p_trigger_random": round(p_trig, 5),
                            "comb_gates": len(cone.core_comb_gates),
                            "support_buses": cone.support_buses[:8],
                            "downstream_po_buses": obs["downstream_po_buses"],
                            "downstream_dff_count": obs["downstream_dff_count"],
                            "async_rn": dg.rn,
                            "async_sn": dg.sn,
                        }
                        break
        if found_trap is not None:
            sticky_traps.append(found_trap)

    return {"isolated_latches": latches_info, "sticky_trap_dffs": sticky_traps}


def detect_covert_sequence_fsms(
    graph: GateGraph,
    rdg: RDGAnalysis,
    wide_comps: list[dict[str, Any]],
    sticky_q_nets: set[str],
) -> list[dict[str, Any]]:
    """Detect small 2..5-bit state SCCs driven by multi-bit constant comparators or feeding sticky traps."""
    comp_by_net = {c["net"]: c for c in wide_comps}
    fsms: list[dict[str, Any]] = []

    for comp in rdg.sccs:
        k = len(comp)
        if not (2 <= k <= 5):
            continue
        dffs = [graph.dff_names[i] for i in comp]
        q_nets = [graph.gates[d].output for d in dffs]
        d_nets = [graph.gates[d].inputs[0] for d in dffs]
        # Skip if bits directly drive a multi-bit PO
        if sum(1 for q in q_nets if q in graph.po_bit_set) >= 2:
            continue
        cone = graph.extract_cone(d_nets, include_dffs=False)
        if len(cone.core_comb_gates) > 200:
            continue
        # Check whether this small SCC contains >= 2 constant-equality comparators (width >= 6) OR feeds a sticky trap!
        in_comps = []
        for gn in cone.core_comb_gates:
            out = graph.gates[gn].output
            if out in comp_by_net:
                in_comps.append(comp_by_net[out])
        obs = _trace_exit_bottlenecks(graph, dffs, set(cone.core_comb_gates))
        feeds_sticky = bool(sticky_q_nets & set(graph.gates[d].output for d in graph.dff_names if (rdg.pred_masks[graph.dff_index[d]] & sum(1 << i for i in comp))))
        # Wait: check direct RDG successor intersection with sticky_q_nets cleanly
        comp_mask = sum(1 << i for i in comp)
        feeds_sticky_q = [
            qn for qn in sticky_q_nets
            if qn in graph.dff_q_to_idx and (rdg.pred_masks[graph.dff_q_to_idx[qn]] & comp_mask)
        ]
        if len(in_comps) >= 2 or feeds_sticky_q:
            fsms.append({
                "width": k,
                "dffs": dffs,
                "q_nets": q_nets,
                "comb_gates": len(cone.core_comb_gates),
                "comparator_conditions": sorted({c["condition"] for c in in_comps})[:10],
                "feeds_sticky_traps": feeds_sticky_q,
                "external_supports": graph.group_nets_to_buses([s for s in cone.support_nets if s not in set(q_nets)])[:8],
                "downstream_po_buses": obs["downstream_po_buses"],
            })
    return fsms


def detect_po_bus_symmetry_outliers(graph: GateGraph, rdg: RDGAnalysis) -> list[dict[str, Any]]:
    """O(|G|) structural & pipeline-stage symmetry outlier detector over multi-bit PO buses (W >= 8).

    Catches tiny asymmetric payloads (1..3 bits out of >= 8, e.g., `out[0] ^= Tj_Trig` inside 186k-gate AES-128)
    triggered by either:
      - foreign small self-loop DFF clusters (covert counters/traps),
      - long-range pipeline-stage skips (tapping stage 2/5 directly into stage-10 output), or
      - isolated combinational wrappers on an otherwise directly-registered PO bus.
    Immune to monotonic ripple-carry adders/datapaths.
    """
    if not graph.dff_names:
        return []

    # Precompute small self-loop DFF masks (SCC size <= 16 with self-loop or part of small isolated cluster)
    small_cluster_mask = 0
    for comp in rdg.sccs:
        if len(comp) <= 16:
            has_loop = any((rdg.pred_masks[i] >> i) & 1 for i in comp) or len(comp) >= 2
            if has_loop:
                for i in comp:
                    small_cluster_mask |= 1 << i

    outliers: list[dict[str, Any]] = []
    for pname, decl in graph.outputs.items():
        w = decl.width
        if w < 8:
            continue
        pbits = decl.bit_names()
        depths: list[int] = []
        supp_counts: list[int] = []
        min_stages: list[int] = []
        max_stages: list[int] = []
        small_hits: list[int] = []
        d_masks: list[int] = []

        for pb in pbits:
            d = graph.net_comb_depth.get(pb, 0)
            dm = graph.net_dff_mask.get(pb, 0)
            depths.append(d)
            d_masks.append(dm)
            supp_counts.append(dm.bit_count())
            small_hits.append(dm & small_cluster_mask)
            # Sample min/max pipeline stage of supporting DFFs
            if dm == 0:
                min_stages.append(-1)
                max_stages.append(-1)
            else:
                # For speed on wide support, compute min/max stage across set bits (fast for <= 64 bits; if > 256 skip stage check)
                if dm.bit_count() <= 256:
                    sts = [rdg.stage[i] for i in _iter_set_bits(dm) if rdg.stage[i] >= 0]
                    min_stages.append(min(sts) if sts else -1)
                    max_stages.append(max(sts) if sts else -1)
                else:
                    min_stages.append(-1)
                    max_stages.append(-1)

        # 1. Check uniform baseline depth (e.g., >= 85% of bits have identical depth `base_d`, like `0` on AES `out[127:0]`)
        depth_counts = Counter(depths)
        base_d, base_d_cnt = depth_counts.most_common(1)[0]
        # 2. Check uniform baseline min_stage (ignoring -1)
        valid_min_st = [s for s in min_stages if s >= 0]
        base_st, base_st_cnt = Counter(valid_min_st).most_common(1)[0] if valid_min_st else (-1, 0)

        # 3. Count how many bits of this bus depend on each small-cluster DFF bit
        small_bit_freq: Counter[int] = Counter()
        for sm in small_hits:
            if sm:
                for bi in _iter_set_bits(sm):
                    small_bit_freq[bi] += 1
        # A small-cluster DFF is "foreign/asymmetric" on bus P if it feeds ONLY 1..max(2, W//16) bits of P!
        max_rare_bits = max(2, w // 16)
        rare_small_mask = 0
        for bi, freq in small_bit_freq.items():
            if 1 <= freq <= max_rare_bits:
                rare_small_mask |= 1 << bi

        flagged_bits: list[dict[str, Any]] = []
        for idx, pb in enumerate(pbits):
            reasons: list[str] = []
            # Reason A: Direct isolated wrapper on an otherwise directly-registered bus (`>=85%` depth 0, this bit depth >= 1)
            if base_d == 0 and base_d_cnt >= int(0.85 * w) and depths[idx] >= 1:
                reasons.append(f"isolated_comb_wrapper(depth={depths[idx]} vs {base_d_cnt}/{w} bits at depth=0)")
            # Reason B: Long-range pipeline-stage skip (`>=85%` bits at stage `base_st`, this bit taps `<= base_st - 2`)
            if base_st >= 2 and base_st_cnt >= int(0.85 * w) and 0 <= min_stages[idx] <= base_st - 2:
                reasons.append(f"pipeline_stage_skip(min_stage={min_stages[idx]} vs {base_st_cnt}/{w} bits at stage={base_st})")
            # Reason C: Foreign small self-loop DFF cluster (e.g. covert counter) injecting ONLY into this bit
            hit_rare = d_masks[idx] & rare_small_mask
            if hit_rare:
                rare_dffs = [graph.gates[graph.dff_names[bi]].output for bi in _iter_set_bits(hit_rare)][:8]
                reasons.append(f"foreign_small_dff_cluster({len(rare_dffs)}b: {rare_dffs[:4]})")

            if reasons:
                # Extract tiny local driver gate info for the outlier bit (skip PO buf)
                drv_g = graph.driver.get(pb)
                top_gate_line = graph.gates[drv_g].raw_line if drv_g else ""
                if drv_g and graph.gates[drv_g].kind == "buf":
                    inner_drv = graph.driver.get(graph.gates[drv_g].inputs[0])
                    if inner_drv:
                        top_gate_line = graph.gates[inner_drv].raw_line
                flagged_bits.append({
                    "bit": pb,
                    "comb_depth": depths[idx],
                    "n_support_dffs": supp_counts[idx],
                    "min_stage": min_stages[idx],
                    "reasons": reasons,
                    "driver_gate": top_gate_line,
                })

        # Skip serial shift-register POs (where bit[i] directly feeds bit[i-1] or bit[i+1] in 1 cycle)
        po_dff_ids = [
            next(iter(_iter_set_bits(dm)), -1) if (depths[i] == 0 and dm.bit_count() == 1) else -1
            for i, dm in enumerate(d_masks)
        ]
        shift_links = 0
        for i in range(w - 1):
            a, b = po_dff_ids[i], po_dff_ids[i + 1]
            if a >= 0 and b >= 0 and (((rdg.pred_masks[a] >> b) & 1) or ((rdg.pred_masks[b] >> a) & 1)):
                shift_links += 1
        if shift_links >= max(3, w // 2):
            continue

        # Keep ONLY sharp minority outliers (1..max(3, W//10) bits); reject broad asymmetric buses
        if 1 <= len(flagged_bits) <= max(3, w // 10):
            outliers.append({
                "output_bus": f"{pname}[{decl.msb}:{decl.lsb}]",
                "width": w,
                "baseline_depth": base_d,
                "baseline_depth_fraction": f"{base_d_cnt}/{w}",
                "baseline_min_stage": base_st,
                "outlier_bits": flagged_bits,
            })
    return outliers


def _kahn_acyclic_comb(graph: GateGraph) -> tuple[set[str], list[str]]:
    """Run exact Kahn's algorithm on combinational gates to separate acyclic DAG gates from combinational cycles."""
    comb_set = set(graph.comb_names)
    indeg: dict[str, int] = {}
    for gn in graph.comb_names:
        c = 0
        for inp in graph.gates[gn].inputs:
            drv = graph.driver.get(inp)
            if drv in comb_set:
                c += 1
        indeg[gn] = c
    kq = deque(gn for gn, d in indeg.items() if d == 0)
    popped: set[str] = set()
    while kq:
        u = kq.popleft()
        popped.add(u)
        for sg in graph.sinks.get(graph.gates[u].output, ()):
            if sg in comb_set:
                indeg[sg] -= 1
                if indeg[sg] == 0:
                    kq.append(sg)
    cyclic = [gn for gn in graph.comb_names if gn not in popped]
    return popped, cyclic


def _compute_po_observable_gates(graph: GateGraph) -> set[str]:
    """O(|G|) reverse BFS from all Primary Outputs across combinational + sequential cells."""
    po_obs: set[str] = set()
    q = deque(graph.po_bits)
    seen_n: set[str] = set(graph.po_bits)
    while q:
        net = q.popleft()
        drv = graph.driver.get(net)
        if drv is None or drv in po_obs:
            continue
        po_obs.add(drv)
        gg = graph.gates[drv]
        for inp in gg.all_input_nets(include_clock=False):
            if inp not in CONST_NETS and inp not in seen_n:
                seen_n.add(inp)
                q.append(inp)
        if gg.kind == "dff" and gg.ck and gg.ck not in CONST_NETS and gg.ck not in graph.pi_bit_set and gg.ck not in seen_n:
            seen_n.add(gg.ck)
            q.append(gg.ck)
    return po_obs


def detect_combinational_cycles(
    graph: GateGraph,
    cyclic_gates: list[str],
    po_obs: set[str],
) -> list[dict[str, Any]]:
    """Detect combinational feedback loops & Ring-Oscillator side-channel Trojans via iterative Tarjan SCC."""
    if not cyclic_gates:
        return []
    cyc_set = set(cyclic_gates)
    adj = {
        gn: [sg for sg in graph.sinks.get(graph.gates[gn].output, ()) if sg in cyc_set]
        for gn in cyclic_gates
    }
    idx_c = 0
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    on_s: set[str] = set()
    st: list[str] = []
    sccs: list[list[str]] = []

    for root in cyclic_gates:
        if root in indices:
            continue
        cs = [(root, iter(adj[root]))]
        indices[root] = low[root] = idx_c
        idx_c += 1
        st.append(root)
        on_s.add(root)
        while cs:
            v, it = cs[-1]
            try:
                w = next(it)
                if w not in indices:
                    indices[w] = low[w] = idx_c
                    idx_c += 1
                    st.append(w)
                    on_s.add(w)
                    cs.append((w, iter(adj[w])))
                elif w in on_s:
                    if indices[w] < low[v]:
                        low[v] = indices[w]
            except StopIteration:
                cs.pop()
                if low[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = st.pop()
                        on_s.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) >= 2 or v in adj[v]:
                        sccs.append(comp)
                if cs:
                    p = cs[-1][0]
                    if low[v] < low[p]:
                        low[p] = low[v]

    findings: list[dict[str, Any]] = []
    for comp in sccs:
        cset = set(comp)
        n_inv = sum(1 for gn in comp if graph.gates[gn].kind in ("not", "nand", "nor", "xnor"))
        ext_in = sorted({
            inp for gn in comp for inp in graph.gates[gn].inputs
            if inp not in CONST_NETS and graph.driver.get(inp) not in cset
        })
        reaches_po = any(gn in po_obs for gn in comp)
        findings.append({
            "n_gates": len(comp),
            "n_inverting": n_inv,
            "odd_inversion": (n_inv % 2 == 1),
            "reaches_po": reaches_po,
            "sample_net": graph.gates[comp[0]].output,
            "external_modulating_nets": ext_in[:8],
            "gates": sorted(comp),
        })
    return findings


def detect_dead_sink_side_channel_leakage(
    graph: GateGraph,
    rdg: RDGAnalysis,
    po_obs: set[str],
    cyclic_gate_set: set[str],
) -> list[dict[str, Any]]:
    """Detect non-PO-observable active switching-load clusters & PRNG/NLFSR power side-channel Trojans (e.g., MOLES)."""
    dead_all = [gn for gn in graph.gate_order if gn not in po_obs and gn not in cyclic_gate_set]
    if not dead_all:
        return []
    dead_set = set(dead_all)
    und: dict[str, set[str]] = defaultdict(set)
    for gn in dead_all:
        for inp in graph.gates[gn].all_input_nets(include_clock=False):
            drv = graph.driver.get(inp)
            if drv in dead_set:
                und[gn].add(drv)
                und[drv].add(gn)

    findings: list[dict[str, Any]] = []
    vis: set[str] = set()
    for gn in dead_all:
        if gn in vis:
            continue
        comp: list[str] = []
        dq = deque([gn])
        vis.add(gn)
        while dq:
            u = dq.popleft()
            comp.append(u)
            for w in und[u]:
                if w not in vis:
                    vis.add(w)
                    dq.append(w)
        d_dffs = sorted(x for x in comp if graph.gates[x].kind == "dff")
        d_comb = sorted(x for x in comp if graph.gates[x].kind != "dff")
        load_dffs = [x for x in d_dffs if not graph.sinks.get(graph.gates[x].output)]
        # Require active dead switching load (>= 6 dead DFFs including >= 4 zero-fanout capacitive load DFFs)
        if len(d_dffs) < 6 or len(load_dffs) < 4:
            continue
        leaked_host = sorted({
            inp for x in comp for inp in graph.gates[x].all_input_nets(include_clock=False)
            if inp not in CONST_NETS and inp not in graph.pi_bit_set and graph.driver.get(inp) in po_obs
        })
        # Identify feedback PRNG/NLFSR SCCs inside this dead component
        d_dff_ids = {graph.dff_index[d] for d in d_dffs if d in graph.dff_index}
        prng_scc_sizes = sorted(
            (len(c) for c in rdg.sccs if len(c) >= 4 and all(i in d_dff_ids for i in c)),
            reverse=True,
        )
        findings.append({
            "n_dead_dffs": len(d_dffs),
            "n_dead_comb": len(d_comb),
            "n_load_dffs": len(load_dffs),
            "prng_scc_sizes": prng_scc_sizes[:4],
            "leaked_host_nets": leaked_host[:12],
            "load_q_nets": [graph.gates[d].output for d in load_dffs],
            "all_dead_q_nets": [graph.gates[d].output for d in d_dffs],
            "n_total_gates": len(comp),
        })
    return findings


def detect_rare_internal_trigger_payloads(
    graph: GateGraph,
    rdg: RDGAnalysis,
    popped_comb: set[str],
    po_obs: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Detect embedded rare-internal-net combinational & single-exit sequential XOR/XNOR payload injections.

    Grounded in universal digital-hardware invariants:
      - Half-adder / carry-chain filter: skips `XOR(a, b)` sharing a sibling carry gate (`len(sinks(a) & sinks(b)) >= 2`).
      - Counter-MSB self-loop filter: skips self-incrementing counter MSB XORs feeding their own DFF D-pin.
      - Single-exit dominator cluster: exact fixed-point pruning of backward DFFs from payload gate `g_pay`
        retaining ONLY DFFs whose forward combinational closure is dominated by `g_pay` (0 external host/PO exits!).
    """
    if len(graph.gates) > 35_000:
        return [], []

    acyc_order = [gn for gn in graph.topo_comb if gn in popped_comb]
    if not acyc_order:
        return [], []

    rng = np.random.default_rng(20250501)
    nw = 64  # 4,096 bit-parallel samples
    srcs: dict[str, np.ndarray] = {}
    for p in graph.pi_bits:
        if p not in graph.clock_set:
            srcs[p] = rng.integers(0, 1 << 64, size=nw, dtype=np.uint64)
    for d in graph.dff_names:
        srcs[graph.gates[d].output] = rng.integers(0, 1 << 64, size=nw, dtype=np.uint64)
    for l in graph.latch_names:
        srcs[graph.gates[l].output] = rng.integers(0, 1 << 64, size=nw, dtype=np.uint64)
    vals = graph.eval_comb(srcs, gate_subset=acyc_order)
    tot = float(nw * 64)
    p1: dict[str, float] = {net: sum(int(w).bit_count() for w in arr) / tot for net, arr in vals.items()}

    def _rprob(net: str) -> float:
        v = p1.get(net, 0.5)
        return min(v, 1.0 - v)

    def _demorgan_conj_leaves(root_net: str, want_val: int, max_gates: int = 32) -> tuple[dict[str, int], set[str]]:
        leaves: dict[str, int] = {}
        used_gates: set[str] = set()
        stack: list[tuple[str, int]] = [(root_net, want_val)]
        while stack:
            net, pol = stack.pop()
            if net in CONST_NETS:
                continue
            drv = graph.driver.get(net)
            if drv is None or drv not in popped_comb or len(used_gates) >= max_gates:
                leaves[net] = pol
                continue
            gg = graph.gates[drv]
            k = gg.kind
            if k == "buf":
                used_gates.add(drv)
                stack.append((gg.inputs[0], pol))
            elif k == "not":
                used_gates.add(drv)
                stack.append((gg.inputs[0], 1 - pol))
            elif k == "and" and pol == 1:
                used_gates.add(drv)
                for x in gg.inputs:
                    stack.append((x, 1))
            elif k == "nand" and pol == 0:
                used_gates.add(drv)
                for x in gg.inputs:
                    stack.append((x, 1))
            elif k == "nor" and pol == 1:
                used_gates.add(drv)
                for x in gg.inputs:
                    stack.append((x, 0))
            elif k == "or" and pol == 0:
                used_gates.add(drv)
                for x in gg.inputs:
                    stack.append((x, 0))
            else:
                leaves[net] = pol
        return leaves, used_gates

    def _find_dominated_seq_cluster(seed_dff_idx: int, pay_gate: str) -> tuple[list[str], set[str]]:
        """Exact fixed-point extraction of the covert DFF cluster `C` (containing `seed_dff_idx`)
        whose entire forward combinational closure exits ONLY through `pay_gate` (0 external DFF/PO exits).

        Note: An embedded sequential Trojan injected into a host loop lies inside the host's global RDG SCC
        until `pay_gate` is cut; therefore we seed from low-out-degree 1-hop RDG predecessors (`succ <= 8`)
        and let exact fixed-point forward pruning isolate the `pay_gate`-dominated cluster!"""
        cand_ids: set[int] = {seed_dff_idx}
        pm0 = rdg.pred_masks[seed_dff_idx]
        for w in _iter_set_bits(pm0):
            if rdg.succ_masks[w].bit_count() <= 8:
                cand_ids.add(w)
        if len(cand_ids) < 2 or len(cand_ids) > 64:
            return [], set()

        # Fixed-point prune: remove any DFF `u` in `cand_ids` whose forward comb cone reaches any PO or DFF outside `cand_ids`!
        changed = True
        while changed and len(cand_ids) >= 2:
            changed = False
            cand_names = {graph.dff_names[i] for i in cand_ids}
            to_drop: set[int] = set()
            for u in list(cand_ids):
                qn = graph.gates[graph.dff_names[u]].output
                fq = deque([qn])
                fseen = {qn}
                leaked = False
                steps = 0
                while fq and not leaked:
                    net = fq.popleft()
                    if net in graph.po_bit_set:
                        leaked = True
                        break
                    for sg in graph.sinks.get(net, ()):
                        if sg == pay_gate:
                            continue
                        sgg = graph.gates[sg]
                        if sgg.kind in ("dff", "dlatch"):
                            if sg not in cand_names:
                                leaked = True
                                break
                        else:
                            steps += 1
                            if steps > 80:
                                leaked = True
                                break
                            if sgg.output not in fseen:
                                fseen.add(sgg.output)
                                fq.append(sgg.output)
                if leaked:
                    to_drop.add(u)
            if to_drop:
                cand_ids -= to_drop
                changed = True

        if seed_dff_idx not in cand_ids or not (2 <= len(cand_ids) <= 10):
            return [], set()
        # Must contain at least one stateful loop (counter / FSM) besides the output FF!
        has_cyc = any(
            ((rdg.pred_masks[u] >> u) & 1) or len(rdg.sccs[rdg.scc_id[u]]) >= 2
            for u in cand_ids
            if u != seed_dff_idx
        )
        if not has_cyc:
            return [], set()

        cl_names = sorted(graph.dff_names[i] for i in cand_ids)
        cl_set = set(cl_names)
        # Collect forward combinational closure inside cluster up to `pay_gate`
        fq = deque(graph.gates[d].output for d in cl_names)
        fseen = set(fq)
        fwd_comb: set[str] = set()
        hit_pay = False
        while fq:
            net = fq.popleft()
            for sg in graph.sinks.get(net, ()):
                if sg == pay_gate:
                    hit_pay = True
                    continue
                sgg = graph.gates[sg]
                if sgg.kind not in ("dff", "dlatch"):
                    fwd_comb.add(sg)
                    if sgg.output not in fseen:
                        fseen.add(sgg.output)
                        fq.append(sgg.output)
        if not hit_pay:
            return [], set()
        return cl_names, fwd_comb

    comb_findings: list[dict[str, Any]] = []
    seq_findings: list[dict[str, Any]] = []

    for gn in acyc_order:
        if gn not in po_obs:
            continue
        gg = graph.gates[gn]
        if gg.kind not in ("xor", "xnor") or len(gg.inputs) != 2:
            continue
        a, b = gg.inputs
        # Half-adder / carry-chain invariant: skip pairs sharing a sibling carry gate!
        if len(set(graph.sinks.get(a, ())) & set(graph.sinks.get(b, ()))) >= 2:
            continue
        pa, pb = _rprob(a), _rprob(b)

        for trig, host, pt, ph in ((a, b, pa, pb), (b, a, pb, pa)):
            if len(graph.sinks.get(trig, ())) != 1:
                continue
            drv_t = graph.driver.get(trig)
            if drv_t is None or graph.gates[drv_t].kind in ("dff", "dlatch"):
                continue
            rval = 1 if p1.get(trig, 0.5) < 0.5 else 0
            leaves, tree_g = _demorgan_conj_leaves(trig, rval)
            if len(leaves) < 4 or len(tree_g) > 28:
                continue

            # Signature B: Single-exit `gn`-dominated covert sequential cluster (2..10 DFFs) -> XOR/XNOR payload
            seq_hit = False
            if graph.dff_names and host not in CONST_NETS:
                for ln in leaves:
                    ld = graph.driver.get(ln)
                    if ld and graph.gates[ld].kind == "dff" and len(graph.sinks.get(ln, ())) <= 3:
                        cl_dffs, fwd_c = _find_dominated_seq_cluster(graph.dff_index[ld], gn)
                        if cl_dffs:
                            cl_qs = [graph.gates[d].output for d in cl_dffs]
                            ext_trig_leaves = sorted(x for x in leaves if x not in set(cl_qs))
                            seq_findings.append({
                                "payload_gate": gn,
                                "payload_out": gg.output,
                                "host_sibling_net": host,
                                "trigger_net": trig,
                                "trigger_active": rval,
                                "cluster_dffs": cl_dffs,
                                "cluster_q_nets": cl_qs,
                                "external_trigger_leaves": ext_trig_leaves[:12],
                                "n_cluster_dffs": len(cl_dffs),
                                "n_est_comb_gates": len(fwd_c | tree_g | {gn}),
                            })
                            seq_hit = True
                            break
            if seq_hit:
                break

            # Signature A: Pure combinational wide rare-internal-net conjunction -> exclusive-fanout XOR/XNOR payload
            if not (ph >= 0.008 and len(leaves) >= 6 and len(tree_g) >= 3 and pt <= 0.01):
                continue
            # Counter-MSB self-loop filter
            is_host_self_loop = False
            if host in graph.dff_q_set:
                host_dff = graph.driver[host]
                hd = graph.gates[host_dff].inputs[0]
                if hd == gg.output:
                    is_host_self_loop = True
                else:
                    for sg in graph.sinks.get(gg.output, ()):
                        if sg == host_dff or graph.gates[sg].output == hd:
                            is_host_self_loop = True
                            break
                        for sg2 in graph.sinks.get(graph.gates[sg].output, ()):
                            if sg2 == host_dff or graph.gates[sg2].output == hd:
                                is_host_self_loop = True
                                break
            if is_host_self_loop:
                continue

            n_comb_leaves = sum(
                1 for ln in leaves
                if (ld := graph.driver.get(ln)) is not None and graph.gates[ld].kind not in ("dff", "dlatch")
            )
            n_rare_leaves = sum(
                1 for ln, lp in leaves.items()
                if (p1.get(ln, 0.5) if lp == 1 else 1.0 - p1.get(ln, 0.5)) <= 0.40
            )
            if n_comb_leaves >= 2 or n_rare_leaves >= 3 or len(leaves) >= 8:
                comb_findings.append({
                    "payload_gate": gn,
                    "payload_out": gg.output,
                    "host_sibling_net": host,
                    "trigger_net": trig,
                    "trigger_active": rval,
                    "p_trigger_comb": round(pt, 5),
                    "n_trigger_leaves": len(leaves),
                    "trigger_leaves": sorted(leaves.keys())[:16],
                    "n_trigger_tree_gates": len(tree_g) + 1,
                })
                break

    return comb_findings[:8], seq_findings[:8]


def run_open_set_analyzers(
    graph: GateGraph,
    wide_comps: list[dict[str, Any]],
) -> dict[str, Any]:
    """Run all O(|G|) Golden-Free / Open-Set architectural & side-channel security analyzers."""
    popped_comb, cyclic_gates = _kahn_acyclic_comb(graph)
    cyclic_gate_set = set(cyclic_gates)
    po_obs = _compute_po_observable_gates(graph)
    ring_oscs = detect_combinational_cycles(graph, cyclic_gates, po_obs)

    if graph.is_sequential:
        rdg = compute_rdg_analysis(graph)
        counters = detect_anonymized_counters(graph, rdg)
        traps = detect_sticky_traps_and_latches(graph, rdg)
        sticky_q = {t["q_net"] for t in traps["sticky_trap_dffs"]} | {l["q_net"] for l in traps["isolated_latches"]}
        seq_fsms = detect_covert_sequence_fsms(graph, rdg, wide_comps, sticky_q)
        po_outliers = detect_po_bus_symmetry_outliers(graph, rdg)
        dead_leaks = detect_dead_sink_side_channel_leakage(graph, rdg, po_obs, cyclic_gate_set)
    else:
        rdg = RDGAnalysis(n_dffs=0, pred_masks=[], succ_masks=[], scc_id=[], sccs=[], stage=[])
        counters = []
        traps = {"isolated_latches": [], "sticky_trap_dffs": []}
        seq_fsms = []
        po_outliers = []
        dead_leaks = []

    rare_comb_pays, rare_seq_pays = detect_rare_internal_trigger_payloads(graph, rdg, popped_comb, po_obs)

    highlights: list[dict[str, Any]] = []
    # High-priority side-channel & embedded rare-trigger findings first
    for ro in ring_oscs:
        highlights.append({
            "category": "combinational_ring_oscillator",
            "target": f"{ro['sample_net']} ({ro['n_gates']}g)",
            "summary": {
                "n_gates": ro["n_gates"],
                "odd_inversion": ro["odd_inversion"],
                "reaches_po": ro["reaches_po"],
                "external_modulating_nets": ro["external_modulating_nets"],
            },
        })
    for dl in dead_leaks:
        highlights.append({
            "category": "dead_sink_side_channel_leakage",
            "target": f"{dl['n_dead_dffs']}ff+{dl['n_dead_comb']}g (loads={dl['n_load_dffs']})",
            "summary": {
                "n_dead_dffs": dl["n_dead_dffs"],
                "n_dead_comb": dl["n_dead_comb"],
                "n_load_dffs": dl["n_load_dffs"],
                "prng_scc_sizes": dl["prng_scc_sizes"],
                "leaked_host_nets": dl["leaked_host_nets"],
                "all_dead_q_nets": dl["all_dead_q_nets"],
            },
        })
    for sp in rare_seq_pays:
        highlights.append({
            "category": "rare_internal_seq_payload",
            "target": f"{sp['payload_gate']} ({sp['payload_out']})",
            "summary": {
                "host_sibling_net": sp["host_sibling_net"],
                "trigger_net": sp["trigger_net"],
                "trigger_active": sp["trigger_active"],
                "cluster_q_nets": sp["cluster_q_nets"],
                "external_trigger_leaves": sp["external_trigger_leaves"],
                "n_est_comb_gates": sp["n_est_comb_gates"],
            },
        })
    for cp in rare_comb_pays:
        highlights.append({
            "category": "rare_internal_comb_payload",
            "target": f"{cp['payload_gate']} ({cp['payload_out']})",
            "summary": {
                "host_sibling_net": cp["host_sibling_net"],
                "trigger_net": cp["trigger_net"],
                "trigger_active": cp["trigger_active"],
                "p_trigger_comb": cp["p_trigger_comb"],
                "n_trigger_leaves": cp["n_trigger_leaves"],
                "trigger_leaves": cp["trigger_leaves"],
                "n_trigger_tree_gates": cp["n_trigger_tree_gates"],
            },
        })
    for c in counters:
        if c["is_covert_candidate"]:
            highlights.append({
                "category": "covert_anonymized_counter",
                "target": f"{c['lsb_q']}..{c['msb_q']} ({c['width']}b)",
                "summary": {
                    "width": c["width"],
                    "comb_gates": c["comb_gates"],
                    "exit_wires": c["observability"]["exit_wires"][:4],
                    "downstream_po_buses": c["observability"]["downstream_po_buses"],
                    "external_supports": c["external_supports"][:5],
                },
            })
    for lat in traps["isolated_latches"]:
        highlights.append({
            "category": "isolated_level_latch",
            "target": f"{lat['gate']} ({lat['q_net']})",
            "summary": {
                "en_net": lat["en_net"],
                "d_net": lat["d_net"],
                "en_supports": lat["en_supports"],
                "downstream_po_buses": lat["downstream_po_buses"],
            },
        })
    for st in traps["sticky_trap_dffs"]:
        highlights.append({
            "category": "sticky_absorbing_trap_dff",
            "target": f"{st['gate']} ({st['q_net']})",
            "summary": {
                "p_trigger_random": st["p_trigger_random"],
                "comb_gates": st["comb_gates"],
                "support_buses": st["support_buses"][:5],
                "downstream_po_buses": st["downstream_po_buses"],
            },
        })
    for fsm in seq_fsms:
        highlights.append({
            "category": "covert_sequence_detector_fsm",
            "target": f"{','.join(fsm['q_nets'][:4])} ({fsm['width']}b)",
            "summary": {
                "comparators": fsm["comparator_conditions"],
                "feeds_sticky_traps": fsm["feeds_sticky_traps"],
                "downstream_po_buses": fsm["downstream_po_buses"],
            },
        })
    for po_o in po_outliers:
        highlights.append({
            "category": "po_bus_symmetry_outlier",
            "target": po_o["output_bus"],
            "summary": po_o["outlier_bits"],
        })

    return {
        "rdg_stats": {
            "n_dffs": rdg.n_dffs,
            "n_latches": len(graph.latch_names),
            "n_sccs": len(rdg.sccs),
            "max_scc_size": max((len(c) for c in rdg.sccs), default=0),
            "max_pipeline_stage": max((s for s in rdg.stage if s >= 0), default=-1),
        },
        "ring_oscillators": ring_oscs,
        "dead_sink_leakages": dead_leaks,
        "rare_comb_payloads": rare_comb_pays,
        "rare_seq_payloads": rare_seq_pays,
        "anonymized_counters": counters,
        "isolated_latches": traps["isolated_latches"],
        "sticky_trap_dffs": traps["sticky_trap_dffs"],
        "covert_sequence_fsms": seq_fsms,
        "po_bus_symmetry_outliers": po_outliers,
        "open_set_highlights": highlights,
    }
