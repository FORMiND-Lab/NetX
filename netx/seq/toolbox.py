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
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

_ROOT = Path.cwd().resolve()
_OPAQUE_BIN = _ROOT.parent / "_bin"
_OPAQUE_LIB = _ROOT.parent / "_lib"
_BWRAP_PY = Path("/var/tmp/_nx_py/bin/python3")
_OPAQUE_PY = _BWRAP_PY if _BWRAP_PY.is_file() else (_OPAQUE_BIN / "python3")
_BWRAP_PATH = "/var/tmp/_nx_py/bin:" if _BWRAP_PY.is_file() else ""
os.environ["PATH"] = f"{_BWRAP_PATH}{_OPAQUE_BIN}:/opt/oss-cad-suite/bin:/usr/local/bin:/usr/bin:/bin"
if _OPAQUE_PY.exists() and sys.version_info < (3, 12) and not os.environ.get("_NX_REEXEC"):
    _re_env = dict(os.environ, _NX_REEXEC="1", PYTHONPATH=str(_OPAQUE_LIB))
    os.execvpe(str(_OPAQUE_PY), [str(_OPAQUE_PY), *sys.argv], _re_env)
if _OPAQUE_LIB.is_dir() and str(_OPAQUE_LIB) not in sys.path:
    sys.path.insert(0, str(_OPAQUE_LIB))
_TMP = (_ROOT / "_tmp").resolve()
_CACHE = (_ROOT / "_cache").resolve()
_TMP.mkdir(parents=True, exist_ok=True)
_CACHE.mkdir(parents=True, exist_ok=True)
os.environ["TMPDIR"] = str(_TMP)
os.environ["NETX_STEP_CACHE_DIR"] = str(_CACHE / "step_models")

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


def _analyze_candidate_ops(
    text: str,
    top_k: int = 8,
    top: str = "dut",
    orig_cost: int | None = None,
) -> dict:
    """Candidate AST RTL cost (`pyslang`, hardened `SeqRTLCost`) + quality gate audit."""
    clean = _strip_preserve_lines(text)
    raw_lines = text.splitlines()
    clean_lines = clean.splitlines()

    toks = _OP_RE.findall(clean)
    n_ternary = toks.count("?")
    n_colon = toks.count(":")

    n_case_items = 0
    in_case = 0
    lex_hotspots: list[tuple[int, int, int, str]] = []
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
            lex_hotspots.append((l_ops, l_bool, idx, code))

    n_all_ops = len(toks) - n_colon + n_case_items
    n_nonblocking = toks.count("<=")
    n_bool_char = clean.count("&") + clean.count("|") + clean.count("^") + clean.count("~")
    n_land = len(re.findall(r"&&", clean))
    n_lor = len(re.findall(r"\|\|", clean))
    n_bool_bw = n_bool_char - 2 * n_land - 2 * n_lor
    n_lines = sum(1 for ln in clean_lines if ln.strip())
    n_always = len(re.findall(r"\balways\b", clean))
    n_modules = len(re.findall(r"^\s*module\b", clean, re.MULTILINE))

    # Unified NetX Sequential RTL Cost (`SeqRTLCost = C_ops + C_state`) via standalone `_ast_cost` (pyslang)
    rtl_cost: int | None = None
    c_ops: int | None = None
    c_state: int | None = None
    bit_glue_pct: float | None = None
    scalar_bit_op_pct: float | None = None
    const_lut_bits: int | None = None
    cost_by_op: dict[str, int] = {}
    ast_hotspots: list[dict] = []
    ast_error: str | None = None
    try:
        import _ast_cost  # deployed hermetically into opaque sandbox `_lib/`
        audit = _ast_cost.sequential_source_cost(text, top=top)
        rtl_cost = int(audit["cost"])
        c_ops = int(audit.get("c_ops", rtl_cost))
        c_state = int(audit.get("c_state", 0))
        bit_glue_pct = float(audit.get("bit_glue_pct", 0.0))
        scalar_bit_op_pct = float(audit.get("scalar_bit_op_pct", 0.0))
        const_lut_bits = int(audit.get("const_lut_bits", 0))
        cost_by_op = dict(audit.get("cost_by_operator") or {})
        if top_k > 0:
            ast_hotspots = _ast_cost.cost_hotspots(audit, text=text, top_n=top_k)
    except Exception as exc:
        ast_error = str(exc)[:180]

    lex_hotspots.sort(key=lambda x: (-x[0], -x[1], x[2]))
    stats: dict = {
        "rtl_cost": rtl_cost,
        "c_ops": c_ops,
        "c_state": c_state,
        "bit_glue_pct": bit_glue_pct,
        "scalar_bit_op_pct": scalar_bit_op_pct,
        "const_lut_bits": const_lut_bits,
        "bool_ops": n_bool_char,
        "bitwise_ops": n_bool_bw,
        "logical_and_or": n_land + n_lor,
        "total_ops": n_all_ops,
        "nonblocking_assigns": n_nonblocking,
        "ternary": n_ternary,
        "case_items": n_case_items,
        "always_blocks": n_always,
        "modules": n_modules,
        "lines": n_lines,
    }
    if cost_by_op:
        stats["cost_by_operator"] = cost_by_op
    if ast_hotspots:
        stats["top_cost_lines"] = ast_hotspots
    elif top_k > 0:
        stats["hotspots"] = [
            {"line": ln_no, "ops": ops, "bool_ops": bops, "code": code}
            for ops, bops, ln_no, code in lex_hotspots[:top_k]
        ]
    if ast_error and rtl_cost is None:
        stats["rtl_cost_warning"] = f"AST cost parser unavailable/unsupported syntax ({ast_error}); stick to standard synthesizable SV/Verilog."

    # Quality gate aligned with NetX main v1.2.0: `quality_accepted` iff SeqRTLCost <= 30% of orig_cost (>= 70% reduction)
    quality_accepted: bool | None = None
    if orig_cost is not None and int(orig_cost) > 0 and rtl_cost is not None:
        oc = int(orig_cost)
        target_max = (3 * oc) // 10
        red_pct = round(100.0 * (1.0 - rtl_cost / oc), 2)
        quality_accepted = bool(10 * rtl_cost <= 3 * oc)
        stats["orig_cost"] = oc
        stats["target_max_cost"] = target_max
        stats["reduction_pct"] = red_pct
        stats["quality_accepted"] = quality_accepted
        if not quality_accepted:
            stats["quality_warning"] = (
                f"SeqRTLCost={rtl_cost} ({round(100.0 * rtl_cost / oc, 1)}% of orig_cost={oc}, reduction={red_pct}%) "
                f"exceeds the <=30% quality bar (target <={target_max}). Keep simplifying using top_cost_lines and cost_by_operator."
            )

    # Structural optimization hints
    hints: list[str] = []
    is_gate_transcription = bool(
        rtl_cost is not None
        and rtl_cost >= 250
        and scalar_bit_op_pct is not None
        and scalar_bit_op_pct >= 65.0
    )
    if is_gate_transcription:
        stats["gate_transcription_detected"] = True
        hints.append(
            f"GATE_TRANSCRIPTION_DETECTED (scalar_bit_op_pct={scalar_bit_op_pct}%, rtl_cost={rtl_cost}): "
            "candidate is mostly 1-bit gate-level equations copied from folded_cones.v. "
            "Do NOT patch gate equations bit-by-bit — rewrite cleanly as word-level behavioral RTL "
            "(grouped vectors/arrays, +, -, *, ==, <, shifts, case/if FSMs, compact LUTs)."
        )
    if rtl_cost is not None:
        top0 = ast_hotspots[0] if ast_hotspots else {}
        concat_c = int(cost_by_op.get("concat", 0))
        select_c = int(cost_by_op.get("select", 0))
        case_c = int(cost_by_op.get("case_item", 0))
        state_c = int(cost_by_op.get("state_var", 0))
        lut_c = int(cost_by_op.get("const_lut", 0))
        bw_c = sum(int(cost_by_op.get(k, 0)) for k in ("&", "|", "^", "~^", "~"))
        has_bit_perm = bool(re.search(r"\{\s*(?:\w+\s*\[\s*\d+\s*\]\s*,\s*){7,}", clean))
        has_for_loop = bool(re.search(r"\bfor\s*\(", clean))
        if lut_c >= 32:
            hints.append(
                f"Dynamic constant LUT penalty (`const_lut`={lut_c}, {const_lut_bits} bits) — "
                "large (>64b) dynamically-indexed constant tables are charged ceil(bits/16); replace truth tables with algebraic/word logic."
            )
        if (
            isinstance(top0.get("cost"), int)
            and top0["cost"] >= 30
            and float(top0.get("share_pct") or 0.0) >= 22.0
            and (has_for_loop or not has_bit_perm)
        ):
            hints.append(
                f"Line {top0['line']} expands to {top0['cost']} AST ops ({top0['share_pct']}% of rtl_cost={rtl_cost}) — "
                "eliminate unrolled datapath for/generate loops or repeated bit/byte expressions via direct word/array indexing."
            )
        if state_c >= 24 and state_c * 4 >= rtl_cost:
            hints.append(
                f"Many separate state variables (`state_var`={state_c}) — cluster related 1-bit flags/slots into word vectors or arrays (1 cost per vector/array)."
            )
        if concat_c >= 40 and concat_c * 4 >= rtl_cost:
            hints.append(
                f"Wide RHS concatenation (`concat`={concat_c}) is a large share of rtl_cost={rtl_cost} — "
                "for fixed bit permutations, direct bit/slice assignments avoid per-operand concat cost; for datapaths, use shifts/arithmetic."
            )
        elif concat_c >= 12 and concat_c * 5 >= rtl_cost and not has_bit_perm:
            hints.append(
                f"RHS concatenation (`concat`={concat_c}) is a major share of rtl_cost={rtl_cost} — "
                "prefer word arithmetic/shifts/slices over bit-by-bit RHS concatenation."
            )
        has_or_mux = bool(re.search(r"\?\s*[^:?]+:\s*\d+'[bBdDhH]0+\s*\)\s*\|", clean))
        has_rep_expr = bool(re.search(r"\{\s*\d+\s*\{[^}]*(?:&&|\|\||[&|^~?:])", clean))
        if bw_c >= 16 or n_bool_char >= 16:
            extra_bw = ""
            if has_or_mux:
                extra_bw += " Replace wide bitwise OR-muxes `(e0 ? a : W'd0) | (e1 ? b : W'd0)` (cost `W` per `|`) with chained `e0 ? a : e1 ? b : W'd0` (`1` per `?:`)."
            if has_rep_expr:
                extra_bw += " Hoist multi-op expressions inside `{N{expr}}` replication to a 1-bit `wire`."
            hints.append(
                f"Boolean/bitwise ops remain high (bool_ops={n_bool_char}, bitwise_cost={bw_c}) — "
                f"replace wide bitwise masks and flat `&&`/`||`/`?:` chains with structured `if`/`else`/`case` or word comparisons.{extra_bw}"
            )
        if select_c >= 35 and rtl_cost >= 80 and select_c * 4 >= rtl_cost and not has_bit_perm:
            hints.append(
                f"Per-bit selects (`select`={select_c}) dominate rtl_cost={rtl_cost} — "
                "replace bit-by-bit indexing with word slices, shifts, or arithmetic where possible."
            )
        if case_c >= 24 and rtl_cost >= 60 and case_c * 4 >= rtl_cost:
            hints.append(
                f"Case items (`case_item`={case_c}, 2 ops each) are large — simplify or merge redundant cases."
            )
        if hints and (quality_accepted is False or rtl_cost > 45 or n_bool_char >= 12 or is_gate_transcription):
            stats["polish_recommended"] = True
            stats["optimization_hint"] = " ".join(hints[:2])
        if (
            not is_gate_transcription
            and quality_accepted is not False
            and (rtl_cost <= 12 or (not hints and (rtl_cost <= 45 and n_bool_char <= 6 or has_bit_perm and rtl_cost <= 120 and bw_c < 16)))
        ):
            stats["stop_hint"] = (
                f"Already near structural minimum (rtl_cost={rtl_cost}, bool_ops={n_bool_char}, no actionable hotspots) — "
                "stop now unless a >=15% structural leap is clear."
            )
    else:
        flat_ctrl = n_land + n_lor + n_ternary
        if flat_ctrl >= 12 or n_bool_char >= 24:
            stats["polish_recommended"] = True
            stats["optimization_hint"] = (
                f"Flat boolean/ternary control logic dominates ({n_bool_char} bool chars, {flat_ctrl} &&/||/?:). "
                "Hoist shared guards into structured always @* if/case blocks."
            )
        if quality_accepted is not False and n_all_ops <= 18 and n_bool_char <= 4:
            stats["stop_hint"] = "Already compact — stop now unless a >=15% structural drop is clear."
    return stats


