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
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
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
    certified_cand_ni_ffs: list[str] | None = None


def _gate_inps(ctype: str, conns: dict[str, list[Any]]) -> list[int | str]:
    if ctype in ("$_BUF_", "$_NOT_"):
        return [conns["A"][0]]
    if ctype in ("$_MUX_", "$_NMUX_"):
        return [conns["A"][0], conns["B"][0], conns["S"][0]]
    return [conns["A"][0], conns["B"][0]]


def _load_step_model_pair(
    jpath: Path,
    pre_src: Path,
    *,
    top: str,
) -> _StepModel | None:
    """Parse a flat Yosys AIG/MUX JSON pair into `_StepModel`, recovering 1-hop public FF names."""
    cell_to_pub: dict[str, list[str]] = {}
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
            return None

    if len(edges_seen) > 1:
        return None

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
    mode_tag = "mux" if preserve_mux else "aig"
    cache_env = os.environ.get("NETX_STEP_CACHE_DIR")
    cache_pre: Path | None = None
    cache_j: Path | None = None
    if cache_env and formal_verilog.is_file():
        try:
            cdir = Path(cache_env)
            cdir.mkdir(parents=True, exist_ok=True)
            h = hashlib.sha256(formal_verilog.read_bytes()).hexdigest()[:16]
            cache_pre = cdir / f"pre_{h}_{top}_{mode_tag}.json"
            cache_j = cdir / f"step_{h}_{top}_{mode_tag}.json"
            if cache_j.is_file() and (preserve_mux or cache_pre.is_file()):
                cached_m = _load_step_model_pair(cache_j, cache_j if preserve_mux else cache_pre, top=top)
                if cached_m is not None:
                    return cached_m
        except OSError:
            cache_pre = None
            cache_j = None

    p_pre = work_dir / f"pre_{top}_{mode_tag}.json"
    jpath = work_dir / f"step_{top}_{mode_tag}.json"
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
    if cache_j is not None:
        try:
            shutil.copy2(jpath, cache_j)
            if not preserve_mux and cache_pre is not None and p_pre.is_file():
                shutil.copy2(p_pre, cache_pre)
            # Keep cache compact (<= 8 JSON files / 4 models max) per storage hygiene
            cdir = cache_j.parent
            files_c = sorted(cdir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            for stale in files_c[8:]:
                stale.unlink(missing_ok=True)
        except OSError:
            pass
    return _load_step_model_pair(jpath, jpath if preserve_mux else p_pre, top=top)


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

        user_eqs: list[_Eq] = []
        if include_const:
            user_eqs = _parse_user_state_map(state_map, gold_m, cand_m)
            for eq in user_eqs:
                _add(eq)

        c_zero_list: list[tuple[int, int]] = []
        for ci in range(n_c):
            ck, cpol = _canon(cs[ci])
            if ck == all_zero:
                c_zero_list.append((ci, cpol))
            else:
                cand_buckets[ck].append((ci, cpol))

        gold_buckets: dict[tuple[int, ...], list[tuple[int, int]]] = defaultdict(list)
        g_zero_list: list[tuple[int, int]] = []
        for gi in range(n_g):
            gk, gpol = _canon(gs[gi])
            if gk == all_zero:
                g_zero_list.append((gi, gpol))
            else:
                gold_buckets[gk].append((gi, gpol))

        # Before treating dormant `all_zero` FFs as constants `K`, respect any user `state_map`
        # pairings and pair remaining gold/cand dormant FFs sharing an exact non-auto public name
        # (critical for `--against-best` & incremental proofs where rare-trigger registers like
        # debug/exception FFs stay 0 during random sim, including when renamed via `state_map`!).
        if include_const and (g_zero_list or c_zero_list):
            g_zero_set = {gi for gi, _ in g_zero_list}
            c_zero_set = {ci for ci, _ in c_zero_list}
            paired_gz: set[int] = set()
            paired_cz: set[int] = set()
            for eq in user_eqs:
                if eq[0] == "G" and eq[2] == "C" and eq[1] in g_zero_set and eq[3] in c_zero_set:
                    paired_gz.add(eq[1])
                    paired_cz.add(eq[3])
                elif eq[0] == "G" and eq[2] == "K" and eq[1] in g_zero_set:
                    paired_gz.add(eq[1])
                elif eq[0] == "C" and eq[2] == "K" and eq[1] in c_zero_set:
                    paired_cz.add(eq[1])
            cz_by_name: dict[str, tuple[int, int]] = {}
            for ci, cpol in c_zero_list:
                if ci in paired_cz:
                    continue
                for nm in cand_m.ffs[ci].names:
                    if not nm.startswith("$") and nm not in cz_by_name:
                        cz_by_name[nm] = (ci, cpol)
            for gi, gpol in g_zero_list:
                if gi in paired_gz:
                    continue
                for nm in gold_m.ffs[gi].names:
                    if nm.startswith("$"):
                        continue
                    hit_z = cz_by_name.get(nm)
                    if hit_z is not None and hit_z[0] not in paired_cz:
                        paired_gz.add(gi)
                        paired_cz.add(hit_z[0])
                        _add(("G", gi, "C", hit_z[0], gpol ^ hit_z[1]))
                        break
            for gi, gpol in g_zero_list:
                if gi not in paired_gz:
                    _add(("G", gi, "K", gpol, 0))
            for ci, cpol in c_zero_list:
                if ci not in paired_cz:
                    _add(("C", ci, "K", cpol, 0))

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


def _extract_abc_cec_refuted_labels(abc_out: str, out_labels: list[str], *, limit: int = 8) -> str:
    """Parse failing `poNNNN` indices from `abc cec -v` output and map them to register/PO labels."""
    idxs: list[int] = []
    seen: set[int] = set()
    m_line = re.search(r"Verification failed for at least \d+ outputs:\s*(.+)", abc_out)
    if m_line:
        for tok in re.findall(r"\bpo(\d+)\b", m_line.group(1)):
            idx = int(tok)
            if idx not in seen:
                seen.add(idx)
                idxs.append(idx)
    for tok in re.findall(r"Output\s+po(\d+)\s*:", abc_out):
        idx = int(tok)
        if idx not in seen:
            seen.add(idx)
            idxs.append(idx)
    labels: list[str] = []
    seen_lbl: set[str] = set()
    for idx in idxs:
        lbl = out_labels[idx] if 0 <= idx < len(out_labels) else f"po{idx}"
        if lbl not in seen_lbl:
            seen_lbl.add(lbl)
            labels.append(lbl)
            if len(labels) >= limit:
                break
    return f"refuted[{', '.join(labels)}]" if labels else "refuted"


def _label_step_eq(eq: _Eq, gold_m: _StepModel, cand_m: _StepModel) -> str:
    sa, ia, sb_, ib, _ = eq
    if sa == "G" and sb_ == "C":
        cn = cand_m.ffs[ib].names[0] if cand_m.ffs[ib].names else f"c_ff{ib}"
        gn = gold_m.ffs[ia].names[0] if gold_m.ffs[ia].names else f"g_ff{ia}"
        return f"{cn}({gn})" if cn != gn else cn
    if sa == "G":
        return gold_m.ffs[ia].names[0] if gold_m.ffs[ia].names else f"g_ff{ia}"
    return cand_m.ffs[ia].names[0] if cand_m.ffs[ia].names else f"c_ff{ia}"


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
        out_labels: list[str] = []
        for eq_i in check_eqs:
            sa, ia, sb_, ib, pol = eq_i
            out_labels.append(_label_step_eq(eq_i, gold_m, cand_m))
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
                    out_labels.append(f"{pn}[{b_idx}]" if p["width"] > 1 else pn)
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
            [abc, "-c", f"cec -v {ag} {ac}"],
            cwd=work_dir,
            timeout=max(5.0, t_sec),
            mem_limit_mb=6144.0,
        )
        out = r2.output
        if "Networks are equivalent" in out:
            return True, "abc_cec_bijection"
        if "Networks are NOT EQUIVALENT" in out:
            return False, _extract_abc_cec_refuted_labels(out, out_labels)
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


