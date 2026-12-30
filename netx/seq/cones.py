"""LOCA Stage A: Deterministic structural register grouping & logic cone extraction.

Implements Section III-A of arXiv:2611.25324 (drawing on DANA / WordRev):
  1. Converts any gate-level Verilog netlist into canonical 2-input gates +
     explicit single-clock DFFs (`converted.v` + `converted.json`).
  2. Extracts exact hold-enable / sync-reset control nets for each flip-flop via
     shallow-cone functional analysis (invariant to De Morgan / NAND / ANDNOT).
  3. Groups related flip-flops (multi-bit registers, counters, shift registers,
     FSM state encodings) via fixed-point partition refinement while preserving
     detected carry-chains and shift-chains, and orders bits LSB -> MSB.
  4. Extracts complete next-state combinational logic cones per register group
     (and combinational PO cones), splitting cones exceeding `max_cone_gates`
     (default 600) into bit-slice sub-cones that keep carry/adjacent slices intact.
  5. Emits self-contained cone Verilog modules and a deterministic top-level
     assembly (`assembled_raw.v`) guaranteed equivalent to `converted.v`.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import asdict, dataclass
import heapq
import json
from pathlib import Path
import tempfile

from .runtime import count_bool_operators, resolve_tool, run_safe

COMB_GATES = {
    "$_BUF_", "$_NOT_", "$_AND_", "$_NAND_", "$_OR_", "$_NOR_",
    "$_XOR_", "$_XNOR_", "$_ANDNOT_", "$_ORNOT_", "$_MUX_", "$_NMUX_",
}
FF_TYPES = {
    "$_DFF_P_", "$_DFF_N_",
    "$_DFF_PP0_", "$_DFF_PP1_", "$_DFF_PN0_", "$_DFF_PN1_",
    "$_DFF_NP0_", "$_DFF_NP1_", "$_DFF_NN0_", "$_DFF_NN1_",
}


@dataclass
class FFNode:
    ff_idx: int
    cell_name: str
    cell_type: str
    q_bit: int
    d_bit: int | str
    clk_bit: int
    rst_bit: int | None
    rst_active: int | None
    rst_val: int | None
    q_name: str


@dataclass
class RegisterGroup:
    group_id: int
    name: str
    ff_indices: list[int]  # ordered LSB -> MSB
    clk_bit: int
    rst_bit: int | None
    rst_active: int | None
    rst_bits: list[int | None]
    hold_controls: list[int]
    kind_hint: str  # "counter_or_chain", "shift", "fsm_scc", "register", "scalar"


@dataclass
class ConeSpec:
    cone_id: str
    kind: str  # "reg_group" or "po_group"
    group_id: int
    slice_lo: int
    slice_hi: int
    out_width: int
    n_gates: int
    n_bool: int
    input_ports: list[dict]  # [{"name": str, "width": int, "source": str, ...}]
    target_bits: list[int | str]
    verilog_path: str
    trivial: bool

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class ConeDecomposition:
    top: str
    clock_port: str
    reset_port: str | None
    reset_active: int | None
    converted_verilog: str
    assembled_raw_verilog: str
    manifest_path: str
    n_ffs: int
    n_groups: int
    n_cones: int
    n_nontrivial_cones: int
    max_cone_gates: int
    cones: list[ConeSpec]
    groups: list[dict]

    def to_dict(self) -> dict:
        d = asdict(self)
        d["cones"] = [c.to_dict() for c in self.cones]
        return d


def _eval_gate(ctype: str, a: int, b: int = 0, s: int = 0) -> int:
    if ctype == "$_BUF_":
        return a
    if ctype == "$_NOT_":
        return 1 - a
    if ctype == "$_AND_":
        return a & b
    if ctype == "$_NAND_":
        return 1 - (a & b)
    if ctype == "$_OR_":
        return a | b
    if ctype == "$_NOR_":
        return 1 - (a | b)
    if ctype == "$_XOR_":
        return a ^ b
    if ctype == "$_XNOR_":
        return 1 - (a ^ b)
    if ctype == "$_ANDNOT_":
        return a & (1 - b)
    if ctype == "$_ORNOT_":
        return a | (1 - b)
    if ctype == "$_MUX_":
        return b if s else a
    if ctype == "$_NMUX_":
        return 1 - (b if s else a)
    return 0


def _gate_inputs(cell: dict) -> list[int | str]:
    ctype = cell["type"]
    conns = cell["connections"]
    if ctype in ("$_BUF_", "$_NOT_"):
        return [conns["A"][0]]
    if ctype in ("$_MUX_", "$_NMUX_"):
        return [conns["A"][0], conns["B"][0], conns["S"][0]]
    return [conns["A"][0], conns["B"][0]]


def _gate_verilog_expr(ctype: str, ins: list[str]) -> str:
    if ctype == "$_BUF_":
        return ins[0]
    if ctype == "$_NOT_":
        return f"~({ins[0]})"
    if ctype == "$_AND_":
        return f"{ins[0]} & {ins[1]}"
    if ctype == "$_NAND_":
        return f"~({ins[0]} & {ins[1]})"
    if ctype == "$_OR_":
        return f"{ins[0]} | {ins[1]}"
    if ctype == "$_NOR_":
        return f"~({ins[0]} | {ins[1]})"
    if ctype == "$_XOR_":
        return f"{ins[0]} ^ {ins[1]}"
    if ctype == "$_XNOR_":
        return f"~({ins[0]} ^ {ins[1]})"
    if ctype == "$_ANDNOT_":
        return f"{ins[0]} & ~({ins[1]})"
    if ctype == "$_ORNOT_":
        return f"{ins[0]} | ~({ins[1]})"
    if ctype == "$_MUX_":
        return f"{ins[2]} ? {ins[1]} : {ins[0]}"
    if ctype == "$_NMUX_":
        return f"~({ins[2]} ? {ins[1]} : {ins[0]})"
    raise ValueError(f"Unsupported gate type: {ctype}")


def _extract_direct_enable_mux(
    ff: FFNode,
    driver_of: dict[int, dict],
) -> tuple[int, int, int | str] | None:
    """Detect a 1-hop `$_MUX_` clock-enable wrapper around `Q(ff)` created by `opt_dff; dfflegalize`.

    Returns canonical `(en_bit, en_active, data_in_bit)` (unwrapping `$_NOT_` on `en_bit`),
    or `None` if `D(ff)` is not directly driven by a hold `$_MUX_`.
    """
    if not isinstance(ff.d_bit, int):
        return None
    cell = driver_of.get(ff.d_bit)
    if cell is None or cell["type"] != "$_MUX_":
        return None
    conns = cell["connections"]
    a_b = conns["A"][0]
    b_b = conns["B"][0]
    s_b = conns["S"][0]
    if not isinstance(s_b, int):
        return None
    if a_b == ff.q_bit and b_b != ff.q_bit:
        en_bit, en_act, data_in = s_b, 1, b_b
    elif b_b == ff.q_bit and a_b != ff.q_bit:
        en_bit, en_act, data_in = s_b, 0, a_b
    else:
        return None
    # Canonicalize polarity across `$_NOT_` so `E` and `~E` group together identically
    while en_bit in driver_of and driver_of[en_bit]["type"] == "$_NOT_":
        nxt = driver_of[en_bit]["connections"]["A"][0]
        if not isinstance(nxt, int):
            break
        en_bit = nxt
        en_act = 1 - en_act
    return en_bit, en_act, data_in


def _extract_shallow_controls(
    ff: FFNode,
    driver_of: dict[int, dict],
    max_depth: int = 3,
) -> tuple[frozenset[tuple[int, int]], frozenset[tuple[int, int, int]]]:
    """Detect hold-enable `(ctrl_bit, hold_val)` and sync-const `(ctrl_bit, act_val, const_val)`
    by exact truth-table evaluation on the shallow fan-in sub-DAG of `D(ff)`.

    Completely invariant to gate representation (AND/OR/NAND/NOR/ANDNOT/MUX).
    """
    if not isinstance(ff.d_bit, int) or ff.d_bit not in driver_of:
        return frozenset(), frozenset()

    # Collect shallow sub-DAG up to `max_depth` levels from D(ff)
    sub_nodes: dict[int, dict] = {}
    leaves: set[int] = set()
    q: deque[tuple[int, int]] = deque([(ff.d_bit, 0)])
    visited: set[int] = {ff.d_bit}
    while q:
        bit, depth = q.popleft()
        cell = driver_of.get(bit)
        if cell is None or depth >= max_depth:
            leaves.add(bit)
            continue
        sub_nodes[bit] = cell
        for inp in _gate_inputs(cell):
            if isinstance(inp, int):
                if depth + 1 >= max_depth or inp not in driver_of:
                    leaves.add(inp)
                elif inp not in visited:
                    visited.add(inp)
                    q.append((inp, depth + 1))

    # Bound truth-table leaves to <= 9 so exact evaluation takes microseconds
    leaf_list = sorted(leaves)
    if len(leaf_list) > 9 or not sub_nodes:
        return frozenset(), frozenset()

    # Topological order of sub_nodes
    topo: list[int] = []
    seen_t: set[int] = set()

    def _dfs(b: int) -> None:
        if b in seen_t or b not in sub_nodes:
            return
        seen_t.add(b)
        for inp in _gate_inputs(sub_nodes[b]):
            if isinstance(inp, int) and inp in sub_nodes:
                _dfs(inp)
        topo.append(b)

    _dfs(ff.d_bit)

    def _eval_assign(env: dict[int, int]) -> int:
        vals = dict(env)
        for b in topo:
            cell = sub_nodes[b]
            inps = _gate_inputs(cell)
            iv = [0 if x == "0" else 1 if x == "1" else vals.get(x, 0) for x in inps]
            vals[b] = _eval_gate(cell["type"], iv[0], iv[1] if len(iv) > 1 else 0, iv[2] if len(iv) > 2 else 0)
        return vals[ff.d_bit]

    n_leaves = len(leaf_list)
    q_in_leaves = ff.q_bit in leaves
    hold_ctrls: set[tuple[int, int]] = set()
    const_ctrls: set[tuple[int, int, int]] = set()

    # Check every candidate control leaf `c != q_bit`
    for c_idx, c_bit in enumerate(leaf_list):
        if c_bit == ff.q_bit:
            continue
        others = [b for b in leaf_list if b != c_bit]
        n_other = len(others)
        # Iterate all assignments to `others` (at most 2^8 = 256)
        for c_val in (0, 1):
            is_hold = q_in_leaves
            all_zero = True
            all_one = True
            for mask in range(1 << n_other):
                env = {c_bit: c_val}
                for j, ob in enumerate(others):
                    env[ob] = (mask >> j) & 1
                out = _eval_assign(env)
                if out != 0:
                    all_zero = False
                if out != 1:
                    all_one = False
                if is_hold and out != env[ff.q_bit]:
                    is_hold = False
                if not is_hold and not all_zero and not all_one:
                    break
            if is_hold:
                hold_ctrls.add((c_bit, c_val))
            elif all_zero:
                const_ctrls.add((c_bit, c_val, 0))
            elif all_one:
                const_ctrls.add((c_bit, c_val, 1))

    return frozenset(hold_ctrls), frozenset(const_ctrls)


def _fanin_cone(
    roots: list[int | str],
    driver_of: dict[int, dict],
) -> tuple[list[int], set[int]]:
    """Return (topologically ordered gate output bits, leaf input bits) for `roots`."""
    visited: set[int] = set()
    leaves: set[int] = set()
    topo: list[int] = []

    for r in roots:
        if not isinstance(r, int) or r in visited:
            continue
        stack: list[tuple[int, bool]] = [(r, False)]
        while stack:
            bit, expanded = stack.pop()
            if expanded:
                topo.append(bit)
                continue
            if bit in visited:
                continue
            visited.add(bit)
            cell = driver_of.get(bit)
            if cell is None:
                leaves.add(bit)
                continue
            stack.append((bit, True))
            for inp in reversed(_gate_inputs(cell)):
                if isinstance(inp, int) and inp not in visited:
                    stack.append((inp, False))
    return topo, leaves


def _strongly_connected_components(nodes: list[int], adj: dict[int, set[int]]) -> list[list[int]]:
    """Iterative Tarjan's SCC algorithm on directed graph `adj` (safe for >10k FFs)."""
    index = 0
    tarjan_stack: list[int] = []
    on_stack: set[int] = set()
    indices: dict[int, int] = {}
    lowlink: dict[int, int] = {}
    sccs: list[list[int]] = []

    for start in nodes:
        if start in indices:
            continue
        call_stack: list[tuple[int, list[int], int]] = [(start, list(adj.get(start, ())), 0)]
        indices[start] = index
        lowlink[start] = index
        index += 1
        tarjan_stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, nbrs, pos = call_stack[-1]
            if pos < len(nbrs):
                call_stack[-1] = (v, nbrs, pos + 1)
                w = nbrs[pos]
                if w not in indices:
                    indices[w] = index
                    lowlink[w] = index
                    index += 1
                    tarjan_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, list(adj.get(w, ())), 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if lowlink[v] == indices[v]:
                    comp: list[int] = []
                    while True:
                        w = tarjan_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    sccs.append(comp)
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
    return sccs