def _rank_key(stats: dict) -> tuple[int, int, int, int]:
    rc = stats.get("rtl_cost")
    rc_val = int(rc) if isinstance(rc, int) else 999_999
    return (rc_val, int(stats["bool_ops"]), int(stats["total_ops"]), int(stats["lines"]))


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


def _cells_read_prefix(formal: bool = False) -> str:
    cp = _ROOT / "cells.v"
    if not cp.is_file():
        return ""
    return f"read_verilog {'-formal ' if formal else ''}-sv {cp}; "


def _preserve_init_aliases(mod: dict, *, zero_uninit_ffs: bool = False) -> int:
    """Propagate explicit FF bit initializers across aliased netnames and strip `src` paths."""
    mod.get("attributes", {}).pop("src", None)
    initial: dict[int, str] = {}
    for w in mod.get("netnames", {}).values():
        attrs = w.get("attributes")
        if attrs:
            attrs.pop("src", None)
            iv = attrs.get("init", "")
            for b, ch in zip(w["bits"], reversed(iv)):
                if isinstance(b, int) and ch in "01":
                    initial[b] = ch
    for c in mod.get("cells", {}).values():
        attrs = c.get("attributes")
        if attrs:
            attrs.pop("src", None)
        if zero_uninit_ffs and "dff" in str(c.get("type", "")).lower():
            for b in c.get("connections", {}).get("Q", []):
                if isinstance(b, int):
                    initial.setdefault(b, "0")
    if initial:
        for w in mod.get("netnames", {}).values():
            bits = w["bits"]
            if any(isinstance(b, int) and b in initial for b in bits):
                w.setdefault("attributes", {})["init"] = "".join(initial.get(b, "x") for b in reversed(bits))
    return len(initial)