def _try_step_mul_cut_arisca_cec(
    *,
    gold_m: _StepModel,
    cand_m: _StepModel,
    gate_formal_v: Path,
    gate_top: str,
    eqs: list[_Eq],
    reset_port: str,
    reset_active: int,
    output_masks: dict[str, str],
    work_dir: Path,
    timeout: float = 55.0,
    base_eqs: list[_Eq] | None = None,
) -> tuple[bool, str]:
    """Sound 1-step LCF multiplier/MAC cut-substitution proof (`arisca` + self-differential `abc cec`).

    When direct 1-step `abc cec` times out on wide cross-architecture multipliers/MACs
    (e.g. perturbed Wallace/CSA netlist vs `*` in candidate RTL):
      0. Base reset check on UNCUT models (`_emit_step_abc_cec_check(..., base_only=True)`).
      1. Extract word-level `$mul` (and exclusive exact `$mul -> $add` MAC) cells from `gate_formal_v`.
      2. Locate matching `(A, B [, C], Z)` bits in `gold_m` via 2048-lane random + per-bit cone-localized
         CaDiCaL SAT witnesses, then formally filter `stop_bits` via exact incremental SAT under `Q_gold == Q_cand`.
      3. Prove `Z_gold == A * B [+ C] (mod 2^W_Z)` using the Unsigned-Core (`arisca`) + Hypercube
         1-Bit-Flip Self-Differential (`abc cec`) theorem (handling both unconstrained and
         implication-constrained `A[W-1] => A[W-2]` signed multipliers).
      4. Cross-check all used input cuts via `abc cec` (Part 1b), substitute BOTH `Z_gold` (including
         1-hop pure-cone XOR top bits via `v := u ^ cut_lit ^ inv`) and `Z_cand` with a shared fresh
         universally-quantified cut vector `mul_cut`, and prove the multiplier-free 1-step miter via `abc cec`!
    """
    t0 = time.monotonic()
    deadline = t0 + max(10.0, float(timeout))
    # Ultra-fast pre-filter: skip immediately with 0 Yosys overhead if candidate has no multiplication.
    try:
        gf_text = gate_formal_v.read_text(encoding="utf-8", errors="ignore")
        if "*" not in gf_text and "$mul" not in gf_text:
            return False, "no_mul_syntax"
    except OSError:
        return False, "read_fail"

    try:
        yosys = resolve_tool("yosys")
        abc = resolve_tool("yosys-abc")
        aigtoaig = resolve_tool("aigtoaig")
        arisca = resolve_tool("arisca")
    except FileNotFoundError:
        return False, "arisca_unavailable"

    try:
        from pysat.solvers import Cadical195  # type: ignore[import-not-found]
    except Exception:
        return False, "pysat_unavailable"

    cut_dir = work_dir / "mul_cut_arisca"
    cut_dir.mkdir(parents=True, exist_ok=True)

    # 0. Sound UNCUT base reset check first (collapses in ~0.3s via rst=reset_active!)
    base_check_eqs = eqs if base_eqs is None else base_eqs
    if base_check_eqs:
        ok_b, msg_b = _emit_step_abc_cec_check(
            gold_m,
            cand_m,
            eqs,
            reset_port=reset_port,
            reset_active=reset_active,
            output_masks=output_masks,
            work_dir=cut_dir,
            timeout=min(12.0, max(5.0, (deadline - time.monotonic()) * 0.20)),
            base_eqs=base_check_eqs,
            base_only=True,
        )
        if not ok_b:
            return False, f"mulcut_{msg_b}"

    # 1. Inspect `gate_formal_v` pre-techmap to discover word-level `$mul` and exclusive exact `$mul -> $add` MACs
    wl_j = cut_dir / "cand_wl.json"
    r_wl = run_safe(
        [
            yosys, "-q", "-p",
            f"read_verilog -formal -sv {gate_formal_v}; "
            f"prep -top {gate_top} -flatten; delete t:$scopeinfo; memory_map; async2sync; "
            f"opt_dff -keepdc; dffunmap; opt_clean; write_json {wl_j}",
        ],
        cwd=cut_dir,
        timeout=min(20.0, max(5.0, (deadline - time.monotonic()) * 0.30)),
        mem_limit_mb=4096.0,
    )
    if r_wl.returncode != 0 or not wl_j.is_file():
        return False, "wl_extract_fail"

    wdata = json.loads(wl_j.read_text(encoding="utf-8"))
    wmod = wdata["modules"].get(gate_top)
    if not wmod:
        return False, "wl_no_top"
    cells = wmod.get("cells", {})
    bit_consumers: dict[int, set[str]] = defaultdict(set)
    po_bit_set: set[int] = set()
    for pinfo in wmod.get("ports", {}).values():
        if pinfo.get("direction") == "output":
            for b in pinfo.get("bits", []):
                if isinstance(b, int):
                    po_bit_set.add(b)
    for cn, c in cells.items():
        for pk, pbits in c.get("connections", {}).items():
            if pk != "Y":
                for b in pbits:
                    if isinstance(b, int):
                        bit_consumers[b].add(cn)

    mul_specs: list[dict[str, Any]] = []
    for cn, c in sorted(cells.items()):
        if c.get("type") != "$mul":
            continue
        con = c["connections"]
        par = c.get("parameters", {})
        a_bits = list(con["A"])
        b_bits = list(con["B"])
        y_bits = list(con["Y"])
        if len(a_bits) < 6 or len(b_bits) < 6 or len(y_bits) < 12:
            continue
        a_sig = int(par.get("A_SIGNED", "0"), 2) != 0
        b_sig = int(par.get("B_SIGNED", "0"), 2) != 0
        y_int_bits = [yb for yb in y_bits if isinstance(yb, int)]
        all_y_users: set[str] = set()
        for yb in y_int_bits:
            all_y_users |= bit_consumers.get(yb, set())
        mac_found = None
        if len(all_y_users) == 1 and not any(yb in po_bit_set for yb in y_int_bits):
            acn = next(iter(all_y_users))
            ac = cells[acn]
            if ac.get("type") == "$add":
                acon = ac["connections"]
                apar = ac.get("parameters", {})
                z_bits = list(acon["Y"])
                wz = len(z_bits)
                for side_y, side_c in (("A", "B"), ("B", "A")):
                    ya_bits = list(acon[side_y])
                    c_sig = int(apar.get(f"{side_c}_SIGNED", "0"), 2) != 0
                    if len(ya_bits) >= len(y_bits) and ya_bits[: len(y_bits)] == y_bits:
                        ext = ya_bits[len(y_bits) :]
                        ok_ext = (len(y_bits) >= wz) or (
                            len(y_bits) >= len(a_bits) + len(b_bits)
                            and (
                                (not a_sig and not b_sig and all(eb == "0" for eb in ext))
                                or (a_sig and b_sig and all(eb == y_bits[-1] for eb in ext))
                            )
                        )
                        if ok_ext and (len(ya_bits) >= wz or len(y_bits) >= len(a_bits) + len(b_bits)):
                            raw_c = list(acon[side_c])
                            if len(raw_c) >= wz:
                                c_ext = raw_c[:wz]
                            else:
                                pad = raw_c[-1] if (c_sig and raw_c) else "0"
                                c_ext = raw_c + [pad] * (wz - len(raw_c))
                            mac_found = (acn, c_ext, z_bits)
                            break
        if mac_found is not None:
            acn, c_bits, z_bits = mac_found
            mul_specs.append({
                "kind": "mac", "del_cells": [cn, acn],
                "a": a_bits, "b": b_bits, "c": c_bits, "z": z_bits,
                "a_signed": a_sig, "b_signed": b_sig,
            })
        else:
            mul_specs.append({
                "kind": "mul", "del_cells": [cn],
                "a": a_bits, "b": b_bits, "c": None, "z": y_bits,
                "a_signed": a_sig, "b_signed": b_sig,
            })

    if not mul_specs or len(mul_specs) > 8:
        return False, "no_mul_cells"

    # 2. Lower probe model exposing `(a, b, [c], z)` for simulation matching
    wmod_probe = json.loads(wl_j.read_text(encoding="utf-8"))
    pm = wmod_probe["modules"][gate_top]
    for mi, ms in enumerate(mul_specs):
        for role in ("a", "b", "c", "z"):
            if ms[role] is not None:
                pm["ports"][f"__nx_mc_{mi}_{role}"] = {"direction": "output", "bits": ms[role]}
    probe_j = cut_dir / "cand_probe_wl.json"
    probe_pre_j = cut_dir / "cand_probe_pre.json"
    probe_aig_j = cut_dir / "cand_probe_aig.json"
    probe_j.write_text(json.dumps(wmod_probe), encoding="utf-8")
    r_pa = run_safe(
        [yosys, "-q", "-p", f"read_json {probe_j}; techmap; opt_clean; write_json {probe_pre_j}; aigmap; opt_clean; write_json {probe_aig_j}"],
        cwd=cut_dir,
        timeout=min(20.0, max(5.0, (deadline - time.monotonic()) * 0.30)),
        mem_limit_mb=4096.0,
    )
    if r_pa.returncode != 0 or not probe_aig_j.is_file():
        return False, "probe_aig_fail"
    cm_probe = _load_step_model_pair(probe_aig_j, probe_pre_j, top=gate_top)
    if cm_probe is None:
        return False, "probe_parse_fail"

    def _remap_eqs(src_m: _StepModel, dst_m: _StepModel, src_eqs: list[_Eq]) -> list[_Eq]:
        s2d: dict[int, int] = {}
        for ff in src_m.ffs:
            for nm in ff.names:
                if nm in dst_m.name_to_ff:
                    s2d[ff.idx] = dst_m.name_to_ff[nm]
                    break
        out_eqs: list[_Eq] = []
        for sa, ia, sb_, ib, pol in src_eqs:
            if sa == "G" and sb_ == "C" and ib in s2d:
                out_eqs.append(("G", ia, "C", s2d[ib], pol))
            elif sa == "G" and sb_ in ("G", "K"):
                out_eqs.append((sa, ia, sb_, ib, pol))
            elif sa == "C" and sb_ == "C" and ia in s2d and ib in s2d:
                out_eqs.append(("C", s2d[ia], "C", s2d[ib], pol))
            elif sa == "C" and sb_ == "K" and ia in s2d:
                out_eqs.append(("C", s2d[ia], "K", ib, pol))
        return out_eqs

    eqs_pa = _remap_eqs(cand_m, cm_probe, eqs)
    if len(eqs_pa) < len(eqs):
        return False, "probe_ff_remap_incomplete"

    # Helper: union-find over FF equations (G-C, G-G, C-C, G-K, C-K)
    def _build_uf(eq_list: list[_Eq]):
        uf_p: dict[tuple[str, int], tuple[str, int]] = {}
        uf_pol: dict[tuple[str, int], int] = {}
        uf_k: dict[tuple[str, int], int] = {}

        def _uff(x: tuple[str, int]) -> tuple[tuple[str, int], int]:
            if x not in uf_p:
                uf_p[x] = x
                uf_pol[x] = 0
                return x, 0
            if uf_p[x] == x:
                return x, 0
            r, rp = _uff(uf_p[x])
            p = uf_pol[x] ^ rp
            uf_p[x] = r
            uf_pol[x] = p
            return r, p

        for sa, ia, sb_, ib, pol in eq_list:
            if sb_ == "K":
                r, rp = _uff((sa, ia))
                uf_k[r] = (ib ^ pol) ^ rp
            else:
                ra, pa = _uff((sa, ia))
                rb, pb = _uff((sb_, ib))
                if ra != rb:
                    uf_p[rb] = ra
                    uf_pol[rb] = pa ^ pb ^ pol
                    if rb in uf_k and ra not in uf_k:
                        uf_k[ra] = uf_k[rb] ^ uf_pol[rb]
        return _uff, uf_k

    # 3. 2048-lane random simulation + per-bit cone-localized SAT witnesses for rare mul-input bits
    g_nxt, g_pi, g_ffq, _, g_any, g_ops = _compile_dense_sim(gold_m)
    c_nxt, c_pi, c_ffq, _, c_any, c_ops = _compile_dense_sim(cm_probe)

    def _bit_slots(m_obj: _StepModel, pi_s, ffq_s, any_s, ops) -> dict[int, int]:
        b2s: dict[int, int] = {}
        for k, b in m_obj.pi_bits.items():
            b2s[b] = pi_s[k]
        for i, ff in enumerate(m_obj.ffs):
            b2s[ff.q_bit] = ffq_s[i]
        for i, ab in enumerate(m_obj.any_bits):
            b2s[ab] = any_s[i]
        for idx_g, (y, _, _) in enumerate(m_obj.gates):
            b2s[y] = ops[idx_g][0]
        return b2s

    g_b2s = _bit_slots(gold_m, g_pi, g_ffq, g_any, g_ops)
    c_b2s = _bit_slots(cm_probe, c_pi, c_ffq, c_any, c_ops)
    g_s2b = {s: b for b, s in g_b2s.items()}

    rng = random.Random(20261216)
    ins = [p for p in gold_m.ports if p["direction"] == "input" and not p["name"].startswith("__nx_")]
    w_lane = 1024
    mask_w = (1 << w_lane) - 1
    g_sigs: list[list[int]] = [[] for _ in range(g_nxt)]
    c_sigs: list[list[int]] = [[] for _ in range(c_nxt)]
    sig_masks: list[int] = []
    _uff_pa, _ufk_pa = _build_uf(eqs_pa)

    def _run_sim_chunk(gv: list[int], cv: list[int], mask: int) -> None:
        _eval_gates_u64_dense(g_ops, gv, mask=mask)
        _eval_gates_u64_dense(c_ops, cv, mask=mask)
        for s in range(g_nxt):
            g_sigs[s].append(gv[s])
        for s in range(c_nxt):
            c_sigs[s].append(cv[s])
        sig_masks.append(mask)

    for _ in range(2):
        gv = [0] * g_nxt
        gv[1] = mask_w
        cv = [0] * c_nxt
        cv[1] = mask_w
        root_val: dict[tuple[str, int], int] = {}
        for gi in range(len(gold_m.ffs)):
            r, p = _uff_pa(("G", gi))
            if r in _ufk_pa:
                gv[g_ffq[gi]] = mask_w if (_ufk_pa[r] ^ p) else 0
            else:
                w = root_val.setdefault(r, rng.getrandbits(w_lane))
                gv[g_ffq[gi]] = (w ^ mask_w) if p else w
        for ci in range(len(cm_probe.ffs)):
            r, p = _uff_pa(("C", ci))
            if r in _ufk_pa:
                cv[c_ffq[ci]] = mask_w if (_ufk_pa[r] ^ p) else 0
            else:
                w = root_val.setdefault(r, rng.getrandbits(w_lane))
                cv[c_ffq[ci]] = (w ^ mask_w) if p else w
        for p_info in ins:
            pn = p_info["name"]
            for bi in range(p_info["width"]):
                w = rng.getrandbits(w_lane)
                if (pn, bi) in g_pi:
                    gv[g_pi[(pn, bi)]] = w
                if (pn, bi) in c_pi:
                    cv[c_pi[(pn, bi)]] = w
        _run_sim_chunk(gv, cv, mask_w)

    # Helper: encode gate cone into a CaDiCaL solver
    def _encode_gates_cnf(solver: Any, cone: list[tuple[int, str, list[int | str]]], vmap_side: dict[int, int], nxt_box: list[int]):
        def _lv(x: int | str) -> int:
            if isinstance(x, str):
                return 1 if x == "1" else -1
            v = vmap_side.get(x)
            if v is None:
                v = nxt_box[0]
                nxt_box[0] += 1
                vmap_side[x] = v
            return v

        for y, ct, inps in cone:
            vy = _lv(y)
            va = _lv(inps[0])
            if ct == "$_BUF_":
                solver.add_clause([-vy, va])
                solver.add_clause([vy, -va])
            elif ct == "$_NOT_":
                solver.add_clause([-vy, -va])
                solver.add_clause([vy, va])
            elif ct in ("$_AND_", "$_NAND_"):
                vb = _lv(inps[1])
                t = vy if ct == "$_AND_" else -vy
                solver.add_clause([-t, va])
                solver.add_clause([-t, vb])
                solver.add_clause([t, -va, -vb])
            elif ct in ("$_OR_", "$_NOR_"):
                vb = _lv(inps[1])
                t = vy if ct == "$_OR_" else -vy
                solver.add_clause([t, -va])
                solver.add_clause([t, -vb])
                solver.add_clause([-t, va, vb])
            elif ct in ("$_ANDNOT_", "$_ORNOT_"):
                vb = -_lv(inps[1])
                if ct == "$_ANDNOT_":
                    solver.add_clause([-vy, va])
                    solver.add_clause([-vy, vb])
                    solver.add_clause([vy, -va, -vb])
                else:
                    solver.add_clause([vy, -va])
                    solver.add_clause([vy, -vb])
                    solver.add_clause([-vy, va, vb])
            elif ct in ("$_XOR_", "$_XNOR_"):
                vb = _lv(inps[1])
                t = vy if ct == "$_XOR_" else -vy
                solver.add_clause([-t, va, vb])
                solver.add_clause([-t, -va, -vb])
                solver.add_clause([t, -va, vb])
                solver.add_clause([t, va, -vb])
            elif ct in ("$_MUX_", "$_NMUX_"):
                vb = _lv(inps[1])
                vs = _lv(inps[2])
                t = vy if ct == "$_MUX_" else -vy
                solver.add_clause([-vs, -t, vb])
                solver.add_clause([-vs, t, -vb])
                solver.add_clause([vs, -t, va])
                solver.add_clause([vs, t, -va])
        return _lv

    c_drv_p = {y: (ct, inps) for y, ct, inps in cm_probe.gates}
    rare_c_bits: list[tuple[int, int]] = []
    seen_rare: set[int] = set()
    for mi, ms in enumerate(mul_specs):
        for role in ("a", "b", "c"):
            if ms[role] is None:
                continue
            for bi in range(len(ms[role])):
                cb = cm_probe.po_bits[(f"__nx_mc_{mi}_{role}", bi)]
                if not isinstance(cb, int) or cb in seen_rare:
                    continue
                cs = c_b2s[cb]
                all0 = all(v == 0 for v in c_sigs[cs])
                all1 = all(v == m for v, m in zip(c_sigs[cs], sig_masks))
                if all0 or all1:
                    seen_rare.add(cb)
                    rare_c_bits.append((cb, 1 if all0 else 0))

    if rare_c_bits and time.monotonic() < deadline - 8.0:
        per_bit_leaves: dict[int, set[int]] = {}
        cone_gates: list[tuple[int, str, list[int | str]]] = []
        vis_r: set[int] = set()
        for cb, _ in rare_c_bits:
            leaves_cb: set[int] = set()
            vis_cb: set[int] = set()
            stk = [cb]
            while stk:
                nb = stk.pop()
                if nb in vis_cb:
                    continue
                vis_cb.add(nb)
                if nb not in c_drv_p:
                    leaves_cb.add(nb)
                    continue
                for x in c_drv_p[nb][1]:
                    if isinstance(x, int) and x not in vis_cb:
                        stk.append(x)
            per_bit_leaves[cb] = leaves_cb
            # Iterative post-order DFS for `cone_gates`
            if cb not in vis_r and cb in c_drv_p:
                st2: list[tuple[int, bool]] = [(cb, False)]
                while st2:
                    nb, post = st2.pop()
                    if post:
                        ct, inps = c_drv_p[nb]
                        cone_gates.append((nb, ct, inps))
                        continue
                    if nb in vis_r or nb not in c_drv_p:
                        continue
                    vis_r.add(nb)
                    st2.append((nb, True))
                    for x in c_drv_p[nb][1]:
                        if isinstance(x, int) and x in c_drv_p and x not in vis_r:
                            st2.append((x, False))

        s_rw = Cadical195()
        s_rw.add_clause([1])
        vmap_r: dict[int, int] = {}
        nxt_rb = [2]
        # Honor C-C and C-K eqs in witness search
        root_rv: dict[tuple[str, int], int] = {}
        for ci in range(len(cm_probe.ffs)):
            r, p = _uff_pa(("C", ci))
            if r in _ufk_pa:
                vmap_r[cm_probe.ffs[ci].q_bit] = 1 if (_ufk_pa[r] ^ p) else -1
            elif r in root_rv:
                vmap_r[cm_probe.ffs[ci].q_bit] = -root_rv[r] if p else root_rv[r]
            else:
                v = nxt_rb[0]
                nxt_rb[0] += 1
                root_rv[r] = v
                vmap_r[cm_probe.ffs[ci].q_bit] = -v if p else v
        _rlv = _encode_gates_cnf(s_rw, cone_gates, vmap_r, nxt_rb)

        uniq_rare: list[tuple[int, int]] = []
        for cb, want in rare_c_bits:
            svc = _rlv(cb)
            is_dup = False
            for ucb, _ in uniq_rare:
                svu = _rlv(ucb)
                if (not s_rw.solve(assumptions=[svc, -svu])) and (not s_rw.solve(assumptions=[-svc, svu])):
                    is_dup = True
                    break
            if not is_dup:
                uniq_rare.append((cb, want))

        witnesses: list[tuple[set[int], set[int]]] = []

        def _solve_div(base_a: list[int], rel_b: set[int], n_tr: int) -> None:
            rel_sv = [vmap_r[b] for b in rel_b if b in vmap_r and abs(vmap_r[b]) > 1]
            for _ in range(n_tr):
                if len(witnesses) >= 160:
                    return
                cur = list(base_a)
                if not s_rw.solve(assumptions=cur):
                    return
                if rel_sv:
                    for lv in rng.sample(rel_sv, min(12, len(rel_sv))):
                        lr = lv if rng.getrandbits(1) else -lv
                        if s_rw.solve(assumptions=cur + [lr]):
                            cur.append(lr)
                if s_rw.solve(assumptions=cur):
                    witnesses.append(({x for x in s_rw.get_model() if x > 0}, rel_b))

        for iu, (cb, want) in enumerate(uniq_rare):
            lu = _rlv(cb) if want else -_rlv(cb)
            ru = per_bit_leaves[cb]
            _solve_div([lu], ru, 4)
            for iv, (cb2, want2) in enumerate(uniq_rare):
                if iv != iu and abs(iv - iu) <= 2:
                    lv2 = _rlv(cb2) if want2 else -_rlv(cb2)
                    _solve_div([lu, -lv2], ru | per_bit_leaves[cb2], 1)
        s_rw.delete()

        if witnesses:
            sat_lanes = len(witnesses) * 8
            sat_mask = (1 << sat_lanes) - 1
            gv = [0] * g_nxt
            gv[1] = sat_mask
            cv = [0] * c_nxt
            cv[1] = sat_mask
            # Precompute equivalence-class members so witness assignments propagate to ALL C-C / G-C aliases
            # (never letting an unconstrained lower-index replica FF overwrite a witness-assigned FF!).
            root_to_c: dict[tuple[str, int], list[tuple[int, int]]] = defaultdict(list)
            root_to_g: dict[tuple[str, int], list[tuple[int, int]]] = defaultdict(list)
            for ci in range(len(cm_probe.ffs)):
                r, p = _uff_pa(("C", ci))
                root_to_c[r].append((ci, p))
            for gi in range(len(gold_m.ffs)):
                r, p = _uff_pa(("G", gi))
                root_to_g[r].append((gi, p))
            # Initialize random background CONSISTENTLY per equivalence class first!
            for r in set(root_to_c) | set(root_to_g):
                w = (sat_mask if _ufk_pa[r] else 0) if r in _ufk_pa else rng.getrandbits(sat_lanes)
                for ci, p in root_to_c.get(r, ()):
                    cv[c_ffq[ci]] = (w ^ sat_mask) if p else w
                for gi, p in root_to_g.get(r, ()):
                    gv[g_ffq[gi]] = (w ^ sat_mask) if p else w
            c_q2ci = {ff.q_bit: i for i, ff in enumerate(cm_probe.ffs)}
            c_p2pk = {b: pk for pk, b in cm_probe.pi_bits.items()}
            for wi, (m_set, rel_b) in enumerate(witnesses):
                bmask = 0xFF << (wi * 8)
                for rb in rel_b:
                    sv = vmap_r.get(rb)
                    if sv is None:
                        continue
                    v1 = (sv > 0 and sv in m_set) or (sv < 0 and (-sv) not in m_set)
                    if rb in c_q2ci:
                        ci0 = c_q2ci[rb]
                        r0, p0 = _uff_pa(("C", ci0))
                        if r0 in _ufk_pa:
                            continue
                        root_val_1 = v1 ^ bool(p0)
                        for ci, p in root_to_c.get(r0, ()):
                            if root_val_1 ^ bool(p):
                                cv[c_ffq[ci]] |= bmask
                            else:
                                cv[c_ffq[ci]] &= ~bmask
                        for gi, p in root_to_g.get(r0, ()):
                            if root_val_1 ^ bool(p):
                                gv[g_ffq[gi]] |= bmask
                            else:
                                gv[g_ffq[gi]] &= ~bmask
                    elif rb in c_p2pk:
                        pk = c_p2pk[rb]
                        if pk in c_pi:
                            if v1:
                                cv[c_pi[pk]] |= bmask
                            else:
                                cv[c_pi[pk]] &= ~bmask
                        if pk in g_pi:
                            if v1:
                                gv[g_pi[pk]] |= bmask
                            else:
                                gv[g_pi[pk]] &= ~bmask
            _run_sim_chunk(gv, cv, sat_mask)

    g_sig_map: dict[tuple[int, ...], list[tuple[int | str, bool]]] = defaultdict(list)
    g_sig_map[tuple(0 for _ in sig_masks)].append(("0", False))
    g_sig_map[tuple(sig_masks)].append(("1", False))
    for s in range(2, g_nxt):
        if s not in g_s2b:
            continue
        b = g_s2b[s]
        t = tuple(g_sigs[s])
        g_sig_map[t].append((b, False))
        ti = tuple(x ^ m for x, m in zip(t, sig_masks))
        g_sig_map[ti].append((b, True))

    def _lookup_cand_all(pname: str, width: int) -> list[list[tuple[int | str, bool]]]:
        res: list[list[tuple[int | str, bool]]] = []
        for i in range(width):
            cb = cm_probe.po_bits[(pname, i)]
            if cb == "0":
                res.append([("0", False)])
            elif cb == "1":
                res.append([("1", False)])
            else:
                res.append(list(g_sig_map.get(tuple(c_sigs[c_b2s[cb]]), [])))
        return res

    g_drv = {y: (ct, inps) for y, ct, inps in gold_m.gates}
    g_topo_pos = {y: idx for idx, (y, _, _) in enumerate(gold_m.gates)}

    # Helper: run arisca on a pure-unsigned (or direct) AIG with optional `abc dc2 + cec` normalization
    def _prove_arisca_aig(caig: Path, spec_str: str, tag: str, bud: float) -> bool:
        caag = cut_dir / f"{tag}.aag"
        r_conv = run_safe([aigtoaig, str(caig), str(caag)], cwd=cut_dir, timeout=10.0)
        if r_conv.returncode != 0 or not caag.is_file():
            return False
        t_start = time.monotonic()
        # Stage 1: raw heuristic low (finishes clean/perturbed unsigned MACs in ~0.15-0.5s!)
        r1 = run_safe(
            [arisca, str(caag), "-m", "heuristic", "--cone-expansion", "low", "--spec", spec_str],
            cwd=cut_dir,
            timeout=min(4.0, max(1.5, bud * 0.35)),
            mem_limit_mb=4096.0,
        )
        if r1.returncode == 0 and "Verification success" in r1.output:
            return True
        if "Verification failed" in r1.output:
            return False
        rem_a = bud - (time.monotonic() - t_start)
        if rem_a < 2.0:
            return False
        # Stage 2: ABC dc2 + independent ABC cec soundness bridge -> arisca heuristic/dfs
        copt = cut_dir / f"{tag}_opt.aig"
        copt_aag = cut_dir / f"{tag}_opt.aag"
        run_safe([abc, "-c", f"read_aiger {caig}; strash; dc2; dc2; write_aiger {copt}"], cwd=cut_dir, timeout=min(8.0, rem_a * 0.4))
        if copt.is_file():
            rc_br = run_safe([abc, "-c", f"cec {caig} {copt}"], cwd=cut_dir, timeout=min(8.0, rem_a * 0.4))
            if "Networks are equivalent" in rc_br.output:
                run_safe([aigtoaig, str(copt), str(copt_aag)], cwd=cut_dir, timeout=8.0)
        for af, margs in (
            (copt_aag, ["-m", "heuristic", "--cone-expansion", "low"]),
            (copt_aag, ["-m", "dfs"]),
            (caag, ["-m", "dfs"]),
        ):
            rem_a = bud - (time.monotonic() - t_start)
            if rem_a < 1.5 or not af.is_file():
                continue
            r2 = run_safe([arisca, str(af), *margs, "--spec", spec_str], cwd=cut_dir, timeout=min(rem_a, 8.0), mem_limit_mb=4096.0)
            if r2.returncode == 0 and "Verification success" in r2.output:
                return True
            if "Verification failed" in r2.output:
                return False
        return False

    proved_cuts: list[tuple[int, dict[str, Any], list[tuple[tuple[int, bool], tuple[str, int]]], list[tuple[tuple[str, int], tuple[str, int], bool]], list[tuple[str, Any]]]] = []
    last_fail = "none"

    for mi, ms in enumerate(mul_specs):
        if time.monotonic() >= deadline - 6.0:
            last_fail = "deadline"
            break
        hits_all: dict[str, list[list[tuple[int | str, bool]]]] = {}
        for role in ("a", "b", "c", "z"):
            if ms[role] is None:
                continue
            hits_all[role] = _lookup_cand_all(f"__nx_mc_{mi}_{role}", len(ms[role]))
        a_all = hits_all["a"]
        b_all = hits_all["b"]
        c_all = hits_all.get("c")
        z_all = hits_all["z"]
        if not (all(a_all) and all(b_all) and (c_all is None or all(c_all))):
            last_fail = f"sim_in_miss(a={sum(bool(x) for x in a_all)}/{len(a_all)},b={sum(bool(x) for x in b_all)}/{len(b_all)},c={sum(bool(x) for x in (c_all or []))} )"
            continue

        # 4a. Exact incremental CaDiCaL SAT alias verification under `Q_gold == Q_cand`
        in_order_list: list[tuple[str, list[list[tuple[int | str, bool]]]]] = [("a", a_all), ("b", b_all)] + (
            [("c", c_all)] if c_all is not None else []
        )
        cand_in_aliases: list[tuple[int, str, int, bool]] = []
        seen_gb: set[int] = set()
        for rname, lst_all in in_order_list:
            for bi, aliases in enumerate(lst_all):
                if len(aliases) > 64:
                    continue
                for gb, ginv in aliases:
                    if isinstance(gb, int) and gb not in seen_gb:
                        seen_gb.add(gb)
                        cand_in_aliases.append((gb, rname, bi, ginv))

        g_cone: list[tuple[int, str, list[int | str]]] = []
        vis_g: set[int] = set()
        for gb, _, _, _ in cand_in_aliases:
            if gb not in vis_g and gb in g_drv:
                st = [(gb, False)]
                while st:
                    nb, post = st.pop()
                    if post:
                        ct, inps = g_drv[nb]
                        g_cone.append((nb, ct, inps))
                        continue
                    if nb in vis_g or nb not in g_drv:
                        continue
                    vis_g.add(nb)
                    st.append((nb, True))
                    for x in g_drv[nb][1]:
                        if isinstance(x, int) and x in g_drv and x not in vis_g:
                            st.append((x, False))

        c_cone: list[tuple[int, str, list[int | str]]] = []
        vis_c: set[int] = set()
        for rname, lst_all in in_order_list:
            for bi in range(len(lst_all)):
                cb = cm_probe.po_bits[(f"__nx_mc_{mi}_{rname}", bi)]
                if isinstance(cb, int) and cb not in vis_c and cb in c_drv_p:
                    st = [(cb, False)]
                    while st:
                        nb, post = st.pop()
                        if post:
                            ct, inps = c_drv_p[nb]
                            c_cone.append((nb, ct, inps))
                            continue
                        if nb in vis_c or nb not in c_drv_p:
                            continue
                        vis_c.add(nb)
                        st.append((nb, True))
                        for x in c_drv_p[nb][1]:
                            if isinstance(x, int) and x in c_drv_p and x not in vis_c:
                                st.append((x, False))

        s_flt = Cadical195()
        s_flt.add_clause([1])
        nxt_fb = [2]
        gv_map: dict[int, int] = {}
        cv_map: dict[int, int] = {}
        for k, gb_p in gold_m.pi_bits.items():
            v = nxt_fb[0]
            nxt_fb[0] += 1
            gv_map[gb_p] = v
            if k in cm_probe.pi_bits:
                cv_map[cm_probe.pi_bits[k]] = v
        uf_fv: dict[tuple[str, int], int] = {}
        for gi in range(len(gold_m.ffs)):
            r, p = _uff_pa(("G", gi))
            if r in _ufk_pa:
                gv_map[gold_m.ffs[gi].q_bit] = 1 if (_ufk_pa[r] ^ p) else -1
            else:
                v = uf_fv.get(r)
                if v is None:
                    v = nxt_fb[0]
                    nxt_fb[0] += 1
                    uf_fv[r] = v
                gv_map[gold_m.ffs[gi].q_bit] = -v if p else v
        for ci in range(len(cm_probe.ffs)):
            r, p = _uff_pa(("C", ci))
            if r in _ufk_pa:
                cv_map[cm_probe.ffs[ci].q_bit] = 1 if (_ufk_pa[r] ^ p) else -1
            else:
                v = uf_fv.get(r)
                if v is None:
                    v = nxt_fb[0]
                    nxt_fb[0] += 1
                    uf_fv[r] = v
                cv_map[cm_probe.ffs[ci].q_bit] = -v if p else v

        _glv = _encode_gates_cnf(s_flt, g_cone, gv_map, nxt_fb)
        _clv = _encode_gates_cnf(s_flt, c_cone, cv_map, nxt_fb)

        stop_bit_info: dict[int, tuple[str, int, bool]] = {}
        proved_rb: set[tuple[str, int]] = set()
        for gb, rname, bi, ginv in cand_in_aliases:
            cb = cm_probe.po_bits[(f"__nx_mc_{mi}_{rname}", bi)]
            gl = -_glv(gb) if ginv else _glv(gb)
            cl = _clv(cb)
            if (not s_flt.solve(assumptions=[gl, -cl])) and (not s_flt.solve(assumptions=[-gl, cl])):
                stop_bit_info[gb] = (rname, bi, ginv)
                proved_rb.add((rname, bi))

        # Check SAT sign-implications (`a[W-1] => a[W-2]` / `b[W-1] => b[W-2]`) on `cm_probe` under `Q_gold == Q_cand`!
        wa = len(ms["a"])
        wb = len(ms["b"])
        wz = len(ms["z"])
        imp_a = False
        imp_b = False
        if ms["a_signed"] and wa >= 2:
            la_hi = _clv(cm_probe.po_bits[(f"__nx_mc_{mi}_a", wa - 1)])
            la_lo = _clv(cm_probe.po_bits[(f"__nx_mc_{mi}_a", wa - 2)])
            imp_a = not s_flt.solve(assumptions=[la_hi, -la_lo])
        if ms["b_signed"] and wb >= 2:
            lb_hi = _clv(cm_probe.po_bits[(f"__nx_mc_{mi}_b", wb - 1)])
            lb_lo = _clv(cm_probe.po_bits[(f"__nx_mc_{mi}_b", wb - 2)])
            imp_b = not s_flt.solve(assumptions=[lb_hi, -lb_lo])
        s_flt.delete()

        # Require every non-constant input bit to have at least one proved gold alias
        ok_all_in = True
        for rname, lst_all in in_order_list:
            for bi in range(len(lst_all)):
                cb = cm_probe.po_bits[(f"__nx_mc_{mi}_{rname}", bi)]
                if isinstance(cb, int) and (rname, bi) not in proved_rb:
                    ok_all_in = False
                    break
            if not ok_all_in:
                break
        if not ok_all_in:
            last_fail = f"sat_in_miss(proved={len(proved_rb)},cand_al={len(cand_in_aliases)})"
            continue

        stop_bits = set(stop_bit_info)
        in_cone: set[int] = set(stop_bits)
        pure_cone_nodes: list[int] = []
        for y, _, inps in gold_m.gates:
            if y in stop_bits:
                continue
            if all((isinstance(x, str) or x in in_cone) for x in inps):
                in_cone.add(y)
                pure_cone_nodes.append(y)

        # Identify boundary nodes of `in_cone` (nodes in `pure_cone_nodes` with at least one fanout
        # leaving `in_cone` to an external gate, FF D, or PO) so cuts hit the ACTUAL wires consumed downstream!
        boundary_set: set[int] = set()
        for y, _, inps in gold_m.gates:
            if y not in in_cone:
                for x in inps:
                    if isinstance(x, int) and x in in_cone and x not in stop_bits:
                        boundary_set.add(x)
        for ff in gold_m.ffs:
            if isinstance(ff.d_bit, int) and ff.d_bit in in_cone and ff.d_bit not in stop_bits:
                boundary_set.add(ff.d_bit)
        for pb in gold_m.po_bits.values():
            if isinstance(pb, int) and pb in in_cone and pb not in stop_bits:
                boundary_set.add(pb)
        boundary_nodes = [y for y in pure_cone_nodes if y in boundary_set]

        # Resolve ALL `wz` output bits (preferring boundary `in_cone` aliases, then boundary 1-hop XORs!).
        # CRITICAL: include `stop_bits` (e.g. MSB `c[W-1]` in a MAC `z[W-1] = c[W-1] ^ carry`!) as allowed
        # `u_n` partners in `bnd_sig_map`, while ensuring the substituted wire `v_n` is ALWAYS a non-stop
        # boundary/cone gate strictly after `u_n` in topological order!
        bnd_sig_map: dict[tuple[int, ...], list[tuple[int, bool]]] = defaultdict(list)
        for y in list(boundary_nodes) + sorted(stop_bits):
            if y not in g_b2s:
                continue
            t = tuple(g_sigs[g_b2s[y]])
            bnd_sig_map[t].append((y, False))
            ti = tuple(x ^ m for x, m in zip(t, sig_masks))
            bnd_sig_map[ti].append((y, True))
        pure_sig_map: dict[tuple[int, ...], tuple[int, bool]] = {}
        for y in list(pure_cone_nodes) + sorted(stop_bits):
            if y not in g_b2s:
                continue
            t = tuple(g_sigs[g_b2s[y]])
            if t not in pure_sig_map:
                pure_sig_map[t] = (y, False)
            ti = tuple(x ^ m for x, m in zip(t, sig_masks))
            if ti not in pure_sig_map:
                pure_sig_map[ti] = (y, True)

        # Precompute 2-hop external consumer gates (outside `in_cone`) for each node in `boundary_nodes | stop_bits`
        # so 1-hop XOR resolution prioritizes the exact pair `(u_n, v_n)` feeding the SAME external XOR/XNOR logic!
        ext_users_1: dict[int, set[int]] = defaultdict(set)
        ext_gate_fanout: dict[int, set[int]] = defaultdict(set)
        for y, _, inps in gold_m.gates:
            if y not in in_cone:
                for x in inps:
                    if isinstance(x, int):
                        if x in in_cone:
                            ext_users_1[x].add(y)
                        else:
                            ext_gate_fanout[x].add(y)
        ext_users_2: dict[int, set[int]] = {}
        for x, u1 in ext_users_1.items():
            s2 = set(u1)
            for g1 in u1:
                s2 |= ext_gate_fanout.get(g1, set())
                for g2 in ext_gate_fanout.get(g1, set()):
                    s2 |= ext_gate_fanout.get(g2, set())
            ext_users_2[x] = s2

        in_cone_fanout: set[int] = set()
        for y, _, inps in gold_m.gates:
            if y in in_cone:
                for x in inps:
                    if isinstance(x, int):
                        in_cone_fanout.add(x)

        # For missing `z[i]`, detect TWO general 1-hop pure-cone patterns in `gold_m`:
        #   1) Disjoint-NOR `aigmap` XOR/XNOR pair: `g_and = (a & b)`, `g_nor = (~a & ~b)` (both in `boundary_nodes`,
        #      `g_and & g_nor == 0`, `~(g_and | g_nor) == z[i]` or `g_and | g_nor == z[i]`).
        #      Exact sound substitution (tautologies!): `g_and := a & ~eff`, `g_nor := ~a & ~eff` (where `eff = a ^ b`),
        #      collapsing `~g_and & ~g_nor` identically to `eff` regardless of whether `a` or `b` is a `stop_bit`!
        #   2) General non-disjoint 1-hop XOR pair `(u, v)` (`u ^ v ^ inv == z[i]`, all 4 truth-table cells non-empty,
        #      `v not in stop_bits`, `topo(v) > topo(u)`): exact sound substitution `v := u ^ cut ^ inv`!
        # Pre-index `$_AND_` gates in `boundary_nodes` by normalized `(lit_a, lit_b)` to spot `(a & b, ~a & ~b)` in O(1)!
        def _norm_not(b_in: int | str) -> tuple[int | str, bool]:
            if isinstance(b_in, int) and b_in in g_drv and g_drv[b_in][0] == "$_NOT_":
                return g_drv[b_in][1][0], True
            return b_in, False

        and_pair_map: dict[tuple[tuple[int | str, bool], tuple[int | str, bool]], int] = {}
        for y in pure_cone_nodes:
            ct_y, inps_y = g_drv[y]
            if ct_y == "$_AND_":
                l0 = _norm_not(inps_y[0])
                l1 = _norm_not(inps_y[1])
                key = (l0, l1) if str(l0) <= str(l1) else (l1, l0)
                and_pair_map[key] = y
        # Collect all `(g_and, g_nor, base_a_bit, inv_a)` pairs in `pure_cone_nodes`!
        aig_xor_pairs: list[tuple[int, int, int, bool]] = []
        seen_xp: set[tuple[int, int]] = set()
        for ((a0, ia0), (b0, ib0)), y_and in and_pair_map.items():
            comp_k = ((a0, not ia0), (b0, not ib0))
            comp_k = comp_k if str(comp_k[0]) <= str(comp_k[1]) else (comp_k[1], comp_k[0])
            y_nor = and_pair_map.get(comp_k)
            if y_nor is not None and y_nor != y_and:
                pair_k = (min(y_and, y_nor), max(y_and, y_nor))
                if pair_k not in seen_xp and isinstance(a0, int):
                    seen_xp.add(pair_k)
                    aig_xor_pairs.append((y_and, y_nor, a0, ia0))

        z_resolved: list[tuple[str, Any]] = []
        all_z_ok = True
        for i, aliases in enumerate(z_all):
            in_c = [(gb, ginv) for gb, ginv in aliases if isinstance(gb, str) or gb in in_cone]
            if in_c:
                bnd_c = [(gb, ginv) for gb, ginv in in_c if isinstance(gb, int) and gb in boundary_set]
                z_resolved.append(("bit", bnd_c[0] if bnd_c else in_c[0]))
                continue
            cb = cm_probe.po_bits[(f"__nx_mc_{mi}_z", i)]
            if isinstance(cb, str):
                z_resolved.append(("bit", (cb, False)))
                continue
            t_want = tuple(c_sigs[c_b2s[cb]])
            # Pattern 1: Exact `aigmap` XOR/XNOR pair `(g_and = a & b, g_nor = ~a & ~b)` in `boundary_nodes`!
            found_aig_xor = None
            for y_and, y_nor, a0, ia0 in aig_xor_pairs:
                ta = g_sigs[g_b2s[y_and]]
                tn = g_sigs[g_b2s[y_nor]]
                # `~(y_and | y_nor)` = `a ^ b` (positive XOR of the normalized literals `a` and `b`)
                t_xor = tuple((~(x | y)) & m for x, y, m in zip(ta, tn, sig_masks))
                if t_xor == t_want:
                    found_aig_xor = (y_and, y_nor, a0, ia0, False)
                    break
                t_xnor = tuple((x | y) & m for x, y, m in zip(ta, tn, sig_masks))
                if t_xnor == t_want:
                    found_aig_xor = (y_and, y_nor, a0, ia0, True)
                    break
            if found_aig_xor is not None:
                z_resolved.append(("aigxor", found_aig_xor))
                continue
            # Pattern 2: General non-disjoint 1-hop XOR pair `(u_n, v_n, inv_h)` (all 4 truth-table cells active!)
            found_pair = None
            best_score = (99, 99, 99)
            for y in boundary_nodes:
                ty = tuple(g_sigs[g_b2s[y]])
                t_need = tuple(a ^ b for a, b in zip(t_want, ty))
                for u_cand, inv_h in bnd_sig_map.get(t_need, ()):
                    if u_cand == y:
                        continue
                    # Reject disjoint pairs (like `a & b` and `~a & ~b`) — require all 4 (u, v) truth-table cells!
                    tu = g_sigs[g_b2s[u_cand]]
                    has11 = any((a & b) != 0 for a, b in zip(tu, ty))
                    has00 = any(((~a) & (~b) & m) != 0 for a, b, m in zip(tu, ty, sig_masks))
                    has10 = any((a & (~b) & m) != 0 for a, b, m in zip(tu, ty, sig_masks))
                    has01 = any(((~a) & b & m) != 0 for a, b, m in zip(tu, ty, sig_masks))
                    if not (has11 and has00 and has10 and has01):
                        continue
                    if u_cand in stop_bits:
                        u_n, v_n = u_cand, y
                    elif g_topo_pos.get(u_cand, -1) < g_topo_pos.get(y, -1):
                        u_n, v_n = u_cand, y
                    else:
                        u_n, v_n = y, u_cand
                    if v_n in stop_bits or g_topo_pos.get(v_n, -1) <= g_topo_pos.get(u_n, -1):
                        continue
                    shared_ext = bool(ext_users_2.get(u_n, set()) & ext_users_2.get(v_n, set()))
                    sc = (0 if shared_ext else 1, 1 if v_n in in_cone_fanout else 0, 0 if u_n in boundary_set else 1)
                    if sc < best_score:
                        best_score = sc
                        found_pair = (u_n, v_n, inv_h)
                        if sc == (0, 0, 0):
                            break
                if best_score == (0, 0, 0):
                    break
            if found_pair is None:
                for y in pure_cone_nodes:
                    ty = tuple(g_sigs[g_b2s[y]])
                    t_need = tuple(a ^ b for a, b in zip(t_want, ty))
                    hit = pure_sig_map.get(t_need)
                    if hit is not None and hit[0] != y:
                        tu = g_sigs[g_b2s[hit[0]]]
                        if not (
                            any((a & b) != 0 for a, b in zip(tu, ty))
                            and any(((~a) & (~b) & m) != 0 for a, b, m in zip(tu, ty, sig_masks))
                            and any((a & (~b) & m) != 0 for a, b, m in zip(tu, ty, sig_masks))
                            and any(((~a) & b & m) != 0 for a, b, m in zip(tu, ty, sig_masks))
                        ):
                            continue
                        u_n, v_n = hit[0], y
                        if u_n not in stop_bits and g_topo_pos.get(u_n, -1) > g_topo_pos.get(v_n, -1):
                            u_n, v_n = v_n, u_n
                        if v_n not in stop_bits and g_topo_pos.get(v_n, -1) > g_topo_pos.get(u_n, -1):
                            found_pair = (u_n, v_n, hit[1])
                            break
            if found_pair is not None:
                z_resolved.append(("xor", found_pair))
            else:
                all_z_ok = False
                break
        if not all_z_ok or len(z_resolved) != wz:
            last_fail = f"z_miss({len(z_resolved)}/{wz},in_cone={len(pure_cone_nodes)})"
            continue

        # Backward cone extraction from `z_resolved` stopping at `stop_bits`; require ZERO `extra_leaves`!
        vis_cut: set[int] = set()
        used_stop_bits: set[int] = set()
        extra_leaves: set[int] = set()
        sub_gates: list[tuple[int, str, list[int | str]]] = []
        roots_z: list[int] = []
        for kind, val in z_resolved:
            if kind == "bit" and isinstance(val[0], int):
                roots_z.append(val[0])
            elif kind == "xor":
                roots_z.extend([val[0], val[1]])
            elif kind == "aigxor":
                roots_z.extend([val[0], val[1]])
        for r_b in roots_z:
            if r_b in stop_bits:
                used_stop_bits.add(r_b)
                continue
            if r_b in vis_cut:
                continue
            st = [(r_b, False)]
            while st:
                nb, post = st.pop()
                if post:
                    ct, inps = g_drv[nb]
                    sub_gates.append((nb, ct, inps))
                    continue
                if nb in stop_bits:
                    used_stop_bits.add(nb)
                    continue
                if nb in vis_cut:
                    continue
                vis_cut.add(nb)
                if nb not in g_drv:
                    extra_leaves.add(nb)
                    continue
                st.append((nb, True))
                for x in g_drv[nb][1]:
                    if isinstance(x, int):
                        if x in stop_bits:
                            used_stop_bits.add(x)
                        elif x not in vis_cut:
                            st.append((x, False))
        if extra_leaves:
            last_fail = f"extra_leaves({len(extra_leaves)})"
            continue

        # Assign canonical 0-based PI indices for `(a, b [, c])` (tracking any merged identical signals to verify in Part 1b)
        sig_to_pi: dict[tuple[int, ...], tuple[int, bool, tuple[str, int]]] = {}
        pi_idx = 0
        role_bit_specs: dict[str, list[tuple[int | str, bool]]] = {}
        role_bi_to_pi: dict[tuple[str, int], tuple[int | str, bool]] = {}
        cand_alias_checks: list[tuple[tuple[str, int], tuple[str, int], bool]] = []
        for rname, lst_all in in_order_list:
            r_sp: list[tuple[int | str, bool]] = []
            for bi in range(len(lst_all)):
                cb = cm_probe.po_bits[(f"__nx_mc_{mi}_{rname}", bi)]
                if cb in ("0", "1"):
                    r_sp.append((cb, False))
                    role_bi_to_pi[(rname, bi)] = (cb, False)
                else:
                    t = tuple(c_sigs[c_b2s[cb]])
                    if t in sig_to_pi:
                        pid, pinv, rep_rb = sig_to_pi[t]
                        r_sp.append((pid, pinv))
                        role_bi_to_pi[(rname, bi)] = (pid, pinv)
                        cand_alias_checks.append(((rname, bi), rep_rb, pinv))
                    else:
                        ti = tuple(x ^ m for x, m in zip(t, sig_masks))
                        if ti in sig_to_pi:
                            pid, pinv, rep_rb = sig_to_pi[ti]
                            r_sp.append((pid, not pinv))
                            role_bi_to_pi[(rname, bi)] = (pid, not pinv)
                            cand_alias_checks.append(((rname, bi), rep_rb, not pinv))
                        else:
                            sig_to_pi[t] = (pi_idx, False, (rname, bi))
                            r_sp.append((pi_idx, False))
                            role_bi_to_pi[(rname, bi)] = (pi_idx, False)
                            pi_idx += 1
            role_bit_specs[rname] = r_sp

        # Build the base cut AIG over `0..num_in-1`
        num_in = pi_idx
        nxt_v = num_in + 1
        cut_ands: list[tuple[int, int, int]] = []
        cut_cache: dict[tuple[int, int], int] = {}

        def _c_and(x: int, y: int) -> int:
            nonlocal nxt_v
            if x == 0 or y == 0 or x == (y ^ 1):
                return 0
            if x == 1:
                return y
            if y == 1 or x == y:
                return x
            if x < y:
                x, y = y, x
            v = cut_cache.get((x, y))
            if v is None:
                v = nxt_v * 2
                nxt_v += 1
                cut_ands.append((v, x, y))
                cut_cache[(x, y)] = v
            return v

        def _c_or(x: int, y: int) -> int:
            return _c_and(x ^ 1, y ^ 1) ^ 1

        def _c_xor(x: int, y: int) -> int:
            if x == 0: return y
            if y == 0: return x
            if x == 1: return y ^ 1
            if y == 1: return x ^ 1
            if x == y: return 0
            if x == (y ^ 1): return 1
            return _c_or(_c_and(x, y ^ 1), _c_and(x ^ 1, y))

        bmap_c: dict[int, int] = {}
        part1_pairs: list[tuple[tuple[int, bool], tuple[str, int]]] = []
        for gb in sorted(used_stop_bits):
            rname, bi, ginv = stop_bit_info[gb]
            pid, pinv = role_bi_to_pi[(rname, bi)]
            if isinstance(pid, str):
                bmap_c[gb] = (1 if pid == "1" else 0) ^ (1 if (ginv ^ pinv) else 0)
            else:
                bmap_c[gb] = ((pid + 1) * 2) ^ (1 if (ginv ^ pinv) else 0)
            part1_pairs.append(((gb, ginv), (rname, bi)))

        def _cref(x: int | str) -> int:
            return (1 if x == "1" else 0) if isinstance(x, str) else bmap_c[x]

        for y, ct, inps in sub_gates:
            a_l = _cref(inps[0])
            if ct == "$_BUF_": bmap_c[y] = a_l
            elif ct == "$_NOT_": bmap_c[y] = a_l ^ 1
            elif ct == "$_AND_": bmap_c[y] = _c_and(a_l, _cref(inps[1]))
            elif ct == "$_NAND_": bmap_c[y] = _c_and(a_l, _cref(inps[1])) ^ 1
            elif ct == "$_OR_": bmap_c[y] = _c_or(a_l, _cref(inps[1]))
            elif ct == "$_NOR_": bmap_c[y] = _c_or(a_l, _cref(inps[1])) ^ 1
            elif ct == "$_XOR_": bmap_c[y] = _c_xor(a_l, _cref(inps[1]))
            elif ct == "$_XNOR_": bmap_c[y] = _c_xor(a_l, _cref(inps[1])) ^ 1
            elif ct == "$_ANDNOT_": bmap_c[y] = _c_and(a_l, _cref(inps[1]) ^ 1)
            elif ct == "$_ORNOT_": bmap_c[y] = _c_or(a_l, _cref(inps[1]) ^ 1)
            elif ct == "$_MUX_":
                s_l = _cref(inps[2]); b_l = _cref(inps[1])
                bmap_c[y] = _c_or(_c_and(s_l, b_l), _c_and(s_l ^ 1, a_l))
            elif ct == "$_NMUX_":
                s_l = _cref(inps[2]); b_l = _cref(inps[1])
                bmap_c[y] = _c_or(_c_and(s_l, b_l), _c_and(s_l ^ 1, a_l)) ^ 1

        z_outs: list[int] = []
        for kind, val in z_resolved:
            if kind == "bit":
                gb, ginv = val
                z_outs.append(_cref(gb) ^ (1 if ginv else 0))
            elif kind == "aigxor":
                y_and, y_nor, _, _, inv_x = val
                # `~(y_and | y_nor)` = `a ^ b` (`~y_and & ~y_nor`); flip if `inv_x` (`a ^ ~b` = `y_and | y_nor`)
                z_outs.append(_c_or(_cref(y_and), _cref(y_nor)) ^ (0 if inv_x else 1))
            else:
                u_n, v_n, inv_x = val
                z_outs.append(_c_xor(_cref(u_n), _cref(v_n)) ^ (1 if inv_x else 0))

        # Helper to format a compact Arisca polynomial string for an unsigned word `r_sp` over remapped PIs
        def _compact_poly(r_sp: list[tuple[int | str, bool]], old_to_new: dict[int, int]) -> str:
            # First detect clean contiguous un-inverted `[W:off]` runs!
            if r_sp and all(isinstance(pid, int) and pid in old_to_new for pid, _ in r_sp):
                new_lits = [old_to_new[pid] ^ (1 if inv else 0) for pid, inv in r_sp]  # type: ignore[index]
                if all((nl & 1) == 0 for nl in new_lits):
                    pis = [(nl >> 1) - 1 for nl in new_lits]
                    if pis == list(range(pis[0], pis[0] + len(pis))):
                        return f"[{len(pis)}:{pis[0]}]"
            coef_by_pi: dict[int, int] = defaultdict(int)
            c_sum = 0
            for pos, (pid, inv) in enumerate(r_sp):
                coef = 1 << pos
                if isinstance(pid, str):
                    if ((1 if pid == "1" else 0) ^ (1 if inv else 0)):
                        c_sum += coef
                else:
                    nl = old_to_new[pid] ^ (1 if inv else 0)
                    if nl == 0:
                        continue
                    if nl == 1:
                        c_sum += coef
                    else:
                        np_i = (nl >> 1) - 1
                        if nl & 1:
                            c_sum += coef
                            coef_by_pi[np_i] -= coef
                        else:
                            coef_by_pi[np_i] += coef
            parts = ([str(c_sum)] if c_sum else [])
            for np_i in sorted(coef_by_pi):
                cv = coef_by_pi[np_i]
                if cv == 1: parts.append(f"[1:{np_i}]")
                elif cv == -1: parts.append(f"-[1:{np_i}]")
                elif cv != 0: parts.append(f"{cv}*[1:{np_i}]")
            if not parts:
                return "0"
            ex = parts[0]
            for p_s in parts[1:]:
                ex += p_s if p_s.startswith("-") else f"+{p_s}"
            return f"({ex})"

        # Helper to specialize `cut_ands`/`z_outs` with fixed input bit values `fix_logical: (role, pos) -> 0|1`
        # and optionally add a `wz`-bit linear shift vector to the outputs (for self-differential CEC!).
        def _specialize_cut(
            fix_logical: dict[tuple[str, int], int],
            add_vec_fn: Any = None,
        ) -> tuple[int, list[int], list[tuple[int, int, int]], dict[int, int]]:
            # Map every unfixed PI bit in canonical order `(a, b [, c])` to fresh 0-based PIs
            fixed_old_pid: dict[int, int] = {}
            for (rn, pos), val_l in fix_logical.items():
                pid, inv = role_bit_specs[rn][pos]
                if isinstance(pid, int):
                    fixed_old_pid[pid] = val_l ^ (1 if inv else 0)
            old_to_new: dict[int, int] = {}
            new_pi = 0
            for rn in ("a", "b", "c"):
                if rn not in role_bit_specs:
                    continue
                for pos, (pid, inv) in enumerate(role_bit_specs[rn]):
                    if isinstance(pid, str) or pid in fixed_old_pid or pid in old_to_new:
                        continue
                    old_to_new[pid] = ((new_pi + 1) * 2) ^ (1 if inv else 0)
                    new_pi += 1
            lit_tr: dict[int, int] = {0: 0, 1: 1}
            for old_pid in range(num_in):
                if old_pid in fixed_old_pid:
                    lit_tr[(old_pid + 1) * 2] = fixed_old_pid[old_pid]
                elif old_pid in old_to_new:
                    lit_tr[(old_pid + 1) * 2] = old_to_new[old_pid]
                else:
                    lit_tr[(old_pid + 1) * 2] = 0
            snxt = new_pi + 1
            sands: list[tuple[int, int, int]] = []
            scache: dict[tuple[int, int], int] = {}

            def _sand(x: int, y: int) -> int:
                nonlocal snxt
                if x == 0 or y == 0 or x == (y ^ 1): return 0
                if x == 1: return y
                if y == 1 or x == y: return x
                if x < y: x, y = y, x
                v = scache.get((x, y))
                if v is None:
                    v = snxt * 2; snxt += 1; sands.append((v, x, y)); scache[(x, y)] = v
                return v

            def _sor(x: int, y: int) -> int: return _sand(x ^ 1, y ^ 1) ^ 1
            def _sxor(x: int, y: int) -> int:
                if x == 0: return y
                if y == 0: return x
                if x == 1: return y ^ 1
                if y == 1: return x ^ 1
                if x == y: return 0
                if x == (y ^ 1): return 1
                return _sor(_sand(x, y ^ 1), _sand(x ^ 1, y))

            def _tr(l: int) -> int:
                return lit_tr[l & ~1] ^ (l & 1)

            for lhs, r0, r1 in cut_ands:
                lit_tr[lhs] = _sand(_tr(r0), _tr(r1))
            souts = [_tr(ol) for ol in z_outs]
            if add_vec_fn is not None:
                yv = add_vec_fn(lit_tr)
                res_v: list[int] = []
                carry = 0
                for xb, yb in zip(souts, yv):
                    ab = _sxor(xb, yb)
                    res_v.append(_sxor(ab, carry))
                    carry = _sor(_sand(xb, yb), _sand(carry, ab))
                souts = res_v
            return new_pi, souts, sands, old_to_new

        def _logical_lit(rn: str, pos: int, lit_tr: dict[int, int]) -> int:
            pid, inv = role_bit_specs[rn][pos]
            if isinstance(pid, str):
                return (1 if pid == "1" else 0) ^ (1 if inv else 0)
            return lit_tr[(pid + 1) * 2] ^ (1 if inv else 0)

        # 4b. Part 2: Prove `Z_gold == A * B [+ C] (mod 2^wz)`!
        # Unsigned-Core (`arisca`) + Hypercube 1-Bit-Flip Self-Differential (`abc cec`)!
        a_sig = bool(ms["a_signed"])
        b_sig = bool(ms["b_signed"])
        wa_u = wa - 1 if a_sig else wa
        wb_u = wb - 1 if b_sig else wb
        fix_uu: dict[tuple[str, int], int] = {}
        if a_sig:
            fix_uu[("a", wa - 1)] = 0
        if b_sig:
            fix_uu[("b", wb - 1)] = 0

        # Step 2.0: Prove pure unsigned core `UU` via `arisca`
        npi_uu, outs_uu, ands_uu, o2n_uu = _specialize_cut(fix_uu)
        uu_aig = cut_dir / f"cut{mi}_UU.aig"
        _write_binary_aiger(uu_aig, num_inputs=npi_uu, latches_next=[], outputs=outs_uu, ands=ands_uu)
        sp_uu = f"{_compact_poly(role_bit_specs['a'][:wa_u], o2n_uu)}*{_compact_poly(role_bit_specs['b'][:wb_u], o2n_uu)}"
        if "c" in role_bit_specs:
            sp_uu = f"{sp_uu}+{_compact_poly(role_bit_specs['c'][:wz], o2n_uu)}"
        if not _prove_arisca_aig(uu_aig, sp_uu, f"cut{mi}_UU", min(14.0, max(4.0, (deadline - time.monotonic()) * 0.40))):
            last_fail = "uu_arisca_fail(check_full_width_mac)" if wz < wa + wb else "uu_arisca_fail"
            continue

        # Helper for 1-bit-flip self-differential ABC CEC:
        # Prove `Z(fix_lhs) + add_vec == Z(fix_rhs) (mod 2^wz)` where BOTH share identical unfixed PI order!
        def _prove_diff_branch(
            fix_lhs: dict[tuple[str, int], int],
            fix_rhs: dict[tuple[str, int], int],
            add_vec_fn: Any,
            tag_b: str,
            t_cap: float = 10.0,
        ) -> bool:
            n1, o1, a1, _ = _specialize_cut(fix_lhs, add_vec_fn=add_vec_fn)
            n2, o2, a2, _ = _specialize_cut(fix_rhs, add_vec_fn=None)
            if n1 != n2:
                return False
            f1 = cut_dir / f"cut{mi}_{tag_b}_l.aig"
            f2 = cut_dir / f"cut{mi}_{tag_b}_r.aig"
            _write_binary_aiger(f1, num_inputs=n1, latches_next=[], outputs=o1, ands=a1)
            _write_binary_aiger(f2, num_inputs=n2, latches_next=[], outputs=o2, ands=a2)
            r_c = run_safe([abc, "-c", f"cec {f1} {f2}"], cwd=cut_dir, timeout=max(4.0, t_cap), mem_limit_mb=4096.0)
            return "Networks are equivalent" in r_c.output

        # Helper to prove a mixed-sign mode (SU or US) directly via `arisca` if 1-bit diff `abc cec` timed out.
        # Ties `signed_side[W-1] := signed_side[W-2]` when `imp` holds (pure zero-constant W-1 bit signed word!),
        # or keeps `signed_side[W-1]` free otherwise.
        def _prove_signed_mode_arisca(a_mode_sig: bool, b_mode_sig: bool, tag_m: str, bud_m: float) -> bool:
            tie_a = a_mode_sig and imp_a
            tie_b = b_mode_sig and imp_b
            wa_k = (wa - 1) if (a_sig and (not a_mode_sig or tie_a)) else wa
            wb_k = (wb - 1) if (b_sig and (not b_mode_sig or tie_b)) else wb
            fixed_old: dict[int, int] = {}
            if a_sig and not a_mode_sig:
                pa_hi, ia_hi = role_bit_specs["a"][wa - 1]
                if isinstance(pa_hi, int):
                    fixed_old[pa_hi] = 0 ^ (1 if ia_hi else 0)
            if b_sig and not b_mode_sig:
                pb_hi, ib_hi = role_bit_specs["b"][wb - 1]
                if isinstance(pb_hi, int):
                    fixed_old[pb_hi] = 0 ^ (1 if ib_hi else 0)
            # Map free PIs in canonical order (A[:wa_k], B[:wb_k], C[:wz])
            skip_old: set[int] = set(fixed_old)
            if tie_a:
                pa_hi = role_bit_specs["a"][wa - 1][0]
                if isinstance(pa_hi, int):
                    skip_old.add(pa_hi)
            if tie_b:
                pb_hi = role_bit_specs["b"][wb - 1][0]
                if isinstance(pb_hi, int):
                    skip_old.add(pb_hi)
            o2n_m: dict[int, int] = {}
            npi_m = 0
            for rn, wk in (("a", wa_k), ("b", wb_k), ("c", wz if "c" in role_bit_specs else 0)):
                if wk == 0 or rn not in role_bit_specs:
                    continue
                for pos in range(wk):
                    pid, inv = role_bit_specs[rn][pos]
                    if isinstance(pid, str) or pid in skip_old or pid in o2n_m:
                        continue
                    o2n_m[pid] = ((npi_m + 1) * 2) ^ (1 if inv else 0)
                    npi_m += 1
            lt_m: dict[int, int] = {0: 0, 1: 1}
            for old_pid in range(num_in):
                if old_pid in fixed_old:
                    lt_m[(old_pid + 1) * 2] = fixed_old[old_pid]
                elif old_pid in o2n_m:
                    lt_m[(old_pid + 1) * 2] = o2n_m[old_pid]
                else:
                    lt_m[(old_pid + 1) * 2] = 0
            if tie_a:
                pa_hi, ia_hi = role_bit_specs["a"][wa - 1]
                pa_lo, ia_lo = role_bit_specs["a"][wa - 2]
                if isinstance(pa_hi, int) and isinstance(pa_lo, int) and pa_lo in o2n_m:
                    a_lo_l = o2n_m[pa_lo] ^ (1 if ia_lo else 0)
                    lt_m[(pa_hi + 1) * 2] = a_lo_l ^ (1 if ia_hi else 0)
            if tie_b:
                pb_hi, ib_hi = role_bit_specs["b"][wb - 1]
                pb_lo, ib_lo = role_bit_specs["b"][wb - 2]
                if isinstance(pb_hi, int) and isinstance(pb_lo, int) and pb_lo in o2n_m:
                    b_lo_l = o2n_m[pb_lo] ^ (1 if ib_lo else 0)
                    lt_m[(pb_hi + 1) * 2] = b_lo_l ^ (1 if ib_hi else 0)
            snxt = npi_m + 1
            sands_m: list[tuple[int, int, int]] = []
            scache_m: dict[tuple[int, int], int] = {}

            def _ma(x: int, y: int) -> int:
                nonlocal snxt
                if x == 0 or y == 0 or x == (y ^ 1): return 0
                if x == 1: return y
                if y == 1 or x == y: return x
                if x < y: x, y = y, x
                v = scache_m.get((x, y))
                if v is None:
                    v = snxt * 2; snxt += 1; sands_m.append((v, x, y)); scache_m[(x, y)] = v
                return v

            for lhs, r0, r1 in cut_ands:
                lt_m[lhs] = _ma(lt_m[r0 & ~1] ^ (r0 & 1), lt_m[r1 & ~1] ^ (r1 & 1))
            outs_m = [lt_m[ol & ~1] ^ (ol & 1) for ol in z_outs]
            maig = cut_dir / f"cut{mi}_{tag_m}.aig"
            _write_binary_aiger(maig, num_inputs=npi_m, latches_next=[], outputs=outs_m, ands=sands_m)

            def _signed_poly(r_sp: list[tuple[int | str, bool]], is_s: bool) -> str:
                if not is_s:
                    return _compact_poly(r_sp, o2n_m)
                w_loc = len(r_sp)
                lo_s = _compact_poly(r_sp[: w_loc - 1], o2n_m)
                p_msb, inv_msb = r_sp[w_loc - 1]
                if not isinstance(p_msb, int) or p_msb not in o2n_m:
                    return ""
                nl = o2n_m[p_msb] ^ (1 if inv_msb else 0)
                if nl & 1:
                    return ""
                np_msb = (nl >> 1) - 1
                return f"({lo_s}-{1 << (w_loc - 1)}*[1:{np_msb}])"

            sa_s = _signed_poly(role_bit_specs["a"][:wa_k], a_mode_sig)
            sb_s = _signed_poly(role_bit_specs["b"][:wb_k], b_mode_sig)
            if not sa_s or not sb_s:
                return False
            sp_m = f"{sa_s}*{sb_s}" + (f"+{_compact_poly(role_bit_specs['c'][:wz], o2n_m)}" if "c" in role_bit_specs else "")
            return _prove_arisca_aig(maig, sp_m, f"cut{mi}_{tag_m}", bud_m)

        branches_ok = True
        if a_sig and branches_ok:
            # SU (`a_msb=1, b_msb=0`): try 1-bit diff ABC CEC vs UU (~1.1s), else direct Arisca on SU!
            fl = {("a", wa - 1): 1, **({("b", wb - 1): 0} if b_sig else {}), **({("a", wa - 2): 1} if imp_a else {})}
            fr = {("a", wa - 1): 0, **({("b", wb - 1): 0} if b_sig else {}), **({("a", wa - 2): 1} if imp_a else {})}

            def _add_b_sh(lt: dict[int, int]) -> list[int]:
                bl = [_logical_lit("b", k, lt) for k in range(wb_u)]
                return ([0] * (wa - 1) + bl + [0] * wz)[:wz]

            branches_ok = _prove_diff_branch(fl, fr, _add_b_sh, "SU_vs_UU", min(3.0, max(2.0, (deadline - time.monotonic()) * 0.25)))
            if not branches_ok and time.monotonic() < deadline - 6.0:
                branches_ok = _prove_signed_mode_arisca(True, False, "SU_ar", min(10.0, max(4.0, (deadline - time.monotonic()) * 0.35)))

        if b_sig and branches_ok:
            # US (`a_msb=0, b_msb=1`): try 1-bit diff ABC CEC vs UU, else direct Arisca on US (~0.9s)!
            fl = {("b", wb - 1): 1, **({("a", wa - 1): 0} if a_sig else {}), **({("b", wb - 2): 1} if imp_b else {})}
            fr = {("b", wb - 1): 0, **({("a", wa - 1): 0} if a_sig else {}), **({("b", wb - 2): 1} if imp_b else {})}

            def _add_a_sh(lt: dict[int, int]) -> list[int]:
                al = [_logical_lit("a", k, lt) for k in range(wa_u)]
                return ([0] * (wb - 1) + al + [0] * wz)[:wz]

            branches_ok = _prove_diff_branch(fl, fr, _add_a_sh, "US_vs_UU", min(3.0, max(2.0, (deadline - time.monotonic()) * 0.25)))
            if not branches_ok and time.monotonic() < deadline - 6.0:
                branches_ok = _prove_signed_mode_arisca(False, True, "US_ar", min(10.0, max(4.0, (deadline - time.monotonic()) * 0.35)))

        if a_sig and b_sig and branches_ok:
            # SS (`a_msb=1, b_msb=1`): try 1-bit diff ABC CEC vs US (~2.0s), else 1-bit diff vs SU!
            fl = {("a", wa - 1): 1, ("b", wb - 1): 1, **({("a", wa - 2): 1} if imp_a else {}), **({("b", wb - 2): 1} if imp_b else {})}
            fr_us = {("a", wa - 1): 0, ("b", wb - 1): 1, **({("a", wa - 2): 1} if imp_a else {}), **({("b", wb - 2): 1} if imp_b else {})}

            def _add_sext_b_sh(lt: dict[int, int]) -> list[int]:
                bl = [_logical_lit("b", k, lt) for k in range(wb - 1)]
                return ([0] * (wa - 1) + bl + [1] * wz)[:wz]

            branches_ok = _prove_diff_branch(fl, fr_us, _add_sext_b_sh, "SS_vs_US", min(5.0, max(3.0, (deadline - time.monotonic()) * 0.30)))
            if not branches_ok and time.monotonic() < deadline - 6.0:
                branches_ok = _prove_signed_mode_arisca(True, True, "SS_ar", min(8.0, max(3.0, (deadline - time.monotonic()) * 0.30)))
            if not branches_ok and time.monotonic() < deadline - 6.0:
                fr_su = {("a", wa - 1): 1, ("b", wb - 1): 0, **({("a", wa - 2): 1} if imp_a else {}), **({("b", wb - 2): 1} if imp_b else {})}

                def _add_sext_a_sh(lt: dict[int, int]) -> list[int]:
                    al = [_logical_lit("a", k, lt) for k in range(wa - 1)]
                    return ([0] * (wb - 1) + al + [1] * wz)[:wz]

                branches_ok = _prove_diff_branch(fl, fr_su, _add_sext_a_sh, "SS_vs_SU", min(5.0, max(3.0, (deadline - time.monotonic()) * 0.30)))

        if branches_ok:
            proved_cuts.append((mi, ms, part1_pairs, cand_alias_checks, z_resolved))
        else:
            last_fail = "diff_branch_fail"

    if not proved_cuts:
        return False, f"no_arisca_proved_cuts:{last_fail}"

    # 5. Build `cm_cut` by deleting proved `$mul`/`$add` cells and replacing `z` with fresh input ports `__nx_mcut_{mi}`
    wmod_cut = json.loads(wl_j.read_text(encoding="utf-8"))
    cm_w = wmod_cut["modules"][gate_top]
    cand_cut_ports: list[tuple[str, int]] = []
    gold_bit_cuts: dict[int, tuple[int, bool]] = {}            # gold_bit -> (cut_pi_idx, ginv)
    gold_xor_cuts: dict[int, tuple[int, int, bool]] = {}       # v_bit -> (u_bit, cut_pi_idx, inv_x)
    gold_aigxor_cuts: dict[int, tuple[int, bool, int, bool]] = {}  # g_and/g_nor -> (a_bit, a_pol, cut_pi_idx, inv_x)
    cut_offset = 0

    for mi, ms, _, _, z_res in proved_cuts:
        for role in ("a", "b", "c"):
            if ms[role] is not None:
                cm_w["ports"][f"__nx_mc_{mi}_{role}"] = {"direction": "output", "bits": ms[role]}
        for dcn in ms["del_cells"]:
            cm_w["cells"].pop(dcn, None)
        cp_name = f"__nx_mcut_{mi}"
        cm_w["ports"][cp_name] = {"direction": "input", "bits": ms["z"]}
        cand_cut_ports.append((cp_name, len(z_res)))
        for bi, (kind, val) in enumerate(z_res):
            cidx = cut_offset + bi
            if kind == "bit" and isinstance(val[0], int):
                gold_bit_cuts[val[0]] = (cidx, bool(val[1]))
            elif kind == "aigxor":
                # `y_and = (a ^ ia0) & b`, `y_nor = ~(a ^ ia0) & ~b`, `eff_xor = ~(y_and | y_nor) = cut ^ inv_x`:
                # Tautology: `y_and == (a ^ ia0) & ~eff_xor`, `y_nor == ~(a ^ ia0) & ~eff_xor`!
                y_and, y_nor, a0, ia0, inv_x = val
                if y_and not in gold_bit_cuts and y_and not in gold_xor_cuts:
                    gold_aigxor_cuts[y_and] = (a0, bool(ia0), cidx, bool(inv_x))
                if y_nor not in gold_bit_cuts and y_nor not in gold_xor_cuts:
                    gold_aigxor_cuts[y_nor] = (a0, not bool(ia0), cidx, bool(inv_x))
            elif kind == "xor":
                u_n, v_n, inv_x = val
                if v_n not in gold_bit_cuts and v_n not in gold_xor_cuts:
                    gold_xor_cuts[v_n] = (u_n, cidx, bool(inv_x))
        cut_offset += len(z_res)

    cut_j = cut_dir / "cand_cut_wl.json"
    cut_pre_j = cut_dir / "cand_cut_pre.json"
    cut_aig_j = cut_dir / "cand_cut_aig.json"
    cut_j.write_text(json.dumps(wmod_cut), encoding="utf-8")
    r_ca = run_safe(
        [yosys, "-q", "-p", f"read_json {cut_j}; techmap; opt_clean; write_json {cut_pre_j}; aigmap; opt_clean; write_json {cut_aig_j}"],
        cwd=cut_dir,
        timeout=min(20.0, max(5.0, deadline - time.monotonic())),
        mem_limit_mb=4096.0,
    )
    if r_ca.returncode != 0 or not cut_aig_j.is_file():
        return False, "cut_aig_fail"
    cm_cut = _load_step_model_pair(cut_aig_j, cut_pre_j, top=gate_top)
    if cm_cut is None:
        return False, "cut_parse_fail"

    eqs_cut = _remap_eqs(cand_m, cm_cut, eqs)
    if len(eqs_cut) < len(eqs):
        return False, "cut_ff_remap_incomplete"

    # Shared combinational AIG emitter for Part 1b (input cross-check) and Part 3 (full cut 1-step miter)
    def _emit_paired_step_aigs(
        *,
        use_cuts: bool,
        extra_g_outs: list[tuple[int | str, bool]] | None = None,
        extra_c_outs: list[tuple[int | str, bool]] | None = None,
        cand_self_eqs: list[tuple[int | str, int | str, bool]] | None = None,
        include_step_and_po: bool = True,
        out_g: Path,
        out_c: Path,
    ) -> None:
        in_ports = [p for p in gold_m.ports if p["direction"] == "input" and not p["name"].startswith("__nx_")]
        out_ports = [p for p in gold_m.ports if p["direction"] == "output" and not p["name"].startswith("__nx_")]
        v_idx = 1
        pi_lit: dict[tuple[str, int], int] = {}
        for p in in_ports:
            for bi in range(p["width"]):
                pi_lit[(p["name"], bi)] = v_idx * 2
                v_idx += 1
        _uff_c, _ufk_c = _build_uf(eqs_cut)
        root_l: dict[tuple[str, int], int] = {}
        gq_lit: dict[int, int] = {}
        cq_lit: dict[int, int] = {}
        for gi in range(len(gold_m.ffs)):
            r, p = _uff_c(("G", gi))
            if r in _ufk_c:
                gq_lit[gi] = _ufk_c[r] ^ p
            else:
                if r not in root_l:
                    root_l[r] = v_idx * 2
                    v_idx += 1
                gq_lit[gi] = root_l[r] ^ p
        for ci in range(len(cm_cut.ffs)):
            r, p = _uff_c(("C", ci))
            if r in _ufk_c:
                cq_lit[ci] = _ufk_c[r] ^ p
            else:
                if r not in root_l:
                    root_l[r] = v_idx * 2
                    v_idx += 1
                cq_lit[ci] = root_l[r] ^ p
        g_any_l = {}
        for ab in gold_m.any_bits:
            g_any_l[ab] = v_idx * 2
            v_idx += 1
        c_any_l = {}
        for ab in cm_cut.any_bits:
            c_any_l[ab] = v_idx * 2
            v_idx += 1
        cut_lits: list[int] = []
        c_cut_pi: dict[tuple[str, int], int] = {}
        if use_cuts:
            for cp_name, cp_w in cand_cut_ports:
                for bi in range(cp_w):
                    lit = v_idx * 2
                    cut_lits.append(lit)
                    c_cut_pi[(cp_name, bi)] = lit
                    v_idx += 1
        n_in = v_idx - 1

        def _build_side(m: _StepModel, q_l: dict[int, int], a_l: dict[int, int], is_gold: bool):
            nv = n_in + 1
            ands_s: list[tuple[int, int, int]] = []
            cache_s: dict[tuple[int, int], int] = {}

            def _sa(x: int, y: int) -> int:
                nonlocal nv
                if x == 0 or y == 0 or x == (y ^ 1): return 0
                if x == 1: return y
                if y == 1 or x == y: return x
                if x < y: x, y = y, x
                v = cache_s.get((x, y))
                if v is None:
                    v = nv * 2; nv += 1; ands_s.append((v, x, y)); cache_s[(x, y)] = v
                return v

            def _so(x: int, y: int) -> int: return _sa(x ^ 1, y ^ 1) ^ 1
            def _sx(x: int, y: int) -> int:
                if x == 0: return y
                if y == 0: return x
                if x == 1: return y ^ 1
                if y == 1: return x ^ 1
                if x == y: return 0
                if x == (y ^ 1): return 1
                return _so(_sa(x, y ^ 1), _sa(x ^ 1, y))

            bm: dict[int, int] = {}
            for k, b in m.pi_bits.items():
                if k in pi_lit:
                    bm[b] = pi_lit[k]
                elif (not is_gold) and use_cuts and k in c_cut_pi:
                    bm[b] = c_cut_pi[k]
                else:
                    bm[b] = 0
            for i, ff in enumerate(m.ffs):
                bm[ff.q_bit] = q_l[i]
            for ab, lit in a_l.items():
                bm[ab] = lit

            def _r(x: int | str) -> int:
                return (1 if x == "1" else 0) if isinstance(x, str) else bm.get(x, 0)

            for y, ct, inps in m.gates:
                if is_gold and use_cuts:
                    if y in gold_bit_cuts:
                        ci_k, gi_k = gold_bit_cuts[y]
                        bm[y] = cut_lits[ci_k] ^ (1 if gi_k else 0)
                        continue
                    if y in gold_aigxor_cuts:
                        a0, a_pol, ci_k, ix_k = gold_aigxor_cuts[y]
                        # `eff_xor = cut ^ ix_k`, so `~eff_xor = cut ^ (not ix_k)`!
                        not_eff = cut_lits[ci_k] ^ (0 if ix_k else 1)
                        bm[y] = _sa(_r(a0) ^ (1 if a_pol else 0), not_eff)
                        continue
                    if y in gold_xor_cuts:
                        u_n, ci_k, ix_k = gold_xor_cuts[y]
                        bm[y] = _sx(_r(u_n), cut_lits[ci_k]) ^ (1 if ix_k else 0)
                        continue
                a = _r(inps[0])
                if ct == "$_BUF_": bm[y] = a
                elif ct == "$_NOT_": bm[y] = a ^ 1
                elif ct == "$_AND_": bm[y] = _sa(a, _r(inps[1]))
                elif ct == "$_NAND_": bm[y] = _sa(a, _r(inps[1])) ^ 1
                elif ct == "$_OR_": bm[y] = _so(a, _r(inps[1]))
                elif ct == "$_NOR_": bm[y] = _so(a, _r(inps[1])) ^ 1
                elif ct == "$_XOR_": bm[y] = _sx(a, _r(inps[1]))
                elif ct == "$_XNOR_": bm[y] = _sx(a, _r(inps[1])) ^ 1
                elif ct == "$_ANDNOT_": bm[y] = _sa(a, _r(inps[1]) ^ 1)
                elif ct == "$_ORNOT_": bm[y] = _so(a, _r(inps[1]) ^ 1)
                elif ct == "$_MUX_":
                    s = _r(inps[2]); bv = _r(inps[1])
                    bm[y] = _so(_sa(s, bv), _sa(s ^ 1, a))
                elif ct == "$_NMUX_":
                    s = _r(inps[2]); bv = _r(inps[1])
                    bm[y] = _so(_sa(s, bv), _sa(s ^ 1, a)) ^ 1
                else:
                    bm[y] = 0
            return ands_s, bm, _sa, _sx

        g_ands, g_bm, g_sa, g_sx = _build_side(gold_m, gq_lit, g_any_l, is_gold=True)
        c_ands, c_bm, c_sa, c_sx = _build_side(cm_cut, cq_lit, c_any_l, is_gold=False)

        def _get(bm: dict[int, int], x: int | str) -> int:
            return (1 if x == "1" else 0) if isinstance(x, str) else bm.get(x, 0)

        g_outs: list[int] = []
        c_outs: list[int] = []
        if extra_g_outs and extra_c_outs:
            for (gb, ginv), (cb, cinv) in zip(extra_g_outs, extra_c_outs):
                g_outs.append(_get(g_bm, gb) ^ (1 if ginv else 0))
                c_outs.append(_get(c_bm, cb) ^ (1 if cinv else 0))
        if cand_self_eqs:
            for cb1, cb2, inv_e in cand_self_eqs:
                g_outs.append(0)
                c_outs.append(c_sx(_get(c_bm, cb1), _get(c_bm, cb2) ^ (1 if inv_e else 0)))
        if include_step_and_po:
            for sa, ia, sb_, ib, pol in eqs_cut:
                if sa == "G" and sb_ == "C":
                    g_outs.append(_get(g_bm, gold_m.ffs[ia].d_bit))
                    c_outs.append(_get(c_bm, cm_cut.ffs[ib].d_bit) ^ pol)
                elif sa == "G" and sb_ == "K":
                    g_outs.append(_get(g_bm, gold_m.ffs[ia].d_bit))
                    c_outs.append(ib ^ pol)
                elif sa == "G" and sb_ == "G":
                    g_outs.append(g_sx(_get(g_bm, gold_m.ffs[ia].d_bit), _get(g_bm, gold_m.ffs[ib].d_bit) ^ pol))
                    c_outs.append(0)
                elif sa == "C" and sb_ == "K":
                    g_outs.append(ib ^ pol)
                    c_outs.append(_get(c_bm, cm_cut.ffs[ia].d_bit))
                elif sa == "C" and sb_ == "C":
                    g_outs.append(0)
                    c_outs.append(c_sx(_get(c_bm, cm_cut.ffs[ia].d_bit), _get(c_bm, cm_cut.ffs[ib].d_bit) ^ pol))
            for p in out_ports:
                pn = p["name"]
                guard = output_masks.get(pn)
                for bi in range(p["width"]):
                    gl = _get(g_bm, gold_m.po_bits.get((pn, bi), "0"))
                    cl = _get(c_bm, cm_cut.po_bits.get((pn, bi), "0"))
                    if guard:
                        gm_l = _get(g_bm, gold_m.po_bits.get((guard, 0), "1"))
                        cm_l = _get(c_bm, cm_cut.po_bits.get((guard, 0), "1"))
                        g_outs.append(g_sa(gm_l, gl))
                        c_outs.append(c_sa(cm_l, cl))
                    else:
                        g_outs.append(gl)
                        c_outs.append(cl)
        _write_binary_aiger(out_g, num_inputs=n_in, latches_next=[], outputs=g_outs, ands=g_ands)
        _write_binary_aiger(out_c, num_inputs=n_in, latches_next=[], outputs=c_outs, ands=c_ands)

    # Part 1b: Independent ABC CEC cross-check of ALL used input cut points + any merged cand input aliases
    p1_g_outs: list[tuple[int | str, bool]] = []
    p1_c_outs: list[tuple[int | str, bool]] = []
    p1_c_self: list[tuple[int | str, int | str, bool]] = []
    for mi, _, p1_pairs, c_al_chk, _ in proved_cuts:
        for (gb, ginv), (rname, bi) in p1_pairs:
            cb = cm_cut.po_bits[(f"__nx_mc_{mi}_{rname}", bi)]
            p1_g_outs.append((gb, ginv))
            p1_c_outs.append((cb, False))
        for (rn1, bi1), (rn2, bi2), inv_e in c_al_chk:
            cb1 = cm_cut.po_bits[(f"__nx_mc_{mi}_{rn1}", bi1)]
            cb2 = cm_cut.po_bits[(f"__nx_mc_{mi}_{rn2}", bi2)]
            p1_c_self.append((cb1, cb2, inv_e))

    p1_g = cut_dir / "p1_g.aig"
    p1_c = cut_dir / "p1_c.aig"
    p1_labels: list[str] = []
    for mi, _, p1_pairs, c_al_chk, _ in proved_cuts:
        for _, (rname, bi) in p1_pairs:
            p1_labels.append(f"cut{mi}.{rname}[{bi}]")
        for (rn1, bi1), (rn2, bi2), _ in c_al_chk:
            p1_labels.append(f"cut{mi}.alias({rn1}[{bi1}],{rn2}[{bi2}])")
    _emit_paired_step_aigs(
        use_cuts=False,
        extra_g_outs=p1_g_outs,
        extra_c_outs=p1_c_outs,
        cand_self_eqs=p1_c_self,
        include_step_and_po=False,
        out_g=p1_g,
        out_c=p1_c,
    )
    r_p1 = run_safe(
        [abc, "-c", f"cec -v {p1_g} {p1_c}"],
        cwd=cut_dir,
        timeout=min(15.0, max(5.0, (deadline - time.monotonic()) * 0.40)),
        mem_limit_mb=6144.0,
    )
    if "Networks are equivalent" not in r_p1.output:
        if "Networks are NOT EQUIVALENT" in r_p1.output:
            return False, f"part1_input_{_extract_abc_cec_refuted_labels(r_p1.output, p1_labels)}"
        return False, "part1_input_cec_fail"

    # Part 3: Full multiplier-cut 1-step ABC CEC (all FF next-states + all POs!)
    p3_g = cut_dir / "p3_g.aig"
    p3_c = cut_dir / "p3_c.aig"
    p3_labels = [_label_step_eq(eq_i, gold_m, cm_cut) for eq_i in eqs_cut]
    for p in gold_m.ports:
        if p["direction"] == "output" and not p["name"].startswith("__nx_"):
            pn = p["name"]
            for bi in range(p["width"]):
                p3_labels.append(f"{pn}[{bi}]" if p["width"] > 1 else pn)
    _emit_paired_step_aigs(
        use_cuts=True,
        include_step_and_po=True,
        out_g=p3_g,
        out_c=p3_c,
    )
    r_p3 = run_safe(
        [abc, "-c", f"cec -v {p3_g} {p3_c}"],
        cwd=cut_dir,
        timeout=min(28.0, max(6.0, deadline - time.monotonic())),
        mem_limit_mb=6144.0,
    )
    if "Networks are equivalent" in r_p3.output:
        return True, f"arisca_mulcut_cec({len(proved_cuts)}cut)"
    if "Networks are NOT EQUIVALENT" in r_p3.output:
        return False, f"step:{_extract_abc_cec_refuted_labels(r_p3.output, p3_labels)}"
    return False, "part3_step_cec_undecided"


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

    # 64-lane bit-parallel Kleene 3-valued reset-definiteness pass (~0.005s):
    # Sets every uninitialized FF `Q(0)` to `X` (`x = _MASK64`) with `rst = reset_active` and
    # 64 concrete non-reset PI patterns (lane 0 = all-0, lane 1 = all-1, lanes 2..63 = random).
    # Any FF whose post-reset D depends on `Q(0)=X` on ANY lane is deterministically placed in
    # `failed` (`base_unreset`) instead of slipping into `base_clean` on rare hold conditions!
    def _kleene_q_only_x(
        m: _StepModel, nxt_n: int, pi_m: dict, ffq_m: list[int], ffd_m: list[int], any_m: list[int], ops_m: list
    ) -> list[bool]:
        M = _MASK64
        v_lo = [0] * nxt_n
        x_lo = [0] * nxt_n
        v_lo[1] = M
        for i, ff in enumerate(m.ffs):
            if ff.init == "0":
                v_lo[ffq_m[i]] = 0
            elif ff.init == "1":
                v_lo[ffq_m[i]] = M
            else:
                x_lo[ffq_m[i]] = M
        for ab in any_m:
            x_lo[ab] = M
        k_rng = random.Random(135792468)
        for p in m.ports:
            if p["direction"] != "input" or p["name"] == clock_port:
                continue
            pn = p["name"]
            for bi in range(p["width"]):
                idx_p = pi_m.get((pn, bi))
                if idx_p is None:
                    continue
                if pn == reset_port:
                    v_lo[idx_p] = M if reset_active == 1 else 0
                else:
                    # lane 0 = 0, lane 1 = 1, lanes 2..63 = random concrete PI bits
                    v_lo[idx_p] = ((k_rng.getrandbits(62) << 2) | 0b10) & M
        for y, op, a, b, s in ops_m:
            va, xa = v_lo[a], x_lo[a]
            if op == 0:
                v_lo[y], x_lo[y] = va, xa
            elif op == 1:
                v_lo[y], x_lo[y] = (~va) & (~xa) & M, xa
            elif op in (2, 3, 8):
                vb, xb = v_lo[b], x_lo[b]
                if op == 8:
                    vb = (~vb) & (~xb) & M
                k0 = ((~xa) & (~va) | (~xb) & (~vb)) & M
                k1 = (~xa) & va & (~xb) & vb
                xy = (~(k0 | k1)) & M
                vy = ((~k1) & (~xy) & M) if op == 3 else k1
                v_lo[y], x_lo[y] = vy, xy
            elif op in (4, 5, 9):
                vb, xb = v_lo[b], x_lo[b]
                if op == 9:
                    vb = (~vb) & (~xb) & M
                k1 = (((~xa) & va) | ((~xb) & vb)) & M
                k0 = (~xa) & (~va) & (~xb) & (~vb) & M
                xy = (~(k0 | k1)) & M
                vy = ((~k1) & (~xy) & M) if op == 5 else k1
                v_lo[y], x_lo[y] = vy, xy
            elif op in (6, 7):
                vb, xb = v_lo[b], x_lo[b]
                xy = xa | xb
                vy = ((va ^ vb) ^ (M if op == 7 else 0)) & (~xy) & M
                v_lo[y], x_lo[y] = vy, xy
            elif op in (10, 11):
                vb, xb = v_lo[b], x_lo[b]
                vs, xs = v_lo[s], x_lo[s]
                nxs = (~xs) & M
                xy = ((nxs & ((vs & xb) | ((~vs) & xa))) | (xs & (xa | xb | (va ^ vb)))) & M
                vy = ((nxs & ((vs & vb) | ((~vs) & va))) | (xs & va & vb)) & (~xy) & M
                if op == 11:
                    vy = (~vy) & (~xy) & M
                v_lo[y], x_lo[y] = vy, xy
        return [x_lo[d] != 0 for d in ffd_m]

    g_qx = _kleene_q_only_x(gold_m, g_nxt, g_pi, g_ffq, g_ffd, g_any, g_ops)
    c_qx = _kleene_q_only_x(cand_m, c_nxt, c_pi, c_ffq, c_ffd, c_any, c_ops)

    clean: list[_Eq] = []
    failed: list[_Eq] = []
    for eq in eqs:
        sa, ia, sb_, ib, pol = eq
        va = _dval(sa, ia)
        vb = _dval(sb_, ib) ^ (_MASK64 if pol else 0)
        has_qx = (sa == "G" and g_qx[ia]) or (sa == "C" and c_qx[ia]) or (sb_ == "G" and g_qx[ib]) or (sb_ == "C" and c_qx[ib])
        if va == vb and not has_qx:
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
    allow_uncut: bool = True,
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
    xb_bud = min(rem_b, max(6.0, rem_b * 0.72)) if allow_uncut else rem_b
    st_xb, eng_xb = _build_and_solve(True, "xbarrier", xb_bud)
    if st_xb == "unsat":
        return True, eng_xb
    # If the stronger X-Barrier was refuted (rare reachable internal X not seen in 32-cyc sim),
    # fall back to the exact un-cut post-reset direct binary AIGER when permitted.
    rem_fb = timeout - (time.monotonic() - t0)
    if allow_uncut and st_xb == "sat" and rem_fb >= 4.0:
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
    certified_gold_ni_ffs: list[str] | set[str] | None = None,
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
                # reserving budget for Arisca mul-cut CEC / word-level Bitwuzla ONLY on cross-arch `*`!
                try:
                    _mul_re_c = re.compile(r"(?<![/@])\*(?![/=])")
                    _cand_mul = bool(_mul_re_c.search(gate_formal_v.read_text(encoding="utf-8", errors="ignore")))
                    _gold_mul = bool(_mul_re_c.search(gold_formal_v.read_text(encoding="utf-8", errors="ignore")))
                    _cross_arch_mul = _cand_mul and not _gold_mul
                except OSError:
                    _cross_arch_mul = False
                _abc_cap0 = min(rem_now * 0.15, 6.0) if _cross_arch_mul else min(rem_now * 0.65, 45.0)
                ok_abc, eng_abc = _emit_step_abc_cec_check(
                    gold_m,
                    cand_m,
                    fast_eqs,
                    reset_port=reset_port,
                    reset_active=reset_active,
                    output_masks=masks,
                    work_dir=tdir,
                    timeout=max(5.0, _abc_cap0),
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
                    step_diag_note = f"; abc_cec={eng_abc}"
                    sd = _diagnose_step_mismatches_sim(
                        gold_m, cand_m, fast_eqs,
                        clock_port=clock_port, reset_port=reset_port, reset_active=reset_active, output_masks=masks,
                    )
                    if sd["n_step_ff_mismatches"] or sd["n_po_mismatches"]:
                        rm = [f"{x['reg']}({x['n_bad_bits']}b)" for x in sd["step_ff_mismatches"][:5]]
                        pm = [f"{x['port']}({x['n_bad_bits']}b)" for x in sd["po_mismatches"][:5]]
                        step_diag_note += f"; step_sim_mismatch(ffs={sd['n_step_ff_mismatches']} {rm}, pos={sd['n_po_mismatches']} {pm})"
                else:
                    # Bit-level ABC CEC undecided: first try sound Arisca 1-step mul/MAC cut-substitution
                    # (handles cross-architecture multipliers in ~3-12s), then fall back to word-level Bitwuzla!
                    rem_ar = deadline - time.monotonic()
                    if rem_ar >= 12.0:
                        ok_ar, eng_ar = _try_step_mul_cut_arisca_cec(
                            gold_m=gold_m,
                            cand_m=cand_m,
                            gate_formal_v=gate_formal_v,
                            gate_top=gate_top,
                            eqs=fast_eqs,
                            reset_port=reset_port,
                            reset_active=reset_active,
                            output_masks=masks,
                            work_dir=tdir,
                            timeout=min(rem_ar * 0.70, 75.0),
                            base_eqs=fast_eqs,
                        )
                        if ok_ar:
                            return BijectionOutcome(
                                status="equiv",
                                rule="SEQ_BIJECTION_IND",
                                engine=eng_ar,
                                elapsed_s=round(time.monotonic() - t0, 3),
                                n_gold_ffs=n_g_ffs,
                                n_cand_ffs=len(cand_m.ffs),
                                n_proved_eqs=len(fast_eqs),
                                detail=f"complete base + 1-step Arisca mul-cut CEC bijection ({len(fast_eqs)} eqs)",
                            )
                        if eng_ar == "no_mul_cells" and _cross_arch_mul:
                            # Trivial `* const` (e.g. `* 8`) throttled initial ABC CEC; retry with full budget!
                            rem_retry = deadline - time.monotonic()
                            if rem_retry >= 10.0:
                                ok_r, eng_r = _emit_step_abc_cec_check(
                                    gold_m,
                                    cand_m,
                                    fast_eqs,
                                    reset_port=reset_port,
                                    reset_active=reset_active,
                                    output_masks=masks,
                                    work_dir=tdir,
                                    timeout=min(rem_retry * 0.70, 50.0),
                                )
                                if ok_r:
                                    return BijectionOutcome(
                                        status="equiv",
                                        rule="SEQ_BIJECTION_IND",
                                        engine=eng_r,
                                        elapsed_s=round(time.monotonic() - t0, 3),
                                        n_gold_ffs=n_g_ffs,
                                        n_cand_ffs=len(cand_m.ffs),
                                        n_proved_eqs=len(fast_eqs),
                                        detail=f"complete base + 1-step induction + outputs via ABC CEC ({len(fast_eqs)} eqs)",
                                    )
                                if "refuted" in eng_r:
                                    abc_refuted = True
                                    step_diag_note = f"; abc_cec={eng_r}"
                        elif "refuted" in eng_ar:
                            abc_refuted = True
                            step_diag_note = f"; abc_cec={eng_ar}"
                        elif eng_ar != "no_mul_cells":
                            step_diag_note = f"; mulcut_diag={eng_ar}"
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
                # When NOT cross-arch `*` (e.g. `--against-best` `$mul`-vs-`$mul` or no `*`),
                # run fast 1-step ABC CEC FIRST so any 1-bit bug is pinpointed in ~1s without
                # burning 7-12s on Dual-Rail NI, and give ABC CEC full budget (~45s) instead of
                # throttling it to 10s! On cross-arch `*` (bit-blasted gold vs `$mul` cand),
                # run Dual-Rail NI + 10s ABC CEC + Arisca mul-cut CEC as usual.
                rem_ni = deadline - time.monotonic()
                if rem_ni >= 10.0:
                    try:
                        _mul_re_c = re.compile(r"(?<![/@])\*(?![/=])")
                        _cand_mul = bool(_mul_re_c.search(gate_formal_v.read_text(encoding="utf-8", errors="ignore")))
                        _gold_mul = bool(_mul_re_c.search(gold_formal_v.read_text(encoding="utf-8", errors="ignore")))
                        _cross_arch_mul = _cand_mul and not _gold_mul
                    except OSError:
                        _cross_arch_mul = False
                    req_c_x = _unreset_sidecond_names(base_clean, base_unreset, gold_m, cand_m, "C")
                    req_g_x = _unreset_sidecond_names(base_clean, base_unreset, gold_m, cand_m, "G")
                    if (req_c_x is not None or req_g_x is not None) and rem_ni >= 8.0:
                        _l1_cap = min(rem_ni * 0.15, 6.0) if _cross_arch_mul else min(rem_ni * 0.65, 50.0)
                        ok_l1, eng_l1 = _emit_step_abc_cec_check(
                            gold_m,
                            cand_m,
                            fast_eqs,
                            reset_port=reset_port,
                            reset_active=reset_active,
                            output_masks=masks,
                            work_dir=tdir,
                            timeout=max(5.0, _l1_cap),
                            base_eqs=base_clean,
                        )
                        if not ok_l1 and "refuted" not in eng_l1:
                            rem_ar2 = deadline - time.monotonic()
                            if rem_ar2 >= 12.0:
                                ok_l1, eng_l1 = _try_step_mul_cut_arisca_cec(
                                    gold_m=gold_m,
                                    cand_m=cand_m,
                                    gate_formal_v=gate_formal_v,
                                    gate_top=gate_top,
                                    eqs=fast_eqs,
                                    reset_port=reset_port,
                                    reset_active=reset_active,
                                    output_masks=masks,
                                    work_dir=tdir,
                                    timeout=min(max(30.0, rem_ar2 - 26.0), 85.0),
                                    base_eqs=base_clean,
                                )
                                if not ok_l1 and eng_l1 == "no_mul_cells" and _cross_arch_mul:
                                    # Trivial `* const` (e.g. `* 8`) throttled initial ABC CEC; retry with full budget!
                                    rem_r2 = deadline - time.monotonic()
                                    if rem_r2 >= 10.0:
                                        ok_l1, eng_l1 = _emit_step_abc_cec_check(
                                            gold_m,
                                            cand_m,
                                            fast_eqs,
                                            reset_port=reset_port,
                                            reset_active=reset_active,
                                            output_masks=masks,
                                            work_dir=tdir,
                                            timeout=min(max(18.0, rem_r2 - 22.0), 50.0),
                                            base_eqs=base_clean,
                                        )
                        dr_fail_note = ""
                        if ok_l1:
                            # 1-step equivalence is ALREADY formally proved!
                            # Compute candidate's unreset NI FF names whenever `req_c_x` is well-defined
                            # (injective 1-to-1 on `base_unreset` and disjoint from `base_clean`).
                            cand_ni_out: list[str] | None = (
                                sorted({nm for nms in req_c_x for nm in nms if not nm.startswith("$")})
                                if req_c_x is not None
                                else None
                            )
                            # Sound LCF NI Propagation: if `gold` ALREADY carries a certified reset-NI set
                            # covering every FF in `req_g_x` AND `req_c_x` is a 1-to-1 bijection on `base_unreset`,
                            # then `gold ≡_1step cand` + `NI(gold, U_gold)` immediately implies `gold ≡_1reset cand`
                            # AND propagates `NI(cand, U_cand)` in 0.00s!
                            if certified_gold_ni_ffs and req_g_x is not None and req_c_x is not None:
                                g_ni_set = set(certified_gold_ni_ffs)
                                if all(any(nm in g_ni_set for nm in nms) for nms in req_g_x):
                                    return BijectionOutcome(
                                        status="equiv",
                                        rule="SEQ_NONINTERF_STEP",
                                        engine=f"{eng_l1}+certified_ni_prop",
                                        elapsed_s=round(time.monotonic() - t0, 3),
                                        n_gold_ffs=n_g_ffs,
                                        n_cand_ffs=len(cand_m.ffs),
                                        n_proved_eqs=len(fast_eqs),
                                        detail=f"certified reset NI propagation + 1-step ABC CEC ({len(base_clean)} ctrl + {len(base_unreset)} unreset FFs)",
                                        certified_cand_ni_ffs=cand_ni_out,
                                    )
                            # Otherwise prove fresh Dual-Rail NI via `rIC3`: try fast X-Barrier on `cand` first
                            # (skipping slow uncut fallback while `dr_gold` X-Barrier is still available!),
                            # then `dr_gold`, then `dr_cand` uncut only if both X-Barriers missed.
                            ok_dr = False
                            eng_dr = "dr_skip"
                            rem_dr = deadline - time.monotonic()
                            if req_c_x is not None:
                                dr_c_t = max(20.0, min(32.0, rem_dr * (0.90 if req_g_x is None else 0.55)))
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
                                    timeout=dr_c_t,
                                    required_x_ff_names=req_c_x,
                                    allow_uncut=(req_g_x is None),
                                )
                            if ok_dr:
                                return BijectionOutcome(
                                    status="equiv",
                                    rule="SEQ_NONINTERF_STEP",
                                    engine=f"{eng_l1}+{eng_dr}",
                                    elapsed_s=round(time.monotonic() - t0, 3),
                                    n_gold_ffs=n_g_ffs,
                                    n_cand_ffs=len(cand_m.ffs),
                                    n_proved_eqs=len(fast_eqs),
                                    detail=f"dual-rail reset NI + 1-step ABC CEC ({len(base_clean)} ctrl + {len(base_unreset)} unreset FFs)",
                                    certified_cand_ni_ffs=cand_ni_out,
                                )
                            dr_fail_note = f"; dr_cand={eng_dr}"
                            rem_g = deadline - time.monotonic()
                            if req_g_x is not None:
                                dr_g_t = max(26.0, min(38.0, rem_g))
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
                                    timeout=dr_g_t,
                                    required_x_ff_names=req_g_x,
                                    allow_uncut=True,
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
                                        certified_cand_ni_ffs=cand_ni_out,
                                    )
                                dr_fail_note += f"; dr_gold={eng_dr_g}"
                            # Last resort: if `dr_cand` xbarrier hit SAT and `dr_gold` also failed, try `dr_cand` uncut
                            rem_u = deadline - time.monotonic()
                            if req_c_x is not None and req_g_x is not None and eng_dr == "dualrail_xbarrier_sat" and rem_u >= 10.0:
                                ok_du, eng_du = _prove_dualrail_reset_noninterference(
                                    gate_formal_v=gate_formal_v,
                                    gate_top=gate_top,
                                    gold_m=gold_m,
                                    cand_m=cand_m,
                                    full_rel=fast_eqs,
                                    clock_port=clock_port,
                                    reset_port=reset_port,
                                    reset_active=reset_active,
                                    output_masks=masks,
                                    work_dir=tdir / "dr_cand_uncut",
                                    timeout=min(28.0, rem_u),
                                    required_x_ff_names=req_c_x,
                                    allow_uncut=True,
                                )
                                if ok_du:
                                    return BijectionOutcome(
                                        status="equiv",
                                        rule="SEQ_NONINTERF_STEP",
                                        engine=f"{eng_l1}+{eng_du}",
                                        elapsed_s=round(time.monotonic() - t0, 3),
                                        n_gold_ffs=n_g_ffs,
                                        n_cand_ffs=len(cand_m.ffs),
                                        n_proved_eqs=len(fast_eqs),
                                        detail=f"dual-rail reset NI + 1-step ABC CEC ({len(base_clean)} ctrl + {len(base_unreset)} unreset FFs)",
                                        certified_cand_ni_ffs=cand_ni_out,
                                    )
                                dr_fail_note += f"; dr_cand_uncut={eng_du}"
                        if "refuted" in eng_l1:
                            abc_refuted = True
                            step_diag_note = f"; abc_cec={eng_l1}"
                            sd = _diagnose_step_mismatches_sim(
                                gold_m, cand_m, fast_eqs,
                                clock_port=clock_port, reset_port=reset_port, reset_active=reset_active, output_masks=masks,
                            )
                            if sd["n_step_ff_mismatches"] or sd["n_po_mismatches"]:
                                rm = [f"{x['reg']}({x['n_bad_bits']}b)" for x in sd["step_ff_mismatches"][:5]]
                                pm = [f"{x['port']}({x['n_bad_bits']}b)" for x in sd["po_mismatches"][:5]]
                                step_diag_note += f"; step_sim_mismatch(ffs={sd['n_step_ff_mismatches']} {rm}, pos={sd['n_po_mismatches']} {pm})"
                        elif eng_l1 != "no_mul_cells":
                            step_diag_note = f"; step_diag={eng_l1}{dr_fail_note}"

            # Fast-return on refuted mega-circuits (`>= 400` FFs): a complete state map was ALREADY
            # refuted by 1-step ABC CEC with exact failing register/PO labels — do NOT burn 100+s
            # in Chockler SAT pruning or redundant Case 2b checks!
            if abc_refuted and n_g_ffs >= 400 and len(covered_g) >= int(0.95 * n_g_ffs):
                unm_note = ""
                if len(matched_g) < n_g_ffs or len(matched_c) < len(cand_m.ffs):
                    ug = [gold_m.ffs[i].names[0] for i in range(n_g_ffs) if i not in matched_g][:10]
                    uc = [cand_m.ffs[i].names[0] for i in range(len(cand_m.ffs)) if i not in matched_c][:10]
                    unm_note = f"; unmatched_gold={ug}, unmatched_cand={uc}"
                return BijectionOutcome(
                    status="unknown",
                    rule="none",
                    engine="bijection_step_refuted",
                    elapsed_s=round(time.monotonic() - t0, 3),
                    n_gold_ffs=n_g_ffs,
                    n_cand_ffs=len(cand_m.ffs),
                    n_proved_eqs=0,
                    detail=f"matched={len(matched_g)}/{n_g_ffs}, base={len(base_clean)}, unreset={len(base_unreset)}{unm_note}{step_diag_note}",
                )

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
