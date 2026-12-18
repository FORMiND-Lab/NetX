"""Unified sequential netlist auto-detection and investigation provider (`netx.providers.sequential`).

Bridges `netx.seq` (structural analysis, word-level pre-lifting, white-box probes,
and the LCF sequential proof kernel) into NetX's shared `Investigation` / `Ledger` /
`FastMCP` / `CLI` architecture so users and agents interact with one uniform API
that adapts automatically to combinational or sequential gate-level netlists.
"""

from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any

from netx.providers.rtl_cost import (
    cost_hotspots,
    sequential_cost_reduction,
    sequential_source_cost,
)
from netx.seq.analyze import analyze_sequential_netlist
from netx.seq.kernel import (
    GoldArtifacts,
    SeqCertificate,
    certify_control_refactor,
    prepare_gold_cache,
    prove_seq_direct,
    prove_seq_trans,
)
from netx.seq.probes import (
    check_cone_equiv,
    extract_cone_table,
    inspect_cone,
    run_sim_diff,
    run_step_diff,
)
from netx.seq.runtime import resolve_tool, run_safe, strip_comments_and_strings
from netx.seq.wordlift import wordlift_netlist

SEQ_PROOF_SCOPE = "sequential-all-original-outputs"

_STATE_CELL_PREFIXES = (
    "$dff", "$dffe", "$adff", "$adffe", "$sdff", "$sdffe", "$sdffce",
    "$dffsr", "$dffsre", "$aldff", "$aldffe", "$dlatch", "$adlatch", "$dlatchsr",
    "$_DFF_", "$_DFFE_", "$_SDFF_", "$_SDFFE_", "$_SDFFCE_", "$_DLATCH_",
)

_SEQ_FAST_HINT_RE = re.compile(
    r"\balways(?:_ff)?\s*@"
    r"|\b(?:[A-Z0-9_]*DFF[A-Z0-9_]*|[A-Z0-9_]*LATCH[A-Z0-9_]*)\b"
    r"|\$(?:a?s?dff[a-z_]*|dlatch[a-z_]*|mem[a-z0-9_]*)\b",
    re.IGNORECASE,
)

_PRIM_GATE_OR_KW = frozenset({
    "module", "endmodule", "input", "output", "inout", "wire", "reg", "logic",
    "assign", "and", "or", "xor", "nand", "nor", "xnor", "not", "buf",
    "localparam", "parameter", "supply0", "supply1", "tri", "integer", "genvar",
    "generate", "endgenerate", "begin", "end", "if", "else", "for", "case",
    "endcase", "function", "endfunction",
})


def _is_state_cell(cell_type: str) -> bool:
    t = str(cell_type)
    tl = t.lower()
    if any(t.startswith(p) for p in _STATE_CELL_PREFIXES):
        return True
    return any(tok in tl for tok in ("dff", "latch", "sdff", "adff", "flop"))


def _aiger_latch_count(path: Path) -> int:
    """Read AIGER header `aig M I L O A` or `aag M I L O A` and return L."""
    with path.open("rb") as f:
        header = f.readline(256).decode("ascii", errors="replace").strip()
    parts = header.split()
    if len(parts) < 6 or parts[0] not in ("aig", "aag"):
        return 0
    try:
        return int(parts[3])
    except ValueError:
        return 0


def _trace_control_pin(
    bits: list[Any],
    polarity: int,
    pi_bits: dict[int, str],
    inv_map: dict[int, int],
) -> tuple[str, int] | None:
    if len(bits) != 1 or not isinstance(bits[0], int):
        return None
    bit = bits[0]
    seen: set[int] = set()
    pol = int(polarity) & 1
    while bit not in pi_bits and bit in inv_map and bit not in seen:
        seen.add(bit)
        bit = inv_map[bit]
        pol = 1 - pol
    if bit in pi_bits:
        return pi_bits[bit], pol
    return None