def _elab_with_init(
    src_v: Path,
    *,
    top: str,
    new_top: str,
    out_v: Path,
    work_dir: Path,
    use_cells: bool = False,
    formal: bool = True,
    zero_uninit_ffs: bool = False,
    timeout: float = 40.0,
) -> tuple[bool, str]:
    cpref = _cells_read_prefix(formal=formal) if use_cells else ""
    fflag = "-formal " if formal else ""
    jpath = work_dir / f"{new_top}.json"
    if formal:
        cmd = (
            f"{cpref}read_verilog {fflag}-sv {src_v}; hierarchy -check -top {top}; proc; flatten -noscopeinfo; "
            f"memory_map; opt_clean; opt_dff -keepdc; rename {top} {new_top}; write_json {jpath}"
        )
    else:
        cmd = (
            f"{cpref}read_verilog -sv {src_v}; hierarchy -top {top}; proc; flatten -noscopeinfo; memory_map; "
            f"opt_clean; setundef -zero -undriven -init -params; rename {top} {new_top}; write_json {jpath}"
        )
    rc, out, _ = _run_proc(["yosys", "-q", "-p", cmd], work_dir, timeout)
    if rc != 0 or not jpath.is_file():
        return False, out[-600:]
    data = json.loads(jpath.read_text(encoding="utf-8"))
    n_init = _preserve_init_aliases(data["modules"][new_top], zero_uninit_ffs=zero_uninit_ffs)
    jpath.write_text(json.dumps(data), encoding="utf-8")
    wv_opts = ("" if n_init > 0 else "-noattr ") if formal else "-noattr -siminit "
    rc2, out2, _ = _run_proc(["yosys", "-q", "-p", f"read_json {jpath}; write_verilog {wv_opts}{out_v}"], work_dir, 30.0)
    jpath.unlink(missing_ok=True)
    if rc2 != 0 or not out_v.is_file():
        return False, out2[-600:]
    return True, ""


