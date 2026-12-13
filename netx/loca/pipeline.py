"""Complete 3-stage LOCA pipeline (arXiv:2611.25324).

Stages:
  - Stage A (`extract_cones`): deterministic structural register grouping and
    cone extraction (splitting cones > 600 gates while preserving carry slices).
  - Stage B: parallel per-cone `codex exec` rewriting (gpt-6.2-astra high,
    NO `--ephemeral`) in isolated sandboxes with hermetic CEC feedback, up to 2
    CEX retries, reachable-state SEC fallback, and fail-safe retention.
  - Stage C: deterministic proven assembly -> optional block grouping ->
    iterative merging & cross-design cleanup (up to 8 verified rounds) ->
    minimum-operator candidate selection -> dual whole-design formal SEC
    (against converted + original netlist) -> independent co-simulation ->
    Codex deep-link publishing.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
import shutil
import time

from .codex_runner import CodexRunResult, publish_codex_sessions, run_codex_worker
from .cones import ConeDecomposition, assemble_from_cones, extract_cones
from .metrics import (
    CompressionMetrics,
    compare_candidate_rank,
    compute_compression,
    count_all_operators,
)
from .resources import check_host_health
from .verify import (
    ConeVerifyResult,
    SeqVerifyResult,
    _yosys_inspect_ports,
    run_iverilog_cosim,
    verify_cone_comb,
    verify_cone_seq_reachable,
    verify_seq_equiv,
)

# ---------------------------------------------------------------------------
# Hermetic Sandbox Checker Scripts (ZERO host repo paths, NEVER expose R/60%)
# ---------------------------------------------------------------------------

_HERMETIC_CONE_CHECKER = r'''#!/usr/bin/env python3
"""Hermetic combinational equivalence & operator-count checker for one logic cone."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

os.environ["PATH"] = "/opt/oss-cad-suite/bin:/usr/local/bin:/usr/bin:/bin"
_TMP = (Path.cwd() / "_tmp").resolve()
_TMP.mkdir(parents=True, exist_ok=True)
os.environ["TMPDIR"] = str(_TMP)

_STRIP_RE = re.compile(r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\])*\"", re.DOTALL)
_OP_RE = re.compile(
    r"<<<|>>>|===|!==|==|!=|<=|>=|<<|>>|&&|\|\||~&|~\||~\^|\^~|\*\*|[&|^~+\-*/%<>!?:]"
)


def _op_stats(text: str) -> dict:
    clean = _STRIP_RE.sub("", text)
    toks = _OP_RE.findall(clean)
    n_ops = len(toks) - toks.count(":")
    n_lines = sum(1 for ln in clean.splitlines() if ln.strip())
    return {"operators": n_ops, "lines": n_lines}