def _infer_clock_reset(mod: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Infer single clock and optional reset `(name, active, kind)` strictly from FF pins."""
    pi_bits: dict[int, str] = {}
    for pname, pinfo in mod.get("ports", {}).items():
        if pinfo.get("direction") == "input" and len(pinfo.get("bits", [])) == 1:
            b = pinfo["bits"][0]
            if isinstance(b, int):
                pi_bits[b] = pname
    inv_map: dict[int, int] = {}
    for cell in mod.get("cells", {}).values():
        ct = cell.get("type", "")
        con = cell.get("connections", {})
        if ct in ("$not", "$logic_not", "$_NOT_") and len(con.get("A", [])) == 1 and len(con.get("Y", [])) == 1:
            a, y = con["A"][0], con["Y"][0]
            if isinstance(a, int) and isinstance(y, int):
                inv_map[y] = a

    clocks: Counter[tuple[str, int]] = Counter()
    resets: Counter[tuple[str, int, str]] = Counter()
    for cell in mod.get("cells", {}).values():
        ct = cell.get("type", "")
        if not _is_state_cell(ct):
            continue
        con = cell.get("connections", {})
        par = cell.get("parameters", {})
        clk_bits = con.get("CLK") or con.get("C") or []
        clk_pol = int(str(par.get("CLK_POLARITY", "1")), 2) if "CLK_POLARITY" in par else (0 if "_N" in ct else 1)
        tr = _trace_control_pin(clk_bits, clk_pol, pi_bits, inv_map)
        if tr is not None:
            clocks[tr] += 1
        for pin, kind in (("ARST", "asynchronous"), ("SRST", "synchronous")):
            if pin in con:
                pol_raw = par.get(f"{pin}_POLARITY", "1")
                pol = int(str(pol_raw), 2) if isinstance(pol_raw, str) and set(pol_raw) <= {"0", "1"} else int(pol_raw)
                rtr = _trace_control_pin(con[pin], pol, pi_bits, inv_map)
                if rtr is not None:
                    resets[(rtr[0], rtr[1], kind)] += 1
        if "R" in con and ct.startswith("$_DFF_"):
            # $_DFF_PP0_, $_DFF_PN1_, etc.: 3rd letter is reset polarity (P=1, N=0)
            m = re.match(r"\$_DFF_[PN]([PN])[01]_", ct)
            if m:
                rtr = _trace_control_pin(con["R"], 1 if m.group(1) == "P" else 0, pi_bits, inv_map)
                if rtr is not None:
                    resets[(rtr[0], rtr[1], "asynchronous")] += 1

    clock_name = clocks.most_common(1)[0][0][0] if clocks else None
    reset_info = None
    if resets:
        rname, ract, rkind = resets.most_common(1)[0][0]
        reset_info = {"name": rname, "active": int(ract), "kind": rkind}
    return clock_name, reset_info


def _recommended_seq_timeouts(orig_total_cost: int, orig_ffs: int) -> dict[str, float]:
    """Size-derived timeout hints for sequential proof calls."""
    if orig_total_cost <= 1_000 and orig_ffs <= 128:
        return {"proof_timeout": 90.0, "rewrite_timeout": 60.0, "outer_timeout": 180.0}
    if orig_total_cost <= 5_000 and orig_ffs <= 512:
        return {"proof_timeout": 180.0, "rewrite_timeout": 120.0, "outer_timeout": 300.0}
    if orig_total_cost <= 15_000:
        return {"proof_timeout": 300.0, "rewrite_timeout": 180.0, "outer_timeout": 480.0}
    return {"proof_timeout": 480.0, "rewrite_timeout": 240.0, "outer_timeout": 600.0}


def _has_unknown_instantiation(cleaned_verilog: str) -> bool:
    """Fast heuristic check for non-primitive cell instances (e.g. standard-cell DFFs)."""
    for m in re.finditer(r"^\s*([A-Za-z_][A-Za-z0-9_$]*)\s+(?:#\s*\([^;]*\)\s*)?[A-Za-z_\\][A-Za-z0-9_$\\]*\s*\(", cleaned_verilog, re.MULTILINE):
        if m.group(1) not in _PRIM_GATE_OR_KW:
            return True
    return False


def detect_circuit_kind(
    netlist_path: str | Path,
    *,
    cells_path: str | Path | None = None,
    contract_path: str | Path | None = None,
    top: str | None = None,
    clock: str | None = None,
    reset: str | None = None,
    reset_active: int | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Automatically classify a target netlist as `combinational` or `sequential`.

    Fast-paths pure combinational primitive Verilog and combinational AIGER
    without spawning Yosys so combinational `open_target` incurs zero overhead.
    """
    npath = Path(netlist_path).resolve()
    if npath.suffix.lower() in (".aig", ".aag"):
        latches = _aiger_latch_count(npath)
        if latches > 0:
            raise ValueError(
                f"Sequential AIGER targets ({latches} latches) are not directly supported; "
                "provide a Verilog netlist with explicit clock and reset ports."
            )
        return {"circuit_kind": "combinational"}

    contract: dict[str, Any] = {}
    if contract_path is not None and Path(contract_path).is_file():
        try:
            raw_c = json.loads(Path(contract_path).read_text(encoding="utf-8"))
            if isinstance(raw_c, dict):
                contract = raw_c
        except Exception:
            contract = {}

    has_cells = cells_path is not None and Path(cells_path).is_file()
    forced_seq = bool(clock or reset or contract.get("clock"))

    if not forced_seq and not has_cells:
        head_text = npath.read_text(encoding="utf-8", errors="replace")
        # Scan stripped text (fast even for 10MB files)
        cleaned = strip_comments_and_strings(head_text[:4_000_000])
        if not _SEQ_FAST_HINT_RE.search(cleaned) and not _has_unknown_instantiation(cleaned):
            return {"circuit_kind": "combinational"}

    # Run Yosys elaboration to inspect actual state cells and exact counts
    yosys = resolve_tool("yosys")
    eff_top = top or contract.get("top")
    with tempfile.TemporaryDirectory(prefix="netx-detect-") as td:
        tdir = Path(td)
        pre_json = tdir / "pre.json"
        post_json = tdir / "post.json"
        reads = []
        if has_cells:
            reads.append(f"read_verilog -sv {Path(cells_path).resolve()};")
        reads.append(f"read_verilog -sv {npath};")
        hier = f"hierarchy -check -top {eff_top}" if eff_top else "hierarchy -check -auto-top"
        ys = (
            " ".join(reads)
            + f" {hier}; proc; write_json {pre_json}; "
            + "flatten -noscopeinfo; memory_map; opt_clean; opt_dff -keepdc; "
            + f"write_json {post_json}"
        )
        r = run_safe([yosys, "-q", "-p", ys], cwd=tdir, timeout=timeout, mem_limit_mb=4096.0)
        if r.returncode != 0 or not post_json.is_file():
            if forced_seq:
                raise ValueError(f"Sequential netlist elaboration failed: {r.output[-800:]}")
            # Fall back to combinational loader so its native error reporting handles syntax issues
            return {"circuit_kind": "combinational"}

        post_data = json.loads(post_json.read_text(encoding="utf-8"))
        mods = post_data.get("modules") or {}
        if eff_top and eff_top in mods:
            top_name = eff_top
        else:
            top_name = next(
                (m for m, info in mods.items() if (info.get("attributes") or {}).get("top") in ("00000000000000000000000000000001", 1, "1")),
                next(iter(mods)),
            )
        mod = mods[top_name]
        cells = mod.get("cells") or {}
        state_cells = [c for c in cells.values() if _is_state_cell(c.get("type", ""))]
        orig_ffs = sum(len(c.get("connections", {}).get("Q", [])) or 1 for c in state_cells)

        if orig_ffs == 0 and not forced_seq:
            return {"circuit_kind": "combinational"}

        # Count canonical original combinational gates:
        # - With cells.v (standard-cell/primitive library netlist): count pre-flatten non-DFF instances in top
        #   so OrigCost matches the canonical (N_comb_gates + N_ffs) sequential denominator.
        # - Without cells.v: count post-elaboration non-DFF comb cells (falling back to techmap if word-level).
        orig_comb_gates = 0
        if has_cells and pre_json.is_file():
            pre_mods = (json.loads(pre_json.read_text(encoding="utf-8")).get("modules") or {})
            pre_mod = pre_mods.get(top_name) or {}
            pre_cells = pre_mod.get("cells") or {}
            orig_comb_gates = sum(
                1 for c in pre_cells.values()
                if c.get("type") != "$scopeinfo" and not _is_state_cell(c.get("type", ""))
            )
        if orig_comb_gates == 0:
            non_state = [c for c in cells.values() if c.get("type") != "$scopeinfo" and not _is_state_cell(c.get("type", ""))]
            # If the module contains coarse Yosys word cells ($add/$mul/$mux), lower via techmap for a gate-level denominator
            has_word_cells = any(
                c.get("type", "").startswith("$") and not c.get("type", "").startswith("$_")
                for c in non_state
            )
            if has_word_cells:
                # Re-elaborate directly from Verilog (avoiding fragile `write_json -> read_json -> techmap`
                # round-trips across Yosys versions) so coarse word cells ($add/$mul/$mux) lower cleanly.
                tm_json = tdir / "tm.json"
                tm_ys = (
                    " ".join(reads)
                    + f" {hier}; proc; flatten -noscopeinfo; memory_map; opt_clean; opt_dff -keepdc; "
                    + f"techmap; simplemap; opt_clean; write_json {tm_json}"
                )
                r_tm = run_safe(
                    [yosys, "-q", "-p", tm_ys],
                    cwd=tdir, timeout=min(30.0, timeout), mem_limit_mb=4096.0,
                )
                if r_tm.returncode == 0 and tm_json.is_file():
                    tm_mods = json.loads(tm_json.read_text(encoding="utf-8")).get("modules") or {}
                    tm_mod = tm_mods.get(top_name) or (next(iter(tm_mods.values())) if tm_mods else {})
                    tm_non_state = [
                        c for c in (tm_mod.get("cells") or {}).values()
                        if c.get("type") != "$scopeinfo" and not _is_state_cell(c.get("type", ""))
                    ]
                    still_word = any(
                        c.get("type", "").startswith("$") and not c.get("type", "").startswith("$_")
                        for c in tm_non_state
                    )
                    if still_word:
                        # Pure-C++ AIG lowering fallback if any coarse `$` cells remain after techmap
                        aig_json = tdir / "aig.json"
                        aig_ys = (
                            " ".join(reads)
                            + f" {hier}; proc; flatten -noscopeinfo; memory_map; opt_clean; opt_dff -keepdc; "
                            + f"techmap; simplemap; aigmap; opt_clean; write_json {aig_json}"
                        )
                        r_aig = run_safe(
                            [yosys, "-q", "-p", aig_ys],
                            cwd=tdir, timeout=min(30.0, timeout), mem_limit_mb=4096.0,
                        )
                        if r_aig.returncode == 0 and aig_json.is_file():
                            aig_mods = json.loads(aig_json.read_text(encoding="utf-8")).get("modules") or {}
                            aig_mod = aig_mods.get(top_name) or (next(iter(aig_mods.values())) if aig_mods else {})
                            tm_non_state = [
                                c for c in (aig_mod.get("cells") or {}).values()
                                if c.get("type") != "$scopeinfo" and not _is_state_cell(c.get("type", ""))
                            ]
                    orig_comb_gates = len(tm_non_state)
            if orig_comb_gates == 0:
                orig_comb_gates = len(non_state)

        inferred_clk, inferred_rst = _infer_clock_reset(mod)
        eff_clk = clock or contract.get("clock") or inferred_clk
        if not eff_clk:
            raise ValueError(
                f"Detected sequential circuit ({orig_ffs} FFs) in `{npath.name}` but could not identify "
                "a primary clock input port; pass `clock` explicitly to open_target."
            )

        if reset is not None:
            eff_rst: dict[str, Any] | None = {
                "name": str(reset),
                "active": int(1 if reset_active is None else reset_active),
                "kind": "explicit",
            }
        elif isinstance(contract.get("reset"), dict) and contract["reset"].get("name"):
            eff_rst = {
                "name": str(contract["reset"]["name"]),
                "active": int(contract["reset"].get("active", 1)),
                "kind": str(contract["reset"].get("kind", "contract")),
            }
        else:
            eff_rst = inferred_rst

        ports = sorted(
            [
                {"name": pn, "direction": pi["direction"], "width": len(pi.get("bits") or [])}
                for pn, pi in (mod.get("ports") or {}).items()
            ],
            key=lambda x: x["name"],
        )
        orig_total_cost = int(orig_comb_gates) + int(orig_ffs)
        max_allowed = (orig_total_cost * 3) // 10
        cand_top = str(contract.get("candidate_top") or top_name)
        cell_hist = dict(Counter(c.get("type", "") for c in cells.values() if c.get("type") != "$scopeinfo").most_common(12))

        return {
            "circuit_kind": "sequential",
            "meta": {
                "top": top_name,
                "candidate_top": cand_top,
                "clock": eff_clk,
                "reset": eff_rst,
                "ports": ports,
                "output_masks": dict(contract.get("output_masks") or {}),
                "orig_comb_gates": int(orig_comb_gates),
                "orig_ffs": int(orig_ffs),
                "orig_total_cost": orig_total_cost,
                "max_allowed_cost": max_allowed,
                "cell_histogram": cell_hist,
            },
        }


def _seq_cache_root(verify_cache_dir: str | Path, target_digest: str) -> Path:
    root = Path(verify_cache_dir).resolve() / "seq" / str(target_digest)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _ensure_gold(
    inputs_dir: Path,
    target: dict[str, Any],
    verify_cache_dir: str | Path,
    *,
    timeout: float = 45.0,
) -> tuple[GoldArtifacts, Path]:
    seq_root = _seq_cache_root(verify_cache_dir, target["target_digest"])
    step_cache = seq_root / "step_models"
    step_cache.mkdir(parents=True, exist_ok=True)
    os.environ["NETX_STEP_CACHE_DIR"] = str(step_cache)

    meta = target["seq_meta"]
    netlist_p = inputs_dir / target["primary"]
    cells_p = inputs_dir / "cells.v"
    gold = prepare_gold_cache(
        netlist_p,
        top=meta["top"],
        cache_dir=seq_root / "gold",
        cells_path=cells_p if cells_p.is_file() else None,
        timeout=timeout,
    )
    return gold, seq_root


def _build_seq_cost_audit(verilog: str, meta: dict[str, Any]) -> dict[str, Any]:
    """Compute unified Route B SeqRTLCost audit matching combinational `rtl_cost_audit` schema."""
    cand_top = meta.get("candidate_top") or meta["top"]
    try:
        sc = sequential_source_cost(verilog, top=cand_top)
        red = sequential_cost_reduction(
            int(sc["cost"]),
            orig_gates=int(meta["orig_comb_gates"]),
            orig_ffs=int(meta["orig_ffs"]),
        )
        hotspots = cost_hotspots(sc, text=verilog, top_n=8)
        orig_total = int(red["original_total_cost"])
        max_allowed = (orig_total * 3) // 10
        cand_cost = int(sc["cost"])
        rem_cut = max(0, cand_cost - max_allowed)
        audit = {
            "status": "ok",
            "metric": "SeqRTLCost (Route B: C_ops + C_state)",
            "candidate_cost": cand_cost,
            "c_ops": int(sc["c_ops"]),
            "c_state": int(sc["c_state"]),
            "bit_glue_pct": float(sc.get("bit_glue_pct", 0.0)),
            "original_gate_count": orig_total,
            "orig_comb_gates": int(red["original_gate_count"]),
            "orig_ffs": int(red["original_ff_count"]),
            "max_allowed_cost": max_allowed,
            "remaining_cost_to_cut": rem_cut,
            "reduction_pct": float(red["reduction_pct"]),
            "passes_reduction_threshold": bool(red["passes_reduction_threshold"]),
            "candidate_cost_by_operator": sc.get("by_operator", {}),
            "top_cost_lines": hotspots,
        }
        if not audit["passes_reduction_threshold"]:
            audit["quality_warning"] = (
                f"SeqRTLCost={audit['candidate_cost']} (ops={audit['c_ops']}+state={audit['c_state']}) "
                f"exceeds 30% cap ({audit['max_allowed_cost']} of {audit['original_gate_count']}; "
                f"need to cut {audit['remaining_cost_to_cut']} more; reduction={audit['reduction_pct']:.2f}% < 70%)."
            )
        return audit
    except Exception as exc:
        return {
            "status": "unavailable",
            "reason": str(exc)[:600],
            "passes_reduction_threshold": False,
        }


def _extract_state_map(strategy: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(strategy, dict):
        return None
    sm = strategy.get("state_map")
    if isinstance(sm, dict) and sm:
        return sm
    sm_path = strategy.get("state_map_path")
    if isinstance(sm_path, str) and sm_path:
        p = Path(sm_path).expanduser()
        if not p.is_file():
            raise ValueError(f"state_map_path does not exist: {sm_path}")
        loaded = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("state_map_path must contain a JSON object")
        return loaded
    return None


def _source_sha(inputs_dir: Path, target: dict[str, Any]) -> str:
    return hashlib.sha256((inputs_dir / target["primary"]).read_bytes()).hexdigest()


def _extract_module_header(netlist_p: Path, top: str, cand_top: str, max_chars: int = 4000) -> str | None:
    """Extract the verbatim Verilog module/port header so agents never need `head netlist.v`."""
    try:
        text = netlist_p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(rf"(?m)^[ \t]*module\s+{re.escape(top)}\b", text)
    if not m:
        return None
    lines = text[m.start():].splitlines()
    out: list[str] = []
    seen_header_semi = False
    total = 0
    for ln in lines[:160]:
        st = ln.strip()
        if not seen_header_semi:
            out.append(ln)
            total += len(ln) + 1
            if ";" in st:
                seen_header_semi = True
                # If ANSI port declarations were already inside `module ... (input ...);`, stop right away.
                if re.search(r"\b(?:input|output|inout)\b", "\n".join(out)):
                    break
        else:
            if not st or st.startswith("//"):
                continue
            if re.match(r"^(?:input|output|inout)\b", st):
                out.append(ln)
                total += len(ln) + 1
            else:
                break
        if total >= max_chars:
            return None
    if not out:
        return None
    header = "\n".join(out)
    if cand_top != top:
        header = re.sub(rf"\bmodule\s+{re.escape(top)}\b", f"module {cand_top}", header, count=1)
    return header


def _ensure_stage_a(
    inputs_dir: Path,
    target: dict[str, Any],
    seq_root: Path,
) -> tuple[Path, Path, Path, Path]:
    """Run (or reuse cached) 0-token Stage-A structural register grouping and cone folding."""
    meta = target["seq_meta"]
    rst = meta.get("reset") or {}
    netlist_p = inputs_dir / target["primary"]
    cells_p = inputs_dir / "cells.v"
    cells_arg = cells_p if cells_p.is_file() else None

    adir = seq_root / "analysis"
    adir.mkdir(parents=True, exist_ok=True)
    dossier_md_p = adir / "dossier.md"
    cones_idx_p = adir / "cones" / "index.json"
    folded_p = adir / "folded_cones.v"

    if not dossier_md_p.is_file() or not cones_idx_p.is_file():
        dossier = analyze_sequential_netlist(
            netlist_p,
            out_dir=adir,
            top=meta["top"],
            cand_top=meta["candidate_top"],
            cells_path=cells_arg,
            clock_port=meta["clock"],
            reset_port=rst.get("name"),
            reset_active=rst.get("active"),
            max_cone_gates=600,
        )
        if not cones_idx_p.is_file():
            mf_p = Path(dossier.manifest_path)
            if mf_p.is_file():
                mf = json.loads(mf_p.read_text(encoding="utf-8"))
                norm_cones = []
                for c in (mf.get("cones") or []):
                    cid = c["cone_id"]
                    tname = (
                        f"rg{c['group_id']}"
                        if c.get("kind") == "reg_group" and c.get("group_id") is not None
                        else (cid[5:] if cid.startswith("cone_") else cid)
                    )
                    in_ports = c.get("input_ports") or c.get("in_ports") or []
                    norm_cones.append({
                        "cone_id": cid,
                        "target_name": tname,
                        "kind": c.get("kind"),
                        "out_width": int(c.get("out_width", 1)),
                        "n_gates": int(c.get("n_gates", 0)),
                        "in_ports": in_ports,
                        "verilog_path": c.get("verilog_path"),
                    })
                (adir / "cones").mkdir(parents=True, exist_ok=True)
                cones_idx_p.write_text(json.dumps(norm_cones, indent=2) + "\n", encoding="utf-8")
    return adir, dossier_md_p, cones_idx_p, folded_p


def _read_inline_folded(folded_p: Path, *, max_lines: int = 320, max_chars: int = 18_000) -> str | None:
    if not folded_p.is_file():
        return None
    ftxt = folded_p.read_text(encoding="utf-8", errors="replace")
    if len(ftxt) <= max_chars and ftxt.count("\n") <= max_lines:
        return ftxt
    return None


def _seq_overview(
    inputs_dir: Path,
    target: dict[str, Any],
    verify_cache_dir: str | Path,
    timeout: float,
) -> dict[str, Any]:
    gold, seq_root = _ensure_gold(inputs_dir, target, verify_cache_dir, timeout=min(60.0, max(15.0, timeout)))
    meta = target["seq_meta"]
    rec_to = _recommended_seq_timeouts(meta["orig_total_cost"], meta["orig_ffs"])
    rst = meta.get("reset")
    netlist_p = inputs_dir / target["primary"]
    mod_hdr = _extract_module_header(netlist_p, meta["top"], meta["candidate_top"])

    out: dict[str, Any] = {
        "status": "observed",
        "circuit_kind": "sequential",
        "case": meta["top"],
        "top": meta["top"],
        "candidate_top": meta["candidate_top"],
        "clock": meta["clock"],
        "reset": rst,
        "ports": meta["ports"],
        "output_masks": meta.get("output_masks") or {},
        "gates": meta["orig_comb_gates"],
        "orig_comb_gates": meta["orig_comb_gates"],
        "orig_ffs": meta["orig_ffs"],
        "orig_total_cost": meta["orig_total_cost"],
        "max_allowed_cost": meta["max_allowed_cost"],
        "cell_histogram": dict(list((meta.get("cell_histogram") or {}).items())[:6]),
        "gold_netlist_sha256": gold.netlist_sha256,
        "recommended_timeouts": rec_to,
    }
    if mod_hdr:
        out["module_header"] = mod_hdr

    # Fast-path Stage-A on small/medium sequential designs (<= 2,500 orig cost & <= 250 FFs):
    # gives dossier_summary + folded_cones_inline directly inside open_target in ~0.5-1.5s,
    # letting the agent jump straight to behavioral RTL + check_rtl without an extra recover_rtl turn.
    fast_path = False
    if int(meta["orig_total_cost"]) <= 2500 and int(meta["orig_ffs"]) <= 250:
        try:
            adir, dossier_md_p, cones_idx_p, folded_p = _ensure_stage_a(inputs_dir, target, seq_root)
            dossier_text = dossier_md_p.read_text(encoding="utf-8", errors="replace") if dossier_md_p.is_file() else ""
            folded_inline = _read_inline_folded(folded_p)
            files_map = {
                k: str(p)
                for k, p in (
                    ("dossier_md", dossier_md_p),
                    ("folded_cones_v", folded_p),
                    ("cones_index_json", cones_idx_p),
                )
                if p.is_file()
            }
            out["fast_path"] = True
            out["analysis_dir"] = str(adir)
            out["analysis_files"] = files_map
            out["dossier_summary"] = dossier_text[:8000]
            if folded_inline is not None:
                out["folded_cones_inline"] = folded_inline
            fast_path = True
        except Exception:
            fast_path = False

    if fast_path:
        if out.get("folded_cones_inline"):
            out["next_step"] = (
                "FAST PATH READY: exact module_header, dossier_summary, and all folded_cones_inline are above. "
                "Skip recover_rtl, head netlist.v, audit_rtl_cost, and sim_only — author clean behavioral Verilog "
                "directly and call check_rtl(session_id, verilog=<source>), then export_artifact once proved & <=30% cost."
            )
        else:
            out["next_step"] = (
                "Stage-A dossier_summary and folded_cones_v are ready in analysis_files. Read folded_cones_v (or call "
                "recover_rtl for prelift.v SEQ_TRANS anchoring), author clean behavioral Verilog using module_header, "
                "and verify via check_rtl / check_rtl_rewrite."
            )
    else:
        out["fast_path"] = False
        out["next_step"] = (
            "Large sequential design: call recover_rtl(session_id) for 0-token structural register grouping, cone folding, "
            "and prelift.v SEQ_TRANS baseline anchoring (do NOT export prelift.v if quality_accepted=False), then iterate via check_rtl_rewrite."
        )
    if rst is None:
        out["warning"] = (
            "No explicit async/sync reset pin was auto-detected on flip-flops. If this netlist uses a "
            "bit-blasted synchronous reset, reopen with open_target(..., reset=<port>, reset_active=<0|1>)."
        )
    return out


def _seq_audit_cost(
    inputs_dir: Path,
    target: dict[str, Any],
    verilog: str,
) -> dict[str, Any]:
    meta = target["seq_meta"]
    audit = _build_seq_cost_audit(verilog, meta)
    out: dict[str, Any] = {
        "status": "observed",
        "circuit_kind": "sequential",
        "rtl_cost_audit": audit,
        "quality_accepted": bool(audit.get("passes_reduction_threshold")),
    }
    for k in (
        "candidate_cost", "c_ops", "c_state", "bit_glue_pct",
        "original_gate_count", "orig_comb_gates", "orig_ffs",
        "max_allowed_cost", "remaining_cost_to_cut", "reduction_pct",
        "passes_reduction_threshold", "quality_warning",
    ):
        if k in audit:
            out[k] = audit[k]
    return out


def _seq_recover(
    inputs_dir: Path,
    target: dict[str, Any],
    verify_cache_dir: str | Path,
    *,
    timeout: float = 120.0,
    certify_baseline: bool = True,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    gold, seq_root = _ensure_gold(inputs_dir, target, verify_cache_dir, timeout=min(45.0, timeout * 0.35))
    meta = target["seq_meta"]
    rst = meta.get("reset") or {}
    rst_name = rst.get("name")
    rst_act = rst.get("active")
    netlist_p = inputs_dir / target["primary"]
    cells_p = inputs_dir / "cells.v"
    cells_arg = cells_p if cells_p.is_file() else None

    adir, dossier_md_p, cones_idx_p, folded_p = _ensure_stage_a(inputs_dir, target, seq_root)
    prelift_v_p = adir / "prelift.v"
    prelift_sm_p = adir / "prelift_state_map.json"
    arch_map_p = adir / "arch_map.json"

    # Stage A+: 0-token structural word-lifting (prelift.v + state_map + arch_map)
    wl_summary: dict[str, Any] = {}
    conv_json = adir / "stage_a" / "converted.json"
    if not prelift_v_p.is_file() or not prelift_sm_p.is_file():
        rem_wl = max(10.0, min(90.0, timeout - (time.monotonic() - t0) - 10.0))
        try:
            wl = wordlift_netlist(
                netlist_p,
                top=meta["top"],
                cand_top=meta["candidate_top"],
                out_v=prelift_v_p,
                out_state_map=prelift_sm_p,
                clock_port=meta["clock"],
                reset_port=rst_name,
                reset_active=rst_act,
                cells_path=cells_arg,
                converted_json_path=conv_json if conv_json.is_file() else None,
                timeout_s=rem_wl,
            )
            wl_summary = {
                "ok": wl.ok,
                "rtl_cost": wl.rtl_cost,
                "c_ops": wl.c_ops,
                "c_state": wl.c_state,
                "n_arrays": wl.n_arrays,
                "n_adders": wl.n_adders,
                "n_vector_wires": wl.n_vector_wires,
                "state_map_entries": wl.state_map_entries,
                "elapsed_s": wl.elapsed_s,
            }
        except Exception as exc:
            wl_summary = {"skipped": str(exc)[:300]}

    dossier_text = dossier_md_p.read_text(encoding="utf-8", errors="replace") if dossier_md_p.is_file() else ""
    folded_inline = _read_inline_folded(folded_p)
    arch_summary = None
    if folded_inline is None and arch_map_p.is_file():
        try:
            arch_summary = json.loads(arch_map_p.read_text(encoding="utf-8"))
        except Exception:
            arch_summary = None
    cones_idx = json.loads(cones_idx_p.read_text(encoding="utf-8")) if cones_idx_p.is_file() else []

    files_map = {
        k: str(p)
        for k, p in (
            ("dossier_md", dossier_md_p),
            ("folded_cones_v", folded_p),
            ("prelift_v", prelift_v_p),
            ("prelift_state_map_json", prelift_sm_p),
            ("arch_map_json", arch_map_p),
            ("cones_index_json", cones_idx_p),
        )
        if p.is_file()
    }

    base_payload: dict[str, Any] = {
        "circuit_kind": "sequential",
        "analysis_dir": str(adir),
        "analysis_files": files_map,
        "cone_count": len(cones_idx),
        "dossier_summary": dossier_text[:8000],
        "wordlift_summary": wl_summary,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }
    if folded_inline is not None:
        base_payload["folded_cones_inline"] = folded_inline
    else:
        base_payload["cones_preview"] = [
            {
                "cone_id": c["cone_id"],
                "target": c.get("target_name") or c["cone_id"],
                "out_w": c["out_width"],
                "gates": c["n_gates"],
            }
            for c in cones_idx[:20]
        ]
        if isinstance(arch_summary, dict):
            base_payload["arch_summary"] = (
                arch_summary if len(json.dumps(arch_summary)) <= 6144
                else {"keys": list(arch_summary.keys()), "path": str(arch_map_p)}
            )

    # Try certifying prelift.v as an anchored proved baseline when budget permits
    rem = timeout - (time.monotonic() - t0)
    if certify_baseline and prelift_v_p.is_file() and rem >= 12.0 and not (cancel and cancel.is_set()):
        prelift_text = prelift_v_p.read_text(encoding="utf-8", errors="replace")
        sm = None
        if prelift_sm_p.is_file():
            try:
                sm = json.loads(prelift_sm_p.read_text(encoding="utf-8"))
            except Exception:
                sm = None
        audit = _build_seq_cost_audit(prelift_text, meta)
        proof = prove_seq_direct(
            gold=gold,
            cand_verilog=prelift_v_p,
            cand_top=meta["candidate_top"],
            clock_port=meta["clock"],
            reset_port=rst_name,
            reset_active=rst_act,
            output_masks=meta.get("output_masks") or None,
            state_map=sm,
            try_bijection=True,
            prefer_bijection=True,
            timeout=max(10.0, rem - 2.0),
            cosim_cycles=1200,
            run_crosscheck=False,
        )
        if proof.ok and proof.certificate is not None:
            art_sha = hashlib.sha256(prelift_text.encode("utf-8")).hexdigest()
            qa = bool(audit.get("passes_reduction_threshold"))
            slim_audit = audit if qa else {
                k: audit[k]
                for k in (
                    "status", "candidate_cost", "c_ops", "c_state",
                    "original_gate_count", "max_allowed_cost", "reduction_pct",
                    "passes_reduction_threshold", "quality_warning",
                )
                if k in audit
            }
            res = dict(
                base_payload,
                status="proved",
                artifact_status="proved",
                is_prelift_scaffold=not qa,
                scope=SEQ_PROOF_SCOPE,
                original_source_sha256=_source_sha(inputs_dir, target),
                candidate_verilog=prelift_text,
                outputs_total=sum(1 for p in meta["ports"] if p["direction"] == "output"),
                proved_outputs=sum(1 for p in meta["ports"] if p["direction"] == "output"),
                artifact_proof={
                    "status": "proved",
                    "artifact_sha256": art_sha,
                    "engine": proof.engine,
                    "cosim_cycles": proof.cosim_cycles,
                    "certificate": proof.certificate.to_dict(),
                    "certified_cand_ni_ffs": proof.certified_cand_ni_ffs,
                    "state_map_path": str(prelift_sm_p) if prelift_sm_p.is_file() else None,
                },
                rtl_cost_audit=slim_audit,
                quality_accepted=qa,
                elapsed_s=round(time.monotonic() - t0, 3),
            )
            if slim_audit.get("quality_warning"):
                res["quality_warning"] = slim_audit["quality_warning"]
            res["next_step"] = (
                "Prelift baseline proved and <=30% cost! Export via export_artifact and optionally optimize up to 3 rounds via check_rtl_rewrite."
                if qa
                else (
                    "Prelift scaffold is proved in the ledger (is_prelift_scaffold=True, cost > 30%). "
                    "NEVER call export_artifact on this prelift scaffold — simply keep its evidence_id & artifact_sha256 "
                    "in memory as parent for check_rtl_rewrite, read dossier_summary / folded_cones_v (or folded_cones_inline), "
                    "author compact behavioral RTL, and certify via check_rtl_rewrite or check_rtl."
                )
            )
            return res

    base_payload["status"] = "observed"
    base_payload["elapsed_s"] = round(time.monotonic() - t0, 3)
    base_payload["next_step"] = (
        "Inspect dossier_md, folded_cones_v, prelift_v, and cones via invoke('seq_cone'/'seq_table'/'seq_check_cone'), "
        "author behavioral RTL, and verify via check_rtl."
    )
    return base_payload


def _seq_check_artifact(
    inputs_dir: Path,
    target: dict[str, Any],
    verify_cache_dir: str | Path,
    *,
    verilog: str,
    sim_only: bool = False,
    strategy: dict[str, Any] | None = None,
    timeout: float = 180.0,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    gold, _ = _ensure_gold(inputs_dir, target, verify_cache_dir, timeout=min(45.0, max(15.0, timeout * 0.25)))
    meta = target["seq_meta"]
    rst = meta.get("reset") or {}
    rst_name = rst.get("name")
    rst_act = rst.get("active")
    cand_top = meta["candidate_top"]
    out_cnt = sum(1 for p in meta["ports"] if p["direction"] == "output")
    audit = _build_seq_cost_audit(verilog, meta)
    art_sha = hashlib.sha256(verilog.encode("utf-8")).hexdigest()
    src_sha = _source_sha(inputs_dir, target)
    state_map = _extract_state_map(strategy)

    if sim_only:
        sim = run_sim_diff(
            gold,
            verilog,
            cand_top=cand_top,
            clock_port=meta["clock"],
            reset_port=rst_name,
            reset_active=rst_act,
            output_masks=meta.get("output_masks") or None,
            cycles=1200,
            seed=13579,
            history=16,
            timeout=max(10.0, timeout - (time.monotonic() - t0)),
            cancel=cancel,
        )
        st = sim.get("status", "error")
        out: dict[str, Any] = {
            "status": st,
            "circuit_kind": "sequential",
            "sim_only": True,
            "artifact_status": st,
            "original_source_sha256": src_sha,
            "artifact_sha256": art_sha,
            "rtl_cost_audit": audit,
            "quality_accepted": False,
            "cosim_passed": bool(sim.get("cosim_passed")),
            "elapsed_s": round(time.monotonic() - t0, 3),
        }
        for k in ("mismatches", "trace", "reason", "stage", "note"):
            if k in sim:
                out[k] = sim[k]
        if audit.get("quality_warning"):
            out["quality_warning"] = audit["quality_warning"]
        return out

    with tempfile.TemporaryDirectory(prefix="netx-seq-chk-") as td:
        cand_p = Path(td) / f"{cand_top}.v"
        cand_p.write_text(verilog, encoding="utf-8")
        rem = max(10.0, timeout - (time.monotonic() - t0) - 2.0)
        proof = prove_seq_direct(
            gold=gold,
            cand_verilog=cand_p,
            cand_top=cand_top,
            clock_port=meta["clock"],
            reset_port=rst_name,
            reset_active=rst_act,
            output_masks=meta.get("output_masks") or None,
            state_map=state_map,
            try_bijection=True,
            prefer_bijection=bool(state_map is not None),
            timeout=rem,
            cosim_cycles=5000,
            run_crosscheck=False,
        )

    if proof.ok and proof.certificate is not None:
        qa = bool(audit.get("passes_reduction_threshold"))
        res: dict[str, Any] = {
            "status": "proved",
            "circuit_kind": "sequential",
            "artifact_status": "proved",
            "scope": SEQ_PROOF_SCOPE,
            "original_source_sha256": src_sha,
            "candidate_verilog": verilog,
            "outputs_total": out_cnt,
            "proved_outputs": out_cnt,
            "artifact_proof": {
                "status": "proved",
                "artifact_sha256": art_sha,
                "engine": proof.engine,
                "cosim_cycles": proof.cosim_cycles,
                "certificate": proof.certificate.to_dict(),
                "certified_cand_ni_ffs": proof.certified_cand_ni_ffs,
            },
            "rtl_cost_audit": audit,
            "quality_accepted": qa,
            "verifications_completed": [
                "yosys_elaboration",
                "iverilog_g2012_cosim_5000_cycles",
                "unbounded_1_reset_cycle_formal_sec",
                "pyslang_seq_rtl_cost_audit",
            ],
            "next_step": (
                "PROVED & PASSED (<=30% SeqRTLCost)! All checks (Yosys, iverilog -g2012 co-sim, unbounded 1-reset-cycle SEC, and SeqRTLCost audit) "
                "are complete. Export via export_artifact; do NOT re-run check_rtl, audit_rtl_cost, iverilog, or yosys afterwards. "
                "Stop immediately if near-minimal, or run at most 3 cost-cutting check_rtl_rewrite refinements."
                if qa
                else "PROVED against original netlist (cost > 30%). Keep evidence_id & artifact_sha256 and reduce cost via check_rtl_rewrite targeting top_cost_lines."
            ),
            "elapsed_s": round(time.monotonic() - t0, 3),
        }
        if audit.get("quality_warning"):
            res["quality_warning"] = audit["quality_warning"]
        return res

    if proof.status == "different":
        sim_trace = None
        if proof.engine == "iverilog_cosim":
            sd = run_sim_diff(
                gold,
                verilog,
                cand_top=cand_top,
                clock_port=meta["clock"],
                reset_port=rst_name,
                reset_active=rst_act,
                output_masks=meta.get("output_masks") or None,
                cycles=400,
                seed=1,
                history=16,
                timeout=20.0,
                cancel=cancel,
            )
            sim_trace = sd.get("trace")
        return {
            "status": "refuted",
            "circuit_kind": "sequential",
            "artifact_status": "refuted",
            "original_source_sha256": src_sha,
            "engine": proof.engine,
            "cex_summary": proof.cex_summary,
            "detail": proof.detail,
            "sim_diff_trace": sim_trace,
            "rtl_cost_audit": audit,
            "quality_accepted": False,
            "elapsed_s": round(time.monotonic() - t0, 3),
        }

    st = "error" if proof.status == "error" else "unknown"
    return {
        "status": st,
        "circuit_kind": "sequential",
        "artifact_status": st,
        "original_source_sha256": src_sha,
        "engine": proof.engine,
        "cosim_passed": proof.cosim_passed,
        "detail": proof.detail,
        "reason": proof.detail,
        "rtl_cost_audit": audit,
        "quality_accepted": False,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def _seq_check_rewrite(
    inputs_dir: Path,
    target: dict[str, Any],
    verify_cache_dir: str | Path,
    selected_artifact: dict[str, Any],
    *,
    verilog: str | None = None,
    refactor_control: bool = False,
    strategy: dict[str, Any] | None = None,
    timeout: float = 180.0,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    _, seq_root = _ensure_gold(inputs_dir, target, verify_cache_dir, timeout=min(30.0, max(10.0, timeout * 0.2)))
    meta = target["seq_meta"]
    cand_top = meta["candidate_top"]
    out_cnt = sum(1 for p in meta["ports"] if p["direction"] == "output")
    src_sha = _source_sha(inputs_dir, target)

    cert_dict = selected_artifact.get("certificate")
    if not isinstance(cert_dict, dict):
        raise ValueError("sequential check_rewrite requires a baseline evidence record carrying a SeqCertificate")
    parent_cert = SeqCertificate(**cert_dict)
    base_verilog = selected_artifact["verilog"]
    parent_ni = selected_artifact.get("certified_cand_ni_ffs")
    state_map = _extract_state_map(strategy)

    with tempfile.TemporaryDirectory(prefix="netx-seq-rw-") as td:
        tdir = Path(td)
        base_p = tdir / "base.v"
        base_p.write_text(base_verilog, encoding="utf-8")
        rem = max(10.0, timeout - (time.monotonic() - t0) - 2.0)

        if refactor_control:
            out_p = tdir / "refactored.v"
            if verilog is None:
                ok_ref, proof = certify_control_refactor(
                    parent_cert=parent_cert,
                    base_verilog=base_p,
                    out_verilog=out_p,
                    cache_dir=seq_root / "trans_cache",
                    timeout=rem,
                )
            else:
                from netx.seq.kernel import _try_refactor_seq_comb_section

                ref_txt = _try_refactor_seq_comb_section(verilog, top=cand_top) or verilog
                out_p.write_text(ref_txt, encoding="utf-8")
                proof = prove_seq_trans(
                    parent_cert=parent_cert,
                    base_verilog=base_p,
                    cand_verilog=out_p,
                    cache_dir=seq_root / "trans_cache",
                    cand_top=cand_top,
                    state_map=state_map,
                    certified_gold_ni_ffs=parent_ni,
                    prefer_bijection=True,
                    timeout=rem,
                    cosim_cycles=5000,
                    rule="SEQ_REFACTOR",
                )
                ok_ref = proof.ok
            if ok_ref and proof is not None and proof.ok and out_p.is_file():
                final_verilog = out_p.read_text(encoding="utf-8")
                audit = _build_seq_cost_audit(final_verilog, meta)
                art_sha = hashlib.sha256(final_verilog.encode("utf-8")).hexdigest()
                qa = bool(audit.get("passes_reduction_threshold"))
                res: dict[str, Any] = {
                    "status": "proved",
                    "circuit_kind": "sequential",
                    "artifact_status": "proved",
                    "refactor_control": True,
                    "scope": SEQ_PROOF_SCOPE,
                    "original_source_sha256": src_sha,
                    "candidate_verilog": final_verilog,
                    "outputs_total": out_cnt,
                    "proved_outputs": out_cnt,
                    "artifact_proof": {
                        "status": "proved",
                        "artifact_sha256": art_sha,
                        "engine": proof.engine,
                        "cosim_cycles": proof.cosim_cycles,
                        "certificate": proof.certificate.to_dict() if proof.certificate else None,
                        "certified_cand_ni_ffs": proof.certified_cand_ni_ffs,
                        "parent_evidence_id": selected_artifact.get("evidence_id"),
                    },
                    "rtl_cost_audit": audit,
                    "quality_accepted": qa,
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
                if audit.get("quality_warning"):
                    res["quality_warning"] = audit["quality_warning"]
                return res
            return {
                "status": "unknown",
                "circuit_kind": "sequential",
                "artifact_status": "unknown",
                "refactor_control": True,
                "reason": proof.detail if proof is not None else "no strictly cheaper control-flow refactor found",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }

        if not verilog:
            raise ValueError("verilog is required when refactor_control=False")
        cand_p = tdir / "cand.v"
        cand_p.write_text(verilog, encoding="utf-8")
        audit = _build_seq_cost_audit(verilog, meta)
        art_sha = hashlib.sha256(verilog.encode("utf-8")).hexdigest()

        proof = prove_seq_trans(
            parent_cert=parent_cert,
            base_verilog=base_p,
            cand_verilog=cand_p,
            cache_dir=seq_root / "trans_cache",
            cand_top=cand_top,
            state_map=state_map,
            certified_gold_ni_ffs=parent_ni,
            prefer_bijection=True,
            timeout=rem,
            cosim_cycles=5000,
        )

    if proof.ok and proof.certificate is not None:
        qa = bool(audit.get("passes_reduction_threshold"))
        res = {
            "status": "proved",
            "circuit_kind": "sequential",
            "artifact_status": "proved",
            "scope": SEQ_PROOF_SCOPE,
            "original_source_sha256": src_sha,
            "candidate_verilog": verilog,
            "outputs_total": out_cnt,
            "proved_outputs": out_cnt,
            "artifact_proof": {
                "status": "proved",
                "artifact_sha256": art_sha,
                "engine": proof.engine,
                "cosim_cycles": proof.cosim_cycles,
                "certificate": proof.certificate.to_dict(),
                "certified_cand_ni_ffs": proof.certified_cand_ni_ffs,
                "parent_evidence_id": selected_artifact.get("evidence_id"),
            },
            "rtl_cost_audit": audit,
            "quality_accepted": qa,
            "verifications_completed": [
                "yosys_elaboration",
                "iverilog_g2012_cosim_5000_cycles",
                "unbounded_1_reset_cycle_formal_sec_transitive",
                "pyslang_seq_rtl_cost_audit",
            ],
            "next_step": (
                "PROVED & PASSED (<=30% SeqRTLCost) transitively against the original netlist via LCF SEQ_TRANS! "
                "All checks (Yosys, iverilog -g2012 co-sim, unbounded SEC, SeqRTLCost audit) are complete. "
                "Export via export_artifact and finish immediately (or continue within the 3-attempt refinement cap); "
                "NEVER re-run check_rtl, audit_rtl_cost, iverilog, or yosys after export_artifact."
                if qa
                else "PROVED transitively against original netlist (cost > 30%). Continue reducing cost via check_rtl_rewrite targeting top_cost_lines."
            ),
            "elapsed_s": round(time.monotonic() - t0, 3),
        }
        if audit.get("quality_warning"):
            res["quality_warning"] = audit["quality_warning"]
        return res

    if proof.status == "different":
        return {
            "status": "refuted",
            "circuit_kind": "sequential",
            "artifact_status": "refuted",
            "original_source_sha256": src_sha,
            "engine": proof.engine,
            "cex_summary": proof.cex_summary,
            "detail": proof.detail,
            "rtl_cost_audit": audit,
            "quality_accepted": False,
            "elapsed_s": round(time.monotonic() - t0, 3),
        }

    st = "error" if proof.status == "error" else "unknown"
    return {
        "status": st,
        "circuit_kind": "sequential",
        "artifact_status": st,
        "original_source_sha256": src_sha,
        "engine": proof.engine,
        "cosim_passed": proof.cosim_passed,
        "detail": proof.detail,
        "reason": proof.detail,
        "rtl_cost_audit": audit,
        "quality_accepted": False,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }


def dispatch_sequential_operation(
    operation: str,
    arguments: dict[str, Any],
    *,
    inputs_dir: Path,
    target: dict[str, Any],
    verify_cache_dir: str | Path,
    selected_artifact: dict[str, Any] | None = None,
    deadline_monotonic: float | None = None,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Single entry point used by `netx.application.worker` for sequential sessions."""
    rem = max(5.0, (deadline_monotonic - time.monotonic())) if deadline_monotonic is not None else 180.0
    if operation == "overview":
        return _seq_overview(inputs_dir, target, verify_cache_dir, timeout=min(60.0, rem))
    if operation == "audit_cost":
        return _seq_audit_cost(inputs_dir, target, arguments["verilog"])
    if operation in ("recover_portfolio", "seq_recover"):
        return _seq_recover(
            inputs_dir,
            target,
            verify_cache_dir,
            timeout=rem,
            certify_baseline=bool(arguments.get("certify_baseline", True)),
            cancel=cancel,
        )
    if operation == "check_artifact":
        return _seq_check_artifact(
            inputs_dir,
            target,
            verify_cache_dir,
            verilog=arguments["verilog"],
            sim_only=bool(arguments.get("sim_only", False)),
            strategy=arguments.get("strategy"),
            timeout=rem,
            cancel=cancel,
        )
    if operation == "check_rewrite":
        if not selected_artifact:
            raise ValueError("check_rewrite requires a proved baseline artifact")
        return _seq_check_rewrite(
            inputs_dir,
            target,
            verify_cache_dir,
            selected_artifact,
            verilog=arguments.get("verilog"),
            refactor_control=bool(arguments.get("refactor_control", False)),
            strategy=arguments.get("strategy"),
            timeout=rem,
            cancel=cancel,
        )

    # White-box sequential probes
    seq_root = _seq_cache_root(verify_cache_dir, target["target_digest"])
    adir = seq_root / "analysis"
    if operation == "seq_cone":
        return inspect_cone(adir, arguments.get("cone_id"))
    if operation == "seq_check_cone":
        return check_cone_equiv(
            adir,
            arguments["cone_id"],
            arguments["verilog"],
            timeout=min(45.0, rem),
            cancel=cancel,
        )
    if operation == "seq_table":
        return extract_cone_table(
            adir,
            arguments["cone_id"],
            max_inputs=int(arguments.get("max_inputs", 8)),
            timeout=min(30.0, rem),
            cancel=cancel,
        )
    if operation == "seq_sim_diff":
        gold, _ = _ensure_gold(inputs_dir, target, verify_cache_dir, timeout=min(30.0, rem * 0.4))
        meta = target["seq_meta"]
        rst = meta.get("reset") or {}
        return run_sim_diff(
            gold,
            arguments["verilog"],
            cand_top=meta["candidate_top"],
            clock_port=meta["clock"],
            reset_port=rst.get("name"),
            reset_active=rst.get("active"),
            output_masks=meta.get("output_masks") or None,
            cycles=int(arguments.get("cycles", 400)),
            seed=int(arguments.get("seed", 1)),
            history=int(arguments.get("history", 16)),
            timeout=min(45.0, rem),
            cancel=cancel,
        )
    if operation == "seq_step_diff":
        gold, _ = _ensure_gold(inputs_dir, target, verify_cache_dir, timeout=min(30.0, rem * 0.4))
        meta = target["seq_meta"]
        rst = meta.get("reset") or {}
        sm = _extract_state_map({"state_map": arguments.get("state_map"), "state_map_path": arguments.get("state_map_path")})
        return run_step_diff(
            gold,
            arguments["verilog"],
            cand_top=meta["candidate_top"],
            clock_port=meta["clock"],
            reset_port=rst.get("name"),
            reset_active=rst.get("active"),
            output_masks=meta.get("output_masks") or None,
            state_map=sm,
            timeout=min(90.0, rem),
            cancel=cancel,
        )
    raise ValueError(f"unsupported sequential operation: {operation!r}")
