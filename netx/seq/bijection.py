"""Sound LCF State-Bijection & Inductive Invariant Kernel (`netx.seq.bijection`).

Implements two sound LCF proof tactics grounded in:
  - Certified Sequential Sweep (Seufert '26): 64-bit word-parallel simulation
    correspondence discovery across arbitrarily many FFs (no FF-count cap).
  - Chockler Incremental FV (FMCAD '11): maximal mutual-inductive subset pruning
    of noisy candidate state correspondences (base + closed 1-step induction).
  - ABC FRAIG/CEC 1-step discharge: handles wide arithmetic cones (multipliers,
    FMAs, ALUs) where pure bit-level SAT budgets time out.
  - Sound Invariant-Strengthened Residual Miter: when only a subset `R_ind` of
    FFs is inductively provable (e.g., unreset FIFO/pipeline payload FFs or a
    re-encoded FSM), substitutes proven `R_ind` into the sequential miter for
    `t >= 1` (`started ? mapped : orig`), collapsing state space before handing
    off to the multi-engine sequential portfolio (`rIC3` / `abc` / `bitwuzla`).

Soundness guarantee:
  Every candidate correspondence (whether from simulation or an untrusted
  `state_map.json`) is treated as strictly untrusted and must pass:
    1. Base check: after 1 reset cycle from ANY legal power-on state (honoring
       explicit `.INIT(0/1)` and leaving `INIT=x` completely unconstrained).
    2. Inductive step check: assuming `R_ind(Q)` at cycle `t` with ALL primary
       inputs (including `rst`) free, `R_ind(D)` holds at cycle `t+1`.
    3. Output equivalence: either `R_ind(Q) => !diff(Q, PI)` combinationally
       (instant `SEQ_BIJECTION_IND`), or via sound `R_ind`-strengthened residual
       sequential verification (`SEQ_NONINTERF_STEP`).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import json
from pathlib import Path
import random
import re
import tempfile
import time
from typing import Any

from netx.loca.resources import resolve_tool, run_safe


_MASK64 = (1 << 64) - 1
_FF_CELL_TYPES = {"$_DFF_P_", "$_DFF_N_"}
_GATE_CELL_TYPES = {
    "$_BUF_", "$_NOT_", "$_AND_", "$_NAND_", "$_OR_", "$_NOR_",
    "$_XOR_", "$_XNOR_", "$_ANDNOT_", "$_ORNOT_", "$_MUX_", "$_NMUX_",
}


@dataclass
class _FFBit:
    idx: int
    q_bit: int
    d_bit: int | str
    init: str              # "0" | "1" | "x"
    clk_edge: str          # "P" | "N"
    names: list[str]       # human/bus bit references like "rg0[3]" or "q_reg"


@dataclass
class _StepModel:
    top: str
    ports: list[dict[str, Any]]
    pi_bits: dict[tuple[str, int], int]           # (port_name, bit_idx) -> bit_id
    po_bits: dict[tuple[str, int], int | str]     # (port_name, bit_idx) -> bit_id or "0"/"1"
    ffs: list[_FFBit]
    gates: list[tuple[int, str, list[int | str]]] # topo-ordered (out_bit, cell_type, inputs)
    any_bits: list[int]                           # $anyseq / $anyconst / undriven comb bits
    name_to_ff: dict[str, int]                    # "sig[k]" or "sig" -> ff idx
    bus_to_ffs: dict[str, list[int]]              # "sig" -> [ff idx for bit 0, 1, ...]


@dataclass
class BijectionOutcome:
    status: str                  # "equiv" | "unknown" | "error"
    rule: str                    # "SEQ_BIJECTION_IND" | "SEQ_NONINTERF_STEP" | "none"
    engine: str
    elapsed_s: float
    n_gold_ffs: int = 0
    n_cand_ffs: int = 0
    n_proved_eqs: int = 0
    strengthened_miter_v: str | None = None
    detail: str = ""


def _gate_inps(ctype: str, conns: dict[str, list[Any]]) -> list[int | str]:
    if ctype in ("$_BUF_", "$_NOT_"):
        return [conns["A"][0]]
    if ctype in ("$_MUX_", "$_NMUX_"):
        return [conns["A"][0], conns["B"][0], conns["S"][0]]
    return [conns["A"][0], conns["B"][0]]


def _extract_step_model(
    formal_verilog: Path,
    *,
    top: str,
    work_dir: Path,
    timeout: float = 45.0,
    preserve_mux: bool = False,
) -> _StepModel | None:
    """Lower formal Verilog to a flat synchronous step graph preserving FF `init` and public wire names.

    When `preserve_mux=False` (default AIG model for SAT/ABC/sim), captures pre-`aigmap`
    public FF wire names across `async2sync` reset muxes before running `aigmap`.
    When `preserve_mux=True` (for Kleene dual-rail X-propagation), stops before `aigmap`
    so `$_MUX_` cells stay intact.
    """
    yosys = resolve_tool("yosys")
    p_pre = work_dir / f"pre_{top}_{'mux' if preserve_mux else 'aig'}.json"
    jpath = work_dir / f"step_{top}_{'mux' if preserve_mux else 'aig'}.json"
    if preserve_mux:
        ys = (
            f"read_verilog -formal -sv {formal_verilog}; "
            f"prep -top {top} -flatten; delete t:$scopeinfo; memory_map; async2sync; opt_dff -keepdc; "
            f"dffunmap; techmap; opt_clean; write_json {jpath}"
        )
    else:
        ys = (
            f"read_verilog -formal -sv {formal_verilog}; "
            f"prep -top {top} -flatten; delete t:$scopeinfo; memory_map; async2sync; opt_dff -keepdc; "
            f"dffunmap; techmap; opt_clean; write_json {p_pre}; "
            f"aigmap; opt_clean; write_json {jpath}"
        )
    r = run_safe([yosys, "-q", "-p", ys], cwd=work_dir, timeout=timeout, mem_limit_mb=4096.0)
    if r.returncode != 0 or not jpath.is_file():
        return None

    # Recover pre-`aigmap` public wire names (1-hop across `async2sync` reset muxes) keyed by FF cell name.
    cell_to_pub: dict[str, list[str]] = {}
    pre_src = jpath if preserve_mux else p_pre
    if pre_src.is_file():
        d_pre = json.loads(pre_src.read_text(encoding="utf-8"))["modules"][top]
        pub_bits: dict[int, list[tuple[str, int, int]]] = defaultdict(list)
        for wn, wi in d_pre.get("netnames", {}).items():
            if wi.get("hide_name"):
                continue
            cn = wn.lstrip("\\")
            bits = wi["bits"]
            for i, b in enumerate(bits):
                if isinstance(b, int):
                    pub_bits[b].append((cn, i, len(bits)))

        def _ordered_pub(lst: list[tuple[str, int, int]]) -> list[str]:
            lst_s = sorted(lst, key=lambda x: (any(ch in x[0] for ch in ".$/\\"), len(x[0]), x[0]))
            return [cn if w == 1 else f"{cn}[{i}]" for cn, i, w in lst_s]

        fanout_y: dict[int, list[int]] = defaultdict(list)
        for cell in d_pre.get("cells", {}).values():
            conns = cell["connections"]
            if "Y" in conns:
                ys_bits = conns["Y"]
                for k, vs in conns.items():
                    if k in ("Y", "S"):
                        continue
                    for idx_b, b in enumerate(vs):
                        if isinstance(b, int) and idx_b < len(ys_bits) and isinstance(ys_bits[idx_b], int):
                            fanout_y[b].append(ys_bits[idx_b])

        for cname, cell in d_pre.get("cells", {}).items():
            if cell["type"] in _FF_CELL_TYPES:
                q = cell["connections"]["Q"][0]
                if not isinstance(q, int):
                    continue
                if pub_bits.get(q):
                    cell_to_pub[cname.lstrip("\\")] = _ordered_pub(pub_bits[q])
                else:
                    for y in fanout_y.get(q, []):
                        if pub_bits.get(y):
                            cell_to_pub[cname.lstrip("\\")] = _ordered_pub(pub_bits[y])
                            break

    data = json.loads(jpath.read_text(encoding="utf-8"))
    mod = data["modules"][top]

    # Collect explicit init bits across all alias netnames
    bit_init: dict[int, str] = {}
    bit_names: dict[int, list[str]] = defaultdict(list)
    bus_bits: dict[str, list[int | str]] = {}
    for wname, winfo in mod.get("netnames", {}).items():
        bits = winfo["bits"]
        clean_name = wname.lstrip("\\")
        if not winfo.get("hide_name"):
            bus_bits[clean_name] = bits
        iv = winfo.get("attributes", {}).get("init", "")
        for i, b in enumerate(bits):
            if isinstance(b, int):
                if not winfo.get("hide_name"):
                    ref = clean_name if len(bits) == 1 else f"{clean_name}[{i}]"
                    bit_names[b].append(ref)
        if iv:
            for b, ch in zip(bits, reversed(iv)):
                if isinstance(b, int) and ch in "01":
                    bit_init[b] = ch

    ports_meta: list[dict[str, Any]] = []
    pi_bits: dict[tuple[str, int], int] = {}
    po_bits: dict[tuple[str, int], int | str] = {}
    pi_id_set: set[int] = set()
    for pname, pinfo in sorted(mod["ports"].items()):
        bits = pinfo["bits"]
        direction = pinfo["direction"]
        ports_meta.append({"name": pname, "direction": direction, "width": len(bits)})
        for i, b in enumerate(bits):
            if direction == "input":
                if isinstance(b, int):
                    pi_bits[(pname, i)] = b
                    pi_id_set.add(b)
            else:
                po_bits[(pname, i)] = b if isinstance(b, int) else ("1" if str(b) == "1" else "0")

    ffs: list[_FFBit] = []
    ff_q_set: set[int] = set()
    driver_of: dict[int, tuple[str, list[int | str]]] = {}
    any_bits_set: set[int] = set()
    edges_seen: set[str] = set()

    for cname, cell in sorted(mod.get("cells", {}).items()):
        ct = cell["type"]
        conns = cell["connections"]
        if ct in _FF_CELL_TYPES:
            q = conns["Q"][0]
            d = conns["D"][0]
            if not isinstance(q, int):
                continue
            edge = "P" if ct == "$_DFF_P_" else "N"
            edges_seen.add(edge)
            d_val: int | str = d if isinstance(d, int) else ("1" if str(d) == "1" else "0")
            ff_idx = len(ffs)
            clean_c = cname.lstrip("\\")
            names = list(dict.fromkeys(cell_to_pub.get(clean_c, []) + bit_names.get(q, []) + [clean_c]))
            ffs.append(_FFBit(ff_idx, q, d_val, bit_init.get(q, "x"), edge, names))
            ff_q_set.add(q)
        elif ct in _GATE_CELL_TYPES:
            y = conns["Y"][0]
            if isinstance(y, int):
                raw_inps = _gate_inps(ct, conns)
                inps = [x if isinstance(x, int) else ("1" if str(x) == "1" else "0") for x in raw_inps]
                driver_of[y] = (ct, inps)
        elif ct in ("$anyseq", "$anyconst", "$allseq", "$allconst"):
            for y in conns.get("Y", []):
                if isinstance(y, int):
                    any_bits_set.add(y)
        else:
            # Unsupported cell type (e.g. unlowered latch/tri-state) -> bail cleanly to direct SEC
            return None

    if len(edges_seen) > 1:
        return None

    # Topological sort of all gates reachable from POs and FF Ds (iterative — no recursion limit!)
    roots: list[int] = []
    for b in po_bits.values():
        if isinstance(b, int):
            roots.append(b)
    for ff in ffs:
        if isinstance(ff.d_bit, int):
            roots.append(ff.d_bit)

    visited: set[int] = set()
    topo_gates: list[tuple[int, str, list[int | str]]] = []
    for root in roots:
        if root in visited or root not in driver_of:
            if root not in driver_of and root not in pi_id_set and root not in ff_q_set:
                any_bits_set.add(root)
            continue
        stack: list[tuple[int, bool]] = [(root, False)]
        while stack:
            bit, expanded = stack.pop()
            if expanded:
                ct, inps = driver_of[bit]
                topo_gates.append((bit, ct, inps))
                continue
            if bit in visited:
                continue
            visited.add(bit)
            stack.append((bit, True))
            _, inps = driver_of[bit]
            for inp in inps:
                if isinstance(inp, int):
                    if inp in driver_of:
                        if inp not in visited:
                            stack.append((inp, False))
                    elif inp not in pi_id_set and inp not in ff_q_set:
                        any_bits_set.add(inp)

    q_to_ff = {ff.q_bit: ff.idx for ff in ffs}
    name_to_ff: dict[str, int] = {}
    bus_indexed: dict[str, dict[int, int]] = defaultdict(dict)
    for ff in ffs:
        for nm in ff.names:
            name_to_ff.setdefault(nm, ff.idx)
            if "[" in nm and nm.endswith("]"):
                bbase, bidx_s = nm.rsplit("[", 1)
                bidx_s = bidx_s[:-1]
                if bidx_s.isdigit():
                    bus_indexed[bbase].setdefault(int(bidx_s), ff.idx)
    bus_to_ffs: dict[str, list[int]] = {}
    for bname, bits in bus_bits.items():
        if bits and all(isinstance(b, int) and b in q_to_ff for b in bits):
            bus_to_ffs[bname] = [q_to_ff[b] for b in bits]  # type: ignore[index]
    for bbase, idx_map in bus_indexed.items():
        if bbase not in bus_to_ffs and len(idx_map) >= 2:
            keys_s = sorted(idx_map)
            if keys_s[0] == 0 and keys_s[-1] == len(keys_s) - 1:
                bus_to_ffs[bbase] = [idx_map[k] for k in keys_s]

    return _StepModel(
        top=top,
        ports=ports_meta,
        pi_bits=pi_bits,
        po_bits=po_bits,
        ffs=ffs,
        gates=topo_gates,
        any_bits=sorted(any_bits_set),
        name_to_ff=name_to_ff,
        bus_to_ffs=bus_to_ffs,
    )


def _eval_gates_u64_dense(
    ops: list[tuple[int, int, int, int, int]],
    vals: list[int],
    mask: int = _MASK64,
) -> None:
    """Fast dense-array bit-parallel AIG evaluation (supports 64-bit to 2048-bit Python ints).

    op codes: 0=BUF, 1=NOT, 2=AND, 3=NAND, 4=OR, 5=NOR, 6=XOR, 7=XNOR,
              8=ANDNOT, 9=ORNOT, 10=MUX, 11=NMUX.
    """
    m = mask
    for y, op, a, b, s in ops:
        va = vals[a]
        if op == 1:
            vals[y] = va ^ m
        elif op == 2:
            vals[y] = va & vals[b]
        elif op == 0:
            vals[y] = va
        elif op == 3:
            vals[y] = (va & vals[b]) ^ m
        elif op == 4:
            vals[y] = va | vals[b]
        elif op == 5:
            vals[y] = (va | vals[b]) ^ m
        elif op == 6:
            vals[y] = va ^ vals[b]
        elif op == 7:
            vals[y] = (va ^ vals[b]) ^ m
        elif op == 8:
            vals[y] = va & (vals[b] ^ m)
        elif op == 9:
            vals[y] = va | (vals[b] ^ m)
        elif op == 10:
            vs = vals[s]
            vals[y] = (vals[b] & vs) | (va & (vs ^ m))
        else:
            vs = vals[s]
            vals[y] = ((vals[b] & vs) | (va & (vs ^ m))) ^ m


def _write_binary_aiger(
    path: Path,
    *,
    num_inputs: int,
    latches_next: list[int],
    outputs: list[int],
    ands: list[tuple[int, int, int]],
) -> None:
    """Write a binary AIGER 1.0 (`.aig`) file directly from Python (~0.1s vs ~30s via Yosys Verilog)."""
    m_max = num_inputs + len(latches_next) + len(ands)
    buf = bytearray(f"aig {m_max} {num_inputs} {len(latches_next)} {len(outputs)} {len(ands)}\n".encode("ascii"))
    for nxt in latches_next:
        buf.extend(f"{nxt}\n".encode("ascii"))
    for out in outputs:
        buf.extend(f"{out}\n".encode("ascii"))
    for lhs, r0, r1 in ands:
        for delta in (lhs - r0, r0 - r1):
            while delta & ~0x7F:
                buf.append((delta & 0x7F) | 0x80)
                delta >>= 7
            buf.append(delta)
    path.write_bytes(buf)


_OP_CODE = {
    "$_BUF_": 0, "$_NOT_": 1, "$_AND_": 2, "$_NAND_": 3, "$_OR_": 4, "$_NOR_": 5,
    "$_XOR_": 6, "$_XNOR_": 7, "$_ANDNOT_": 8, "$_ORNOT_": 9, "$_MUX_": 10, "$_NMUX_": 11,
}


def _compile_dense_sim(model: _StepModel):
    """Compile `_StepModel` bit IDs into dense `0..N-1` indices (0=const0, 1=const1)."""
    id_map: dict[int, int] = {}
    nxt = 2

    def _idx(x: int | str) -> int:
        nonlocal nxt
        if isinstance(x, str):
            return 1 if x == "1" else 0
        v = id_map.get(x)
        if v is None:
            v = nxt
            id_map[x] = v
            nxt += 1
        return v

    pi_idx = {k: _idx(b) for k, b in model.pi_bits.items()}
    ff_q_idx = [_idx(ff.q_bit) for ff in model.ffs]
    any_idx = [_idx(ab) for ab in model.any_bits]
    ops: list[tuple[int, int, int, int, int]] = []
    for y, ct, inps in model.gates:
        yi = _idx(y)
        oc = _OP_CODE[ct]
        ai = _idx(inps[0])
        bi = _idx(inps[1]) if len(inps) > 1 else 0
        si = _idx(inps[2]) if len(inps) > 2 else 0
        ops.append((yi, oc, ai, bi, si))
    ff_d_idx = [_idx(ff.d_bit) for ff in model.ffs]
    return nxt, pi_idx, ff_q_idx, ff_d_idx, any_idx, ops


# Equation representation: (side_a, idx_a, side_b, idx_b, pol)
# side in {"G", "C", "K"}; for "K", idx is 0 (const 0) or 1 (const 1); pol in {0, 1} (1 means inverted).
_Eq = tuple[str, int, str, int, int]


def _parse_user_state_map(
    state_map: dict[str, Any] | None,
    gold_m: _StepModel,
    cand_m: _StepModel,
) -> list[_Eq]:
    """Parse optional untrusted `state_map` hints (`gold_name -> cand_name` or constant)."""
    if not state_map:
        return []
    out: list[_Eq] = []
    entries = state_map.get("map", state_map) if isinstance(state_map, dict) else {}
    if not isinstance(entries, dict):
        return []
    for raw_k, raw_v in entries.items():
        if not isinstance(raw_k, str) or raw_v is None:
            continue
        k = raw_k.strip().lstrip("\\")
        v_str = str(raw_v).strip()
        pol = 0
        if v_str.startswith(("~", "!")):
            pol = 1
            v_str = v_str[1:].strip()
        v_str = v_str.lstrip("\\")
        # Constant mapping
        if v_str in ("0", "1'b0", "1", "1'b1"):
            cval = 1 if v_str in ("1", "1'b1") else 0
            cval ^= pol
            if k in gold_m.name_to_ff:
                out.append(("G", gold_m.name_to_ff[k], "K", cval, 0))
            continue
        # Single-bit mapping
        if k in gold_m.name_to_ff and v_str in cand_m.name_to_ff:
            out.append(("G", gold_m.name_to_ff[k], "C", cand_m.name_to_ff[v_str], pol))
            continue
        # Bus-to-bus mapping
        if k in gold_m.bus_to_ffs and v_str in cand_m.bus_to_ffs:
            g_ffs = gold_m.bus_to_ffs[k]
            c_ffs = cand_m.bus_to_ffs[v_str]
            if len(g_ffs) == len(c_ffs):
                for gi, ci in zip(g_ffs, c_ffs):
                    out.append(("G", gi, "C", ci, pol))
    return out


def _discover_candidate_eqs(
    gold_m: _StepModel,
    cand_m: _StepModel,
    *,
    clock_port: str,
    reset_port: str,
    reset_active: int,
    state_map: dict[str, Any] | None = None,
    n_batches: int = 2,
    n_cycles: int | None = None,
) -> tuple[list[_Eq], list[_Eq]]:
    """Wide-int bit-parallel multi-bias & per-lane control pin-strap simulation discovery.

    Uses wide Python ints (`width=1024` for large circuits, `width=256` for small/medium)
    so 1024 parallel lanes execute in a single Python loop (~3x faster than 4x64 batches
    while discovering 2x more FFs on CPUs/accelerators with 10+ 1-bit control pins).

    Returns `(all_cycle_eqs, warmup_unreset_eqs)`:
      - `all_cycle_eqs`: candidates matching from cycle 1 onward (for `R_ind`).
      - `warmup_unreset_eqs`: functional `("G", gi, "C", ci, pol)` pairs matching
        over post-warmup cycles (`cyc >= warmup_start`), capturing unreset
        pipeline/FIFO payload FFs once overwritten.
    """
    rng = random.Random(20261214)
    n_g = len(gold_m.ffs)
    n_c = len(cand_m.ffs)
    max_gates = max(len(gold_m.gates), len(cand_m.gates))
    large = max_gates >= 2000 or max(n_g, n_c) >= 120
    width = 1024 if large else 256
    mask_w = (1 << width) - 1
    if n_cycles is None:
        n_cycles = 128 if large else 96
    warmup_start = 40 if n_cycles >= 100 else max(16, n_cycles // 2)

    g_size, g_pi, g_q, g_d, g_any, g_ops = _compile_dense_sim(gold_m)
    c_size, c_pi, c_q, c_d, c_any, c_ops = _compile_dense_sim(cand_m)

    g_sigs: list[list[int]] = [[] for _ in range(n_g)]
    c_sigs: list[list[int]] = [[] for _ in range(n_c)]
    g_late: list[list[int]] = [[] for _ in range(n_g)]
    c_late: list[list[int]] = [[] for _ in range(n_c)]

    in_ports = [p for p in gold_m.ports if p["direction"] == "input" and p["name"] not in (clock_port, reset_port)]
    one_bit_ports = [p["name"] for p in in_ports if p["width"] == 1]
    input_keys = sorted(
        k for k in set(gold_m.pi_bits) | set(cand_m.pi_bits)
        if k[0] not in (clock_port, reset_port)
    )
    port_w_map = {p["name"]: int(p["width"]) for p in in_ports}
    pi_pairs = [(k[0], port_w_map.get(k[0], 1), g_pi.get(k), c_pi.get(k)) for k in input_keys]

    rst_act_word = mask_w if reset_active == 1 else 0
    rst_deact_word = mask_w ^ rst_act_word
    g_rst_idx = g_pi.get((reset_port, 0))
    c_rst_idx = c_pi.get((reset_port, 0))

    # Lane partitions inside each wide pass:
    #   [0..63]: pure 50/50 random (cleanest general coverage)
    #   [64..127]: high-1 bias (OR of 3 random words)
    #   [128..159]: ultra-sparse ~1.5% ones
    #   [160..width-1]: generic per-lane 1-bit pin-strapping (0 w.p. 50%, 1 w.p. 35%, dynamic 15%)
    #                   + 50%-zero gating on mid-width (2..20 bit) IRQ/mask ports!
    m_hi = ((1 << 64) - 1) << 64
    m_sp = ((1 << 32) - 1) << 128

    for batch_idx in range(max(1, n_batches)):
        gv = [0] * g_size
        gv[1] = mask_w
        cv = [0] * c_size
        cv[1] = mask_w
        for i, ff in enumerate(gold_m.ffs):
            gv[g_q[i]] = 0 if ff.init == "0" else (mask_w if ff.init == "1" else rng.getrandbits(width))
        for i, ff in enumerate(cand_m.ffs):
            cv[c_q[i]] = 0 if ff.init == "0" else (mask_w if ff.init == "1" else rng.getrandbits(width))

        force0: dict[str, int] = {}
        force1: dict[str, int] = {}
        for pn in one_bit_ports:
            m0 = 0
            m1 = 0
            for lane in range(160, width):
                r = rng.random()
                if r < 0.50:
                    m0 |= (1 << lane)
                elif r < 0.85:
                    m1 |= (1 << lane)
            force0[pn] = m0
            force1[pn] = m1
        med_zero_mask: dict[str, int] = {}
        for p in in_ports:
            if 2 <= p["width"] <= 20:
                mz = 0
                for lane in range(160, width):
                    if rng.random() < 0.50:
                        mz |= (1 << lane)
                med_zero_mask[p["name"]] = mask_w ^ mz

        held_pi: list[int] = [0] * len(pi_pairs)
        for cyc in range(n_cycles):
            # Batch 0 stays reset-free after cycle 0 for deep HLS/divider/FIFO warmup (`g_late`);
            # Batch 1 tests mid-run reset and 4-cycle held bursts!
            rst_w = rst_act_word if (cyc == 0 or (batch_idx == 1 and cyc == n_cycles - 12)) else rst_deact_word
            if g_rst_idx is not None:
                gv[g_rst_idx] = rst_w
            if c_rst_idx is not None:
                cv[c_rst_idx] = rst_w
            refresh_pi = (batch_idx == 0) or (cyc % 4 == 0)
            for pi_i, (pname, pw, gi_p, ci_p) in enumerate(pi_pairs):
                if refresh_pi or cyc == 0:
                    w = rng.getrandbits(width)
                    # High-1 bias on lanes [64..127]
                    w_hi = w | rng.getrandbits(width) | rng.getrandbits(width)
                    # Sparse ~1.5% ones on lanes [128..159]
                    w_sp = w & rng.getrandbits(width) & rng.getrandbits(width) & rng.getrandbits(width) & rng.getrandbits(width)
                    w = (w & ~(m_hi | m_sp)) | (w_hi & m_hi) | (w_sp & m_sp)
                    if pw == 1 and pname in force0:
                        w = (w & ~force0[pname]) | force1[pname]
                    elif pname in med_zero_mask:
                        w &= med_zero_mask[pname]
                    held_pi[pi_i] = w
                else:
                    w = held_pi[pi_i]
                if gi_p is not None:
                    gv[gi_p] = w
                if ci_p is not None:
                    cv[ci_p] = w
            for ab in g_any:
                gv[ab] = rng.getrandbits(width)
            for ab in c_any:
                cv[ab] = rng.getrandbits(width)

            _eval_gates_u64_dense(g_ops, gv, mask_w)
            _eval_gates_u64_dense(c_ops, cv, mask_w)

            g_next = [gv[d_i] for d_i in g_d]
            c_next = [cv[d_i] for d_i in c_d]
            for i in range(n_g):
                gv[g_q[i]] = g_next[i]
                g_sigs[i].append(g_next[i])
            for i in range(n_c):
                cv[c_q[i]] = c_next[i]
                c_sigs[i].append(c_next[i])
            if batch_idx == 0 and cyc >= warmup_start:
                for i in range(n_g):
                    g_late[i].append(g_next[i])
                for i in range(n_c):
                    c_late[i].append(c_next[i])

    def _match_buckets(gs: list[list[int]], cs: list[list[int]], *, include_const: bool) -> list[_Eq]:
        if not gs or not gs[0]:
            return []
        ln = len(gs[0])
        all_zero = (0,) * ln
        all_one = (mask_w,) * ln

        def _canon(sig_list: list[int]) -> tuple[tuple[int, ...], int]:
            t = tuple(sig_list)
            if t == all_zero:
                return all_zero, 0
            if t == all_one:
                return all_zero, 1
            for w in t:
                if w != 0 and w != mask_w:
                    if w & 1:
                        return tuple(x ^ mask_w for x in t), 1
                    return t, 0
            if t[0] & 1:
                return tuple(x ^ mask_w for x in t), 1
            return t, 0

        cand_buckets: dict[tuple[int, ...], list[tuple[int, int]]] = defaultdict(list)
        out_eqs: list[_Eq] = []
        seen: set[_Eq] = set()

        def _add(eq: _Eq) -> None:
            if eq not in seen:
                seen.add(eq)
                out_eqs.append(eq)

        if include_const:
            for eq in _parse_user_state_map(state_map, gold_m, cand_m):
                _add(eq)

        for ci in range(n_c):
            ck, cpol = _canon(cs[ci])
            if ck == all_zero:
                if include_const:
                    _add(("C", ci, "K", cpol, 0))
            else:
                cand_buckets[ck].append((ci, cpol))

        gold_buckets: dict[tuple[int, ...], list[tuple[int, int]]] = defaultdict(list)
        for gi in range(n_g):
            gk, gpol = _canon(gs[gi])
            if gk == all_zero:
                if include_const:
                    _add(("G", gi, "K", gpol, 0))
            else:
                gold_buckets[gk].append((gi, gpol))

        for gk, g_list in gold_buckets.items():
            c_list = cand_buckets.get(gk)
            if c_list:
                # 1-to-1 unique match OR many-gold-replicas -> 1 unique cand FF (never false cross-product!)
                if len(c_list) == 1:
                    ci, cpol = c_list[0]
                    for gi, gpol in g_list:
                        _add(("G", gi, "C", ci, gpol ^ cpol))
                elif len(g_list) == 1 and len(c_list) <= 2:
                    gi, gpol = g_list[0]
                    for ci, cpol in c_list:
                        _add(("G", gi, "C", ci, gpol ^ cpol))
                elif len(g_list) == len(c_list):
                    # Pair by exact signal name if available; leave unresolved multi-way buckets
                    # for SAT-Guided Witness Discovery (and UNSAT duplicate-replica collapse).
                    c_by_name = {nm: (ci, cpol) for ci, cpol in c_list for nm in cand_m.ffs[ci].names}
                    used_c: set[int] = set()
                    for gi, gpol in g_list:
                        for nm in gold_m.ffs[gi].names:
                            hit = c_by_name.get(nm)
                            if hit and hit[0] not in used_c:
                                used_c.add(hit[0])
                                _add(("G", gi, "C", hit[0], gpol ^ hit[1]))
                                break
            elif include_const and len(g_list) >= 2:
                g0, p0 = g_list[0]
                for gi, gpol in g_list[1:]:
                    _add(("G", gi, "G", g0, gpol ^ p0))
        return out_eqs

    all_eqs = _match_buckets(g_sigs, c_sigs, include_const=True)
    late_eqs = _match_buckets(g_late, c_late, include_const=False)
    return all_eqs, late_eqs


class _SatBuilder:
    """Minimal Tseitin AIG-to-CNF builder backed by CaDiCaL (pysat)."""

    def __init__(self) -> None:
        from pysat.solvers import Solver

        self.solver = Solver(name="cadical195", bootstrap_with=[[1]])
        self.top_var = 1
        self._and_cache: dict[tuple[int, int], int] = {}
        self._xor_cache: dict[tuple[int, int], int] = {}

    def close(self) -> None:
        self.solver.delete()

    def fresh(self) -> int:
        self.top_var += 1
        return self.top_var

    def mk_and(self, a: int, b: int) -> int:
        if a == -1 or b == -1 or a == -b:
            return -1
        if a == 1:
            return b
        if b == 1 or a == b:
            return a
        key = (a, b) if a < b else (b, a)
        z = self._and_cache.get(key)
        if z is None:
            z = self.fresh()
            self._and_cache[key] = z
            self.solver.add_clause([-a, -b, z])
            self.solver.add_clause([a, -z])
            self.solver.add_clause([b, -z])
        return z

    def mk_xor(self, a: int, b: int) -> int:
        if a == -1:
            return b
        if b == -1:
            return a
        if a == 1:
            return -b
        if b == 1:
            return -a
        if a == b:
            return -1
        if a == -b:
            return 1
        pol = 1
        if a < 0:
            a = -a
            pol = -pol
        if b < 0:
            b = -b
            pol = -pol
        key = (a, b) if a < b else (b, a)
        z = self._xor_cache.get(key)
        if z is None:
            z = self.fresh()
            self._xor_cache[key] = z
            self.solver.add_clause([-a, -b, -z])
            self.solver.add_clause([a, b, -z])
            self.solver.add_clause([a, -b, z])
            self.solver.add_clause([-a, b, z])
        return z * pol

    def mk_or(self, lits: list[int]) -> int:
        if not lits:
            return -1
        acc = -1
        for x in lits:
            if x == 1:
                return 1
            if x == -1:
                continue
            acc = -self.mk_and(-acc, -x)
        return acc

    def encode_model(
        self,
        model: _StepModel,
        pi_lits: dict[tuple[str, int], int],
        q_lits: list[int],
    ) -> tuple[list[int], dict[tuple[str, int], int]]:
        lits: dict[int, int] = {}
        for k, b in model.pi_bits.items():
            lits[b] = pi_lits[k]
        for i, ff in enumerate(model.ffs):
            lits[ff.q_bit] = q_lits[i]
        for ab in model.any_bits:
            lits[ab] = self.fresh()

        def _get(x: int | str) -> int:
            if isinstance(x, str):
                return 1 if x == "1" else -1
            v = lits.get(x)
            if v is None:
                v = self.fresh()
                lits[x] = v
            return v

        for y, ct, inps in model.gates:
            a = _get(inps[0])
            if ct == "$_NOT_":
                lits[y] = -a
            elif ct == "$_BUF_":
                lits[y] = a
            elif ct == "$_AND_":
                lits[y] = self.mk_and(a, _get(inps[1]))
            elif ct == "$_NAND_":
                lits[y] = -self.mk_and(a, _get(inps[1]))
            elif ct == "$_OR_":
                lits[y] = -self.mk_and(-a, -_get(inps[1]))
            elif ct == "$_NOR_":
                lits[y] = self.mk_and(-a, -_get(inps[1]))
            elif ct == "$_XOR_":
                lits[y] = self.mk_xor(a, _get(inps[1]))
            elif ct == "$_XNOR_":
                lits[y] = -self.mk_xor(a, _get(inps[1]))
            elif ct == "$_ANDNOT_":
                lits[y] = self.mk_and(a, -_get(inps[1]))
            elif ct == "$_ORNOT_":
                lits[y] = -self.mk_and(-a, _get(inps[1]))
            elif ct in ("$_MUX_", "$_NMUX_"):
                b = _get(inps[1])
                s = _get(inps[2])
                mux_l = -self.mk_and(-self.mk_and(s, b), -self.mk_and(-s, a))
                lits[y] = -mux_l if ct == "$_NMUX_" else mux_l

        d_lits = [_get(ff.d_bit) for ff in model.ffs]
        po_lits = {k: _get(b) for k, b in model.po_bits.items()}
        return d_lits, po_lits


def _lit_of_ref(side: str, idx: int, g_arr: list[int], c_arr: list[int]) -> int:
    if side == "G":
        return g_arr[idx]
    if side == "C":
        return c_arr[idx]
    return 1 if idx == 1 else -1


def _model_val(model_set: set[int], lit: int) -> int:
    if lit == 1:
        return 1
    if lit == -1:
        return 0
    return 1 if (lit in model_set) else 0


def _prune_inductive_subset(
    gold_m: _StepModel,
    cand_m: _StepModel,
    cand_eqs: list[_Eq],
    *,
    clock_port: str,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
    deadline: float,
) -> tuple[list[_Eq], list[_Eq], list[_Eq], bool, bool]:
    """Run sound Base + Chockler mutual-inductive pruning in CaDiCaL.

    Returns `(closed_eqs, all_surviving, base_ok, outputs_proved, hit_budget)`.
    Every equation in `base_ok` is proved to hold after 1 reset cycle (`t = 1`).
    Every equation in `closed_eqs` is 100% closed under induction for all `t >= 1`.
    """
    if not cand_eqs:
        return [], [], [], False, False

    all_pi_keys = sorted(set(gold_m.pi_bits) | set(cand_m.pi_bits))

    # 1. BASE CHECK (t = 0 with rst = reset_active, honoring explicit .INIT(0/1), INIT=x free!)
    sb = _SatBuilder()
    base_ok: list[_Eq] = []
    base_hard: list[_Eq] = []
    try:
        pi_lits = {
            k: (1 if reset_active == 1 else -1) if k[0] == reset_port else sb.fresh()
            for k in all_pi_keys
        }
        gq_init = [(-1 if ff.init == "0" else (1 if ff.init == "1" else sb.fresh())) for ff in gold_m.ffs]
        cq_init = [(-1 if ff.init == "0" else (1 if ff.init == "1" else sb.fresh())) for ff in cand_m.ffs]
        gd_base, _ = sb.encode_model(gold_m, pi_lits, gq_init)
        cd_base, _ = sb.encode_model(cand_m, pi_lits, cq_init)

        # Deduplicate equations targeting the same LHS if base already distinguishes them
        remaining = list(cand_eqs)
        pruned_set: set[int] = set()
        for i, eq in enumerate(remaining):
            if i in pruned_set:
                continue
            if time.monotonic() >= deadline:
                base_hard.extend(remaining[j] for j in range(i, len(remaining)) if j not in pruned_set)
                break
            sa, ia, sb_, ib, pol = eq
            la = _lit_of_ref(sa, ia, gd_base, cd_base)
            lb = _lit_of_ref(sb_, ib, gd_base, cd_base)
            neq = sb.mk_xor(la, -lb if pol else lb)
            if neq == -1:
                base_ok.append(eq)
                continue
            if neq == 1:
                pruned_set.add(i)
                continue
            sb.solver.conf_budget(5_000)
            res = sb.solver.solve_limited(assumptions=[neq])
            if res is False:
                base_ok.append(eq)
            elif res is True:
                pruned_set.add(i)
                mset = set(sb.solver.get_model() or [])
                # Fast-prune any later equations violated by the same counterexample
                for j in range(i + 1, len(remaining)):
                    if j in pruned_set:
                        continue
                    sa2, ia2, sb2, ib2, pol2 = remaining[j]
                    va = _model_val(mset, _lit_of_ref(sa2, ia2, gd_base, cd_base))
                    vb = _model_val(mset, _lit_of_ref(sb2, ib2, gd_base, cd_base)) ^ pol2
                    if va != vb:
                        pruned_set.add(j)
            else:
                base_hard.append(eq)
    finally:
        sb.close()

    if not base_ok:
        return [], base_hard, [], False, bool(base_hard)

    # 2. CHOCKLER FIXED-POINT INDUCTIVE STEP PRUNING (all PIs including rst FREE!)
    ss = _SatBuilder()
    hit_budget = bool(base_hard)
    try:
        pi_lits = {k: ss.fresh() for k in all_pi_keys}
        gq = [ss.fresh() for _ in gold_m.ffs]
        cq = [ss.fresh() for _ in cand_m.ffs]
        gd, gpo = ss.encode_model(gold_m, pi_lits, gq)
        cd, cpo = ss.encode_model(cand_m, pi_lits, cq)

        eq_q_lits: list[int] = []
        neq_d_lits: list[int] = []
        for sa, ia, sb_, ib, pol in base_ok:
            qa = _lit_of_ref(sa, ia, gq, cq)
            qb = _lit_of_ref(sb_, ib, gq, cq)
            eq_q_lits.append(-ss.mk_xor(qa, -qb if pol else qb))
            da = _lit_of_ref(sa, ia, gd, cd)
            db = _lit_of_ref(sb_, ib, gd, cd)
            neq_d_lits.append(ss.mk_xor(da, -db if pol else db))

        active = list(range(len(base_ok)))
        hard_indices: set[int] = set()
        # Reserve first 55% of remaining SAT deadline for Pass 1 (`conf_budget=2000`) so drop-hard
        # closure ALWAYS gets time to run and produce a closed partial invariant!
        pass1_deadline = time.monotonic() + max(2.0, (deadline - time.monotonic()) * 0.55)
        while active and time.monotonic() < pass1_deadline:
            assumps = [eq_q_lits[idx] for idx in active if eq_q_lits[idx] != 1]
            # Check for contradictory assumptions (should never happen since base passed, sanity check!)
            if any(a == -1 for a in assumps):
                return [], base_hard, base_ok, False, True
            removed: set[int] = set()
            hard_indices.clear()
            for pos, idx in enumerate(active):
                if idx in removed:
                    continue
                if time.monotonic() >= pass1_deadline:
                    hit_budget = True
                    hard_indices.update(active[pos:])
                    break
                nd = neq_d_lits[idx]
                if nd == -1:
                    continue
                if nd == 1:
                    removed.add(idx)
                    continue
                ss.solver.conf_budget(2_000)
                res = ss.solver.solve_limited(assumptions=assumps + [nd])
                if res is False:
                    continue
                if res is True:
                    removed.add(idx)
                    mset = set(ss.solver.get_model() or [])
                    for idx2 in active[pos + 1 :]:
                        if idx2 in removed:
                            continue
                        sa2, ia2, sb2, ib2, pol2 = base_ok[idx2]
                        va = _model_val(mset, _lit_of_ref(sa2, ia2, gd, cd))
                        vb = _model_val(mset, _lit_of_ref(sb2, ib2, gd, cd)) ^ pol2
                        if va != vb:
                            removed.add(idx2)
                else:
                    hit_budget = True
                    hard_indices.add(idx)
            if not removed:
                break
            active = [idx for idx in active if idx not in removed]

        all_surviving = base_hard + [base_ok[idx] for idx in active]

        # If any step equations hit budget, also compute a 100% SOUND closed subset by dropping
        # hard arithmetic equations and re-running Chockler fixed-point closure on the fast cones!
        closed_active = [idx for idx in active if idx not in hard_indices]
        closed_ok = not hard_indices
        if hard_indices and closed_active and time.monotonic() < deadline:
            closed_ok = True
            while closed_active and time.monotonic() < deadline:
                assumps = [eq_q_lits[idx] for idx in closed_active if eq_q_lits[idx] != 1]
                removed2: set[int] = set()
                for pos, idx in enumerate(closed_active):
                    if idx in removed2:
                        continue
                    if time.monotonic() >= deadline:
                        closed_ok = False
                        break
                    nd = neq_d_lits[idx]
                    if nd == -1:
                        continue
                    if nd == 1:
                        removed2.add(idx)
                        continue
                    ss.solver.conf_budget(5_000)
                    r2 = ss.solver.solve_limited(assumptions=assumps + [nd])
                    if r2 is False:
                        continue
                    if r2 is True:
                        removed2.add(idx)
                    else:
                        removed2.add(idx)
                if not closed_ok or not removed2:
                    break
                closed_active = [idx for idx in closed_active if idx not in removed2]

        closed_eqs = [base_ok[idx] for idx in closed_active] if closed_ok else []

        # 3. CHECK OUTPUT EQUIVALENCE UNDER CLOSED PROVED INDUCTIVE INVARIANT `closed_active`!
        outputs_proved = False
        if closed_ok and closed_active and time.monotonic() < deadline:
            diff_lits: list[int] = []
            for p in gold_m.ports:
                if p["direction"] != "output":
                    continue
                pn = p["name"]
                guard_name = output_masks.get(pn)
                g_lit = gpo.get((guard_name, 0), 1) if guard_name else 1
                for b_idx in range(p["width"]):
                    d = ss.mk_xor(gpo[(pn, b_idx)], cpo[(pn, b_idx)])
                    if guard_name:
                        d = ss.mk_and(g_lit, d)
                    if d != -1:
                        diff_lits.append(d)
            trig = ss.mk_or(diff_lits)
            if trig == -1:
                outputs_proved = True
            elif trig != 1:
                assumps = [eq_q_lits[idx] for idx in closed_active if eq_q_lits[idx] != 1]
                ss.solver.conf_budget(60_000)
                res_o = ss.solver.solve_limited(assumptions=assumps + [trig])
                if res_o is False:
                    outputs_proved = True
                elif res_o is None:
                    hit_budget = True
        return closed_eqs, all_surviving, base_ok, outputs_proved, hit_budget
    finally:
        ss.close()


def _emit_step_abc_cec_check(
    gold_m: _StepModel,
    cand_m: _StepModel,
    eqs: list[_Eq],
    *,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
    work_dir: Path,
    timeout: float,
    base_eqs: list[_Eq] | None = None,
    base_only: bool = False,
) -> tuple[bool, str]:
    """Verify Base (for `base_eqs` or all `eqs`) + 1-Step Transition + Output Equivalence via ABC `cec`.

    Writes binary AIGERs directly from Python (~0.1s vs ~32s via Yosys Verilog round-trip) with
    strictly aligned PI indices `1..I` so `abc cec` performs zero-overhead multi-output FRAIG+SAT.
    """
    if not eqs:
        return False, "empty eqs"
    parent: dict[tuple[str, int], tuple[tuple[str, int], int]] = {}

    def _find(node: tuple[str, int]) -> tuple[tuple[str, int], int]:
        if node not in parent:
            parent[node] = (node, 0)
            return node, 0
        p, pol = parent[node]
        if p == node:
            return node, 0
        root, rpol = _find(p)
        parent[node] = (root, pol ^ rpol)
        return root, pol ^ rpol

    def _union(a: tuple[str, int], b: tuple[str, int], pol: int) -> bool:
        ra, pa = _find(a)
        rb, pb = _find(b)
        rel = pa ^ pb ^ pol
        if ra == rb:
            return rel == 0
        if rb[0] == "K":
            ra, rb = rb, ra
        parent[rb] = (ra, rel)
        return True

    _union(("K", 0), ("K", 1), 1)
    for sa, ia, sb_, ib, pol in eqs:
        if not _union((sa, ia), (sb_, ib), pol):
            return False, "contradictory eqs"

    abc = resolve_tool("yosys-abc")
    all_pi_keys = sorted(set(gold_m.pi_bits) | set(cand_m.pi_bits))

    def _run_direct_aig_cec(tag: str, is_base: bool, check_eqs: list[_Eq], t_sec: float) -> tuple[bool, str]:
        if not check_eqs and is_base:
            return True, "trivial"
        nv = 1
        pi_lit: dict[tuple[str, int], int] = {}
        for k in all_pi_keys:
            if is_base and k[0] == reset_port:
                pi_lit[k] = 1 if reset_active == 1 else 0
            else:
                pi_lit[k] = nv * 2
                nv += 1
        g_any_lit = [nv * 2 + 2 * i for i in range(len(gold_m.any_bits))]
        nv += len(gold_m.any_bits)
        c_any_lit = [nv * 2 + 2 * i for i in range(len(cand_m.any_bits))]
        nv += len(cand_m.any_bits)

        if is_base:
            gq_lit: list[int] = []
            for ff in gold_m.ffs:
                if ff.init == "0":
                    gq_lit.append(0)
                elif ff.init == "1":
                    gq_lit.append(1)
                else:
                    gq_lit.append(nv * 2)
                    nv += 1
            cq_lit: list[int] = []
            for ff in cand_m.ffs:
                if ff.init == "0":
                    cq_lit.append(0)
                elif ff.init == "1":
                    cq_lit.append(1)
                else:
                    cq_lit.append(nv * 2)
                    nv += 1
        else:
            root_lit: dict[tuple[str, int], int] = {("K", 0): 0}

            def _q_lit(node: tuple[str, int]) -> int:
                nonlocal nv
                r, pol = _find(node)
                if r not in root_lit:
                    root_lit[r] = nv * 2
                    nv += 1
                return root_lit[r] ^ pol

            gq_lit = [_q_lit(("G", i)) for i in range(len(gold_m.ffs))]
            cq_lit = [_q_lit(("C", i)) for i in range(len(cand_m.ffs))]

        num_inputs = nv - 1

        def _build_side(m: _StepModel, q_lits: list[int], any_lits: list[int]):
            nxt_v = num_inputs + 1
            ands: list[tuple[int, int, int]] = []
            cache: dict[tuple[int, int], int] = {}

            def _mk_and(a: int, b: int) -> int:
                nonlocal nxt_v
                if a == 0 or b == 0 or a == (b ^ 1):
                    return 0
                if a == 1:
                    return b
                if b == 1 or a == b:
                    return a
                if a < b:
                    a, b = b, a
                v = cache.get((a, b))
                if v is None:
                    v = nxt_v * 2
                    nxt_v += 1
                    ands.append((v, a, b))
                    cache[(a, b)] = v
                return v

            def _mk_or(a: int, b: int) -> int:
                return _mk_and(a ^ 1, b ^ 1) ^ 1

            def _mk_xor(a: int, b: int) -> int:
                if a == 0:
                    return b
                if b == 0:
                    return a
                if a == 1:
                    return b ^ 1
                if b == 1:
                    return a ^ 1
                if a == b:
                    return 0
                if a == (b ^ 1):
                    return 1
                return _mk_or(_mk_and(a, b ^ 1), _mk_and(a ^ 1, b))

            def _mk_mux(s: int, b: int, a: int) -> int:
                if s == 0:
                    return a
                if s == 1:
                    return b
                if a == b:
                    return a
                return _mk_or(_mk_and(s, b), _mk_and(s ^ 1, a))

            bmap: dict[int, int] = {}
            for k, b in m.pi_bits.items():
                bmap[b] = pi_lit[k]
            for i, ff in enumerate(m.ffs):
                bmap[ff.q_bit] = q_lits[i]
            for i, ab in enumerate(m.any_bits):
                bmap[ab] = any_lits[i]

            def _ref(x: int | str) -> int:
                if isinstance(x, str):
                    return 1 if x == "1" else 0
                return bmap.get(x, 0)

            for y, ct, inps in m.gates:
                a = _ref(inps[0])
                if ct == "$_BUF_":
                    bmap[y] = a
                elif ct == "$_NOT_":
                    bmap[y] = a ^ 1
                elif ct == "$_AND_":
                    bmap[y] = _mk_and(a, _ref(inps[1]))
                elif ct == "$_NAND_":
                    bmap[y] = _mk_and(a, _ref(inps[1])) ^ 1
                elif ct == "$_OR_":
                    bmap[y] = _mk_or(a, _ref(inps[1]))
                elif ct == "$_NOR_":
                    bmap[y] = _mk_or(a, _ref(inps[1])) ^ 1
                elif ct == "$_XOR_":
                    bmap[y] = _mk_xor(a, _ref(inps[1]))
                elif ct == "$_XNOR_":
                    bmap[y] = _mk_xor(a, _ref(inps[1])) ^ 1
                elif ct == "$_ANDNOT_":
                    bmap[y] = _mk_and(a, _ref(inps[1]) ^ 1)
                elif ct == "$_ORNOT_":
                    bmap[y] = _mk_or(a, _ref(inps[1]) ^ 1)
                elif ct == "$_MUX_":
                    bmap[y] = _mk_mux(_ref(inps[2]), _ref(inps[1]), a)
                elif ct == "$_NMUX_":
                    bmap[y] = _mk_mux(_ref(inps[2]), _ref(inps[1]), a) ^ 1
                else:
                    bmap[y] = 0

            d_lits = [_ref(ff.d_bit) for ff in m.ffs]
            po_lits = {k: _ref(b) for k, b in m.po_bits.items()}
            return ands, _mk_and, _mk_xor, d_lits, po_lits

        g_ands, g_and, g_xor, gd, gpo = _build_side(gold_m, gq_lit, g_any_lit)
        c_ands, c_and, c_xor, cd, cpo = _build_side(cand_m, cq_lit, c_any_lit)

        g_outs: list[int] = []
        c_outs: list[int] = []
        for sa, ia, sb_, ib, pol in check_eqs:
            if sa == "G" and sb_ == "C":
                g_outs.append(gd[ia])
                c_outs.append(cd[ib] ^ pol)
            elif sa == "G" and sb_ == "K":
                g_outs.append(gd[ia])
                c_outs.append(ib ^ pol)
            elif sa == "C" and sb_ == "K":
                g_outs.append(ib ^ pol)
                c_outs.append(cd[ia])
            elif sa == "G" and sb_ == "G":
                g_outs.append(g_xor(gd[ia], gd[ib] ^ pol))
                c_outs.append(0)
            elif sa == "C" and sb_ == "C":
                g_outs.append(0)
                c_outs.append(c_xor(cd[ia], cd[ib] ^ pol))

        if not is_base:
            for p in gold_m.ports:
                if p["direction"] != "output":
                    continue
                pn = p["name"]
                guard = output_masks.get(pn)
                gg = gpo.get((guard, 0)) if guard else None
                cg = cpo.get((guard, 0)) if guard else None
                for b_idx in range(p["width"]):
                    gv = gpo[(pn, b_idx)]
                    cv = cpo[(pn, b_idx)]
                    if gg is not None and cg is not None:
                        g_outs.append(g_and(gg, gv))
                        c_outs.append(c_and(cg, cv))
                    else:
                        g_outs.append(gv)
                        c_outs.append(cv)

        if not g_outs:
            return True, "trivial"
        ag = work_dir / f"{tag}_g.aig"
        ac = work_dir / f"{tag}_c.aig"
        _write_binary_aiger(ag, num_inputs=num_inputs, latches_next=[], outputs=g_outs, ands=g_ands)
        _write_binary_aiger(ac, num_inputs=num_inputs, latches_next=[], outputs=c_outs, ands=c_ands)

        r2 = run_safe(
            [abc, "-c", f"cec {ag} {ac}"],
            cwd=work_dir,
            timeout=max(5.0, t_sec),
            mem_limit_mb=6144.0,
        )
        out = r2.output
        if "Networks are equivalent" in out:
            return True, "abc_cec_bijection"
        if "Networks are NOT EQUIVALENT" in out:
            return False, "refuted"
        return False, "undecided"

    t0 = time.monotonic()
    if base_only:
        base_check_eqs = eqs if base_eqs is None else base_eqs
        if not base_check_eqs:
            return True, "trivial"
        ok_base, msg_base = _run_direct_aig_cec("base_only_miter", True, base_check_eqs, max(5.0, timeout))
        return (True, "abc_cec_base") if ok_base else (False, f"base:{msg_base}")

    ok_step, msg_step = _run_direct_aig_cec("step_miter", False, eqs, max(10.0, timeout * 0.72))
    if not ok_step:
        return False, f"step:{msg_step}"

    base_check_eqs = eqs if base_eqs is None else base_eqs
    if not base_check_eqs:
        return True, "abc_cec_step_only"
    rem_t = max(8.0, timeout - (time.monotonic() - t0))
    ok_base, msg_base = _run_direct_aig_cec("base_miter", True, base_check_eqs, rem_t)
    if not ok_base:
        return False, f"base:{msg_base}"
    return True, "abc_cec_bijection"


def _build_invariant_strengthened_miter(
    gold_m: _StepModel,
    cand_m: _StepModel,
    proved_eqs: list[_Eq],
    *,
    clock_port: str,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
) -> str | None:
    """Emit a sound 1-reset-cycle sequential miter where every already-proved inductive equation
    `g_i == pol ^ c_j` (or constant) in `proved_eqs` substitutes `g_i`'s fanout when `started == 1`.

    Soundness: `proved_eqs` has already been proved by induction to hold for ALL `t >= 1`.
    Therefore replacing `g_i(t)` with `pol ^ c_j(t)` for `t >= 1` preserves the exact trace
    of all reachable states and outputs while cutting sequential state space dramatically.
    """
    # Map gold FF index -> substituted Verilog expression (for started == 1)
    g_subst: dict[int, str] = {}
    c_const: dict[int, str] = {}
    for sa, ia, sb_, ib, pol in proved_eqs:
        if sa == "G" and sb_ == "C" and ia not in g_subst:
            c_ref = f"cq_{ib}"
            g_subst[ia] = f"~{c_ref}" if pol else c_ref
        elif sa == "G" and sb_ == "K" and ia not in g_subst:
            val = ib ^ pol
            g_subst[ia] = "1'b1" if val else "1'b0"
        elif sa == "C" and sb_ == "K" and ib in (0, 1):
            c_const[ia] = "1'b1" if (ib ^ pol) else "1'b0"

    if not g_subst and not c_const:
        return None

    ins = [p for p in gold_m.ports if p["direction"] == "input"]
    outs = [p for p in gold_m.ports if p["direction"] == "output"]
    lines = [f"module __dp_miter({', '.join(p['name'] for p in ins)}, output trigger);"]
    for p in ins:
        rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        lines.append(f"  input {rng}{p['name']};")
    lines.append("  reg started = 1'b0;")
    lines.append(f"  wire rst_eff = !started ? 1'b{int(reset_active)} : {reset_port};")

    def _pi_expr(k: tuple[str, int], m: _StepModel) -> str:
        pn, bi = k
        if pn == reset_port:
            return "rst_eff"
        w = next(p["width"] for p in m.ports if p["name"] == pn)
        return pn if w == 1 else f"{pn}[{bi}]"

    # Declare FFs for cand and un-substituted gold (keep explicit init!)
    for i, ff in enumerate(cand_m.ffs):
        init_s = f" = 1'b{ff.init}" if ff.init in ("0", "1") else ""
        lines.append(f"  reg cq_{i}{init_s};")
    for i, ff in enumerate(gold_m.ffs):
        init_s = f" = 1'b{ff.init}" if ff.init in ("0", "1") else ""
        lines.append(f"  reg gq_{i}{init_s};")
    for idx_a in range(len(gold_m.any_bits)):
        lines.append(f"  wire g_any_{idx_a} = $anyseq;")
    for idx_a in range(len(cand_m.any_bits)):
        lines.append(f"  wire c_any_{idx_a} = $anyseq;")

    def _emit_side(m: _StepModel, prefix: str, q_exprs: list[str]) -> tuple[list[str], dict[tuple[str, int], str]]:
        wname: dict[int, str] = {}
        for k, b in m.pi_bits.items():
            wname[b] = _pi_expr(k, m)
        for i, ff in enumerate(m.ffs):
            wname[ff.q_bit] = q_exprs[i]
        for idx_a, ab in enumerate(m.any_bits):
            wname[ab] = f"{prefix}_any_{idx_a}"

        def _ref(x: int | str) -> str:
            if isinstance(x, str):
                return "1'b1" if x == "1" else "1'b0"
            return wname.get(x, "1'b0")

        for g_idx, (y, ct, inps) in enumerate(m.gates):
            yn = f"{prefix}_n{g_idx}"
            wname[y] = yn
            a = _ref(inps[0])
            if ct == "$_NOT_":
                expr = f"~{a}"
            elif ct == "$_BUF_":
                expr = a
            elif ct == "$_AND_":
                expr = f"({a} & {_ref(inps[1])})"
            elif ct == "$_NAND_":
                expr = f"~({a} & {_ref(inps[1])})"
            elif ct == "$_OR_":
                expr = f"({a} | {_ref(inps[1])})"
            elif ct == "$_NOR_":
                expr = f"~({a} | {_ref(inps[1])})"
            elif ct == "$_XOR_":
                expr = f"({a} ^ {_ref(inps[1])})"
            elif ct == "$_XNOR_":
                expr = f"~({a} ^ {_ref(inps[1])})"
            elif ct == "$_ANDNOT_":
                expr = f"({a} & ~{_ref(inps[1])})"
            elif ct == "$_ORNOT_":
                expr = f"({a} | ~{_ref(inps[1])})"
            elif ct == "$_MUX_":
                expr = f"({_ref(inps[2])} ? {_ref(inps[1])} : {a})"
            elif ct == "$_NMUX_":
                expr = f"~({_ref(inps[2])} ? {_ref(inps[1])} : {a})"
            else:
                expr = "1'b0"
            lines.append(f"  wire {yn} = {expr};")

        d_refs = [_ref(ff.d_bit) for ff in m.ffs]
        po_refs = {k: _ref(b) for k, b in m.po_bits.items()}
        return d_refs, po_refs

    cq_eff = [
        (f"(started ? {c_const[i]} : cq_{i})" if i in c_const else f"cq_{i}")
        for i in range(len(cand_m.ffs))
    ]
    gq_eff = [
        (f"(started ? {g_subst[i]} : gq_{i})" if i in g_subst else f"gq_{i}")
        for i in range(len(gold_m.ffs))
    ]
    cd_refs, cpo_refs = _emit_side(cand_m, "c", cq_eff)
    gd_refs, gpo_refs = _emit_side(gold_m, "g", gq_eff)

    edge_kw = "negedge" if (gold_m.ffs and gold_m.ffs[0].clk_edge == "N") else "posedge"
    lines.append(f"  always @({edge_kw} {clock_port}) begin")
    lines.append("    started <= 1'b1;")
    for i in range(len(cand_m.ffs)):
        lines.append(f"    cq_{i} <= {cd_refs[i]};")
    for i in range(len(gold_m.ffs)):
        # Substituted gold FFs are only used at cycle 0 (`started == 0`), skip updating them after!
        if i not in g_subst:
            lines.append(f"    gq_{i} <= {gd_refs[i]};")
    lines.append("  end")

    diff_terms: list[str] = []
    for p in outs:
        pn = p["name"]
        guard = output_masks.get(pn)
        g_ref = gpo_refs.get((guard, 0), "1'b1") if guard else None
        for b_idx in range(p["width"]):
            t = f"({gpo_refs[(pn, b_idx)]} ^ {cpo_refs[(pn, b_idx)]})"
            diff_terms.append(f"({g_ref} & {t})" if g_ref else t)
    trig_rhs = " | ".join(diff_terms) if diff_terms else "1'b0"
    lines.append(f"  assign trigger = started && ({trig_rhs});")
    lines.append("endmodule\n")
    return "\n".join(lines)


def _prove_two_copy_reset_noninterference(
    gold_m: _StepModel,
    reset_ctrl_gold_idxs: set[int],
    *,
    clock_port: str,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
    work_dir: Path,
    timeout: float,
) -> tuple[bool, str]:
    """Lemma 2 of `SEQ_NONINTERF_BIJECTION`: prove two identical copies of `gold` starting at
    `t = 1` with identical post-reset `reset_ctrl_gold_idxs` state and ARBITRARY independent
    values on all remaining unreset FFs produce identical masked outputs for ALL `t >= 1`.

    Because both copies share the exact same gate netlist, arithmetic cones collapse structurally
    and `rIC3` / `abc dprove` discharges 20k-gate unreset pipelines in seconds!
    """
    yosys = resolve_tool("yosys")
    ins = [p for p in gold_m.ports if p["direction"] == "input"]
    outs = [p for p in gold_m.ports if p["direction"] == "output"]
    lines = [f"module __ni_miter({', '.join(p['name'] for p in ins)}, output trigger);"]
    for p in ins:
        rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        lines.append(f"  input {rng}{p['name']};")
    lines.append("  reg started = 1'b0;")
    lines.append(f"  wire rst_eff = !started ? 1'b{int(reset_active)} : {reset_port};")

    def _pi_expr(k: tuple[str, int]) -> str:
        pn, bi = k
        if pn == reset_port:
            return "rst_eff"
        w = next(p["width"] for p in gold_m.ports if p["name"] == pn)
        return pn if w == 1 else f"{pn}[{bi}]"

    for side in ("a", "b"):
        for i, ff in enumerate(gold_m.ffs):
            init_s = f" = 1'b{ff.init}" if ff.init in ("0", "1") else ""
            lines.append(f"  reg {side}q_{i}{init_s};")
        for idx_a in range(len(gold_m.any_bits)):
            lines.append(f"  wire {side}_any_{idx_a} = $anyseq;")
    for i in range(len(gold_m.ffs)):
        if i not in reset_ctrl_gold_idxs:
            lines.append(f"  wire u2_init_{i} = $anyseq;")

    def _emit_copy(side: str) -> tuple[list[str], dict[tuple[str, int], str]]:
        wname: dict[int, str] = {}
        for k, b in gold_m.pi_bits.items():
            wname[b] = _pi_expr(k)
        for i, ff in enumerate(gold_m.ffs):
            wname[ff.q_bit] = f"{side}q_{i}"
        for idx_a, ab in enumerate(gold_m.any_bits):
            wname[ab] = f"{side}_any_{idx_a}"

        def _ref(x: int | str) -> str:
            if isinstance(x, str):
                return "1'b1" if x == "1" else "1'b0"
            return wname.get(x, "1'b0")

        for g_idx, (y, ct, inps) in enumerate(gold_m.gates):
            yn = f"{side}_n{g_idx}"
            wname[y] = yn
            a = _ref(inps[0])
            if ct == "$_NOT_":
                expr = f"~{a}"
            elif ct == "$_BUF_":
                expr = a
            elif ct == "$_AND_":
                expr = f"({a} & {_ref(inps[1])})"
            elif ct == "$_NAND_":
                expr = f"~({a} & {_ref(inps[1])})"
            elif ct == "$_OR_":
                expr = f"({a} | {_ref(inps[1])})"
            elif ct == "$_NOR_":
                expr = f"~({a} | {_ref(inps[1])})"
            elif ct == "$_XOR_":
                expr = f"({a} ^ {_ref(inps[1])})"
            elif ct == "$_XNOR_":
                expr = f"~({a} ^ {_ref(inps[1])})"
            elif ct == "$_ANDNOT_":
                expr = f"({a} & ~{_ref(inps[1])})"
            elif ct == "$_ORNOT_":
                expr = f"({a} | ~{_ref(inps[1])})"
            elif ct == "$_MUX_":
                expr = f"({_ref(inps[2])} ? {_ref(inps[1])} : {a})"
            elif ct == "$_NMUX_":
                expr = f"~({_ref(inps[2])} ? {_ref(inps[1])} : {a})"
            else:
                expr = "1'b0"
            lines.append(f"  wire {yn} = {expr};")

        return [_ref(ff.d_bit) for ff in gold_m.ffs], {k: _ref(b) for k, b in gold_m.po_bits.items()}

    ad_refs, apo_refs = _emit_copy("a")
    bd_refs, bpo_refs = _emit_copy("b")
    edge_kw = "negedge" if (gold_m.ffs and gold_m.ffs[0].clk_edge == "N") else "posedge"
    lines.append(f"  always @({edge_kw} {clock_port}) begin")
    lines.append("    started <= 1'b1;")
    for i in range(len(gold_m.ffs)):
        lines.append(f"    aq_{i} <= {ad_refs[i]};")
        if i in reset_ctrl_gold_idxs:
            lines.append(f"    bq_{i} <= !started ? {ad_refs[i]} : {bd_refs[i]};")
        else:
            lines.append(f"    bq_{i} <= !started ? u2_init_{i} : {bd_refs[i]};")
    lines.append("  end")

    diff_terms: list[str] = []
    for p in outs:
        pn = p["name"]
        guard = output_masks.get(pn)
        g_ref = apo_refs.get((guard, 0)) if guard else None
        for b_idx in range(p["width"]):
            t = f"({apo_refs[(pn, b_idx)]} ^ {bpo_refs[(pn, b_idx)]})"
            diff_terms.append(f"({g_ref} & {t})" if g_ref else t)
    trig_rhs = " | ".join(diff_terms) if diff_terms else "1'b0"
    lines.append(f"  assign trigger = started && ({trig_rhs});")
    lines.append("endmodule\n")

    ni_v = work_dir / "ni_miter.v"
    ni_aig = work_dir / "ni_miter.aig"
    ni_v.write_text("\n".join(lines), encoding="utf-8")
    r1 = run_safe(
        [
            yosys, "-q", "-p",
            f"read_verilog -formal -sv {ni_v}; prep -top __ni_miter -flatten; "
            f"async2sync; dffunmap; techmap; setundef -anyseq; aigmap; opt_clean; write_aiger -zinit {ni_aig}",
        ],
        cwd=work_dir,
        timeout=min(25.0, timeout * 0.4),
        mem_limit_mb=6144.0,
    )
    if r1.returncode != 0 or not ni_aig.is_file():
        return False, "ni_aig_fail"

    # Race rIC3 || abc dprove on identical-netlist 2-copy miter
    rem = max(5.0, timeout * 0.6)
    try:
        ric3 = resolve_tool("rIC3")
        rr = run_safe([ric3, "-e", "ic3", "--ic3-inn", str(ni_aig)], cwd=work_dir, timeout=min(15.0, rem * 0.6), mem_limit_mb=6144.0)
        if rr.returncode == 20 or "\nUNSAT" in ("\n" + rr.output):
            return True, "ric3_noninterf"
        if rr.returncode == 10 or "\nSAT" in ("\n" + rr.output):
            return False, "ni_refuted"
    except FileNotFoundError:
        pass
    abc = resolve_tool("yosys-abc")
    ra = run_safe([abc, "-c", f"read_aiger {ni_aig}; dprove"], cwd=work_dir, timeout=max(5.0, rem * 0.5), mem_limit_mb=6144.0)
    if any(k in ra.output for k in ("Networks are equivalent", "Property proved", "UNSATISFIABLE")):
        return True, "abc_noninterf"
    return False, "ni_undecided"


def _sat_guided_witness_discovery(
    gold_m: _StepModel,
    cand_m: _StepModel,
    known: dict[int, tuple[int, int]],
    *,
    clock_port: str,
    reset_port: str,
    reset_active: int,
    budget_s: float = 6.0,
) -> tuple[dict[int, tuple[int, int]], list[_Eq]]:
    """Pair remaining dormant / rare-enable / replica FFs via warm-injection + incremental SAT witnesses.

    Given `known` matched pairs `{gold_ff_idx: (cand_ff_idx, pol)}`:
      1. Brief warm-state random injection (`burst=4,16`) setting matched FFs identically to random 64-bit words.
      2. Incremental CaDiCaL 1-step toggle-witness discovery (skipping FFs already toggled by earlier witnesses,
         splitting colliding buckets in 64-vector chunks, collapsing UNSAT-identical duplicate-replica classes
         with SAT equality clauses `g_q[g0] == g_q[gi]` so downstream register banks unlock immediately).
    Strictly untrusted proposal: every returned equation is formally checked downstream.
    """
    n_g = len(gold_m.ffs)
    n_c = len(cand_m.ffs)
    known = dict(known)
    extra_c_eqs: list[_Eq] = []
    if not known or len(known) >= n_g:
        return known, extra_c_eqs

    deadline = time.monotonic() + max(0.5, float(budget_s))
    rng = random.Random(20261214)
    g_nxt, g_pi, g_ffq, g_ffd, _, g_ops = _compile_dense_sim(gold_m)
    c_nxt, c_pi, c_ffq, c_ffd, _, c_ops = _compile_dense_sim(cand_m)
    in_ports = [p for p in gold_m.ports if p["direction"] == "input" and p["name"] != clock_port]

    # Phase A: quick warm-state random injection (catches multi-cycle opcodes in ~0.2s)
    if (n_g - len(known)) <= 512:
        for burst in (4, 16):
            if time.monotonic() >= deadline:
                return known, extra_c_eqs
            unm_g = [i for i in range(n_g) if i not in known]
            used_c = {ci for ci, _ in known.values()}
            unm_c = [i for i in range(n_c) if i not in used_c]
            if not unm_g or not unm_c:
                return known, extra_c_eqs
            g_vals = [0] * g_nxt
            g_vals[1] = _MASK64
            c_vals = [0] * c_nxt
            c_vals[1] = _MASK64
            g_sigs: list[list[int]] = [[] for _ in unm_g]
            c_sigs: list[list[int]] = [[] for _ in unm_c]
            for cyc in range(48):
                if cyc % burst == 0:
                    for gi, (ci, pol) in known.items():
                        rv = rng.getrandbits(64)
                        g_vals[g_ffq[gi]] = rv
                        c_vals[c_ffq[ci]] = (rv ^ _MASK64) if pol else rv
                    for gi in unm_g:
                        g_vals[g_ffq[gi]] = 0
                    for ci in unm_c:
                        c_vals[c_ffq[ci]] = 0
                for p in in_ports:
                    pn = p["name"]
                    for bi in range(p["width"]):
                        v = (0 if reset_active == 1 else _MASK64) if pn == reset_port else rng.getrandbits(64)
                        if (pn, bi) in g_pi:
                            g_vals[g_pi[(pn, bi)]] = v
                        if (pn, bi) in c_pi:
                            c_vals[c_pi[(pn, bi)]] = v
                _eval_gates_u64_dense(g_ops, g_vals)
                _eval_gates_u64_dense(c_ops, c_vals)
                gn = [g_vals[s] for s in g_ffd]
                cn = [c_vals[s] for s in c_ffd]
                for gi, nv in enumerate(gn):
                    g_vals[g_ffq[gi]] = nv
                for ci, nv in enumerate(cn):
                    c_vals[c_ffq[ci]] = nv
                for k_i, gi in enumerate(unm_g):
                    g_sigs[k_i].append(g_vals[g_ffq[gi]])
                for k_i, ci in enumerate(unm_c):
                    c_sigs[k_i].append(c_vals[c_ffq[ci]])
            gb_w: dict[tuple[int, ...], list[int]] = defaultdict(list)
            cb_w: dict[tuple[int, ...], list[int]] = defaultdict(list)
            for k_i, gi in enumerate(unm_g):
                s = tuple(g_sigs[k_i])
                if any(x != 0 for x in s) and any(x != _MASK64 for x in s):
                    gb_w[s].append(gi)
            for k_i, ci in enumerate(unm_c):
                s = tuple(c_sigs[k_i])
                if any(x != 0 for x in s) and any(x != _MASK64 for x in s):
                    cb_w[s].append(ci)
            for s, gl in gb_w.items():
                if len(gl) == 1:
                    cl = cb_w.get(s)
                    if cl and len(cl) == 1:
                        known[gl[0]] = (cl[0], 0)
                    else:
                        cl2 = cb_w.get(tuple(x ^ _MASK64 for x in s))
                        if cl2 and len(cl2) == 1:
                            known[gl[0]] = (cl2[0], 1)

    if len(known) >= n_g or time.monotonic() >= deadline:
        return known, extra_c_eqs

    # Phase B: Incremental SAT-Guided Witness Discovery + Chunked Splitting + Replica Collapse
    sat = _SatBuilder()
    try:
        pi_lits = {k: sat.fresh() for k in gold_m.pi_bits}
        g_q_lits = [sat.fresh() for _ in gold_m.ffs]
        g_d_lits, _ = sat.encode_model(gold_m, pi_lits, g_q_lits)
        rst_lit = pi_lits.get((reset_port, 0))
        rst_deact_a = [-rst_lit if reset_active == 1 else rst_lit] if rst_lit else []

        # Enforce any pre-existing many-gold-to-one-cand replica equalities in SAT
        c_to_g_rep: dict[int, tuple[int, int]] = {}
        for gi, (ci, pol) in known.items():
            prev = c_to_g_rep.get(ci)
            if prev is None:
                c_to_g_rep[ci] = (gi, pol)
            else:
                g0, p0 = prev
                lit_a = g_q_lits[g0]
                lit_b = -g_q_lits[gi] if (pol ^ p0) else g_q_lits[gi]
                sat.solver.add_clause([-lit_a, lit_b])
                sat.solver.add_clause([lit_a, -lit_b])

        # Compute each FF's natural post-reset value (`rst = reset_active` at cycle 0) via 64-lane sim (~0.01s).
        # Using `base_rst` (holding unmatched FFs at their natural post-reset values instead of uniform 0/1)
        # unlocks registers gated by reset-high control bits (e.g. RISC-V `priv_mode=2'b11`, HLS `flags[3]=1`)!
        g_rv = [0] * g_nxt
        g_rv[1] = _MASK64
        c_rv = [0] * c_nxt
        c_rv[1] = _MASK64
        for i, ff in enumerate(gold_m.ffs):
            g_rv[g_ffq[i]] = 0 if ff.init == "0" else (_MASK64 if ff.init == "1" else rng.getrandbits(64))
        for i, ff in enumerate(cand_m.ffs):
            c_rv[c_ffq[i]] = 0 if ff.init == "0" else (_MASK64 if ff.init == "1" else rng.getrandbits(64))
        for p in in_ports:
            pn = p["name"]
            for bi in range(p["width"]):
                v = (_MASK64 if reset_active == 1 else 0) if pn == reset_port else rng.getrandbits(64)
                if (pn, bi) in g_pi:
                    g_rv[g_pi[(pn, bi)]] = v
                if (pn, bi) in c_pi:
                    c_rv[c_pi[(pn, bi)]] = v
        _eval_gates_u64_dense(g_ops, g_rv)
        _eval_gates_u64_dense(c_ops, c_rv)
        rst_g = [1 if g_rv[g_ffd[i]] == _MASK64 else 0 for i in range(n_g)]
        rst_c = [1 if c_rv[c_ffd[i]] == _MASK64 else 0 for i in range(n_c)]

        const_g: dict[int, int] = {}
        tried_const_scan = False
        for _rnd in range(24):
            if time.monotonic() >= deadline:
                break
            unm_g = [i for i in range(n_g) if i not in known and i not in const_g]
            used_c = {ci for ci, _ in known.values()} | {e[1] for e in extra_c_eqs if e[0] == "C"}
            unm_c = [i for i in range(n_c) if i not in used_c]
            if not unm_g or not unm_c:
                break

            const_a = [(g_q_lits[gi] if kv else -g_q_lits[gi]) for gi, kv in const_g.items()]
            # Polarity-preserving reset-consistent baselines:
            #   uv=0 (`base_rst`):     Q_G[i] = rst_g[i],     Q_C[j] = rst_c[j]
            #   uv=1 (`base_inv_rst`): Q_G[i] = 1 - rst_g[i], Q_C[j] = 1 - rst_c[j]
            # Whenever `G_i == C_j ^ pol` and reset sets `rst_g[i] == rst_c[j] ^ pol`, BOTH baselines
            # satisfy `Q_G[i] == Q_C[j] ^ pol` identically (unlike uniform 0/1 which breaks `pol=1`)!
            base_rst = rst_deact_a + [(g_q_lits[gi] if rst_g[gi] else -g_q_lits[gi]) for gi in unm_g] + const_a
            base_inv = rst_deact_a + [(-g_q_lits[gi] if rst_g[gi] else g_q_lits[gi]) for gi in unm_g] + const_a
            known_keys = list(known.keys())
            all_vecs: list[tuple[dict[tuple[str, int], int], dict[int, int], int]] = []
            seen_dr: set[int] = set()
            seen_di: set[int] = set()

            def _eval_mark_gold(batch: list[tuple[dict[tuple[str, int], int], dict[int, int], int]]) -> None:
                lm = (1 << len(batch)) - 1
                gv = [0] * g_nxt
                gv[1] = _MASK64
                m0 = sum((1 << li) for li, (_, _, uv) in enumerate(batch) if uv == 0)
                m1 = sum((1 << li) for li, (_, _, uv) in enumerate(batch) if uv == 1)
                for gi_u in unm_g:
                    gv[g_ffq[gi_u]] = m0 if rst_g[gi_u] else m1
                for gi_c, kv in const_g.items():
                    gv[g_ffq[gi_c]] = lm if kv else 0
                for gi_k in known_keys:
                    w = sum((1 << li) for li, (_, kqv, _) in enumerate(batch) if kqv.get(gi_k, 0))
                    gv[g_ffq[gi_k]] = w
                for kp in pi_lits:
                    w = sum((1 << li) for li, (piv, _, _) in enumerate(batch) if piv.get(kp, 0))
                    if kp in g_pi:
                        gv[g_pi[kp]] = w
                _eval_gates_u64_dense(g_ops, gv)
                for gi_u in unm_g:
                    dv = gv[g_ffd[gi_u]]
                    if m0 and (((~dv) if rst_g[gi_u] else dv) & m0):
                        seen_dr.add(gi_u)
                    if m1 and ((dv if rst_g[gi_u] else (~dv)) & m1):
                        seen_di.add(gi_u)

            cbud = 12_000 if len(unm_g) <= 96 else 2_000
            pending_b: list[tuple[dict[tuple[str, int], int], dict[int, int], int]] = []
            for gi in unm_g:
                if time.monotonic() >= deadline or len(all_vecs) >= 512:
                    break
                want_r = -g_d_lits[gi] if rst_g[gi] else g_d_lits[gi]
                want_i = g_d_lits[gi] if rst_g[gi] else -g_d_lits[gi]
                for unm_val, b_a, want_d, seen_s in (
                    (0, base_rst, want_r, seen_dr),
                    (1, base_inv, want_i, seen_di),
                ):
                    if gi in seen_s or time.monotonic() >= deadline:
                        continue
                    sat.solver.conf_budget(cbud)
                    if sat.solver.solve_limited(assumptions=b_a + [want_d]) is True:
                        mod = set(sat.solver.get_model() or [])
                        vi = (
                            {k: (1 if v in mod else 0) for k, v in pi_lits.items()},
                            {k: (1 if g_q_lits[k] in mod else 0) for k in known_keys},
                            unm_val,
                        )
                        all_vecs.append(vi)
                        pending_b.append(vi)
                        seen_s.add(gi)
                        if len(pending_b) >= 32:
                            _eval_mark_gold(pending_b)
                            pending_b.clear()
            if pending_b:
                _eval_mark_gold(pending_b)
                pending_b.clear()

            def _scan_dead_consts() -> int:
                nonlocal tried_const_scan
                if tried_const_scan or len(unm_g) > 96 or time.monotonic() >= deadline:
                    return 0
                tried_const_scan = True
                found_c = 0
                # First detect unconditionally dead-constant FFs (`D[gi] != k` UNSAT under `!rst` alone)
                for gi in unm_g:
                    if time.monotonic() >= deadline:
                        break
                    sat.solver.conf_budget(4_000)
                    if sat.solver.solve_limited(assumptions=rst_deact_a + [g_d_lits[gi]]) is False:
                        const_g[gi] = 0
                        sat.solver.add_clause([-g_q_lits[gi]])
                        extra_c_eqs.append(("G", gi, "K", 0, 0))
                        found_c += 1
                        continue
                    sat.solver.conf_budget(4_000)
                    if sat.solver.solve_limited(assumptions=rst_deact_a + [-g_d_lits[gi]]) is False:
                        const_g[gi] = 1
                        sat.solver.add_clause([g_q_lits[gi]])
                        extra_c_eqs.append(("G", gi, "K", 1, 0))
                        found_c += 1
                if found_c > 0:
                    return found_c
                # If ALL remaining `<= 32` `unm_g` FFs are mutually self-inductive constants at `rst_g`
                # (e.g. M-mode-only RISC-V `priv_mode=2'b11`, `mstack_q=2'b11`), prove via `base_rst`!
                if len(unm_g) <= 32:
                    all_hold = True
                    for gi in unm_g:
                        if time.monotonic() >= deadline:
                            all_hold = False
                            break
                        want_flip = -g_d_lits[gi] if rst_g[gi] else g_d_lits[gi]
                        sat.solver.conf_budget(6_000)
                        if sat.solver.solve_limited(assumptions=base_rst + [want_flip]) is not False:
                            all_hold = False
                            break
                    if all_hold:
                        for gi in unm_g:
                            kv = rst_g[gi]
                            const_g[gi] = kv
                            sat.solver.add_clause([g_q_lits[gi] if kv else -g_q_lits[gi]])
                            extra_c_eqs.append(("G", gi, "K", kv, 0))
                            found_c += 1
                        if len(unm_c) <= 32:
                            for ci in unm_c:
                                extra_c_eqs.append(("C", ci, "K", rst_c[ci], 0))
                return found_c

            if not all_vecs:
                if _scan_dead_consts() > 0:
                    continue
                break

            c_rep_map = {e[1]: (e[3], e[4]) for e in extra_c_eqs if e[0] == "C" and e[2] == "C"}

            def _eval_and_bucket(vecs: list[tuple[dict[tuple[str, int], int], dict[int, int], int]]):
                gs_l: list[list[int]] = [[] for _ in unm_g]
                cs_l: list[list[int]] = [[] for _ in unm_c]
                clens: list[int] = []
                for off in range(0, len(vecs), 64):
                    chunk = vecs[off : off + 64]
                    clens.append(len(chunk))
                    lmask = (1 << len(chunk)) - 1
                    g_vals = [0] * g_nxt
                    g_vals[1] = _MASK64
                    c_vals = [0] * c_nxt
                    c_vals[1] = _MASK64
                    m0_c = sum((1 << ln_i) for ln_i, (_, _, uv) in enumerate(chunk) if uv == 0)
                    m1_c = sum((1 << ln_i) for ln_i, (_, _, uv) in enumerate(chunk) if uv == 1)
                    for gi_u in unm_g:
                        g_vals[g_ffq[gi_u]] = m0_c if rst_g[gi_u] else m1_c
                    for gi_c, kv in const_g.items():
                        g_vals[g_ffq[gi_c]] = lmask if kv else 0
                    for ci_u in unm_c:
                        c_vals[c_ffq[ci_u]] = m0_c if rst_c[ci_u] else m1_c
                    for gi_k, (ci_k, pol_k) in known.items():
                        w = sum((1 << ln_i) for ln_i, (_, kqv, _) in enumerate(chunk) if kqv.get(gi_k, 0))
                        g_vals[g_ffq[gi_k]] = w
                        c_vals[c_ffq[ci_k]] = (w ^ lmask) if pol_k else w
                    for ci_d, (ci_r, pol_r) in c_rep_map.items():
                        c_vals[c_ffq[ci_d]] = (c_vals[c_ffq[ci_r]] ^ lmask) if pol_r else c_vals[c_ffq[ci_r]]
                    for k_pi in pi_lits:
                        w = sum((1 << ln_i) for ln_i, (piv, _, _) in enumerate(chunk) if piv.get(k_pi, 0))
                        if k_pi in g_pi:
                            g_vals[g_pi[k_pi]] = w
                        if k_pi in c_pi:
                            c_vals[c_pi[k_pi]] = w
                    _eval_gates_u64_dense(g_ops, g_vals)
                    _eval_gates_u64_dense(c_ops, c_vals)
                    for idx_k, gi_u in enumerate(unm_g):
                        gs_l[idx_k].append(g_vals[g_ffd[gi_u]] & lmask)
                    for idx_k, ci_u in enumerate(unm_c):
                        cs_l[idx_k].append(c_vals[c_ffd[ci_u]] & lmask)
                gb_l: dict[tuple[int, ...], list[int]] = defaultdict(list)
                cb_l: dict[tuple[int, ...], list[int]] = defaultdict(list)
                for idx_k, gi_u in enumerate(unm_g):
                    gb_l[tuple(gs_l[idx_k])].append(gi_u)
                for idx_k, ci_u in enumerate(unm_c):
                    cb_l[tuple(cs_l[idx_k])].append(ci_u)
                return gb_l, cb_l, clens

            gb, cb, chunk_lens = _eval_and_bucket(all_vecs)
            # Chunked bucket splitting (64 witnesses per chunk, up to 5 rounds) + mutual replica detection!
            cand_dup_buckets: dict[tuple[int, ...], list[int]] = {}
            for _sp_rnd in range(5):
                if time.monotonic() >= deadline:
                    break
                split_vecs: list[tuple[dict[tuple[str, int], int], dict[int, int], int]] = []
                cand_dup_buckets.clear()
                for s_k, gl in gb.items():
                    if len(gl) < 2 or len(gl) > 400 or time.monotonic() >= deadline:
                        continue
                    if all(x == 0 for x in s_k) or all(x == ((1 << clen) - 1) for x, clen in zip(s_k, chunk_lens)):
                        continue
                    g0 = gl[0]
                    all_unsat = True
                    for g_other in gl[1:]:
                        if time.monotonic() >= deadline or len(split_vecs) >= 64:
                            all_unsat = False
                            break
                        diff_lit = sat.mk_xor(g_d_lits[g0], g_d_lits[g_other])
                        if diff_lit == -1:
                            continue
                        found_diff = False
                        for unm_val, b_a in ((0, base_rst), (1, base_inv)):
                            sat.solver.conf_budget(2_000)
                            res_d = sat.solver.solve_limited(assumptions=b_a + [diff_lit])
                            if res_d is True:
                                mod_s = set(sat.solver.get_model() or [])
                                split_vecs.append((
                                    {k: (1 if v in mod_s else 0) for k, v in pi_lits.items()},
                                    {k: (1 if g_q_lits[k] in mod_s else 0) for k in known_keys},
                                    unm_val,
                                ))
                                found_diff = True
                                all_unsat = False
                                break
                            elif res_d is None:
                                all_unsat = False
                        if found_diff:
                            all_unsat = False
                            break
                    if all_unsat and len(gl) <= 32:
                        cand_dup_buckets[s_k] = gl
                    if len(split_vecs) >= 64:
                        break
                if not split_vecs:
                    break
                all_vecs.extend(split_vecs)
                gb, cb, chunk_lens = _eval_and_bucket(all_vecs)

            # Confirm true mutual-inductive duplicate-replica clusters (e.g. instr_rdata_id/alu_id
            # OR Ibex 2-bit privilege-mode cluster priv_lvl_q/mpp/priv_mode_id/mstack_q where
            # bit[0]==bit[1] mutually!) with ALL OTHER FFs completely FREE!
            unsat_dup_sigs: set[tuple[int, ...]] = set()
            if cand_dup_buckets and time.monotonic() < deadline:
                active_dups = dict(cand_dup_buckets)
                for _fix_it in range(4):
                    if not active_dups or time.monotonic() >= deadline:
                        break
                    eq_all_a: list[int] = []
                    for gl_d in active_dups.values():
                        g0_d = gl_d[0]
                        for go_d in gl_d[1:]:
                            eq_all_a.append(-sat.mk_xor(g_q_lits[g0_d], g_q_lits[go_d]))
                    bad_keys: list[tuple[int, ...]] = []
                    for s_k, gl_d in active_dups.items():
                        if time.monotonic() >= deadline:
                            bad_keys.append(s_k)
                            continue
                        g0_d = gl_d[0]
                        ok_cls = True
                        for go_d in gl_d[1:]:
                            diff_lit = sat.mk_xor(g_d_lits[g0_d], g_d_lits[go_d])
                            if diff_lit == -1:
                                continue
                            sat.solver.conf_budget(4_000)
                            if sat.solver.solve_limited(assumptions=rst_deact_a + eq_all_a + [diff_lit]) is not False:
                                ok_cls = False
                                break
                        if not ok_cls:
                            bad_keys.append(s_k)
                    if not bad_keys:
                        unsat_dup_sigs.update(active_dups.keys())
                        break
                    for bk in bad_keys:
                        active_dups.pop(bk, None)

            added = 0
            for s, gl in gb.items():
                if all(x == 0 for x in s) or all(x == ((1 << clen) - 1) for x, clen in zip(s, chunk_lens)):
                    continue
                cl = cb.get(s)
                pol_m = 0
                if not cl:
                    ns = tuple(x ^ ((1 << clen) - 1) for x, clen in zip(s, chunk_lens))
                    cl = cb.get(ns)
                    pol_m = 1
                if not cl:
                    continue
                if len(gl) == 1 and len(cl) == 1:
                    known[gl[0]] = (cl[0], pol_m)
                    added += 1
                elif len(gl) == len(cl) and len(gl) <= 32 and s in unsat_dup_sigs:
                    # UNSAT-verified mutual-inductive duplicate-replica class
                    c0 = cl[0]
                    g0_r = gl[0]
                    for gi_d in gl:
                        known[gi_d] = (c0, pol_m)
                        added += 1
                        if gi_d != g0_r:
                            sat.solver.add_clause([-g_q_lits[g0_r], g_q_lits[gi_d]])
                            sat.solver.add_clause([g_q_lits[g0_r], -g_q_lits[gi_d]])
                    for ci_d in cl[1:]:
                        extra_c_eqs.append(("C", ci_d, "C", c0, 0))

            # Multi-cycle witness rollout (24 cycles from SAT witness states) when 1-step buckets collide
            # (e.g. carry/borrow chains `r - 1` / `r + 1` where upper bits flip together on cycle 0 and
            # unzip 1 bit per cycle on cycles 1..23!).
            if added == 0 and all_vecs and time.monotonic() < deadline:
                roll_vecs = [v for v in all_vecs if v[2] == 0][:64] or all_vecs[:64]
                lmask_r = (1 << len(roll_vecs)) - 1
                g_vals = [0] * g_nxt
                g_vals[1] = _MASK64
                c_vals = [0] * c_nxt
                c_vals[1] = _MASK64
                m0_r = sum((1 << ln_i) for ln_i, (_, _, uv) in enumerate(roll_vecs) if uv == 0)
                m1_r = sum((1 << ln_i) for ln_i, (_, _, uv) in enumerate(roll_vecs) if uv == 1)
                for gi_u in unm_g:
                    g_vals[g_ffq[gi_u]] = m0_r if rst_g[gi_u] else m1_r
                for gi_c, kv in const_g.items():
                    g_vals[g_ffq[gi_c]] = lmask_r if kv else 0
                for ci_u in unm_c:
                    c_vals[c_ffq[ci_u]] = m0_r if rst_c[ci_u] else m1_r
                for gi_k, (ci_k, pol_k) in known.items():
                    w = sum((1 << ln_i) for ln_i, (_, kqv, _) in enumerate(roll_vecs) if kqv.get(gi_k, 0))
                    g_vals[g_ffq[gi_k]] = w
                    c_vals[c_ffq[ci_k]] = (w ^ lmask_r) if pol_k else w
                for ci_d, (ci_r, pol_r) in c_rep_map.items():
                    c_vals[c_ffq[ci_d]] = (c_vals[c_ffq[ci_r]] ^ lmask_r) if pol_r else c_vals[c_ffq[ci_r]]

                init_kq_w = {
                    gi_k: sum((1 << ln_i) for ln_i, (_, kqv, _) in enumerate(roll_vecs) if kqv.get(gi_k, 0))
                    for gi_k in known
                }
                init_pi_w = {
                    k_pi: sum((1 << ln_i) for ln_i, (piv, _, _) in enumerate(roll_vecs) if piv.get(k_pi, 0))
                    for k_pi in pi_lits
                }
                port_w_lookup = {p["name"]: int(p["width"]) for p in in_ports}
                hold_lanes = (1 << (len(roll_vecs) // 2)) - 1
                free_lanes = lmask_r ^ hold_lanes
                gs_r: list[list[int]] = [[] for _ in unm_g]
                cs_r: list[list[int]] = [[] for _ in unm_c]
                for cyc_r in range(24):
                    if cyc_r > 0 and hold_lanes:
                        # On `hold_lanes`, re-inject exact SAT `known` state so carry/borrow chains fire every cycle!
                        for gi_k, (ci_k, pol_k) in known.items():
                            w_h = init_kq_w[gi_k] & hold_lanes
                            g_vals[g_ffq[gi_k]] = (g_vals[g_ffq[gi_k]] & free_lanes) | w_h
                            c_h = (w_h ^ hold_lanes) if pol_k else w_h
                            c_vals[c_ffq[ci_k]] = (c_vals[c_ffq[ci_k]] & free_lanes) | c_h
                        for ci_d, (ci_r, pol_r) in c_rep_map.items():
                            c_vals[c_ffq[ci_d]] = (c_vals[c_ffq[ci_r]] ^ lmask_r) if pol_r else c_vals[c_ffq[ci_r]]
                    for k_pi in pi_lits:
                        pn_r = k_pi[0]
                        if cyc_r == 0:
                            w = init_pi_w[k_pi]
                        elif pn_r == reset_port:
                            w = 0 if reset_active == 1 else lmask_r
                        else:
                            w = (init_pi_w[k_pi] & hold_lanes) | (rng.getrandbits(64) & free_lanes)
                        if k_pi in g_pi:
                            g_vals[g_pi[k_pi]] = w
                        if k_pi in c_pi:
                            c_vals[c_pi[k_pi]] = w
                    _eval_gates_u64_dense(g_ops, g_vals)
                    _eval_gates_u64_dense(c_ops, c_vals)
                    gn_r = [g_vals[s] & lmask_r for s in g_ffd]
                    cn_r = [c_vals[s] & lmask_r for s in c_ffd]
                    for gi_f, nv in enumerate(gn_r):
                        g_vals[g_ffq[gi_f]] = nv
                    for ci_f, nv in enumerate(cn_r):
                        c_vals[c_ffq[ci_f]] = nv
                    for idx_k, gi_u in enumerate(unm_g):
                        gs_r[idx_k].append(gn_r[gi_u])
                    for idx_k, ci_u in enumerate(unm_c):
                        cs_r[idx_k].append(cn_r[ci_u])
                gb_r: dict[tuple[int, ...], list[int]] = defaultdict(list)
                cb_r: dict[tuple[int, ...], list[int]] = defaultdict(list)
                for idx_k, gi_u in enumerate(unm_g):
                    t = tuple(gs_r[idx_k])
                    if any(x != 0 for x in t) and any(x != lmask_r for x in t):
                        gb_r[t].append(gi_u)
                for idx_k, ci_u in enumerate(unm_c):
                    t = tuple(cs_r[idx_k])
                    if any(x != 0 for x in t) and any(x != lmask_r for x in t):
                        cb_r[t].append(ci_u)
                for s_r, gl_r in gb_r.items():
                    if len(gl_r) != 1:
                        continue
                    cl_r = cb_r.get(s_r)
                    pol_r = 0
                    if not cl_r:
                        cl_r = cb_r.get(tuple(x ^ lmask_r for x in s_r))
                        pol_r = 1
                    if cl_r and len(cl_r) == 1:
                        known[gl_r[0]] = (cl_r[0], pol_r)
                        added += 1

            if added == 0:
                if _scan_dead_consts() > 0:
                    continue
                break
    finally:
        sat.close()
    return known, extra_c_eqs


def _fast_base_clean_filter(
    gold_m: _StepModel,
    cand_m: _StepModel,
    eqs: list[_Eq],
    *,
    clock_port: str,
    reset_port: str,
    reset_active: int,
) -> tuple[list[_Eq], list[_Eq]]:
    """Split candidate equations into `(base_clean, base_failed)` via 64-lane random-init reset sim (~0.02s)."""
    g_nxt, g_pi, g_ffq, g_ffd, g_any, g_ops = _compile_dense_sim(gold_m)
    c_nxt, c_pi, c_ffq, c_ffd, c_any, c_ops = _compile_dense_sim(cand_m)
    rng = random.Random(987654321)
    g_vals = [0] * g_nxt
    g_vals[1] = _MASK64
    c_vals = [0] * c_nxt
    c_vals[1] = _MASK64
    for i, ff in enumerate(gold_m.ffs):
        g_vals[g_ffq[i]] = 0 if ff.init == "0" else (_MASK64 if ff.init == "1" else rng.getrandbits(64))
    for i, ff in enumerate(cand_m.ffs):
        c_vals[c_ffq[i]] = 0 if ff.init == "0" else (_MASK64 if ff.init == "1" else rng.getrandbits(64))
    for ab in g_any:
        g_vals[ab] = rng.getrandbits(64)
    for ab in c_any:
        c_vals[ab] = rng.getrandbits(64)
    for p in gold_m.ports:
        if p["direction"] != "input" or p["name"] == clock_port:
            continue
        pn = p["name"]
        for bi in range(p["width"]):
            v = (_MASK64 if reset_active == 1 else 0) if pn == reset_port else rng.getrandbits(64)
            if (pn, bi) in g_pi:
                g_vals[g_pi[(pn, bi)]] = v
            if (pn, bi) in c_pi:
                c_vals[c_pi[(pn, bi)]] = v
    _eval_gates_u64_dense(g_ops, g_vals)
    _eval_gates_u64_dense(c_ops, c_vals)

    def _dval(side: str, idx: int) -> int:
        if side == "G":
            return g_vals[g_ffd[idx]]
        if side == "C":
            return c_vals[c_ffd[idx]]
        return _MASK64 if idx == 1 else 0

    clean: list[_Eq] = []
    failed: list[_Eq] = []
    for eq in eqs:
        sa, ia, sb_, ib, pol = eq
        va = _dval(sa, ia)
        vb = _dval(sb_, ib) ^ (_MASK64 if pol else 0)
        if va == vb:
            clean.append(eq)
        else:
            failed.append(eq)
    return clean, failed


def _try_kind_aux_smtbmc(
    *,
    gold_formal_v: Path,
    gate_formal_v: Path,
    gold_top: str,
    gate_top: str,
    gold_m: _StepModel,
    cand_m: _StepModel,
    base_clean_gc: list[_Eq],
    clock_port: str,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
    work_dir: Path,
    timeout: float = 25.0,
    depth: int = 4,
) -> tuple[bool, str]:
    """Sound word-level k-induction (`sby smtbmc bitwuzla`) with auxiliary cross-circuit `G==C` assertions.

    Exposes matched public FF wires via clean `__nx_aux` output ports (avoiding hierarchical
    dot-escaping issues on escaped netnames/2D arrays). Uses ONLY `assert` (ZERO `assume`s)
    and accepts ONLY `DONE (PASS)` (never refutes on FAIL) -> 100% LCF-sound (`SEQ_KIND_BIJECTION`).
    """
    try:
        sby = resolve_tool("sby")
    except FileNotFoundError:
        return False, "no_sby"

    g_pub = {ff.idx: ff.names[0] for ff in gold_m.ffs if ff.names and not ff.names[0].startswith("$")}
    c_pub = {ff.idx: ff.names[0] for ff in cand_m.ffs if ff.names and not ff.names[0].startswith("$")}

    def _local_ref(n: str) -> str:
        if "[" in n and n.endswith("]"):
            base, rest = n.rsplit("[", 1)
            idx = "[" + rest
        else:
            base, idx = n, ""
        if any(not (ch.isalnum() or ch == "_") for ch in base) or (base and base[0].isdigit()):
            return f"\\{base} {idx}"
        return f"{base}{idx}"

    g_refs: list[str] = []
    c_refs: list[str] = []
    seen_g: set[int] = set()
    for sa, ia, sb_, ib, pol in base_clean_gc:
        if sa == "G" and sb_ == "C" and ia not in seen_g and ia in g_pub and ib in c_pub:
            seen_g.add(ia)
            g_refs.append(_local_ref(g_pub[ia]))
            cr = _local_ref(c_pub[ib])
            c_refs.append(f"~({cr})" if pol else cr)
        elif sa == "G" and sb_ == "K" and ia not in seen_g and ia in g_pub:
            seen_g.add(ia)
            g_refs.append(_local_ref(g_pub[ia]))
            c_refs.append(f"1'b{ib ^ pol}")
        elif sa == "C" and sb_ == "K" and ia in c_pub:
            g_refs.append(f"1'b{ib ^ pol}")
            c_refs.append(_local_ref(c_pub[ia]))
        elif sa == "C" and sb_ == "C" and ia in c_pub and ib in c_pub:
            g_refs.append("1'b0")
            ca, cb_r = _local_ref(c_pub[ia]), _local_ref(c_pub[ib])
            c_refs.append(f"({ca} ^ {'~' if pol else ''}{cb_r})")
    if len(seen_g) < max(4, int(0.75 * len(gold_m.ffs))):
        return False, "kind_too_few_pairs"

    def _add_aux_port(src_p: Path, dst_p: Path, mod_name: str, refs: list[str]) -> bool:
        txt = src_p.read_text(encoding="utf-8", errors="replace")
        m = re.search(rf"(module\s+{re.escape(mod_name)}\s*\()([^)]*)(\)\s*;)", txt, re.DOTALL)
        if not m:
            return False
        n = len(refs)
        txt2 = txt[: m.start()] + m.group(1) + m.group(2) + ", __nx_aux" + m.group(3) + txt[m.end() :]
        idx_end = txt2.rfind("endmodule")
        if idx_end < 0:
            return False
        body_add = f"\n  output [{n - 1}:0] __nx_aux;\n  assign __nx_aux = {{ {', '.join(reversed(refs))} }};\nendmodule\n"
        dst_p.write_text(txt2[:idx_end] + body_add, encoding="utf-8")
        return True

    kdir = work_dir / "kind_aux"
    kdir.mkdir(parents=True, exist_ok=True)
    g_aux_v = kdir / "gold_aux.v"
    c_aux_v = kdir / "gate_aux.v"
    if not _add_aux_port(gold_formal_v, g_aux_v, gold_top, g_refs):
        return False, "kind_gold_patch_fail"
    if not _add_aux_port(gate_formal_v, c_aux_v, gate_top, c_refs):
        return False, "kind_gate_patch_fail"

    n_aux = len(g_refs)
    ins = [p for p in gold_m.ports if p["direction"] == "input"]
    outs = [p for p in gold_m.ports if p["direction"] == "output"]
    out_idx = {p["name"]: i for i, p in enumerate(outs)}
    edge_kw = "negedge" if (gold_m.ffs and gold_m.ffs[0].clk_edge == "N") else "posedge"

    dm = [f"module __kind_miter({', '.join(p['name'] for p in ins)});"]
    for p in ins:
        rng_s = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        dm.append(f"  input {rng_s}{p['name']};")
    dm += [
        "  reg started = 1'b0;",
        f"  wire rst_eff = !started ? 1'b{reset_active} : {reset_port};",
        f"  wire [{n_aux - 1}:0] g_aux, c_aux;",
    ]
    for side, mtop in (("gold", gold_top), ("gate", gate_top)):
        for i, p in enumerate(outs):
            rng_s = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
            dm.append(f"  wire {rng_s}{side}_o{i};")
        conns = (
            [f".{p['name']}({'rst_eff' if p['name'] == reset_port else p['name']})" for p in ins]
            + [f".{p['name']}({side}_o{i})" for i, p in enumerate(outs)]
            + [f".__nx_aux({'g_aux' if side == 'gold' else 'c_aux'})"]
        )
        dm.append(f"  {mtop} u_{side}({', '.join(conns)});")
    diff_terms: list[str] = []
    for i, p in enumerate(outs):
        g_name = output_masks.get(p["name"])
        if g_name and g_name in out_idx:
            diff_terms.append(f"(gold_o{out_idx[g_name]} && (gold_o{i} != gate_o{i}))")
        else:
            diff_terms.append(f"(gold_o{i} != gate_o{i})")
    diff_rhs = " || ".join(diff_terms) if diff_terms else "1'b0"
    dm += [
        f"  always @({edge_kw} {clock_port}) started <= 1'b1;",
        "  always @* begin",
        f"    if (started) assert(!({diff_rhs}));",
        "    if (started) assert(g_aux == c_aux);",
        "  end",
        "endmodule\n",
    ]
    mv = kdir / "kind_miter.sv"
    mv.write_text("\n".join(dm), encoding="utf-8")
    sby_f = kdir / "chk.sby"
    sb = max(6, int(timeout))
    sby_f.write_text(
        f"[options]\nmode prove\ndepth {int(depth)}\ntimeout {sb}\n"
        "[engines]\nsmtbmc bitwuzla\n"
        f"[script]\nread_verilog -formal -sv {g_aux_v} {c_aux_v} {mv}\n"
        "prep -top __kind_miter -flatten\nmemory_map\nasync2sync\ndffunmap\nsetundef -anyseq\n",
        encoding="utf-8",
    )
    r = run_safe([sby, "-f", str(sby_f)], cwd=kdir, timeout=timeout + 4.0, mem_limit_mb=6144.0)
    if r.returncode == 0 and "DONE (PASS" in r.output:
        return True, "bitwuzla_kind_bijection"
    return False, "kind_undecided"


def _try_step_wordlevel_smtbmc(
    *,
    gold_formal_v: Path,
    gate_formal_v: Path,
    gold_top: str,
    gate_top: str,
    gold_m: _StepModel,
    cand_m: _StepModel,
    eqs: list[_Eq],
    clock_port: str,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
    work_dir: Path,
    timeout: float = 55.0,
) -> tuple[bool, str]:
    """Sound 1-step word-level state-bijection proof (`SEQ_BIJECTION_IND`) via `smtbmc bitwuzla`.

    Designed for wide arithmetic / multiplier-heavy HLS circuits (e.g. 48x multipliers in SpMV)
    where bit-blasted `abc cec` and 4-frame `mode prove` time out:
      1. Proves Base (`t=0` with `rst=reset_active`, respecting `.INIT` -> `t=1`: `P(s_G, s_C)`)
         via direct binary AIGER `abc cec` (~0.1s; fallback SBY `mode bmc depth 2`).
      2. Proves 1-Step + Masked Outputs (`mode bmc depth 2`, single frame -> 4x lighter than
         `mode prove`!) after stripping all `.INIT` from `gold`/`gate` (`proc; setattr -unset init w:*`):
         `t=0: assume(P) ∧ assert(!diff)` and `t=1: assert(P)`.
    """
    t0 = time.monotonic()
    try:
        sby = resolve_tool("sby")
    except FileNotFoundError:
        return False, "no_sby"

    g_pub = {ff.idx: ff.names[0] for ff in gold_m.ffs if ff.names and not ff.names[0].startswith("$")}
    c_pub = {ff.idx: ff.names[0] for ff in cand_m.ffs if ff.names and not ff.names[0].startswith("$")}

    def _local_ref(n: str) -> str:
        if "[" in n and n.endswith("]"):
            base, rest = n.rsplit("[", 1)
            idx = "[" + rest
        else:
            base, idx = n, ""
        if any(not (ch.isalnum() or ch == "_") for ch in base) or (base and base[0].isdigit()):
            return f"\\{base} {idx}"
        return f"{base}{idx}"

    eqs_used: list[_Eq] = []
    g_refs: list[str] = []
    c_refs: list[str] = []
    seen_g: set[int] = set()
    for eq in eqs:
        sa, ia, sb_, ib, pol = eq
        if sa == "G" and sb_ == "C" and ia not in seen_g and ia in g_pub and ib in c_pub:
            seen_g.add(ia)
            eqs_used.append(eq)
            g_refs.append(_local_ref(g_pub[ia]))
            cr = _local_ref(c_pub[ib])
            c_refs.append(f"~({cr})" if pol else cr)
        elif sa == "G" and sb_ == "K" and ia not in seen_g and ia in g_pub:
            seen_g.add(ia)
            eqs_used.append(eq)
            g_refs.append(_local_ref(g_pub[ia]))
            c_refs.append(f"1'b{ib ^ pol}")
        elif sa == "C" and sb_ == "K" and ia in c_pub:
            eqs_used.append(eq)
            g_refs.append(f"1'b{ib ^ pol}")
            c_refs.append(_local_ref(c_pub[ia]))
        elif sa == "C" and sb_ == "C" and ia in c_pub and ib in c_pub:
            eqs_used.append(eq)
            g_refs.append("1'b0")
            ca, cb_r = _local_ref(c_pub[ia]), _local_ref(c_pub[ib])
            c_refs.append(f"({ca} ^ {'~' if pol else ''}{cb_r})")

    if len(seen_g) < max(4, int(0.95 * len(gold_m.ffs))):
        return False, "wl1s_too_few_pairs"

    work_dir.mkdir(parents=True, exist_ok=True)
    # 1. Prove Base (`t=0` with `rst=reset_active` -> `t=1`: `eqs_used`) via fast Direct Binary AIGER ABC CEC (~0.1s)
    ok_base, _ = _emit_step_abc_cec_check(
        gold_m,
        cand_m,
        eqs_used,
        reset_port=reset_port,
        reset_active=reset_active,
        output_masks=output_masks,
        work_dir=work_dir,
        timeout=min(12.0, timeout * 0.22),
        base_only=True,
    )

    def _add_aux_port(src_p: Path, dst_p: Path, mod_name: str, refs: list[str]) -> bool:
        txt = src_p.read_text(encoding="utf-8", errors="replace")
        m = re.search(rf"(module\s+{re.escape(mod_name)}\s*\()([^)]*)(\)\s*;)", txt, re.DOTALL)
        if not m:
            return False
        n = len(refs)
        txt2 = txt[: m.start()] + m.group(1) + m.group(2) + ", __nx_aux" + m.group(3) + txt[m.end() :]
        idx_end = txt2.rfind("endmodule")
        if idx_end < 0:
            return False
        body_add = f"\n  output [{n - 1}:0] __nx_aux;\n  assign __nx_aux = {{ {', '.join(reversed(refs))} }};\nendmodule\n"
        dst_p.write_text(txt2[:idx_end] + body_add, encoding="utf-8")
        return True

    wdir = work_dir / "wl1s_aux"
    wdir.mkdir(parents=True, exist_ok=True)
    g_aux_v = wdir / "gold_aux.v"
    c_aux_v = wdir / "gate_aux.v"
    if not _add_aux_port(gold_formal_v, g_aux_v, gold_top, g_refs):
        return False, "wl1s_gold_patch_fail"
    if not _add_aux_port(gate_formal_v, c_aux_v, gate_top, c_refs):
        return False, "wl1s_gate_patch_fail"

    n_aux = len(g_refs)
    ins = [p for p in gold_m.ports if p["direction"] == "input"]
    outs = [p for p in gold_m.ports if p["direction"] == "output"]
    out_idx = {p["name"]: i for i, p in enumerate(outs)}
    edge_kw = "negedge" if (gold_m.ffs and gold_m.ffs[0].clk_edge == "N") else "posedge"

    diff_terms: list[str] = []
    for i, p in enumerate(outs):
        g_name = output_masks.get(p["name"])
        if g_name and g_name in out_idx:
            diff_terms.append(f"(gold_o{out_idx[g_name]} && (gold_o{i} != gate_o{i}))")
        else:
            diff_terms.append(f"(gold_o{i} != gate_o{i})")
    diff_rhs = " || ".join(diff_terms) if diff_terms else "1'b0"

    def _run_bmc_query(tag: str, is_step: bool, bud: float) -> bool:
        if bud < 4.0:
            return False
        dm = [f"module __wl_miter({', '.join(p['name'] for p in ins)});"]
        for p in ins:
            rng_s = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
            dm.append(f"  input {rng_s}{p['name']};")
        dm += ["  reg cyc = 1'b0;", f"  wire [{n_aux - 1}:0] g_aux, c_aux;"]
        if not is_step:
            dm.append(f"  wire rst_eff = !cyc ? 1'b{reset_active} : {reset_port};")
        for side, mtop in (("gold", gold_top), ("gate", gate_top)):
            for i, p in enumerate(outs):
                rng_s = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
                dm.append(f"  wire {rng_s}{side}_o{i};")
            conns = (
                [f".{p['name']}({'rst_eff' if (not is_step and p['name'] == reset_port) else p['name']})" for p in ins]
                + [f".{p['name']}({side}_o{i})" for i, p in enumerate(outs)]
                + [f".__nx_aux({'g_aux' if side == 'gold' else 'c_aux'})"]
            )
            dm.append(f"  {mtop} u_{side}({', '.join(conns)});")
        dm += [f"  always @({edge_kw} {clock_port}) cyc <= 1'b1;", "  always @* begin"]
        if is_step:
            dm.append("    if (!cyc) assume(g_aux == c_aux);")
            dm.append(f"    if (!cyc) assert(!({diff_rhs}));")
        dm += ["    if (cyc) assert(g_aux == c_aux);", "  end", "endmodule\n"]
        mv = wdir / f"wl_{tag}.sv"
        mv.write_text("\n".join(dm), encoding="utf-8")
        sf = wdir / f"wl_{tag}.sby"
        sb = max(5, int(bud))
        if is_step:
            # Strip ALL explicit `.INIT` on gold/gate BEFORE reading `__wl_miter` so `cyc = 1'b0` stays intact
            # while every gold/gate FF starts from completely unconstrained arbitrary state satisfying `g_aux == c_aux`!
            script = (
                f"read_verilog -formal -sv {g_aux_v} {c_aux_v}\n"
                "proc\nsetattr -unset init w:*\n"
                f"read_verilog -formal -sv {mv}\n"
                "prep -top __wl_miter -flatten\nmemory_map\nasync2sync\ndffunmap\nsetundef -anyseq\n"
            )
        else:
            script = (
                f"read_verilog -formal -sv {g_aux_v} {c_aux_v} {mv}\n"
                "prep -top __wl_miter -flatten\nmemory_map\nasync2sync\ndffunmap\nsetundef -anyseq\n"
            )
        sf.write_text(
            f"[options]\nmode bmc\ndepth 2\ntimeout {sb}\n[engines]\nsmtbmc bitwuzla\n[script]\n{script}",
            encoding="utf-8",
        )
        r = run_safe([sby, "-f", str(sf)], cwd=wdir, timeout=bud + 4.0, mem_limit_mb=6144.0)
        return r.returncode == 0 and "DONE (PASS" in r.output

    if not ok_base:
        rem_b = timeout - (time.monotonic() - t0)
        if not _run_bmc_query("base", False, min(rem_b * 0.40, 25.0)):
            return False, "wl1s_base_fail"

    rem_s = timeout - (time.monotonic() - t0)
    if _run_bmc_query("step", True, rem_s):
        return True, "bitwuzla_1step_bijection"
    return False, "wl1s_step_undecided"


def _prove_dualrail_reset_noninterference(
    *,
    gate_formal_v: Path,
    gate_top: str,
    gold_m: _StepModel,
    cand_m: _StepModel,
    full_rel: list[_Eq],
    clock_port: str,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
    work_dir: Path,
    timeout: float = 25.0,
    required_x_ff_names: list[list[str]] | None = None,
) -> tuple[bool, str]:
    """Sound Kleene 3-valued dual-rail X-propagation reset noninterference on `cand` (or `gold`).

    1. Extracts a MUX-preserved step model of the target module and evaluates exact Kleene
       3-valued cycle-0 reset (`t=0 -> t=1`), initializing any FF without verified matching
       explicit `.INIT(0/1)` on BOTH `gold` and `cand` to `X` (`2`) -> 100% LCF-sound
       over-approximation of unreset state.
    2. When `required_x_ff_names` is supplied, explicitly verifies that every unreset FF in the
       bijection has `t1_init == 2` (`X`) in `cm_mux` (airtight LCF side-condition).
    3. Runs fast 64-lane dual-rail simulation (`32` cycles from `t=1`) with exact Kleene 3-valued
       MUX semantics to identify the empirical X-closure (`ever_x`) and reject PO-X leaks early.
    4. Emits a direct binary AIGER (`~0.1–0.5s`) with a **Sound Combinational + Sequential
       X-Barrier** (fallback to exact un-cut post-reset AIGER if refuted) and proves with `rIC3`
       (fallback `abc dprove`).
    """
    t0 = time.monotonic()
    work_dir.mkdir(parents=True, exist_ok=True)
    cm_mux = _extract_step_model(
        gate_formal_v,
        top=gate_top,
        work_dir=work_dir,
        timeout=min(30.0, max(18.0, timeout * 0.45)),
        preserve_mux=True,
    )
    if cm_mux is None or not cm_mux.ffs:
        return False, "dr_extract_fail"
    for _, ct, _ in cm_mux.gates:
        if ct not in _OP_CODE:
            return False, f"dr_unsupported_{ct}"

    # Determine which cand FFs have matching explicit `.INIT(0/1)` on BOTH gold and cand.
    cand_match_init: set[str] = set()
    g_by_c: dict[int, tuple[int, int]] = {}
    for sa, gi, sb_, ci, pol in full_rel:
        if sa == "G" and sb_ == "C":
            g_by_c.setdefault(ci, (gi, pol))
    for ci, ff_c in enumerate(cand_m.ffs):
        if ff_c.init not in ("0", "1"):
            continue
        hit = g_by_c.get(ci)
        if not hit:
            continue
        gi, pol = hit
        exp_g = ("1" if ff_c.init == "0" else "0") if pol else ff_c.init
        if gold_m.ffs[gi].init == exp_g:
            for nm in ff_c.names:
                cand_match_init.add(nm)

    # Step 1: Sound Kleene 3-valued cycle-0 reset evaluation (`t=0 -> t=1`, 0/1/2=X)
    kval: dict[int, int] = {}
    for (pn, _bi), b in cm_mux.pi_bits.items():
        kval[b] = int(reset_active) if pn == reset_port else 2
    for ab in cm_mux.any_bits:
        kval[ab] = 2
    for ff in cm_mux.ffs:
        both_init = ff.init in ("0", "1") and any(nm in cand_match_init for nm in ff.names)
        kval[ff.q_bit] = int(ff.init) if both_init else 2

    def _kv(x: int | str) -> int:
        return (1 if x == "1" else 0) if isinstance(x, str) else kval.get(x, 2)

    def _knot(a: int) -> int:
        return 2 if a == 2 else (1 - a)

    def _kand(a: int, b: int) -> int:
        return 0 if (a == 0 or b == 0) else (1 if (a == 1 and b == 1) else 2)

    def _kor(a: int, b: int) -> int:
        return 1 if (a == 1 or b == 1) else (0 if (a == 0 and b == 0) else 2)

    def _kxor(a: int, b: int) -> int:
        return 2 if (a == 2 or b == 2) else (a ^ b)

    def _kmux(s: int, b: int, a: int) -> int:
        return a if s == 0 else (b if s == 1 else (a if a == b else 2))

    for y, ct, inps in cm_mux.gates:
        a = _kv(inps[0])
        if ct == "$_BUF_":
            kval[y] = a
        elif ct == "$_NOT_":
            kval[y] = _knot(a)
        elif ct == "$_AND_":
            kval[y] = _kand(a, _kv(inps[1]))
        elif ct == "$_NAND_":
            kval[y] = _knot(_kand(a, _kv(inps[1])))
        elif ct == "$_OR_":
            kval[y] = _kor(a, _kv(inps[1]))
        elif ct == "$_NOR_":
            kval[y] = _knot(_kor(a, _kv(inps[1])))
        elif ct == "$_XOR_":
            kval[y] = _kxor(a, _kv(inps[1]))
        elif ct == "$_XNOR_":
            kval[y] = _knot(_kxor(a, _kv(inps[1])))
        elif ct == "$_ANDNOT_":
            kval[y] = _kand(a, _knot(_kv(inps[1])))
        elif ct == "$_ORNOT_":
            kval[y] = _kor(a, _knot(_kv(inps[1])))
        elif ct == "$_MUX_":
            kval[y] = _kmux(_kv(inps[2]), _kv(inps[1]), a)
        elif ct == "$_NMUX_":
            kval[y] = _knot(_kmux(_kv(inps[2]), _kv(inps[1]), a))

    t1_init = [_kv(ff.d_bit) for ff in cm_mux.ffs]
    if required_x_ff_names:
        name_to_t1: dict[str, int] = {}
        for idx_f, ff in enumerate(cm_mux.ffs):
            for nm in ff.names:
                name_to_t1.setdefault(nm, t1_init[idx_f])
        for nlist in required_x_ff_names:
            matched_iv = next((name_to_t1[nm] for nm in nlist if nm in name_to_t1), None)
            if matched_iv != 2:
                return False, "dr_unreset_sidecond_fail"
    if not cm_mux.any_bits and all(iv != 2 for iv in t1_init):
        return True, "dualrail_trivial"

    # Step 2: 64-lane dual-rail X-propagation sim (32 cycles from t=1) for empirical X-closure
    ins = [p for p in cm_mux.ports if p["direction"] == "input"]
    outs = [p for p in cm_mux.ports if p["direction"] == "output"]
    nxt_s, pi_s, ff_q_s, ff_d_s, any_s, g_ops_s = _compile_dense_sim(cm_mux)
    # Build dense slot map for gates & POs matching `_compile_dense_sim` order
    po_s: dict[tuple[str, int], int] = {}
    bit_to_slot: dict[int, int] = {}
    for k, b in cm_mux.pi_bits.items():
        bit_to_slot[b] = pi_s[k]
    for i, ff in enumerate(cm_mux.ffs):
        bit_to_slot[ff.q_bit] = ff_q_s[i]
    for i, ab in enumerate(cm_mux.any_bits):
        bit_to_slot[ab] = any_s[i]
    for idx_g, (y, _, _) in enumerate(cm_mux.gates):
        bit_to_slot[y] = g_ops_s[idx_g][0]
    for k, b in cm_mux.po_bits.items():
        po_s[k] = (1 if b == "1" else 0) if isinstance(b, str) else bit_to_slot.get(b, 0)

    m = _MASK64
    rng = random.Random(2026)
    vv = [0] * nxt_s
    vv[1] = m
    xv = [0] * nxt_s
    for i, iv in enumerate(t1_init):
        if iv == 0:
            vv[ff_q_s[i]] = 0
            xv[ff_q_s[i]] = 0
        elif iv == 1:
            vv[ff_q_s[i]] = m
            xv[ff_q_s[i]] = 0
        else:
            vv[ff_q_s[i]] = rng.getrandbits(64)
            xv[ff_q_s[i]] = m

    ever_x: set[int] = {i for i, iv in enumerate(t1_init) if iv == 2}
    ever_x_slot = [0] * nxt_s
    for i in ever_x:
        ever_x_slot[ff_q_s[i]] = 1
    po_x_hit = False
    rst_hi_lanes = 0xFFFF_0000_0000_0000  # 48 lanes rst-deasserted, 16 lanes rare random reset

    for _cyc in range(32):
        for p in ins:
            pn = p["name"]
            if pn == clock_port:
                continue
            for bi in range(p["width"]):
                s = pi_s.get((pn, bi))
                if s is None:
                    continue
                if pn == reset_port:
                    r_assert = rng.getrandbits(64) & rng.getrandbits(64) & rng.getrandbits(64) & rst_hi_lanes
                    vv[s] = r_assert if reset_active == 1 else (m ^ r_assert)
                else:
                    vv[s] = rng.getrandbits(64)
                xv[s] = 0
        for s in any_s:
            vv[s] = rng.getrandbits(64)
            xv[s] = m
            ever_x_slot[s] = 1
        for y, op, a, b, s in g_ops_s:
            av, ax = vv[a], xv[a]
            if op == 0:
                vv[y] = av
                xv[y] = ax
            elif op == 1:
                vv[y] = av ^ m
                xv[y] = ax
            else:
                bv, bx = vv[b], xv[b]
                if op == 2:
                    vv[y] = av & bv
                    xv[y] = (ax & (bx | bv)) | (bx & av)
                elif op == 3:
                    vv[y] = (av & bv) ^ m
                    xv[y] = (ax & (bx | bv)) | (bx & av)
                elif op == 4:
                    vv[y] = av | bv
                    xv[y] = (ax & (bx | (bv ^ m))) | (bx & (av ^ m))
                elif op == 5:
                    vv[y] = (av | bv) ^ m
                    xv[y] = (ax & (bx | (bv ^ m))) | (bx & (av ^ m))
                elif op == 6:
                    vv[y] = av ^ bv
                    xv[y] = ax | bx
                elif op == 7:
                    vv[y] = (av ^ bv) ^ m
                    xv[y] = ax | bx
                elif op == 8:
                    vv[y] = av & (bv ^ m)
                    xv[y] = (ax & (bx | (bv ^ m))) | (bx & av)
                elif op == 9:
                    vv[y] = av | (bv ^ m)
                    xv[y] = (ax & (bx | bv)) | (bx & (av ^ m))
                else:
                    sv, sx = vv[s], xv[s]
                    v = (sv & bv) | ((sv ^ m) & av)
                    vv[y] = v if op == 10 else (v ^ m)
                    # Exact Kleene 3-valued MUX X-propagation: when s=X and a==b (both known), output is known!
                    xv[y] = (sx & (ax | bx | (av ^ bv))) | ((sx ^ m) & ((sv & bx) | ((sv ^ m) & ax)))
            if xv[y] != 0:
                ever_x_slot[y] = 1

        for p in outs:
            pn = p["name"]
            guard = output_masks.get(pn)
            g_slot = po_s.get((guard, 0)) if guard else None
            for bi in range(p["width"]):
                ox = xv[po_s[(pn, bi)]]
                if ox == 0:
                    continue
                if g_slot is not None:
                    if ((vv[g_slot] | xv[g_slot]) & ox) != 0:
                        po_x_hit = True
                        break
                else:
                    po_x_hit = True
                    break
            if po_x_hit:
                break
        if po_x_hit:
            return False, "dr_sim_po_x"

        nv = [vv[s] for s in ff_d_s]
        nx = [xv[s] for s in ff_d_s]
        for i in range(len(cm_mux.ffs)):
            vv[ff_q_s[i]] = nv[i]
            xv[ff_q_s[i]] = nx[i]
            if nx[i] != 0:
                ever_x.add(i)
                ever_x_slot[ff_q_s[i]] = 1

    ever_x_gate_bits = {y for idx_g, (y, _, _) in enumerate(cm_mux.gates) if ever_x_slot[g_ops_s[idx_g][0]]}

    # Step 3: Build & solve Direct Binary AIGER (try Sound X-Barrier first, fall back to exact un-cut if SAT)
    def _build_and_solve(use_xbarrier: bool, tag: str, bud: float) -> tuple[str, str]:
        kinds: list[str] = ["C"]
        and_inps: list[tuple[int, int] | None] = [None]
        and_cache: dict[tuple[int, int], int] = {}

        def _new_pi() -> int:
            v = len(kinds)
            kinds.append("I")
            and_inps.append(None)
            return v * 2

        def _new_latch() -> int:
            v = len(kinds)
            kinds.append("L")
            and_inps.append(None)
            return v * 2

        def _mk_and(a: int, b: int) -> int:
            if a == 0 or b == 0 or a == (b ^ 1):
                return 0
            if a == 1:
                return b
            if b == 1 or a == b:
                return a
            if a < b:
                a, b = b, a
            k = (a, b)
            v = and_cache.get(k)
            if v is None:
                v = len(kinds) * 2
                kinds.append("A")
                and_inps.append((a, b))
                and_cache[k] = v
            return v

        def _mk_or(a: int, b: int) -> int:
            return _mk_and(a ^ 1, b ^ 1) ^ 1

        def _mk_xor(a: int, b: int) -> int:
            if a == 0:
                return b
            if b == 0:
                return a
            if a == 1:
                return b ^ 1
            if b == 1:
                return a ^ 1
            if a == b:
                return 0
            if a == (b ^ 1):
                return 1
            return _mk_or(_mk_and(a, b ^ 1), _mk_and(a ^ 1, b))

        def _mk_mux(s: int, b: int, a: int) -> int:
            if s == 0:
                return a
            if s == 1:
                return b
            if a == b:
                return a
            return _mk_or(_mk_and(s, b), _mk_and(s ^ 1, a))

        pi_lits: dict[tuple[str, int], int] = {}
        for p in ins:
            if p["name"] == clock_port:
                continue
            for bi in range(p["width"]):
                if (p["name"], bi) in cm_mux.pi_bits:
                    pi_lits[(p["name"], bi)] = _new_pi()
        any_lits = {ab: _new_pi() for ab in cm_mux.any_bits}
        started_t1 = _new_latch()
        vq_reg = [_new_latch() for _ in cm_mux.ffs]
        x_ff_set = ever_x if use_xbarrier else set(range(len(cm_mux.ffs)))
        xq_reg = {i: _new_latch() for i in x_ff_set}
        vinit_pi = {i: _new_pi() for i, iv in enumerate(t1_init) if iv == 2}

        vmap: dict[int, int] = {}
        xmap: dict[int, int] = {}
        for (pn, bi), b in cm_mux.pi_bits.items():
            if pn == clock_port:
                continue
            vmap[b] = pi_lits[(pn, bi)]
            xmap[b] = 0
        for ab, lit in any_lits.items():
            vmap[ab] = lit
            xmap[ab] = 1
        for i, ff in enumerate(cm_mux.ffs):
            iv = t1_init[i]
            if iv == 0:
                vmap[ff.q_bit] = vq_reg[i]
            elif iv == 1:
                vmap[ff.q_bit] = vq_reg[i] ^ 1
            else:
                vmap[ff.q_bit] = _mk_mux(started_t1, vq_reg[i], vinit_pi[i])
            if i in x_ff_set:
                xmap[ff.q_bit] = (xq_reg[i] ^ 1) if iv == 2 else xq_reg[i]
            else:
                xmap[ff.q_bit] = 0

        def _rv(x: int | str) -> int:
            return (1 if x == "1" else 0) if isinstance(x, str) else vmap.get(x, 0)

        def _rx(x: int | str) -> int:
            return 0 if isinstance(x, str) else xmap.get(x, 0)

        cut_bad_lits: list[int] = []
        for y, ct, inps in cm_mux.gates:
            av, ax = _rv(inps[0]), _rx(inps[0])
            if ct == "$_BUF_":
                vmap[y] = av
                raw_x = ax
            elif ct == "$_NOT_":
                vmap[y] = av ^ 1
                raw_x = ax
            else:
                bv, bx = _rv(inps[1]), _rx(inps[1])
                if ct in ("$_AND_", "$_NAND_"):
                    v = _mk_and(av, bv)
                    vmap[y] = v if ct == "$_AND_" else (v ^ 1)
                    raw_x = _mk_or(_mk_and(ax, _mk_or(bx, bv)), _mk_and(bx, av))
                elif ct in ("$_OR_", "$_NOR_"):
                    v = _mk_or(av, bv)
                    vmap[y] = v if ct == "$_OR_" else (v ^ 1)
                    raw_x = _mk_or(_mk_and(ax, _mk_or(bx, bv ^ 1)), _mk_and(bx, av ^ 1))
                elif ct in ("$_XOR_", "$_XNOR_"):
                    v = _mk_xor(av, bv)
                    vmap[y] = v if ct == "$_XOR_" else (v ^ 1)
                    raw_x = _mk_or(ax, bx)
                elif ct == "$_ANDNOT_":
                    vmap[y] = _mk_and(av, bv ^ 1)
                    raw_x = _mk_or(_mk_and(ax, _mk_or(bx, bv ^ 1)), _mk_and(bx, av))
                elif ct == "$_ORNOT_":
                    vmap[y] = _mk_or(av, bv ^ 1)
                    raw_x = _mk_or(_mk_and(ax, _mk_or(bx, bv)), _mk_and(bx, av ^ 1))
                else:
                    sv, sx = _rv(inps[2]), _rx(inps[2])
                    v = _mk_mux(sv, bv, av)
                    vmap[y] = v if ct == "$_MUX_" else (v ^ 1)
                    # Exact Kleene 3-valued MUX X-propagation
                    raw_x = _mk_mux(sx, _mk_or(_mk_or(ax, bx), _mk_xor(av, bv)), _mk_mux(sv, bx, ax))
            if use_xbarrier and raw_x != 0 and y not in ever_x_gate_bits:
                cut_bad_lits.append(raw_x)
                xmap[y] = 0
            else:
                xmap[y] = raw_x

        latch_next: dict[int, int] = {started_t1 >> 1: 1}
        for i, ff in enumerate(cm_mux.ffs):
            vn = _rv(ff.d_bit)
            if t1_init[i] == 1:
                vn ^= 1
            latch_next[vq_reg[i] >> 1] = vn
            if i in x_ff_set:
                xn = _rx(ff.d_bit)
                if t1_init[i] == 2:
                    xn ^= 1
                latch_next[xq_reg[i] >> 1] = xn

        bad = 0
        for bl in cut_bad_lits:
            bad = _mk_or(bad, bl)
        for p in outs:
            pn = p["name"]
            guard = output_masks.get(pn)
            gv_l = _rv(cm_mux.po_bits[(guard, 0)]) if (guard and (guard, 0) in cm_mux.po_bits) else None
            gx_l = _rx(cm_mux.po_bits[(guard, 0)]) if (guard and (guard, 0) in cm_mux.po_bits) else None
            for bi in range(p["width"]):
                ox_l = _rx(cm_mux.po_bits[(pn, bi)])
                if ox_l == 0:
                    continue
                if gv_l is not None and gx_l is not None:
                    bad = _mk_or(bad, _mk_and(_mk_or(gv_l, gx_l), ox_l))
                else:
                    bad = _mk_or(bad, ox_l)
        if use_xbarrier:
            for i, ff in enumerate(cm_mux.ffs):
                if i not in x_ff_set:
                    bad = _mk_or(bad, _rx(ff.d_bit))

        if bad == 0:
            return "unsat", f"dualrail_{tag}_trivial"
        if bad == 1:
            return "sat", f"dualrail_{tag}_const1"

        # COI from `bad` and emit binary AIGER directly
        vis: set[int] = set()
        stack = [bad >> 1]
        while stack:
            v = stack.pop()
            if v == 0 or v in vis:
                continue
            vis.add(v)
            k = kinds[v]
            if k == "A":
                r0, r1 = and_inps[v]  # type: ignore[misc]
                stack.append(r0 >> 1)
                stack.append(r1 >> 1)
            elif k == "L":
                stack.append(latch_next[v] >> 1)

        pis_u = sorted(v for v in vis if kinds[v] == "I")
        lat_u = sorted(v for v in vis if kinds[v] == "L")
        and_u = sorted(v for v in vis if kinds[v] == "A")
        remap: dict[int, int] = {0: 0}
        nv_c = 1
        for v in pis_u:
            remap[v] = nv_c
            nv_c += 1
        for v in lat_u:
            remap[v] = nv_c
            nv_c += 1
        for v in and_u:
            remap[v] = nv_c
            nv_c += 1

        def _rlit(l: int) -> int:
            return (remap[l >> 1] << 1) | (l & 1)

        out_ands: list[tuple[int, int, int]] = []
        for v in and_u:
            lhs = remap[v] << 1
            inp_pair = and_inps[v]
            r0, r1 = _rlit(inp_pair[0]), _rlit(inp_pair[1])  # type: ignore[index]
            if r0 < r1:
                r0, r1 = r1, r0
            out_ands.append((lhs, r0, r1))

        dra = work_dir / f"dr_ni_{tag}.aig"
        _write_binary_aiger(
            dra,
            num_inputs=len(pis_u),
            latches_next=[_rlit(latch_next[v]) for v in lat_u],
            outputs=[_rlit(bad)],
            ands=out_ands,
        )

        ts_s = time.monotonic()
        try:
            ric3 = resolve_tool("rIC3")
            rr = run_safe(
                [ric3, "-e", "ic3", "--ic3-inn", "--ic3-ctp", str(dra)],
                cwd=work_dir,
                timeout=max(4.0, bud * 0.68),
                mem_limit_mb=6144.0,
            )
            if rr.returncode == 20 or "\nUNSAT" in ("\n" + rr.output):
                return "unsat", f"dualrail_{tag}_ric3"
            if rr.returncode == 10 or "\nSAT" in ("\n" + rr.output):
                return "sat", f"dualrail_{tag}_sat"
        except FileNotFoundError:
            pass

        rem_a = bud - (time.monotonic() - ts_s)
        if rem_a >= 3.5:
            abc = resolve_tool("yosys-abc")
            ra = run_safe(
                [abc, "-c", f"read_aiger {dra}; dprove"],
                cwd=work_dir,
                timeout=rem_a,
                mem_limit_mb=6144.0,
            )
            if any(k in ra.output for k in ("Networks are equivalent", "Property proved", "UNSATISFIABLE")):
                return "unsat", f"dualrail_{tag}_abc"
            if any(k in ra.output for k in ("was asserted in frame", "Networks are NOT EQUIVALENT")):
                return "sat", f"dualrail_{tag}_sat"
        return "unknown", f"dualrail_{tag}_undecided"

    rem_b = max(4.0, timeout - (time.monotonic() - t0))
    st_xb, eng_xb = _build_and_solve(True, "xbarrier", min(rem_b, max(6.0, rem_b * 0.72)))
    if st_xb == "unsat":
        return True, eng_xb
    # If the stronger X-Barrier was refuted (rare reachable internal X not seen in 32-cyc sim),
    # fall back to the exact un-cut post-reset direct binary AIGER!
    rem_fb = timeout - (time.monotonic() - t0)
    if st_xb == "sat" and rem_fb >= 4.0:
        st_uc, eng_uc = _build_and_solve(False, "uncut", rem_fb)
        if st_uc == "unsat":
            return True, eng_uc
        return False, eng_uc
    return False, eng_xb


def _unreset_sidecond_names(
    base_clean: list[_Eq],
    base_unreset: list[_Eq],
    gold_m: _StepModel,
    cand_m: _StepModel,
    target_side: str,
) -> list[list[str]] | None:
    """Verify the LCF side-condition for proving Dual-Rail Reset NI on `target_side` ('C' or 'G').

    Every equation in `base_unreset` must be a `G == C` correspondence whose `target_side`
    FF indices are pairwise distinct and disjoint from `base_clean`, so the twin initial
    state at `t=1` is well-defined. Returns the list of FF name lists to check for `t1_init == X`,
    or `None` if the side-condition is not satisfied.
    """
    if not base_unreset:
        return []
    used_in_base: set[int] = set()
    for sa, ia, sb_, ib, _ in base_clean:
        if sa == target_side:
            used_in_base.add(ia)
        if sb_ == target_side:
            used_in_base.add(ib)
    seen_u: set[int] = set()
    req_names: list[list[str]] = []
    target_m = cand_m if target_side == "C" else gold_m
    for sa, ia, sb_, ib, _ in base_unreset:
        if not (sa == "G" and sb_ == "C"):
            return None
        tidx = ib if target_side == "C" else ia
        if tidx in used_in_base or tidx in seen_u:
            return None
        seen_u.add(tidx)
        req_names.append(list(target_m.ffs[tidx].names))
    return req_names


def _diagnose_step_mismatches_sim(
    gold_m: _StepModel,
    cand_m: _StepModel,
    eqs: list[_Eq],
    *,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str],
    n_rounds: int = 8,
) -> dict[str, Any]:
    """Fast (<0.15s) 64-lane arbitrary-state 1-step combinational mismatch diagnostic.

    Sets every paired `(G, C)` FF in `eqs` to identical random 64-bit vectors (with polarity)
    and all primary inputs to random 64-bit vectors, evaluates 1 combinational step, and
    reports exact mismatching FFs (grouped by candidate bus name) and mismatching POs.
    """
    g_nxt, g_pi, g_ffq, g_ffd, g_any, g_ops = _compile_dense_sim(gold_m)
    c_nxt, c_pi, c_ffq, c_ffd, c_any, c_ops = _compile_dense_sim(cand_m)
    g_po_s: dict[tuple[str, int], int] = {}
    c_po_s: dict[tuple[str, int], int] = {}

    def _build_po_slots(m_obj: _StepModel, pi_s: dict, ffq_s: list[int], any_s: list[int], ops: list) -> dict[tuple[str, int], int]:
        b2s: dict[int, int] = {}
        for k, b in m_obj.pi_bits.items():
            b2s[b] = pi_s[k]
        for i, ff in enumerate(m_obj.ffs):
            b2s[ff.q_bit] = ffq_s[i]
        for i, ab in enumerate(m_obj.any_bits):
            b2s[ab] = any_s[i]
        for idx_g, (y, _, _) in enumerate(m_obj.gates):
            b2s[y] = ops[idx_g][0]
        return {
            k: ((1 if b == "1" else 0) if isinstance(b, str) else b2s.get(b, 0))
            for k, b in m_obj.po_bits.items()
        }

    g_po_s = _build_po_slots(gold_m, g_pi, g_ffq, g_any, g_ops)
    c_po_s = _build_po_slots(cand_m, c_pi, c_ffq, c_any, c_ops)

    rng = random.Random(20261216)
    m = _MASK64
    ins = [p for p in gold_m.ports if p["direction"] == "input" and p["name"] != clock_port]
    outs = [p for p in gold_m.ports if p["direction"] == "output"]

    ff_bad_counts: dict[int, int] = defaultdict(int)  # idx in eqs -> failing rounds
    po_bad_bits: dict[str, set[int]] = defaultdict(set)

    # Also check reset base (t=0 -> t=1) when reset_port is available
    base_bad_eqs: list[int] = []
    if reset_port is not None and reset_active is not None:
        _, base_fail = _fast_base_clean_filter(
            gold_m, cand_m, eqs, clock_port=clock_port, reset_port=reset_port, reset_active=reset_active
        )
        base_fail_set = set(base_fail)
        for idx_e, eq in enumerate(eqs):
            if eq in base_fail_set:
                base_bad_eqs.append(idx_e)

    for rnd in range(n_rounds):
        gv = [0] * g_nxt
        gv[1] = m
        cv = [0] * c_nxt
        cv[1] = m
        for i in range(len(gold_m.ffs)):
            gv[g_ffq[i]] = rng.getrandbits(64)
        for i in range(len(cand_m.ffs)):
            cv[c_ffq[i]] = rng.getrandbits(64)
        for sa, ia, sb_, ib, pol in eqs:
            if sa == "G" and sb_ == "C":
                w = rng.getrandbits(64)
                gv[g_ffq[ia]] = w
                cv[c_ffq[ib]] = (w ^ m) if pol else w
            elif sa == "G" and sb_ == "K":
                gv[g_ffq[ia]] = m if (ib ^ pol) else 0
            elif sa == "C" and sb_ == "K":
                cv[c_ffq[ia]] = m if (ib ^ pol) else 0
            elif sa == "C" and sb_ == "C":
                cv[c_ffq[ia]] = (cv[c_ffq[ib]] ^ m) if pol else cv[c_ffq[ib]]
        for ab in g_any:
            gv[ab] = rng.getrandbits(64)
        for ab in c_any:
            cv[ab] = rng.getrandbits(64)
        for p in ins:
            pn = p["name"]
            for bi in range(p["width"]):
                if pn == reset_port and reset_active is not None:
                    # Half rounds with reset inactive, half with mixed random reset
                    v = (0 if reset_active == 1 else m) if (rnd % 2 == 0) else rng.getrandbits(64)
                else:
                    v = rng.getrandbits(64)
                if (pn, bi) in g_pi:
                    gv[g_pi[(pn, bi)]] = v
                if (pn, bi) in c_pi:
                    cv[c_pi[(pn, bi)]] = v
        _eval_gates_u64_dense(g_ops, gv)
        _eval_gates_u64_dense(c_ops, cv)

        for idx_e, (sa, ia, sb_, ib, pol) in enumerate(eqs):
            va = gv[g_ffd[ia]] if sa == "G" else (cv[c_ffd[ia]] if sa == "C" else (m if ia else 0))
            vb = gv[g_ffd[ib]] if sb_ == "G" else (cv[c_ffd[ib]] if sb_ == "C" else (m if ib else 0))
            if (va ^ vb ^ (m if pol else 0)) != 0:
                ff_bad_counts[idx_e] += 1

        for p in outs:
            pn = p["name"]
            guard = output_masks.get(pn)
            g_mask = gv[g_po_s[(guard, 0)]] if (guard and (guard, 0) in g_po_s) else m
            for bi in range(p["width"]):
                diff = (gv[g_po_s[(pn, bi)]] ^ cv[c_po_s[(pn, bi)]]) & g_mask
                if diff != 0:
                    po_bad_bits[pn].add(bi)

    def _bus_of(nm: str) -> str:
        return nm.split("[", 1)[0] if "[" in nm else nm

    reg_bad_bits: dict[str, list[str]] = defaultdict(list)
    for idx_e in sorted(ff_bad_counts.keys()):
        sa, ia, sb_, ib, _ = eqs[idx_e]
        cname = cand_m.ffs[ib].names[0] if (sb_ == "C" and cand_m.ffs[ib].names) else f"c_ff{ib}"
        gname = gold_m.ffs[ia].names[0] if (sa == "G" and gold_m.ffs[ia].names) else f"g_ff{ia}"
        reg_bad_bits[_bus_of(cname)].append(f"{cname}({gname})")

    reg_summary = [
        {"reg": rn, "n_bad_bits": len(bl), "sample": bl[:4]}
        for rn, bl in sorted(reg_bad_bits.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:12]
    ]
    po_summary = [
        {"port": pn, "n_bad_bits": len(bs), "bits": sorted(bs)[:8]}
        for pn, bs in sorted(po_bad_bits.items(), key=lambda kv: (-len(kv[1]), kv[0]))[:12]
    ]
    return {
        "n_eqs_checked": len(eqs),
        "n_base_non_reset": len(base_bad_eqs),
        "n_step_ff_mismatches": len(ff_bad_counts),
        "n_po_mismatches": sum(len(bs) for bs in po_bad_bits.values()),
        "step_ff_mismatches": reg_summary,
        "po_mismatches": po_summary,
    }


def diagnose_step_bijection(
    *,
    gold_formal_v: Path,
    gate_formal_v: Path,
    gold_top: str = "gold",
    gate_top: str = "gate",
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str] | None = None,
    state_map: dict[str, Any] | None = None,
    timeout: float = 35.0,
) -> dict[str, Any]:
    """Fast (~1-3s) arbitrary-state 1-step bijection checker for interactive debugging (`step-diff`)."""
    t0 = time.monotonic()
    masks = output_masks or {}
    with tempfile.TemporaryDirectory(prefix="netx-stepdiff-") as td:
        tdir = Path(td)
        gold_m = _extract_step_model(gold_formal_v, top=gold_top, work_dir=tdir, timeout=min(25.0, timeout * 0.45))
        cand_m = _extract_step_model(gate_formal_v, top=gate_top, work_dir=tdir, timeout=min(25.0, timeout * 0.45))
        if gold_m is None or cand_m is None:
            return {"status": "error", "detail": "failed to extract step model"}
        if reset_port is not None and reset_active is not None:
            cand_eqs, late_eqs = _discover_candidate_eqs(
                gold_m,
                cand_m,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
                state_map=state_map,
            )
            eqs: list[_Eq] = []
            seen_g: set[int] = set()
            for eq in cand_eqs + late_eqs:
                if eq[0] == "G" and eq[2] == "C" and eq[1] not in seen_g:
                    seen_g.add(eq[1])
                    eqs.append(eq)
                elif eq[0] == "C" and eq[2] == "C":
                    eqs.append(eq)
        else:
            eqs = []
        matched_g = {eq[1] for eq in eqs if eq[0] == "G" and eq[2] == "C"}
        matched_c = {eq[3] for eq in eqs if eq[0] == "G" and eq[2] == "C"}
        diag = _diagnose_step_mismatches_sim(
            gold_m,
            cand_m,
            eqs,
            clock_port=clock_port,
            reset_port=reset_port,
            reset_active=reset_active,
            output_masks=masks,
            n_rounds=12,
        )
        unm_g = [
            (gold_m.ffs[i].names[0] if gold_m.ffs[i].names else f"g_ff{i}")
            for i in range(len(gold_m.ffs))
            if i not in matched_g
        ][:10]
        unm_c = [
            (cand_m.ffs[j].names[0] if cand_m.ffs[j].names else f"c_ff{j}")
            for j in range(len(cand_m.ffs))
            if j not in matched_c
        ][:10]
        return {
            "status": "ok" if (diag["n_step_ff_mismatches"] == 0 and diag["n_po_mismatches"] == 0 and len(matched_g) == len(gold_m.ffs)) else "mismatch",
            "elapsed_s": round(time.monotonic() - t0, 3),
            "n_gold_ffs": len(gold_m.ffs),
            "n_cand_ffs": len(cand_m.ffs),
            "matched_ffs": len(matched_g),
            "unmatched_gold_sample": unm_g,
            "unmatched_cand_sample": unm_c,
            **diag,
        }


def try_bijection_inductive_proof(
    *,
    gold_formal_v: Path,
    gate_formal_v: Path,
    gold_top: str = "__dp_gold",
    gate_top: str = "__dp_gate",
    clock_port: str,
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str] | None = None,
    state_map: dict[str, Any] | None = None,
    timeout: float = 35.0,
) -> BijectionOutcome:
    """Attempt sound LCF state-bijection induction (`SEQ_BIJECTION_IND`),
    word-level auxiliary k-induction (`SEQ_KIND_BIJECTION`), or dual-rail / two-copy
    reset noninterference + complete bijection (`SEQ_NONINTERF_STEP`).

    If only a partial inductive subset `R_ind` is proved, returns `status="unknown"`
    along with `strengthened_miter_v` so the caller can soundly hand the reduced
    sequential miter to `rIC3`/`abc`/`bitwuzla`.
    """
    t0 = time.monotonic()
    deadline = t0 + max(5.0, float(timeout))
    masks = output_masks or {}

    try:
        import pysat  # noqa: F401
    except ImportError:
        return BijectionOutcome("unknown", "none", "pysat_unavailable", 0.0, detail="pysat not installed")

    with tempfile.TemporaryDirectory(prefix="netx-bij-") as td:
        tdir = Path(td)
        gold_m = _extract_step_model(gold_formal_v, top=gold_top, work_dir=tdir, timeout=min(30.0, timeout * 0.35))
        if gold_m is None or not gold_m.ffs:
            return BijectionOutcome("unknown", "none", "bijection_skip", round(time.monotonic() - t0, 3))
        cand_m = _extract_step_model(gate_formal_v, top=gate_top, work_dir=tdir, timeout=min(30.0, timeout * 0.35))
        if cand_m is None or not cand_m.ffs:
            return BijectionOutcome("unknown", "none", "bijection_skip", round(time.monotonic() - t0, 3))

        cand_eqs, late_eqs = _discover_candidate_eqs(
            gold_m,
            cand_m,
            clock_port=clock_port,
            reset_port=reset_port,
            reset_active=reset_active,
            state_map=state_map,
        )
        if not cand_eqs and not late_eqs:
            return BijectionOutcome(
                "unknown", "none", "bijection_no_candidates",
                round(time.monotonic() - t0, 3), len(gold_m.ffs), len(cand_m.ffs),
            )

        # Build initial unique `G -> C` map from Pass 1 + late warmup, then run SAT-Guided Witness Discovery
        # to wake up rare opcodes / wide carry chains when `0 < unmatched <= 128` (capped at <=3.5s).
        known_gc: dict[int, tuple[int, int]] = {}
        extra_non_gc: list[_Eq] = []
        for eq in cand_eqs + late_eqs:
            if eq[0] == "G" and eq[2] == "C":
                known_gc.setdefault(eq[1], (eq[3], eq[4]))
            elif eq[2] != "K":
                extra_non_gc.append(eq)

        rem_sat_w = deadline - time.monotonic()
        if known_gc and len(known_gc) < len(gold_m.ffs) and rem_sat_w >= 8.0:
            sat_bud = min(14.0 if len(gold_m.ffs) >= 400 else 4.0, rem_sat_w * 0.28)
            known_gc, sat_extra_eqs = _sat_guided_witness_discovery(
                gold_m,
                cand_m,
                known_gc,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
                budget_s=sat_bud,
            )
            extra_non_gc.extend(sat_extra_eqs)

        # Post-SAT canonical duplicate-replica pairing: if SAT witness discovery still left a tiny
        # set (`<= 8`) of functionally identical duplicate FFs (e.g. `final_seen`/`final_block` on SHA-3),
        # check them via 64-lane simulation and canonically pair any identical non-constant buckets!
        unm_g_post = [i for i in range(len(gold_m.ffs)) if i not in known_gc]
        used_c_post = {ci for ci, _ in known_gc.values()}
        unm_c_post = [i for i in range(len(cand_m.ffs)) if i not in used_c_post]
        if 0 < len(unm_g_post) <= 8 and 0 < len(unm_c_post) <= 8:
            g_nxt_d, g_pi_d, g_ffq_d, g_ffd_d, _, g_ops_d = _compile_dense_sim(gold_m)
            c_nxt_d, c_pi_d, c_ffq_d, c_ffd_d, _, c_ops_d = _compile_dense_sim(cand_m)
            rng_d = random.Random(314159)
            gv_d = [0] * g_nxt_d; gv_d[1] = _MASK64
            cv_d = [0] * c_nxt_d; cv_d[1] = _MASK64
            gs_d: list[list[int]] = [[] for _ in unm_g_post]
            cs_d: list[list[int]] = [[] for _ in unm_c_post]
            in_p_d = [p for p in gold_m.ports if p["direction"] == "input" and p["name"] != clock_port]
            for cyc in range(48):
                for p in in_p_d:
                    pn = p["name"]
                    for bi in range(p["width"]):
                        v = ((_MASK64 if reset_active == 1 else 0) if cyc == 0 else (0 if reset_active == 1 else _MASK64)) if pn == reset_port else rng_d.getrandbits(64)
                        if (pn, bi) in g_pi_d: gv_d[g_pi_d[(pn, bi)]] = v
                        if (pn, bi) in c_pi_d: cv_d[c_pi_d[(pn, bi)]] = v
                _eval_gates_u64_dense(g_ops_d, gv_d)
                _eval_gates_u64_dense(c_ops_d, cv_d)
                gn_d = [gv_d[s] for s in g_ffd_d]; cn_d = [cv_d[s] for s in c_ffd_d]
                for i_f, nv in enumerate(gn_d): gv_d[g_ffq_d[i_f]] = nv
                for i_f, nv in enumerate(cn_d): cv_d[c_ffq_d[i_f]] = nv
                for k_i, gi in enumerate(unm_g_post): gs_d[k_i].append(gv_d[g_ffq_d[gi]])
                for k_i, ci in enumerate(unm_c_post): cs_d[k_i].append(cv_d[c_ffq_d[ci]])
            gb_d: dict[tuple[int, ...], list[int]] = defaultdict(list)
            cb_d: dict[tuple[int, ...], list[int]] = defaultdict(list)
            for k_i, gi in enumerate(unm_g_post):
                t = tuple(gs_d[k_i])
                if any(x != 0 for x in t) and any(x != _MASK64 for x in t):
                    gb_d[t].append(gi)
            for k_i, ci in enumerate(unm_c_post):
                t = tuple(cs_d[k_i])
                if any(x != 0 for x in t) and any(x != _MASK64 for x in t):
                    cb_d[t].append(ci)
            for sig_t, gl in gb_d.items():
                cl = cb_d.get(sig_t)
                pol_d = 0
                if not cl:
                    cl = cb_d.get(tuple(x ^ _MASK64 for x in sig_t))
                    pol_d = 1
                if cl:
                    c0 = cl[0]
                    for gi in gl:
                        known_gc[gi] = (c0, pol_d)
                    for ci_dup in cl[1:]:
                        extra_non_gc.append(("C", ci_dup, "C", c0, 0))

        # Merge all candidate equations (preferring `G==C` over dormant `K` constants)
        matched_g = set(known_gc.keys())
        matched_c = {ci for ci, _ in known_gc.values()}
        all_gc_eqs: list[_Eq] = [("G", gi, "C", ci, pol) for gi, (ci, pol) in sorted(known_gc.items())]
        seen_e: set[_Eq] = set(all_gc_eqs)
        for eq in extra_non_gc:
            if eq not in seen_e:
                seen_e.add(eq)
                all_gc_eqs.append(eq)

        merged_eqs: list[_Eq] = list(all_gc_eqs)
        for eq in cand_eqs:
            if eq[2] == "K" and ((eq[0] == "G" and eq[1] in matched_g) or (eq[0] == "C" and eq[1] in matched_c)):
                continue
            if eq not in seen_e:
                seen_e.add(eq)
                merged_eqs.append(eq)

        # Fast-Path Complete Bijection Discharge (for large >=64 FF designs with >=95% covered gold FFs):
        # Uses ONLY `all_gc_eqs` (G==C pairs + SAT-verified replicas & dead constants, NEVER unverified dormant K!).
        n_g_ffs = len(gold_m.ffs)
        covered_g = matched_g | {eq[1] for eq in all_gc_eqs if eq[0] == "G" and eq[2] == "K"}
        rem_now = deadline - time.monotonic()
        if n_g_ffs >= 64 and len(covered_g) >= int(0.95 * n_g_ffs) and rem_now >= 10.0:
            fast_eqs = list(all_gc_eqs)
            base_clean, base_unreset = _fast_base_clean_filter(
                gold_m,
                cand_m,
                fast_eqs,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
            )
            abc_refuted = False
            step_diag_note = ""
            if not base_unreset:
                # 100% base-clean complete bijection (e.g. SHA-3, SpMV): fast direct-AIGER ABC CEC first,
                # reserving budget for 1-step word-level Bitwuzla if wide multipliers don't close in ABC!
                ok_abc, eng_abc = _emit_step_abc_cec_check(
                    gold_m,
                    cand_m,
                    fast_eqs,
                    reset_port=reset_port,
                    reset_active=reset_active,
                    output_masks=masks,
                    work_dir=tdir,
                    timeout=min(rem_now * 0.35, 25.0),
                )
                if ok_abc:
                    return BijectionOutcome(
                        status="equiv",
                        rule="SEQ_BIJECTION_IND",
                        engine=eng_abc,
                        elapsed_s=round(time.monotonic() - t0, 3),
                        n_gold_ffs=n_g_ffs,
                        n_cand_ffs=len(cand_m.ffs),
                        n_proved_eqs=len(fast_eqs),
                        detail=f"complete base + 1-step induction + outputs via ABC CEC ({len(fast_eqs)} eqs)",
                    )
                if "refuted" in eng_abc:
                    abc_refuted = True
                    sd = _diagnose_step_mismatches_sim(
                        gold_m, cand_m, fast_eqs,
                        clock_port=clock_port, reset_port=reset_port, reset_active=reset_active, output_masks=masks,
                    )
                    if sd["n_step_ff_mismatches"] or sd["n_po_mismatches"]:
                        rm = [f"{x['reg']}({x['n_bad_bits']}b)" for x in sd["step_ff_mismatches"][:5]]
                        pm = [f"{x['port']}({x['n_bad_bits']}b)" for x in sd["po_mismatches"][:5]]
                        step_diag_note = f"; step_sim_mismatch(ffs={sd['n_step_ff_mismatches']} {rm}, pos={sd['n_po_mismatches']} {pm})"
                else:
                    # Bit-level ABC CEC undecided (e.g. 48x multipliers in SpMV): try single-frame word-level Bitwuzla!
                    rem_wl = deadline - time.monotonic()
                    if rem_wl >= 10.0:
                        ok_wl, eng_wl = _try_step_wordlevel_smtbmc(
                            gold_formal_v=gold_formal_v,
                            gate_formal_v=gate_formal_v,
                            gold_top=gold_top,
                            gate_top=gate_top,
                            gold_m=gold_m,
                            cand_m=cand_m,
                            eqs=fast_eqs,
                            clock_port=clock_port,
                            reset_port=reset_port,
                            reset_active=reset_active,
                            output_masks=masks,
                            work_dir=tdir,
                            timeout=min(rem_wl * 0.85, 65.0),
                        )
                        if ok_wl:
                            return BijectionOutcome(
                                status="equiv",
                                rule="SEQ_BIJECTION_IND",
                                engine=eng_wl,
                                elapsed_s=round(time.monotonic() - t0, 3),
                                n_gold_ffs=n_g_ffs,
                                n_cand_ffs=len(cand_m.ffs),
                                n_proved_eqs=len(fast_eqs),
                                detail=f"complete base + 1-step word-level Bitwuzla bijection ({len(fast_eqs)} eqs)",
                            )
            else:
                # Complete bijection WITH unreset data FFs (e.g. Vortex MD, Open8, Ibex RISC-V):
                # 1) Try ultra-fast X-Barrier Kleene Dual-Rail NI on `cand` (with exact LCF unreset side-condition).
                # 2) Run Lemma 1 (1-step ABC CEC + base check on `base_clean`).
                # 3) If `cand` NI was over-pessimistic (e.g. bit-blasted non-MUX cand) AND Lemma 1 PASSED,
                #    prove symmetric Dual-Rail Reset NI on `gold` (also checked for exact LCF side-condition)!
                rem_ni = deadline - time.monotonic()
                if rem_ni >= 10.0:
                    req_c_x = _unreset_sidecond_names(base_clean, base_unreset, gold_m, cand_m, "C")
                    ok_dr = False
                    eng_dr = "dr_skip"
                    if req_c_x is not None:
                        ok_dr, eng_dr = _prove_dualrail_reset_noninterference(
                            gate_formal_v=gate_formal_v,
                            gate_top=gate_top,
                            gold_m=gold_m,
                            cand_m=cand_m,
                            full_rel=fast_eqs,
                            clock_port=clock_port,
                            reset_port=reset_port,
                            reset_active=reset_active,
                            output_masks=masks,
                            work_dir=tdir / "dr_cand",
                            timeout=min(28.0, rem_ni * 0.40),
                            required_x_ff_names=req_c_x,
                        )
                    rem_l1 = deadline - time.monotonic()
                    req_g_x = None if ok_dr else _unreset_sidecond_names(base_clean, base_unreset, gold_m, cand_m, "G")
                    if (ok_dr or req_g_x is not None) and rem_l1 >= 8.0:
                        ok_l1, eng_l1 = _emit_step_abc_cec_check(
                            gold_m,
                            cand_m,
                            fast_eqs,
                            reset_port=reset_port,
                            reset_active=reset_active,
                            output_masks=masks,
                            work_dir=tdir,
                            timeout=min(rem_l1 * (0.90 if ok_dr else 0.50), 65.0),
                            base_eqs=base_clean,
                        )
                        if ok_l1 and ok_dr:
                            return BijectionOutcome(
                                status="equiv",
                                rule="SEQ_NONINTERF_STEP",
                                engine=f"{eng_l1}+{eng_dr}",
                                elapsed_s=round(time.monotonic() - t0, 3),
                                n_gold_ffs=n_g_ffs,
                                n_cand_ffs=len(cand_m.ffs),
                                n_proved_eqs=len(fast_eqs),
                                detail=f"dual-rail reset NI + 1-step ABC CEC ({len(base_clean)} ctrl + {len(base_unreset)} unreset FFs)",
                            )
                        if ok_l1 and not ok_dr and req_g_x is not None:
                            rem_g = deadline - time.monotonic()
                            if rem_g >= 8.0:
                                ok_dr_g, eng_dr_g = _prove_dualrail_reset_noninterference(
                                    gate_formal_v=gold_formal_v,
                                    gate_top=gold_top,
                                    gold_m=gold_m,
                                    cand_m=gold_m,
                                    full_rel=[("G", i, "C", i, 0) for i in range(n_g_ffs)],
                                    clock_port=clock_port,
                                    reset_port=reset_port,
                                    reset_active=reset_active,
                                    output_masks=masks,
                                    work_dir=tdir / "dr_gold",
                                    timeout=min(35.0, rem_g * 0.90),
                                    required_x_ff_names=req_g_x,
                                )
                                if ok_dr_g:
                                    return BijectionOutcome(
                                        status="equiv",
                                        rule="SEQ_NONINTERF_STEP",
                                        engine=f"{eng_l1}+gold_{eng_dr_g}",
                                        elapsed_s=round(time.monotonic() - t0, 3),
                                        n_gold_ffs=n_g_ffs,
                                        n_cand_ffs=len(cand_m.ffs),
                                        n_proved_eqs=len(fast_eqs),
                                        detail=f"gold dual-rail reset NI + 1-step ABC CEC ({len(base_clean)} ctrl + {len(base_unreset)} unreset FFs)",
                                    )
                        if "refuted" in eng_l1:
                            abc_refuted = True
                            sd = _diagnose_step_mismatches_sim(
                                gold_m, cand_m, fast_eqs,
                                clock_port=clock_port, reset_port=reset_port, reset_active=reset_active, output_masks=masks,
                            )
                            if sd["n_step_ff_mismatches"] or sd["n_po_mismatches"]:
                                rm = [f"{x['reg']}({x['n_bad_bits']}b)" for x in sd["step_ff_mismatches"][:5]]
                                pm = [f"{x['port']}({x['n_bad_bits']}b)" for x in sd["po_mismatches"][:5]]
                                step_diag_note = f"; step_sim_mismatch(ffs={sd['n_step_ff_mismatches']} {rm}, pos={sd['n_po_mismatches']} {pm})"

            # 2) If ABC CEC was undecided (not refuted on a 100% map) and unreset data FFs exist
            # (e.g. multiplier + unreset product reg -> k=2..3 induction), try Word-Level Auxiliary k-Induction!
            rem_k = deadline - time.monotonic()
            if not (abc_refuted and len(covered_g) >= n_g_ffs) and len(base_clean) >= int(0.75 * n_g_ffs) and rem_k >= 10.0:
                kind_depth = 1 if not base_unreset else 3
                kind_cap = 45.0 if not base_unreset else 30.0
                ok_k, eng_k = _try_kind_aux_smtbmc(
                    gold_formal_v=gold_formal_v,
                    gate_formal_v=gate_formal_v,
                    gold_top=gold_top,
                    gate_top=gate_top,
                    gold_m=gold_m,
                    cand_m=cand_m,
                    base_clean_gc=base_clean,
                    clock_port=clock_port,
                    reset_port=reset_port,
                    reset_active=reset_active,
                    output_masks=masks,
                    work_dir=tdir,
                    timeout=min(rem_k * 0.85, kind_cap),
                    depth=kind_depth,
                )
                if ok_k:
                    return BijectionOutcome(
                        status="equiv",
                        rule="SEQ_KIND_BIJECTION",
                        engine=eng_k,
                        elapsed_s=round(time.monotonic() - t0, 3),
                        n_gold_ffs=n_g_ffs,
                        n_cand_ffs=len(cand_m.ffs),
                        n_proved_eqs=len(base_clean),
                        detail=f"word-level k={kind_depth} induction with {len(base_clean)}/{n_g_ffs} base-clean state assertions",
                    )

        # General Chockler fixed-point inductive pruning (compute `sat_deadline` from NOW, never from t0!)
        now_sat = time.monotonic()
        rem_sat = max(0.0, deadline - now_sat)
        sat_deadline = now_sat + min(rem_sat * 0.50, max(4.0, rem_sat - 10.0))
        closed_eqs, all_surviving, base_ok, outputs_ok, hit_budget = _prune_inductive_subset(
            gold_m,
            cand_m,
            merged_eqs,
            clock_port=clock_port,
            reset_port=reset_port,
            reset_active=reset_active,
            output_masks=masks,
            deadline=sat_deadline,
        )

        # Case 1: Instant complete CaDiCaL 1-step bijection proof!
        if outputs_ok and closed_eqs:
            return BijectionOutcome(
                status="equiv",
                rule="SEQ_BIJECTION_IND",
                engine="cadical_bijection",
                elapsed_s=round(time.monotonic() - t0, 3),
                n_gold_ffs=n_g_ffs,
                n_cand_ffs=len(cand_m.ffs),
                n_proved_eqs=len(closed_eqs),
                detail=f"base + 1-step induction + outputs proved ({len(closed_eqs)} state eqs)",
            )

        # Case 2: Wide arithmetic / hard step cone -> try multi-output ABC `cec -n` on full surviving set!
        rem = deadline - time.monotonic()
        if hit_budget and rem >= 8.0 and all_surviving:
            ok_abc, eng_abc = _emit_step_abc_cec_check(
                gold_m,
                cand_m,
                all_surviving,
                reset_port=reset_port,
                reset_active=reset_active,
                output_masks=masks,
                work_dir=tdir,
                timeout=min(rem * 0.85, 75.0),
            )
            if ok_abc:
                return BijectionOutcome(
                    status="equiv",
                    rule="SEQ_BIJECTION_IND",
                    engine=eng_abc,
                    elapsed_s=round(time.monotonic() - t0, 3),
                    n_gold_ffs=n_g_ffs,
                    n_cand_ffs=len(cand_m.ffs),
                    n_proved_eqs=len(all_surviving),
                    detail=f"base + 1-step induction + outputs proved via ABC CEC ({len(all_surviving)} eqs)",
                )

        # Case 2b: Reset Noninterference + Complete Warmup Bijection (`SEQ_NONINTERF_STEP`)!
        rem = deadline - time.monotonic()
        if (late_eqs or len(matched_g) >= int(0.80 * n_g_ffs)) and rem >= 12.0:
            ctrl_eqs: list[_Eq] = []
            ctrl_g_idxs: set[int] = set()
            for eq in base_ok:
                sa, ia, sb_, ib, pol = eq
                if sa == "G" and sb_ in ("C", "K") and ia not in ctrl_g_idxs:
                    ctrl_g_idxs.add(ia)
                    ctrl_eqs.append(eq)
                elif sa == "C" and sb_ == "K":
                    ctrl_eqs.append(eq)
            u_data: list[_Eq] = []
            seen_u_g: set[int] = set(ctrl_g_idxs)
            for eq in all_gc_eqs:
                sa, ia, sb_, ib, pol = eq
                if sa == "G" and sb_ == "C" and ia not in seen_u_g:
                    seen_u_g.add(ia)
                    u_data.append(eq)
            if u_data and len(ctrl_g_idxs) + len(u_data) >= int(0.80 * n_g_ffs):
                full_rel = ctrl_eqs + u_data
                req_c2 = _unreset_sidecond_names(ctrl_eqs, u_data, gold_m, cand_m, "C")
                ok_l2 = False
                eng_l2 = "dr_skip"
                if req_c2 is not None:
                    ok_l2, eng_l2 = _prove_dualrail_reset_noninterference(
                        gate_formal_v=gate_formal_v,
                        gate_top=gate_top,
                        gold_m=gold_m,
                        cand_m=cand_m,
                        full_rel=full_rel,
                        clock_port=clock_port,
                        reset_port=reset_port,
                        reset_active=reset_active,
                        output_masks=masks,
                        work_dir=tdir / "dr_cand_2b",
                        timeout=min(25.0, rem * 0.45),
                        required_x_ff_names=req_c2,
                    )
                rem2 = deadline - time.monotonic()
                if ok_l2 and rem2 >= 8.0:
                    ok_l1, eng_l1 = _emit_step_abc_cec_check(
                        gold_m,
                        cand_m,
                        full_rel,
                        reset_port=reset_port,
                        reset_active=reset_active,
                        output_masks=masks,
                        work_dir=tdir,
                        timeout=min(rem2 * 0.90, 80.0),
                        base_eqs=ctrl_eqs,
                    )
                    if ok_l1:
                        return BijectionOutcome(
                            status="equiv",
                            rule="SEQ_NONINTERF_STEP",
                            engine=f"{eng_l1}+{eng_l2}",
                            elapsed_s=round(time.monotonic() - t0, 3),
                            n_gold_ffs=n_g_ffs,
                            n_cand_ffs=len(cand_m.ffs),
                            n_proved_eqs=len(full_rel),
                            detail=f"dual-rail NI ({len(ctrl_g_idxs)} ctrl + {len(u_data)} unreset FFs) + 1-step ABC CEC",
                        )
                elif rem2 >= 12.0:
                    ok_l1, eng_l1 = _emit_step_abc_cec_check(
                        gold_m,
                        cand_m,
                        full_rel,
                        reset_port=reset_port,
                        reset_active=reset_active,
                        output_masks=masks,
                        work_dir=tdir,
                        timeout=min(rem2 * 0.55, 30.0),
                        base_eqs=ctrl_eqs,
                    )
                    rem3 = deadline - time.monotonic()
                    req_g2 = _unreset_sidecond_names(ctrl_eqs, u_data, gold_m, cand_m, "G")
                    if ok_l1 and rem3 >= 8.0 and req_g2 is not None:
                        ok_l2g, eng_l2g = _prove_dualrail_reset_noninterference(
                            gate_formal_v=gold_formal_v,
                            gate_top=gold_top,
                            gold_m=gold_m,
                            cand_m=gold_m,
                            full_rel=[("G", i, "C", i, 0) for i in range(n_g_ffs)],
                            clock_port=clock_port,
                            reset_port=reset_port,
                            reset_active=reset_active,
                            output_masks=masks,
                            work_dir=tdir / "dr_gold_2b",
                            timeout=min(28.0, rem3 * 0.65),
                            required_x_ff_names=req_g2,
                        )
                        if ok_l2g:
                            return BijectionOutcome(
                                status="equiv",
                                rule="SEQ_NONINTERF_STEP",
                                engine=f"{eng_l1}+gold_{eng_l2g}",
                                elapsed_s=round(time.monotonic() - t0, 3),
                                n_gold_ffs=n_g_ffs,
                                n_cand_ffs=len(cand_m.ffs),
                                n_proved_eqs=len(full_rel),
                                detail=f"gold dual-rail NI ({len(ctrl_g_idxs)} ctrl + {len(u_data)} unreset FFs) + 1-step ABC CEC",
                            )
                        rem3 = deadline - time.monotonic()
                    if ok_l1 and rem3 >= 6.0:
                        ok_l2b, eng_l2b = _prove_two_copy_reset_noninterference(
                            gold_m,
                            ctrl_g_idxs,
                            clock_port=clock_port,
                            reset_port=reset_port,
                            reset_active=reset_active,
                            output_masks=masks,
                            work_dir=tdir,
                            timeout=rem3,
                        )
                        if ok_l2b:
                            return BijectionOutcome(
                                status="equiv",
                                rule="SEQ_NONINTERF_STEP",
                                engine=f"{eng_l1}+{eng_l2b}",
                                elapsed_s=round(time.monotonic() - t0, 3),
                                n_gold_ffs=n_g_ffs,
                                n_cand_ffs=len(cand_m.ffs),
                                n_proved_eqs=len(full_rel),
                                detail=f"2-copy reset NI ({len(ctrl_g_idxs)} ctrl + {len(u_data)} unreset FFs) + 1-step ABC CEC",
                            )

        # Case 2c: Word-Level Auxiliary k-Induction fallback for medium (<64 FF or partial-hit) circuits!
        rem = deadline - time.monotonic()
        base_gc_ok = [eq for eq in base_ok if eq[0] == "G" and eq[2] == "C"]
        if rem >= 10.0 and len(base_gc_ok) >= max(4, int(0.75 * n_g_ffs)):
            ok_k, eng_k = _try_kind_aux_smtbmc(
                gold_formal_v=gold_formal_v,
                gate_formal_v=gate_formal_v,
                gold_top=gold_top,
                gate_top=gate_top,
                gold_m=gold_m,
                cand_m=cand_m,
                base_clean_gc=base_gc_ok,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
                output_masks=masks,
                work_dir=tdir,
                timeout=min(rem * 0.85, 28.0),
                depth=3,
            )
            if ok_k:
                return BijectionOutcome(
                    status="equiv",
                    rule="SEQ_KIND_BIJECTION",
                    engine=eng_k,
                    elapsed_s=round(time.monotonic() - t0, 3),
                    n_gold_ffs=n_g_ffs,
                    n_cand_ffs=len(cand_m.ffs),
                    n_proved_eqs=len(base_gc_ok),
                    detail=f"word-level k-induction ({len(base_gc_ok)}/{n_g_ffs} state assertions)",
                )

        # Case 3: Partial 100% CLOSED inductive invariant `closed_eqs` -> strengthen residual sequential miter
        # ONLY when `closed_eqs` eliminates a substantial fraction (>=15% and >=8 FFs) of state space, so tiny
        # 1-FF partial miters never replace clean original `miter.aig` on retimed circuits (e.g. T5_03)!
        strengthened_v: str | None = None
        if len(closed_eqs) >= max(8, int(0.15 * n_g_ffs)):
            strengthened_v = _build_invariant_strengthened_miter(
                gold_m,
                cand_m,
                closed_eqs,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
                output_masks=masks,
            )

        matched_c_set = {eq[3] for eq in all_gc_eqs if eq[0] == "G" and eq[2] == "C"} | {
            eq[1] for eq in all_gc_eqs if eq[0] == "C" and eq[2] in ("C", "K")
        }
        unm_g = [
            (gold_m.ffs[i].names[0] if gold_m.ffs[i].names else f"g_ff{i}")
            for i in range(n_g_ffs)
            if i not in matched_g
        ][:6]
        unm_c = [
            (cand_m.ffs[j].names[0] if cand_m.ffs[j].names else f"c_ff{j}")
            for j in range(len(cand_m.ffs))
            if j not in matched_c_set
        ][:6]
        # Also make sure `step_diag_note` is initialized even if fast-path was skipped
        # (bound safely right before return)
        unm_note = ""
        if unm_g or unm_c:
            unm_note = f"; unmatched_gold={unm_g}, unmatched_cand={unm_c}"
        if "step_diag_note" in locals() and step_diag_note:
            unm_note += step_diag_note

        return BijectionOutcome(
            status="unknown",
            rule="SEQ_NONINTERF_STEP" if strengthened_v else "none",
            engine="bijection_partial" if strengthened_v else "bijection_undecided",
            elapsed_s=round(time.monotonic() - t0, 3),
            n_gold_ffs=n_g_ffs,
            n_cand_ffs=len(cand_m.ffs),
            n_proved_eqs=len(closed_eqs),
            strengthened_miter_v=strengthened_v,
            detail=(
                f"matched={len(matched_g)}/{n_g_ffs}, closed={len(closed_eqs)}/{n_g_ffs}, "
                f"base={len(base_ok)}, surv={len(all_surviving)}, late={len(late_eqs)}{unm_note}"
            ),
        )