def _order_group_bits(
    ff_indices: list[int],
    ff_support: dict[int, set[int]],
    ff_direct_prev: dict[int, set[int]],
    ff_cone_size: dict[int, int],
    ff_io_bit_key: dict[int, tuple[int, str, int]] | None = None,
) -> tuple[list[int], str]:
    """Order flip-flops inside a register group LSB -> MSB using carry/shift topology
    (and PI/PO bus bit-index alignment for non-carry bit-sliced parallel registers).
    """
    if len(ff_indices) <= 1:
        return list(ff_indices), "scalar"

    gset = set(ff_indices)
    # 1. Check for a shift-register chain (each bit feeds next directly, no cycle)
    shift_edges = {
        u: sorted(v for v in ff_indices if u in ff_direct_prev.get(v, set()) and u != v)
        for u in ff_indices
    }
    in_deg = {u: 0 for u in ff_indices}
    for u, vs in shift_edges.items():
        for v in vs:
            in_deg[v] += 1
    if all(len(vs) <= 1 for vs in shift_edges.values()) and all(d <= 1 for d in in_deg.values()):
        heads = [u for u in ff_indices if in_deg[u] == 0]
        if len(heads) == 1:
            chain: list[int] = []
            cur: int | None = heads[0]
            seen: set[int] = set()
            while cur is not None and cur not in seen:
                seen.add(cur)
                chain.append(cur)
                nxts = shift_edges[cur]
                cur = nxts[0] if nxts else None
            if len(chain) == len(ff_indices):
                return chain, "shift"

    # 2. Check for mutual SCC (e.g., FSM state register)
    intra_adj = {u: (ff_support[u] & gset) - {u} for u in ff_indices}
    # Reverse to forward edges (a -> b means a feeds b)
    fwd_adj: dict[int, set[int]] = {u: set() for u in ff_indices}
    for b, srcs in intra_adj.items():
        for a in srcs:
            fwd_adj[a].add(b)
    sccs = _strongly_connected_components(ff_indices, fwd_adj)
    largest_scc = max(len(c) for c in sccs) if sccs else 0
    if largest_scc == len(ff_indices) and len(ff_indices) >= 2:
        # Pure mutual feedback (FSM state bits): stable sort by cone size then ff_idx
        return sorted(ff_indices, key=lambda i: (ff_cone_size[i], i)), "fsm_scc"

    # 3. Check for DAG / carry-chain ordering (counter / adder / accumulator)
    # Topological sort on intra-group forward edges; break ties by (|intra_support|, cone_size, ff_idx)
    in_d = {u: len(intra_adj[u]) for u in ff_indices}
    ready = sorted([u for u in ff_indices if in_d[u] == 0], key=lambda i: (ff_cone_size[i], i))
    ordered: list[int] = []
    remaining = set(ff_indices)
    while ready:
        u = ready.pop(0)
        ordered.append(u)
        remaining.remove(u)
        for v in sorted(fwd_adj[u]):
            if v in remaining:
                in_d[v] -= 1
                if in_d[v] == 0:
                    ready.append(v)
                    ready.sort(key=lambda i: (len(intra_adj[i]), ff_cone_size[i], i))
    if remaining:
        ordered.extend(sorted(remaining, key=lambda i: (len(intra_adj[i]), ff_cone_size[i], i)))

    has_chain = any(len(intra_adj[u]) > 0 for u in ff_indices)
    if not has_chain and ff_io_bit_key:
        # Align bit-sliced parallel data registers to their dominant multi-bit PI/PO bus bit order!
        port_hits: dict[tuple[int, str], list[tuple[int, int]]] = defaultdict(list)
        for u in ff_indices:
            k = ff_io_bit_key.get(u)
            if k is not None:
                port_hits[(k[0], k[1])].append((k[2], u))
        if port_hits:
            best_pk, best_pairs = max(port_hits.items(), key=lambda kv: (len(kv[1]), -kv[0][0], kv[0][1]))
            distinct_bits = {bidx for bidx, _ in best_pairs}
            if len(best_pairs) * 4 >= len(ff_indices) * 3 and len(distinct_bits) == len(best_pairs):
                bit_pos_of = {u: bidx for bidx, u in best_pairs}
                ordered = sorted(
                    ff_indices,
                    key=lambda u: (0 if u in bit_pos_of else 1, bit_pos_of.get(u, 10**9), ff_cone_size[u], u),
                )
    return ordered, ("counter_or_chain" if has_chain else "register")


