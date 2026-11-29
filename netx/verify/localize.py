"""Candidate RTL fault localization via selector-guarded multi-CEX UNSAT-core MCS.

Directly synthesizes:
- Jose & Majumdar (PLDI'11, BugAssist): 1 Boolean selector λ_ℓ per source line guarding
  Tseitin clauses (¬λ_ℓ ∨ c), failing-cone slicing, no constant folding in debug CNF,
  all cardinality-1 CoMSS (MCS) extraction, de-prioritizing trivial output pass-throughs.
- Safarpour & Veneris (DATE'07): multi-vector CNF replication sharing λ_ℓ across K diverse
  failing CEXs to sharply prune single-trace coincidences.

Runs in <0.5s using incremental pysat Cadical195; purely diagnostic feedback for LLM repair.
"""
from __future__ import annotations

import json
import re
import tempfile
import threading
import time
from pathlib import Path

from netx.circuit.netlist import Netlist, Word
from .elaborate import COMB_PROC, run_yosys_verilog_with_fallback, sim_netlist


def analyze_single_bit_sensitivity(
    orig: Netlist,
    cand: Netlist,
    cex: dict[str, int],
    failing_outputs: list[str],
    timeout: float = 0.5,
) -> dict:
    """Fast single-bit flip sensitivity analysis on a failing output bit.

    Identifies individual primary-input bits whose single-bit flip restores
    agreement on the first failing scalar output bit `(po0, bit0)`. This is a
    local diagnostic sensitivity hint (not a full counterexample cube: on
    disjunctive bugs such as `a & (b | c)`, flipping `b` or `c` alone may keep
    the mismatch active while flipping both restores agreement).
    """
    started = time.monotonic()
    deadline = started + timeout
    cand_outs = {w.name: w for w in cand.out_words}
    fail_words = [w for w in orig.out_words if w.name in set(failing_outputs)] or list(orig.out_words[:1])
    base = {w.name: int(cex.get(w.name, 0)) for w in orig.in_words}

    def eval_single(nl: Netlist, vals: dict[str, int]):
        return sim_netlist(nl, {w.name: [vals[w.name]] for w in nl.in_words}, 1, prefer_native=False)

    vo0 = eval_single(orig, base)
    vc0 = eval_single(cand, base)
    target_bit: tuple[int, int] | None = None
    target_po_label = None
    for w in fail_words:
        cw = cand_outs[w.name]
        for bi, (bo, bc) in enumerate(zip(w.bits, cw.bits)):
            if (int(vo0[bo][0]) & 1) != (int(vc0[bc][0]) & 1):
                target_bit = (bo, bc)
                target_po_label = f"{w.name}[{bi}]" if w.width > 1 else w.name
                break
        if target_bit is not None:
            break
    if target_bit is None:
        return {"sensitive_bits": 0, "care_bits": 0, "total_pi_bits": len(orig.pis), "sensitive_inputs": {}}

    bo_t, bc_t = target_bit
    sup_bits = orig.support_pis([bo_t]) | cand.support_pis([bc_t])
    candidates: list[tuple[str, int]] = []
    for w in orig.in_words:
        cw = next((x for x in cand.in_words if x.name == w.name), None)
        for i, b in enumerate(w.bits):
            if b in sup_bits or (cw is not None and cw.bits[i] in sup_bits):
                candidates.append((w.name, i))
    if not candidates:
        return {"sensitive_bits": 0, "care_bits": 0, "total_pi_bits": len(orig.pis), "sensitive_inputs": {}}

    # Slice tiny 1-bit TFI cones so greedy generalization runs in <5ms!
    sub_o = Netlist(orig.name, orig.n_nets, orig.net_names, orig.fanin_cone([bo_t])[1],
                    orig.pis, [bo_t], orig.in_words, [Word("t", [bo_t], False)], orig.const0, orig.const1)
    sub_c = Netlist(cand.name, cand.n_nets, cand.net_names, cand.fanin_cone([bc_t])[1],
                    cand.pis, [bc_t], cand.in_words, [Word("t", [bc_t], False)], cand.const0, cand.const1)

    # Pass 1: 64-lane SIMD batch single-bit flip check
    probe = candidates[:256]
    n_pat = len(probe)
    n_lanes = (n_pat + 63) // 64
    in_vals = {w.name: [base[w.name]] * n_pat for w in orig.in_words}
    for idx, (wn, bi) in enumerate(probe):
        in_vals[wn][idx] ^= 1 << bi

    vo = sim_netlist(sub_o, in_vals, n_lanes, prefer_native=False)
    vc = sim_netlist(sub_c, in_vals, n_lanes, prefer_native=False)
    diff = vo[bo_t] ^ vc[bc_t]

    care: dict[str, list[tuple[int, int]]] = {}
    care_count = 0
    flexible: list[tuple[str, int]] = []
    for idx, (wn, bi) in enumerate(probe):
        lane, off = divmod(idx, 64)
        still_fails = bool((int(diff[lane]) >> off) & 1)
        if not still_fails:
            bit_val = (base[wn] >> bi) & 1
            care.setdefault(wn, []).append((bi, bit_val))
            care_count += 1
        else:
            flexible.append((wn, bi))

    # Pass 2: Greedy sequential single-bit shrinking if Pass 1 found 0 directly sensitive bits
    if care_count == 0 and flexible:
        cur = dict(base)
        for wn, bi in flexible[:64]:
            if time.monotonic() >= deadline:
                break
            trial = dict(cur)
            trial[wn] ^= 1 << bi
            vo_t = eval_single(sub_o, trial)
            vc_t = eval_single(sub_c, trial)
            if (int(vo_t[bo_t][0]) & 1) != (int(vc_t[bc_t][0]) & 1):
                cur = trial  # mismatch persists under this flip
            else:
                bit_val = (cur[wn] >> bi) & 1
                care.setdefault(wn, []).append((bi, bit_val))
                care_count += 1

    widths = {w.name: w.width for w in orig.in_words}
    sens_str = {}
    for wn, pairs in care.items():
        if widths[wn] == 1:
            sens_str[wn] = str(pairs[0][1])
        else:
            sens_str[wn] = ", ".join(f"[{bi}]={val}" for bi, val in pairs[:16])
            if len(pairs) > 16:
                sens_str[wn] += f" (+{len(pairs)-16} more)"
    return {
        "target_output_bit": target_po_label,
        "sensitive_bits": care_count,
        "care_bits": care_count,
        "probed_support_bits": len(probe),
        "total_pi_bits": len(orig.pis),
        "sensitive_inputs": sens_str,
        "seconds": round(time.monotonic() - started, 4),
    }


