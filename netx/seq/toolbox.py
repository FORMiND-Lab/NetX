"""Hermetic in-sandbox CLI toolbox (`netx_seq.py`) for NetX-Seq LLM workers.

Deployed into the agent's opaque working directory with ZERO host repository paths
and ZERO references to compression ratio `R` or lift threshold `60%`.

Subcommands provided to the agent:
  - `verify <cand.v>`       : One-shot syntax/lint, exact port check, 1200-cycle
                              co-sim, unbounded 1-reset-cycle SEC, candidate-local
                              operator hotspot report, and automatic `_tmp/best_verified.v`
                              snapshot tracking.
  - `cone [rg|cone_id]`     : Show folded equations and exact cone port interface.
  - `check-cone <cid> <v>`  : Instant (~0.1s) local combinational CEC + SAT CEX.
  - `table <cid>`           : Instant exhaustive truth-table / hex-LUT extraction
                              for small combinational cones (<= 8 input bits).
  - `sim-diff <cand.v>`     : Cycle-by-cycle stimulus + gold-vs-cand trace up to
                              the first co-simulation mismatch.
"""

from __future__ import annotations

_TOOLBOX_SCRIPT = r'''#!/usr/bin/env python3
"""NetX-Seq Hermetic Verification & Analysis Toolbox."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time

os.environ["PATH"] = "/opt/oss-cad-suite/bin:/usr/local/bin:/usr/bin:/bin"
_ROOT = Path.cwd().resolve()
_TMP = (_ROOT / "_tmp").resolve()
_CACHE = (_ROOT / "_cache").resolve()
_TMP.mkdir(parents=True, exist_ok=True)
_CACHE.mkdir(parents=True, exist_ok=True)
os.environ["TMPDIR"] = str(_TMP)

_STRIP_RE = re.compile(r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\])*\"", re.DOTALL)
_OP_RE = re.compile(
    r"<<<|>>>|===|!==|==|!=|<=|>=|<<|>>|&&|\|\||~&|~\||~\^|\^~|\*\*|[&|^~+\-*/%<>!?:]"
)
_CASE_ITEM_RE = re.compile(
    r"^\s*(?:default|(?:[0-9]+'[bBoOdDhH][0-9a-fA-FxXzZ_?]+|[0-9]+|[A-Za-z_][A-Za-z0-9_$]*)"
    r"(?:\s*,\s*(?:[0-9]+'[bBoOdDhH][0-9a-fA-FxXzZ_?]+|[0-9]+|[A-Za-z_][A-Za-z0-9_$]*))*)\s*:",
)


def _child_preexec() -> None:
    try:
        os.setsid()
    except OSError:
        pass
    try:
        Path("/proc/self/oom_score_adj").write_text("500")
    except OSError:
        pass


def _kill_pg(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        pass
    time.sleep(0.15)
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass


def _run_proc(
    cmd: list[str],
    cwd: Path,
    timeout: float,
    cancel: threading.Event | None = None,
) -> tuple[int, str, bool]:
    """Run subprocess in its own process group (oom_score_adj=500), supporting timeout & cancel."""
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        preexec_fn=_child_preexec,
    )
    deadline = time.monotonic() + max(0.2, float(timeout))
    chunks: list[str] = []

    def _drain() -> None:
        assert proc.stdout is not None
        for ln in proc.stdout:
            if len(chunks) < 8000:
                chunks.append(ln)

    t_rd = threading.Thread(target=_drain, daemon=True)
    t_rd.start()
    timed_out = False
    cancelled = False
    try:
        while True:
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            try:
                proc.wait(timeout=min(0.15, rem))
                break
            except subprocess.TimeoutExpired:
                continue
        if timed_out or cancelled:
            _kill_pg(proc.pid)
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        t_rd.join(timeout=1.5)
    except BaseException:
        _kill_pg(proc.pid)
        raise
    out = "".join(chunks)
    if timed_out:
        return 124, out, True
    if cancelled:
        return 130, out, False
    return int(proc.returncode or 0), out, False


def _strip_preserve_lines(text: str) -> str:
    def _repl(m: re.Match[str]) -> str:
        s = m.group(0)
        return "\n" * s.count("\n") if s.startswith("/*") else ""
    return _STRIP_RE.sub(_repl, text)


def _analyze_candidate_ops(text: str, top_k: int = 8) -> dict:
    """Reference-free candidate-local operator audit + top-K hotspot lines."""
    clean = _strip_preserve_lines(text)
    raw_lines = text.splitlines()
    clean_lines = clean.splitlines()

    toks = _OP_RE.findall(clean)
    n_ternary = toks.count("?")
    n_colon = toks.count(":")

    n_case_items = 0
    in_case = 0
    hotspots: list[tuple[int, int, int, str]] = []
    for idx, cln in enumerate(clean_lines, start=1):
        s = cln.strip()
        if not s:
            continue
        if re.match(r"^(?:unique\s+|priority\s+)?case[xz]?\b", s):
            in_case += 1
        elif in_case > 0:
            if re.match(r"^endcase\b", s):
                in_case -= 1
            elif _CASE_ITEM_RE.match(cln):
                n_case_items += 1
        ltoks = _OP_RE.findall(cln)
        l_ops = len(ltoks) - ltoks.count(":")
        l_bool = cln.count("&") + cln.count("|") + cln.count("^") + cln.count("~")
        if l_ops >= 3 or l_bool >= 3:
            code = raw_lines[idx - 1].strip() if idx - 1 < len(raw_lines) else s
            if len(code) > 110:
                code = code[:107] + "..."
            hotspots.append((l_ops, l_bool, idx, code))

    n_all_ops = len(toks) - n_colon + n_case_items
    n_nonblocking = toks.count("<=")
    n_bool_char = clean.count("&") + clean.count("|") + clean.count("^") + clean.count("~")
    n_land = len(re.findall(r"&&", clean))
    n_lor = len(re.findall(r"\|\|", clean))
    n_bool_bw = n_bool_char - 2 * n_land - 2 * n_lor
    n_lines = sum(1 for ln in clean_lines if ln.strip())
    n_always = len(re.findall(r"\balways\b", clean))
    n_modules = len(re.findall(r"^\s*module\b", clean, re.MULTILINE))

    hotspots.sort(key=lambda x: (-x[0], -x[1], x[2]))
    stats: dict = {
        "total_ops": n_all_ops,
        "bool_ops": n_bool_char,
        "bitwise_ops": n_bool_bw,
        "logical_and_or": n_land + n_lor,
        "nonblocking_assigns": n_nonblocking,
        "ternary": n_ternary,
        "case_items": n_case_items,
        "always_blocks": n_always,
        "modules": n_modules,
        "lines": n_lines,
        "hotspots": [
            {"line": ln_no, "ops": ops, "bool_ops": bops, "code": code}
            for ops, bops, ln_no, code in hotspots[:top_k]
        ],
    }
    # Purely candidate-local structural hints (reference-free; aligns with NetX diminishing-returns discipline)
    flat_ctrl = n_land + n_lor + n_ternary
    if flat_ctrl >= 12 or n_bool_char >= 30:
        stats["polish_recommended"] = True
        stats["optimization_hint"] = (
            f"Flat boolean/ternary control logic dominates ({n_bool_char} bool chars, {flat_ctrl} &&/||/?:). "
            "Hoisting shared guards into structured always @* if/case blocks can cut control ops sharply."
        )
    elif n_nonblocking >= 24 and n_all_ops >= 40:
        stats["polish_recommended"] = True
        stats["optimization_hint"] = (
            f"Sequential assignments ({n_nonblocking} <=) are a major share of total_ops ({n_all_ops}). "
            "Pack reset vectors ({a,b} <= 0;), factor repeated lanes into one submodule, or use a clean "
            "two-process always @* next-state block (d = q; ... q <= d;) if it yields >=15% fewer ops."
        )
    if n_all_ops <= 18 and n_bool_char <= 4:
        stats["stop_hint"] = (
            "Already compact and clean — stop now unless a major structural simplification (>=15% fewer ops) exists."
        )
    return stats


def _rank_key(stats: dict) -> tuple[int, int, int]:
    return (int(stats["total_ops"]), int(stats["lines"]), int(stats["bool_ops"]))


def _rename_top(verilog_text: str, old_top: str, new_top: str) -> str | None:
    ren, cnt = re.subn(rf"(\bmodule\s+){re.escape(old_top)}(\b)", rf"\1{new_top}\2", verilog_text, count=1)
    return ren if cnt == 1 else None


def _load_meta() -> dict:
    return json.loads((_ROOT / "design_meta.json").read_text(encoding="utf-8"))


def _load_cone_index() -> list[dict]:
    p = _ROOT / "cones" / "index.json"
    if not p.is_file():
        return []
    return json.loads(p.read_text(encoding="utf-8"))


def _resolve_cone(name: str) -> dict | None:
    idx = _load_cone_index()
    for c in idx:
        if c["cone_id"] == name or c["target_name"] == name or c["cone_id"] == f"cone_{name}":
            return c
    return None


def _ensure_cached_gold(gold_v: Path, meta: dict) -> tuple[Path, Path]:
    """Elaborate immutable netlist.v ONCE into `_cache/gold_formal.v` and `_cache/gold_sim.v`."""
    gf = _CACHE / "gold_formal.v"
    gs = _CACHE / "gold_sim.v"
    if gold_v.resolve() == (_ROOT / "netlist.v").resolve() and gf.is_file() and gs.is_file():
        return gf, gs
    top = meta["top"]
    if gold_v.resolve() == (_ROOT / "netlist.v").resolve():
        ys = (
            f"read_verilog -formal -sv {gold_v}; hierarchy -check -top {top}; proc; flatten; opt_clean; "
            f"setattr -unset init w:*; rename {top} gold; write_verilog -noattr {gf}; "
            f"design -reset; "
            f"read_verilog -sv {gold_v}; hierarchy -top {top}; proc; flatten; opt_clean; "
            f"rename {top} __g; write_verilog -noattr {gs}"
        )
        rc, out, _ = _run_proc(["yosys", "-q", "-p", ys], _CACHE, 35.0)
        if rc == 0 and gf.is_file() and gs.is_file():
            return gf, gs
        raise RuntimeError(out[-600:])
    raise RuntimeError("non-default gold")


def _cosim(
    gold_v: Path,
    cand_v: Path,
    meta: dict,
    tdir: Path,
    *,
    cycles: int = 2400,
    seed: int = 13579,
    trace_history: int = 0,
) -> tuple[bool, str]:
    top = meta["top"]
    clk = meta["clock_port"]
    rst = meta.get("reset_port")
    rst_act = meta.get("reset_active")
    ports = meta["ports"]

    c_sim = tdir / "c_sim.v"
    if gold_v.resolve() == (_ROOT / "netlist.v").resolve():
        try:
            _, g_sim = _ensure_cached_gold(gold_v, meta)
        except Exception as exc:
            return False, str(exc)[-600:]
    else:
        g_sim = tdir / "g_sim.v"
        rc1, out1, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -sv {gold_v}; hierarchy -top {top}; proc; flatten; opt_clean; "
                f"rename {top} __g; write_verilog -noattr {g_sim}",
            ],
            tdir, 30.0,
        )
        if rc1 != 0:
            return False, out1[-600:]

    cand_txt = cand_v.read_text(encoding="utf-8", errors="replace")
    cand_ren = _rename_top(cand_txt, top, "__c")
    if cand_ren is not None:
        c_sim.write_text(cand_ren, encoding="utf-8")
    else:
        rc2, out2, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -sv {cand_v}; hierarchy -top {top}; proc; flatten; opt_clean; "
                f"rename {top} __c; write_verilog -noattr {c_sim}",
            ],
            tdir, 30.0,
        )
        if rc2 != 0:
            return False, out2[-600:]

    ins = [p for p in ports if p["direction"] == "input"]
    outs = [p for p in ports if p["direction"] == "output"]
    dins = [p for p in ins if p["name"] not in (clk, rst)]

    tb = ["`timescale 1ns/1ps", "module tb;"]
    tb.append(f"  reg {clk} = 0;")
    if rst:
        tb.append(f"  reg {rst} = {1 if rst_act == 1 else 0};")
    for p in dins:
        rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
        tb.append(f"  reg {rng}{p['name']} = 0;")
    for p in outs:
        rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
        tb.append(f"  wire {rng}g_{p['name']}, c_{p['name']};")

    gc = [f".{p['name']}({p['name']})" for p in ins] + [f".{p['name']}(g_{p['name']})" for p in outs]
    cc = [f".{p['name']}({p['name']})" for p in ins] + [f".{p['name']}(c_{p['name']})" for p in outs]
    tb.append(f"  __g u_g({', '.join(gc)});")
    tb.append(f"  __c u_c({', '.join(cc)});")
    tb.append(f"  integer cyc, seed = {int(seed)}, mm = 0;")
    tb.append("  initial begin")
    if rst:
        a = 1 if rst_act == 1 else 0
        tb.append(f"    {rst} = 1'b{a}; {clk} = 0; #5; {clk} = 1; #5; {clk} = 0; #1; {rst} = 1'b{1-a};")
    else:
        tb.append(f"    {clk} = 0; #5; {clk} = 1; #5; {clk} = 0; #1;")

    in_fmt = " ".join(f"{p['name']}=%h" for p in ([p for p in ins if p["name"] == rst] + dins)[:10])
    in_args = ", ".join(p["name"] for p in ([p for p in ins if p["name"] == rst] + dins)[:10])

    tb.append(f"    for (cyc = 1; cyc <= {int(cycles)}; cyc = cyc + 1) begin")
    if rst:
        a = 1 if rst_act == 1 else 0
        # Keep the first 1800 cycles reset-free so long dividers/UART frames complete,
        # then test mid-run async reset once at cycle 1801.
        tb.append(f"      if (cyc == 1801) {rst} = 1'b{a}; else {rst} = 1'b{1-a};")
    for p in dins:
        w = p["width"]
        if w <= 32:
            tb.append(f"      {p['name']} = $random(seed);")
        else:
            tb.append(f"      {p['name']} = {{{', '.join('$random(seed)' for _ in range((w+31)//32))}}};")
    tb.append(f"      #1; {clk} = 1; #4;")

    if trace_history > 0:
        out_fmt = " ".join(f"{p['name']}=%h/%h" for p in outs[:8])
        out_args = ", ".join(f"g_{p['name']}, c_{p['name']}" for p in outs[:8])
        all_fmt = f"TRACE cyc=%0d {in_fmt} | {out_fmt}"
        all_args = ", ".join(x for x in ["cyc", in_args, out_args] if x)
        tb.append(f'      $display("{all_fmt}", {all_args});')

    for p in outs:
        pn = p["name"]
        if in_args:
            tb.append(
                f'      if (g_{pn} !== c_{pn}) begin '
                f'if (mm < 4) $display("MISMATCH cyc=%0d port={pn} gold=%h cand=%h ({in_fmt})", cyc, g_{pn}, c_{pn}, {in_args}); '
                f'mm = mm + 1; end'
            )
        else:
            tb.append(
                f'      if (g_{pn} !== c_{pn}) begin '
                f'if (mm < 4) $display("MISMATCH cyc=%0d port={pn} gold=%h cand=%h", cyc, g_{pn}, c_{pn}); '
                f'mm = mm + 1; end'
            )
    stop_lim = 1 if trace_history > 0 else 4
    tb.append(f'      {clk} = 0; #4; if (mm >= {stop_lim}) begin $display("COSIM_FAIL"); $finish; end')
    tb.append("    end")
    tb.append('    if (mm == 0) $display("COSIM_PASS"); else $display("COSIM_FAIL"); $finish;')
    tb.append("  end")
    tb.append("endmodule")

    tb_p = tdir / "tb.v"
    tb_p.write_text("\n".join(tb) + "\n", encoding="utf-8")
    rc_c, out_c, _ = _run_proc(
        ["iverilog", "-g2012", "-o", str(tdir / "sim.vvp"), str(g_sim), str(c_sim), str(tb_p)],
        tdir, 25.0,
    )
    if rc_c != 0:
        return False, out_c[-600:]
    rc_r, out_r, to_r = _run_proc(["vvp", str(tdir / "sim.vvp")], tdir, 25.0)
    if to_r or rc_r != 0:
        return False, ("vvp timeout/error: " + out_r[-400:])
    if "COSIM_PASS" in out_r and "COSIM_FAIL" not in out_r:
        return True, "ok"
    if trace_history > 0:
        tlines = [ln for ln in out_r.splitlines() if ln.startswith("TRACE ") or ln.startswith("MISMATCH ")]
        return False, "\n".join(tlines[-(trace_history + 4):])
    mlines = [ln for ln in out_r.splitlines() if "MISMATCH" in ln]
    return False, "\n".join(mlines[:5]) or out_r[-400:]


def _formal_prove(gold_v: Path, cand_v: Path, meta: dict, tdir: Path, timeout_s: int = 90) -> tuple[str, str]:
    top = meta["top"]
    clk = meta["clock_port"]
    rst = meta.get("reset_port")
    rst_act = int(meta["reset_active"]) if rst is not None else None
    ports = meta["ports"]
    ins = [p for p in ports if p["direction"] == "input"]
    outs = [p for p in ports if p["direction"] == "output"]

    # Reuse cached init-stripped gold when verifying against netlist.v
    if gold_v.resolve() == (_ROOT / "netlist.v").resolve():
        try:
            gold_formal, _ = _ensure_cached_gold(gold_v, meta)
        except Exception as exc:
            return "error", str(exc)[-600:]
    else:
        gold_formal = tdir / "gold.v"
        r1, o1, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -formal -sv {gold_v}; hierarchy -check -top {top}; proc; flatten; opt_clean; "
                f"setattr -unset init w:*; rename {top} gold; write_verilog -noattr {gold_formal}",
            ],
            tdir, 30.0,
        )
        if r1 != 0:
            return "error", o1[-600:]

    gate_formal = tdir / "gate.v"
    r2, o2, _ = _run_proc(
        [
            "yosys", "-q", "-p",
            f"read_verilog -formal -sv {cand_v}; hierarchy -check -top {top}; proc; flatten; opt_clean; "
            f"setattr -unset init w:*; rename {top} gate; write_verilog -noattr {gate_formal}",
        ],
        tdir, 30.0,
    )
    if r2 != 0:
        return "error", o2[-600:]

    # 1. Sound 1-reset-cycle AIGER miter (with memory_map BEFORE aigmap!)
    dm = [f"module dp_miter({', '.join(p['name'] for p in ins)}, output trigger);"]
    for p in ins:
        rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
        dm.append(f"  input {rng}{p['name']};")
    dm.append("  reg started = 1'b0;")
    if rst is not None:
        dm.append(f"  wire rst_eff = !started ? 1'b{rst_act} : {rst};")
    for side in ("gold", "gate"):
        for i, p in enumerate(outs):
            rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
            dm.append(f"  wire {rng}{side}_o{i};")
        conns = [
            f".{p['name']}({'rst_eff' if (rst is not None and p['name'] == rst) else p['name']})"
            for p in ins
        ] + [f".{p['name']}({side}_o{i})" for i, p in enumerate(outs)]
        dm.append(f"  {side} u_{side}({', '.join(conns)});")
    diff = " || ".join(f"(gold_o{i} != gate_o{i})" for i in range(len(outs))) or "1'b0"
    if rst is not None:
        dm.append(f"  assign trigger = started && ({diff});")
    else:
        dm.append(f"  assign trigger = {diff};")
    dm += [f"  always @(posedge {clk}) started <= 1'b1;", "endmodule"]
    (tdir / "dp_miter.v").write_text("\n".join(dm) + "\n", encoding="utf-8")

    miter_aig = tdir / "miter.aig"
    ra, _, _ = _run_proc(
        [
            "yosys", "-q", "-p",
            f"read_verilog -formal -sv {gold_formal} {gate_formal} {tdir/'dp_miter.v'}; "
            "prep -top dp_miter -flatten; memory_map; async2sync; dffunmap; techmap; setundef -anyseq; "
            f"aigmap; opt_clean; write_aiger -zinit {miter_aig}",
        ],
        tdir, 45.0,
    )
    if ra == 0 and miter_aig.is_file() and miter_aig.stat().st_size > 0:
        # Parallel portfolio race: dprove || pdr (first definitive verdict kills sibling immediately!)
        race_budget = min(45.0, max(20.0, timeout_s * 0.55))
        cancel = threading.Event()
        lanes = [
            ("abc dprove", ["yosys-abc", "-c", f"read_aiger {miter_aig}; dprove"]),
            ("abc pdr", ["yosys-abc", "-c", f"read_aiger {miter_aig}; pdr"]),
        ]

        def _lane(name: str, cmd: list[str]) -> tuple[str, str]:
            _, out_l, to_l = _run_proc(cmd, tdir, race_budget, cancel=cancel)
            if not to_l:
                if any(k in out_l for k in ("Networks are equivalent", "Property proved", "UNSATISFIABLE")):
                    cancel.set()
                    return "equiv", name
                if any(k in out_l for k in ("Networks are not equivalent", "was asserted in frame", "SATISFIABLE")):
                    cancel.set()
                    return "different", f"{name} counterexample"
            return "unknown", name

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futs = [pool.submit(_lane, n, c) for n, c in lanes]
            for f in concurrent.futures.as_completed(futs):
                st, eng = f.result()
                if st in ("equiv", "different"):
                    cancel.set()
                    return st, eng

    # 2. SBY word-level fallback (`smtbmc bitwuzla`, then `abc pdr`)
    if gold_formal != (tdir / "gold.v"):
        (tdir / "gold.v").write_text(gold_formal.read_text(encoding="utf-8"), encoding="utf-8")
    miter = [f"module miter({', '.join(p['name'] for p in ins)});"]
    for p in ins:
        rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
        miter.append(f"  input {rng}{p['name']};")
    for side in ("gold", "gate"):
        for i, p in enumerate(outs):
            rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
            miter.append(f"  wire {rng}{side}_o{i};")
        conns = [f".{p['name']}({p['name']})" for p in ins] + [f".{p['name']}({side}_o{i})" for i, p in enumerate(outs)]
        miter.append(f"  {side} u_{side}({', '.join(conns)});")
    eq = " && ".join(f"(gold_o{i} == gate_o{i})" for i in range(len(outs))) or "1'b1"
    miter += ["  reg started = 0;", f"  always @(posedge {clk}) begin"]
    if rst is not None:
        miter.append(f"    if (!started) assume({rst} == 1'b{rst_act});")
        miter.append(f"    if (started) assert({eq});")
    else:
        miter.append(f"    assert({eq});")
    miter += ["    started <= 1;", "  end", "endmodule"]
    (tdir / "miter.sv").write_text("\n".join(miter) + "\n", encoding="utf-8")

    for eng, extra in [
        ("smtbmc bitwuzla", ""),
        ("abc pdr", "memory_map\ntechmap\nsetundef -anyseq\nopt_clean\n"),
    ]:
        sby_cfg = (
            f"[options]\nmode prove\ndepth 32\ntimeout {timeout_s}\n"
            f"[engines]\n{eng}\n"
            "[script]\nread_verilog -formal -sv gold.v gate.v miter.sv\n"
            "prep -top miter -flatten\nasync2sync\ndffunmap\n"
            + extra
            + "[files]\ngold.v\ngate.v\nmiter.sv\n"
        )
        sby_f = tdir / f"chk_{eng.replace(' ', '_')}.sby"
        sby_f.write_text(sby_cfg, encoding="utf-8")
        _, out_s, to_s = _run_proc(["sby", "-f", str(sby_f)], tdir, timeout_s + 10.0)
        if to_s:
            continue
        if "DONE (PASS" in out_s:
            return "equiv", eng
        if "DONE (FAIL" in out_s:
            return "different", f"{eng} counterexample"
    return "unknown", "formal proof timed out"


def _cmd_verify(args: argparse.Namespace) -> int:
    cand = Path(args.candidate).resolve()
    ref = (_ROOT / "netlist.v").resolve()
    meta = _load_meta()
    top = meta["top"]
    if not cand.is_file():
        print(json.dumps({"status": "error", "stage": "io", "detail": f"missing file: {cand}"}))
        return 1

    t0 = time.monotonic()
    cand_text = cand.read_text(encoding="utf-8", errors="replace")
    cand_stats = _analyze_candidate_ops(cand_text)

    with tempfile.TemporaryDirectory(dir=_TMP) as td:
        tdir = Path(td)
        # 1. Fast syntax + lint via iverilog
        rc_iv, out_iv, _ = _run_proc(
            ["iverilog", "-g2012", "-Wall", "-s", top, "-t", "null", str(cand)],
            tdir, 15.0,
        )
        if rc_iv != 0:
            print(json.dumps({
                "status": "error",
                "stage": "iverilog_syntax",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "detail": out_iv[-800:],
            }))
            return 1
        lint_warnings = [ln.strip() for ln in out_iv.splitlines() if ln.strip()][:6]

        # 2. Yosys elaboration + exact port verification
        rc_ys, out_ys, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -sv {cand}; hierarchy -check -top {top}; proc; opt_clean; write_json cand.json",
            ],
            tdir, 25.0,
        )
        if rc_ys != 0 or not (tdir / "cand.json").is_file():
            print(json.dumps({
                "status": "error",
                "stage": "yosys_elaborate",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "detail": out_ys[-800:],
            }))
            return 1
        cm = json.loads((tdir / "cand.json").read_text(encoding="utf-8"))["modules"][top]
        exp_ports = sorted((p["name"], p["direction"], int(p["width"])) for p in meta["ports"])
        got_ports = sorted((k, v["direction"], len(v["bits"])) for k, v in cm["ports"].items())
        if exp_ports != got_ports:
            print(json.dumps({
                "status": "error",
                "stage": "port_mismatch",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "expected": exp_ports,
                "got": got_ports,
            }))
            return 1

        # 3. 2400-cycle co-simulation (1800 reset-free cycles + mid-run async reset test)
        ok, msg = _cosim(ref, cand, meta, tdir, cycles=2400)
        if not ok:
            print(json.dumps({
                "status": "different",
                "engine": "cosim",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "cex": msg,
                "lint_warnings": lint_warnings,
                "cand_stats": cand_stats,
            }))
            return 1

        # 4. Unbounded 1-reset-cycle formal equivalence (optionally fast-chained against _tmp/best_verified.v)
        timeout_s = int(args.timeout or meta.get("check_timeout_s", 90))
        best_path = _TMP / "best_verified.v"
        prove_ref = best_path if (getattr(args, "against_best", False) and best_path.is_file()) else ref
        status, eng = _formal_prove(prove_ref, cand, meta, tdir, timeout_s=timeout_s)
        if prove_ref == best_path and status == "unknown":
            status, eng = _formal_prove(ref, cand, meta, tdir, timeout_s=timeout_s)
        elif prove_ref == best_path and status == "equiv":
            eng = f"lcf_trans:{eng}"

        # 5. Track best verified snapshot automatically in _tmp/best_verified.v
        is_new_best = False
        best_ops = None
        best_lines = None
        if status == "equiv":
            if best_path.is_file():
                prev_stats = _analyze_candidate_ops(best_path.read_text(encoding="utf-8", errors="replace"), top_k=0)
                if _rank_key(cand_stats) < _rank_key(prev_stats):
                    best_path.write_text(cand_text, encoding="utf-8")
                    is_new_best = True
                    best_ops = cand_stats["total_ops"]
                    best_lines = cand_stats["lines"]
                else:
                    best_ops = prev_stats["total_ops"]
                    best_lines = prev_stats["lines"]
            else:
                best_path.write_text(cand_text, encoding="utf-8")
                is_new_best = True
                best_ops = cand_stats["total_ops"]
                best_lines = cand_stats["lines"]

        res = {
            "status": status,
            "engine": eng,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "lint_warnings": lint_warnings,
            "cand_stats": cand_stats,
        }
        if status == "equiv":
            res["is_new_best"] = is_new_best
            res["best_verified_ops"] = best_ops
            res["best_verified_lines"] = best_lines
        print(json.dumps(res, indent=2))
        return 0 if status == "equiv" else 1


def _cmd_cone(args: argparse.Namespace) -> int:
    idx = _load_cone_index()
    if not args.name:
        for c in idx:
            print(f"{c['cone_id']:<18} target={c['target_name']:<10} out_w={c['out_width']:<3} gates={c['n_gates']:<4} inputs={len(c['in_ports'])}")
        return 0
    c = _resolve_cone(args.name)
    if c is None:
        print(f"Cone `{args.name}` not found. Available: {', '.join(x['cone_id'] for x in idx[:20])}")
        return 1
    print(f"=== Cone `{c['cone_id']}` (target={c['target_name']}, out_w={c['out_width']}, gates={c['n_gates']}) ===")
    cpath = _ROOT / "cones" / f"{c['cone_id']}.v"
    if cpath.is_file():
        hdr = [ln for ln in cpath.read_text(encoding="utf-8").splitlines()[:20] if ln.strip().startswith(("module ", "input ", "output ", ");"))]
        print("Interface:")
        for ln in hdr:
            print("  " + ln)
    # Also show matching folded section from folded_cones.v
    fp = _ROOT / "folded_cones.v"
    if fp.is_file():
        tname = c["target_name"]
        lines = fp.read_text(encoding="utf-8").splitlines()
        printing = False
        print("\nFolded view:")
        for ln in lines:
            if ln.startswith(f"// {tname}["):
                printing = True
            elif printing and (ln.startswith("// ") and not ln.startswith("  //")):
                break
            if printing:
                print(ln)
    return 0


def _parse_sat_cex(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        models = raw.get("models") or []
        if not models:
            return None
        sigs = models[0].get("signals") or {}
        ins, gold, gate = {}, {}, {}
        for k, v in sorted(sigs.items()):
            c = k.lstrip("\\")
            bits = v.get("bits") if isinstance(v, dict) else str(v)
            bstr = "".join(str(b) for b in reversed(bits)) if isinstance(bits, list) else str(bits)
            if c.startswith("in_"):
                ins[c[3:]] = bstr
            elif c.startswith("gold_"):
                gold[c[5:]] = bstr
            elif c.startswith("gate_"):
                gate[c[5:]] = bstr
        return {"inputs": ins, "expected": gold, "got": gate}
    except Exception:
        return None


def _cmd_check_cone(args: argparse.Namespace) -> int:
    c = _resolve_cone(args.cone_id)
    if c is None:
        print(json.dumps({"status": "error", "detail": f"unknown cone: {args.cone_id}"}))
        return 1
    cid = c["cone_id"]
    orig = (_ROOT / "cones" / f"{cid}.v").resolve()
    cand = Path(args.candidate).resolve()
    if not orig.is_file() or not cand.is_file():
        print(json.dumps({"status": "error", "detail": f"missing file: orig={orig.is_file()} cand={cand.is_file()}"}))
        return 1

    t0 = time.monotonic()
    cand_stats = _analyze_candidate_ops(cand.read_text(encoding="utf-8", errors="replace"), top_k=4)

    with tempfile.TemporaryDirectory(dir=_TMP) as td:
        tdir = Path(td)
        rc, out, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -sv {orig}; hierarchy -check -top {cid}; proc; flatten; opt_clean; write_json orig.json; design -reset; "
                f"read_verilog -sv {cand}; hierarchy -check -top {cid}; proc; flatten; opt_clean; write_json cand.json",
            ],
            tdir, 25.0,
        )
        if rc != 0:
            print(json.dumps({"status": "error", "stage": "elaborate", "detail": out[-700:]}))
            return 1
        om = json.loads((tdir / "orig.json").read_text())["modules"][cid]
        cm = json.loads((tdir / "cand.json").read_text())["modules"][cid]
        oports = sorted((k, v["direction"], len(v["bits"])) for k, v in om["ports"].items())
        cports = sorted((k, v["direction"], len(v["bits"])) for k, v in cm["ports"].items())
        if oports != cports:
            print(json.dumps({"status": "error", "stage": "ports", "expected": oports, "got": cports}))
            return 1
        if any(any(k in cell["type"].lower() for k in ("dff", "latch", "mem")) for cell in cm.get("cells", {}).values()):
            print(json.dumps({"status": "error", "stage": "state", "detail": "cone must be purely combinational"}))
            return 1

        rc2, _, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -sv {orig}; hierarchy -check -top {cid}; proc; flatten; opt; techmap; aigmap; opt_clean; write_aiger -zinit -symbols gold.aig; design -reset; "
                f"read_verilog -sv {cand}; hierarchy -check -top {cid}; proc; flatten; opt; techmap; aigmap; opt_clean; write_aiger -zinit -symbols gate.aig",
            ],
            tdir, 25.0,
        )
        if rc2 == 0 and (tdir / "gold.aig").is_file() and (tdir / "gate.aig").is_file():
            _, out_abc, to_abc = _run_proc(["yosys-abc", "-c", "cec -n gold.aig gate.aig"], tdir, 25.0)
            if not to_abc and "Networks are equivalent" in out_abc:
                print(json.dumps({
                    "status": "equiv",
                    "engine": "abc_cec",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                    "cand_stats": cand_stats,
                }, indent=2))
                return 0

        _, out_sat, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -sv {orig}; hierarchy -check -top {cid}; rename {cid} gold; proc; flatten; opt_clean; design -stash gold; "
                f"read_verilog -sv {cand}; hierarchy -check -top {cid}; rename {cid} gate; proc; flatten; opt_clean; design -copy-from gold -as gold gold; "
                "miter -equiv -flatten gold gate miter; hierarchy -top miter; flatten; opt_clean; "
                "sat -prove trigger 0 -show-inputs -show-outputs -dump_json cex.json miter",
            ],
            tdir, 30.0,
        )
        if "SAT proof finished - no model found: SUCCESS!" in out_sat:
            print(json.dumps({
                "status": "equiv",
                "engine": "yosys_sat",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "cand_stats": cand_stats,
            }, indent=2))
            return 0
        if "SAT proof finished - model found: FAIL!" in out_sat:
            print(json.dumps({
                "status": "different",
                "engine": "yosys_sat",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "cex": _parse_sat_cex(tdir / "cex.json"),
                "cand_stats": cand_stats,
            }, indent=2))
            return 1
        print(json.dumps({"status": "unknown", "detail": out_sat[-500:]}))
        return 1


def _cmd_table(args: argparse.Namespace) -> int:
    c = _resolve_cone(args.cone_id)
    if c is None:
        print(f"Error: unknown cone `{args.cone_id}`")
        return 1
    cid = c["cone_id"]
    orig = (_ROOT / "cones" / f"{cid}.v").resolve()
    in_ports = c["in_ports"]  # list of [name, width] or dict
    ins = [(p["name"], int(p["width"])) if isinstance(p, dict) else (p[0], int(p[1])) for p in in_ports]
    tot_in = sum(w for _, w in ins)
    out_w = int(c["out_width"])
    if tot_in > args.max_inputs:
        print(f"Cone `{cid}` has {tot_in} input bits (> --max-inputs {args.max_inputs}). Pass --max-inputs {tot_in} if <= 10.")
        return 1
    if tot_in > 10:
        print(f"Refusing to enumerate > 10 input bits ({tot_in} bits).")
        return 1

    with tempfile.TemporaryDirectory(dir=_TMP) as td:
        tdir = Path(td)
        tb = ["`timescale 1ns/1ps", "module tb;"]
        tb.append(f"  reg [{max(0, tot_in-1)}:0] vec;")
        for name, w in ins:
            rng = f"[{w-1}:0] " if w > 1 else ""
            tb.append(f"  wire {rng}p_{name};")
        off = 0
        for name, w in reversed(ins):
            tb.append(f"  assign p_{name} = vec[{off + w - 1}:{off}];")
            off += w
        orng = f"[{out_w-1}:0] " if out_w > 1 else ""
        tb.append(f"  wire {orng}y_out;")
        conns = [f".{name}(p_{name})" for name, _ in ins] + [".y_out(y_out)"]
        tb.append(f"  {cid} uut({', '.join(conns)});")
        tb.append("  integer i;")
        tb.append("  initial begin")
        tb.append(f"    for (i = 0; i < {1 << tot_in}; i = i + 1) begin")
        tb.append("      vec = i; #1;")
        tb.append('      $display("%0d %0h", i, y_out);')
        tb.append("    end")
        tb.append("    $finish;")
        tb.append("  end")
        tb.append("endmodule")
        tb_p = tdir / "tb_tbl.v"
        tb_p.write_text("\n".join(tb) + "\n", encoding="utf-8")
        rc, out, _ = _run_proc(["iverilog", "-g2012", "-o", str(tdir / "tbl.vvp"), str(orig), str(tb_p)], tdir, 15.0)
        if rc != 0:
            print("iverilog error:", out[-400:])
            return 1
        rc2, out2, _ = _run_proc(["vvp", str(tdir / "tbl.vvp")], tdir, 15.0)
        if rc2 != 0:
            print("vvp error:", out2[-400:])
            return 1

        vals: list[str] = []
        for ln in out2.splitlines():
            parts = ln.strip().split()
            if len(parts) == 2 and parts[0].isdigit():
                vals.append(parts[1])
        hdr = ", ".join(f"{n}[{w-1}:0]" if w > 1 else n for n, w in ins)
        print(f"Truth table for `{cid}` | inputs MSB..LSB: {{{hdr}}} ({tot_in}b) -> y[{out_w-1}:0]")
        if tot_in <= 5:
            for idx_v, hx in enumerate(vals):
                print(f"  {idx_v:0{max(1, tot_in)}b} ({idx_v:2d}) -> 0x{hx}")
        else:
            for row in range(0, len(vals), 16):
                chunk = " ".join(vals[row : row + 16])
                print(f"  {row:3d}..{min(len(vals), row+16)-1:3d}: {chunk}")
        return 0


def _cmd_sim_diff(args: argparse.Namespace) -> int:
    cand = Path(args.candidate).resolve()
    ref = (_ROOT / "netlist.v").resolve()
    meta = _load_meta()
    if not cand.is_file():
        print(f"Missing file: {cand}")
        return 1
    with tempfile.TemporaryDirectory(dir=_TMP) as td:
        ok, msg = _cosim(
            ref, cand, meta, Path(td),
            cycles=args.cycles, seed=args.seed, trace_history=args.history,
        )
        if ok:
            print(f"PASS: 0 mismatches across {args.cycles} cycles (seed={args.seed})")
            return 0
        print(msg)
        return 1


def main() -> int:
    ap = argparse.ArgumentParser(prog="netx_seq.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_v = sub.add_parser("verify", help="Full syntax, port, co-sim, formal SEC, and hotspot audit")
    p_v.add_argument("candidate")
    p_v.add_argument("--timeout", type=int, default=0)
    p_v.add_argument("--against-best", action="store_true", help="Fast LCF transitivity proof against _tmp/best_verified.v")

    p_c = sub.add_parser("cone", help="Inspect folded equations and interface of a register group or cone")
    p_c.add_argument("name", nargs="?", default="")

    p_cc = sub.add_parser("check-cone", help="Fast ~0.1s formal CEC of a single combinational cone")
    p_cc.add_argument("cone_id")
    p_cc.add_argument("candidate")

    p_t = sub.add_parser("table", help="Exhaustive truth-table / hex LUT of a small combinational cone")
    p_t.add_argument("cone_id")
    p_t.add_argument("--max-inputs", type=int, default=8)

    p_s = sub.add_parser("sim-diff", help="Cycle-by-cycle trace up to first co-simulation mismatch")
    p_s.add_argument("candidate")
    p_s.add_argument("--cycles", type=int, default=200)
    p_s.add_argument("--seed", type=int, default=13579)
    p_s.add_argument("--history", type=int, default=12)

    args = ap.parse_args()
    if args.cmd == "verify":
        return _cmd_verify(args)
    if args.cmd == "cone":
        return _cmd_cone(args)
    if args.cmd == "check-cone":
        return _cmd_check_cone(args)
    if args.cmd == "table":
        return _cmd_table(args)
    if args.cmd == "sim-diff":
        return _cmd_sim_diff(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''


def render_toolbox_script() -> str:
    """Return the self-contained hermetic `netx_seq.py` CLI script."""
    return _TOOLBOX_SCRIPT