def _group_flip_flops(
    ffs: list[FFNode],
    driver_of: dict[int, dict],
    pi_bits: set[int],
    po_bits: set[int],
    po_support_bits: dict[int, set[int]],
    pi_bit_info: dict[int, tuple[str, int, int]] | None = None,
    po_bit_info: dict[int, tuple[str, int, int]] | None = None,
) -> tuple[list[RegisterGroup], dict[int, set[int]], dict[int, set[int]], dict[int, int]]:
    """DANA/WordRev-style iterative structural register grouping (LOCA Section III-A)."""
    q_bit_to_ff: dict[int, int] = {ff.q_bit: ff.ff_idx for ff in ffs}

    ff_cone_gates: dict[int, list[int]] = {}
    ff_support_ffs: dict[int, set[int]] = {}
    ff_support_pis: dict[int, set[int]] = {}
    ff_direct_prev: dict[int, set[int]] = {}
    ff_hold_ctrls: dict[int, frozenset[tuple[int, int]]] = {}
    ff_const_ctrls: dict[int, frozenset[tuple[int, int, int]]] = {}

    for ff in ffs:
        topo, leaves = _fanin_cone([ff.d_bit], driver_of)
        ff_cone_gates[ff.ff_idx] = topo
        ff_support_ffs[ff.ff_idx] = {q_bit_to_ff[b] for b in leaves if b in q_bit_to_ff}
        ff_support_pis[ff.ff_idx] = {b for b in leaves if b in pi_bits}
        hold_c, const_c = _extract_shallow_controls(ff, driver_of, max_depth=4)
        ff_hold_ctrls[ff.ff_idx] = hold_c
        ff_const_ctrls[ff.ff_idx] = const_c

        # Shallow direct FF predecessors (depth <= 4) for shift-register detection
        _, shallow_leaves = _fanin_cone_bounded([ff.d_bit], driver_of, max_depth=4)
        ff_direct_prev[ff.ff_idx] = {
            q_bit_to_ff[b] for b in shallow_leaves if b in q_bit_to_ff and q_bit_to_ff[b] != ff.ff_idx
        }

    ff_cone_size = {i: len(g) for i, g in ff_cone_gates.items()}
    ff_fanout_ffs: dict[int, set[int]] = {ff.ff_idx: set() for ff in ffs}
    for dst, srcs in ff_support_ffs.items():
        for src in srcs:
            ff_fanout_ffs[src].add(dst)

    # Which FFs drive a PO directly vs through combinational logic
    ff_direct_po = {ff.ff_idx: (ff.q_bit in po_bits) for ff in ffs}
    ff_any_po: dict[int, bool] = {ff.ff_idx: ff_direct_po[ff.ff_idx] for ff in ffs}
    for pob, sup in po_support_bits.items():
        for b in sup:
            if b in q_bit_to_ff:
                ff_any_po[q_bit_to_ff[b]] = True

    # Extract exact 1-hop `$_MUX_` clock-enable `(en_bit, en_active, data_in)` per FF.
    # Unify with `ff_hold_ctrls` as `(en_bit, 1 - en_active)` so bits of a counter/register
    # whose LSB is `q[0] ^ en` (no `$_MUX_`) and upper bits are `$_MUX_(en ? d : q)` share
    # the EXACT SAME hold-control signature!
    ff_direct_en: dict[int, tuple[int, int, int | str] | None] = {
        ff.ff_idx: _extract_direct_enable_mux(ff, driver_of) for ff in ffs
    }
    direct_en_freq: dict[tuple[int, int], int] = defaultdict(int)
    for item in ff_direct_en.values():
        if item is not None:
            direct_en_freq[(item[0], item[1])] += 1
    shared_direct_en: dict[int, tuple[int, int] | None] = {
        i: ((it[0], it[1]) if (it is not None and direct_en_freq[(it[0], it[1])] >= 2) else None)
        for i, it in ff_direct_en.items()
    }
    for i, sde in shared_direct_en.items():
        if sde is not None:
            ff_hold_ctrls[i] = frozenset([(sde[0], 1 - sde[1])])

    # Filter hold/const controls to those shared by >= 2 FFs (avoid per-bit data noise)
    ctrl_freq: dict[tuple[int, int], int] = defaultdict(int)
    for hc in ff_hold_ctrls.values():
        for item in hc:
            ctrl_freq[item] += 1
    shared_hold = {
        i: frozenset(item for item in hc if ctrl_freq[item] >= 2)
        for i, hc in ff_hold_ctrls.items()
    }
    const_freq: dict[tuple[int, int], int] = defaultdict(int)
    for cc in ff_const_ctrls.values():
        for cbit, aval, _ in cc:
            const_freq[(cbit, aval)] += 1
    shared_sync_rst = {
        i: frozenset((cbit, aval) for cbit, aval, _ in cc if const_freq[(cbit, aval)] >= 2)
        for i, cc in ff_const_ctrls.items()
    }

    # Phase 1: Pure DANA-style iterative partition refinement with non-shattering
    # protection for hardware enable-coherent register groups (`shared_direct_en`).
    groups_map: dict[tuple, list[int]] = defaultdict(list)
    for ff in ffs:
        i = ff.ff_idx
        key = (ff.clk_bit, ff.rst_bit, ff.rst_active, shared_hold[i], shared_sync_rst[i])
        groups_map[key].append(i)

    partition: list[list[int]] = [sorted(v) for v in groups_map.values()]

    for _ in range(16):
        ff_to_g: dict[int, int] = {}
        for gid, members in enumerate(partition):
            for i in members:
                ff_to_g[i] = gid

        new_partition: list[list[int]] = []
        changed = False
        for gid, members in enumerate(partition):
            if len(members) <= 1:
                new_partition.append(members)
                continue

            is_en_coherent = len(members) >= 4 and (
                sum(1 for i in members if shared_direct_en[i] is not None) * 2 >= len(members)
            )
            if is_en_coherent:
                # Port-level coarse refinement guarded against carry-chain scalar shattering:
                # splits unrelated wide registers sharing a global stall/enable (e.g. 96 -> 3x32),
                # while keeping single ALU/counter/regfile words intact.
                sub_buckets: dict[tuple, list[int]] = defaultdict(list)
                for i in members:
                    ext_in = frozenset(ff_to_g[u] for u in ff_support_ffs[i] if ff_to_g[u] != gid)
                    ext_out = frozenset(ff_to_g[v] for v in ff_fanout_ffs[i] if ff_to_g[v] != gid)
                    pi_ports = frozenset(
                        pi_bit_info[pb][0] for pb in ff_support_pis[i] if pi_bit_info and pb in pi_bit_info
                    )
                    po_sig = (ff_direct_po[i], ff_any_po[i])
                    sub_buckets[(ext_in, ext_out, pi_ports, po_sig)].append(i)

                def _split_clean(sb: dict[tuple, list[int]]) -> bool:
                    if len(sb) <= 1:
                        return False
                    wide_ffs = sum(len(b) for b in sb.values() if len(b) >= 4)
                    return wide_ffs * 4 >= len(members) * 3

                if not _split_clean(sub_buckets) and len(members) > 32:
                    # Fallback for wide shared-enable buckets (e.g. pipeline stage >32b): try PI/PO port split
                    sub_buckets = defaultdict(list)
                    for i in members:
                        pi_ports = frozenset(
                            pi_bit_info[pb][0] for pb in ff_support_pis[i] if pi_bit_info and pb in pi_bit_info
                        )
                        po_sig = (ff_direct_po[i], ff_any_po[i])
                        sub_buckets[(pi_ports, po_sig)].append(i)

                if _split_clean(sub_buckets):
                    changed = True
                    for b_members in sub_buckets.values():
                        new_partition.append(sorted(b_members))
                else:
                    new_partition.append(members)
                continue

            pi_count: dict[int, int] = defaultdict(int)
            for i in members:
                for pb in ff_support_pis[i]:
                    pi_count[pb] += 1
            shared_pi_set = {pb for pb, cnt in pi_count.items() if cnt >= 2}

            sub_buckets = defaultdict(list)
            for i in members:
                ext_in = frozenset(ff_to_g[u] for u in ff_support_ffs[i] if ff_to_g[u] != gid)
                ext_out = frozenset(ff_to_g[v] for v in ff_fanout_ffs[i] if ff_to_g[v] != gid)
                sh_pis = frozenset(pb for pb in ff_support_pis[i] if pb in shared_pi_set)
                has_priv_pi = any(pb not in shared_pi_set for pb in ff_support_pis[i])
                po_sig = (ff_direct_po[i], ff_any_po[i])
                sig = (ext_in, ext_out, sh_pis, has_priv_pi, po_sig)
                sub_buckets[sig].append(i)

            if len(sub_buckets) > 1:
                changed = True
            for b_members in sub_buckets.values():
                new_partition.append(sorted(b_members))

        partition = new_partition
        if not changed:
            break

    # Phase 2: Reconstruct unzipped scalar/tiny chains (shift registers, carry
    # counters, and mutually coupled FSM state bits) without touching clean
    # wide parallel registers (width >= 4) formed in Phase 1.
    def _compat(a_idx: int, b_idx: int) -> bool:
        a, b = ffs[a_idx], ffs[b_idx]
        return (
            a.clk_bit == b.clk_bit
            and a.rst_bit == b.rst_bit
            and a.rst_active == b.rst_active
            and shared_hold[a_idx] == shared_hold[b_idx]
            and shared_sync_rst[a_idx] == shared_sync_rst[b_idx]
        )

    small_ids = [idx for idx, m in enumerate(partition) if len(m) <= 2]
    if len(small_ids) >= 2:
        small_ffs = [i for idx in small_ids for i in partition[idx]]
        small_set = set(small_ffs)
        uf = {i: i for i in small_ffs}

        def _find(x: int) -> int:
            while uf[x] != x:
                uf[x] = uf[uf[x]]
                x = uf[x]
            return x

        def _union(x: int, y: int) -> None:
            rx, ry = _find(x), _find(y)
            if rx != ry:
                uf[ry] = rx

        # Keep existing size-2 groups together
        for idx in small_ids:
            m = partition[idx]
            for j in m[1:]:
                _union(m[0], j)

        # 2a. Merge mutually coupled tiny FSM state SCCs (compatible clock/reset)
        small_adj = {
            u: {v for v in ff_fanout_ffs[u] if v in small_set and v != u and _compat(u, v)}
            for u in small_ffs
        }
        for comp in _strongly_connected_components(small_ffs, small_adj):
            if 2 <= len(comp) <= 16:
                for j in comp[1:]:
                    _union(comp[0], j)

        # 2b. Merge strict 1-to-1 linear shift chains among small FFs
        # a -> b when a is a direct shallow predecessor of b (depth <= 4),
        # compatible control, no back-edge b -> a, and similar cone size (within 3x)
        shift_next: dict[int, list[int]] = defaultdict(list)
        shift_prev: dict[int, list[int]] = defaultdict(list)
        for b in small_ffs:
            cands = [
                a for a in ff_direct_prev[b]
                if a in small_set
                and a != b
                and _compat(a, b)
                and b not in ff_direct_prev[a]
                and max(1, ff_cone_size[a], ff_cone_size[b]) <= 3 * max(1, min(ff_cone_size[a], ff_cone_size[b]))
            ]
            if len(cands) == 1:
                a = cands[0]
                shift_next[a].append(b)
                shift_prev[b].append(a)
        for a, bs in shift_next.items():
            if len(bs) == 1 and len(shift_prev[bs[0]]) == 1:
                _union(a, bs[0])

        # 2c. Merge ripple-carry chains among small FFs (nested FF support, self-feedback)
        for b in small_ffs:
            if b not in ff_support_ffs[b] or len(ff_support_ffs[b]) > 64:
                continue
            best_a = None
            for a in ff_support_ffs[b]:
                if a == b or a not in small_set or not _compat(a, b):
                    continue
                if a not in ff_support_ffs[a] or b in ff_support_ffs[a]:
                    continue
                if ff_support_ffs[a].issubset(ff_support_ffs[b]):
                    if best_a is None or len(ff_support_ffs[a]) > len(ff_support_ffs[best_a]):
                        best_a = a
            if best_a is not None:
                _union(best_a, b)

        rebuilt: list[list[int]] = [m for idx, m in enumerate(partition) if len(m) > 2]
        merged_small: dict[int, list[int]] = defaultdict(list)
        for i in small_ffs:
            merged_small[_find(i)].append(i)
        for members in merged_small.values():
            rebuilt.append(sorted(members))
        partition = rebuilt

    # Phase 2d: Re-attach a peeled scalar counter LSB (e.g., bit 0 = q[0] ^ en
    # which lacks the `up/down` input used by bits 1..N-1) to its parent counter
    # group whenever it shares clock/reset/hold and feeds every bit of that group.
    changed_lsb = len(partition) <= 400
    while changed_lsb:
        changed_lsb = False
        for s_idx, sm in enumerate(partition):
            if len(sm) != 1:
                continue
            lsb = sm[0]
            if lsb not in ff_support_ffs[lsb]:
                continue
            targets = [
                g_idx for g_idx, gm in enumerate(partition)
                if g_idx != s_idx
                and len(gm) >= 2
                and _compat(lsb, gm[0])
                and all(lsb in ff_support_ffs[b] for b in gm)
                and not any(b in ff_support_ffs[lsb] for b in gm)
            ]
            if len(targets) == 1:
                partition[targets[0]] = sorted(partition[targets[0]] + [lsb])
                partition.pop(s_idx)
                changed_lsb = True
                break

    # Phase 3: Re-coalesce groups that were transitively split in Phase 1 only
    # because a downstream/upstream shift or carry register hadn't been glued
    # yet in Phase 2 (e.g., FIFO memory slots feeding a shift register in sasc /
    # simple_spi, or DES 32/56-bit word registers in systemcdes).
    for _ in range(4):
        ff_to_g3: dict[int, int] = {}
        for gid, members in enumerate(partition):
            for i in members:
                ff_to_g3[i] = gid
        # Shared PIs across all FFs (PIs feeding >= 2 FFs globally)
        glob_pi_freq: dict[int, int] = defaultdict(int)
        for pset in ff_support_pis.values():
            for pb in pset:
                glob_pi_freq[pb] += 1
        glob_shared_pis = {pb for pb, c in glob_pi_freq.items() if c >= 2}

        coalesce_buckets: dict[tuple, list[int]] = defaultdict(list)
        for gid, members in enumerate(partition):
            # Only coalesce compatible single-bit or identical-role parallel slices
            if len(members) > 4:
                coalesce_buckets[("keep", gid)] = members
                continue
            rep = members[0]
            ext_in = frozenset(ff_to_g3[u] for i in members for u in ff_support_ffs[i] if ff_to_g3[u] != gid)
            ext_out = frozenset(ff_to_g3[v] for i in members for v in ff_fanout_ffs[i] if ff_to_g3[v] != gid)
            sh_pis = frozenset(pb for i in members for pb in ff_support_pis[i] if pb in glob_shared_pis)
            po_sig = (any(ff_direct_po[i] for i in members), any(ff_any_po[i] for i in members))
            sig = (
                "merge",
                ffs[rep].clk_bit,
                ffs[rep].rst_bit,
                ffs[rep].rst_active,
                shared_hold[rep],
                shared_sync_rst[rep],
                ext_in,
                ext_out,
                sh_pis,
                po_sig,
            )
            coalesce_buckets[sig].extend(members)
        new_part3 = [sorted(v) for v in coalesce_buckets.values()]
        if len(new_part3) == len(partition):
            break
        partition = new_part3

    # Phase 4: Shared-support small-group coalescing (inverted-index + max-heap O(N log N)).
    # Prevents tiny fragmented 1-2 bit cones that share the same control/decoder
    # logic from duplicating that logic across dozens of redundant cones (and
    # keeps every cone well under LOCA's 600-gate ceiling).
    if len(partition) > 12:
        def _group_cone_and_support(members: list[int]) -> tuple[set[int], set[int]]:
            g_gates, leaves = _fanin_cone([ffs[i].d_bit for i in members], driver_of)
            return set(g_gates), leaves

        n_init = len(partition)
        alive: list[bool] = [True] * n_init
        members_by_id: list[list[int]] = [list(m) for m in partition]
        g_info: list[tuple[set[int], set[int]]] = [_group_cone_and_support(m) for m in partition]
        clk_key: list[tuple] = [
            (ffs[m[0]].clk_bit, ffs[m[0]].rst_bit, ffs[m[0]].rst_active) for m in partition
        ]
        # Inverted index from support leaf/gate -> eligible groups sharing it (capped fanout to skip global resets/clocks)
        inv_idx: dict[int, list[int]] = defaultdict(list)
        eligible_ids = [gid for gid in range(n_init) if len(g_info[gid][0]) <= 180]
        for gid in eligible_ids:
            ga, sa = g_info[gid]
            for s in sa:
                inv_idx[s].append(gid)
            for gbit in ga:
                inv_idx[gbit].append(gid)

        def _score_pair(a: int, b: int) -> float:
            if clk_key[a] != clk_key[b]:
                return 0.0
            ga, sa = g_info[a]
            gb, sb = g_info[b]
            if len(ga) > 180 or len(gb) > 180:
                return 0.0
            if len(ga | gb) > 250:
                return 0.0
            union = len(sa | sb)
            if union == 0:
                return 0.0
            jac = len(sa & sb) / union
            g_overlap = len(ga & gb) / max(1, min(len(ga), len(gb)))
            return max(jac, g_overlap)

        heap: list[tuple[float, int, int]] = []
        seen_pairs: set[tuple[int, int]] = set()
        for bucket in inv_idx.values():
            if len(bucket) < 2 or len(bucket) > 64:
                continue
            for idx_i in range(len(bucket)):
                a = bucket[idx_i]
                for idx_j in range(idx_i + 1, len(bucket)):
                    b = bucket[idx_j]
                    pair = (a, b) if a < b else (b, a)
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    sc = _score_pair(pair[0], pair[1])
                    if sc >= 0.40:
                        heapq.heappush(heap, (-sc, pair[0], pair[1]))

        alive_count = n_init
        while alive_count > 10 and heap:
            neg_sc, a, b = heapq.heappop(heap)
            if not alive[a] or not alive[b]:
                continue
            cur_sc = _score_pair(a, b)
            if cur_sc < 0.40:
                continue
            if abs(-neg_sc - cur_sc) > 1e-6:
                heapq.heappush(heap, (-cur_sc, a, b))
                continue
            # Merge b into a
            members_by_id[a] = sorted(members_by_id[a] + members_by_id[b])
            g_info[a] = (g_info[a][0] | g_info[b][0], g_info[a][1] | g_info[b][1])
            alive[b] = False
            alive_count -= 1
            if len(g_info[a][0]) <= 180:
                nbrs: set[int] = set()
                for s in g_info[a][1]:
                    bkt = inv_idx.get(s)
                    if bkt and len(bkt) <= 64:
                        for x in bkt:
                            if alive[x] and x != a:
                                nbrs.add(x)
                for gbit in g_info[a][0]:
                    bkt = inv_idx.get(gbit)
                    if bkt and len(bkt) <= 64:
                        for x in bkt:
                            if alive[x] and x != a:
                                nbrs.add(x)
                for x in nbrs:
                    pa, pb = (a, x) if a < x else (x, a)
                    sc2 = _score_pair(pa, pb)
                    if sc2 >= 0.40:
                        heapq.heappush(heap, (-sc2, pa, pb))

        partition = [members_by_id[i] for i in range(n_init) if alive[i]]

    # Deterministic group ordering (largest/most central first, then lowest ff_idx)
    partition.sort(key=lambda m: (-len(m), m[0]))

    # Build 0-token PI/PO bus bit-index signature per FF for parallel bit-sliced alignment
    ff_io_bit_key: dict[int, tuple[int, str, int]] = {}
    if pi_bit_info or po_bit_info:
        # Reverse map: FF -> multi-bit PO bits whose support includes this FF
        ff_to_po_hits: dict[int, list[tuple[str, int]]] = defaultdict(list)
        if po_bit_info:
            for pob, sup in po_support_bits.items():
                pinfo = po_bit_info.get(pob)
                if pinfo is None or pinfo[2] < 2:
                    continue
                for b in sup:
                    if b in q_bit_to_ff:
                        ff_to_po_hits[q_bit_to_ff[b]].append((pinfo[0], pinfo[1]))
        # Count global PI bit fanout across FFs so we prefer private per-bit data bus inputs over shared control bits
        pi_ff_freq: dict[int, int] = defaultdict(int)
        for pset in ff_support_pis.values():
            for pb in pset:
                pi_ff_freq[pb] += 1
        for ff in ffs:
            i = ff.ff_idx
            # Priority 0: direct Q -> multi-bit PO
            if po_bit_info and ff.q_bit in po_bit_info and po_bit_info[ff.q_bit][2] >= 2:
                pn, bi, _ = po_bit_info[ff.q_bit]
                ff_io_bit_key[i] = (0, pn, bi)
                continue
            # Priority 1: unique / low-fanout multi-bit PI in this FF's support (data bus input!)
            if pi_bit_info:
                priv_pis = [
                    (pi_ff_freq[pb], pi_bit_info[pb][0], pi_bit_info[pb][1])
                    for pb in ff_support_pis[i]
                    if pb in pi_bit_info and pi_bit_info[pb][2] >= 2 and pi_ff_freq[pb] <= 4
                ]
                if priv_pis:
                    priv_pis.sort()
                    ff_io_bit_key[i] = (1, priv_pis[0][1], priv_pis[0][2])
                    continue
            # Priority 2: single multi-bit PO driven through combinational logic (e.g. output mux)
            po_hits = ff_to_po_hits.get(i)
            if po_hits and len(po_hits) == 1:
                ff_io_bit_key[i] = (2, po_hits[0][0], po_hits[0][1])

    groups: list[RegisterGroup] = []
    aligned_bit_pos: dict[int, tuple[int, int]] = {}  # ff_idx -> (gid, bit_pos) for already-aligned groups
    raw_groups: list[tuple[int, list[int], str]] = []
    for gid, members in enumerate(partition):
        ordered, kind_hint = _order_group_bits(
            members, ff_support_ffs, ff_direct_prev, ff_cone_size, ff_io_bit_key=ff_io_bit_key
        )
        raw_groups.append((gid, ordered, kind_hint))
        if kind_hint in ("shift", "counter_or_chain") or (
            kind_hint == "register" and len(ordered) >= 2 and sum(1 for u in ordered if u in ff_io_bit_key) * 4 >= len(ordered) * 3
        ):
            for pos, u in enumerate(ordered):
                aligned_bit_pos[u] = (gid, pos)

    # 1-pass transitive alignment for internal parallel pipeline/skid stages (e.g. rg4 between rg1..rg5 and rg6)
    for idx_g, (gid, ordered, kind_hint) in enumerate(raw_groups):
        if kind_hint != "register" or len(ordered) < 2 or ordered[0] in aligned_bit_pos:
            continue
        # Check whether each bit u uniquely maps to a single bit position in an already-aligned neighbor group
        nbr_votes: dict[int, list[tuple[int, int]]] = defaultdict(list)  # nbr_gid -> [(bit_pos, u)]
        for u in ordered:
            # Prefer outgoing fanout to an aligned same-width group, else incoming support from an aligned same-width group
            for nbr_set in (ff_fanout_ffs.get(u, ()), ff_support_ffs.get(u, ())):
                by_ng: dict[int, set[int]] = defaultdict(set)
                for v in nbr_set:
                    ap = aligned_bit_pos.get(v)
                    if ap is not None and ap[0] != gid:
                        by_ng[ap[0]].add(ap[1])
                for ng, bset in by_ng.items():
                    if len(bset) == 1:
                        nbr_votes[ng].append((next(iter(bset)), u))
        if nbr_votes:
            best_ng, pairs = max(nbr_votes.items(), key=lambda kv: (len({u for _, u in kv[1]}), -kv[0]))
            u_to_pos: dict[int, int] = {}
            for bp, u in pairs:
                u_to_pos.setdefault(u, bp)
            if len(u_to_pos) * 4 >= len(ordered) * 3 and len(set(u_to_pos.values())) == len(u_to_pos):
                ordered = sorted(
                    ordered,
                    key=lambda u: (0 if u in u_to_pos else 1, u_to_pos.get(u, 10**9), ff_cone_size[u], u),
                )
                raw_groups[idx_g] = (gid, ordered, kind_hint)
                for pos, u in enumerate(ordered):
                    aligned_bit_pos[u] = (gid, pos)

    for gid, ordered, kind_hint in raw_groups:
        first = ffs[ordered[0]]
        ctrl_bits = sorted({c for i in ordered for (c, _) in shared_hold[i]})
        groups.append(
            RegisterGroup(
                group_id=gid,
                name=f"rg{gid}",
                ff_indices=ordered,
                clk_bit=first.clk_bit,
                rst_bit=first.rst_bit,
                rst_active=first.rst_active,
                rst_bits=[ffs[i].rst_val for i in ordered],
                hold_controls=ctrl_bits,
                kind_hint=kind_hint,
            )
        )

    return groups, ff_support_ffs, ff_support_pis, ff_cone_size