def _ensure_cached_gold(gold_v: Path, meta: dict) -> tuple[Path, Path]:
    """Elaborate immutable netlist.v ONCE into `_cache/gold_formal.v` and `_cache/gold_sim.v`."""
    gf = _CACHE / "gold_formal_v2.v"
    gs = _CACHE / "gold_sim_v2.v"
    if gold_v.resolve() == (_ROOT / "netlist.v").resolve() and gf.is_file() and gs.is_file():
        return gf, gs
    top = meta["top"]
    if gold_v.resolve() == (_ROOT / "netlist.v").resolve():
        ok_f, err_f = _elab_with_init(
            gold_v, top=top, new_top="gold", out_v=gf, work_dir=_CACHE,
            use_cells=True, formal=True, zero_uninit_ffs=False, timeout=45.0,
        )
        if not ok_f:
            raise RuntimeError(err_f)
        ok_s, err_s = _elab_with_init(
            gold_v, top=top, new_top="__g", out_v=gs, work_dir=_CACHE,
            use_cells=True, formal=False, zero_uninit_ffs=True, timeout=45.0,
        )
        if not ok_s:
            raise RuntimeError(err_s)
        return gf, gs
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
    ctop = meta.get("candidate_top") or top
    clk = meta["clock_port"]
    rst = meta.get("reset_port")
    rst_act = meta.get("reset_active")
    ports = meta["ports"]
    masks = meta.get("output_masks") or {}

    c_sim = tdir / "c_sim.v"
    if gold_v.resolve() == (_ROOT / "netlist.v").resolve():
        try:
            _, g_sim = _ensure_cached_gold(gold_v, meta)
        except Exception as exc:
            return False, str(exc)[-600:]
    else:
        g_sim = tdir / "g_sim.v"
        ok1, out1 = _elab_with_init(
            gold_v, top=ctop, new_top="__g", out_v=g_sim, work_dir=tdir,
            use_cells=False, formal=False, zero_uninit_ffs=True, timeout=30.0,
        )
        if not ok1:
            return False, out1

    ok2, out2 = _elab_with_init(
        cand_v, top=ctop, new_top="__c", out_v=c_sim, work_dir=tdir,
        use_cells=False, formal=False, zero_uninit_ffs=True, timeout=30.0,
    )
    if not ok2 or not c_sim.is_file():
        cand_txt = cand_v.read_text(encoding="utf-8", errors="replace")
        cand_ren = _rename_top(cand_txt, ctop, "__c")
        if cand_ren is not None:
            c_sim.write_text(cand_ren, encoding="utf-8")
        else:
            return False, out2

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
        guard = masks.get(pn)
        cond = f"(g_{guard} === 1'b1) && (g_{pn} !== c_{pn})" if guard else f"(g_{pn} !== c_{pn})"
        if in_args:
            tb.append(
                f'      if ({cond}) begin '
                f'if (mm < 4) $display("MISMATCH cyc=%0d port={pn} gold=%h cand=%h ({in_fmt})", cyc, g_{pn}, c_{pn}, {in_args}); '
                f'mm = mm + 1; end'
            )
        else:
            tb.append(
                f'      if ({cond}) begin '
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


def _decode_abc_cex(map_path: Path, cex_path: Path, ports: list[dict], clk: str, rst: str | None) -> str | None:
    """Decode ABC `write_cex -n` + Yosys `write_aiger -map` into readable cycle-by-cycle port values."""
    if not map_path.is_file() or not cex_path.is_file():
        return None
    pi_map: dict[int, tuple[str, int]] = {}
    for ln in map_path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = ln.strip().split()
        if len(parts) >= 4 and parts[0] == "input":
            try:
                pi_map[int(parts[1])] = (parts[3].lstrip("\\"), int(parts[2]))
            except ValueError:
                pass
    if not pi_map:
        return None
    # Parse `pi<idx>@<frame>=<bit>`
    frames: dict[int, dict[str, int]] = {}
    max_f = -1
    for ln in cex_path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^pi(\d+)@(\d+)=([01])$", ln.strip())
        if not m:
            continue
        pidx, fr, bv = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if pidx not in pi_map:
            continue
        pname, bit_pos = pi_map[pidx]
        if pname == clk:
            continue
        if fr > max_f:
            max_f = fr
        fdict = frames.setdefault(fr, {})
        if bv:
            fdict[pname] = fdict.get(pname, 0) | (1 << bit_pos)
        else:
            fdict.setdefault(pname, 0)
    if max_f < 0:
        return None
    in_names = [p["name"] for p in ports if p["direction"] == "input" and p["name"] != clk]
    show_frames = list(range(max(0, max_f - 11), max_f + 1))
    lines = [f"Formal SEC counterexample (asserted at frame {max_f}, showing frames {show_frames[0]}..{max_f}):"]
    for fr in show_frames:
        fd = frames.get(fr, {})
        vals = " ".join(f"{pn}=0x{fd.get(pn, 0):x}" for pn in in_names[:12])
        lines.append(f"  frame {fr:3d}: {vals}")
    return "\n".join(lines)


def _decode_aiger_witness(map_path: Path, ric3_out: str, ports: list[dict], clk: str, rst: str | None) -> str | None:
    """Decode standard AIGER witness from `rIC3 --witness` + Yosys `write_aiger -map`."""
    if not map_path.is_file():
        return None
    pi_map: dict[int, tuple[str, int]] = {}
    for ln in map_path.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = ln.strip().split()
        if len(parts) >= 4 and parts[0] == "input":
            try:
                pi_map[int(parts[1])] = (parts[3].lstrip("\\"), int(parts[2]))
            except ValueError:
                pass
    if not pi_map:
        return None
    # Locate `1` / `b0` / init_latch_line, then PI frame bitstrings until `.`
    wlines = [ln.strip() for ln in ric3_out.splitlines() if ln.strip()]
    start = -1
    for i, ln in enumerate(wlines):
        if re.fullmatch(r"b\d+", ln):
            start = i + 2  # skip `b0` and initial latch-state line
            break
    if start < 0:
        return None
    pi_frames: list[str] = []
    for ln in wlines[start:]:
        if ln == ".":
            break
        if all(c in "01xX" for c in ln):
            pi_frames.append(ln)
    if not pi_frames:
        return None
    in_names = [p["name"] for p in ports if p["direction"] == "input" and p["name"] != clk]
    max_f = len(pi_frames) - 1
    show_frames = list(range(max(0, max_f - 11), max_f + 1))
    lines = [f"Formal SEC counterexample (asserted at frame {max_f}, showing frames {show_frames[0]}..{max_f}):"]
    for fr in show_frames:
        bits = pi_frames[fr]
        fd: dict[str, int] = {}
        for pidx, (pname, bit_pos) in pi_map.items():
            if pname == clk:
                continue
            if pidx < len(bits) and bits[pidx] == "1":
                fd[pname] = fd.get(pname, 0) | (1 << bit_pos)
            else:
                fd.setdefault(pname, 0)
        vals = " ".join(f"{pn}=0x{fd.get(pn, 0):x}" for pn in in_names[:12])
        lines.append(f"  frame {fr:3d}: {vals}")
    return "\n".join(lines)


def _formal_prove(
    gold_v: Path,
    cand_v: Path,
    meta: dict,
    tdir: Path,
    timeout_s: int = 45,
    state_map: dict | None = None,
    certified_gold_ni_ffs: list[str] | None = None,
    out_ni_box: list[list[str] | None] | None = None,
) -> tuple[str, str, str | None, str | None]:
    t0 = time.monotonic()
    top = meta["top"]
    ctop = meta.get("candidate_top") or top
    clk = meta["clock_port"]
    rst = meta.get("reset_port")
    rst_act = int(meta["reset_active"]) if rst is not None else None
    ports = meta["ports"]
    masks = meta.get("output_masks") or {}
    ins = [p for p in ports if p["direction"] == "input"]
    outs = [p for p in ports if p["direction"] == "output"]
    out_idx = {p["name"]: i for i, p in enumerate(outs)}

    if gold_v.resolve() == (_ROOT / "netlist.v").resolve():
        try:
            gold_formal, _ = _ensure_cached_gold(gold_v, meta)
        except Exception as exc:
            return "error", str(exc)[-600:], None, None
    else:
        gold_formal = tdir / "gold.v"
        ok1, o1 = _elab_with_init(
            gold_v, top=ctop, new_top="gold", out_v=gold_formal, work_dir=tdir,
            use_cells=False, formal=True, zero_uninit_ffs=False, timeout=30.0,
        )
        if not ok1:
            return "error", o1, None, None

    gate_formal = tdir / "gate.v"
    ok2, o2 = _elab_with_init(
        cand_v, top=ctop, new_top="gate", out_v=gate_formal, work_dir=tdir,
        use_cells=False, formal=True, zero_uninit_ffs=False, timeout=30.0,
    )
    if not ok2:
        return "error", o2, None, None

    # 1. Sound 1-reset-cycle miter (preserving explicit FF initializers & output_masks)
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
    diff_terms = []
    for i, p in enumerate(outs):
        g_name = masks.get(p["name"])
        if g_name and g_name in out_idx:
            gi = out_idx[g_name]
            diff_terms.append(f"(gold_o{gi} && (gold_o{i} != gate_o{i}))")
        else:
            diff_terms.append(f"(gold_o{i} != gate_o{i})")
    diff = " || ".join(diff_terms) or "1'b0"
    dm.append(f"  assign trigger = started && ({diff});" if rst is not None else f"  assign trigger = {diff};")
    dm += [f"  always @(posedge {clk}) started <= 1'b1;", "endmodule"]
    (tdir / "dp_miter.v").write_text("\n".join(dm) + "\n", encoding="utf-8")
    (tdir / "dp_miter.sv").write_text("\n".join(dm[:-1] + ["  always @* assert(!trigger);", "endmodule"]) + "\n", encoding="utf-8")

    miter_aig = tdir / "miter.aig"
    miter_map = tdir / "miter.map"
    aig_built = [False]
    aig_ok = [False]

    def _ensure_miter_aig() -> bool:
        if aig_built[0]:
            return aig_ok[0]
        aig_built[0] = True
        ra, _, _ = _run_proc(
            [
                "yosys", "-q", "-p",
                f"read_verilog -formal -sv {gold_formal} {gate_formal} {tdir/'dp_miter.v'}; "
                "prep -top dp_miter -flatten; delete t:$scopeinfo; memory_map; async2sync; dffunmap; techmap; setundef -anyseq; "
                f"aigmap; opt_clean; write_aiger -zinit -map {miter_map} {miter_aig}",
            ],
            tdir, 40.0,
        )
        aig_ok[0] = ra == 0 and miter_aig.is_file() and miter_aig.stat().st_size > 0
        return aig_ok[0]

    total_budget = max(14.0, min(150.0, float(timeout_s)))

    def _race_lanes(aig_p: Path | None, map_p: Path | None, sby_inputs: list[Path], sby_top: str, bud: float, include_pdr: bool = False) -> tuple[str, str, str | None]:
        if bud < 3.0:
            return "unknown", "timeout", None
        cancel = threading.Event()
        lanes: list[tuple[str, Path | None, list[str], str]] = []
        if aig_p and aig_p.is_file():
            if shutil.which("rIC3"):
                if include_pdr:
                    lanes.append(("rIC3 ic3-ctp-r9", None, ["rIC3", "-e", "ic3", "--ic3-ctp", "--rseed", "9", "--witness", str(aig_p)], "ric3"))
                else:
                    lanes.append(("rIC3 ic3-inn-ctp", None, ["rIC3", "-e", "ic3", "--ic3-inn", "--ic3-ctp", "--witness", str(aig_p)], "ric3"))
            if include_pdr:
                lanes.append(("abc pdr", tdir / "cex_pdr.txt", ["yosys-abc", "-c", f"read_aiger {aig_p}; pdr; write_cex -n {tdir/'cex_pdr.txt'}"], "abc"))
            else:
                lanes.append(("abc dprove", tdir / "cex_dp.txt", ["yosys-abc", "-c", f"read_aiger {aig_p}; dprove; write_cex -n {tdir/'cex_dp.txt'}"], "abc"))
        if shutil.which("sby") and sby_inputs:
            sby_dir = tdir / f"sby_{int(time.monotonic() * 1000) % 100000}"
            sby_dir.mkdir(parents=True, exist_ok=True)
            sf = sby_dir / "chk.sby"
            sb = max(5, int(bud))
            reads = " ".join(str(p) for p in sby_inputs)
            sf.write_text(
                f"[options]\nmode prove\ndepth 32\ntimeout {sb}\n"
                "[engines]\nsmtbmc bitwuzla\n"
                f"[script]\nread_verilog -formal -sv {reads}\n"
                f"prep -top {sby_top} -flatten\nmemory_map\nasync2sync\ndffunmap\nsetundef -anyseq\n",
                encoding="utf-8",
            )
            lanes.append(("smtbmc bitwuzla", None, ["sby", "-f", str(sf)], "sby"))
        if not lanes:
            return "unknown", "no_solver", None

        def _exec(name: str, cex_p: Path | None, cmd: list[str], kind: str) -> tuple[str, str, str | None]:
            rc_l, out_l, to_l = _run_proc(cmd, tdir, bud, cancel=cancel)
            if not to_l:
                if kind == "ric3":
                    if rc_l == 20 or re.search(r"(?m)^UNSAT\b", out_l):
                        cancel.set()
                        return "equiv", name, None
                    if rc_l == 10 or re.search(r"(?m)^SAT\b", out_l):
                        cancel.set()
                        cex_txt = _decode_aiger_witness(map_p, out_l, ports, clk, rst) if map_p else None
                        return "different", f"{name} counterexample", cex_txt
                elif kind == "abc":
                    if any(k in out_l for k in ("Networks are equivalent", "Property proved", "UNSATISFIABLE")):
                        cancel.set()
                        return "equiv", name, None
                    if any(k in out_l for k in ("Networks are not equivalent", "was asserted in frame", "SATISFIABLE")):
                        cancel.set()
                        cex_txt = _decode_abc_cex(map_p, cex_p, ports, clk, rst) if (map_p and cex_p) else None
                        return "different", f"{name} counterexample", cex_txt
                elif kind == "sby":
                    if "DONE (PASS" in out_l:
                        cancel.set()
                        return "equiv", name, None
                    if "DONE (FAIL" in out_l:
                        cancel.set()
                        return "different", f"{name} counterexample", None
            return "unknown", name, None

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            futs = [pool.submit(_exec, n, cp, c, k) for n, cp, c, k in lanes]
            for f in concurrent.futures.as_completed(futs):
                st, eng, cex_txt = f.result()
                if st in ("equiv", "different"):
                    cancel.set()
                    return st, eng, cex_txt
        return "unknown", "undecided", None

    sby_inputs = [gold_formal, gate_formal, tdir / "dp_miter.sv"]
    rem = lambda: max(0.0, total_budget - (time.monotonic() - t0))

    # 2a. Fast Wave-1 probe first (skip if explicit state_map was supplied or mega-circuit >= 600 FFs)
    bij_diag: str | None = None
    n_ffs_hint = int(meta.get("n_ffs", 0))
    if state_map is None and (n_ffs_hint < 600 or rst is None):
        has_aig = _ensure_miter_aig()
        w1_cap = 5.0 if n_ffs_hint >= 180 else 10.0
        quick_b = min(w1_cap, rem()) if (rst is not None and rem() >= 18.0) else rem()
        st, eng, cex = _race_lanes(miter_aig if has_aig else None, miter_map if has_aig else None, sby_inputs, "dp_miter", quick_b)
        if st in ("equiv", "different"):
            return st, eng, cex, None

    # 2b. Sound LCF State-Bijection / Dual-Rail NI / Word-Level k-Induction (`_bijection`)
    strengthened_v: str | None = None
    if rst is not None and rst_act is not None and rem() >= 8.0:
        try:
            import _bijection  # deployed hermetically into opaque sandbox `_lib/`
            bij_cap = 135.0 if n_ffs_hint >= 600 else (110.0 if n_ffs_hint >= 180 else 75.0)
            bij_frac = 0.95 if n_ffs_hint >= 600 else (0.80 if state_map else (0.75 if n_ffs_hint >= 180 else 0.55))
            bij = _bijection.try_bijection_inductive_proof(
                gold_formal_v=gold_formal,
                gate_formal_v=gate_formal,
                gold_top="gold",
                gate_top="gate",
                clock_port=clk,
                reset_port=rst,
                reset_active=rst_act,
                output_masks=masks or None,
                state_map=state_map,
                certified_gold_ni_ffs=certified_gold_ni_ffs,
                timeout=min(bij_cap, rem() * bij_frac),
            )
            if bij.status == "equiv":
                if out_ni_box is not None:
                    out_ni_box.append(bij.certified_cand_ni_ffs)
                return "equiv", bij.engine, None, bij.detail
            bij_diag = bij.detail or bij.engine
            if bij.engine == "bijection_step_refuted" and n_ffs_hint >= 600:
                return "unknown", "bijection_step_refuted", None, bij_diag
            if bij.strengthened_miter_v:
                strengthened_v = bij.strengthened_miter_v
        except Exception as exc:
            bij_diag = f"bijection_error: {str(exc)[:140]}"

    # 2c. Remaining budget race (on invariant-strengthened miter if available, else original + abc pdr)
    if rem() >= 4.0:
        if strengthened_v:
            inv_v = tdir / "inv_miter.v"
            inv_sv = tdir / "inv_miter.sv"
            inv_aig = tdir / "inv_miter.aig"
            inv_map = tdir / "inv_miter.map"
            inv_v.write_text(strengthened_v, encoding="utf-8")
            inv_sv.write_text(
                "\n".join(strengthened_v.splitlines()[:-1] + ["  always @* assert(!trigger);", "endmodule"]) + "\n",
                encoding="utf-8",
            )
            ri, _, _ = _run_proc(
                [
                    "yosys", "-q", "-p",
                    f"read_verilog -formal -sv {inv_v}; prep -top __dp_miter -flatten; delete t:$scopeinfo; "
                    "async2sync; dffunmap; techmap; setundef -anyseq; aigmap; opt_clean; "
                    f"write_aiger -zinit -map {inv_map} {inv_aig}",
                ],
                tdir, min(25.0, rem() * 0.40),
            )
            ia_ok = ri == 0 and inv_aig.is_file() and inv_aig.stat().st_size > 0
            fallback_aig = miter_aig if (not ia_ok and _ensure_miter_aig()) else None
            st, eng, cex = _race_lanes(inv_aig if ia_ok else fallback_aig, inv_map if ia_ok else miter_map, [inv_sv], "__dp_miter", rem())
            if st in ("equiv", "different"):
                return st, f"inv+{eng}", cex, bij_diag
        else:
            has_aig = _ensure_miter_aig()
            st, eng, cex = _race_lanes(miter_aig if has_aig else None, miter_map if has_aig else None, sby_inputs, "dp_miter", rem(), include_pdr=True)
            if st in ("equiv", "different"):
                return st, eng, cex, bij_diag

    return (
        "unknown",
        f"formal proof exceeded {int(total_budget)}s interactive budget — inspect bijection_diag, align unmatched FFs / --state-map state_map.json, or debug with sim-diff/check-cone",
        None,
        bij_diag,
    )


def _cmd_verify(args: argparse.Namespace) -> int:
    cand = Path(args.candidate).resolve()
    ref = (_ROOT / "netlist.v").resolve()
    meta = _load_meta()
    top = meta.get("candidate_top") or meta["top"]
    orig_cost = meta.get("orig_cost")
    if not cand.is_file():
        print(json.dumps({"status": "error", "stage": "io", "detail": f"missing file: {cand}"}))
        return 1

    t0 = time.monotonic()
    cand_text = cand.read_text(encoding="utf-8", errors="replace")
    cand_stats = _analyze_candidate_ops(cand_text, top=top, orig_cost=orig_cost)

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

        # 3. Fast interactive co-simulation (600 cycles on mega-circuits >= 600 FFs, 2400 otherwise;
        #    host TCB always runs the full 5,000-cycle co-simulation independently)
        n_ffs_m = int(meta.get("n_ffs", 0))
        ok, msg = _cosim(ref, cand, meta, tdir, cycles=600 if n_ffs_m >= 600 else 2400)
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

        # 4. Unbounded 1-reset-cycle formal equivalence (with optional state_map & fast LCF transitivity)
        default_t = 140 if n_ffs_m >= 600 else (115 if n_ffs_m >= 180 else (75 if n_ffs_m >= 80 else 30))
        timeout_s = int(args.timeout or default_t)
        state_map_obj = None
        sm_arg = getattr(args, "state_map", None)
        sm_path = Path(sm_arg).resolve() if sm_arg else (_ROOT / "state_map.json")
        if sm_path.is_file():
            try:
                state_map_obj = json.loads(sm_path.read_text(encoding="utf-8"))
                (_TMP / "last_state_map.json").write_text(json.dumps(state_map_obj, indent=2) + "\n", encoding="utf-8")
            except Exception:
                state_map_obj = None
        best_path = _TMP / "best_verified.v"
        best_sm_path = _TMP / "best_state_map.json"
        _has_mul_re = re.compile(r"(?<![/@])\*(?![/=])")
        cand_has_mul = bool(_has_mul_re.search(cand_text))
        best_has_mul = False
        if best_path.is_file():
            try:
                best_has_mul = bool(_has_mul_re.search(best_path.read_text(encoding="utf-8", errors="ignore")))
            except OSError:
                best_has_mul = False
        # Skip `--against-best` when candidate introduces `*` over a non-`*` best snapshot
        # (guaranteed cross-arch timeout on best_path before falling back to ref!)
        skip_best_cross_mul = cand_has_mul and not best_has_mul
        auto_against_best = bool(
            n_ffs_m >= 400
            and best_path.is_file()
            and not skip_best_cross_mul
            and (
                (best_has_mul and cand_has_mul)
                or (best_sm_path.is_file() and state_map_obj is not None and best_has_mul == cand_has_mul)
            )
        )
        want_best = (getattr(args, "against_best", False) and not skip_best_cross_mul) or auto_against_best
        prove_ref = best_path if (want_best and best_path.is_file()) else ref
        composed_sm = None
        if prove_ref == best_path and state_map_obj is not None and best_sm_path.is_file():
            try:
                raw_best_sm = json.loads(best_sm_path.read_text(encoding="utf-8"))
                best_sm = raw_best_sm.get("map", raw_best_sm) if isinstance(raw_best_sm, dict) else {}
                cand_sm = state_map_obj.get("map", state_map_obj) if isinstance(state_map_obj, dict) else {}
                if isinstance(best_sm, dict) and isinstance(cand_sm, dict):
                    comp: dict[str, str] = {}
                    for gk, bv in best_sm.items():
                        if gk not in cand_sm or not isinstance(bv, str):
                            continue
                        cv = cand_sm[gk]
                        if not isinstance(cv, str):
                            continue
                        b_inv = bv.startswith(("~", "!"))
                        b_name = bv[1:].strip() if b_inv else bv.strip()
                        c_inv = cv.startswith(("~", "!"))
                        c_name = cv[1:].strip() if c_inv else cv.strip()
                        if b_name in ("0", "1", "1'b0", "1'b1"):
                            continue
                        comp[b_name] = ("~" if (b_inv ^ c_inv) else "") + c_name
                    if comp:
                        composed_sm = comp
            except Exception:
                composed_sm = None
        best_ni_path = _TMP / "best_ni_ffs.json"
        best_ni_ffs: list[str] | None = None
        if prove_ref == best_path and best_ni_path.is_file() and best_path.is_file():
            try:
                ni_obj = json.loads(best_ni_path.read_text(encoding="utf-8"))
                b_sha = hashlib.sha256(best_path.read_bytes()).hexdigest()
                if isinstance(ni_obj, dict) and ni_obj.get("best_sha256") == b_sha and isinstance(ni_obj.get("ni_ffs"), list):
                    best_ni_ffs = [str(x) for x in ni_obj["ni_ffs"]]
            except Exception:
                best_ni_ffs = None
        ni_out_box: list[list[str] | None] = []
        first_t = min(timeout_s, 65) if prove_ref == best_path else timeout_s
        status, eng, formal_cex, bij_diag = _formal_prove(
            prove_ref, cand, meta, tdir, timeout_s=first_t,
            state_map=state_map_obj if prove_ref == ref else composed_sm,
            certified_gold_ni_ffs=best_ni_ffs if prove_ref == best_path else None,
            out_ni_box=ni_out_box,
        )
        if prove_ref == best_path and status == "unknown" and not (
            eng == "bijection_step_refuted" and composed_sm is not None
        ):
            ni_out_box.clear()
            status, eng, formal_cex, bij_diag = _formal_prove(
                ref, cand, meta, tdir, timeout_s=timeout_s, state_map=state_map_obj,
                out_ni_box=ni_out_box,
            )
            prove_ref = ref
        elif prove_ref == best_path and status == "equiv":
            eng = f"lcf_trans:{eng}"

        # 5. Track best verified snapshot, LCF chain, & main-v1.2.0-aligned post-qualification 3-round budget!
        is_new_best = False
        best_rtl_cost = None
        best_ops = None
        best_lines = None
        is_transcribed = bool(cand_stats.get("gate_transcription_detected"))
        cand_qual = cand_stats.get("quality_accepted")
        cand_is_qualified = (not is_transcribed) if cand_qual is None else (bool(cand_qual) and not is_transcribed)
        state_path = _TMP / "verify_state.json"
        max_refinements = 3
        state = {"has_qualified": False, "ref_attempts": 0, "unknown_after_qual": 0}
        if state_path.is_file():
            try:
                raw_st = json.loads(state_path.read_text(encoding="utf-8"))
                state["has_qualified"] = bool(raw_st.get("has_qualified", raw_st.get("has_baseline", False)))
                state["ref_attempts"] = int(raw_st.get("ref_attempts", 0))
                state["unknown_after_qual"] = int(raw_st.get("unknown_after_qual", raw_st.get("unknown_after_base", 0)))
            except Exception:
                state = {"has_qualified": False, "ref_attempts": 0, "unknown_after_qual": 0}
        had_qualified = bool(state.get("has_qualified"))
        if had_qualified and not is_transcribed:
            state["ref_attempts"] = int(state.get("ref_attempts", 0)) + 1
            if status == "unknown":
                state["unknown_after_qual"] = int(state.get("unknown_after_qual", 0)) + 1

        prev_best_rc = None
        prev_best_bo = None
        if status == "equiv":
            if cand_is_qualified:
                state["has_qualified"] = True
            if best_path.is_file():
                prev_stats = _analyze_candidate_ops(
                    best_path.read_text(encoding="utf-8", errors="replace"),
                    top_k=0, top=top, orig_cost=orig_cost,
                )
                prev_best_rc = prev_stats.get("rtl_cost")
                prev_best_bo = prev_stats.get("bool_ops")
                if _rank_key(cand_stats) < _rank_key(prev_stats):
                    best_path.write_text(cand_text, encoding="utf-8")
                    is_new_best = True
                    best_rtl_cost = cand_stats.get("rtl_cost")
                    best_ops = cand_stats["total_ops"]
                    best_lines = cand_stats["lines"]
                else:
                    best_rtl_cost = prev_stats.get("rtl_cost")
                    best_ops = prev_stats["total_ops"]
                    best_lines = prev_stats["lines"]
            else:
                best_path.write_text(cand_text, encoding="utf-8")
                is_new_best = True
                best_rtl_cost = cand_stats.get("rtl_cost")
                best_ops = cand_stats["total_ops"]
                best_lines = cand_stats["lines"]

            # Persist LCF transitivity chain & untrusted proof-engine ordering hint for host TCB
            if is_new_best:
                try:
                    (_TMP / "best_engine.json").write_text(
                        json.dumps({
                            "engine": eng,
                            "prefer_bijection": any(k in eng for k in ("bijection", "dualrail", "arisca", "inv+")),
                        }) + "\n",
                        encoding="utf-8",
                    )
                    if state_map_obj is not None:
                        (_TMP / "best_state_map.json").write_text(
                            json.dumps(state_map_obj, indent=2) + "\n", encoding="utf-8"
                        )
                    cand_ni_ffs = ni_out_box[-1] if ni_out_box else None
                    if cand_ni_ffs:
                        best_ni_path.write_text(
                            json.dumps({
                                "best_sha256": hashlib.sha256(cand_text.encode("utf-8")).hexdigest(),
                                "ni_ffs": cand_ni_ffs,
                            }) + "\n",
                            encoding="utf-8",
                        )
                    elif best_ni_path.is_file():
                        best_ni_path.unlink(missing_ok=True)
                except Exception:
                    pass
                chain_dir = _TMP / "lcf_chain"
                chain_dir.mkdir(parents=True, exist_ok=True)
                chain_meta_p = chain_dir / "chain.json"
                steps_list: list[str] = []
                sm_list: list[str | None] = []
                if prove_ref == best_path and chain_meta_p.is_file():
                    try:
                        cm_old = json.loads(chain_meta_p.read_text(encoding="utf-8"))
                        steps_list = list(cm_old.get("steps", []))
                        sm_list = list(cm_old.get("state_maps", [None] * len(steps_list)))
                        while len(sm_list) < len(steps_list):
                            sm_list.append(None)
                    except Exception:
                        steps_list = []
                        sm_list = []
                idx_s = len(steps_list) + 1
                step_name = f"step_{idx_s:03d}.v"
                (chain_dir / step_name).write_text(cand_text, encoding="utf-8")
                steps_list.append(step_name)
                sm_name: str | None = None
                try:
                    sm_to_save = state_map_obj
                    if sm_to_save is None and best_sm_path.is_file():
                        sm_to_save = json.loads(best_sm_path.read_text(encoding="utf-8"))
                    if sm_to_save is not None:
                        sm_name = f"step_{idx_s:03d}_sm.json"
                        (chain_dir / sm_name).write_text(json.dumps(sm_to_save) + "\n", encoding="utf-8")
                except Exception:
                    sm_name = None
                sm_list.append(sm_name)
                chain_meta_p.write_text(
                    json.dumps({"steps": steps_list, "state_maps": sm_list}, indent=2) + "\n",
                    encoding="utf-8",
                )
        state_path.write_text(json.dumps(state), encoding="utf-8")

        res: dict = {
            "status": status,
            "engine": eng,
            "elapsed_s": round(time.monotonic() - t0, 3),
        }
        if formal_cex:
            res["cex"] = formal_cex
        if bij_diag and status != "equiv":
            res["bijection_diag"] = bij_diag
        res["lint_warnings"] = lint_warnings
        res["cand_stats"] = cand_stats
        if status == "equiv":
            res["is_new_best"] = is_new_best
            res["best_verified_rtl_cost"] = best_rtl_cost
            res["best_verified_ops"] = best_ops
            res["best_verified_lines"] = best_lines
            if orig_cost and isinstance(best_rtl_cost, int):
                res["quality_accepted"] = bool(10 * best_rtl_cost <= 3 * int(orig_cost))
                res["best_reduction_pct"] = round(100.0 * (1.0 - best_rtl_cost / int(orig_cost)), 2)

        # Compute remaining wall-clock budget (if launched with NETX_DEADLINE_EPOCH)
        rem_wall_s: float | None = None
        dl_env = os.environ.get("NETX_DEADLINE_EPOCH")
        if dl_env:
            try:
                rem_wall_s = float(dl_env) - time.time()
                res["budget_remaining_s"] = round(max(0.0, rem_wall_s), 1)
            except ValueError:
                rem_wall_s = None

        if state.get("has_qualified"):
            refs_used = int(state.get("ref_attempts", 0))
            refs_rem = max(0, max_refinements - refs_used)
            res["refinements_used"] = refs_used
            res["refinements_remaining"] = refs_rem
            if refs_rem == 0:
                res["cand_stats"]["stop_hint"] = (
                    "Refinement budget exhausted (3/3 post-qualification attempts used). Copy `_tmp/best_verified.v` to `recovered.v` and finish."
                )
            elif status == "unknown" and int(state.get("unknown_after_qual", 0)) >= 2:
                res["cand_stats"]["stop_hint"] = (
                    "2-strike formal timeout circuit-breaker triggered with quality-accepted verified RTL on disk. "
                    "Copy `_tmp/best_verified.v` to `recovered.v` and finish cleanly."
                )
            elif rem_wall_s is not None and rem_wall_s < 140.0 and best_path.is_file():
                res["cand_stats"]["stop_hint"] = (
                    f"Only {int(max(0, rem_wall_s))}s left in budget with quality-accepted verified RTL saved in `_tmp/best_verified.v`. "
                    "Copy `_tmp/best_verified.v` to `recovered.v` and finish cleanly instead of risking timeout."
                )
            elif status == "unknown":
                res["cand_stats"]["stop_hint"] = (
                    "Refinement formal proof timed out while quality-accepted verified RTL exists in `_tmp/best_verified.v` — "
                    "restore `_tmp/best_verified.v` and finish unless an alignment-preserving simplification is obvious."
                )
            elif (
                status == "equiv"
                and refs_used >= 1
                and isinstance(prev_best_rc, int)
                and isinstance(best_rtl_cost, int)
                and isinstance(prev_best_bo, int)
            ):
                rc_saved = prev_best_rc - best_rtl_cost
                bo_saved = prev_best_bo - int(cand_stats["bool_ops"])
                if rc_saved < 10 and rc_saved * 100 < max(1, prev_best_rc) * 10 and bo_saved < 8:
                    res["cand_stats"]["stop_hint"] = (
                        f"Diminishing returns (saved {rc_saved} rtl_cost, {bo_saved} bool_ops on last refinement). "
                        "Stop now and deliver `_tmp/best_verified.v` as `recovered.v`."
                    )
        else:
            # Not yet quality_accepted (`cost > 30%`): NEVER fire early stop_hint!
            res["cand_stats"].pop("stop_hint", None)
            if status == "equiv" and orig_cost and isinstance(best_rtl_cost, int):
                res["quality_warning"] = (
                    f"Verified safety baseline saved in `_tmp/best_verified.v`, but SeqRTLCost={best_rtl_cost} "
                    f"still exceeds the <=30% quality bar (target <={(3 * int(orig_cost)) // 10}). "
                    "Keep simplifying using `top_cost_lines` & `cost_by_operator` — post-qualification 3-round budget has NOT started yet."
                )
            if rem_wall_s is not None and rem_wall_s < 45.0 and best_path.is_file():
                res["cand_stats"]["stop_hint"] = (
                    f"Only {int(max(0, rem_wall_s))}s left in budget — ensure `_tmp/best_verified.v` is saved at `recovered.v` now."
                )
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


def _parse_sat_cex(path: Path, sat_stdout: str = "") -> dict | None:
    ins, gold, gate = {}, {}, {}

    def _bucket(name: str, bstr: str) -> None:
        c = name.lstrip("\\")
        if c.startswith("in_"):
            ins[c[3:]] = bstr
        elif c.startswith("gold_"):
            gold[c[5:]] = bstr
        elif c.startswith("gate_"):
            gate[c[5:]] = bstr

    if path.is_file():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            # Yosys WaveDrom JSON: {"signal": [{"name": "in_a", "wave": "=4", "data": ["0001", ""]}, ...]}
            if isinstance(raw.get("signal"), list):
                for entry in raw["signal"]:
                    if not isinstance(entry, dict) or "name" not in entry:
                        continue
                    data = entry.get("data")
                    wave = str(entry.get("wave") or "")
                    if isinstance(data, list) and data:
                        bstr = str(data[0])
                    elif wave and wave[0] in "01xz":
                        bstr = wave[0]
                    else:
                        continue
                    _bucket(str(entry["name"]), bstr)
            # Legacy schema fallback
            elif isinstance(raw.get("models"), list) and raw["models"]:
                sigs = raw["models"][0].get("signals") or {}
                for k, v in sorted(sigs.items()):
                    bits = v.get("bits") if isinstance(v, dict) else str(v)
                    bstr = "".join(str(b) for b in reversed(bits)) if isinstance(bits, list) else str(bits)
                    _bucket(k, bstr)
        except Exception:
            pass
    if sat_stdout:
        for ln in sat_stdout.splitlines():
            m = re.match(r"^\s*\\?((?:in|gold|gate)_\S+)\s+\d+\s+\S+\s+([01xz]+)\b", ln)
            if m:
                _bucket(m.group(1), m.group(2))
    if ins or gold or gate:
        return {"inputs": ins, "expected": gold, "got": gate}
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
                "yosys", "-p",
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
                "cex": _parse_sat_cex(tdir / "cex.json", out_sat),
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
        print(f"Cone `{cid}` has {tot_in} input bits (> --max-inputs {args.max_inputs}). Pass --max-inputs {tot_in} if <= 14.")
        return 1
    if tot_in > 14:
        print(f"Refusing to enumerate > 14 input bits ({tot_in} bits).")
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


def _cmd_cost(args: argparse.Namespace) -> int:
    cand = Path(args.candidate).resolve()
    if not cand.is_file():
        print(json.dumps({"status": "error", "detail": f"missing file: {cand}"}))
        return 1
    meta = _load_meta()
    ctop = meta.get("candidate_top") or meta["top"]
    stats = _analyze_candidate_ops(
        cand.read_text(encoding="utf-8", errors="replace"),
        top_k=8, top=ctop, orig_cost=meta.get("orig_cost"),
    )
    print(json.dumps(stats, indent=2))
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


def _cmd_step_diff(args: argparse.Namespace) -> int:
    """Fast (~1-3s) arbitrary-state 1-step bijection & per-register/PO mismatch diagnostic."""
    cand = Path(args.candidate).resolve()
    ref = (_ROOT / "netlist.v").resolve()
    meta = _load_meta()
    ctop = meta.get("candidate_top") or meta["top"]
    if not cand.is_file():
        print(json.dumps({"status": "error", "detail": f"missing file: {cand}"}))
        return 1
    state_map_obj = None
    sm_arg = getattr(args, "state_map", None)
    sm_path = Path(sm_arg).resolve() if sm_arg else (_ROOT / "state_map.json")
    if sm_path.is_file():
        try:
            state_map_obj = json.loads(sm_path.read_text(encoding="utf-8"))
        except Exception as exc:
            print(json.dumps({"status": "error", "detail": f"bad state_map: {exc}"}))
            return 1
    with tempfile.TemporaryDirectory(dir=_TMP) as td:
        tdir = Path(td)
        try:
            gold_formal, _ = _ensure_cached_gold(ref, meta)
        except Exception as exc:
            print(json.dumps({"status": "error", "detail": str(exc)[-500:]}))
            return 1
        gate_formal = tdir / "gate.v"
        ok_e, err_e = _elab_with_init(
            cand, top=ctop, new_top="gate", out_v=gate_formal, work_dir=tdir,
            use_cells=False, formal=True, zero_uninit_ffs=False, timeout=30.0,
        )
        if not ok_e:
            print(json.dumps({"status": "error", "stage": "yosys_elaborate", "detail": err_e}))
            return 1
        import _bijection
        rst = meta.get("reset_port")
        rst_act = int(meta["reset_active"]) if rst is not None else None
        diag = _bijection.diagnose_step_bijection(
            gold_formal_v=gold_formal,
            gate_formal_v=gate_formal,
            gold_top="gold",
            gate_top="gate",
            clock_port=meta["clock_port"],
            reset_port=rst,
            reset_active=rst_act,
            output_masks=meta.get("output_masks") or None,
            state_map=state_map_obj,
            timeout=40.0,
        )
        print(json.dumps(diag, indent=2))
        return 0 if diag.get("status") == "ok" else 1


def main() -> int:
    ap = argparse.ArgumentParser(prog="netx_seq.py")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_v = sub.add_parser("verify", help="Full syntax, port, co-sim, formal SEC (auto-bijection + rIC3/ABC/Bitwuzla), and AST RTL cost audit")
    p_v.add_argument("candidate")
    p_v.add_argument("--timeout", type=int, default=0)
    p_v.add_argument("--against-best", action="store_true", help="Fast LCF transitivity proof against _tmp/best_verified.v")
    p_v.add_argument("--state-map", type=str, default=None, help="Optional JSON mapping gold FF/bus names to candidate reg names")

    p_cost = sub.add_parser("cost", help="Instant (<0.05s) elaborated AST rtl_cost & bool_ops audit")
    p_cost.add_argument("candidate")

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

    p_sd = sub.add_parser("step-diff", help="Fast (~1-3s) arbitrary-state 1-step per-register/PO mismatch check")
    p_sd.add_argument("candidate")
    p_sd.add_argument("--state-map", type=str, default=None, help="Optional JSON mapping gold FF/bus names to candidate reg names")

    args = ap.parse_args()
    if args.cmd == "verify":
        return _cmd_verify(args)
    if args.cmd == "cost":
        return _cmd_cost(args)
    if args.cmd == "cone":
        return _cmd_cone(args)
    if args.cmd == "check-cone":
        return _cmd_check_cone(args)
    if args.cmd == "table":
        return _cmd_table(args)
    if args.cmd == "sim-diff":
        return _cmd_sim_diff(args)
    if args.cmd == "step-diff":
        return _cmd_step_diff(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
'''


def render_toolbox_script() -> str:
    """Return the self-contained hermetic `netx_seq.py` CLI script."""
    return _TOOLBOX_SCRIPT


def render_ast_cost_module() -> str:
    """Extract pure reference-free `source_cost` & `cost_hotspots` from `netx/providers/rtl_cost.py`.

    Single source of truth with ZERO NetX imports, ZERO host paths, and ZERO thresholds.
    """
    from pathlib import Path as _Path

    src = (_Path(__file__).resolve().parents[1] / "providers" / "rtl_cost.py").read_text(encoding="utf-8")
    cut_gate = src.index("\ndef gate_reduction(")
    idx_hotspots = src.index("\ndef cost_hotspots(")
    cut_warn = src.index("\ndef _quality_warning(")
    return src[:cut_gate].rstrip() + "\n\n" + src[idx_hotspots:cut_warn].lstrip()


def render_bijection_module() -> str:
    """Render standalone hermetic `_bijection.py` from `netx/seq/bijection.py`.

    Single source of truth with ZERO NetX imports and ZERO host paths.
    """
    from pathlib import Path as _Path

    src = (_Path(__file__).resolve().parent / "bijection.py").read_text(encoding="utf-8")
    shim = '''import os as _os, shutil as _shutil, signal as _signal, subprocess as _subprocess
from dataclasses import dataclass as _dc

@_dc
class _RunRes:
    returncode: int
    output: str
    timed_out: bool

def resolve_tool(name: str) -> str:
    p = _shutil.which(name)
    if not p:
        raise FileNotFoundError(name)
    return p

def run_safe(cmd: list[str], *, cwd: Path, timeout: float = 60.0, mem_limit_mb: float = 4096.0, cancel=None) -> _RunRes:
    def _pre() -> None:
        try: _os.setsid()
        except OSError: pass
        try: Path("/proc/self/oom_score_adj").write_text("500")
        except OSError: pass
    proc = _subprocess.Popen(cmd, cwd=str(cwd), stdout=_subprocess.PIPE, stderr=_subprocess.STDOUT, text=True, preexec_fn=_pre)
    try:
        out, _ = proc.communicate(timeout=max(0.5, float(timeout)))
        return _RunRes(int(proc.returncode or 0), out or "", False)
    except _subprocess.TimeoutExpired:
        try: _os.killpg(proc.pid, _signal.SIGKILL)
        except OSError: pass
        try: proc.wait(timeout=1.5)
        except Exception: pass
        return _RunRes(124, "", True)
'''
    needle = "from netx.loca.resources import resolve_tool, run_safe"
    assert needle in src, "bijection.py import line changed"
    return src.replace(needle, shim, 1)