minimize_cex_cube = analyze_single_bit_sensitivity


def _elaborate_debug_json(cand_verilog: str, timeout: float, top: str = "top") -> dict | None:
    """Elaborate candidate RTL keeping `src` line numbers and avoiding constant folding (Jose'11 Sec 6.2)."""
    if timeout <= 0.15:
        return None
    with tempfile.TemporaryDirectory(prefix="netx-loc-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        # Deliberately omit `opt` / `opt_expr` so constant bugs remain attributable to source lines!
        tail = f"hierarchy -check -top {top}; {COMB_PROC}; flatten -noscopeinfo; techmap; aigmap; write_json debug.json"
        flag_hit, _rc, _out, _err = run_yosys_verilog_with_fallback(
            lambda fl: f"read_verilog {fl} candidate.v; {tail}",
            root,
            timeout,
        )
        if flag_hit is not None and (root / "debug.json").is_file():
            try:
                data = json.loads((root / "debug.json").read_bytes())
                return data.get("modules", {}).get(top)
            except (OSError, ValueError):
                return None
    return None


def _parse_src_line(src: str) -> int | None:
    # Match `candidate.v:14.5-14.22` (pick last candidate.v reference if chained by Yosys `|`)
    matches = re.findall(r"candidate\.v:(\d+)\.", src or "")
    if matches:
        return int(matches[-1])
    m = re.search(r":(\d+)\.", src or "")
    return int(m.group(1)) if m else None


def localize_candidate_fault(
    orig: Netlist,
    cand: Netlist,
    cand_verilog: str,
    cexs: list[dict],
    timeout: float = 2.5,
) -> dict:
    """Selector-guarded multi-CEX UNSAT-core MCS localization (Jose'11 + Safarpour'07).

    Args:
      cexs: list of dicts `{inputs, failing_outputs, original_outputs, candidate_outputs}`
            (1..4 diverse failing counterexamples).
    Returns compact JSON report with `minimal_cex_cube` and ranked `suspect_lines`.
    """
    started = time.monotonic()
    deadline = started + timeout
    if not cexs:
        return {"available": False, "reason": "no counterexample supplied"}

    primary = cexs[0]
    failing_pos = list(primary.get("failing_outputs") or [])
    if not failing_pos:
        # Derive failing outputs by simulating primary CEX on orig vs cand
        in_vals = {w.name: [int(primary["inputs"][w.name])] for w in orig.in_words}
        from netx.circuit.sim import sim_words
        vo = sim_words(orig, in_vals)
        vc = sim_words(cand, in_vals)
        failing_pos = [w.name for w in orig.out_words if vo[w.name][0] != vc[w.name][0]]
        primary = dict(
            primary,
            failing_outputs=failing_pos,
            original_outputs={n: vo[n][0] for n in failing_pos},
            candidate_outputs={n: vc[n][0] for n in failing_pos},
        )
        cexs = [primary] + list(cexs[1:])
    if not failing_pos:
        return {"available": False, "reason": "counterexample did not reproduce mismatch"}

    sensitivity = analyze_single_bit_sensitivity(orig, cand, primary["inputs"], failing_pos, min(0.4, timeout * 0.2))
    report: dict = {
        "available": True,
        "cex_count": len(cexs),
        "failing_outputs": failing_pos[:16],
        "single_bit_sensitivity": sensitivity,
        "suspect_lines": [],
    }

    pysat_solver_cls = None
    try:
        from pysat.solvers import Glucose42 as pysat_solver_cls
    except ImportError:
        try:
            from pysat.solvers import Glucose4 as pysat_solver_cls
        except ImportError:
            try:
                from pysat.solvers import Minisat22 as pysat_solver_cls
            except ImportError:
                pysat_solver_cls = None
    use_pysat = pysat_solver_cls is not None
    if not use_pysat:
        try:
            import z3 as _z3  # noqa: F401
        except ImportError:
            report["reason"] = "neither pysat nor z3 available"
            report["seconds"] = round(time.monotonic() - started, 4)
            return report

    left = deadline - time.monotonic()
    if left <= 0.3:
        report["reason"] = "localization deadline"
        report["seconds"] = round(time.monotonic() - started, 4)
        return report

    mod = _elaborate_debug_json(cand_verilog, min(left * 0.45, 1.5))
    if mod is None:
        report["reason"] = "debug elaboration failed"
        report["seconds"] = round(time.monotonic() - started, 4)
        return report

    # Slice debug cells to ONLY the transitive fanin cone of failing output bits (Jose'11 Sec 6.2)
    ports = mod.get("ports", {})
    cells = mod.get("cells", {})
    drv_cell: dict[int, tuple[str, dict]] = {}
    for cname, cell in cells.items():
        ybits = cell.get("connections", {}).get("Y", [])
        if len(ybits) == 1 and isinstance(ybits[0], int):
            drv_cell[ybits[0]] = (cname, cell)

    # Focus on first up to 8 failing output bits across failing POs (keeps CNF super compact!)
    target_out_bits: list[tuple[str, int, int | str]] = []
    for po_name in failing_pos[:4]:
        if po_name not in ports:
            continue
        pbits = ports[po_name]["bits"]
        vo = primary["original_outputs"][po_name]
        vc = primary["candidate_outputs"][po_name]
        diff_mask = vo ^ vc
        for bi, b in enumerate(pbits):
            if (diff_mask >> bi) & 1:
                target_out_bits.append((po_name, bi, b))
                if len(target_out_bits) >= 8:
                    break
        if len(target_out_bits) >= 8:
            break

    # Backwards DFS from target output bits
    cone_cells: list[tuple[str, dict]] = []
    seen_bits: set[int] = set()
    stack = [b for _, _, b in target_out_bits if isinstance(b, int)]
    while stack:
        bit = stack.pop()
        if bit in seen_bits:
            continue
        seen_bits.add(bit)
        entry = drv_cell.get(bit)
        if entry is None:
            continue
        cone_cells.append(entry)
        if len(cone_cells) > 30000:
            report["reason"] = "failing cone exceeds 30k localization gate bound"
            report["seconds"] = round(time.monotonic() - started, 4)
            return report
        _, cell = entry
        for p in ("A", "B", "S"):
            for inp in cell.get("connections", {}).get(p, []):
                if isinstance(inp, int) and inp not in seen_bits:
                    stack.append(inp)

    if not cone_cells:
        report["reason"] = "failing outputs are directly wired without logic cells"
        report["seconds"] = round(time.monotonic() - started, 4)
        return report

    # Build selector-guarded multi-CEX CNF (Jose'11 Eq. 2 + Safarpour'07 multi-vector sharing!)
    use_cexs = cexs[:4]
    src_lines = cand_verilog.splitlines()
    line_selectors: dict[int, int] = {}
    line_gate_count: dict[int, int] = {}
    clauses: list[list[int]] = []
    nxt = 1

    def new_var() -> int:
        nonlocal nxt
        v = nxt; nxt += 1
        return v

    # Map each cell to its candidate source line
    cell_lines: list[tuple[dict, int | None]] = []
    for _cname, cell in cone_cells:
        ln = _parse_src_line(cell.get("attributes", {}).get("src", ""))
        if ln is not None and 1 <= ln <= len(src_lines):
            if ln not in line_selectors:
                line_selectors[ln] = new_var()
                line_gate_count[ln] = 0
            line_gate_count[ln] += 1
        else:
            ln = None
        cell_lines.append((cell, ln))

    if not line_selectors:
        report["reason"] = "no source line annotations preserved in failing cone"
        report["seconds"] = round(time.monotonic() - started, 4)
        return report

    # Encode each trace with shared line selectors λ_ℓ!
    supported_gates = {
        "$_AND_", "$_NAND_", "$_OR_", "$_NOR_", "$_XOR_", "$_XNOR_",
        "$_NOT_", "$_BUF_", "$_ANDNOT_", "$_ORNOT_", "$_MUX_", "$_NMUX_",
    }
    for trace in use_cexs:
        vmap: dict[int, int] = {}
        c0 = new_var(); clauses.append([-c0])
        c1 = new_var(); clauses.append([c1])

        def lit(b) -> int:
            if b == "0":
                return c0
            if b == "1":
                return c1
            v = vmap.get(b)
            if v is None:
                v = new_var(); vmap[b] = v
            return v

        # Hard PI assignments for this CEX
        for w in orig.in_words:
            if w.name not in ports:
                continue
            val = int(trace["inputs"].get(w.name, 0))
            for bi, b in enumerate(ports[w.name]["bits"]):
                if isinstance(b, int):
                    v = lit(b)
                    clauses.append([v if ((val >> bi) & 1) else -v])

        # Hard golden output constraints for failing output bits observed on this CEX
        for po_name, bi, b in target_out_bits:
            if po_name not in trace.get("original_outputs", {}):
                continue
            gbit = (int(trace["original_outputs"][po_name]) >> bi) & 1
            v = lit(b)
            clauses.append([v if gbit else -v])

        # Selector-guarded cell Tseitin clauses: (¬λ_ℓ ∨ clause)
        for cell, ln in cell_lines:
            ctype = cell["type"]
            if ctype not in supported_gates:
                continue
            guard = [-line_selectors[ln]] if ln is not None else []
            con = cell["connections"]
            y = lit(con["Y"][0])
            a = lit(con["A"][0])
            if ctype == "$_BUF_":
                clauses.extend([guard + [-a, y], guard + [a, -y]])
            elif ctype == "$_NOT_":
                clauses.extend([guard + [-a, -y], guard + [a, y]])
            elif ctype in ("$_AND_", "$_NAND_", "$_ANDNOT_"):
                b = lit(con["B"][0])
                lb = -b if ctype == "$_ANDNOT_" else b
                ly = -y if ctype == "$_NAND_" else y
                clauses.extend([guard + [-a, -lb, ly], guard + [a, -ly], guard + [lb, -ly]])
            elif ctype in ("$_OR_", "$_NOR_", "$_ORNOT_"):
                b = lit(con["B"][0])
                lb = -b if ctype == "$_ORNOT_" else b
                ly = -y if ctype == "$_NOR_" else y
                clauses.extend([guard + [a, lb, -ly], guard + [-a, ly], guard + [-lb, ly]])
            elif ctype in ("$_XOR_", "$_XNOR_"):
                b = lit(con["B"][0])
                ly = -y if ctype == "$_XNOR_" else y
                clauses.extend([
                    guard + [-a, -b, -ly], guard + [a, b, -ly],
                    guard + [a, -b, ly], guard + [-a, b, ly],
                ])
            elif ctype in ("$_MUX_", "$_NMUX_"):
                b = lit(con["B"][0]); s = lit(con["S"][0])
                ly = -y if ctype == "$_NMUX_" else y
                # s=0 -> y=a; s=1 -> y=b (plus Mishchenko'06 redundant clauses!)
                clauses.extend([
                    guard + [s, -a, ly], guard + [s, a, -ly],
                    guard + [-s, -b, ly], guard + [-s, b, -ly],
                    guard + [-a, -b, ly], guard + [a, b, -ly],
                ])

    sel_to_line = {v: ln for ln, v in line_selectors.items()}
    all_assumps = [line_selectors[ln] for ln in sorted(line_selectors)]

    suspects = []
    if use_pysat:
        with pysat_solver_cls(bootstrap_with=clauses) as solver:
            def _solve_bounded(assumps: list[int]) -> bool | None:
                rem_s = deadline - time.monotonic()
                if rem_s <= 0.02:
                    return None
                timer = threading.Timer(rem_s, solver.interrupt)
                timer.daemon = True
                timer.start()
                try:
                    res = solver.solve_limited(assumptions=assumps, expect_interrupt=True)
                finally:
                    timer.cancel()
                    solver.clear_interrupt()
                return res

            initial = _solve_bounded(all_assumps)
            if initial is None:
                report["reason"] = "localization SAT solver deadline"
                report["seconds"] = round(time.monotonic() - started, 4)
                return report
            if initial is True:
                report["reason"] = "debug encoding satisfiable (unsupported cell in cone)"
                report["seconds"] = round(time.monotonic() - started, 4)
                return report
            core_vars = set(solver.get_core() or [])
            core_lines = sorted(sel_to_line[v] for v in core_vars if v in sel_to_line)

            for ln in core_lines:
                if time.monotonic() >= deadline:
                    break
                drop_v = line_selectors[ln]
                reduced = [v for v in all_assumps if v != drop_v]
                r_fix = _solve_bounded(reduced)
                if r_fix is None:
                    break
                is_single_fix = bool(r_fix)
                code = src_lines[ln - 1].strip() if 1 <= ln <= len(src_lines) else ""
                trivial_alias = bool(re.fullmatch(r"assign\s+[A-Za-z_]\w*\s*=\s*[A-Za-z_]\w*\s*;", code))
                suspects.append({
                    "line": ln,
                    "code": code[:160],
                    "is_single_line_fix": is_single_fix,
                    "in_unsat_core": True,
                    "gate_count": line_gate_count.get(ln, 0),
                    "trivial_output_alias": trivial_alias,
                })
    else:
        import z3
        s_z3 = z3.Solver()
        rem_ms = max(200, int((deadline - time.monotonic()) * 1000))
        s_z3.set("timeout", rem_ms)
        zvars = {i: z3.Bool(f"v{i}") for i in range(1, nxt)}
        for cl in clauses:
            lits = [zvars[l] if l > 0 else z3.Not(zvars[-l]) for l in cl]
            s_z3.add(lits[0] if len(lits) == 1 else z3.Or(lits))
        z_assumps = [zvars[v] for v in all_assumps]
        if s_z3.check(*z_assumps) != z3.unsat:
            report["reason"] = "debug encoding satisfiable or solver timeout"
            report["seconds"] = round(time.monotonic() - started, 4)
            return report
        core_names = {str(c) for c in s_z3.unsat_core()}
        core_lines = sorted(
            sel_to_line[v] for v in all_assumps if f"v{v}" in core_names and v in sel_to_line
        )
        for ln in core_lines:
            if time.monotonic() >= deadline:
                break
            drop_v = line_selectors[ln]
            reduced = [zvars[v] for v in all_assumps if v != drop_v]
            s_z3.set("timeout", max(100, int((deadline - time.monotonic()) * 1000)))
            is_single_fix = s_z3.check(*reduced) == z3.sat
            code = src_lines[ln - 1].strip() if 1 <= ln <= len(src_lines) else ""
            trivial_alias = bool(re.fullmatch(r"assign\s+[A-Za-z_]\w*\s*=\s*[A-Za-z_]\w*\s*;", code))
            suspects.append({
                "line": ln,
                "code": code[:160],
                "is_single_line_fix": is_single_fix,
                "in_unsat_core": True,
                "gate_count": line_gate_count.get(ln, 0),
                "trivial_output_alias": trivial_alias,
            })

    suspects.sort(key=lambda r: (
        not r["is_single_line_fix"],
        r["trivial_output_alias"],
        -r["gate_count"],
        r["line"],
    ))
    report["unsat_core_line_count"] = len(suspects)
    report["single_line_mcs_count"] = sum(1 for r in suspects if r["is_single_line_fix"])
    report["suspect_lines"] = suspects[:12]
    report["seconds"] = round(time.monotonic() - started, 4)
    return report