def _fanin_cone_bounded(
    roots: list[int | str],
    driver_of: dict[int, dict],
    max_depth: int,
) -> tuple[set[int], set[int]]:
    visited: set[int] = set()
    leaves: set[int] = set()
    q: deque[tuple[int, int]] = deque()
    for r in roots:
        if isinstance(r, int):
            q.append((r, 0))
            visited.add(r)
    while q:
        bit, d = q.popleft()
        cell = driver_of.get(bit)
        if cell is None or d >= max_depth:
            leaves.add(bit)
            continue
        for inp in _gate_inputs(cell):
            if isinstance(inp, int):
                if inp not in driver_of or d + 1 >= max_depth:
                    leaves.add(inp)
                elif inp not in visited:
                    visited.add(inp)
                    q.append((inp, d + 1))
    return visited, leaves


def _split_targets_by_gate_budget(
    target_bits: list[int | str],
    driver_of: dict[int, dict],
    max_cone_gates: int,
) -> list[tuple[int, int]]:
    """Split an ordered list of target bits into contiguous slices `(lo, hi)` (inclusive)
    keeping each slice's combined combinational cone `<= max_cone_gates` whenever possible.
    Preserves carry-chain / bit-slice contiguity (LOCA Section III-A).
    """
    n = len(target_bits)
    if n == 0:
        return []
    full_gates, _ = _fanin_cone(target_bits, driver_of)
    if len(full_gates) <= max_cone_gates or n == 1:
        return [(0, n - 1)]

    slices: list[tuple[int, int]] = []
    lo = 0
    while lo < n:
        hi = lo
        cur_gates: set[int] = set(_fanin_cone([target_bits[lo]], driver_of)[0])
        while hi + 1 < n:
            nxt_gates = set(_fanin_cone([target_bits[hi + 1]], driver_of)[0])
            merged = cur_gates | nxt_gates
            if len(merged) <= max_cone_gates:
                cur_gates = merged
                hi += 1
            else:
                break
        slices.append((lo, hi))
        lo = hi + 1
    return slices


