"""Pure-Python sequential white-box analysis & debugging probes (`netx.seq.probes`).

Replaces ad-hoc sandbox scripts with first-class typed operations callable from
both the NetX MCP server (`invoke`) and CLI (`netx call`):
  - `inspect_cone`: inspect a register-group or PO cone's exact port interface and folded equations
  - `check_cone_equiv`: fast (~0.1s) local combinational ABC CEC + Yosys SAT CEX on a single cone
  - `extract_cone_table`: exhaustive truth-table / hex LUT extraction for small cones (<= 14 inputs)
  - `run_sim_diff`: cycle-by-cycle stimulus & gold-vs-cand trace up to the first co-simulation mismatch
  - `run_step_diff`: 1-step per-register next-state / PO divergence via `diagnose_step_bijection`
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any

from netx.providers.rtl_cost import cost_hotspots, sequential_source_cost
from .bijection import diagnose_step_bijection
from .kernel import GoldArtifacts, _elaborate_verilog_with_init, preserve_init_aliases
from .runtime import rename_verilog_top_module, resolve_tool, run_safe


def _load_cone_index(analysis_dir: Path) -> list[dict[str, Any]]:
    idx_path = analysis_dir / "cones" / "index.json"
    if not idx_path.is_file():
        return []
    raw = json.loads(idx_path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, list) else []


def _resolve_cone(idx: list[dict[str, Any]], query: str) -> dict[str, Any] | None:
    q = str(query).strip()
    for c in idx:
        if c.get("cone_id") == q or c.get("target_name") == q:
            return c
    if not q.startswith("cone_"):
        pref = f"cone_{q}"
        for c in idx:
            if c.get("cone_id") == pref:
                return c
    return None


def _cone_verilog_path(adir: Path, c: dict[str, Any]) -> Path:
    vp = c.get("verilog_path")
    if isinstance(vp, str) and vp and Path(vp).is_file():
        return Path(vp)
    cid = c["cone_id"]
    for cand in (adir / "stage_a" / "cones" / f"{cid}.v", adir / "cones" / f"{cid}.v"):
        if cand.is_file():
            return cand
    return adir / "stage_a" / "cones" / f"{cid}.v"


def _cone_in_ports(c: dict[str, Any]) -> list[tuple[str, int]]:
    raw = c.get("in_ports") if c.get("in_ports") is not None else (c.get("input_ports") or [])
    out: list[tuple[str, int]] = []
    for p in raw:
        if isinstance(p, dict):
            out.append((str(p["name"]), int(p["width"])))
        elif isinstance(p, (list, tuple)) and len(p) >= 2:
            out.append((str(p[0]), int(p[1])))
    return out


def _cone_target_name(c: dict[str, Any]) -> str:
    if c.get("target_name"):
        return str(c["target_name"])
    if c.get("kind") == "reg_group" and c.get("group_id") is not None:
        return f"rg{c['group_id']}"
    cid = str(c.get("cone_id") or "")
    return cid[5:] if cid.startswith("cone_") else cid


def inspect_cone(analysis_dir: str | Path, cone_id: str | None = None) -> dict[str, Any]:
    """List available cones or return exact port interface and folded view for one cone."""
    adir = Path(analysis_dir).resolve()
    idx = _load_cone_index(adir)
    if not idx:
        return {
            "status": "error",
            "reason": "no extracted cones found; run recover_rtl(session_id) first to build structural cones",
        }
    if not cone_id:
        return {
            "status": "observed",
            "cone_count": len(idx),
            "cones": [
                {
                    "cone_id": c["cone_id"],
                    "target_name": _cone_target_name(c),
                    "out_width": c["out_width"],
                    "n_gates": c["n_gates"],
                    "n_inputs": len(_cone_in_ports(c)),
                }
                for c in idx
            ],
        }
    c = _resolve_cone(idx, cone_id)
    if c is None:
        return {
            "status": "error",
            "reason": f"unknown cone `{cone_id}`",
            "available_cones": [x["cone_id"] for x in idx[:30]],
        }
    cid = c["cone_id"]
    tname = _cone_target_name(c)
    cpath = _cone_verilog_path(adir, c)
    interface_lines: list[str] = []
    if cpath.is_file():
        interface_lines = [
            ln
            for ln in cpath.read_text(encoding="utf-8").splitlines()[:24]
            if ln.strip().startswith(("module ", "input ", "output ", ");"))
        ]
    folded_lines: list[str] = []
    fp = adir / "folded_cones.v"
    if fp.is_file():
        printing = False
        for ln in fp.read_text(encoding="utf-8").splitlines():
            if ln.startswith(f"// {tname}[") or ln.startswith(f"// {tname} ") or ln == f"// {tname}":
                printing = True
            elif printing and ln.startswith("// ") and not ln.startswith("  //"):
                break
            if printing:
                folded_lines.append(ln)
    return {
        "status": "observed",
        "cone_id": cid,
        "target_name": tname,
        "out_width": c["out_width"],
        "n_gates": c["n_gates"],
        "in_ports": [{"name": n, "width": w} for n, w in _cone_in_ports(c)],
        "interface": "\n".join(interface_lines),
        "folded_view": "\n".join(folded_lines[:400]),
        "cone_path": str(cpath) if cpath.is_file() else None,
    }


def _parse_sat_cex(path: Path, sat_stdout: str = "") -> dict[str, Any] | None:
    ins: dict[str, str] = {}
    gold: dict[str, str] = {}
    gate: dict[str, str] = {}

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


def check_cone_equiv(
    analysis_dir: str | Path,
    cone_id: str,
    verilog: str,
    *,
    timeout: float = 30.0,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Verify combinational equivalence of a candidate cone module against extracted cone `cone_id`."""
    adir = Path(analysis_dir).resolve()
    idx = _load_cone_index(adir)
    c = _resolve_cone(idx, cone_id)
    if c is None:
        return {
            "status": "error",
            "reason": f"unknown cone `{cone_id}` (run recover_rtl first if cones are not extracted)",
            "available_cones": [x["cone_id"] for x in idx[:20]],
        }
    cid = c["cone_id"]
    orig = _cone_verilog_path(adir, c)
    if not orig.is_file():
        return {"status": "error", "reason": f"cone file missing: {orig}"}

    t0 = time.monotonic()
    yosys = resolve_tool("yosys")
    abc = resolve_tool("yosys-abc")
    cost_info: dict[str, Any] | None = None
    try:
        sc = sequential_source_cost(verilog, top=cid)
        cost_info = {
            "cost": int(sc["cost"]),
            "by_operator": sc.get("by_operator", {}),
            "top_cost_lines": cost_hotspots(sc, text=verilog, top_n=4),
        }
    except Exception:
        cost_info = None

    with tempfile.TemporaryDirectory(prefix="netx-seq-cone-") as td:
        tdir = Path(td)
        cand = tdir / f"{cid}_cand.v"
        cand.write_text(verilog, encoding="utf-8")
        r = run_safe(
            [
                yosys, "-q", "-p",
                f"read_verilog -sv {orig}; hierarchy -check -top {cid}; proc; flatten; opt_clean; write_json orig.json; design -reset; "
                f"read_verilog -sv {cand}; hierarchy -check -top {cid}; proc; flatten; opt_clean; write_json cand.json",
            ],
            cwd=tdir,
            timeout=min(25.0, max(5.0, timeout * 0.5)),
            mem_limit_mb=2048.0,
            cancel=cancel,
        )
        if r.returncode != 0:
            return {"status": "error", "stage": "elaborate", "reason": r.output[-800:]}
        om = json.loads((tdir / "orig.json").read_text(encoding="utf-8"))["modules"][cid]
        cm = json.loads((tdir / "cand.json").read_text(encoding="utf-8"))["modules"][cid]
        oports = sorted((k, v["direction"], len(v["bits"])) for k, v in om["ports"].items())
        cports = sorted((k, v["direction"], len(v["bits"])) for k, v in cm["ports"].items())
        if oports != cports:
            return {"status": "error", "stage": "ports", "expected": oports, "got": cports}
        if any(any(k in cell["type"].lower() for k in ("dff", "latch", "mem")) for cell in cm.get("cells", {}).values()):
            return {"status": "error", "stage": "state", "reason": "cone must be purely combinational"}

        rem = max(3.0, timeout - (time.monotonic() - t0))
        r2 = run_safe(
            [
                yosys, "-q", "-p",
                f"read_verilog -sv {orig}; hierarchy -check -top {cid}; proc; flatten; opt; techmap; aigmap; opt_clean; write_aiger -zinit -symbols gold.aig; design -reset; "
                f"read_verilog -sv {cand}; hierarchy -check -top {cid}; proc; flatten; opt; techmap; aigmap; opt_clean; write_aiger -zinit -symbols gate.aig",
            ],
            cwd=tdir,
            timeout=min(25.0, rem),
            mem_limit_mb=2048.0,
            cancel=cancel,
        )
        if r2.returncode == 0 and (tdir / "gold.aig").is_file() and (tdir / "gate.aig").is_file():
            r_abc = run_safe(
                [abc, "-c", "cec -n gold.aig gate.aig"],
                cwd=tdir,
                timeout=max(3.0, timeout - (time.monotonic() - t0)),
                mem_limit_mb=2048.0,
                cancel=cancel,
            )
            if not r_abc.timed_out and "Networks are equivalent" in r_abc.output:
                return {
                    "status": "equiv",
                    "cone_id": cid,
                    "engine": "abc_cec",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                    "cost_audit": cost_info,
                }

        r_sat = run_safe(
            [
                yosys, "-p",
                f"read_verilog -sv {orig}; hierarchy -check -top {cid}; rename {cid} gold; proc; flatten; opt_clean; design -stash gold; "
                f"read_verilog -sv {cand}; hierarchy -check -top {cid}; rename {cid} gate; proc; flatten; opt_clean; design -copy-from gold -as gold gold; "
                "miter -equiv -flatten gold gate miter; hierarchy -top miter; flatten; opt_clean; "
                "sat -prove trigger 0 -show-inputs -show-outputs -dump_json cex.json miter",
            ],
            cwd=tdir,
            timeout=max(3.0, timeout - (time.monotonic() - t0)),
            mem_limit_mb=2048.0,
            cancel=cancel,
        )
        if "SAT proof finished - no model found: SUCCESS!" in r_sat.output:
            return {
                "status": "equiv",
                "cone_id": cid,
                "engine": "yosys_sat",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "cost_audit": cost_info,
            }
        if "SAT proof finished - model found: FAIL!" in r_sat.output:
            return {
                "status": "refuted",
                "cone_id": cid,
                "engine": "yosys_sat",
                "elapsed_s": round(time.monotonic() - t0, 3),
                "cex": _parse_sat_cex(tdir / "cex.json", r_sat.output),
                "cost_audit": cost_info,
            }
        return {
            "status": "unknown",
            "cone_id": cid,
            "elapsed_s": round(time.monotonic() - t0, 3),
            "reason": r_sat.output[-500:],
        }


