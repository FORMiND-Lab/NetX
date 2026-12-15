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
            f"prep -top {top} -flatten; memory_map; async2sync; opt_dff -keepdc; "
            f"dffunmap; techmap; opt_clean; write_json {jpath}"
        )
    else:
        ys = (
            f"read_verilog -formal -sv {formal_verilog}; "
            f"prep -top {top} -flatten; memory_map; async2sync; opt_dff -keepdc; "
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
) -> None:
    """Fast dense-array 64-lane AIG evaluation (5-8x faster than dict lookups).

    op codes: 0=BUF, 1=NOT, 2=AND, 3=NAND, 4=OR, 5=NOR, 6=XOR, 7=XNOR,
              8=ANDNOT, 9=ORNOT, 10=MUX, 11=NMUX.
    """
    m = _MASK64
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
    n_batches: int = 4,
    n_cycles: int | None = None,
) -> tuple[list[_Eq], list[_Eq]]:
    """64-bit dense word-parallel multi-bias simulation discovery.

    Returns `(all_cycle_eqs, warmup_unreset_eqs)`:
      - `all_cycle_eqs`: candidates matching from cycle 1 onward (for `R_ind`).
      - `warmup_unreset_eqs`: functional `("G", gi, "C", ci, pol)` pairs matching
        over post-warmup cycles (`cyc >= n_cycles // 3`), capturing unreset
        pipeline/FIFO payload FFs once overwritten.
    """
    rng = random.Random(20261214)
    n_g = len(gold_m.ffs)
    n_c = len(cand_m.ffs)
    max_gates = max(len(gold_m.gates), len(cand_m.gates))
    if n_cycles is None:
        n_cycles = 110 if (max_gates > 4000 or max(n_g, n_c) >= 100) else 96
    warmup_start = 45 if n_cycles >= 100 else max(16, n_cycles // 2)

    g_size, g_pi, g_q, g_d, g_any, g_ops = _compile_dense_sim(gold_m)
    c_size, c_pi, c_q, c_d, c_any, c_ops = _compile_dense_sim(cand_m)

    g_sigs: list[list[int]] = [[] for _ in range(n_g)]
    c_sigs: list[list[int]] = [[] for _ in range(n_c)]
    g_late: list[list[int]] = [[] for _ in range(n_g)]
    c_late: list[list[int]] = [[] for _ in range(n_c)]

    input_keys = sorted(
        k for k in set(gold_m.pi_bits) | set(cand_m.pi_bits)
        if k[0] not in (clock_port, reset_port)
    )
    input_port_names = sorted({k[0] for k in input_keys})
    # Precompute quiet-port masks across 64 lanes so batch 2 holds each port at 0/1 in dedicated lanes
    # (prevents IRQ/stall/clear pins from permanently trapping CPUs/controllers during random sim!)
    port_zero_mask: dict[str, int] = {}
    if input_port_names:
        for p_idx, pname in enumerate(input_port_names):
            # Each port gets a dedicated 8-lane window held at 0 (plus lanes 56..63 ultra-sparse)
            shift = (p_idx * 8) % 56
            port_zero_mask[pname] = _MASK64 ^ (0xFF << shift)

    rst_act_word = _MASK64 if reset_active == 1 else 0
    rst_deact_word = _MASK64 ^ rst_act_word
    g_rst_idx = g_pi.get((reset_port, 0))
    c_rst_idx = c_pi.get((reset_port, 0))

    # Pre-pair shared input indices for inner loop speed
    pi_pairs = [(k[0], g_pi.get(k), c_pi.get(k)) for k in input_keys]

    for batch_idx in range(n_batches):
        gv = [0] * g_size
        gv[1] = _MASK64
        cv = [0] * c_size
        cv[1] = _MASK64
        for i, ff in enumerate(gold_m.ffs):
            gv[g_q[i]] = 0 if ff.init == "0" else (_MASK64 if ff.init == "1" else rng.getrandbits(64))
        for i, ff in enumerate(cand_m.ffs):
            cv[c_q[i]] = 0 if ff.init == "0" else (_MASK64 if ff.init == "1" else rng.getrandbits(64))

        held_pi: list[int] = [0] * len(pi_pairs)
        for cyc in range(n_cycles):
            # Keep batch 0 reset-free after cycle 0 (uniform 50/50 PIs) so long dividers/skid-buffers
            # flush completely in all 64 lanes for `g_late`/`c_late`; test mid-run reset in batch 3.
            rst_w = rst_act_word if (cyc == 0 or (batch_idx == 3 and cyc == n_cycles - 12)) else rst_deact_word
            if g_rst_idx is not None:
                gv[g_rst_idx] = rst_w
            if c_rst_idx is not None:
                cv[c_rst_idx] = rst_w
            refresh_pi = (batch_idx != 3) or (cyc % 4 == 0)
            for pi_i, (pname, gi_p, ci_p) in enumerate(pi_pairs):
                if refresh_pi or cyc == 0:
                    if batch_idx == 1:
                        w = rng.getrandbits(64) | rng.getrandbits(64) | rng.getrandbits(64)
                    elif batch_idx == 2:
                        w = rng.getrandbits(64) & port_zero_mask.get(pname, _MASK64)
                        # Lanes 56..63: ultra-sparse ~1.5% ones
                        sparse = (
                            rng.getrandbits(8) & rng.getrandbits(8) & rng.getrandbits(8)
                            & rng.getrandbits(8) & rng.getrandbits(8) & rng.getrandbits(8)
                        )
                        w = (w & ((1 << 56) - 1)) | (sparse << 56)
                    else:
                        w = rng.getrandbits(64)
                    held_pi[pi_i] = w
                else:
                    w = held_pi[pi_i]
                if gi_p is not None:
                    gv[gi_p] = w
                if ci_p is not None:
                    cv[ci_p] = w
            for ab in g_any:
                gv[ab] = rng.getrandbits(64)
            for ab in c_any:
                cv[ab] = rng.getrandbits(64)

            _eval_gates_u64_dense(g_ops, gv)
            _eval_gates_u64_dense(c_ops, cv)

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
        all_one = (_MASK64,) * ln

        def _canon(sig_list: list[int]) -> tuple[tuple[int, ...], int]:
            t = tuple(sig_list)
            if t == all_zero:
                return all_zero, 0
            if t == all_one:
                return all_zero, 1
            for w in t:
                if w != 0 and w != _MASK64:
                    if w & 1:
                        return tuple(x ^ _MASK64 for x in t), 1
                    return t, 0
            if t[0] & 1:
                return tuple(x ^ _MASK64 for x in t), 1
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
                    # for SAT-Guided Witness Discovery (and post-SAT duplicate-replica pairing).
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
) -> tuple[bool, str]:
    """Verify Base (for `base_eqs` or all `eqs`) + 1-Step Transition + Output Equivalence via ABC `cec -n`.

    Handles wide multipliers / FMAs / ALUs (e.g. T3_02, T3_06, T3_03, T3_08) in seconds where raw
    single-solver CaDiCaL hits conflict budgets.
    """
    if not eqs:
        return False, "empty eqs"
    # Build canonical equivalence classes over {"K0", "K1", ("G", i), ("C", j)} with polarities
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
        # Keep constants ("K", 0) as root if present
        if rb[0] == "K":
            ra, rb = rb, ra
        parent[rb] = (ra, rel)
        return True

    _union(("K", 0), ("K", 1), 1)
    for sa, ia, sb_, ib, pol in eqs:
        if not _union((sa, ia), (sb_, ib), pol):
            return False, "contradictory eqs"

    # Build a pure combinational Verilog miter for BOTH Step+Output AND Base, check via Yosys+ABC `cec`
    yosys = resolve_tool("yosys")
    abc = resolve_tool("yosys-abc")
    all_pi_keys = sorted(set(gold_m.pi_bits) | set(cand_m.pi_bits))

    def _emit_comb_circuit(side: str, m: _StepModel, pi_map: dict[tuple[str, int], str], q_map: list[str], prefix: str) -> tuple[list[str], list[str], dict[tuple[str, int], str]]:
        lines: list[str] = []
        wname: dict[int, str] = {}
        for k, b in m.pi_bits.items():
            wname[b] = pi_map[k]
        for i, ff in enumerate(m.ffs):
            wname[ff.q_bit] = q_map[i]
        for idx_a, ab in enumerate(m.any_bits):
            an = f"{prefix}_any_{idx_a}"
            wname[ab] = an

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
        return lines, d_refs, po_refs

    # Deduplicate same-order inputs and keep PIs strictly aligned by position (`cec` without `-n`
    # when both AIGERs share identical declared PI ordering via a dummy XOR parity wire? No: use
    # `write_aiger -symbols` and ensure every declared input is referenced in BOTH modules so
    # Yosys never drops an unused input and `cec -n` matches 100% of inputs by name!).
    def _run_pair_abc_cec(
        in_list: list[str],
        g_body: list[str],
        c_body: list[str],
        pairs: list[tuple[str, str]],
        tag: str,
        t_sec: float,
    ) -> tuple[bool, str]:
        """Use ABC's dedicated multi-output `cec -n` (simulation + incremental FRAIG + SAT sweep)."""
        if not pairs:
            return True, "trivial"
        n_o = len(pairs)
        in_str = ", ".join(in_list) if in_list else "_dummy"
        g_mod = [
            f"module {tag}_g(input {in_str}, output [{n_o - 1}:0] y);",
            *g_body,
            *[f"  assign y[{i}] = {ga};" for i, (ga, _) in enumerate(pairs)],
            "endmodule",
        ]
        c_mod = [
            f"module {tag}_c(input {in_str}, output [{n_o - 1}:0] y);",
            *c_body,
            *[f"  assign y[{i}] = {cb};" for i, (_, cb) in enumerate(pairs)],
            "endmodule",
        ]
        vg = work_dir / f"{tag}_g.v"
        vc = work_dir / f"{tag}_c.v"
        ag = work_dir / f"{tag}_g.aig"
        ac = work_dir / f"{tag}_c.aig"
        vg.write_text("\n".join(g_mod) + "\n", encoding="utf-8")
        vc.write_text("\n".join(c_mod) + "\n", encoding="utf-8")
        r1 = run_safe(
            [
                yosys, "-q", "-p",
                f"read_verilog -sv {vg}; prep -top {tag}_g -flatten; aigmap; opt_clean; write_aiger -symbols {ag}; "
                f"design -reset; "
                f"read_verilog -sv {vc}; prep -top {tag}_c -flatten; aigmap; opt_clean; write_aiger -symbols {ac}",
            ],
            cwd=work_dir,
            timeout=min(40.0, t_sec),
            mem_limit_mb=4096.0,
        )
        if r1.returncode != 0 or not ag.is_file() or not ac.is_file():
            return False, f"yosys aiger fail: {r1.output[-200:]}"
        r2 = run_safe(
            [abc, "-c", f"cec -n {ag} {ac}"],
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
    # 1. Build & prove STEP + OUTPUT via multi-output ABC `cec -n`
    in_decls: list[str] = []
    pi_names: dict[tuple[str, int], str] = {}
    for idx_p, k in enumerate(all_pi_keys):
        pn = f"pi_{idx_p}"
        pi_names[k] = pn
        in_decls.append(pn)
    for idx_a in range(len(gold_m.any_bits)):
        in_decls.append(f"g_any_{idx_a}")
    for idx_a in range(len(cand_m.any_bits)):
        in_decls.append(f"c_any_{idx_a}")

    root_wires: dict[tuple[str, int], str] = {("K", 0): "1'b0"}
    def _q_expr(node: tuple[str, int]) -> str:
        r, pol = _find(node)
        if r not in root_wires:
            wn = f"st_{len(root_wires)}"
            root_wires[r] = wn
            in_decls.append(wn)
        base = root_wires[r]
        if base == "1'b0":
            return "1'b1" if pol else "1'b0"
        return f"~{base}" if pol else base

    gq_exprs = [_q_expr(("G", i)) for i in range(len(gold_m.ffs))]
    cq_exprs = [_q_expr(("C", i)) for i in range(len(cand_m.ffs))]
    g_lines, gd_refs, gpo_refs = _emit_comb_circuit("G", gold_m, pi_names, gq_exprs, "g")
    c_lines, cd_refs, cpo_refs = _emit_comb_circuit("C", cand_m, pi_names, cq_exprs, "c")

    def _inv(expr: str) -> str:
        if expr == "1'b0":
            return "1'b1"
        if expr == "1'b1":
            return "1'b0"
        return f"~({expr})"

    # Split cross-circuit pairs (`G` vs `C`/`K`) cleanly into `step_g` vs `step_c`!
    step_pairs: list[tuple[str, str]] = []
    same_side_extra_g: list[str] = []
    same_side_extra_c: list[str] = []
    for sa, ia, sb_, ib, pol in eqs:
        if sa == "G" and sb_ == "C":
            step_pairs.append((gd_refs[ia], _inv(cd_refs[ib]) if pol else cd_refs[ib]))
        elif sa == "G" and sb_ == "K":
            step_pairs.append((gd_refs[ia], "1'b1" if (ib ^ pol) else "1'b0"))
        elif sa == "C" and sb_ == "K":
            step_pairs.append(("1'b1" if (ib ^ pol) else "1'b0", cd_refs[ia]))
        elif sa == "G" and sb_ == "G":
            rb = _inv(gd_refs[ib]) if pol else gd_refs[ib]
            step_pairs.append((f"({gd_refs[ia]} ^ {rb})", "1'b0"))
        elif sa == "C" and sb_ == "C":
            rb = _inv(cd_refs[ib]) if pol else cd_refs[ib]
            step_pairs.append(("1'b0", f"({cd_refs[ia]} ^ {rb})"))

    # Output equivalence (honoring output_masks — if masked, compare `g_guard & g_po` vs `c_guard & c_po`
    # since `g_guard == c_guard` is already checked as an unmasked output pair!)
    for p in gold_m.ports:
        if p["direction"] != "output":
            continue
        pn = p["name"]
        guard = output_masks.get(pn)
        gg = gpo_refs.get((guard, 0)) if guard else None
        cg = cpo_refs.get((guard, 0)) if guard else None
        for b_idx in range(p["width"]):
            gv = gpo_refs[(pn, b_idx)]
            cv = cpo_refs[(pn, b_idx)]
            if gg and cg:
                step_pairs.append((f"({gg} & {gv})", f"({cg} & {cv})"))
            else:
                step_pairs.append((gv, cv))

    ok_step, msg_step = _run_pair_abc_cec(
        in_decls, g_lines + same_side_extra_g, c_lines + same_side_extra_c,
        step_pairs, "step_miter", max(10.0, timeout * 0.7),
    )
    if not ok_step:
        return False, f"step:{msg_step}"

    # 2. Build & prove BASE via multi-output ABC `cec -n` (rst = reset_active, explicit .INIT honored, INIT=x free!)
    b_in_decls: list[str] = []
    b_pi_names: dict[tuple[str, int], str] = {}
    for idx_p, k in enumerate(all_pi_keys):
        if k[0] == reset_port:
            b_pi_names[k] = "1'b1" if reset_active == 1 else "1'b0"
        else:
            pn = f"pi_{idx_p}"
            b_pi_names[k] = pn
            b_in_decls.append(pn)
    for idx_a in range(len(gold_m.any_bits)):
        b_in_decls.append(f"g_any_{idx_a}")
    for idx_a in range(len(cand_m.any_bits)):
        b_in_decls.append(f"c_any_{idx_a}")
    bgq: list[str] = []
    for i, ff in enumerate(gold_m.ffs):
        if ff.init == "0":
            bgq.append("1'b0")
        elif ff.init == "1":
            bgq.append("1'b1")
        else:
            wn = f"gq0_{i}"
            b_in_decls.append(wn)
            bgq.append(wn)
    bcq: list[str] = []
    for i, ff in enumerate(cand_m.ffs):
        if ff.init == "0":
            bcq.append("1'b0")
        elif ff.init == "1":
            bcq.append("1'b1")
        else:
            wn = f"cq0_{i}"
            b_in_decls.append(wn)
            bcq.append(wn)

    bg_lines, bgd_refs, _ = _emit_comb_circuit("G", gold_m, b_pi_names, bgq, "g")
    bc_lines, bcd_refs, _ = _emit_comb_circuit("C", cand_m, b_pi_names, bcq, "c")

    base_check_eqs = eqs if base_eqs is None else base_eqs
    if not base_check_eqs:
        return True, "abc_cec_step_only"
    base_pairs: list[tuple[str, str]] = []
    for sa, ia, sb_, ib, pol in base_check_eqs:
        if sa == "G" and sb_ == "C":
            base_pairs.append((bgd_refs[ia], _inv(bcd_refs[ib]) if pol else bcd_refs[ib]))
        elif sa == "G" and sb_ == "K":
            base_pairs.append((bgd_refs[ia], "1'b1" if (ib ^ pol) else "1'b0"))
        elif sa == "C" and sb_ == "K":
            base_pairs.append(("1'b1" if (ib ^ pol) else "1'b0", bcd_refs[ia]))
        elif sa == "G" and sb_ == "G":
            rb = _inv(bgd_refs[ib]) if pol else bgd_refs[ib]
            base_pairs.append((f"({bgd_refs[ia]} ^ {rb})", "1'b0"))
        elif sa == "C" and sb_ == "C":
            rb = _inv(bcd_refs[ib]) if pol else bcd_refs[ib]
            base_pairs.append(("1'b0", f"({bcd_refs[ia]} ^ {rb})"))

    rem_t = max(8.0, timeout - (time.monotonic() - t0))
    ok_base, msg_base = _run_pair_abc_cec(
        b_in_decls, bg_lines, bc_lines, base_pairs, "base_miter", rem_t,
    )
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
    budget_s: float = 3.5,
) -> dict[int, tuple[int, int]]:
    """Pair remaining dormant / rare-enable FFs via quick random warm-injection + SAT toggle witnesses.

    Given `known` matched pairs `{gold_ff_idx: (cand_ff_idx, pol)}`, excites remaining
    unmatched FFs (`<= 128`) by:
      1. Brief warm-state injection (`burst=4,16`) setting matched FFs identically to random 64-bit words.
      2. CaDiCaL 1-step toggle-witness queries (`D[gi]=1` with `unm=0`, `D[gi]=0` with `unm=1`)
         packed into 64-lane `u64` evaluations across gold and cand.
    Strictly untrusted proposal: every returned pair is formally checked downstream.
    """
    n_g = len(gold_m.ffs)
    n_c = len(cand_m.ffs)
    if not known or len(known) >= n_g or (n_g - len(known)) > 128:
        return known

    deadline = time.monotonic() + max(0.5, float(budget_s))
    rng = random.Random(20261214)
    g_nxt, g_pi, g_ffq, g_ffd, _, g_ops = _compile_dense_sim(gold_m)
    c_nxt, c_pi, c_ffq, c_ffd, _, c_ops = _compile_dense_sim(cand_m)
    in_ports = [p for p in gold_m.ports if p["direction"] == "input" and p["name"] != clock_port]
    known = dict(known)

    # Phase A: quick warm-state random injection (catches multi-cycle opcodes in ~0.2s)
    for burst in (4, 16):
        if time.monotonic() >= deadline:
            return known
        unm_g = [i for i in range(n_g) if i not in known]
        used_c = {ci for ci, _ in known.values()}
        unm_c = [i for i in range(n_c) if i not in used_c]
        if not unm_g or not unm_c:
            return known
        g_vals = [0] * g_nxt
        g_vals[1] = _MASK64
        c_vals = [0] * c_nxt
        c_vals[1] = _MASK64
        g_sigs: list[list[int]] = [[] for _ in unm_g]
        c_sigs: list[list[int]] = [[] for _ in unm_c]
        for cyc in range(64):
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
        gb: dict[tuple[int, ...], list[int]] = defaultdict(list)
        cb: dict[tuple[int, ...], list[int]] = defaultdict(list)
        for k_i, gi in enumerate(unm_g):
            s = tuple(g_sigs[k_i])
            if any(x != 0 for x in s) and any(x != _MASK64 for x in s):
                gb[s].append(gi)
        for k_i, ci in enumerate(unm_c):
            s = tuple(c_sigs[k_i])
            if any(x != 0 for x in s) and any(x != _MASK64 for x in s):
                cb[s].append(ci)
        for s, gl in gb.items():
            if len(gl) == 1:
                cl = cb.get(s)
                if cl and len(cl) == 1:
                    known[gl[0]] = (cl[0], 0)
                else:
                    cl2 = cb.get(tuple(x ^ _MASK64 for x in s))
                    if cl2 and len(cl2) == 1:
                        known[gl[0]] = (cl2[0], 1)

    if len(known) >= n_g or time.monotonic() >= deadline:
        return known

    # Phase B: SAT-Guided Witness Discovery (wakes up 1-in-16k opcodes & wide carry chains in <0.6s!)
    sat = _SatBuilder()
    try:
        pi_lits = {k: sat.fresh() for k in gold_m.pi_bits}
        g_q_lits = [sat.fresh() for _ in gold_m.ffs]
        g_d_lits, _ = sat.encode_model(gold_m, pi_lits, g_q_lits)
        rst_lit = pi_lits.get((reset_port, 0))
        rst_deact_a = [-rst_lit if reset_active == 1 else rst_lit] if rst_lit else []

        for _rnd in range(64):
            if time.monotonic() >= deadline:
                break
            unm_g = [i for i in range(n_g) if i not in known]
            used_c = {ci for ci, _ in known.values()}
            unm_c = [i for i in range(n_c) if i not in used_c]
            if not unm_g or not unm_c or len(unm_g) > 96:
                break
            all_vecs: list[tuple[dict[tuple[str, int], int], dict[int, int], int]] = []
            base_a0 = rst_deact_a + [-g_q_lits[gi] for gi in unm_g]
            base_a1 = rst_deact_a + [g_q_lits[gi] for gi in unm_g]
            known_keys = list(known.keys())
            for gi in unm_g:
                if time.monotonic() >= deadline:
                    break
                for unm_val, b_a, want_d in ((0, base_a0, g_d_lits[gi]), (1, base_a1, -g_d_lits[gi])):
                    sat.solver.conf_budget(5_000)
                    if sat.solver.solve_limited(assumptions=b_a + [want_d]) is True:
                        mod = set(sat.solver.get_model() or [])
                        all_vecs.append((
                            {k: (1 if v in mod else 0) for k, v in pi_lits.items()},
                            {k: (1 if g_q_lits[k] in mod else 0) for k in known_keys},
                            unm_val,
                        ))
                        for _rep in range(2):
                            sample_k = rng.sample(known_keys, min(4, len(known_keys)))
                            nudges = [g_q_lits[k] if rng.getrandbits(1) else -g_q_lits[k] for k in sample_k]
                            sat.solver.conf_budget(5_000)
                            if sat.solver.solve_limited(assumptions=b_a + [want_d] + nudges) is True:
                                mod2 = set(sat.solver.get_model() or [])
                                all_vecs.append((
                                    {k: (1 if v in mod2 else 0) for k, v in pi_lits.items()},
                                    {k: (1 if g_q_lits[k] in mod2 else 0) for k in known_keys},
                                    unm_val,
                                ))
            # Also collect deterministic SAT distinguishing witnesses (`D[gi] != D[gj]`) to split
            # colliding buckets (e.g. parallel-load + carry-chain FFs like `vector_addr[10..15]`)!
            if not all_vecs:
                break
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
                    unm_mask = sum((1 << ln_i) for ln_i, (_, _, uv) in enumerate(chunk) if uv)
                    for gi_u in unm_g:
                        g_vals[g_ffq[gi_u]] = unm_mask
                    for ci_u in unm_c:
                        c_vals[c_ffq[ci_u]] = unm_mask
                    for gi_k, (ci_k, pol_k) in known.items():
                        w = sum((1 << ln_i) for ln_i, (_, kqv, _) in enumerate(chunk) if kqv.get(gi_k, 0))
                        g_vals[g_ffq[gi_k]] = w
                        c_vals[c_ffq[ci_k]] = (w ^ lmask) if pol_k else w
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
            # If any multi-FF gold bucket still collides, ask CaDiCaL directly for `D[ga] != D[gb]`!
            split_vecs: list[tuple[dict[tuple[str, int], int], dict[int, int], int]] = []
            for gl in gb.values():
                if len(gl) < 2 or time.monotonic() >= deadline:
                    continue
                g0 = gl[0]
                for g_other in gl[1:]:
                    if time.monotonic() >= deadline or len(split_vecs) >= 64:
                        break
                    diff_lit = sat.mk_xor(g_d_lits[g0], g_d_lits[g_other])
                    if diff_lit == -1:
                        continue
                    for unm_val, b_a in ((0, base_a0), (1, base_a1)):
                        sat.solver.conf_budget(5_000)
                        if sat.solver.solve_limited(assumptions=b_a + [diff_lit]) is True:
                            mod_s = set(sat.solver.get_model() or [])
                            split_vecs.append((
                                {k: (1 if v in mod_s else 0) for k, v in pi_lits.items()},
                                {k: (1 if g_q_lits[k] in mod_s else 0) for k in known_keys},
                                unm_val,
                            ))
                            break
            if split_vecs:
                all_vecs.extend(split_vecs)
                gb, cb, chunk_lens = _eval_and_bucket(all_vecs)
            added = 0
            for s, gl in gb.items():
                if len(gl) == 1:
                    cl = cb.get(s)
                    if cl and len(cl) == 1:
                        known[gl[0]] = (cl[0], 0)
                        added += 1
                    else:
                        ns = tuple(x ^ ((1 << clen) - 1) for x, clen in zip(s, chunk_lens))
                        cl2 = cb.get(ns)
                        if cl2 and len(cl2) == 1:
                            known[gl[0]] = (cl2[0], 1)
                            added += 1
            if added == 0:
                break
    finally:
        sat.close()
    return known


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
    pairs: list[tuple[str, str, int]] = []
    seen_g: set[int] = set()
    for sa, gi, sb_, ci, pol in base_clean_gc:
        if sa == "G" and sb_ == "C" and gi not in seen_g and gi in g_pub and ci in c_pub:
            seen_g.add(gi)
            pairs.append((g_pub[gi], c_pub[ci], pol))
    if len(pairs) < max(4, int(0.75 * len(gold_m.ffs))):
        return False, "kind_too_few_pairs"

    def _local_ref(n: str) -> str:
        if "[" in n and n.endswith("]"):
            base, rest = n.rsplit("[", 1)
            idx = "[" + rest
        else:
            base, idx = n, ""
        if any(not (ch.isalnum() or ch == "_") for ch in base) or (base and base[0].isdigit()):
            return f"\\{base} {idx}"
        return f"{base}{idx}"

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
    if not _add_aux_port(gold_formal_v, g_aux_v, gold_top, [_local_ref(gn) for gn, _, _ in pairs]):
        return False, "kind_gold_patch_fail"
    if not _add_aux_port(
        gate_formal_v,
        c_aux_v,
        gate_top,
        [(f"~({_local_ref(cn)})" if pol else _local_ref(cn)) for _, cn, pol in pairs],
    ):
        return False, "kind_gate_patch_fail"

    n_aux = len(pairs)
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
    r = run_safe([sby, "-f", str(sby_f)], cwd=kdir, timeout=timeout + 4.0, mem_limit_mb=4096.0)
    if r.returncode == 0 and "DONE (PASS" in r.output:
        return True, "bitwuzla_kind_bijection"
    return False, "kind_undecided"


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
    timeout: float = 20.0,
) -> tuple[bool, str]:
    """Sound Kleene 3-valued dual-rail X-propagation reset noninterference on `cand`.

    Extracts a MUX-preserved step model of `cand` (`preserve_mux=True`), initializes every FF
    that lacks matching explicit `.INIT(0/1)` on BOTH `gold` and `cand` to `x=1` (ensuring
    `π^-1(u_G)` is inside `DR(C)`'s initial set -> 100% LCF-sound!), applies conservative sound
    `$_MUX_` X-propagation (`sx ? 1'b1 : (sv ? bx : ax)`) to decouple pure-PI datapath cones
    (e.g., 33x33 multipliers), trims by COI from masked outputs, and proves `started => no X on
    any active output` via `abc dprove` (then `rIC3`).
    """
    t0 = time.monotonic()
    cm_mux = _extract_step_model(
        gate_formal_v, top=gate_top, work_dir=work_dir, timeout=min(15.0, timeout * 0.4), preserve_mux=True
    )
    if cm_mux is None or not cm_mux.ffs:
        return False, "dr_extract_fail"

    # Determine which cand FFs have matching explicit `.INIT(0/1)` on BOTH gold and cand (matched via public name).
    # For maximum soundness, any FF without verified matching explicit `.INIT` on both sides starts with `xq = 1'b1`.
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

    ins = [p for p in cm_mux.ports if p["direction"] == "input"]
    outs = [p for p in cm_mux.ports if p["direction"] == "output"]
    v_def: dict[str, str] = {}
    x_def: dict[str, str] = {}
    v_deps: dict[str, list[str]] = {}
    x_deps: dict[str, list[str]] = {}
    vmap: dict[int, str] = {}
    xmap: dict[int, str] = {}

    for (pn, bi), b in cm_mux.pi_bits.items():
        if pn == reset_port:
            vmap[b] = "rst_eff"
        else:
            w = next(p["width"] for p in ins if p["name"] == pn)
            vmap[b] = pn if w == 1 else f"{pn}[{bi}]"
        xmap[b] = "1'b0"

    ff_known_init: list[bool] = []
    for i, ff in enumerate(cm_mux.ffs):
        vmap[ff.q_bit] = f"vq_{i}"
        both_init = ff.init in ("0", "1") and any(nm in cand_match_init for nm in ff.names)
        ff_known_init.append(both_init)
        xmap[ff.q_bit] = "1'b0" if both_init else f"xq_{i}"

    for idx_a, ab in enumerate(cm_mux.any_bits):
        vmap[ab] = f"anyv_{idx_a}"
        xmap[ab] = "1'b1"

    def _rv(x: int | str) -> str:
        return ("1'b1" if x == "1" else "1'b0") if isinstance(x, str) else vmap.get(x, "1'b0")

    def _rx(x: int | str) -> str:
        return "1'b0" if isinstance(x, str) else xmap.get(x, "1'b0")

    for g_idx, (y, ct, inps) in enumerate(cm_mux.gates):
        av, ax = _rv(inps[0]), _rx(inps[0])
        vn = f"v_{g_idx}"
        vmap[y] = vn
        if ct == "$_BUF_":
            v_def[vn] = av
            v_deps[vn] = [av]
            xmap[y] = ax
            continue
        if ct == "$_NOT_":
            v_def[vn] = f"~{av}"
            v_deps[vn] = [av]
            xmap[y] = ax
            continue
        bv, bx = _rv(inps[1]), _rx(inps[1])
        if ct in ("$_AND_", "$_NAND_"):
            v_def[vn] = f"({av} & {bv})" if ct == "$_AND_" else f"~({av} & {bv})"
            v_deps[vn] = [av, bv]
            if ax == "1'b0" and bx == "1'b0":
                xmap[y] = "1'b0"
            elif ax == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({bx} & {av})"; x_deps[xn] = [bx, av]
            elif bx == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({ax} & {bv})"; x_deps[xn] = [ax, bv]
            else:
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"(({ax} & ({bx} | {bv})) | ({bx} & {av}))"; x_deps[xn] = [ax, bx, av, bv]
        elif ct in ("$_OR_", "$_NOR_"):
            v_def[vn] = f"({av} | {bv})" if ct == "$_OR_" else f"~({av} | {bv})"
            v_deps[vn] = [av, bv]
            if ax == "1'b0" and bx == "1'b0":
                xmap[y] = "1'b0"
            elif ax == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({bx} & ~{av})"; x_deps[xn] = [bx, av]
            elif bx == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({ax} & ~{bv})"; x_deps[xn] = [ax, bv]
            else:
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"(({ax} & ({bx} | ~{bv})) | ({bx} & ~{av}))"; x_deps[xn] = [ax, bx, av, bv]
        elif ct in ("$_XOR_", "$_XNOR_"):
            v_def[vn] = f"({av} ^ {bv})" if ct == "$_XOR_" else f"~({av} ^ {bv})"
            v_deps[vn] = [av, bv]
            if ax == "1'b0" and bx == "1'b0":
                xmap[y] = "1'b0"
            elif ax == "1'b0":
                xmap[y] = bx
            elif bx == "1'b0":
                xmap[y] = ax
            else:
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({ax} | {bx})"; x_deps[xn] = [ax, bx]
        elif ct == "$_ANDNOT_":
            v_def[vn] = f"({av} & ~{bv})"
            v_deps[vn] = [av, bv]
            if ax == "1'b0" and bx == "1'b0":
                xmap[y] = "1'b0"
            elif ax == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({bx} & {av})"; x_deps[xn] = [bx, av]
            elif bx == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({ax} & ~{bv})"; x_deps[xn] = [ax, bv]
            else:
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"(({ax} & ({bx} | ~{bv})) | ({bx} & {av}))"; x_deps[xn] = [ax, bx, av, bv]
        elif ct == "$_ORNOT_":
            v_def[vn] = f"({av} | ~{bv})"
            v_deps[vn] = [av, bv]
            if ax == "1'b0" and bx == "1'b0":
                xmap[y] = "1'b0"
            elif ax == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({bx} & ~{av})"; x_deps[xn] = [bx, av]
            elif bx == "1'b0":
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({ax} & {bv})"; x_deps[xn] = [ax, bv]
            else:
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"(({ax} & ({bx} | {bv})) | ({bx} & ~{av}))"; x_deps[xn] = [ax, bx, av, bv]
        elif ct in ("$_MUX_", "$_NMUX_"):
            sv, sx = _rv(inps[2]), _rx(inps[2])
            v_def[vn] = f"({sv} ? {bv} : {av})" if ct == "$_MUX_" else f"~({sv} ? {bv} : {av})"
            v_deps[vn] = [av, bv, sv]
            if ax == "1'b0" and bx == "1'b0" and sx == "1'b0":
                xmap[y] = "1'b0"
            elif sx == "1'b0":
                if ax == bx:
                    xmap[y] = ax
                else:
                    xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({sv} ? {bx} : {ax})"; x_deps[xn] = [sv, ax, bx]
            else:
                xn = f"x_{g_idx}"; xmap[y] = xn; x_def[xn] = f"({sx} ? 1'b1 : ({sv} ? {bx} : {ax}))"; x_deps[xn] = [sx, sv, ax, bx]
        else:
            return False, f"dr_unsupported_{ct}"

    bad_terms: list[str] = []
    coi_roots: list[str] = []
    for p in outs:
        pn = p["name"]
        guard = output_masks.get(pn)
        gv = _rv(cm_mux.po_bits[(guard, 0)]) if guard and (guard, 0) in cm_mux.po_bits else None
        gx = _rx(cm_mux.po_bits[(guard, 0)]) if guard and (guard, 0) in cm_mux.po_bits else None
        for bi in range(p["width"]):
            ox = _rx(cm_mux.po_bits[(pn, bi)])
            if ox == "1'b0":
                continue
            if gv is not None and gx is not None:
                bad_terms.append(f"(({gv} | {gx}) & {ox})")
                coi_roots.extend([gv, gx, ox])
            else:
                bad_terms.append(ox)
                coi_roots.append(ox)

    if not bad_terms:
        return True, "dualrail_trivial"

    needed: set[str] = set()
    stack = list(coi_roots)
    while stack:
        w = stack.pop()
        if w in needed or w in ("1'b0", "1'b1", "rst_eff"):
            continue
        needed.add(w)
        if w in v_deps:
            stack.extend(v_deps[w])
        elif w in x_deps:
            stack.extend(x_deps[w])
        elif w.startswith("vq_"):
            stack.append(_rv(cm_mux.ffs[int(w[3:])].d_bit))
        elif w.startswith("xq_"):
            stack.append(_rx(cm_mux.ffs[int(w[3:])].d_bit))

    needed_v_ffs = sorted(int(w[3:]) for w in needed if w.startswith("vq_"))
    needed_x_ffs = sorted(int(w[3:]) for w in needed if w.startswith("xq_"))
    edge_kw = "negedge" if (cm_mux.ffs and cm_mux.ffs[0].clk_edge == "N") else "posedge"

    lines = [f"module __dr_ni({', '.join(p['name'] for p in ins)}, output trigger);"]
    for p in ins:
        rng_s = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        lines.append(f"  input {rng_s}{p['name']};")
    lines += ["  reg started = 1'b0;", f"  wire rst_eff = !started ? 1'b{reset_active} : {reset_port};"]
    for i in needed_v_ffs:
        ff = cm_mux.ffs[i]
        lines.append(f"  reg vq_{i} = 1'b{ff.init};" if ff_known_init[i] else f"  reg vq_{i};")
    for i in needed_x_ffs:
        lines.append(f"  reg xq_{i} = 1'b1;")
    for idx_a in range(len(cm_mux.any_bits)):
        if f"anyv_{idx_a}" in needed:
            lines.append(f"  (* anyseq *) wire anyv_{idx_a};")
    for g_idx in range(len(cm_mux.gates)):
        vn, xn = f"v_{g_idx}", f"x_{g_idx}"
        if vn in needed and vn in v_def:
            lines.append(f"  wire {vn} = {v_def[vn]};")
        if xn in needed and xn in x_def:
            lines.append(f"  wire {xn} = {x_def[xn]};")
    lines += [f"  always @({edge_kw} {clock_port}) begin", "    started <= 1'b1;"]
    for i in needed_v_ffs:
        lines.append(f"    vq_{i} <= {_rv(cm_mux.ffs[i].d_bit)};")
    for i in needed_x_ffs:
        lines.append(f"    xq_{i} <= {_rx(cm_mux.ffs[i].d_bit)};")
    trig_rhs = " | ".join(bad_terms)
    lines += ["  end", f"  assign trigger = started && ({trig_rhs});", "endmodule\n"]

    yosys = resolve_tool("yosys")
    drv = work_dir / "dr_ni.v"
    dra = work_dir / "dr_ni.aig"
    drv.write_text("\n".join(lines), encoding="utf-8")
    rem_b = max(4.0, timeout - (time.monotonic() - t0))
    r1 = run_safe(
        [
            yosys, "-q", "-p",
            f"read_verilog -formal -sv {drv}; prep -top __dr_ni -flatten; async2sync; dffunmap; "
            f"techmap; setundef -anyseq; aigmap; opt_clean; write_aiger -zinit {dra}",
        ],
        cwd=work_dir,
        timeout=min(15.0, rem_b * 0.5),
        mem_limit_mb=4096.0,
    )
    if r1.returncode != 0 or not dra.is_file():
        return False, "dr_aig_fail"

    rem_s = max(4.0, timeout - (time.monotonic() - t0))
    abc = resolve_tool("yosys-abc")
    ra = run_safe(
        [abc, "-c", f"read_aiger {dra}; dprove"],
        cwd=work_dir,
        timeout=min(12.0, rem_s * 0.7),
        mem_limit_mb=6144.0,
    )
    if any(k in ra.output for k in ("Networks are equivalent", "Property proved", "UNSATISFIABLE")):
        return True, "dualrail_abc_ni"
    rem_s2 = max(3.0, timeout - (time.monotonic() - t0))
    if rem_s2 >= 4.0:
        try:
            ric3 = resolve_tool("rIC3")
            rr = run_safe([ric3, "-e", "ic3", "--ic3-inn", str(dra)], cwd=work_dir, timeout=rem_s2, mem_limit_mb=6144.0)
            if rr.returncode == 20 or "\nUNSAT" in ("\n" + rr.output):
                return True, "dualrail_ric3_ni"
        except FileNotFoundError:
            pass
    return False, "dr_undecided"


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
            known_gc = _sat_guided_witness_discovery(
                gold_m,
                cand_m,
                known_gc,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
                budget_s=min(3.5, rem_sat_w * 0.25),
            )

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

        # Fast-Path Complete Bijection Discharge (for large >=64 FF designs with >=98% G==C coverage!):
        # Avoids spending 15s on thousands of scalar CaDiCaL queries before multi-output ABC CEC / Dual-Rail NI / k-ind!
        n_g_ffs = len(gold_m.ffs)
        rem_now = deadline - time.monotonic()
        if n_g_ffs >= 64 and len(matched_g) >= int(0.98 * n_g_ffs) and rem_now >= 10.0:
            base_clean, base_unreset = _fast_base_clean_filter(
                gold_m,
                cand_m,
                all_gc_eqs,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
            )
            if not base_unreset:
                # 100% base-clean complete bijection (e.g. 2,245-FF Keccak SHA-3): single ABC CEC proves Base+Step+PO!
                ok_abc, eng_abc = _emit_step_abc_cec_check(
                    gold_m,
                    cand_m,
                    all_gc_eqs,
                    reset_port=reset_port,
                    reset_active=reset_active,
                    output_masks=masks,
                    work_dir=tdir,
                    timeout=min(rem_now * 0.90, 85.0),
                )
                if ok_abc:
                    return BijectionOutcome(
                        status="equiv",
                        rule="SEQ_BIJECTION_IND",
                        engine=eng_abc,
                        elapsed_s=round(time.monotonic() - t0, 3),
                        n_gold_ffs=n_g_ffs,
                        n_cand_ffs=len(cand_m.ffs),
                        n_proved_eqs=len(all_gc_eqs),
                        detail=f"complete base + 1-step induction + outputs via ABC CEC ({len(all_gc_eqs)} eqs)",
                    )
            else:
                # Complete bijection WITH unreset data FFs (e.g. 21.5k-gate Vortex MD or 8-bit CPU Open8):
                # 1) Try ultra-fast (<2s) Kleene Dual-Rail X-Prop NI on `cand` -> if PASS, verify Lemma 1 ABC CEC!
                rem_ni = deadline - time.monotonic()
                if rem_ni >= 10.0:
                    ok_dr, eng_dr = _prove_dualrail_reset_noninterference(
                        gate_formal_v=gate_formal_v,
                        gate_top=gate_top,
                        gold_m=gold_m,
                        cand_m=cand_m,
                        full_rel=all_gc_eqs,
                        clock_port=clock_port,
                        reset_port=reset_port,
                        reset_active=reset_active,
                        output_masks=masks,
                        work_dir=tdir,
                        timeout=min(15.0, rem_ni * 0.35),
                    )
                    if ok_dr:
                        rem_l1 = deadline - time.monotonic()
                        if rem_l1 >= 8.0:
                            ok_l1, eng_l1 = _emit_step_abc_cec_check(
                                gold_m,
                                cand_m,
                                all_gc_eqs,
                                reset_port=reset_port,
                                reset_active=reset_active,
                                output_masks=masks,
                                work_dir=tdir,
                                timeout=min(rem_l1 * 0.92, 85.0),
                                base_eqs=base_clean,
                            )
                            if ok_l1:
                                return BijectionOutcome(
                                    status="equiv",
                                    rule="SEQ_NONINTERF_STEP",
                                    engine=f"{eng_l1}+{eng_dr}",
                                    elapsed_s=round(time.monotonic() - t0, 3),
                                    n_gold_ffs=n_g_ffs,
                                    n_cand_ffs=len(cand_m.ffs),
                                    n_proved_eqs=len(all_gc_eqs),
                                    detail=f"dual-rail reset NI + 1-step ABC CEC ({len(base_clean)} ctrl + {len(base_unreset)} unreset FFs)",
                                )

            # 2) If ABC CEC didn't close (e.g. word-level multiplier + unreset product reg -> k=2 induction),
            # try sound Word-Level Auxiliary k-Induction (`sby smtbmc bitwuzla`, depth=4)!
            rem_k = deadline - time.monotonic()
            if len(base_clean) >= int(0.75 * n_g_ffs) and rem_k >= 10.0:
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
                    timeout=min(rem_k * 0.80, 30.0),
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
                        n_proved_eqs=len(base_clean),
                        detail=f"word-level k-induction with {len(base_clean)}/{n_g_ffs} base-clean state assertions",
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
                    work_dir=tdir,
                    timeout=min(14.0, rem * 0.35),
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

        # Case 3: Partial 100% CLOSED inductive invariant `closed_eqs` -> strengthen residual sequential miter!
        strengthened_v: str | None = None
        if closed_eqs:
            strengthened_v = _build_invariant_strengthened_miter(
                gold_m,
                cand_m,
                closed_eqs,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
                output_masks=masks,
            )

        matched_c_set = {eq[3] for eq in all_gc_eqs if eq[0] == "G" and eq[2] == "C"}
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
        unm_note = ""
        if unm_g or unm_c:
            unm_note = f"; unmatched_gold={unm_g}, unmatched_cand={unm_c}"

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