def _parse_cex(path: Path) -> dict | None:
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


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"status": "error", "detail": "usage: check_cone.py <candidate.v>"}))
        return 2
    cand = Path(sys.argv[1]).resolve()
    orig = (Path.cwd() / "cone_orig.v").resolve()
    meta = json.loads((Path.cwd() / "cone_meta.json").read_text(encoding="utf-8"))
    top = meta["top"]
    if not cand.is_file():
        print(json.dumps({"status": "error", "detail": f"missing file: {cand}"}))
        return 1

    t0 = time.monotonic()
    orig_stats = _op_stats(orig.read_text(encoding="utf-8"))
    cand_stats = _op_stats(cand.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(dir=_TMP) as td:
        tdir = Path(td)
        # 1. Check candidate elaborates and is purely combinational with exact ports
        ys_chk = (
            f"read_verilog -sv {orig}; hierarchy -check -top {top}; proc; flatten; opt_clean; write_json orig.json; design -reset; "
            f"read_verilog -sv {cand}; hierarchy -check -top {top}; proc; flatten; opt_clean; write_json cand.json"
        )
        r = subprocess.run(["yosys", "-q", "-p", ys_chk], cwd=tdir, capture_output=True, text=True, timeout=25)
        if r.returncode != 0:
            print(json.dumps({"status": "error", "stage": "elaborate", "detail": (r.stdout + r.stderr)[-700:]}))
            return 1
        om = json.loads((tdir / "orig.json").read_text())["modules"][top]
        cm = json.loads((tdir / "cand.json").read_text())["modules"][top]
        oports = sorted((k, v["direction"], len(v["bits"])) for k, v in om["ports"].items())
        cports = sorted((k, v["direction"], len(v["bits"])) for k, v in cm["ports"].items())
        if oports != cports:
            print(json.dumps({"status": "error", "stage": "ports", "expected": oports, "got": cports}))
            return 1
        if any(any(k in cell["type"].lower() for k in ("dff", "latch", "mem")) for cell in cm.get("cells", {}).values()):
            print(json.dumps({"status": "error", "stage": "state", "detail": "combinational cone must not contain flip-flops or latches"}))
            return 1

        # 2. ABC CEC
        ys_aig = (
            f"read_verilog -sv {orig}; hierarchy -check -top {top}; proc; flatten; opt; techmap; aigmap; opt_clean; write_aiger -zinit -symbols gold.aig; design -reset; "
            f"read_verilog -sv {cand}; hierarchy -check -top {top}; proc; flatten; opt; techmap; aigmap; opt_clean; write_aiger -zinit -symbols gate.aig"
        )
        r2 = subprocess.run(["yosys", "-q", "-p", ys_aig], cwd=tdir, capture_output=True, text=True, timeout=25)
        if r2.returncode == 0 and (tdir / "gold.aig").is_file() and (tdir / "gate.aig").is_file():
            r_abc = subprocess.run(["yosys-abc", "-c", "cec -n gold.aig gate.aig"], cwd=tdir, capture_output=True, text=True, timeout=25)
            out = r_abc.stdout + r_abc.stderr
            if "Networks are equivalent" in out:
                print(json.dumps({
                    "status": "equiv",
                    "engine": "abc_cec",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                    "orig_stats": orig_stats,
                    "cand_stats": cand_stats,
                }))
                return 0

        # 3. Yosys SAT fallback / CEX extraction
        ys_sat = (
            f"read_verilog -sv {orig}; hierarchy -check -top {top}; rename {top} gold; proc; flatten; opt_clean; design -stash gold; "
            f"read_verilog -sv {cand}; hierarchy -check -top {top}; rename {top} gate; proc; flatten; opt_clean; design -copy-from gold -as gold gold; "
            "miter -equiv -flatten gold gate miter; hierarchy -top miter; flatten; opt_clean; "
            "sat -prove trigger 0 -show-inputs -show-outputs -dump_json cex.json miter"
        )
        r_sat = subprocess.run(["yosys", "-q", "-p", ys_sat], cwd=tdir, capture_output=True, text=True, timeout=30)
        out = r_sat.stdout + r_sat.stderr
        if "SAT proof finished - no model found: SUCCESS!" in out:
            print(json.dumps({
                "status": "equiv",
                "engine": "yosys_sat",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "orig_stats": orig_stats,
                "cand_stats": cand_stats,
            }))
            return 0
        if "SAT proof finished - model found: FAIL!" in out:
            print(json.dumps({
                "status": "different",
                "engine": "yosys_sat",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "cex": _parse_cex(tdir / "cex.json"),
                "orig_stats": orig_stats,
                "cand_stats": cand_stats,
            }))
            return 1
        print(json.dumps({"status": "unknown", "detail": out[-500:]}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
'''


_HERMETIC_SEQ_CHECKER = r'''#!/usr/bin/env python3
"""Hermetic sequential equivalence & operator-count checker for Stage-C assembly/cleanup."""
from __future__ import annotations

import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import time

os.environ["PATH"] = "/opt/oss-cad-suite/bin:/usr/local/bin:/usr/bin:/bin"
_TMP = (Path.cwd() / "_tmp").resolve()
_TMP.mkdir(parents=True, exist_ok=True)
os.environ["TMPDIR"] = str(_TMP)

_STRIP_RE = re.compile(r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\])*\"", re.DOTALL)
_OP_RE = re.compile(
    r"<<<|>>>|===|!==|==|!=|<=|>=|<<|>>|&&|\|\||~&|~\||~\^|\^~|\*\*|[&|^~+\-*/%<>!?:]"
)


def _op_stats(text: str) -> dict:
    clean = _STRIP_RE.sub("", text)
    toks = _OP_RE.findall(clean)
    n_ops = len(toks) - toks.count(":")
    n_lines = sum(1 for ln in clean.splitlines() if ln.strip())
    return {"operators": n_ops, "lines": n_lines}


def _cosim(gold_v: Path, cand_v: Path, meta: dict, tdir: Path, cycles: int = 1200) -> tuple[bool, str]:
    top = meta["top"]
    clk = meta["clock_port"]
    rst = meta.get("reset_port")
    rst_act = meta.get("reset_active")
    ports = meta["ports"]

    g_sim = tdir / "g_sim.v"
    c_sim = tdir / "c_sim.v"
    r1 = subprocess.run(["yosys", "-q", "-p", f"read_verilog -sv {gold_v}; hierarchy -top {top}; proc; flatten; opt_clean; rename {top} __g; write_verilog -noattr {g_sim}"], cwd=tdir, capture_output=True, text=True, timeout=30)
    if r1.returncode != 0:
        return False, (r1.stdout + r1.stderr)[-600:]
    cand_txt = cand_v.read_text(encoding="utf-8", errors="replace")
    cand_ren, cnt = re.subn(rf"(\bmodule\s+){re.escape(top)}(\b)", r"\1__c\2", cand_txt, count=1)
    if cnt == 1:
        c_sim.write_text(cand_ren, encoding="utf-8")
    else:
        r2 = subprocess.run(["yosys", "-q", "-p", f"read_verilog -sv {cand_v}; hierarchy -top {top}; proc; flatten; opt_clean; rename {top} __c; write_verilog -noattr {c_sim}"], cwd=tdir, capture_output=True, text=True, timeout=30)
        if r2.returncode != 0:
            return False, (r2.stdout + r2.stderr)[-600:]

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
    tb.append("  integer cyc, seed = 13579, mm = 0;")
    tb.append("  initial begin")
    if rst:
        a = 1 if rst_act == 1 else 0
        tb.append(f"    {rst} = 1'b{a}; {clk} = 0; #5; {clk} = 1; #5; {clk} = 0; #1; {rst} = 1'b{1-a};")
    else:
        tb.append(f"    {clk} = 0; #5; {clk} = 1; #5; {clk} = 0; #1;")
    tb.append(f"    for (cyc = 1; cyc <= {cycles}; cyc = cyc + 1) begin")
    if rst:
        a = 1 if rst_act == 1 else 0
        tb.append(f"      if (cyc % 200 == 0) {rst} = 1'b{a}; else {rst} = 1'b{1-a};")
    for p in dins:
        w = p["width"]
        if w <= 32:
            tb.append(f"      {p['name']} = $random(seed);")
        else:
            tb.append(f"      {p['name']} = {{{', '.join('$random(seed)' for _ in range((w+31)//32))}}};")
    tb.append(f"      #1; {clk} = 1; #4;")
    for p in outs:
        pn = p["name"]
        tb.append(f"      if (g_{pn} !== c_{pn}) begin if (mm < 4) $display(\"MISMATCH cyc=%0d port={pn} gold=%b cand=%b\", cyc, g_{pn}, c_{pn}); mm = mm + 1; end")
    tb.append(f"      {clk} = 0; #4; if (mm >= 4) begin $display(\"COSIM_FAIL\"); $finish; end")
    tb.append("    end")
    tb.append("    if (mm == 0) $display(\"COSIM_PASS\"); else $display(\"COSIM_FAIL\"); $finish;")
    tb.append("  end")
    tb.append("endmodule")
    tb_p = tdir / "tb.v"
    tb_p.write_text("\n".join(tb) + "\n")
    rc = subprocess.run(["iverilog", "-g2012", "-o", str(tdir / "sim.vvp"), str(g_sim), str(c_sim), str(tb_p)], cwd=tdir, capture_output=True, text=True, timeout=25)
    if rc.returncode != 0:
        return False, (rc.stdout + rc.stderr)[-500:]
    rr = subprocess.run(["vvp", str(tdir / "sim.vvp")], cwd=tdir, capture_output=True, text=True, timeout=25)
    out = rr.stdout + rr.stderr
    if "COSIM_PASS" in out and "COSIM_FAIL" not in out:
        return True, "ok"
    lines = [ln for ln in out.splitlines() if "MISMATCH" in ln]
    return False, "\n".join(lines[:5]) or out[-400:]


def _sby_prove(gold_v: Path, cand_v: Path, meta: dict, tdir: Path, timeout_s: int = 90) -> tuple[str, str]:
    top = meta["top"]
    clk = meta["clock_port"]
    rst = meta["reset_port"]
    rst_act = int(meta["reset_active"])
    ports = meta["ports"]
    ins = [p for p in ports if p["direction"] == "input"]
    outs = [p for p in ports if p["direction"] == "output"]

    # Fast sound ABC dprove first (1-reset-cycle miter AIGER with -formal & -zinit)
    r1 = subprocess.run(
        ["yosys", "-q", "-p", f"read_verilog -formal -sv {gold_v}; hierarchy -check -top {top}; proc; flatten; opt_clean; setattr -unset init w:*; rename {top} gold; write_verilog -noattr {tdir/'gold.v'}"],
        cwd=tdir, capture_output=True, text=True, timeout=30,
    )
    r2 = subprocess.run(
        ["yosys", "-q", "-p", f"read_verilog -formal -sv {cand_v}; hierarchy -check -top {top}; proc; flatten; opt_clean; setattr -unset init w:*; rename {top} gate; write_verilog -noattr {tdir/'gate.v'}"],
        cwd=tdir, capture_output=True, text=True, timeout=30,
    )
    if r1.returncode != 0 or r2.returncode != 0:
        return "error", (r1.stdout + r1.stderr + r2.stdout + r2.stderr)[-600:]

    dm = [f"module dp_miter({', '.join(p['name'] for p in ins)}, output trigger);"]
    for p in ins:
        rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
        dm.append(f"  input {rng}{p['name']};")
    dm.append("  reg started = 1'b0;")
    dm.append(f"  wire rst_eff = !started ? 1'b{rst_act} : {rst};")
    for side in ("gold", "gate"):
        for i, p in enumerate(outs):
            rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
            dm.append(f"  wire {rng}{side}_o{i};")
        conns = [f".{p['name']}({'rst_eff' if p['name'] == rst else p['name']})" for p in ins] + [f".{p['name']}({side}_o{i})" for i, p in enumerate(outs)]
        dm.append(f"  {side} u_{side}({', '.join(conns)});")
    diff = " || ".join(f"(gold_o{i} != gate_o{i})" for i in range(len(outs))) or "1'b0"
    dm += [f"  assign trigger = started && ({diff});", f"  always @(posedge {clk}) started <= 1'b1;", "endmodule"]
    (tdir / "dp_miter.v").write_text("\n".join(dm) + "\n")
    ra = subprocess.run(
        ["yosys", "-q", "-p", f"read_verilog -formal -sv {tdir/'gold.v'} {tdir/'gate.v'} {tdir/'dp_miter.v'}; prep -top dp_miter -flatten; memory_map; async2sync; dffunmap; techmap; setundef -anyseq; aigmap; opt_clean; write_aiger -zinit {tdir/'miter.aig'}"],
        cwd=tdir, capture_output=True, text=True, timeout=45,
    )
    if ra.returncode == 0 and (tdir / "miter.aig").is_file():
        try:
            rdp = subprocess.run(["yosys-abc", "-c", f"read_aiger {tdir/'miter.aig'}; dprove"], cwd=tdir, capture_output=True, text=True, timeout=max(20, timeout_s // 2))
            dp_out = rdp.stdout + rdp.stderr
            if "Networks are equivalent" in dp_out or "Property proved" in dp_out or "UNSATISFIABLE" in dp_out:
                return "equiv", "abc dprove"
            if "Networks are not equivalent" in dp_out or "was asserted in frame" in dp_out:
                return "different", "abc dprove counterexample"
        except subprocess.TimeoutExpired:
            pass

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
    miter += [
        "  reg started = 0;",
        f"  always @(posedge {clk}) begin",
        f"    if (!started) assume({rst} == 1'b{rst_act});",
        f"    if (started) assert({eq});",
        "    started <= 1;",
        "  end",
        "endmodule",
    ]
    (tdir / "miter.sv").write_text("\n".join(miter) + "\n")

    for eng, script_extra in [
        ("abc pdr", "techmap\nsetundef -anyseq\nopt_clean\n"),
        ("smtbmc bitwuzla", ""),
    ]:
        sby_cfg = (
            f"[options]\nmode prove\ndepth 32\ntimeout {timeout_s}\n"
            f"[engines]\n{eng}\n"
            "[script]\nread_verilog -formal -sv gold.v gate.v miter.sv\n"
            "prep -top miter -flatten\nasync2sync\ndffunmap\n"
            + script_extra
            + "[files]\ngold.v\ngate.v\nmiter.sv\n"
        )
        sby_f = tdir / f"check_{eng.replace(' ', '_')}.sby"
        sby_f.write_text(sby_cfg)
        try:
            rs = subprocess.run(["sby", "-f", str(sby_f)], cwd=tdir, capture_output=True, text=True, timeout=timeout_s + 10)
            out = rs.stdout + rs.stderr
            if "DONE (PASS" in out:
                return "equiv", eng
            if "DONE (FAIL" in out:
                return "different", f"{eng} counterexample"
        except subprocess.TimeoutExpired:
            continue
    return "unknown", "formal proof timed out"


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"status": "error", "detail": "usage: check_step.py <candidate.v>"}))
        return 2
    cand = Path(sys.argv[1]).resolve()
    ref = (Path.cwd() / "current.v").resolve()
    meta = json.loads((Path.cwd() / "design_meta.json").read_text(encoding="utf-8"))
    if not cand.is_file():
        print(json.dumps({"status": "error", "detail": f"missing file: {cand}"}))
        return 1

    t0 = time.monotonic()
    ref_stats = _op_stats(ref.read_text(encoding="utf-8"))
    cand_stats = _op_stats(cand.read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory(dir=_TMP) as td:
        tdir = Path(td)
        ok, msg = _cosim(ref, cand, meta, tdir, cycles=1200)
        if not ok:
            print(json.dumps({
                "status": "different",
                "engine": "cosim",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "cex": msg,
                "ref_stats": ref_stats,
                "cand_stats": cand_stats,
            }))
            return 1
        status, eng = _sby_prove(ref, cand, meta, tdir, timeout_s=int(meta.get("check_timeout_s", 90)))
        print(json.dumps({
            "status": status,
            "engine": eng,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "ref_stats": ref_stats,
            "cand_stats": cand_stats,
        }))
        return 0 if status == "equiv" else 1


if __name__ == "__main__":
    raise SystemExit(main())
'''


# ---------------------------------------------------------------------------
# Prompts (LOCA Section III-B, III-C & IV-A: ask for compact readable RTL,
# NEVER mention R or the 60% lift threshold!)
# ---------------------------------------------------------------------------

def _cone_prompt(cone_meta: dict, retry_feedback: str | None = None) -> str:
    cid = cone_meta["cone_id"]
    kind = cone_meta["kind"]
    n_gates = cone_meta["n_gates"]
    out_w = cone_meta["out_width"]
    ports_desc = ", ".join(
        f"{p['name']}[{p['width']-1}:0]" if p["width"] > 1 else p["name"]
        for p in cone_meta["input_ports"]
    )
    out_desc = f"y_out[{out_w-1}:0]" if out_w > 1 else "y_out"
    role = "next-state combinational logic for a register group" if kind == "reg_group" else "combinational output logic"
    fb = ""
    if retry_feedback:
        fb = (
            "\n\nPREVIOUS ATTEMPT FAILED FORMAL VERIFICATION:\n"
            f"{retry_feedback}\n"
            "Fix the exact functional discrepancy shown above and re-verify.\n"
        )
    return f"""You are reverse-engineering a small combinational logic cone (`cone_orig.v`) into clean, compact, readable behavioral Verilog RTL (`cand.v`).

Task details:
- Module name: `{cid}` ({role}, {n_gates} gates)
- Inputs: {ports_desc}
- Output: {out_desc}
- Files in your current directory:
  - `cone_orig.v`: gate-level combinational logic cone to rewrite
  - `check_cone.py`: formal combinational equivalence checker (`python3 check_cone.py cand.v`)

Requirements:
1. Analyze `cone_orig.v` carefully and reconstruct the high-level word-level / behavioral logic:
   - Identify enable/hold conditions, synchronous resets/clears, counters/adders/subtractors (`+`, `-`), comparators (`==`, `!=`, `<`, `>=`), shifts/rotations, multiplexers (`if`/`else`, `case`), and state transitions.
   - Express the logic as concise, readable behavioral Verilog (combinational `always @*` and/or clean word-level `assign` statements).
   - Do NOT produce a gate-by-gate copy of `cone_orig.v`, and do NOT hide logic in giant enumerative truth-table `case` lookup tables.
2. Preserve the EXACT module name `{cid}` and EXACT port names, directions, and bit widths. Must be purely combinational (no flip-flops, no latches).
3. Write your rewritten module to `cand.v`.
4. Run `python3 check_cone.py cand.v` and confirm `"status": "equiv"` with significantly fewer operators than `cone_orig.v`.
   - If the checker reports a counterexample (`"status": "different"`), inspect the failing input/output bits, fix `cand.v`, and re-check until it proves equivalent.
   - You may write small temporary Python analysis scripts in `_tmp/` if helpful to inspect truth tables/structure, and delete them or leave them in `_tmp/`.
5. Stop as soon as `cand.v` is formally proved equivalent and cleanly written.{fb}"""


def _stage_c_merge_prompt(
    *,
    round_idx: int,
    max_rounds: int,
    top: str,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    n_modules: int,
    n_ops: int,
    n_lines: int,
    is_final_cleanup: bool,
) -> str:
    rst_desc = (
        f"reset `{reset_port}` (active-{'high' if reset_active == 1 else 'low'})"
        if reset_port
        else "no explicit reset port"
    )
    if is_final_cleanup:
        goal = (
            "This is a final cross-design cleanup pass. Remove any remaining duplicated logic, "
            "redundant intermediate wires/boolean gates, single-bit splits that belong to multi-bit "
            "words/arrays/FIFOs/counters/FSMs, and simplify expressions into clean idiomatic RTL."
        )
    elif round_idx == 1 and n_modules > 1:
        goal = (
            f"`current.v` currently contains {n_modules} separate cone submodules plus top module `{top}`. "
            "Merge and inline the cone modules into clean, cohesive RTL inside `{top}` (or a small number "
            "of clean functional submodules if the design is very large), eliminate logic duplicated across "
            "formerly overlapping cones (such as shared enable conditions, decoders, state checks, and "
            "comparisons), and combine related registers and control flow cleanly."
        )
    else:
        goal = (
            "Inspect `current.v` for remaining duplicated conditions/decoders, verbose bit-level expressions, "
            "fragmented registers/state encodings, or redundant helper modules, and simplify them into "
            "more compact, readable behavioral Verilog RTL."
        )

    return f"""You are performing Stage-C assembly and RTL simplification (round {round_idx}/{max_rounds}) on a formally verified sequential Verilog design (`current.v`).

Design interface:
- Top module: `{top}` (clock `{clock_port}`, {rst_desc})
- Current metrics: {n_ops} operators, {n_lines} non-empty lines, {n_modules} module(s)
- Checker in your workspace: `python3 check_step.py next.v` (runs co-simulation + unbounded formal sequential equivalence after 1 reset cycle against `current.v`)

Objective:
{goal}

Strict rules:
1. Preserve the EXACT top module name `{top}` and EXACT top-level port names, directions, and bit widths.
2. Write standard, synthesizable Verilog-2001/SystemVerilog (`next.v`) that compiles cleanly in both Yosys and Icarus Verilog (`iverilog -g2012`).
3. Do NOT hide logic in giant enumerative `case` truth tables; use genuine word-level arithmetic, comparisons, shifts, arrays/FIFOs, clean FSM `case (state)` blocks, and factored `if`/`else` control flow.
4. Keep changes clean and verifiable: run `python3 check_step.py next.v` and confirm `"status": "equiv"` with strictly fewer operators than `current.v`!
   - If `"status": "different"`, debug the mismatch and fix `next.v`.
   - If `"status": "unknown"` (formal proof timed out on an overly aggressive state re-encoding), make a cleaner/more local structural simplification (e.g., preserve register state mapping while deduplicating shared logic and lifting datapath/control expressions) so formal SEC proves quickly!
5. If `current.v` is already as clean and compact as possible and you cannot further reduce operators while passing formal equivalence, write the text `NO_FURTHER_SIMPLIFICATION` in your final message and do NOT leave an unverified `next.v`."""


# ---------------------------------------------------------------------------
# Result Data Structures
# ---------------------------------------------------------------------------

@dataclass
class ConeRunRecord:
    cone_id: str
    kind: str
    n_gates: int
    orig_bool: int
    orig_all_ops: int
    trivial: bool
    accepted: bool
    reachable_only: bool
    final_bool: int
    final_all_ops: int
    attempts: int
    verify_status: str
    verify_engine: str
    elapsed_s: float
    codex_links: list[str] = field(default_factory=list)
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class StageCRoundRecord:
    round_idx: int
    label: str
    accepted: bool
    stopped_early: bool
    verify_status: str
    verify_engine: str
    prev_ops: int
    cand_ops: int | None
    cand_lines: int | None
    elapsed_s: float
    codex_link: str | None = None
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class LocaRunResult:
    design_id: str
    model: str
    reasoning: str
    run_dir: str
    best_rtl_path: str
    selected_candidate: str
    lifted: bool
    equiv_converted: bool
    equiv_original: bool
    final_cosim_passed: bool
    crosscheck_status: str | None
    compression: dict
    stage_a: dict
    stage_b_summary: dict
    stage_c_rounds: list[dict]
    total_elapsed_s: float
    total_input_tokens: int
    total_cached_input_tokens: int
    total_output_tokens: int
    total_reasoning_output_tokens: int
    codex_links: list[str]
    sessions_md: str

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# Stage B Single-Cone Worker
# ---------------------------------------------------------------------------

def _process_single_cone(
    *,
    cone: dict,
    manifest: dict,
    orig_cone_verilogs: dict[str, str],
    converted_netlist: Path,
    stage_b_dir: Path,
    model: str,
    reasoning: str,
    cone_timeout_s: float,
    max_retries: int,
) -> tuple[ConeRunRecord, str]:
    cid = cone["cone_id"]
    orig_text = orig_cone_verilogs[cid]
    orig_ops = count_all_operators(orig_text)

    if cone["trivial"]:
        return (
            ConeRunRecord(
                cone_id=cid,
                kind=cone["kind"],
                n_gates=cone["n_gates"],
                orig_bool=orig_ops.n_bool_char,
                orig_all_ops=orig_ops.n_all_ops,
                trivial=True,
                accepted=False,
                reachable_only=False,
                final_bool=orig_ops.n_bool_char,
                final_all_ops=orig_ops.n_all_ops,
                attempts=0,
                verify_status="trivial_kept",
                verify_engine="none",
                elapsed_s=0.0,
            ),
            orig_text,
        )

    t0 = time.monotonic()
    cone_dir = stage_b_dir / cid
    cone_dir.mkdir(parents=True, exist_ok=True)
    # Run inside an opaque directory under /tmp so neither benchmark names nor
    # host repository files / AGENTS.md are ever visible to the LLM worker!
    import tempfile
    import uuid
    opaque_root = Path(tempfile.gettempdir()) / f"loca_task_{uuid.uuid4().hex[:10]}"
    work_dir = opaque_root / "task"
    work_dir.mkdir(parents=True, exist_ok=True)

    orig_cone_file = work_dir / "cone_orig.v"
    orig_cone_file.write_text(orig_text, encoding="utf-8")
    (work_dir / "cone_meta.json").write_text(
        json.dumps({"top": cid, "kind": cone["kind"], "out_width": cone["out_width"]}, indent=2),
        encoding="utf-8",
    )
    checker_p = work_dir / "check_cone.py"
    checker_p.write_text(_HERMETIC_CONE_CHECKER, encoding="utf-8")

    links: list[str] = []
    tot_in = tot_cached = tot_out = tot_reas = 0
    retry_fb: str | None = None
    best_text = orig_text
    best_rank = compare_candidate_rank(orig_text)
    accepted = False
    reachable_only = False
    last_status = "no_candidate"
    last_engine = "none"
    attempts_done = 0

    try:
        for attempt in range(1 + max_retries):
            check_host_health()
            attempts_done = attempt + 1
            sess_dir = cone_dir / f"attempt_{attempt}"
            cand_file = work_dir / "cand.v"
            if cand_file.exists():
                cand_file.unlink()

            prompt = _cone_prompt(cone, retry_feedback=retry_fb)
            cr: CodexRunResult = run_codex_worker(
                prompt=prompt,
                work_dir=work_dir,
                session_dir=sess_dir,
                model=model,
                reasoning=reasoning,
                timeout_s=cone_timeout_s,
                mem_limit_mb=6144.0,
            )
            if cr.codex_link:
                links.append(cr.codex_link)
            tot_in += cr.input_tokens
            tot_cached += cr.cached_input_tokens
            tot_out += cr.output_tokens
            tot_reas += cr.reasoning_output_tokens

            if not cand_file.is_file():
                last_status = "missing_cand"
                last_engine = "codex"
                retry_fb = "You did not write `cand.v`. Write the rewritten Verilog module to `cand.v` and verify it with `python3 check_cone.py cand.v`."
                continue

            cand_text = cand_file.read_text(encoding="utf-8", errors="replace")
            # Independent host combinational CEC
            vr: ConeVerifyResult = verify_cone_comb(orig_cone_file, cand_file, top=cid, timeout=45.0)
            last_status = vr.status
            last_engine = vr.engine

            # LOCA Section III-B fallback: reachable-state sequential equivalence
            if vr.status == "different" and cone["kind"] == "reg_group" and manifest.get("reset_port"):
                vr_seq = verify_cone_seq_reachable(
                    manifest=manifest,
                    orig_cone_verilogs=orig_cone_verilogs,
                    cone_id=cid,
                    cand_cone_text=cand_text,
                    converted_netlist=converted_netlist,
                    timeout=35.0,
                )
                if vr_seq.ok:
                    vr = vr_seq
                    last_status = vr.status
                    last_engine = vr.engine

            if vr.ok:
                c_ops = count_all_operators(cand_text)
                c_rank = compare_candidate_rank(cand_text)
                # Accept if strictly reduces operators OR strictly reduces Boolean ops
                improves = (c_ops.n_bool_char < orig_ops.n_bool_char) or (c_rank < best_rank)
                if improves:
                    best_text = cand_text
                    best_rank = c_rank
                    accepted = True
                    reachable_only = vr.reachable_only
                    (cone_dir / "accepted.v").write_text(cand_text, encoding="utf-8")
                    break
                retry_fb = (
                    f"Your `cand.v` passed equivalence, but has {c_ops.n_all_ops} operators "
                    f"(original has {orig_ops.n_all_ops}). Rewrite it using higher-level behavioral "
                    "RTL constructs instead of a gate-level transcription."
                )
            else:
                cex_s = json.dumps(vr.cex, indent=2) if vr.cex else vr.detail
                retry_fb = f"Status: {vr.status} ({vr.engine})\nDetails/Counterexample:\n{cex_s[:1200]}"
    finally:
        # Storage hygiene & strict isolation cleanup
        shutil.rmtree(opaque_root, ignore_errors=True)

    final_ops = count_all_operators(best_text)
    rec = ConeRunRecord(
        cone_id=cid,
        kind=cone["kind"],
        n_gates=cone["n_gates"],
        orig_bool=orig_ops.n_bool_char,
        orig_all_ops=orig_ops.n_all_ops,
        trivial=False,
        accepted=accepted,
        reachable_only=reachable_only,
        final_bool=final_ops.n_bool_char,
        final_all_ops=final_ops.n_all_ops,
        attempts=attempts_done,
        verify_status=last_status,
        verify_engine=last_engine,
        elapsed_s=round(time.monotonic() - t0, 3),
        codex_links=links,
        input_tokens=tot_in,
        cached_input_tokens=tot_cached,
        output_tokens=tot_out,
        reasoning_output_tokens=tot_reas,
    )
    return rec, best_text


def _count_modules(verilog: str) -> int:
    import re
    return len(re.findall(r"^\s*module\b", verilog, re.MULTILINE))


# ---------------------------------------------------------------------------
# Full 3-Stage LOCA Pipeline
# ---------------------------------------------------------------------------

def run_loca_pipeline(
    *,
    design_id: str,
    netlist_path: str | Path,
    out_dir: str | Path,
    top: str = "dut",
    cells_path: str | Path | None = None,
    clock_port: str | None = None,
    reset_port: str | None = None,
    reset_active: int | None = None,
    model: str = "gpt-6.2-astra",
    reasoning: str = "high",
    max_cone_gates: int = 600,
    cone_workers: int = 4,
    cone_timeout_s: float = 240.0,
    max_cone_retries: int = 2,
    max_merge_rounds: int = 8,
    stage_c_round_timeout_s: float = 360.0,
    final_proof_timeout_s: float = 600.0,
    run_crosscheck: bool = True,
    publish_sessions: bool = True,
) -> LocaRunResult:
    """Execute the full 3-stage LOCA pipeline on one anonymized gate-level netlist."""
    check_host_health()
    t0 = time.monotonic()
    netlist_p = Path(netlist_path).resolve()
    cells_p = Path(cells_path).resolve() if cells_path else None
    run_dir = Path(out_dir).resolve()
    run_dir.mkdir(parents=True, exist_ok=True)

    orig_netlist_text = netlist_p.read_text(encoding="utf-8")

    # ------------------------------------------------------------------
    # Stage A: Deterministic Cone Extraction
    # ------------------------------------------------------------------
    stage_a_dir = run_dir / "stage_a"
    decomp: ConeDecomposition = extract_cones(
        netlist_p,
        out_dir=stage_a_dir,
        top=top,
        cells_path=cells_p,
        clock_port=clock_port,
        reset_port=reset_port,
        reset_active=reset_active,
        max_cone_gates=max_cone_gates,
    )
    manifest = json.loads(Path(decomp.manifest_path).read_text(encoding="utf-8"))
    converted_p = Path(decomp.converted_verilog)
    clk = manifest["clock_port"]
    rst = manifest["reset_port"]
    rst_act = manifest["reset_active"]

    orig_cone_verilogs: dict[str, str] = {
        c["cone_id"]: Path(c["verilog_path"]).read_text(encoding="utf-8")
        for c in manifest["cones"]
    }

    # ------------------------------------------------------------------
    # Stage B: Parallel Per-Cone Rewriting + Formal Equivalence
    # ------------------------------------------------------------------
    stage_b_dir = run_dir / "stage_b"
    stage_b_dir.mkdir(parents=True, exist_ok=True)
    accepted_cones: dict[str, str] = {}
    cone_records: list[ConeRunRecord] = []

    bounded_workers = max(1, min(int(cone_workers), 6))
    with concurrent.futures.ThreadPoolExecutor(max_workers=bounded_workers) as ex:
        fut_map = {
            ex.submit(
                _process_single_cone,
                cone=c,
                manifest=manifest,
                orig_cone_verilogs=orig_cone_verilogs,
                converted_netlist=converted_p,
                stage_b_dir=stage_b_dir,
                model=model,
                reasoning=reasoning,
                cone_timeout_s=cone_timeout_s,
                max_retries=max_cone_retries,
            ): c["cone_id"]
            for c in manifest["cones"]
        }
        for fut in concurrent.futures.as_completed(fut_map):
            rec, text = fut.result()
            cone_records.append(rec)
            accepted_cones[rec.cone_id] = text

    cone_records.sort(key=lambda r: r.cone_id)
    (stage_b_dir / "stage_b_summary.json").write_text(
        json.dumps([r.to_dict() for r in cone_records], indent=2) + "\n",
        encoding="utf-8",
    )

    # ------------------------------------------------------------------
    # Stage C: Deterministic Assembly -> Iterative Merge/Cleanup -> Select
    # ------------------------------------------------------------------
    stage_c_dir = run_dir / "stage_c"
    stage_c_dir.mkdir(parents=True, exist_ok=True)

    v0_path = stage_c_dir / "v0_assembled.v"
    v0_text = assemble_from_cones(manifest=manifest, cone_verilogs=accepted_cones, out_path=v0_path)

    # Candidate pool: every formally verified version is retained (Section III-C)
    candidates: list[tuple[str, Path, str]] = []
    v0_sec = verify_seq_equiv(
        gold_verilog=converted_p,
        cand_verilog=v0_path,
        gold_top=top,
        cand_top=top,
        clock_port=clk,
        reset_port=rst,
        reset_active=rst_act,
        timeout=min(180.0, final_proof_timeout_s),
        run_cosim=True,
        cosim_cycles=1500,
        run_crosscheck=False,
    )
    if v0_sec.ok:
        candidates.append(("v0_assembled", v0_path, v0_text))
        current_path = v0_path
        current_text = v0_text
    else:
        # Fail-safe: fall back to deterministic raw assembly (guaranteed equivalent)
        raw_p = Path(decomp.assembled_raw_verilog)
        raw_text = raw_p.read_text(encoding="utf-8")
        candidates.append(("v0_raw_fallback", raw_p, raw_text))
        current_path = raw_p
        current_text = raw_text

    # Prepare Stage-C iterative merge & cleanup rounds:
    # Up to `max_merge_rounds` (8) rounds while multiple modules remain, and at
    # most 2 single-module cleanup passes once merged into one top module.
    import tempfile
    import uuid
    stage_c_rounds: list[StageCRoundRecord] = []
    consecutive_no_gain = 0
    single_mod_cleanup_passes = 0
    for r_idx in range(1, max_merge_rounds + 1):
        check_host_health()
        cur_ops = count_all_operators(current_text)
        cur_mods = _count_modules(current_text)
        if cur_mods == 1 and single_mod_cleanup_passes >= 2:
            break
        is_final_cleanup = (r_idx == max_merge_rounds) or (cur_mods == 1)
        label = f"round_{r_idx}_{'cleanup' if is_final_cleanup else 'merge'}"

        r_dir = stage_c_dir / label
        r_dir.mkdir(parents=True, exist_ok=True)
        opaque_c_root = Path(tempfile.gettempdir()) / f"loca_sc_{uuid.uuid4().hex[:10]}"
        w_dir = opaque_c_root / "task"
        w_dir.mkdir(parents=True, exist_ok=True)
        (w_dir / "current.v").write_text(current_text, encoding="utf-8")
        (w_dir / "design_meta.json").write_text(
            json.dumps(
                {
                    "top": top,
                    "clock_port": clk,
                    "reset_port": rst,
                    "reset_active": rst_act,
                    "ports": manifest["ports"],
                    "check_timeout_s": 90,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (w_dir / "check_step.py").write_text(_HERMETIC_SEQ_CHECKER, encoding="utf-8")

        prompt = _stage_c_merge_prompt(
            round_idx=r_idx,
            max_rounds=max_merge_rounds,
            top=top,
            clock_port=clk,
            reset_port=rst,
            reset_active=rst_act,
            n_modules=cur_mods,
            n_ops=cur_ops.n_all_ops,
            n_lines=cur_ops.line_count,
            is_final_cleanup=is_final_cleanup,
        )
        rt0 = time.monotonic()
        accepted_r = False
        stopped_early = False
        v_status = "no_candidate"
        v_engine = "none"
        cand_ops_val: int | None = None
        cand_lines_val: int | None = None
        ops_saved = 0
        try:
            cr = run_codex_worker(
                prompt=prompt,
                work_dir=w_dir,
                session_dir=r_dir / "session",
                model=model,
                reasoning=reasoning,
                timeout_s=stage_c_round_timeout_s,
                mem_limit_mb=6144.0,
            )

            stopped_early = "NO_FURTHER_SIMPLIFICATION" in (cr.last_message or "")
            next_file = w_dir / "next.v"

            if next_file.is_file():
                next_text = next_file.read_text(encoding="utf-8", errors="replace")
                c_ops = count_all_operators(next_text)
                cand_ops_val = c_ops.n_all_ops
                cand_lines_val = c_ops.line_count

                # Independent host sequential equivalence check against previous verified version
                vr = verify_seq_equiv(
                    gold_verilog=current_path,
                    cand_verilog=next_file,
                    gold_top=top,
                    cand_top=top,
                    clock_port=clk,
                    reset_port=rst,
                    reset_active=rst_act,
                    timeout=min(180.0, final_proof_timeout_s),
                    run_cosim=True,
                    cosim_cycles=1500,
                    run_crosscheck=False,
                )
                v_status = vr.status
                v_engine = vr.engine
                if vr.ok:
                    saved_p = stage_c_dir / f"v{r_idx}_{label}.v"
                    saved_p.write_text(next_text, encoding="utf-8")
                    candidates.append((label, saved_p, next_text))
                    if compare_candidate_rank(next_text) < compare_candidate_rank(current_text):
                        ops_saved = max(0, cur_ops.n_all_ops - c_ops.n_all_ops)
                        accepted_r = True
                        current_path = saved_p
                        current_text = next_text
                        consecutive_no_gain = 0
                    else:
                        consecutive_no_gain += 1
                else:
                    consecutive_no_gain += 1
            else:
                consecutive_no_gain += 1
        finally:
            shutil.rmtree(opaque_c_root, ignore_errors=True)

        if cur_mods == 1:
            single_mod_cleanup_passes += 1

        stage_c_rounds.append(
            StageCRoundRecord(
                round_idx=r_idx,
                label=label,
                accepted=accepted_r,
                stopped_early=stopped_early,
                verify_status=v_status,
                verify_engine=v_engine,
                prev_ops=cur_ops.n_all_ops,
                cand_ops=cand_ops_val,
                cand_lines=cand_lines_val,
                elapsed_s=round(time.monotonic() - rt0, 3),
                codex_link=cr.codex_link,
                input_tokens=cr.input_tokens,
                cached_input_tokens=cr.cached_input_tokens,
                output_tokens=cr.output_tokens,
                reasoning_output_tokens=cr.reasoning_output_tokens,
            )
        )
        # Stop cleanly once single-module cleanup converges (small marginal gain, agent stops, or 2 misses)
        new_mods = _count_modules(current_text)
        if stopped_early and new_mods == 1:
            break
        if cur_mods == 1 and accepted_r and ops_saved <= 3 and cur_ops.n_all_ops > 0 and (ops_saved / cur_ops.n_all_ops) < 0.15:
            break
        if consecutive_no_gain >= 2:
            break

    # ------------------------------------------------------------------
    # Stage C Selection, Dual Final Proof, Cross-Check & Final Co-Sim
    # ------------------------------------------------------------------
    # Select proven candidate with fewest operators, breaking ties by line count (Section III-C)
    best_label, best_path, best_text = min(candidates, key=lambda item: compare_candidate_rank(item[2]))
    final_rtl_path = run_dir / "recovered.v"
    final_rtl_path.write_text(best_text, encoding="utf-8")

    # Proof 1: Selected RTL vs LOCA's converted netlist (+ optional independent cross-check)
    proof_conv: SeqVerifyResult = verify_seq_equiv(
        gold_verilog=converted_p,
        cand_verilog=final_rtl_path,
        gold_top=top,
        cand_top=top,
        clock_port=clk,
        reset_port=rst,
        reset_active=rst_act,
        timeout=final_proof_timeout_s,
        run_cosim=True,
        cosim_cycles=2000,
        run_crosscheck=run_crosscheck,
        crosscheck_timeout=min(180.0, final_proof_timeout_s),
    )

    # Proof 2: Selected RTL vs ORIGINAL input netlist (Section III-C dual proof)
    proof_orig: SeqVerifyResult = verify_seq_equiv(
        gold_verilog=netlist_p,
        cand_verilog=final_rtl_path,
        gold_top=top,
        cand_top=top,
        clock_port=clk,
        reset_port=rst,
        reset_active=rst_act,
        gold_cells=cells_p,
        timeout=final_proof_timeout_s,
        run_cosim=False,
        run_crosscheck=False,
    )

    # Final independent portability co-simulation (10,000 cycles in Icarus Verilog)
    ports_meta, _ = _yosys_inspect_ports(netlist_p, top, cells_p, timeout=30.0)
    final_cosim_ok, final_cosim_msg = run_iverilog_cosim(
        gold_verilog=netlist_p,
        cand_verilog=final_rtl_path,
        gold_top=top,
        cand_top=top,
        clock_port=clk,
        reset_port=rst,
        reset_active=rst_act,
        ports=ports_meta,
        gold_cells=cells_p,
        cycles=10000,
        seed=987654321,
        timeout=90.0,
    )

    comp: CompressionMetrics = compute_compression(orig_netlist_text, best_text)
    lifted = bool(proof_conv.ok and proof_orig.ok and final_cosim_ok and comp.meets_lift_threshold)

    # Aggregate token accounting and deep links
    all_links: list[str] = []
    tot_in = tot_cached = tot_out = tot_reas = 0
    for r in cone_records:
        all_links.extend(r.codex_links)
        tot_in += r.input_tokens
        tot_cached += r.cached_input_tokens
        tot_out += r.output_tokens
        tot_reas += r.reasoning_output_tokens
    for r in stage_c_rounds:
        if r.codex_link:
            all_links.append(r.codex_link)
        tot_in += r.input_tokens
        tot_cached += r.cached_input_tokens
        tot_out += r.output_tokens
        tot_reas += r.reasoning_output_tokens

    sessions_md_path = run_dir / "sessions.md"
    if publish_sessions:
        publish_codex_sessions(run_dir, section_prefix=f"NetX-LOCA {design_id}")

    stage_b_summary = {
        "total_cones": len(cone_records),
        "nontrivial_cones": sum(1 for r in cone_records if not r.trivial),
        "accepted_cones": sum(1 for r in cone_records if r.accepted),
        "reachable_only_cones": sum(1 for r in cone_records if r.reachable_only),
        "cones": [r.to_dict() for r in cone_records],
    }
    stage_a_summary = {
        "n_ffs": decomp.n_ffs,
        "n_groups": decomp.n_groups,
        "n_cones": decomp.n_cones,
        "n_nontrivial_cones": decomp.n_nontrivial_cones,
        "max_cone_gates": decomp.max_cone_gates,
        "v0_sec_status": v0_sec.status,
        "v0_sec_engine": v0_sec.engine,
    }

    res = LocaRunResult(
        design_id=design_id,
        model=model,
        reasoning=reasoning,
        run_dir=str(run_dir),
        best_rtl_path=str(final_rtl_path),
        selected_candidate=best_label,
        lifted=lifted,
        equiv_converted=proof_conv.ok,
        equiv_original=proof_orig.ok,
        final_cosim_passed=final_cosim_ok,
        crosscheck_status=proof_conv.crosscheck_status,
        compression=comp.to_dict(),
        stage_a=stage_a_summary,
        stage_b_summary=stage_b_summary,
        stage_c_rounds=[r.to_dict() for r in stage_c_rounds],
        total_elapsed_s=round(time.monotonic() - t0, 3),
        total_input_tokens=tot_in,
        total_cached_input_tokens=tot_cached,
        total_output_tokens=tot_out,
        total_reasoning_output_tokens=tot_reas,
        codex_links=all_links,
        sessions_md=str(sessions_md_path),
    )
    (run_dir / "loca_result.json").write_text(json.dumps(res.to_dict(), indent=2) + "\n", encoding="utf-8")
    return res
