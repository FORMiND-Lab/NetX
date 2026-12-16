"""General 0-token structural word-level DAG lifter (`netx.seq.wordlift`).

100% benchmark-agnostic, bit-exact structural lifting for large sequential netlists:
  1. 2D Register Arrays: lockstep lane alignment (aligned to PI/PO buses when
     1-to-1), symbolically verified read-port replacement (`arr[raddr]`), and
     SAT-certified 1-line write-enable / write-address decoding.
  2. Acyclic Ripple-Carry Adder Chains (`extract_fa; opt_clean`): chains direct
     and alternating-polarity (`X -> NOT -> cin`) `$fa` carries, 64-lane
     simulation-verified and pruned strictly acyclic.
  3. Kahn Ready-Frontier Cost-Guided Word Vectorization:
     - Aligned & semi-aligned word MUXes (`sel ? hi : lo`)
     - Aligned gated vector masks (`en ? vec : 0`, `en ? all1 : vec`)
     - Vector-vector bitwise ops with combinational 1-hot OR-mux and De Morgan
       AND-of-OR-mask collapsing (proved via persistent CaDiCaL SAT!)
     - Strict AST cost gate (`vec_cost < scalar_cost`) -> zero concat/select bloat.
  4. Strictly-Monotone Private-Cone Comparator/Reduction Folding (`fo == 1` only:
     `vec[hi:lo] == K`, `!= K`, `|vec[hi:lo]`, `&vec[hi:lo]`, `(a ^ b) == 0 -> a == b`)
     and Dead-Wire Elimination (DCE).

Emits a bit-exact word-level Verilog scaffold (`prelift.v`) together with its exact
1-to-1 gold Q-netname state map (`prelift_state_map.json`) so large-circuit LLM
agents start from a compact, formally-provable word-level view instead of wasting
budget transcribing flat 2-input gates.
"""

from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import dataclass
import json
from pathlib import Path
import random
import re
import tempfile
import time
from typing import Any

from pysat.solvers import Solver

from netx.loca.cones import (
    COMB_GATES,
    FF_TYPES,
    _extract_direct_enable_mux,
    _fanin_cone,
    _gate_inputs,
    _group_flip_flops,
)
from netx.loca.resources import resolve_tool, run_safe
from netx.providers.rtl_cost import sequential_source_cost
from netx.seq.analyze import FFNode, _detect_register_arrays

_M64 = (1 << 64) - 1
_WIRE_ID_RE = re.compile(r"\b(?:v\d+|w\d+|add_\d+|arr\d+_rp\d+)\b")


@dataclass
class WordLiftResult:
    ok: bool
    prelift_v_path: str | None = None
    state_map_path: str | None = None
    elapsed_s: float = 0.0
    lines: int = 0
    rtl_cost: int = 0
    c_ops: int = 0
    c_state: int = 0
    n_arrays: int = 0
    n_read_ports: int = 0
    n_decoded_writes: int = 0
    n_adders: int = 0
    n_vector_wires: int = 0
    state_map_entries: int = 0
    error: str | None = None


def _all1_lit(w: int) -> str:
    return f"{w}'h{(1 << w) - 1:x}"


def _const_lit(val: int, w: int) -> str:
    return f"{w}'d0" if val == 0 else f"{w}'h{val:x}"


def _eval_pure_u64(
    topo_sub: list[int],
    driver_of: dict[int, dict],
    env: dict[int, int],
) -> dict[int, int]:
    m = _M64
    vals = dict(env)
    for b in topo_sub:
        c = driver_of[b]
        ct = c["type"]
        inps = _gate_inputs(c)
        a = 0 if inps[0] in ("0", "x", "z") else (m if inps[0] == "1" else vals.get(inps[0], 0))
        if ct == "$_BUF_":
            vals[b] = a
        elif ct == "$_NOT_":
            vals[b] = a ^ m
        else:
            bv = 0 if inps[1] in ("0", "x", "z") else (m if inps[1] == "1" else vals.get(inps[1], 0))
            if ct == "$_AND_":
                vals[b] = a & bv
            elif ct == "$_NAND_":
                vals[b] = (a & bv) ^ m
            elif ct == "$_OR_":
                vals[b] = a | bv
            elif ct == "$_NOR_":
                vals[b] = (a | bv) ^ m
            elif ct == "$_XOR_":
                vals[b] = a ^ bv
            elif ct == "$_XNOR_":
                vals[b] = (a ^ bv) ^ m
            elif ct == "$_ANDNOT_":
                vals[b] = a & (bv ^ m)
            elif ct == "$_ORNOT_":
                vals[b] = a | (bv ^ m)
            elif ct == "$_MUX_":
                sv = 0 if inps[2] in ("0", "x", "z") else (m if inps[2] == "1" else vals.get(inps[2], 0))
                vals[b] = (sv & bv) | ((sv ^ m) & a)
            elif ct == "$_NMUX_":
                sv = 0 if inps[2] in ("0", "x", "z") else (m if inps[2] == "1" else vals.get(inps[2], 0))
                vals[b] = ((sv & bv) | ((sv ^ m) & a)) ^ m
    return vals


class _CombSatOracle:
    """Lazy persistent CaDiCaL SAT oracle over combinational logic (PIs & FF Qs unconstrained)."""

    def __init__(self, driver_of: dict[int, dict], fa_by_out: dict[int, tuple[dict, str]]):
        self.driver_of = driver_of
        self.fa_by_out = fa_by_out
        self.solver = Solver(name="cadical195")
        self.var_of: dict[int, int] = {}
        self.encoded: set[int] = set()
        self.next_var = 1
        self.cache_disjoint: dict[tuple[tuple[int, bool], tuple[int, bool]], bool] = {}
        self.cache_cover: dict[tuple[tuple[int, bool], tuple[int, bool]], bool] = {}
        self.const1 = self._new_var()
        self.solver.add_clause([self.const1])

    def close(self) -> None:
        self.solver.delete()

    def _new_var(self) -> int:
        v = self.next_var
        self.next_var += 1
        return v

    def _lit(self, b: int | str, inv: bool = False) -> int:
        if b in ("0", "x", "z"):
            return self.const1 if inv else -self.const1
        if b == "1":
            return -self.const1 if inv else self.const1
        assert isinstance(b, int)
        v = self.var_of.get(b)
        if v is None:
            v = self._new_var()
            self.var_of[b] = v
        return -v if inv else v

    def _add_and(self, y: int, a: int, b: int) -> None:
        self.solver.add_clause([-y, a])
        self.solver.add_clause([-y, b])
        self.solver.add_clause([y, -a, -b])

    def _add_or(self, y: int, a: int, b: int) -> None:
        self.solver.add_clause([y, -a])
        self.solver.add_clause([y, -b])
        self.solver.add_clause([-y, a, b])

    def _add_xor(self, y: int, a: int, b: int) -> None:
        self.solver.add_clause([-y, -a, -b])
        self.solver.add_clause([-y, a, b])
        self.solver.add_clause([y, -a, b])
        self.solver.add_clause([y, a, -b])

    def _add_mux(self, y: int, s: int, hi: int, lo: int) -> None:
        self.solver.add_clause([-s, -hi, y])
        self.solver.add_clause([-s, hi, -y])
        self.solver.add_clause([s, -lo, y])
        self.solver.add_clause([s, lo, -y])

    def ensure_cone(self, root: int) -> None:
        if root in self.encoded:
            return
        stk = [root]
        while stk:
            b = stk.pop()
            if b in self.encoded:
                continue
            self.encoded.add(b)
            if b in self.driver_of:
                c = self.driver_of[b]
                ct = c["type"]
                inps = _gate_inputs(c)
                for x in inps:
                    if isinstance(x, int) and x not in self.encoded:
                        stk.append(x)
                y = self._lit(b)
                a = self._lit(inps[0])
                if ct == "$_BUF_":
                    self.solver.add_clause([-y, a])
                    self.solver.add_clause([y, -a])
                elif ct == "$_NOT_":
                    self.solver.add_clause([-y, -a])
                    self.solver.add_clause([y, a])
                else:
                    bv = self._lit(inps[1])
                    if ct == "$_AND_":
                        self._add_and(y, a, bv)
                    elif ct == "$_NAND_":
                        self._add_and(-y, a, bv)
                    elif ct == "$_OR_":
                        self._add_or(y, a, bv)
                    elif ct == "$_NOR_":
                        self._add_or(-y, a, bv)
                    elif ct == "$_XOR_":
                        self._add_xor(y, a, bv)
                    elif ct == "$_XNOR_":
                        self._add_xor(-y, a, bv)
                    elif ct == "$_ANDNOT_":
                        self._add_and(y, a, -bv)
                    elif ct == "$_ORNOT_":
                        self._add_or(y, a, -bv)
                    elif ct == "$_MUX_":
                        self._add_mux(y, self._lit(inps[2]), bv, a)
                    elif ct == "$_NMUX_":
                        self._add_mux(-y, self._lit(inps[2]), bv, a)
            elif b in self.fa_by_out:
                fc, _ = self.fa_by_out[b]
                for k in ("A", "B", "C"):
                    x = fc[k]
                    if isinstance(x, int) and x not in self.encoded:
                        stk.append(x)
                a, bv, cv = self._lit(fc["A"]), self._lit(fc["B"]), self._lit(fc["C"])
                if isinstance(fc["Y"], int):
                    self.encoded.add(fc["Y"])
                    t = self._new_var()
                    self._add_xor(t, a, bv)
                    self._add_xor(self._lit(fc["Y"]), t, cv)
                if isinstance(fc["X"], int):
                    self.encoded.add(fc["X"])
                    ab, ac, bc, ab_ac = (
                        self._new_var(),
                        self._new_var(),
                        self._new_var(),
                        self._new_var(),
                    )
                    self._add_and(ab, a, bv)
                    self._add_and(ac, a, cv)
                    self._add_and(bc, bv, cv)
                    self._add_or(ab_ac, ab, ac)
                    self._add_or(self._lit(fc["X"]), ab_ac, bc)

    def are_disjoint(self, e1: tuple[int, bool], e2: tuple[int, bool]) -> bool:
        if e1[0] == e2[0]:
            return e1[1] != e2[1]
        key = (e1, e2) if e1 < e2 else (e2, e1)
        if key in self.cache_disjoint:
            return self.cache_disjoint[key]
        self.ensure_cone(e1[0])
        self.ensure_cone(e2[0])
        res = not self.solver.solve(assumptions=[self._lit(e1[0], e1[1]), self._lit(e2[0], e2[1])])
        self.cache_disjoint[key] = res
        return res

    def are_complementary(self, e1: tuple[int, bool], e2: tuple[int, bool]) -> bool:
        if not self.are_disjoint(e1, e2):
            return False
        key = (e1, e2) if e1 < e2 else (e2, e1)
        if key in self.cache_cover:
            return self.cache_cover[key]
        self.ensure_cone(e1[0])
        self.ensure_cone(e2[0])
        res = not self.solver.solve(
            assumptions=[self._lit(e1[0], not e1[1]), self._lit(e2[0], not e2[1])]
        )
        self.cache_cover[key] = res
        return res

    def check_bit_equiv_conj(
        self, target_bit: int, target_inv: bool, conj_lits: list[tuple[int, bool]]
    ) -> bool:
        """Return True iff `(target_bit ^ target_inv) == AND(conj_lits)` combinationally."""
        self.ensure_cone(target_bit)
        for b, _ in conj_lits:
            self.ensure_cone(b)
        t_lit = self._lit(target_bit, target_inv)
        c_lits = [self._lit(b, inv) for b, inv in conj_lits]
        if self.solver.solve(assumptions=c_lits + [-t_lit]):
            return False
        for cl in c_lits:
            if self.solver.solve(assumptions=[t_lit, -cl]):
                return False
        return True


def _pub_bit_names(mod: dict[str, Any]) -> dict[int, str]:
    """Map each bit ID to a collision-free public netname (matching `bijection.py`).

    Prefers explicit FF cell `.Q` port aliases when present (e.g. `g9578.Q`, `c_19375_fe3.Q`)
    because buffer/self-loop merging in `opt_clean` can alias `.D` and `.Q` wires onto the same
    bit ID and break lexicographic wire-name matching against `gold_formal.v`.
    """
    out: dict[int, tuple[tuple[int, int, int, str], str]] = {}
    for wn, wi in mod.get("netnames", {}).items():
        if wi.get("hide_name"):
            continue
        cn = wn.lstrip("\\")
        bits = wi["bits"]
        w = len(bits)
        for i, b in enumerate(bits):
            if isinstance(b, int):
                nm = cn if w == 1 else f"{cn}[{i}]"
                is_q_port = 0 if nm.endswith(".Q") else 1
                key = (is_q_port, 1 if any(ch in cn for ch in ".$/\\") else 0, len(nm), nm)
                if b not in out or key < out[b][0]:
                    out[b] = (key, nm)
    return {b: nm for b, (_, nm) in out.items()}