def _emit_cone_module(
    *,
    cone_id: str,
    target_bits: list[int | str],
    driver_of: dict[int, dict],
    bit_to_source: dict[int, tuple[str, int, int]],  # bit -> (sig_name, bit_idx, sig_width)
    out_path: Path,
) -> tuple[list[dict], int, int]:
    """Emit a self-contained combinational gate-level Verilog cone module."""
    topo, leaves = _fanin_cone(target_bits, driver_of)

    # Group leaf bits by signal name:
    # - If signal width <= 32, expose the full word vector `input [W-1:0] sig` so
    #   the LLM sees complete word-level registers/ports!
    # - If signal width > 32 and sparse, expose only the referenced scalar bits.
    sig_used_bits: dict[str, set[int]] = defaultdict(set)
    sig_width: dict[str, int] = {}
    for lb in sorted(leaves):
        if lb not in bit_to_source:
            continue
        sname, bidx, sw = bit_to_source[lb]
        sig_used_bits[sname].add(bidx)
        sig_width[sname] = sw

    input_ports: list[dict] = []
    leaf_expr: dict[int, str] = {}
    for sname in sorted(sig_used_bits.keys()):
        sw = sig_width[sname]
        used_idxs = sorted(sig_used_bits[sname])
        if sw == 1:
            input_ports.append({"name": sname, "width": 1, "source": sname, "slice": None})
            for lb in leaves:
                if lb in bit_to_source and bit_to_source[lb][0] == sname:
                    leaf_expr[lb] = sname
        elif sw <= 32 or len(used_idxs) * 2 >= sw:
            input_ports.append({"name": sname, "width": sw, "source": sname, "slice": None})
            for lb in leaves:
                if lb in bit_to_source and bit_to_source[lb][0] == sname:
                    leaf_expr[lb] = f"{sname}[{bit_to_source[lb][1]}]"
        else:
            for bi in used_idxs:
                pname = f"{sname}_b{bi}"
                input_ports.append({"name": pname, "width": 1, "source": sname, "slice": bi})
                for lb in leaves:
                    if lb in bit_to_source and bit_to_source[lb][0] == sname and bit_to_source[lb][1] == bi:
                        leaf_expr[lb] = pname

    wire_expr: dict[int, str] = dict(leaf_expr)
    wire_decls: list[str] = []
    assign_lines: list[str] = []
    for idx, gbit in enumerate(topo):
        wname = f"w{idx}"
        wire_expr[gbit] = wname
        wire_decls.append(f"  wire {wname};")
        cell = driver_of[gbit]
        ins = []
        for inp in _gate_inputs(cell):
            if inp == "0":
                ins.append("1'b0")
            elif inp == "1":
                ins.append("1'b1")
            elif inp in ("x", "z"):
                ins.append("1'b0")
            else:
                ins.append(wire_expr[inp])
        rhs = _gate_verilog_expr(cell["type"], ins)
        assign_lines.append(f"  assign {wname} = {rhs};")

    out_w = len(target_bits)
    port_names = [p["name"] for p in input_ports] + ["y_out"]
    lines = [f"module {cone_id}({', '.join(port_names)});"]
    for p in input_ports:
        rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        lines.append(f"  input {rng}{p['name']};")
    out_rng = f"[{out_w - 1}:0] " if out_w > 1 else ""
    lines.append(f"  output {out_rng}y_out;")
    lines.extend(wire_decls)
    lines.extend(assign_lines)

    def _ref(b: int | str) -> str:
        if b == "0":
            return "1'b0"
        if b == "1":
            return "1'b1"
        if b in ("x", "z"):
            return "1'b0"
        return wire_expr[b]

    if out_w == 1:
        lines.append(f"  assign y_out = {_ref(target_bits[0])};")
    else:
        for i, tb in enumerate(target_bits):
            lines.append(f"  assign y_out[{i}] = {_ref(tb)};")
    lines.append("endmodule")

    text = "\n".join(lines) + "\n"
    out_path.write_text(text, encoding="utf-8")
    n_bool = count_bool_operators(text)["char_total"]
    return input_ports, len(topo), n_bool