def extract_cone_table(
    analysis_dir: str | Path,
    cone_id: str,
    *,
    max_inputs: int = 8,
    timeout: float = 25.0,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Exhaustively enumerate the truth table / hex LUT of a small combinational cone (<= 14 inputs)."""
    adir = Path(analysis_dir).resolve()
    idx = _load_cone_index(adir)
    c = _resolve_cone(idx, cone_id)
    if c is None:
        return {"status": "error", "reason": f"unknown cone `{cone_id}`"}
    cid = c["cone_id"]
    orig = _cone_verilog_path(adir, c)
    if not orig.is_file():
        return {"status": "error", "reason": f"cone file missing: {orig}"}

    ins = _cone_in_ports(c)
    tot_in = sum(w for _, w in ins)
    out_w = int(c["out_width"])
    eff_max = min(14, max(1, int(max_inputs)))
    if tot_in > eff_max:
        return {
            "status": "error",
            "reason": f"cone `{cid}` has {tot_in} input bits (> max_inputs={eff_max}; pass max_inputs<={min(14, tot_in)} if <=14)",
            "cone_id": cid,
            "total_input_bits": tot_in,
        }
    iverilog = resolve_tool("iverilog")
    vvp = resolve_tool("vvp")

    with tempfile.TemporaryDirectory(prefix="netx-seq-tbl-") as td:
        tdir = Path(td)
        tb = ["`timescale 1ns/1ps", "module tb;"]
        tb.append(f"  reg [{max(0, tot_in - 1)}:0] vec;")
        for name, w in ins:
            rng = f"[{w - 1}:0] " if w > 1 else ""
            tb.append(f"  wire {rng}p_{name};")
        off = 0
        for name, w in reversed(ins):
            tb.append(f"  assign p_{name} = vec[{off + w - 1}:{off}];")
            off += w
        orng = f"[{out_w - 1}:0] " if out_w > 1 else ""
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

        r1 = run_safe(
            [iverilog, "-g2012", "-o", str(tdir / "tbl.vvp"), str(orig), str(tb_p)],
            cwd=tdir,
            timeout=min(15.0, timeout * 0.5),
            mem_limit_mb=2048.0,
            cancel=cancel,
        )
        if r1.returncode != 0:
            return {"status": "error", "reason": f"iverilog error: {r1.output[-400:]}"}
        r2 = run_safe(
            [vvp, str(tdir / "tbl.vvp")],
            cwd=tdir,
            timeout=min(15.0, timeout * 0.5),
            mem_limit_mb=2048.0,
            cancel=cancel,
        )
        if r2.returncode != 0 or r2.timed_out:
            return {"status": "error", "reason": f"vvp error: {r2.output[-400:]}"}

        vals: list[str] = []
        for ln in r2.output.splitlines():
            parts = ln.strip().split()
            if len(parts) == 2 and parts[0].isdigit():
                vals.append(parts[1])

        hdr = ", ".join(f"{n}[{w - 1}:0]" if w > 1 else n for n, w in ins)
        lines: list[str] = []
        if tot_in <= 5:
            for idx_v, hx in enumerate(vals):
                lines.append(f"{idx_v:0{max(1, tot_in)}b} ({idx_v:2d}) -> 0x{hx}")
        else:
            for row in range(0, len(vals), 16):
                chunk = " ".join(vals[row : row + 16])
                lines.append(f"{row:3d}..{min(len(vals), row + 16) - 1:3d}: {chunk}")
        return {
            "status": "observed",
            "cone_id": cid,
            "inputs_msb_to_lsb": hdr,
            "total_input_bits": tot_in,
            "out_width": out_w,
            "entries": len(vals),
            "table": "\n".join(lines),
        }


def _elab_cand_for_sim(
    cand_v: Path,
    *,
    cand_top: str,
    new_top: str,
    out_v: Path,
    work_dir: Path,
    timeout: float = 30.0,
    cancel: threading.Event | None = None,
) -> tuple[bool, str]:
    yosys = resolve_tool("yosys")
    jp = work_dir / f"{new_top}.json"
    ys = (
        f"read_verilog -sv {cand_v.resolve()}; hierarchy -check -top {cand_top}; "
        f"proc; flatten; memory_map; opt_clean; opt_dff -keepdc; rename {cand_top} {new_top}; "
        f"write_json {jp}"
    )
    r = run_safe([yosys, "-q", "-p", ys], cwd=work_dir, timeout=timeout, mem_limit_mb=4096.0, cancel=cancel)
    if r.returncode == 0 and jp.is_file():
        data = json.loads(jp.read_text(encoding="utf-8"))
        mod = data["modules"][new_top]
        preserve_init_aliases(mod, zero_uninit_ffs=True)
        jp.write_text(json.dumps(data), encoding="utf-8")
        r2 = run_safe(
            [yosys, "-q", "-p", f"read_json {jp}; write_verilog -noattr {out_v}"],
            cwd=work_dir,
            timeout=timeout,
            mem_limit_mb=4096.0,
            cancel=cancel,
        )
        if r2.returncode == 0 and out_v.is_file():
            return True, ""
    try:
        ren = rename_verilog_top_module(cand_v.read_text(encoding="utf-8", errors="replace"), cand_top, new_top)
        out_v.write_text(ren, encoding="utf-8")
        return True, ""
    except Exception as exc:
        return False, (r.output[-500:] if r.output else str(exc))


def run_sim_diff(
    gold: GoldArtifacts,
    cand_verilog: str,
    *,
    cand_top: str,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str] | None = None,
    cycles: int = 400,
    seed: int = 1,
    history: int = 16,
    timeout: float = 40.0,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Run cycle-accurate Icarus Verilog co-simulation returning trace history on the first mismatch."""
    t0 = time.monotonic()
    iverilog = resolve_tool("iverilog")
    vvp = resolve_tool("vvp")
    masks = output_masks or {}

    with tempfile.TemporaryDirectory(prefix="netx-seq-simdiff-") as td:
        tdir = Path(td)
        cand_v = tdir / "cand.v"
        cand_v.write_text(cand_verilog, encoding="utf-8")
        c_sim = tdir / "c_sim.v"
        ok_c, err_c = _elab_cand_for_sim(
            cand_v,
            cand_top=cand_top,
            new_top="__c",
            out_v=c_sim,
            work_dir=tdir,
            timeout=min(25.0, timeout * 0.5),
            cancel=cancel,
        )
        if not ok_c:
            return {"status": "error", "stage": "elaborate", "reason": err_c}

        ins = [p for p in gold.ports if p["direction"] == "input"]
        outs = [p for p in gold.ports if p["direction"] == "output"]
        dins = [p for p in ins if p["name"] not in (clock_port, reset_port)]
        trace_hist = max(0, min(200, int(history)))

        tb = ["`timescale 1ns/1ps", "module tb;"]
        tb.append(f"  reg {clock_port} = 0;")
        if reset_port:
            tb.append(f"  reg {reset_port} = {1 if reset_active == 1 else 0};")
        for p in dins:
            rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
            tb.append(f"  reg {rng}{p['name']} = 0;")
        for p in outs:
            rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
            tb.append(f"  wire {rng}g_{p['name']}, c_{p['name']};")

        gc = [f".{p['name']}({p['name']})" for p in ins] + [f".{p['name']}(g_{p['name']})" for p in outs]
        cc = [f".{p['name']}({p['name']})" for p in ins] + [f".{p['name']}(c_{p['name']})" for p in outs]
        tb.append(f"  __loca_gold u_g({', '.join(gc)});")
        tb.append(f"  __c u_c({', '.join(cc)});")
        tb.append(f"  integer cyc, seed = {int(seed)}, mm = 0;")
        tb.append("  initial begin")
        if reset_port:
            a = 1 if reset_active == 1 else 0
            tb.append(f"    {reset_port} = 1'b{a}; {clock_port} = 0; #5; {clock_port} = 1; #5; {clock_port} = 0; #1; {reset_port} = 1'b{1 - a};")
        else:
            tb.append(f"    {clock_port} = 0; #5; {clock_port} = 1; #5; {clock_port} = 0; #1;")

        in_list = ([p for p in ins if p["name"] == reset_port] + dins)[:10]
        in_fmt = " ".join(f"{p['name']}=%h" for p in in_list)
        in_args = ", ".join(p["name"] for p in in_list)

        tb.append(f"    for (cyc = 1; cyc <= {int(cycles)}; cyc = cyc + 1) begin")
        if reset_port:
            a = 1 if reset_active == 1 else 0
            tb.append(f"      if (cyc == 1801) {reset_port} = 1'b{a}; else {reset_port} = 1'b{1 - a};")
        for p in dins:
            w = p["width"]
            if w <= 32:
                tb.append(f"      {p['name']} = $random(seed);")
            else:
                tb.append(f"      {p['name']} = {{{', '.join('$random(seed)' for _ in range((w + 31) // 32))}}};")
        tb.append(f"      #1; {clock_port} = 1; #4;")

        if trace_hist > 0:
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
        stop_lim = 1 if trace_hist > 0 else 4
        tb.append(f'      {clock_port} = 0; #4; if (mm >= {stop_lim}) begin $display("COSIM_FAIL"); $finish; end')
        tb.append("    end")
        tb.append('    if (mm == 0) $display("COSIM_PASS"); else $display("COSIM_FAIL"); $finish;')
        tb.append("  end")
        tb.append("endmodule")
        tb_p = tdir / "tb.v"
        tb_p.write_text("\n".join(tb) + "\n", encoding="utf-8")

        r1 = run_safe(
            [iverilog, "-g2012", "-o", str(tdir / "sim.vvp"), gold.gold_sim_path, str(c_sim), str(tb_p)],
            cwd=tdir,
            timeout=min(25.0, max(5.0, timeout - (time.monotonic() - t0))),
            mem_limit_mb=2048.0,
            cancel=cancel,
        )
        if r1.returncode != 0:
            return {"status": "error", "stage": "iverilog", "reason": r1.output[-600:]}
        r2 = run_safe(
            [vvp, str(tdir / "sim.vvp")],
            cwd=tdir,
            timeout=max(5.0, timeout - (time.monotonic() - t0)),
            mem_limit_mb=2048.0,
            cancel=cancel,
        )
        if r2.timed_out or r2.returncode != 0:
            return {"status": "error", "stage": "vvp", "reason": r2.output[-500:]}
        if "COSIM_PASS" in r2.output and "COSIM_FAIL" not in r2.output:
            return {
                "status": "candidate",
                "cosim_passed": True,
                "cycles": int(cycles),
                "seed": int(seed),
                "elapsed_s": round(time.monotonic() - t0, 3),
                "note": f"0 mismatches across {cycles} cycles (seed={seed}); simulation is NOT a formal proof.",
            }
        tlines = [ln for ln in r2.output.splitlines() if ln.startswith("TRACE ") or ln.startswith("MISMATCH ")]
        mlines = [ln for ln in tlines if ln.startswith("MISMATCH ")]
        return {
            "status": "refuted",
            "cosim_passed": False,
            "cycles": int(cycles),
            "seed": int(seed),
            "elapsed_s": round(time.monotonic() - t0, 3),
            "mismatches": mlines[:8],
            "trace": "\n".join(tlines[-(trace_hist + 4):]) if trace_hist > 0 else "\n".join(mlines[:6]),
        }


def run_step_diff(
    gold: GoldArtifacts,
    cand_verilog: str,
    *,
    cand_top: str,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str] | None = None,
    state_map: dict[str, Any] | None = None,
    timeout: float = 60.0,
    cancel: threading.Event | None = None,
) -> dict[str, Any]:
    """Run 1-step bijection next-state & PO divergence diagnostic against the gold netlist."""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="netx-seq-stepdiff-") as td:
        tdir = Path(td)
        cand_v = tdir / "cand.v"
        cand_v.write_text(cand_verilog, encoding="utf-8")
        gate_formal = tdir / "gate_formal.v"
        ok_g, _, err_g = _elaborate_verilog_with_init(
            cand_v,
            top=cand_top,
            new_top="__dp_gate",
            out_verilog=gate_formal,
            work_dir=tdir,
            formal=True,
            zero_uninit_ffs=False,
            timeout=min(25.0, max(5.0, timeout * 0.4)),
        )
        if not ok_g or not gate_formal.is_file():
            return {"status": "error", "stage": "elaborate", "reason": err_g[-600:]}
        res = diagnose_step_bijection(
            gold_formal_v=Path(gold.gold_formal_path),
            gate_formal_v=gate_formal,
            gold_top="__dp_gold",
            gate_top="__dp_gate",
            clock_port=clock_port,
            reset_port=reset_port,
            reset_active=reset_active,
            output_masks=output_masks,
            state_map=state_map,
            timeout=max(5.0, timeout - (time.monotonic() - t0)),
        )
        res.setdefault("elapsed_s", round(time.monotonic() - t0, 3))
        res["status"] = "observed"
        return res