def wordlift_netlist(
    netlist_path: str | Path,
    *,
    top: str,
    cand_top: str,
    out_v: str | Path,
    out_state_map: str | Path,
    clock_port: str,
    reset_port: str | None = None,
    reset_active: int | None = None,
    cells_path: str | Path | None = None,
    converted_json_path: str | Path | None = None,
    timeout_s: float = 90.0,
) -> WordLiftResult:
    """Lift a flattened sequential netlist to a bit-exact word-level Verilog scaffold."""
    t0 = time.monotonic()
    netlist_p = Path(netlist_path).resolve()
    out_v_p = Path(out_v).resolve()
    out_sm_p = Path(out_state_map).resolve()
    cells_p = Path(cells_path).resolve() if cells_path else None
    conv_src = Path(converted_json_path).resolve() if converted_json_path else None

    yosys = resolve_tool("yosys")
    iverilog = resolve_tool("iverilog")

    try:
        with tempfile.TemporaryDirectory(prefix="netx-wl-") as td:
            tdir = Path(td)
            conv_j = tdir / "conv.json"
            fa_j = tdir / "fa.json"
            if conv_src is not None and conv_src.is_file():
                # Fast path (~2-4s): reuse Stage-A converted.json directly!
                ys = f"read_json {conv_src}; extract_fa; opt_clean; write_json {fa_j}"
                r = run_safe([yosys, "-q", "-p", ys], cwd=tdir, timeout=min(60.0, timeout_s), mem_limit_mb=4096.0)
                if r.returncode != 0 or not fa_j.is_file():
                    return WordLiftResult(ok=False, elapsed_s=round(time.monotonic() - t0, 2), error=f"extract_fa failed: {r.output[-300:]}")
                mod_c = json.loads(conv_src.read_text(encoding="utf-8"))["modules"][top]
            else:
                reads = (f"read_verilog -sv {cells_p}; " if cells_p and cells_p.is_file() else "") + f"read_verilog -sv {netlist_p};"
                ys = (
                    f"{reads} hierarchy -check -top {top}; "
                    "proc; flatten -noscopeinfo; opt_expr; opt_clean; opt_dff -keepdc; "
                    "dfflegalize -cell $_DFF_P_ 01 -cell $_DFF_N_ 01 "
                    "-cell $_DFF_PP0_ 01 -cell $_DFF_PP1_ 01 "
                    "-cell $_DFF_PN0_ 01 -cell $_DFF_PN1_ 01; "
                    "techmap; opt_expr; opt_clean; opt_dff -keepdc; "
                    "abc -g AND,OR,XOR,ANDNOT,ORNOT,MUX; opt_clean; opt_dff -keepdc; "
                    "dfflegalize -cell $_DFF_P_ 01 -cell $_DFF_N_ 01 "
                    "-cell $_DFF_PP0_ 01 -cell $_DFF_PP1_ 01 "
                    "-cell $_DFF_PN0_ 01 -cell $_DFF_PN1_ 01; "
                    f"opt_clean; write_json {conv_j}; extract_fa; opt_clean; write_json {fa_j}"
                )
                r = run_safe([yosys, "-q", "-p", ys], cwd=tdir, timeout=timeout_s, mem_limit_mb=4096.0)
                if r.returncode != 0 or not fa_j.is_file():
                    return WordLiftResult(ok=False, elapsed_s=round(time.monotonic() - t0, 2), error=f"yosys prep failed: {r.output[-300:]}")
                mod_c = json.loads(conv_j.read_text(encoding="utf-8"))["modules"][top]
            mod = json.loads(fa_j.read_text(encoding="utf-8"))["modules"][top]
    except Exception as exc:
        return WordLiftResult(ok=False, elapsed_s=round(time.monotonic() - t0, 2), error=str(exc)[:200])

    pub_fa = _pub_bit_names(mod)
    pub_c = _pub_bit_names(mod_c)

    # Preserve explicit power-on `.INIT` attributes on FFs
    bit_init: dict[int, str] = {}
    for winfo in mod.get("netnames", {}).values():
        iv = winfo.get("attributes", {}).get("init", "")
        if iv:
            for b, ch in zip(winfo["bits"], reversed(iv)):
                if isinstance(b, int) and ch in "01":
                    bit_init[b] = ch

    pi_bits: set[int] = set()
    po_bits: set[int] = set()
    bit_to_source: dict[int, tuple[str, int, int]] = {}
    po_bit_info: dict[int, tuple[str, int, int]] = {}
    ports_meta: list[dict[str, Any]] = []
    leaf_name: dict[int, str] = {}

    for pname in sorted(mod["ports"].keys()):
        pinfo = mod["ports"][pname]
        d = pinfo["direction"]
        bits = pinfo["bits"]
        w = len(bits)
        ports_meta.append({"name": pname, "direction": d, "width": w, "bits": bits})
        for i, b in enumerate(bits):
            if isinstance(b, int):
                if d == "input":
                    pi_bits.add(b)
                    bit_to_source[b] = (pname, i, w)
                    leaf_name[b] = pname if w == 1 else f"{pname}[{i}]"
                else:
                    po_bits.add(b)
                    po_bit_info[b] = (pname, i, w)

    driver_of: dict[int, dict] = {}
    fa_by_out: dict[int, tuple[dict, str]] = {}
    fa_cells: list[dict] = []
    ffs: list[FFNode] = []

    for cname, cell in sorted(mod["cells"].items()):
        ct = cell["type"]
        if ct in FF_TYPES:
            c = cell["connections"]
            qb = c["Q"][0]
            r_bit = c["R"][0] if "R" in c and isinstance(c["R"][0], int) else None
            r_act = (1 if ct[7] == "P" else 0) if r_bit is not None else None
            r_val = int(ct[8]) if r_bit is not None else None
            ffs.append(
                FFNode(len(ffs), cname, ct, qb, c["D"][0], c["C"][0], r_bit, r_act, r_val, pub_fa.get(qb, cname.lstrip("\\")))
            )
        elif ct in COMB_GATES:
            y = cell["connections"]["Y"][0]
            if isinstance(y, int):
                driver_of[y] = cell
        elif ct == "$fa":
            c = cell["connections"]
            fa_obj = {
                "id": len(fa_cells),
                "A": c["A"][0],
                "B": c["B"][0],
                "C": c["C"][0],
                "X": c["X"][0],
                "Y": c["Y"][0],
            }
            fa_cells.append(fa_obj)
            if isinstance(fa_obj["X"], int):
                fa_by_out[fa_obj["X"]] = (fa_obj, "X")
            if isinstance(fa_obj["Y"], int):
                fa_by_out[fa_obj["Y"]] = (fa_obj, "Y")

    if not ffs:
        return WordLiftResult(ok=False, elapsed_s=round(time.monotonic() - t0, 2), error="no FFs found")

    # Stage-A register grouping on `conv.json` (pure 2-input + $_MUX_), mapped to `fa.json` by cell_name
    driver_c: dict[int, dict] = {}
    ffs_c: list[FFNode] = []
    pi_c: set[int] = set()
    po_c: set[int] = set()
    b2s_c: dict[int, tuple[str, int, int]] = {}
    po_info_c: dict[int, tuple[str, int, int]] = {}
    for pname in sorted(mod_c["ports"].keys()):
        pinfo = mod_c["ports"][pname]
        bits = pinfo["bits"]
        w = len(bits)
        for i, b in enumerate(bits):
            if isinstance(b, int):
                if pinfo["direction"] == "input":
                    pi_c.add(b)
                    b2s_c[b] = (pname, i, w)
                else:
                    po_c.add(b)
                    po_info_c[b] = (pname, i, w)
    for cname, cell in sorted(mod_c["cells"].items()):
        ct = cell["type"]
        if ct in FF_TYPES:
            c = cell["connections"]
            qb = c["Q"][0]
            r_bit = c["R"][0] if "R" in c and isinstance(c["R"][0], int) else None
            r_act = (1 if ct[7] == "P" else 0) if r_bit is not None else None
            r_val = int(ct[8]) if r_bit is not None else None
            ffs_c.append(FFNode(len(ffs_c), cname, ct, qb, c["D"][0], c["C"][0], r_bit, r_act, r_val, pub_c.get(qb, cname.lstrip("\\"))))
        elif ct in COMB_GATES:
            y = cell["connections"]["Y"][0]
            if isinstance(y, int):
                driver_c[y] = cell
    po_sup_c = {pob: _fanin_cone([pob], driver_c)[1] for pob in po_c}
    groups_c, _, _, _ = _group_flip_flops(ffs_c, driver_c, pi_c, po_c, po_sup_c, pi_bit_info=b2s_c, po_bit_info=po_info_c)

    cname_to_fa_ff = {ff.cell_name: ff.ff_idx for ff in ffs}
    groups: list[dict[str, Any]] = []
    for g in groups_c:
        fa_idxs = [cname_to_fa_ff[ffs_c[i].cell_name] for i in g.ff_indices if ffs_c[i].cell_name in cname_to_fa_ff]
        if not fa_idxs:
            continue
        first_ff = ffs[fa_idxs[0]]
        en_infos = [_extract_direct_enable_mux(ffs[i], driver_of) for i in fa_idxs]
        shared_en = (
            (en_infos[0][0], en_infos[0][1])
            if (en_infos and en_infos[0] is not None and all(e is not None and (e[0], e[1]) == (en_infos[0][0], en_infos[0][1]) for e in en_infos))
            else None
        )
        ge: dict[str, Any] = {
            "group_id": len(groups),
            "name": g.name,
            "ff_indices": fa_idxs,
            "width": len(fa_idxs),
            "clk_bit": first_ff.clk_bit,
            "clk_edge": "P" if first_ff.cell_type[6] == "P" else "N",
            "rst_bit": first_ff.rst_bit,
            "rst_active": first_ff.rst_active,
            "rst_bits": [ffs[i].rst_val for i in fa_idxs],
            "init_bits": [bit_init.get(ffs[i].q_bit, "x") for i in fa_idxs],
            "kind_hint": g.kind_hint,
            "ff_cell_names": [ffs[i].q_name for i in fa_idxs],
        }
        if shared_en is not None:
            ge["en_bit"] = shared_en[0]
            ge["en_active"] = shared_en[1]
            ge["data_in_bits"] = [e[2] for e in en_infos if e is not None]
        groups.append(ge)

    # Align non-array wide registers to direct multi-bit PI buses (e.g. `rg2 <= {flag, p24}`!)
    def _direct_pi_pos(b: int | str) -> tuple[str, int, int] | None:
        cur = b
        for _ in range(3):
            if isinstance(cur, int) and cur in pi_bits and cur in bit_to_source:
                return bit_to_source[cur]
            if isinstance(cur, int) and cur in driver_of and driver_of[cur]["type"] in ("$_BUF_", "$_NOT_"):
                cur = driver_of[cur]["connections"]["A"][0]
            else:
                break
        return None

    def _reorder_group(g: dict[str, Any], perm: list[int]) -> None:
        g["ff_indices"] = [g["ff_indices"][p] for p in perm]
        g["rst_bits"] = [g["rst_bits"][p] for p in perm]
        g["init_bits"] = [g["init_bits"][p] for p in perm]
        g["ff_cell_names"] = [g["ff_cell_names"][p] for p in perm]
        if "data_in_bits" in g:
            g["data_in_bits"] = [g["data_in_bits"][p] for p in perm]

    for g in groups:
        w = g["width"]
        if w < 8:
            continue
        dbits = g["data_in_bits"] if "en_bit" in g else [ffs[i].d_bit for i in g["ff_indices"]]
        pi_hits: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for pos, db in enumerate(dbits):
            info = _direct_pi_pos(db)
            if info is not None and info[2] >= 8:
                pi_hits[info[0]].append((info[1], pos))
        if pi_hits:
            _, pairs = max(pi_hits.items(), key=lambda kv: len(kv[1]))
            if len(pairs) * 2 >= w and len({bi for bi, _ in pairs}) == len(pairs):
                pos_rank = {old_pos: bi for bi, old_pos in pairs}
                perm = sorted(range(w), key=lambda p: (0 if p in pos_rank else 1, pos_rank.get(p, 10**9), p))
                _reorder_group(g, perm)

    for g in groups:
        gw = g["width"]
        for pos, ffi in enumerate(g["ff_indices"]):
            qb = ffs[ffi].q_bit
            bit_to_source[qb] = (g["name"], pos, gw)
            leaf_name[qb] = g["name"] if gw == 1 else f"{g['name']}[{pos}]"

    def _all_inps(b: int) -> list[int | str]:
        if b in driver_of:
            return _gate_inputs(driver_of[b])
        if b in fa_by_out:
            fc = fa_by_out[b][0]
            return [fc["A"], fc["B"], fc["C"]]
        return []

    topo_comb: list[int] = []
    vis_t: set[int] = set()
    all_comb_nodes = set(driver_of.keys()) | set(fa_by_out.keys())
    for rb in sorted(all_comb_nodes):
        if rb in vis_t:
            continue
        stk = [(rb, False)]
        while stk:
            nb, post = stk.pop()
            if post:
                topo_comb.append(nb)
                continue
            if nb in vis_t or nb not in all_comb_nodes:
                continue
            vis_t.add(nb)
            stk.append((nb, True))
            for inp in _all_inps(nb):
                if isinstance(inp, int) and inp in all_comb_nodes and inp not in vis_t:
                    stk.append((inp, False))

    topo_pure_gates = [b for b in topo_comb if b in driver_of]
    sat_oracle = _CombSatOracle(driver_of, fa_by_out)

    n_decoded_writes = 0
    try:
        # === PASS 1: 2D Register Arrays (Bus-Aligned Lanes + Read Ports + SAT Write Decoder) ===
        reg_arrays, arr_member_set = _detect_register_arrays(groups, ffs, driver_of, topo_pure_gates, bit_to_source, leaf_name)
        grp_by_name = {g["name"]: g for g in groups}
        clean_arrays = []
        clean_arr_members: set[str] = set()
        for arr in reg_arrays:
            mgs = [grp_by_name[nm] for nm in arr["member_groups"]]
            g0 = mgs[0]
            if not all(
                g["clk_edge"] == g0["clk_edge"]
                and (g["rst_bit"] is not None) == (g0["rst_bit"] is not None)
                and g["rst_active"] == g0["rst_active"]
                and g.get("data_in_bits") == g0.get("data_in_bits")
                for g in mgs
            ):
                continue
            clean_arrays.append(arr)
            for g in mgs:
                clean_arr_members.add(g["name"])
        reg_arrays = clean_arrays
        arr_member_set = clean_arr_members

        # Build forward adjacency for shallow PO-bus alignment of 2D array lanes
        fwd_gates: dict[int, list[int]] = defaultdict(list)
        for yb, cell in driver_of.items():
            for inp in _gate_inputs(cell):
                if isinstance(inp, int):
                    fwd_gates[inp].append(yb)

        arr_replaced_bits: dict[int, tuple[str, int, int, bool]] = {}
        arr_read_decls: list[tuple[str, int, str]] = []
        arr_write_specs: dict[str, dict] = {}
        rng = random.Random(20261216)

        def _flatten_conj(
            b: int | str, want_inv: bool, stop_at: set[tuple[int, bool]] | None = None, max_depth: int = 14
        ) -> set[tuple[int | str, bool]]:
            out: set[tuple[int | str, bool]] = set()
            stk = [(b, want_inv, 0)]
            seen = set()
            while stk:
                cur, inv, dep = stk.pop()
                if (cur, inv) in seen:
                    continue
                seen.add((cur, inv))
                if (
                    (stop_at and isinstance(cur, int) and (cur, inv) in stop_at)
                    or not isinstance(cur, int)
                    or cur not in driver_of
                    or dep >= max_depth
                ):
                    out.add((cur, inv))
                    continue
                c = driver_of[cur]
                ct = c["type"]
                cc = c["connections"]
                if ct == "$_BUF_":
                    stk.append((cc["A"][0], inv, dep))
                elif ct == "$_NOT_":
                    stk.append((cc["A"][0], not inv, dep))
                elif not inv:
                    if ct == "$_AND_":
                        stk.append((cc["A"][0], False, dep + 1))
                        stk.append((cc["B"][0], False, dep + 1))
                    elif ct == "$_ANDNOT_":
                        stk.append((cc["A"][0], False, dep + 1))
                        stk.append((cc["B"][0], True, dep + 1))
                    elif ct == "$_NOR_":
                        stk.append((cc["A"][0], True, dep + 1))
                        stk.append((cc["B"][0], True, dep + 1))
                    else:
                        out.add((cur, False))
                else:
                    if ct == "$_OR_":
                        stk.append((cc["A"][0], True, dep + 1))
                        stk.append((cc["B"][0], True, dep + 1))
                    elif ct == "$_ORNOT_":
                        stk.append((cc["A"][0], True, dep + 1))
                        stk.append((cc["B"][0], False, dep + 1))
                    elif ct == "$_NAND_":
                        stk.append((cc["A"][0], False, dep + 1))
                        stk.append((cc["B"][0], False, dep + 1))
                    else:
                        out.add((cur, True))
            return out

        for arr in reg_arrays:
            aid = arr["array_id"]
            n_w = arr["n_words"]
            w = arr["width"]
            mgs = [grp_by_name[nm] for nm in arr["member_groups"]]

            # 1a. Read ports
            wmask_of: dict[int, int] = {}
            lmask_of: dict[int, int] = {}
            arr_q_bits: set[int] = set()
            for wi, g in enumerate(mgs):
                for lk, ffi in enumerate(g["ff_indices"]):
                    qb = ffs[ffi].q_bit
                    wmask_of[qb] = 1 << wi
                    lmask_of[qb] = 1 << lk
                    arr_q_bits.add(qb)
            min_rw = max(3, (n_w * 3) // 4)
            for b in topo_pure_gates:
                wm = 0
                lm = 0
                for inp in _gate_inputs(driver_of[b]):
                    if isinstance(inp, int) and inp in wmask_of:
                        wm |= wmask_of[inp]
                        lm |= lmask_of[inp]
                if wm and lm.bit_count() == 1:
                    wmask_of[b] = wm
                    lmask_of[b] = lm
            has_child: set[int] = set()
            for b in topo_pure_gates:
                if b not in wmask_of:
                    continue
                blm = lmask_of[b]
                for inp in _gate_inputs(driver_of[b]):
                    if isinstance(inp, int) and lmask_of.get(inp) == blm and wmask_of.get(inp, 0) < wmask_of[b]:
                        has_child.add(inp)
            rp_cands: dict[frozenset[int], dict[int, int]] = defaultdict(dict)
            for b, wm in wmask_of.items():
                if b in driver_of and b not in has_child and wm.bit_count() >= min_rw:
                    lk = lmask_of[b].bit_length() - 1
                    _, lvs = _fanin_cone([b], driver_of)
                    clvs = frozenset(lv for lv in lvs if lv not in arr_q_bits)
                    if 1 <= len(clvs) <= 7:
                        rp_cands[clvs].setdefault(lk, b)

            verified_rps = []
            for clvs, lmap in sorted(rp_cands.items(), key=lambda kv: (len(kv[0]), -len(kv[1]))):
                if len(lmap) != w:
                    continue
                ctrl_list = sorted(clvs)
                K = len(ctrl_list)
                out_bits = [lmap[k] for k in range(w)]
                t_sub, _ = _fanin_cone(out_bits, driver_of)
                sigs = [[rng.getrandbits(64) for _ in range(w)] for _ in range(n_w)]
                env_base = {ffs[ffi].q_bit: sigs[wi][lk] for wi, g in enumerate(mgs) for lk, ffi in enumerate(g["ff_indices"])}
                sig_lut = []
                for lk in range(w):
                    dl = {sigs[wi][lk]: (wi, False) for wi in range(n_w)}
                    for wi in range(n_w):
                        dl[sigs[wi][lk] ^ _M64] = (wi, True)
                    dl[0] = (-1, False)
                    dl[_M64] = (-2, False)
                    sig_lut.append(dl)
                addr_map = {}
                ok_rp = True
                for aval in range(1 << K):
                    env = dict(env_base)
                    for j, cb in enumerate(ctrl_list):
                        env[cb] = _M64 if ((aval >> j) & 1) else 0
                    ev = _eval_pure_u64(t_sub, driver_of, env)
                    lane_res = [sig_lut[lk].get(ev[out_bits[lk]]) for lk in range(w)]
                    if any(r is None for r in lane_res) or len(set(lane_res)) != 1:
                        ok_rp = False
                        break
                    addr_map[aval] = lane_res[0]
                if ok_rp:
                    verified_rps.append((ctrl_list, out_bits, addr_map))

            # Align 2D array's `w` bit lanes to any matching `w`-bit PO driven directly by a read port!
            lane_perm: list[int] | None = None
            for _, ob, _ in verified_rps:
                po_votes: dict[str, dict[int, int]] = defaultdict(dict)  # po_name -> {old_lk: po_bit_idx}
                for lk, b0 in enumerate(ob):
                    # Shallow forward walk (depth <= 3) through NOT/BUF/MUX/AND/OR to same-width PO
                    q_po = deque([(b0, 0)])
                    seen_po = {b0}
                    hits_lk: dict[str, set[int]] = defaultdict(set)
                    while q_po:
                        nb, dep = q_po.popleft()
                        if nb in po_bit_info:
                            pn, pbi, pw = po_bit_info[nb]
                            if pw == w:
                                hits_lk[pn].add(pbi)
                        if dep >= 3:
                            continue
                        for ch in fwd_gates.get(nb, ()):
                            if ch not in seen_po:
                                seen_po.add(ch)
                                q_po.append((ch, dep + 1))
                    for pn, pset in hits_lk.items():
                        if len(pset) == 1:
                            po_votes[pn][lk] = next(iter(pset))
                for pn, l2p in sorted(po_votes.items(), key=lambda kv: -len(kv[1])):
                    if len(l2p) == w and len(set(l2p.values())) == w:
                        lane_perm = [0] * w
                        for old_lk, new_lk in l2p.items():
                            lane_perm[new_lk] = old_lk
                        break
                if lane_perm is not None:
                    break

            if lane_perm is not None:
                for g in mgs:
                    _reorder_group(g, lane_perm)
                verified_rps = [(cl, [ob[p] for p in lane_perm], am) for cl, ob, am in verified_rps]
                for g in mgs:
                    for pos, ffi in enumerate(g["ff_indices"]):
                        qb = ffs[ffi].q_bit
                        bit_to_source[qb] = (g["name"], pos, w)
                        leaf_name[qb] = f"{g['name']}[{pos}]"

            if verified_rps:
                _, _, am0 = verified_rps[0]
                non_const = [(av, wi) for av, (wi, _inv) in sorted(am0.items()) if wi >= 0]
                if len(non_const) == n_w and len({wi for _, wi in non_const}) == n_w:
                    mgs = [mgs[wi] for _, wi in non_const]
                    old_to_new = {wi: new_i for new_i, (_, wi) in enumerate(non_const)}
                    arr["member_groups"] = [g["name"] for g in mgs]
                    verified_rps = [
                        (cl, ob, {av: (old_to_new[wi] if wi >= 0 else wi, inv) for av, (wi, inv) in am.items()})
                        for cl, ob, am in verified_rps
                    ]

            seen_rp_outs: set[frozenset[int]] = set()
            for rpi, (cl, ob, am) in enumerate(verified_rps):
                oset = frozenset(ob)
                if oset in seen_rp_outs:
                    continue
                seen_rp_outs.add(oset)
                rp_name = f"{aid}_rp{rpi}"
                K = len(cl)
                invs = {inv for wi, inv in am.values() if wi >= 0}
                if len(invs) > 1:
                    continue
                inv_all = bool(invs and next(iter(invs)))
                rhs = None
                a_expr = "{" + ", ".join(leaf_name[cb] for cb in reversed(cl)) + "}"
                if all(am.get(i) == (i, inv_all) for i in range(n_w)) and len(am) == n_w:
                    rhs = f"{'~' if inv_all else ''}{aid}[{a_expr}]"
                elif (
                    n_w == (1 << K) - 1
                    and am.get(0) in ((-1, False), (-2, False))
                    and all(am.get(i) == (i - 1, inv_all) for i in range(1, 1 << K))
                ):
                    c_lit = f"{w}'d0" if am[0][0] == -1 else _all1_lit(w)
                    rhs = f"({a_expr} == {K}'d0) ? {c_lit} : {'~' if inv_all else ''}{aid}[{a_expr} - {K}'d1]"
                elif n_w == (1 << K) - 1 and len([av for av, (wi, _) in am.items() if wi < 0]) == 1:
                    c_av, (c_kind, _) = next((av, v) for av, v in am.items() if v[0] < 0)
                    c_lit = f"{w}'d0" if c_kind == -1 else _all1_lit(w)
                    perm_lits = []
                    used_j = set()
                    for bpos in range(K):
                        hit = None
                        for j in range(K):
                            if j in used_j:
                                continue
                            ok_pos = all(
                                (((av >> j) & 1) == (((wi + 1) >> bpos) & 1))
                                for av, (wi, _) in am.items()
                                if wi >= 0
                            ) and (((c_av >> j) & 1) == 0)
                            ok_neg = all(
                                (((av >> j) & 1) != (((wi + 1) >> bpos) & 1))
                                for av, (wi, _) in am.items()
                                if wi >= 0
                            ) and (((c_av >> j) & 1) == 1)
                            if ok_pos:
                                hit = (j, False)
                                break
                            if ok_neg:
                                hit = (j, True)
                                break
                        if hit is not None:
                            used_j.add(hit[0])
                            perm_lits.append(hit)
                    if len(perm_lits) == K:
                        a_terms = [
                            (f"~{leaf_name[cl[j]]}" if iv else leaf_name[cl[j]])
                            for j, iv in reversed(perm_lits)
                        ]
                        a_clean = "{" + ", ".join(a_terms) + "}"
                        rhs = f"({a_clean} == {K}'d0) ? {c_lit} : {'~' if inv_all else ''}{aid}[{a_clean} - {K}'d1]"
                if rhs is not None:
                    arr_read_decls.append((rp_name, w, rhs))
                    for lk, b in enumerate(ob):
                        arr_replaced_bits[b] = (rp_name, lk, w, False)

            # 1b. SAT-certified exact 1-line write decoder
            en_bits = [int(g["en_bit"]) for g in mgs]
            en_acts = [int(g["en_active"]) for g in mgs]
            arr_write_specs[aid] = {"mgs": mgs, "en_bits": en_bits, "en_acts": en_acts, "decoded": None}
            if n_w >= 4:
                node_pol_cnt: Counter[tuple[int, bool]] = Counter()
                for eb, act in zip(en_bits, en_acts):
                    stk = [(eb, act == 0, 0)]
                    seen_l = set()
                    while stk:
                        cur, inv, d = stk.pop()
                        if (cur, inv) in seen_l or not isinstance(cur, int):
                            continue
                        seen_l.add((cur, inv))
                        node_pol_cnt[(cur, inv)] += 1
                        if cur not in driver_of or d >= 8:
                            continue
                        c = driver_of[cur]
                        ct = c["type"]
                        cc = c["connections"]
                        if ct == "$_BUF_":
                            stk.append((cc["A"][0], inv, d))
                        elif ct == "$_NOT_":
                            stk.append((cc["A"][0], not inv, d))
                        elif not inv:
                            if ct == "$_AND_":
                                stk.append((cc["A"][0], False, d + 1))
                                stk.append((cc["B"][0], False, d + 1))
                            elif ct == "$_ANDNOT_":
                                stk.append((cc["A"][0], False, d + 1))
                                stk.append((cc["B"][0], True, d + 1))
                            elif ct == "$_NOR_":
                                stk.append((cc["A"][0], True, d + 1))
                                stk.append((cc["B"][0], True, d + 1))
                        else:
                            if ct == "$_OR_":
                                stk.append((cc["A"][0], True, d + 1))
                                stk.append((cc["B"][0], True, d + 1))
                            elif ct == "$_ORNOT_":
                                stk.append((cc["A"][0], True, d + 1))
                                stk.append((cc["B"][0], False, d + 1))
                            elif ct == "$_NAND_":
                                stk.append((cc["A"][0], False, d + 1))
                                stk.append((cc["B"][0], False, d + 1))
                shared_we_stops = {k for k, cnt in node_pol_cnt.items() if cnt >= (n_w * 3) // 4}
                conj_list = [
                    _flatten_conj(eb, act == 0, stop_at=shared_we_stops, max_depth=14)
                    for eb, act in zip(en_bits, en_acts)
                ]
                var_pols: dict[int, set[bool]] = defaultdict(set)
                var_cnt: Counter[int] = Counter()
                for cs in conj_list:
                    seen_v = set()
                    for b, inv in cs:
                        if isinstance(b, int):
                            var_pols[b].add(inv)
                            if b not in seen_v:
                                seen_v.add(b)
                                var_cnt[b] += 1
                addr_vars = sorted(b for b, cnt in var_cnt.items() if cnt == n_w and len(var_pols[b]) == 2)
                Ka = len(addr_vars)
                if 1 <= Ka <= 6 and (1 << Ka) >= n_w:
                    addr_set = set(addr_vars)
                    w_codes = []
                    for cs in conj_list:
                        pm = {b: (0 if inv else 1) for b, inv in cs if b in addr_set}
                        w_codes.append(sum((pm[addr_vars[bk]] << bk) for bk in range(Ka)))
                    if len(set(w_codes)) == n_w:
                        offset = 1 if n_w == (1 << Ka) - 1 else 0
                        perm_w = []
                        used_bk = set()
                        for bpos in range(Ka):
                            hit = None
                            for bk in range(Ka):
                                if bk in used_bk:
                                    continue
                                if all((((w_codes[wi] >> bk) & 1) == (((wi + offset) >> bpos) & 1)) for wi in range(n_w)):
                                    hit = (addr_vars[bk], False)
                                    break
                                if all((((w_codes[wi] >> bk) & 1) != (((wi + offset) >> bpos) & 1)) for wi in range(n_w)):
                                    hit = (addr_vars[bk], True)
                                    break
                            if hit is not None:
                                used_bk.add(addr_vars.index(hit[0]))
                                perm_w.append(hit)
                        if len(perm_w) == Ka:
                            we_cand = sorted(
                                [(b, inv) for b, inv in conj_list[0] if isinstance(b, int) and b not in addr_set],
                                key=lambda x: x[0],
                            )
                            all_certified = True
                            for wi, (eb, act) in enumerate(zip(en_bits, en_acts)):
                                addr_eq_lits = [
                                    (ab, ainv ^ ((((wi + offset) >> bpos) & 1) == 0))
                                    for bpos, (ab, ainv) in enumerate(perm_w)
                                ]
                                if not sat_oracle.check_bit_equiv_conj(eb, act == 0, we_cand + addr_eq_lits):
                                    all_certified = False
                                    break
                            if all_certified:
                                arr_write_specs[aid]["decoded"] = {
                                    "g_we": [(b, 0 if inv else 1) for b, inv in we_cand],
                                    "addr_bits": perm_w,
                                    "offset": offset,
                                }
                                n_decoded_writes += 1

        # === PASS 2: Acyclic Ripple-Carry Adder Chains (direct + dual-polarity) ===
        fa_fanout: Counter[int] = Counter()
        for b, c in driver_of.items():
            for inp in _gate_inputs(c):
                if isinstance(inp, int):
                    fa_fanout[inp] += 1
        for fc in fa_cells:
            for k in ("A", "B", "C"):
                if isinstance(fc[k], int):
                    fa_fanout[fc[k]] += 1
        for ff in ffs:
            if isinstance(ff.d_bit, int):
                fa_fanout[ff.d_bit] += 1
        for pb in po_bits:
            fa_fanout[pb] += 1

        cout_to_fa = {fc["X"]: fc["id"] for fc in fa_cells if isinstance(fc["X"], int)}
        next_fa: dict[int, list[tuple[int, str, bool]]] = defaultdict(list)
        prev_fa: dict[int, list[tuple[int, str, bool]]] = defaultdict(list)
        for fc in fa_cells:
            vid = fc["id"]
            for k in ("A", "B", "C"):
                inp = fc[k]
                if not isinstance(inp, int):
                    continue
                if inp in cout_to_fa and cout_to_fa[inp] != vid and fa_fanout[inp] == 1:
                    uid = cout_to_fa[inp]
                    next_fa[uid].append((vid, k, False))
                    prev_fa[vid].append((uid, k, False))
                elif inp in driver_of and driver_of[inp]["type"] == "$_NOT_" and fa_fanout[inp] == 1:
                    u_bit = driver_of[inp]["connections"]["A"][0]
                    if isinstance(u_bit, int) and u_bit in cout_to_fa and cout_to_fa[u_bit] != vid and fa_fanout[u_bit] == 1:
                        uid = cout_to_fa[u_bit]
                        next_fa[uid].append((vid, k, True))
                        prev_fa[vid].append((uid, k, True))

        vis_fa: set[int] = set()
        adder_chains: list[dict[str, Any]] = []
        heads = [fc["id"] for fc in fa_cells if not prev_fa[fc["id"]] and next_fa[fc["id"]]]
        for h in heads:
            if h in vis_fa:
                continue
            ch = []
            cin_keys = []
            inv_edges = []
            cur = h
            ck = None
            ie = False
            while cur is not None and cur not in vis_fa:
                vis_fa.add(cur)
                ch.append(cur)
                cin_keys.append(ck)
                inv_edges.append(ie)
                nxts = [(v, k, iv) for v, k, iv in next_fa[cur] if v not in vis_fa]
                if nxts:
                    cur, ck, ie = nxts[0]
                else:
                    cur = None
            if len(ch) < 3:
                continue
            L = len(ch)
            a_lits: list[tuple[int | str, bool]] = []
            b_lits: list[tuple[int | str, bool]] = []
            pols: list[bool] = []
            cin0: tuple[int | str, bool] = ("0", False)
            cur_pol = False
            for pos, (fid, ckey, iedge) in enumerate(zip(ch, cin_keys, inv_edges)):
                fc = fa_cells[fid]
                if pos == 0:
                    cur_pol = False
                    inps3 = [fc["A"], fc["B"], fc["C"]]
                    c_idx = next((i for i, x in enumerate(inps3) if isinstance(x, str)), 2)
                    cin0 = (inps3[c_idx], False)
                    rest = [inps3[i] for i in range(3) if i != c_idx]
                    a_lits.append((rest[0], False))
                    b_lits.append((rest[1], False))
                else:
                    cur_pol = cur_pol ^ iedge
                    others = [fc[k] for k in ("A", "B", "C") if k != ckey]
                    a_lits.append((others[0], cur_pol))
                    b_lits.append((others[1], cur_pol))
                pols.append(cur_pol)

            # 64-lane random self-verification against original $fa chain
            ok_chain = True
            for _ in range(4):
                env_t: dict[int, int] = {}

                def _gv(x: int | str) -> int:
                    if x in ("0", "x", "z"):
                        return 0
                    if x == "1":
                        return _M64
                    if x not in env_t:
                        env_t[x] = rng.getrandbits(64)
                    return env_t[x]

                c_prev = 0
                raw_y = []
                for pos, (fid, ckey, iedge) in enumerate(zip(ch, cin_keys, inv_edges)):
                    fc = fa_cells[fid]
                    va = _gv(fc["A"]) if (pos == 0 or ckey != "A") else (c_prev ^ _M64 if iedge else c_prev)
                    vb = _gv(fc["B"]) if (pos == 0 or ckey != "B") else (c_prev ^ _M64 if iedge else c_prev)
                    vc = _gv(fc["C"]) if (pos == 0 or ckey != "C") else (c_prev ^ _M64 if iedge else c_prev)
                    raw_y.append(va ^ vb ^ vc)
                    c_prev = (va & vb) | (va & vc) | (vb & vc)
                raw_cout = c_prev
                for lane in range(64):
                    av = 0
                    bv = 0
                    for pos in range(L):
                        ab_b, ab_i = a_lits[pos]
                        bb_b, bb_i = b_lits[pos]
                        av |= ((((_gv(ab_b) >> lane) & 1) ^ (1 if ab_i else 0)) << pos)
                        bv |= ((((_gv(bb_b) >> lane) & 1) ^ (1 if bb_i else 0)) << pos)
                    cv = ((_gv(cin0[0]) >> lane) & 1) ^ (1 if cin0[1] else 0)
                    s_tot = av + bv + cv
                    for pos in range(L):
                        if (((s_tot >> pos) & 1) ^ (1 if pols[pos] else 0)) != ((raw_y[pos] >> lane) & 1):
                            ok_chain = False
                            break
                    if not ok_chain or (((s_tot >> L) & 1) ^ (1 if pols[-1] else 0)) != ((raw_cout >> lane) & 1):
                        ok_chain = False
                        break
                if not ok_chain:
                    break
            if not ok_chain:
                continue
            adder_chains.append(
                {
                    "name": f"add_{len(adder_chains)}",
                    "L": L,
                    "a_lits": a_lits,
                    "b_lits": b_lits,
                    "cin": cin0,
                    "pols": pols,
                    "sum_bits": [fa_cells[fid]["Y"] for fid in ch],
                    "cout_bit": fa_cells[ch[-1]]["X"],
                    "fa_ids": set(ch),
                }
            )

        # Prune any macro-cyclic CSA chains so surviving adders are strictly acyclic
        while adder_chains:
            bit_to_ac = {}
            for idx, ac in enumerate(adder_chains):
                for sb in ac["sum_bits"]:
                    if isinstance(sb, int):
                        bit_to_ac[sb] = idx
                if isinstance(ac["cout_bit"], int):
                    bit_to_ac[ac["cout_bit"]] = idx
            ac_deps: dict[int, set[int]] = defaultdict(set)
            for idx, ac in enumerate(adder_chains):
                stk_r = [b for b, _ in ac["a_lits"] + ac["b_lits"] + [ac["cin"]] if isinstance(b, int)]
                seen_r = set(stk_r)
                while stk_r:
                    nb = stk_r.pop()
                    if nb in arr_replaced_bits:
                        continue
                    if nb in bit_to_ac:
                        ac_deps[idx].add(bit_to_ac[nb])
                        continue
                    for inp in _all_inps(nb):
                        if isinstance(inp, int) and inp not in seen_r:
                            seen_r.add(inp)
                            stk_r.append(inp)
            self_cyc = [idx for idx, ds in ac_deps.items() if idx in ds]
            if self_cyc:
                adder_chains.pop(min(self_cyc, key=lambda i: adder_chains[i]["L"]))
                continue
            ind_a = {i: len(ac_deps[i]) for i in range(len(adder_chains))}
            rev_a = defaultdict(list)
            for i, ds in ac_deps.items():
                for d in ds:
                    rev_a[d].append(i)
            qa = deque(i for i, d in ind_a.items() if d == 0)
            done_a = 0
            while qa:
                u = qa.popleft()
                done_a += 1
                for v in rev_a[u]:
                    ind_a[v] -= 1
                    if ind_a[v] == 0:
                        qa.append(v)
            if done_a == len(adder_chains):
                break
            stuck_a = [i for i, d in ind_a.items() if d > 0]
            adder_chains.pop(min(stuck_a, key=lambda i: adder_chains[i]["L"]))

        fa_replaced_bits: dict[int, tuple[str, int, int, bool]] = {}
        for idx, ac in enumerate(adder_chains):
            ac["name"] = f"add_{idx}"
            L = ac["L"]
            for pos, sb in enumerate(ac["sum_bits"]):
                if isinstance(sb, int):
                    fa_replaced_bits[sb] = (ac["name"], pos, L + 1, ac["pols"][pos])
            if isinstance(ac["cout_bit"], int):
                fa_replaced_bits[ac["cout_bit"]] = (ac["name"], L, L + 1, ac["pols"][-1])

        # === COI PRUNING ===
        replaced_all: dict[int, tuple[str, int, int, bool]] = {}
        replaced_all.update(arr_replaced_bits)
        replaced_all.update(fa_replaced_bits)
        replaced_fa_ids: set[int] = set().union(*(a["fa_ids"] for a in adder_chains)) if adder_chains else set()

        roots: list[int | str] = list(po_bits)
        for g in groups:
            if g["name"] in arr_member_set:
                continue
            if "en_bit" in g:
                roots.append(g["en_bit"])
                roots.extend(g["data_in_bits"])
            else:
                roots.extend(ffs[i].d_bit for i in g["ff_indices"])
        for arr in reg_arrays:
            aid = arr["array_id"]
            ws = arr_write_specs[aid]
            roots.extend(ws["mgs"][0]["data_in_bits"])
            if ws["decoded"] is not None:
                roots.extend(b for b, _ in ws["decoded"]["g_we"])
                roots.extend(b for b, _ in ws["decoded"]["addr_bits"])
            else:
                roots.extend(ws["en_bits"])
        for ac in adder_chains:
            roots.extend(b for b, _ in ac["a_lits"])
            roots.extend(b for b, _ in ac["b_lits"])
            roots.append(ac["cin"][0])

        next_synth_bit = max([0, *all_comb_nodes, *pi_bits, *po_bits, *(ff.q_bit for ff in ffs)]) + 100
        active_gates: set[int] = set()
        stk_c = [r for r in roots if isinstance(r, int)]
        vis_c: set[int] = set()
        expanded_fas: set[int] = set()
        while stk_c:
            b = stk_c.pop()
            if b in vis_c or b in pi_bits or b in replaced_all:
                continue
            vis_c.add(b)
            if b in driver_of:
                active_gates.add(b)
                for inp in _gate_inputs(driver_of[b]):
                    if isinstance(inp, int) and inp not in vis_c:
                        stk_c.append(inp)
            elif b in fa_by_out:
                fc = fa_by_out[b][0]
                fid = fc["id"]
                if fid in replaced_fa_ids:
                    continue
                if fid not in expanded_fas:
                    expanded_fas.add(fid)
                    a0, b0, c0 = fc["A"], fc["B"], fc["C"]
                    yb, xb = fc["Y"], fc["X"]
                    t1 = next_synth_bit
                    next_synth_bit += 1
                    driver_of[t1] = {"type": "$_XOR_", "connections": {"A": [a0], "B": [b0], "Y": [t1]}}
                    active_gates.add(t1)
                    if isinstance(yb, int):
                        driver_of[yb] = {"type": "$_XOR_", "connections": {"A": [t1], "B": [c0], "Y": [yb]}}
                        active_gates.add(yb)
                    if isinstance(xb, int):
                        t2 = next_synth_bit
                        next_synth_bit += 1
                        t3 = next_synth_bit
                        next_synth_bit += 1
                        driver_of[t2] = {"type": "$_AND_", "connections": {"A": [a0], "B": [b0], "Y": [t2]}}
                        driver_of[t3] = {"type": "$_AND_", "connections": {"A": [c0], "B": [t1], "Y": [t3]}}
                        driver_of[xb] = {"type": "$_OR_", "connections": {"A": [t2], "B": [t3], "Y": [xb]}}
                        active_gates.add(t2)
                        active_gates.add(t3)
                        active_gates.add(xb)
                    for inp in (a0, b0, c0):
                        if isinstance(inp, int) and inp not in vis_c:
                            stk_c.append(inp)

        def unwrap_act(b: int | str) -> tuple[int | str, bool]:
            inv = False
            while (
                isinstance(b, int)
                and b in active_gates
                and b not in replaced_all
                and driver_of[b]["type"] in ("$_NOT_", "$_BUF_")
            ):
                if driver_of[b]["type"] == "$_NOT_":
                    inv = not inv
                b = driver_of[b]["connections"]["A"][0]
            return b, inv

        real_gates = {b for b in active_gates if driver_of[b]["type"] not in ("$_NOT_", "$_BUF_")}

        # Propagate backward target-lane hints
        bit_target_hint: dict[int, tuple[str, int]] = {}
        hint_q: deque[tuple[int, str, int]] = deque()

        def _seed_hint(bits_l: list[int | str], tname: str) -> None:
            if len(bits_l) < 4:
                return
            for pos, raw_b in enumerate(bits_l):
                ub, _ = unwrap_act(raw_b)
                if isinstance(ub, int) and ub in real_gates and ub not in bit_target_hint:
                    bit_target_hint[ub] = (tname, pos)
                    hint_q.append((ub, tname, pos))

        for arr in reg_arrays:
            _seed_hint(arr_write_specs[arr["array_id"]]["mgs"][0]["data_in_bits"], f"T_{arr['array_id']}_wd")
        for g in groups:
            if g["name"] not in arr_member_set:
                _seed_hint(
                    g["data_in_bits"] if "en_bit" in g else [ffs[i].d_bit for i in g["ff_indices"]],
                    f"T_{g['name']}",
                )
        for p in ports_meta:
            if p["direction"] == "output":
                _seed_hint(p["bits"], f"T_po_{p['name']}")
        for ac in adder_chains:
            _seed_hint([b for b, _ in ac["a_lits"]], f"T_{ac['name']}_a")
            _seed_hint([b for b, _ in ac["b_lits"]], f"T_{ac['name']}_b")

        while hint_q:
            b, tn, pos = hint_q.popleft()
            c = driver_of[b]
            for x in (c["connections"]["A"][0], c["connections"]["B"][0]):
                ux, _ = unwrap_act(x)
                if isinstance(ux, int) and ux in real_gates and ux not in bit_target_hint:
                    bit_target_hint[ux] = (tn, pos)
                    hint_q.append((ux, tn, pos))

        # Initialize known vectors
        bit_to_vec: dict[int, tuple[str, int, int, bool]] = {}
        bit_expr: dict[int, str] = {}
        for pname, pinfo in sorted(mod["ports"].items()):
            if pinfo["direction"] != "input":
                continue
            w = len(pinfo["bits"])
            for i, b in enumerate(pinfo["bits"]):
                if isinstance(b, int):
                    bit_to_vec[b] = (pname, i, w, False)
                    bit_expr[b] = pname if w == 1 else f"{pname}[{i}]"
        for g in groups:
            if g["name"] in arr_member_set:
                continue
            w = g["width"]
            for i, ffi in enumerate(g["ff_indices"]):
                qb = ffs[ffi].q_bit
                bit_to_vec[qb] = (g["name"], i, w, False)
                bit_expr[qb] = g["name"] if w == 1 else f"{g['name']}[{i}]"
        for arr in reg_arrays:
            aid = arr["array_id"]
            w = arr["width"]
            for wi, g in enumerate(arr_write_specs[aid]["mgs"]):
                for i, ffi in enumerate(g["ff_indices"]):
                    qb = ffs[ffi].q_bit
                    bit_to_vec[qb] = (f"{aid}[{wi}]", i, w, False)
                    bit_expr[qb] = f"{aid}[{wi}][{i}]"
        for b, (vn, pos, w, inv) in arr_replaced_bits.items():
            bit_to_vec[b] = (vn, pos, w, inv)
            bit_expr[b] = f"~{vn}[{pos}]" if inv else f"{vn}[{pos}]"

        def _ref_bit(b: int | str, inv: bool = False) -> str:
            b, uinv = unwrap_act(b)
            inv = inv ^ uinv
            if b in ("0", "x", "z"):
                return "1'b1" if inv else "1'b0"
            if b == "1":
                return "1'b0" if inv else "1'b1"
            assert isinstance(b, int)
            e = bit_expr[b]
            if not inv:
                return e
            if e.startswith("~") and "(" not in e:
                return e[1:]
            return f"~{e}" if all(ch.isalnum() or ch in "_[]" for ch in e) else f"~({e})"

        def _vec_runs_and_cost(bits_and_invs: list[tuple[int | str, bool]]) -> tuple[str, int]:
            n = len(bits_and_invs)
            if n == 0:
                return "1'b0", 0
            toks = []
            for b0, inv0 in bits_and_invs:
                b, uinv = unwrap_act(b0)
                inv = inv0 ^ uinv
                if b in ("0", "x", "z"):
                    toks.append(("const", 1 if inv else 0))
                elif b == "1":
                    toks.append(("const", 0 if inv else 1))
                elif isinstance(b, int) and b in bit_to_vec:
                    vn, pos, vw, vinv = bit_to_vec[b]
                    toks.append(("vec", vn, pos, vw, inv ^ vinv))
                else:
                    toks.append(("expr", _ref_bit(b, inv)))
            runs: list[tuple[str, int]] = []
            i = 0
            while i < n:
                tk = toks[i]
                if tk[0] == "const":
                    j = i + 1
                    while j < n and toks[j][0] == "const":
                        j += 1
                    bits_s = "".join(str(toks[k][1]) for k in range(j - 1, i - 1, -1))
                    runs.append((_const_lit(int(bits_s, 2), j - i), 0))
                    i = j
                elif tk[0] == "vec":
                    _, vn, pos0, vw, inv0 = tk
                    j = i + 1
                    while (
                        j < n
                        and toks[j][0] == "vec"
                        and toks[j][1] == vn
                        and toks[j][4] == inv0
                        and toks[j][2] == pos0 + (j - i)
                    ):
                        j += 1
                    run_w = j - i
                    if run_w >= 2:
                        hi = pos0 + run_w - 1
                        is_full = pos0 == 0 and hi == vw - 1
                        sl = vn if is_full else f"{vn}[{hi}:{pos0}]"
                        runs.append((f"~{sl}" if inv0 else sl, (0 if is_full else 1) + (run_w if inv0 else 0)))
                        i = j
                    else:
                        j2 = i + 1
                        while j2 < n and toks[j2] == tk:
                            j2 += 1
                        is_full = vw == 1
                        one_e = vn if is_full else f"{vn}[{pos0}]"
                        c_sel = 0 if is_full else 1
                        c_inv = 1 if inv0 else 0
                        one_e = f"~{one_e}" if inv0 else one_e
                        runs.append(
                            (
                                f"{{{j2 - i}{{{one_e}}}}}" if j2 - i >= 2 else one_e,
                                (1 if j2 - i >= 2 else 0) + c_sel + c_inv,
                            )
                        )
                        i = j2
                else:
                    j2 = i + 1
                    while j2 < n and toks[j2] == tk:
                        j2 += 1
                    runs.append((f"{{{j2 - i}{{{tk[1]}}}}}" if j2 - i >= 2 else tk[1], 1 if j2 - i >= 2 else 0))
                    i = j2
            if len(runs) == 1:
                return runs[0][0], runs[0][1]
            return "{" + ", ".join(e for e, _ in reversed(runs)) + "}", len(runs) + sum(c for _, c in runs)

        def _format_vec(bits_and_invs: list[tuple[int | str, bool]]) -> str:
            return _vec_runs_and_cost(bits_and_invs)[0]

        # === PASS 3: Kahn Ready-Frontier Cost-Guided Word Lifting + 1-Hot Tree Collapsing ===
        adder_by_name = {ac["name"]: ac for ac in adder_chains}
        node_of_bit: dict[int, int | str] = {b: b for b in real_gates}
        for ac in adder_chains:
            for sb in ac["sum_bits"]:
                if isinstance(sb, int):
                    node_of_bit[sb] = ac["name"]
            if isinstance(ac["cout_bit"], int):
                node_of_bit[ac["cout_bit"]] = ac["name"]

        indeg: dict[int | str, int] = {}
        consumers: dict[int | str, list[int | str]] = defaultdict(list)

        def _node_deps(nd: int | str) -> set[int | str]:
            deps: set[int | str] = set()
            raw_inps = (
                (
                    [b for b, _ in adder_by_name[nd]["a_lits"]]
                    + [b for b, _ in adder_by_name[nd]["b_lits"]]
                    + [adder_by_name[nd]["cin"][0]]
                )
                if isinstance(nd, str)
                else _gate_inputs(driver_of[nd])
            )
            for x in raw_inps:
                ux, _ = unwrap_act(x)
                if isinstance(ux, int) and ux in node_of_bit and node_of_bit[ux] != nd:
                    deps.add(node_of_bit[ux])
            return deps

        all_sched_nodes: list[int | str] = list(real_gates) + [ac["name"] for ac in adder_chains]
        for nd in all_sched_nodes:
            ds = _node_deps(nd)
            indeg[nd] = len(ds)
            for d in ds:
                consumers[d].append(nd)

        depth_of: dict[int | str, int] = {}
        ind_tmp = dict(indeg)
        q_d = deque(nd for nd, d in ind_tmp.items() if d == 0)
        for nd in q_d:
            depth_of[nd] = 0
        while q_d:
            u = q_d.popleft()
            du = depth_of[u]
            for v in consumers.get(u, ()):
                if v not in depth_of or du + 1 > depth_of[v]:
                    depth_of[v] = du + 1
                ind_tmp[v] -= 1
                if ind_tmp[v] == 0:
                    q_d.append(v)
        if len(depth_of) != len(all_sched_nodes):
            return WordLiftResult(ok=False, elapsed_s=round(time.monotonic() - t0, 2), error="cyclic schedule DAG")

        real_fo: Counter[int] = Counter()
        for nd in all_sched_nodes:
            raw_inps = (
                (
                    [b for b, _ in adder_by_name[nd]["a_lits"]]
                    + [b for b, _ in adder_by_name[nd]["b_lits"]]
                    + [adder_by_name[nd]["cin"][0]]
                )
                if isinstance(nd, str)
                else _gate_inputs(driver_of[nd])
            )
            for x in raw_inps:
                ux, _ = unwrap_act(x)
                if isinstance(ux, int):
                    real_fo[ux] += 1
        for r in roots:
            ur, _ = unwrap_act(r)
            if isinstance(ur, int):
                real_fo[ur] += 1

        ready_adders: deque[str] = deque(ac["name"] for ac in adder_chains if indeg[ac["name"]] == 0)
        ready_gates: set[int] = {b for b in real_gates if indeg[b] == 0}
        emitted_nodes: set[int | str] = set()
        emitted_scalar_bits: set[int] = set()

        zero_branches: dict[str, tuple[int, list[tuple[tuple[int, bool], str]]]] = {}
        one_branches: dict[str, tuple[int, list[tuple[tuple[int, bool], str]]]] = {}
        xor_vec_operands: dict[str, tuple[str, str, int]] = {}
        vec_def_order: list[str] = []
        wire_defs: dict[str, tuple[int, str]] = {}

        def _mark_done(nd: int | str) -> None:
            emitted_nodes.add(nd)
            for nxt in consumers.get(nd, ()):
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    if isinstance(nxt, str):
                        ready_adders.append(nxt)
                    else:
                        ready_gates.add(nxt)

        def _vec_of(b: int | str) -> tuple[str, int, int, bool] | None:
            ub, ui = unwrap_act(b)
            if isinstance(ub, int) and ub in bit_to_vec:
                vn, pos, vw, vi = bit_to_vec[ub]
                if vw >= 3:
                    return vn, pos, vw, ui ^ vi
            return None

        def _emit_wire(name: str, w: int, rhs: str) -> None:
            wire_defs[name] = (w, rhs)
            vec_def_order.append(name)

        def _scalar_select_cost(b: int | str) -> int:
            ub, _ = unwrap_act(b)
            if isinstance(ub, int) and ub in bit_to_vec and bit_to_vec[ub][2] > 1:
                return 1
            return 0

        vec_counter = 0
        while ready_adders or ready_gates:
            if ready_adders:
                anm = ready_adders.popleft()
                ac = adder_by_name[anm]
                L = ac["L"]
                a_e = _format_vec(ac["a_lits"])
                b_e = _format_vec(ac["b_lits"])
                cin_e = _ref_bit(ac["cin"][0], ac["cin"][1])
                rhs = (
                    f"{{1'b0, {a_e}}} + {{1'b0, {b_e}}}"
                    if cin_e == "1'b0"
                    else f"{{1'b0, {a_e}}} + {{1'b0, {b_e}}} + {{{L}'d0, {cin_e}}}"
                )
                _emit_wire(anm, L + 1, rhs)
                for pos, sb in enumerate(ac["sum_bits"]):
                    if isinstance(sb, int):
                        pol = ac["pols"][pos]
                        bit_expr[sb] = f"~{anm}[{pos}]" if pol else f"{anm}[{pos}]"
                        bit_to_vec[sb] = (anm, pos, L + 1, pol)
                if isinstance(ac["cout_bit"], int):
                    pol = ac["pols"][-1]
                    bit_expr[ac["cout_bit"]] = f"~{anm}[{L}]" if pol else f"{anm}[{L}]"
                    bit_to_vec[ac["cout_bit"]] = (anm, L, L + 1, pol)
                _mark_done(anm)
                continue

            best_cand = None
            mux_exact: dict[tuple, list] = defaultdict(list)
            mux_side: dict[tuple, list] = defaultdict(list)
            mux_tgt: dict[tuple, list] = defaultdict(list)
            mask_and_v: dict[tuple, list] = defaultdict(list)
            mask_or_v: dict[tuple, list] = defaultdict(list)
            mask_and_t: dict[tuple, list] = defaultdict(list)
            mask_or_t: dict[tuple, list] = defaultdict(list)
            bv_groups: dict[tuple, list] = defaultdict(list)

            for b in ready_gates:
                c = driver_of[b]
                ct = c["type"]
                cc = c["connections"]
                th = bit_target_hint.get(b)
                if ct == "$_MUX_":
                    sb, si = unwrap_act(cc["S"][0])
                    hi, lo = (cc["A"][0], cc["B"][0]) if si else (cc["B"][0], cc["A"][0])
                    vh = _vec_of(hi)
                    vl = _vec_of(lo)
                    if vh is not None and vl is not None:
                        mux_exact[(sb, vh[0], vh[3], vl[0], vl[3], vh[1] - vl[1])].append((vh[1], b, hi, lo))
                    if vh is not None:
                        mux_side[("H", sb, vh[0], vh[3])].append((vh[1], b, hi, lo))
                    if vl is not None:
                        mux_side[("L", sb, vl[0], vl[3])].append((vl[1], b, hi, lo))
                    if th is not None:
                        mux_tgt[(sb, th[0])].append((th[1], b, hi, lo))
                elif ct in ("$_AND_", "$_ANDNOT_", "$_OR_", "$_ORNOT_", "$_NAND_", "$_NOR_", "$_XOR_", "$_XNOR_"):
                    ua, ia = unwrap_act(cc["A"][0])
                    ub, ib = unwrap_act(cc["B"][0])
                    if ct in ("$_ANDNOT_", "$_ORNOT_"):
                        ib = not ib
                    va = _vec_of(cc["A"][0])
                    vb = _vec_of(cc["B"][0])
                    if ct in ("$_ANDNOT_", "$_ORNOT_") and vb is not None:
                        vb = (vb[0], vb[1], vb[2], not vb[3])
                    if ct in ("$_AND_", "$_ANDNOT_"):
                        if isinstance(ua, int):
                            if vb is not None and (va is None or va[0] != vb[0]):
                                mask_and_v[(ua, ia, vb[0], vb[3])].append((vb[1], b, ub, ib))
                            elif th is not None and vb is None:
                                mask_and_t[(ua, ia, th[0])].append((th[1], b, ub, ib))
                        if isinstance(ub, int):
                            if va is not None and (vb is None or va[0] != vb[0]):
                                mask_and_v[(ub, ib, va[0], va[3])].append((va[1], b, ua, ia))
                            elif th is not None and va is None:
                                mask_and_t[(ub, ib, th[0])].append((th[1], b, ua, ia))
                    elif ct in ("$_OR_", "$_ORNOT_"):
                        if isinstance(ua, int):
                            if vb is not None and (va is None or va[0] != vb[0]):
                                mask_or_v[(ua, ia, vb[0], vb[3])].append((vb[1], b, ub, ib))
                            elif th is not None and vb is None:
                                mask_or_t[(ua, ia, th[0])].append((th[1], b, ub, ib))
                        if isinstance(ub, int):
                            if va is not None and (vb is None or va[0] != vb[0]):
                                mask_or_v[(ub, ib, va[0], va[3])].append((va[1], b, ua, ia))
                            elif th is not None and va is None:
                                mask_or_t[(ub, ib, th[0])].append((th[1], b, ua, ia))
                    if va is not None and vb is not None:
                        base_op = {
                            "$_AND_": "&", "$_ANDNOT_": "&", "$_NAND_": "~&",
                            "$_OR_": "|", "$_ORNOT_": "|", "$_NOR_": "~|",
                            "$_XOR_": "^", "$_XNOR_": "~^",
                        }[ct]
                        if (va[0], va[3], va[1]) <= (vb[0], vb[3], vb[1]):
                            bv_groups[(base_op, va[0], va[3], vb[0], vb[3], va[1] - vb[1])].append((va[1], b, ua, ia, ub, ib))
                        else:
                            bv_groups[(base_op, vb[0], vb[3], va[0], va[3], vb[1] - va[1])].append((vb[1], b, ub, ib, ua, ia))

            def _dedup(items: list) -> list:
                items.sort(key=lambda x: (x[0], x[1]))
                out = []
                sb_s = set()
                for it in items:
                    if it[1] not in sb_s:
                        sb_s.add(it[1])
                        out.append(it)
                return out

            def _consider(score: float, kind: str, payload: tuple) -> None:
                nonlocal best_cand
                if score > 0 and (best_cand is None or score > best_cand[0]):
                    best_cand = (score, kind, payload)

            for grp_d, bonus, is_side in ((mux_exact, 130.0, False), (mux_side, 100.0, True), (mux_tgt, 75.0, False)):
                for key, raw_its in grp_d.items():
                    if len(raw_its) < 3:
                        continue
                    its = _dedup(raw_its)
                    W = len(its)
                    if W < 3:
                        continue
                    sb = key[1] if is_side else key[0]
                    _, gh = _vec_runs_and_cost([(it[2], False) for it in its])
                    _, gl = _vec_runs_and_cost([(it[3], False) for it in its])
                    vc = 1 + gh + gl
                    sc = W + sum(_scalar_select_cost(it[2]) + _scalar_select_cost(it[3]) for it in its)
                    if vc < sc:
                        _consider((sc - vc) + bonus + 0.5 * W, "mux", (sb, its))

            for grp_d, kind, bonus in (
                (mask_and_v, "and_mask", 95.0),
                (mask_or_v, "or_mask", 90.0),
                (mask_and_t, "and_mask", 60.0),
                (mask_or_t, "or_mask", 55.0),
            ):
                for key, raw_its in grp_d.items():
                    if len(raw_its) < 3:
                        continue
                    its = _dedup(raw_its)
                    W = len(its)
                    if W < 3:
                        continue
                    eb, ei = key[0], key[1]
                    _, gd = _vec_runs_and_cost([(it[2], it[3]) for it in its])
                    vc = 1 + gd
                    sc = W + sum(_scalar_select_cost(it[2]) for it in its)
                    if vc < sc:
                        _consider((sc - vc) + bonus + 0.5 * W, kind, (eb, ei, its))

            for key, raw_its in bv_groups.items():
                if len(raw_its) < 3:
                    continue
                its = _dedup(raw_its)
                W = len(its)
                if W < 3:
                    continue
                base_op, vA, invA, vB, invB, delta = key
                _, gA = _vec_runs_and_cost([(it[2], it[3]) for it in its])
                _, gB = _vec_runs_and_cost([(it[4], it[5]) for it in its])

                collapsed = False
                if delta == 0:
                    is_or_zero = (base_op in ("|", "~|") and not invA and not invB) or (
                        base_op in ("&", "~&") and invA and invB
                    )
                    if is_or_zero and vA in zero_branches and vB in zero_branches:
                        wA, brA = zero_branches[vA]
                        wB, brB = zero_branches[vB]
                        if wA == W and wB == W and len(brA) + len(brB) <= 16 and min(len(brA), len(brB)) <= 8:
                            if all(sat_oracle.are_disjoint(ea, eb) for ea, _ in brA for eb, _ in brB):
                                inv_out = base_op in ("~|", "&")
                                sc = W + sum(_scalar_select_cost(it[2]) + _scalar_select_cost(it[4]) for it in its)
                                _consider((sc - 1) + 125.0 + 0.5 * W, "onehot_zero", (vA, vB, inv_out, its))
                                collapsed = True
                    is_and_one = (base_op in ("&", "~&") and not invA and not invB) or (
                        base_op in ("|", "~|") and invA and invB
                    )
                    if not collapsed and is_and_one and vA in one_branches and vB in one_branches:
                        wA, brA = one_branches[vA]
                        wB, brB = one_branches[vB]
                        if wA == W and wB == W and len(brA) + len(brB) <= 16 and min(len(brA), len(brB)) <= 8:
                            if all(sat_oracle.are_disjoint(ea, eb) for ea, _ in brA for eb, _ in brB):
                                inv_out = base_op in ("~&", "|")
                                sc = W + sum(_scalar_select_cost(it[2]) + _scalar_select_cost(it[4]) for it in its)
                                _consider((sc - 1) + 125.0 + 0.5 * W, "onehot_one", (vA, vB, inv_out, its))
                                collapsed = True
                if not collapsed:
                    vc = W + gA + gB
                    sc = W + sum(_scalar_select_cost(it[2]) + _scalar_select_cost(it[4]) for it in its)
                    if vc < sc:
                        _consider((sc - vc) + 10.0, "bitwise", (base_op, its))

            if best_cand is not None:
                _, kind, payload = best_cand
                vname = f"v{vec_counter}"
                vec_counter += 1
                inv_out_vec = False
                if kind == "mux":
                    sb, its = payload
                    W = len(its)
                    sel_e = _ref_bit(sb, False)
                    hi_e = _format_vec([(it[2], False) for it in its])
                    lo_e = _format_vec([(it[3], False) for it in its])
                    _emit_wire(vname, W, f"{sel_e} ? {hi_e} : {lo_e}")
                    out_bits = [it[1] for it in its]
                elif kind == "and_mask":
                    eb, ei, its = payload
                    W = len(its)
                    sel_e = _ref_bit(eb, ei)
                    d_e = _format_vec([(it[2], it[3]) for it in its])
                    _emit_wire(vname, W, f"{sel_e} ? {d_e} : {W}'d0")
                    zero_branches[vname] = (W, [((eb, ei), d_e)])
                    out_bits = [it[1] for it in its]
                elif kind == "or_mask":
                    eb, ei, its = payload
                    W = len(its)
                    sel_e = _ref_bit(eb, ei)
                    d_e = _format_vec([(it[2], it[3]) for it in its])
                    _emit_wire(vname, W, f"{sel_e} ? {_all1_lit(W)} : {d_e}")
                    one_branches[vname] = (W, [((eb, not ei), d_e)])
                    out_bits = [it[1] for it in its]
                elif kind in ("onehot_zero", "onehot_one"):
                    vA, vB, inv_out_vec, its = payload
                    W = len(its)
                    bdict = zero_branches if kind == "onehot_zero" else one_branches
                    _, brA = bdict[vA]
                    _, brB = bdict[vB]
                    if len(brA) <= len(brB):
                        head_br, tail_v, tail_br = brA, vB, brB
                    else:
                        head_br, tail_v, tail_br = brB, vA, brA
                    if len(head_br) == 1 and len(tail_br) == 1 and sat_oracle.are_complementary(head_br[0][0], tail_br[0][0]):
                        (eb0, ei0), d0 = head_br[0]
                        _emit_wire(vname, W, f"{_ref_bit(eb0, ei0)} ? {d0} : {tail_br[0][1]}")
                    else:
                        rhs = tail_v
                        for (ebk, eik), dk in reversed(head_br):
                            rhs = f"{_ref_bit(ebk, eik)} ? {dk} : ({rhs})" if " ? " in rhs else f"{_ref_bit(ebk, eik)} ? {dk} : {rhs}"
                        _emit_wire(vname, W, rhs)
                        bdict[vname] = (W, head_br + tail_br)
                    out_bits = [it[1] for it in its]
                else:
                    base_op, its = payload
                    W = len(its)
                    a_e = _format_vec([(it[2], it[3]) for it in its])
                    b_e = _format_vec([(it[4], it[5]) for it in its])
                    if base_op.startswith("~"):
                        rhs = f"{a_e} {base_op[1:]} {b_e}"
                        inv_out_vec = True
                    else:
                        rhs = f"{a_e} {base_op} {b_e}"
                    _emit_wire(vname, W, rhs)
                    if base_op in ("^", "~^"):
                        xor_vec_operands[vname] = (a_e, b_e, W)
                    out_bits = [it[1] for it in its]

                for pos, y in enumerate(out_bits):
                    ready_gates.remove(y)
                    bit_expr[y] = f"~{vname}[{pos}]" if inv_out_vec else f"{vname}[{pos}]"
                    bit_to_vec[y] = (vname, pos, W, inv_out_vec)
                    _mark_done(y)
                continue

            # Wave-aligned scalar batch (with single-fanout short expression inlining!)
            min_d = min(depth_of[b] for b in ready_gates)
            batch = [b for b in ready_gates if depth_of[b] == min_d][:32]
            for b in batch:
                ready_gates.remove(b)
                emitted_scalar_bits.add(b)
                c = driver_of[b]
                ct = c["type"]
                inps = _gate_inputs(c)
                if ct == "$_AND_":
                    rhs = f"{_ref_bit(inps[0])} & {_ref_bit(inps[1])}"
                elif ct == "$_NAND_":
                    rhs = f"~({_ref_bit(inps[0])} & {_ref_bit(inps[1])})"
                elif ct == "$_OR_":
                    rhs = f"{_ref_bit(inps[0])} | {_ref_bit(inps[1])}"
                elif ct == "$_NOR_":
                    rhs = f"~({_ref_bit(inps[0])} | {_ref_bit(inps[1])})"
                elif ct == "$_XOR_":
                    rhs = f"{_ref_bit(inps[0])} ^ {_ref_bit(inps[1])}"
                elif ct == "$_XNOR_":
                    rhs = f"~({_ref_bit(inps[0])} ^ {_ref_bit(inps[1])})"
                elif ct == "$_ANDNOT_":
                    rhs = f"{_ref_bit(inps[0])} & {_ref_bit(inps[1], True)}"
                elif ct == "$_ORNOT_":
                    rhs = f"{_ref_bit(inps[0])} | {_ref_bit(inps[1], True)}"
                elif ct == "$_MUX_":
                    rhs = f"{_ref_bit(inps[2])} ? {_ref_bit(inps[1])} : {_ref_bit(inps[0])}"
                elif ct == "$_NMUX_":
                    rhs = f"~({_ref_bit(inps[2])} ? {_ref_bit(inps[1])} : {_ref_bit(inps[0])})"
                else:
                    raise ValueError(ct)
                if real_fo.get(b, 0) <= 1 and len(rhs) <= 44:
                    bit_expr[b] = f"({rhs})"
                else:
                    gn = f"w{b}"
                    _emit_wire(gn, 1, rhs)
                    bit_expr[b] = gn
                _mark_done(b)
    finally:
        sat_oracle.close()

    if len(emitted_nodes) != len(all_sched_nodes):
        return WordLiftResult(ok=False, elapsed_s=round(time.monotonic() - t0, 2), error="incomplete schedule")

    # === PASS 4: Strictly-Monotone Private-Cone (`fo == 1`) Comparator/Reduction Folding ===
    # Only flattens across strictly private single-fanout scalar gates (`real_fo[u] == 1`) so ZERO logic is duplicated!
    for b in emitted_scalar_bits:
        wn = f"w{b}"
        if wn not in wire_defs:
            continue
        c = driver_of[b]
        ct = c["type"]
        if ct in ("$_AND_", "$_ANDNOT_", "$_NOR_"):
            kind_f = "and"
        elif ct in ("$_OR_", "$_ORNOT_", "$_NAND_"):
            kind_f = "or"
        else:
            continue

        flat_lits: list[tuple[int | str, bool]] = []
        stk_f: list[tuple[int | str, bool, bool]] = [(b, False, True)]  # (bit, flip_polarity, is_root)
        seen_f: set[tuple[int | str, bool]] = set()
        priv_gates = 0
        while stk_f and len(flat_lits) < 64:
            cur, inv, is_root = stk_f.pop()
            cur, uinv = unwrap_act(cur)
            inv ^= uinv
            if (cur, inv) in seen_f:
                continue
            seen_f.add((cur, inv))
            if not isinstance(cur, int) or cur not in emitted_scalar_bits or (not is_root and real_fo.get(cur, 0) > 1):
                flat_lits.append((cur, inv))
                continue
            cc = driver_of[cur]
            cct = cc["type"]
            ccon = cc["connections"]
            # Exact polarity-preserving De Morgan descent:
            # want `kind_f == "and"` (product of children):
            #   if not inv: AND(A, B) -> (+A, +B); ANDNOT(A, B) -> (+A, -B); NOR(A, B) -> (-A, -B)
            #   if inv:     OR(A, B) -> (-A, -B);  ORNOT(A, B) -> (-A, +B);  NAND(A, B) -> (+A, +B)
            # want `kind_f == "or"` (sum of children):
            #   if not inv: OR(A, B) -> (+A, +B);  ORNOT(A, B) -> (+A, -B);  NAND(A, B) -> (-A, -B)
            #   if inv:     AND(A, B) -> (-A, -B); ANDNOT(A, B) -> (-A, +B); NOR(A, B) -> (+A, +B)
            if (kind_f == "and" and not inv) or (kind_f == "or" and inv):
                flip = inv
                if cct == "$_AND_":
                    priv_gates += 1
                    stk_f.append((ccon["A"][0], flip, False))
                    stk_f.append((ccon["B"][0], flip, False))
                    continue
                if cct == "$_ANDNOT_":
                    priv_gates += 1
                    stk_f.append((ccon["A"][0], flip, False))
                    stk_f.append((ccon["B"][0], not flip, False))
                    continue
                if cct == "$_NOR_":
                    priv_gates += 1
                    stk_f.append((ccon["A"][0], not flip, False))
                    stk_f.append((ccon["B"][0], not flip, False))
                    continue
            else:
                flip = inv
                if cct == "$_OR_":
                    priv_gates += 1
                    stk_f.append((ccon["A"][0], flip, False))
                    stk_f.append((ccon["B"][0], flip, False))
                    continue
                if cct == "$_ORNOT_":
                    priv_gates += 1
                    stk_f.append((ccon["A"][0], flip, False))
                    stk_f.append((ccon["B"][0], not flip, False))
                    continue
                if cct == "$_NAND_":
                    priv_gates += 1
                    stk_f.append((ccon["A"][0], not flip, False))
                    stk_f.append((ccon["B"][0], not flip, False))
                    continue
            flat_lits.append((cur, inv))

        if priv_gates < 2 or len(flat_lits) >= 64:
            continue

        by_vec: dict[str, dict[int, tuple[bool, int]]] = defaultdict(dict)
        other_lits: list[tuple[int | str, bool]] = []
        contradiction = False
        for lb, linv in flat_lits:
            if isinstance(lb, int) and lb in bit_to_vec and bit_to_vec[lb][2] >= 2:
                vn, pos, vw, vinv = bit_to_vec[lb]
                eff_inv = linv ^ vinv
                if pos in by_vec[vn]:
                    if by_vec[vn][pos][0] != eff_inv:
                        contradiction = True
                        break
                else:
                    by_vec[vn][pos] = (eff_inv, vw)
            else:
                other_lits.append((lb, linv))
        if contradiction:
            wire_defs[wn] = (1, "1'b0" if kind_f == "and" else "1'b1")
            continue

        terms: list[str] = []
        n_merged_bits = 0
        for vn, pmap in sorted(by_vec.items()):
            ps = sorted(pmap.keys())
            vw = pmap[ps[0]][1]
            i = 0
            while i < len(ps):
                j = i + 1
                while j < len(ps) and ps[j] == ps[j - 1] + 1:
                    j += 1
                run_ps = ps[i:j]
                L = len(run_ps)
                lo, hi = run_ps[0], run_ps[-1]
                if L >= 3 or (L == 2 and any(pmap[p][0] for p in run_ps)):
                    is_full = lo == 0 and hi == vw - 1
                    sl = vn if is_full else f"{vn}[{hi}:{lo}]"
                    if kind_f == "and":
                        tval = sum(((0 if pmap[p][0] else 1) << (p - lo)) for p in run_ps)
                        if is_full and tval == 0 and vn in xor_vec_operands:
                            xa, xb, _ = xor_vec_operands[vn]
                            terms.append(f"({xa} == {xb})")
                        elif tval == (1 << L) - 1:
                            terms.append(f"(&{sl})")
                        else:
                            terms.append(f"({sl} == {_const_lit(tval, L)})")
                    else:
                        fval = sum(((1 if pmap[p][0] else 0) << (p - lo)) for p in run_ps)
                        if is_full and fval == 0 and vn in xor_vec_operands:
                            xa, xb, _ = xor_vec_operands[vn]
                            terms.append(f"({xa} != {xb})")
                        elif fval == 0:
                            terms.append(f"(|{sl})")
                        else:
                            terms.append(f"({sl} != {_const_lit(fval, L)})")
                    n_merged_bits += L
                else:
                    for p in run_ps:
                        inv_p = pmap[p][0]
                        terms.append(f"~{vn}[{p}]" if inv_p else f"{vn}[{p}]")
                i = j
        if n_merged_bits >= 3:
            for lb, linv in other_lits:
                terms.append(_ref_bit(lb, linv))
            op_join = " & " if kind_f == "and" else " | "
            if len(terms) <= priv_gates:
                wire_defs[wn] = (1, op_join.join(terms))

    # === EMIT VERILOG + DEAD-WIRE ELIMINATION ===
    seq_lines: list[str] = []
    if reg_arrays:
        seq_lines.append("  integer _arr_i;")
    for arr in reg_arrays:
        aid = arr["array_id"]
        n_w = arr["n_words"]
        w = arr["width"]
        ws = arr_write_specs[aid]
        mgs = ws["mgs"]
        g0 = mgs[0]
        clk_e = "posedge" if g0["clk_edge"] == "P" else "negedge"
        wdata_e = _format_vec([(b, False) for b in g0["data_in_bits"]])
        seq_lines.append(f"  wire [{w - 1}:0] {aid}_wdata = {wdata_e};")
        if g0["rst_bit"] is not None and reset_port is not None:
            rst_e = "posedge" if g0["rst_active"] == 1 else "negedge"
            cond = reset_port if g0["rst_active"] == 1 else f"!{reset_port}"
            seq_lines.append(f"  always @({clk_e} {clock_port} or {rst_e} {reset_port}) begin")
            seq_lines.append(f"    if ({cond}) begin")
            rst_lits = [_const_lit(int("".join(str(b) for b in reversed(g["rst_bits"])), 2), w) for g in mgs]
            if len(set(rst_lits)) == 1:
                seq_lines.append(f"      for (_arr_i = 0; _arr_i < {n_w}; _arr_i = _arr_i + 1) {aid}[_arr_i] <= {rst_lits[0]};")
            else:
                for wi, rl in enumerate(rst_lits):
                    seq_lines.append(f"      {aid}[{wi}] <= {rl};")
            seq_lines.append("    end else begin")
            ind = "      "
        else:
            seq_lines.append(f"  always @({clk_e} {clock_port}) begin")
            ind = "    "
        if ws["decoded"] is not None:
            dec = ws["decoded"]
            we_terms = [_ref_bit(b, val == 0) for b, val in dec["g_we"]]
            we_cond = " && ".join(we_terms) if we_terms else "1'b1"
            Ka = len(dec["addr_bits"])
            wa_e = _format_vec(dec["addr_bits"])
            if dec["offset"] == 1:
                seq_lines.append(f"{ind}if (({we_cond}) && ({wa_e} != {Ka}'d0)) {aid}[{wa_e} - {Ka}'d1] <= {aid}_wdata;")
            else:
                seq_lines.append(f"{ind}if ({we_cond}) {aid}[{wa_e}] <= {aid}_wdata;")
        else:
            for wi, (eb, act) in enumerate(zip(ws["en_bits"], ws["en_acts"])):
                ec = _ref_bit(eb, act == 0)
                seq_lines.append(f"{ind}if ({ec}) {aid}[{wi}] <= {aid}_wdata;")
        if g0["rst_bit"] is not None and reset_port is not None:
            seq_lines.append("    end")
        seq_lines.append("  end")

    rst_groups: dict[tuple, list[dict]] = defaultdict(list)
    for g in groups:
        if g["name"] not in arr_member_set:
            rst_groups[(g["clk_edge"], g["rst_bit"] is not None, g["rst_active"])].append(g)

    for (ce, has_r, ract), gl in sorted(rst_groups.items()):
        clk_kw = "posedge" if ce == "P" else "negedge"
        if has_r and reset_port is not None:
            rst_kw = "posedge" if ract == 1 else "negedge"
            cond = reset_port if ract == 1 else f"!{reset_port}"
            seq_lines.append(f"  always @({clk_kw} {clock_port} or {rst_kw} {reset_port}) begin")
            seq_lines.append(f"    if ({cond}) begin")
            for g in gl:
                w = g["width"]
                val_i = int("".join(str(b) for b in reversed(g["rst_bits"])), 2)
                seq_lines.append(f"      {g['name']} <= {_const_lit(val_i, w)};")
            seq_lines.append("    end else begin")
            ind = "      "
        else:
            seq_lines.append(f"  always @({clk_kw} {clock_port}) begin")
            ind = "    "
        for g in gl:
            if "en_bit" in g:
                ec = _ref_bit(g["en_bit"], g["en_active"] == 0)
                dv = _format_vec([(b, False) for b in g["data_in_bits"]])
                seq_lines.append(f"{ind}if ({ec}) {g['name']} <= {dv};")
            else:
                dv = _format_vec([(ffs[i].d_bit, False) for i in g["ff_indices"]])
                seq_lines.append(f"{ind}{g['name']} <= {dv};")
        if has_r and reset_port is not None:
            seq_lines.append("    end")
        seq_lines.append("  end")

    po_lines: list[str] = []
    for p in ports_meta:
        if p["direction"] != "output":
            continue
        dv = _format_vec([(b, False) for b in p["bits"]])
        po_lines.append(f"  assign {p['name']} = {dv};")

    live_wires: set[str] = set()
    for ln in seq_lines + po_lines:
        live_wires.update(_WIRE_ID_RE.findall(ln))
    for wn in reversed(vec_def_order):
        if wn in live_wires:
            _, rhs = wire_defs[wn]
            live_wires.update(_WIRE_ID_RE.findall(rhs))

    lines: list[str] = []
    plist = ", ".join(p["name"] for p in ports_meta)
    lines.append(f"module {cand_top} ({plist});")
    for p in ports_meta:
        rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        lines.append(f"  {p['direction']} {rng}{p['name']};")
    lines.append("")
    for arr in reg_arrays:
        aid = arr["array_id"]
        n_w = arr["n_words"]
        w = arr["width"]
        lines.append(f"  reg [{w - 1}:0] {aid} [0:{n_w - 1}];")
    for g in groups:
        if g["name"] in arr_member_set:
            continue
        w = g["width"]
        rng = f"[{w - 1}:0] " if w > 1 else ""
        init_bits = g.get("init_bits") or []
        if g["rst_bit"] is None and init_bits and all(c in "01" for c in init_bits):
            ival = int("".join(reversed(init_bits)), 2)
            lines.append(f"  reg {rng}{g['name']} = {_const_lit(ival, w)};")
        else:
            lines.append(f"  reg {rng}{g['name']};")
    lines.append("")
    live_rps = 0
    for rp_name, w, rhs in arr_read_decls:
        if rp_name in live_wires or any(rp_name in ln for ln in seq_lines + po_lines):
            lines.append(f"  wire [{w - 1}:0] {rp_name} = {rhs};")
            live_rps += 1
    if live_rps:
        lines.append("")
    live_vecs = 0
    for wn in vec_def_order:
        if wn not in live_wires:
            continue
        w, rhs = wire_defs[wn]
        rng = f"[{w - 1}:0] " if w > 1 else ""
        lines.append(f"  wire {rng}{wn} = {rhs};")
        if w > 1:
            live_vecs += 1
    lines.append("")
    lines.extend(seq_lines)
    lines.append("")
    lines.extend(po_lines)
    lines.append("endmodule")

    vtext = "\n".join(lines) + "\n"
    out_v_p.parent.mkdir(parents=True, exist_ok=True)
    out_v_p.write_text(vtext, encoding="utf-8")

    # Quick syntax sanity check via iverilog
    with tempfile.TemporaryDirectory(prefix="netx-wl-iv-") as td_iv:
        r_iv = run_safe([iverilog, "-g2012", "-s", cand_top, "-t", "null", str(out_v_p)], cwd=td_iv, timeout=20.0)
        if r_iv.returncode != 0:
            return WordLiftResult(
                ok=False,
                elapsed_s=round(time.monotonic() - t0, 2),
                error=f"iverilog failed: {r_iv.output[-300:]}",
            )

    smap: dict[str, str] = {}
    for arr in reg_arrays:
        aid = arr["array_id"]
        for wi, g in enumerate(arr_write_specs[aid]["mgs"]):
            for pos, qname in enumerate(g["ff_cell_names"]):
                smap[qname] = f"{aid}[{wi}][{pos}]"
    for g in groups:
        if g["name"] in arr_member_set:
            continue
        w = g["width"]
        for pos, qname in enumerate(g["ff_cell_names"]):
            smap[qname] = g["name"] if w == 1 else f"{g['name']}[{pos}]"
    out_sm_p.parent.mkdir(parents=True, exist_ok=True)
    out_sm_p.write_text(json.dumps(smap, indent=2) + "\n", encoding="utf-8")

    cost_d = sequential_source_cost(vtext, top=cand_top)
    return WordLiftResult(
        ok=True,
        prelift_v_path=str(out_v_p),
        state_map_path=str(out_sm_p),
        elapsed_s=round(time.monotonic() - t0, 2),
        lines=len(lines),
        rtl_cost=int(cost_d["cost"]),
        c_ops=int(cost_d.get("c_ops", cost_d["cost"])),
        c_state=int(cost_d.get("c_state", 0)),
        n_arrays=len(reg_arrays),
        n_read_ports=live_rps,
        n_decoded_writes=n_decoded_writes,
        n_adders=len(adder_chains),
        n_vector_wires=live_vecs,
        state_map_entries=len(smap),
    )