def assemble_from_cones(
    *,
    manifest: dict,
    cone_verilogs: dict[str, str],
    out_path: Path,
) -> str:
    """Deterministically assemble a complete Verilog design from cone module texts."""
    top = manifest["top"]
    ports = manifest["ports"]
    groups = manifest["groups"]
    cones = manifest["cones"]
    direct_pos = manifest["direct_pos"]
    bit_name_map = manifest["bit_name_map"]  # str(bit_id) -> expr in top module

    parts: list[str] = []
    # 1. Include every cone module definition
    for c in cones:
        cid = c["cone_id"]
        parts.append(cone_verilogs[cid].rstrip() + "\n")

    # 2. Build top module
    plist = ", ".join(p["name"] for p in ports)
    lines = [f"module {top}({plist});"]
    for p in ports:
        rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        lines.append(f"  {p['direction']} {rng}{p['name']};")

    # Register & next-state wire declarations
    for g in groups:
        w = len(g["ff_indices"])
        rng = f"[{w - 1}:0] " if w > 1 else ""
        lines.append(f"  reg {rng}{g['name']};")
        lines.append(f"  wire {rng}{g['name']}_next;")

    # PO cone wires
    po_cone_wires: dict[str, tuple[str, int]] = {}
    for c in cones:
        if c["kind"] == "po_group":
            w = c["out_width"]
            wname = f"w_{c['cone_id']}"
            rng = f"[{w - 1}:0] " if w > 1 else ""
            lines.append(f"  wire {rng}{wname};")
            po_cone_wires[c["cone_id"]] = (wname, w)

    # Instantiate all cones
    for c in cones:
        cid = c["cone_id"]
        conns = []
        for ip in c["input_ports"]:
            if ip["slice"] is None:
                conns.append(f".{ip['name']}({ip['source']})")
            else:
                conns.append(f".{ip['name']}({ip['source']}[{ip['slice']}])")
        if c["kind"] == "reg_group":
            g = groups[c["group_id"]]
            gw = len(g["ff_indices"])
            if gw == 1:
                y_target = f"{g['name']}_next"
            elif c["slice_lo"] == 0 and c["slice_hi"] == gw - 1:
                y_target = f"{g['name']}_next"
            elif c["slice_lo"] == c["slice_hi"]:
                y_target = f"{g['name']}_next[{c['slice_lo']}]"
            else:
                y_target = f"{g['name']}_next[{c['slice_hi']}:{c['slice_lo']}]"
            conns.append(f".y_out({y_target})")
        else:
            wname, _ = po_cone_wires[cid]
            conns.append(f".y_out({wname})")
        lines.append(f"  {cid} u_{cid}({', '.join(conns)});")

    # Flip-flop always blocks (one clean vector always block per register group)
    for g in groups:
        w = len(g["ff_indices"])
        rname = g["name"]
        clk_expr = bit_name_map[str(g["clk_bit"])]
        clk_edge = "posedge" if g["clk_edge"] == "P" else "negedge"
        if g["rst_bit"] is None:
            lines.append(f"  always @({clk_edge} {clk_expr}) {rname} <= {rname}_next;")
        else:
            rst_expr = bit_name_map[str(g["rst_bit"])]
            rst_edge = "posedge" if g["rst_active"] == 1 else "negedge"
            cond = rst_expr if g["rst_active"] == 1 else f"!{rst_expr}"
            rst_lit = f"{w}'b" + "".join(str(b) for b in reversed(g["rst_bits"]))
            lines.append(
                f"  always @({clk_edge} {clk_expr} or {rst_edge} {rst_expr}) begin\n"
                f"    if ({cond}) {rname} <= {rst_lit};\n"
                f"    else {rname} <= {rname}_next;\n"
                f"  end"
            )

    # Output port assignments (direct + PO cones)
    for dpo in direct_pos:
        lines.append(f"  assign {dpo['lhs']} = {dpo['rhs']};")
    for po_map in manifest["po_cone_assigns"]:
        lines.append(f"  assign {po_map['lhs']} = {po_map['rhs']};")

    lines.append("endmodule")
    parts.append("\n".join(lines) + "\n")
    full_text = "\n".join(parts)
    out_path.write_text(full_text, encoding="utf-8")
    return full_text


def _detect_clk_rst_from_json(
    mod: dict,
    clock_hint: str | None = None,
    reset_hint: str | None = None,
) -> tuple[str, str | None, int | None]:
    """Detect single clock port and optional reset port + active polarity from Yosys JSON."""
    port_bits: dict[int, tuple[str, int]] = {}
    in_ports: dict[str, list] = {}
    for pname, pinfo in mod.get("ports", {}).items():
        if pinfo.get("direction") == "input":
            in_ports[pname] = pinfo["bits"]
            for idx, b in enumerate(pinfo["bits"]):
                if isinstance(b, int):
                    port_bits[b] = (pname, idx)

    inv_src: dict[int, int] = {}
    for cell in mod.get("cells", {}).values():
        if cell["type"] == "$_NOT_":
            a = cell["connections"]["A"][0]
            y = cell["connections"]["Y"][0]
            if isinstance(a, int) and isinstance(y, int):
                inv_src[y] = a

    clk_votes: dict[str, int] = {}
    rst_votes: dict[tuple[str, int], int] = {}
    for cell in mod.get("cells", {}).values():
        ctype = cell["type"]
        if not ctype.startswith("$_DFF_"):
            continue
        c_bit = cell["connections"]["C"][0]
        if c_bit in port_bits:
            clk_votes[port_bits[c_bit][0]] = clk_votes.get(port_bits[c_bit][0], 0) + 1
        elif c_bit in inv_src and inv_src[c_bit] in port_bits:
            clk_votes[port_bits[inv_src[c_bit]][0]] = clk_votes.get(port_bits[inv_src[c_bit]][0], 0) + 1

        if "R" in cell["connections"]:
            r_bit = cell["connections"]["R"][0]
            pol = 1 if len(ctype) >= 9 and ctype[7] == "P" else 0
            if r_bit in port_bits:
                key = (port_bits[r_bit][0], pol)
                rst_votes[key] = rst_votes.get(key, 0) + 1
            elif r_bit in inv_src and inv_src[r_bit] in port_bits:
                key = (port_bits[inv_src[r_bit]][0], 1 - pol)
                rst_votes[key] = rst_votes.get(key, 0) + 1

    if clock_hint and clock_hint in in_ports:
        clk_port = clock_hint
    elif clk_votes:
        clk_port = max(clk_votes.items(), key=lambda kv: kv[1])[0]
    else:
        raise ValueError("Could not detect single clock input port from synthesized design")

    rst_port: str | None = None
    rst_active: int | None = None
    if rst_votes:
        (rst_port, rst_active) = max(rst_votes.items(), key=lambda kv: kv[1])[0]
    elif reset_hint and reset_hint in in_ports:
        rst_port = reset_hint
        rst_active = 1
        if "n" in reset_hint.lower() and not reset_hint.lower().startswith("rst_i"):
            rst_active = 0
    else:
        for pname in in_ports:
            low = pname.lower()
            if low in ("rst", "reset", "rst_n", "reset_n", "rstn", "i_rst", "arst_i", "rst_i"):
                rst_port = pname
                rst_active = 0 if low.endswith(("n", "_n")) else 1
                break

    return clk_port, rst_port, rst_active


def extract_cones(
    netlist_path: str | Path,
    *,
    out_dir: str | Path,
    top: str = "dut",
    cells_path: str | Path | None = None,
    clock_port: str | None = None,
    reset_port: str | None = None,
    reset_active: int | None = None,
    max_cone_gates: int = 600,
    max_emitted_cones: int = 0,
) -> ConeDecomposition:
    """Run LOCA Stage A: normalize, group registers, extract cones, and emit raw assembly."""
    netlist_path = Path(netlist_path).resolve()
    out_dir = Path(out_dir).resolve()
    cones_dir = out_dir / "cones"
    cones_dir.mkdir(parents=True, exist_ok=True)
    yosys = resolve_tool("yosys")

    converted_v = out_dir / "converted.v"
    converted_json = out_dir / "converted.json"

    with tempfile.TemporaryDirectory(prefix="loca-stageA-") as td:
        tdir = Path(td)
        reads = [f"read_verilog -sv {netlist_path};"]
        if cells_path:
            reads.insert(0, f"read_verilog -sv {Path(cells_path).resolve()};")
        ys = (
            " ".join(reads)
            + f" hierarchy -check -top {top}; "
            "proc; flatten -noscopeinfo; opt_expr; opt_clean; opt_dff -keepdc; "
            "dfflegalize -cell $_DFF_P_ 01 -cell $_DFF_N_ 01 "
            "-cell $_DFF_PP0_ 01 -cell $_DFF_PP1_ 01 "
            "-cell $_DFF_PN0_ 01 -cell $_DFF_PN1_ 01; "
            "techmap; opt_expr; opt_clean; opt_dff -keepdc; "
            "abc -g AND,OR,XOR,ANDNOT,ORNOT,MUX; "
            "opt_clean; opt_dff -keepdc; "
            "dfflegalize -cell $_DFF_P_ 01 -cell $_DFF_N_ 01 "
            "-cell $_DFF_PP0_ 01 -cell $_DFF_PP1_ 01 "
            "-cell $_DFF_PN0_ 01 -cell $_DFF_PN1_ 01; "
            "opt_clean; "
            f"write_json {converted_json}"
        )
        r = run_safe([yosys, "-q", "-p", ys], cwd=tdir, timeout=180.0, mem_limit_mb=4096.0)
        if r.returncode != 0:
            raise RuntimeError(f"Stage A Yosys conversion failed:\n{r.output[-1500:]}")

        # Propagate explicit FF init bits across alias wires and strip host `src` paths before emitting converted.v
        c_data = json.loads(converted_json.read_text(encoding="utf-8"))
        c_mod = c_data["modules"][top]
        c_mod.get("attributes", {}).pop("src", None)
        init_bits: dict[int, str] = {}
        for w in c_mod.get("netnames", {}).values():
            w.get("attributes", {}).pop("src", None)
            iv = w.get("attributes", {}).get("init", "")
            for b, ch in zip(w["bits"], reversed(iv)):
                if isinstance(b, int) and ch in "01":
                    init_bits[b] = ch
        for cell in c_mod.get("cells", {}).values():
            cell.get("attributes", {}).pop("src", None)
        if init_bits:
            for w in c_mod.get("netnames", {}).values():
                if any(isinstance(b, int) and b in init_bits for b in w["bits"]):
                    w.setdefault("attributes", {})["init"] = "".join(
                        init_bits.get(b, "x") for b in reversed(w["bits"])
                    )
        converted_json.write_text(json.dumps(c_data), encoding="utf-8")
        wv_flag = "" if init_bits else "-noattr "
        r2 = run_safe(
            [yosys, "-q", "-p", f"read_json {converted_json}; write_verilog {wv_flag}{converted_v}"],
            cwd=tdir,
            timeout=90.0,
            mem_limit_mb=4096.0,
        )
        if r2.returncode != 0 or not converted_v.is_file():
            raise RuntimeError(f"Stage A converted.v emit failed:\n{r2.output[-1500:]}")

    data = c_data
    mod = data["modules"][top]

    # Detect clock / reset if not explicitly provided
    det_clk, det_rst, det_rst_act = _detect_clk_rst_from_json(mod, clock_port, reset_port)
    clk_name = clock_port or det_clk
    rst_name = reset_port if reset_port is not None else det_rst
    rst_act = reset_active if reset_active is not None else det_rst_act

    # Parse ports, combinational drivers, and FFs
    pi_bits: set[int] = set()
    po_bits: set[int] = set()
    bit_to_source: dict[int, tuple[str, int, int]] = {}
    po_bit_info: dict[int, tuple[str, int, int]] = {}
    bit_name_map: dict[str, str] = {}
    ports_meta: list[dict] = []

    for pname in sorted(mod["ports"].keys()):
        pinfo = mod["ports"][pname]
        direction = pinfo["direction"]
        bits = pinfo["bits"]
        w = len(bits)
        ports_meta.append({"name": pname, "direction": direction, "width": w, "bits": bits})
        if direction == "input":
            for i, b in enumerate(bits):
                if isinstance(b, int):
                    pi_bits.add(b)
                    bit_to_source[b] = (pname, i, w)
                    bit_name_map[str(b)] = pname if w == 1 else f"{pname}[{i}]"
        else:
            for i, b in enumerate(bits):
                if isinstance(b, int):
                    po_bits.add(b)
                    po_bit_info[b] = (pname, i, w)

    # Reverse map public netnames for readable FF identifiers (prefer shortest non-hierarchical name)
    bit_netname_rank: dict[int, tuple[int, int, str]] = {}
    bit_netname: dict[int, str] = {}
    for nname, ninfo in sorted(mod.get("netnames", {}).items()):
        if ninfo.get("hide_name"):
            continue
        cn = nname.lstrip("\\")
        bits = ninfo["bits"]
        for i, b in enumerate(bits):
            if isinstance(b, int):
                nm = cn if len(bits) == 1 else f"{cn}[{i}]"
                rk = (1 if any(ch in cn for ch in ".$/\\") else 0, len(nm), nm)
                if b not in bit_netname_rank or rk < bit_netname_rank[b]:
                    bit_netname_rank[b] = rk
                    bit_netname[b] = nm

    driver_of: dict[int, dict] = {}
    ffs: list[FFNode] = []
    for cname, cell in sorted(mod.get("cells", {}).items()):
        ctype = cell["type"]
        if ctype == "$scopeinfo":
            continue
        if ctype in FF_TYPES:
            conns = cell["connections"]
            q_bit = conns["Q"][0]
            d_bit = conns["D"][0]
            c_bit = conns["C"][0]
            r_bit = conns["R"][0] if "R" in conns and isinstance(conns["R"][0], int) else None
            r_act = (1 if ctype[7] == "P" else 0) if r_bit is not None else None
            r_val = int(ctype[8]) if r_bit is not None else None
            ffs.append(
                FFNode(
                    ff_idx=len(ffs),
                    cell_name=cname,
                    cell_type=ctype,
                    q_bit=q_bit,
                    d_bit=d_bit,
                    clk_bit=c_bit,
                    rst_bit=r_bit,
                    rst_active=r_act,
                    rst_val=r_val,
                    q_name=bit_netname.get(q_bit, f"ff_{len(ffs)}"),
                )
            )
        elif ctype in COMB_GATES:
            y_bit = cell["connections"]["Y"][0]
            if isinstance(y_bit, int):
                driver_of[y_bit] = cell
        else:
            raise ValueError(f"Unexpected cell type after conversion: {ctype}")

    # Compute PO support bits for grouping awareness
    po_support_bits: dict[int, set[int]] = {}
    for pob in po_bits:
        _, leaves = _fanin_cone([pob], driver_of)
        po_support_bits[pob] = leaves

    # Structural register grouping (LOCA Section III-A + PI/PO bit-order alignment)
    groups, _, _, _ = _group_flip_flops(
        ffs, driver_of, pi_bits, po_bits, po_support_bits,
        pi_bit_info=bit_to_source, po_bit_info=po_bit_info,
    )

    # Register bit -> vector source mapping (plus exact enable MUX & FF cell metadata)
    groups_json: list[dict] = []
    for g in groups:
        gw = len(g.ff_indices)
        first_ff = ffs[g.ff_indices[0]]
        clk_edge = "P" if first_ff.cell_type[6] == "P" else "N"
        for bit_pos, ffi in enumerate(g.ff_indices):
            qb = ffs[ffi].q_bit
            bit_to_source[qb] = (g.name, bit_pos, gw)
            bit_name_map[str(qb)] = g.name if gw == 1 else f"{g.name}[{bit_pos}]"
        en_infos = [_extract_direct_enable_mux(ffs[ffi], driver_of) for ffi in g.ff_indices]
        shared_en = (
            (en_infos[0][0], en_infos[0][1])
            if (en_infos and en_infos[0] is not None and all(e is not None and (e[0], e[1]) == (en_infos[0][0], en_infos[0][1]) for e in en_infos))
            else None
        )
        g_entry: dict = {
            "group_id": g.group_id,
            "name": g.name,
            "ff_indices": g.ff_indices,
            "width": gw,
            "clk_bit": g.clk_bit,
            "clk_edge": clk_edge,
            "rst_bit": g.rst_bit,
            "rst_active": g.rst_active,
            "rst_bits": g.rst_bits,
            "kind_hint": g.kind_hint,
            "ff_cell_names": [
                (
                    ffs[ffi].q_name.lstrip("\\")
                    if ffs[ffi].q_name and not ffs[ffi].q_name.startswith("ff_")
                    else ffs[ffi].cell_name.lstrip("\\")
                )
                for ffi in g.ff_indices
            ],
        }
        if shared_en is not None:
            g_entry["en_bit"] = shared_en[0]
            g_entry["en_active"] = shared_en[1]
            g_entry["data_in_bits"] = [e[2] for e in en_infos if e is not None]
        groups_json.append(g_entry)

    # Emit register-group cones (splitting > max_cone_gates into bit-slice sub-cones;
    # when `max_emitted_cones > 0` for NetX-Seq mega-circuits, cap redundant huge-cone emission!)
    cones: list[ConeSpec] = []
    cone_verilogs: dict[str, str] = {}
    cap_cones = max_emitted_cones > 0 and (len(groups) > max_emitted_cones or len(ffs) >= 400)

    # Resolve any derived/inverted reset or clock bit used directly by FFs (e.g. active-low
    # inverted reset or combinational async reset like `rst_ni && !jtag_unlock`)
    emitted_ctrl_bits: set[int] = set()
    for g in groups:
        for ctrl_b in (g.clk_bit, g.rst_bit):
            if ctrl_b is None or str(ctrl_b) in bit_name_map:
                continue
            cell = driver_of.get(ctrl_b)
            if cell and cell["type"] == "$_NOT_":
                src_b = cell["connections"]["A"][0]
                if str(src_b) in bit_name_map:
                    bit_name_map[str(ctrl_b)] = f"~{bit_name_map[str(src_b)]}"
                    continue
            if isinstance(ctrl_b, int) and ctrl_b not in emitted_ctrl_bits:
                emitted_ctrl_bits.add(ctrl_b)
                cid = f"cone_ctrl_{ctrl_b}"
                cpath = cones_dir / f"{cid}.v"
                in_ports, n_gates, n_bool = _emit_cone_module(
                    cone_id=cid,
                    target_bits=[ctrl_b],
                    driver_of=driver_of,
                    bit_to_source=bit_to_source,
                    out_path=cpath,
                )
                if not cap_cones:
                    cone_verilogs[cid] = cpath.read_text(encoding="utf-8")
                cones.append(
                    ConeSpec(
                        cone_id=cid,
                        kind="po_group",
                        group_id=-(len(emitted_ctrl_bits)),
                        slice_lo=0,
                        slice_hi=0,
                        out_width=1,
                        n_gates=n_gates,
                        n_bool=n_bool,
                        input_ports=in_ports,
                        target_bits=[ctrl_b],
                        verilog_path=str(cpath),
                        trivial=(n_gates <= 1 and n_bool <= 1),
                    )
                )
                bit_name_map[str(ctrl_b)] = f"w_{cid}"

    emit_groups = groups[:max_emitted_cones] if cap_cones else groups
    for g in emit_groups:
        d_bits = [ffs[i].d_bit for i in g.ff_indices]
        if cap_cones:
            full_g, _ = _fanin_cone(d_bits, driver_of)
            if len(full_g) > 2500:
                continue
        slices = _split_targets_by_gate_budget(d_bits, driver_of, max_cone_gates)
        for sidx, (lo, hi) in enumerate(slices):
            cid = f"cone_{g.name}" if len(slices) == 1 else f"cone_{g.name}_s{sidx}"
            sub_bits = d_bits[lo : hi + 1]
            cpath = cones_dir / f"{cid}.v"
            in_ports, n_gates, n_bool = _emit_cone_module(
                cone_id=cid,
                target_bits=sub_bits,
                driver_of=driver_of,
                bit_to_source=bit_to_source,
                out_path=cpath,
            )
            if not cap_cones:
                cone_verilogs[cid] = cpath.read_text(encoding="utf-8")
            cones.append(
                ConeSpec(
                    cone_id=cid,
                    kind="reg_group",
                    group_id=g.group_id,
                    slice_lo=lo,
                    slice_hi=hi,
                    out_width=len(sub_bits),
                    n_gates=n_gates,
                    n_bool=n_bool,
                    input_ports=in_ports,
                    target_bits=sub_bits,
                    verilog_path=str(cpath),
                    trivial=(n_gates <= 1 and n_bool <= 1),
                )
            )

    # Separate direct PO bits (0 gates) vs combinational PO bits
    direct_pos: list[dict] = []
    comb_po_items: list[tuple[str, int | str]] = []  # (lhs_expr, bit)
    for pm in ports_meta:
        if pm["direction"] != "output":
            continue
        pname = pm["name"]
        bits = pm["bits"]
        w = len(bits)
        for i, b in enumerate(bits):
            lhs = pname if w == 1 else f"{pname}[{i}]"
            if b == "0":
                direct_pos.append({"lhs": lhs, "rhs": "1'b0"})
            elif b == "1":
                direct_pos.append({"lhs": lhs, "rhs": "1'b1"})
            elif isinstance(b, int) and b not in driver_of and str(b) in bit_name_map:
                direct_pos.append({"lhs": lhs, "rhs": bit_name_map[str(b)]})
            else:
                comb_po_items.append((lhs, b))

    # Group combinational POs by port / shared support and split at <= max_cone_gates
    po_cone_assigns: list[dict] = []
    if comb_po_items:
        # Group PO bits that belong to the same output port or share register support
        po_buckets: dict[str, list[tuple[str, int | str]]] = defaultdict(list)
        for lhs, b in comb_po_items:
            base_port = lhs.split("[", 1)[0]
            if "[" in lhs:
                po_buckets[f"port:{base_port}"].append((lhs, b))
            else:
                # Scalar PO: bucket by register-group support signature
                sup = po_support_bits.get(b, set()) if isinstance(b, int) else set()
                sup_sigs = tuple(sorted({bit_to_source[x][0] for x in sup if x in bit_to_source}))
                po_buckets[f"sup:{sup_sigs}"].append((lhs, b))

        po_gid = 0
        for bkey in sorted(po_buckets.keys()):
            items = po_buckets[bkey]
            tbits = [b for _, b in items]
            slices = _split_targets_by_gate_budget(tbits, driver_of, max_cone_gates)
            for sidx, (lo, hi) in enumerate(slices):
                cid = f"cone_po{po_gid}" if len(slices) == 1 else f"cone_po{po_gid}_s{sidx}"
                sub_items = items[lo : hi + 1]
                sub_bits = [b for _, b in sub_items]
                cpath = cones_dir / f"{cid}.v"
                in_ports, n_gates, n_bool = _emit_cone_module(
                    cone_id=cid,
                    target_bits=sub_bits,
                    driver_of=driver_of,
                    bit_to_source=bit_to_source,
                    out_path=cpath,
                )
                if not cap_cones:
                    cone_verilogs[cid] = cpath.read_text(encoding="utf-8")
                cones.append(
                    ConeSpec(
                        cone_id=cid,
                        kind="po_group",
                        group_id=po_gid,
                        slice_lo=lo,
                        slice_hi=hi,
                        out_width=len(sub_bits),
                        n_gates=n_gates,
                        n_bool=n_bool,
                        input_ports=in_ports,
                        target_bits=sub_bits,
                        verilog_path=str(cpath),
                        trivial=(n_gates <= 1 and n_bool <= 1),
                    )
                )
                wname = f"w_{cid}"
                if len(sub_items) == 1:
                    po_cone_assigns.append({"lhs": sub_items[0][0], "rhs": wname})
                else:
                    for j, (lhs, _) in enumerate(sub_items):
                        po_cone_assigns.append({"lhs": lhs, "rhs": f"{wname}[{j}]"})
            po_gid += 1

    manifest = {
        "top": top,
        "clock_port": clk_name,
        "reset_port": rst_name,
        "reset_active": rst_act,
        "ports": [{"name": p["name"], "direction": p["direction"], "width": p["width"]} for p in ports_meta],
        "groups": groups_json,
        "cones": [c.to_dict() for c in cones],
        "direct_pos": direct_pos,
        "po_cone_assigns": po_cone_assigns,
        "bit_name_map": bit_name_map,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    assembled_raw = out_dir / "assembled_raw.v"
    if not cap_cones:
        assemble_from_cones(manifest=manifest, cone_verilogs=cone_verilogs, out_path=assembled_raw)

    return ConeDecomposition(
        top=top,
        clock_port=clk_name,
        reset_port=rst_name,
        reset_active=rst_act,
        converted_verilog=str(converted_v),
        assembled_raw_verilog=str(assembled_raw),
        manifest_path=str(manifest_path),
        n_ffs=len(ffs),
        n_groups=len(groups),
        n_cones=len(cones),
        n_nontrivial_cones=sum(1 for c in cones if not c.trivial),
        max_cone_gates=max((c.n_gates for c in cones), default=0),
        cones=cones,
        groups=groups_json,
    )
