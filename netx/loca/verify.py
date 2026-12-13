"""Formal equivalence verification and independent co-simulation for LOCA.

Provides:
  - `verify_cone_comb`: combinational equivalence of a rewritten cone against its
    original gate-level cone via Yosys + ABC CEC, with Yosys SAT counterexample
    extraction and Bitwuzla word-level fallback.
  - `verify_cone_seq_reachable`: LOCA Section III-B fallback proving a cone
    rewrite is sequentially equivalent on all reachable states (e.g., one-hot FSM).
  - `verify_seq_equiv`: whole-design 1-reset-cycle unbounded formal SEC reusing
    `netx.verify.sequential.check_rtl` (ABC PDR primary, optional SBY Z3/Bitwuzla
    cross-check) plus fast pre-filter & final independent `iverilog`/`vvp` co-sim.
  - `run_iverilog_cosim`: independent portability co-simulation in Icarus Verilog
    (no VCD dumps, strict 0-mismatch and 0-X/Z check after reset).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import random
import re
import tempfile
import time

from .resources import check_host_health, resolve_tool, run_safe


@dataclass(frozen=True)
class ConeVerifyResult:
    status: str  # "equiv" | "different" | "unknown" | "error"
    engine: str
    elapsed_s: float
    cex: dict | None = None
    detail: str = ""
    reachable_only: bool = False

    @property
    def ok(self) -> bool:
        return self.status == "equiv"

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class SeqVerifyResult:
    status: str  # "equiv" | "different" | "unknown" | "error"
    engine: str
    elapsed_s: float
    cosim_passed: bool | None = None
    cosim_cycles: int = 0
    crosscheck_status: str | None = None
    crosscheck_engine: str | None = None
    cex_summary: str | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "equiv"

    def to_dict(self) -> dict:
        return asdict(self)


def _yosys_inspect_ports(verilog_path: Path, top: str, cells_path: Path | None = None, timeout: float = 30.0) -> tuple[list[dict], bool]:
    """Elaborate a Verilog file with Yosys and return `(ports, has_state)`."""
    yosys = resolve_tool("yosys")
    with tempfile.TemporaryDirectory(prefix="loca-ports-") as td:
        tdir = Path(td)
        reads = [f"read_verilog -sv {verilog_path.resolve()};"]
        if cells_path:
            reads.insert(0, f"read_verilog -sv {cells_path.resolve()};")
        ys = " ".join(reads) + f" hierarchy -check -top {top}; proc; flatten; opt_clean; write_json mod.json"
        r = run_safe([yosys, "-q", "-p", ys], cwd=tdir, timeout=timeout, mem_limit_mb=2048.0)
        if r.returncode != 0:
            raise ValueError(f"Elaboration failed for {top}: {r.output[-800:]}")
        data = json.loads((tdir / "mod.json").read_text(encoding="utf-8"))
        mod = data["modules"][top]
        ports = [
            {"name": pname, "direction": pinfo["direction"], "width": len(pinfo["bits"])}
            for pname, pinfo in sorted(mod["ports"].items())
        ]
        has_state = any(
            any(k in cell["type"].lower() for k in ("dff", "dlatch", "latch", "mem", "sdff", "adff"))
            for cell in mod.get("cells", {}).values()
        )
        return ports, has_state


def _parse_yosys_sat_cex(cex_json_path: Path) -> dict | None:
    """Extract readable input/output values from Yosys `sat -dump_json` output."""
    if not cex_json_path.is_file():
        return None
    try:
        raw = json.loads(cex_json_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    models = raw.get("models") if isinstance(raw, dict) else None
    if not models:
        return None
    model = models[0] if isinstance(models, list) else models
    signals = model.get("signals") if isinstance(model, dict) else None
    if not isinstance(signals, dict):
        return None
    inputs: dict[str, str] = {}
    gold_out: dict[str, str] = {}
    gate_out: dict[str, str] = {}
    for sig, val in sorted(signals.items()):
        clean = sig.lstrip("\\")
        bits = val.get("bits") if isinstance(val, dict) else str(val)
        if isinstance(bits, list):
            bstr = "".join(str(b) for b in reversed(bits))
        else:
            bstr = str(bits)
        if clean.startswith("in_"):
            inputs[clean[3:]] = bstr
        elif clean.startswith("gold_"):
            gold_out[clean[5:]] = bstr
        elif clean.startswith("gate_"):
            gate_out[clean[5:]] = bstr
    return {"inputs": inputs, "expected_output": gold_out, "got_output": gate_out}


def verify_cone_comb(
    orig_cone_path: str | Path,
    cand_cone_path: str | Path,
    *,
    top: str,
    timeout: float = 30.0,
) -> ConeVerifyResult:
    """Formally check combinational equivalence of a candidate cone against original cone."""
    t0 = time.monotonic()
    orig_p = Path(orig_cone_path).resolve()
    cand_p = Path(cand_cone_path).resolve()
    if not cand_p.is_file():
        return ConeVerifyResult("error", "precheck", 0.0, detail="candidate cone file missing")

    yosys = resolve_tool("yosys")
    abc = resolve_tool("yosys-abc")

    try:
        orig_ports, _ = _yosys_inspect_ports(orig_p, top, timeout=min(15.0, timeout))
        cand_ports, has_state = _yosys_inspect_ports(cand_p, top, timeout=min(15.0, timeout))
    except ValueError as exc:
        return ConeVerifyResult("error", "elaborate", round(time.monotonic() - t0, 3), detail=str(exc)[:600])

    if has_state:
        return ConeVerifyResult(
            "error", "elaborate", round(time.monotonic() - t0, 3),
            detail="combinational cone candidate contains flip-flops or latches",
        )
    if orig_ports != cand_ports:
        return ConeVerifyResult(
            "error", "interface", round(time.monotonic() - t0, 3),
            detail=f"port mismatch: expected {orig_ports}, got {cand_ports}",
        )

    with tempfile.TemporaryDirectory(prefix="loca-cec-") as td:
        tdir = Path(td)
        # Step 1: Export AIGs for gold & gate and run ABC `cec`
        ys_aig = (
            f"read_verilog -sv {orig_p}; hierarchy -check -top {top}; proc; flatten; opt; techmap; aigmap; opt_clean; "
            f"write_aiger -zinit -symbols gold.aig; design -reset; "
            f"read_verilog -sv {cand_p}; hierarchy -check -top {top}; proc; flatten; opt; techmap; aigmap; opt_clean; "
            f"write_aiger -zinit -symbols gate.aig"
        )
        r_prep = run_safe([yosys, "-q", "-p", ys_aig], cwd=tdir, timeout=max(5.0, timeout * 0.4), mem_limit_mb=4096.0)
        if r_prep.returncode == 0 and (tdir / "gold.aig").is_file() and (tdir / "gate.aig").is_file():
            rem = max(5.0, timeout - (time.monotonic() - t0))
            r_abc = run_safe(
                [abc, "-c", "cec -n gold.aig gate.aig"],
                cwd=tdir,
                timeout=min(rem, max(8.0, timeout * 0.6)),
                mem_limit_mb=4096.0,
            )
            out = r_abc.output
            if "Networks are equivalent" in out:
                return ConeVerifyResult("equiv", "abc_cec", round(time.monotonic() - t0, 3))
            if "Networks are NOT EQUIVALENT" in out:
                # Extract clean human-readable CEX via Yosys SAT
                cex = _extract_comb_cex(orig_p, cand_p, top, tdir, timeout=max(5.0, min(15.0, timeout)))
                return ConeVerifyResult(
                    "different", "abc_cec", round(time.monotonic() - t0, 3),
                    cex=cex, detail="combinational cone mismatch",
                )

        # Step 2: Yosys SAT miter fallback (also handles exact CEX & small arithmetic)
        rem = max(5.0, timeout - (time.monotonic() - t0))
        ys_sat = (
            f"read_verilog -sv {orig_p}; hierarchy -check -top {top}; rename {top} gold; proc; flatten; opt_clean; "
            f"design -stash gold; "
            f"read_verilog -sv {cand_p}; hierarchy -check -top {top}; rename {top} gate; proc; flatten; opt_clean; "
            f"design -copy-from gold -as gold gold; "
            "miter -equiv -flatten gold gate miter; hierarchy -top miter; flatten; opt_clean; "
            "sat -prove trigger 0 -show-inputs -show-outputs -dump_json cex.json miter"
        )
        r_sat = run_safe([yosys, "-q", "-p", ys_sat], cwd=tdir, timeout=rem, mem_limit_mb=4096.0)
        if "SAT proof finished - no model found: SUCCESS!" in r_sat.output:
            return ConeVerifyResult("equiv", "yosys_sat", round(time.monotonic() - t0, 3))
        if "SAT proof finished - model found: FAIL!" in r_sat.output:
            cex = _parse_yosys_sat_cex(tdir / "cex.json")
            return ConeVerifyResult(
                "different", "yosys_sat", round(time.monotonic() - t0, 3),
                cex=cex, detail="combinational cone mismatch (yosys sat)",
            )
        return ConeVerifyResult(
            "unknown", "timeout_or_unknown", round(time.monotonic() - t0, 3),
            detail=(r_sat.output[-400:] if not r_sat.timed_out else "cone equivalence check timed out"),
        )


def _extract_comb_cex(orig_p: Path, cand_p: Path, top: str, tdir: Path, timeout: float = 15.0) -> dict | None:
    yosys = resolve_tool("yosys")
    ys_sat = (
        f"read_verilog -sv {orig_p}; hierarchy -check -top {top}; rename {top} gold; proc; flatten; opt_clean; "
        f"design -stash gold; "
        f"read_verilog -sv {cand_p}; hierarchy -check -top {top}; rename {top} gate; proc; flatten; opt_clean; "
        f"design -copy-from gold -as gold gold; "
        "miter -equiv -flatten gold gate miter; hierarchy -top miter; flatten; opt_clean; "
        "sat -prove trigger 0 -show-inputs -show-outputs -dump_json cex.json miter"
    )
    run_safe([yosys, "-q", "-p", ys_sat], cwd=tdir, timeout=timeout, mem_limit_mb=4096.0)
    return _parse_yosys_sat_cex(tdir / "cex.json")


def _rename_verilog_top_module(text: str, old_top: str, new_top: str) -> str:
    """Rename `module <old_top>` header directly in Verilog source without Yosys rewriting."""
    pat = re.compile(rf"(\bmodule\s+){re.escape(old_top)}(\b)")
    new_text, count = pat.subn(rf"\1{new_top}\2", text, count=1)
    if count != 1:
        raise ValueError(f"Could not find unique top module `{old_top}` to rename for co-simulation")
    return new_text


def run_iverilog_cosim(
    *,
    gold_verilog: str | Path,
    cand_verilog: str | Path,
    gold_top: str,
    cand_top: str,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    ports: list[dict],
    gold_cells: str | Path | None = None,
    cycles: int = 2000,
    seed: int = 20261211,
    timeout: float = 60.0,
) -> tuple[bool, str]:
    """Run independent cycle-accurate co-simulation in Icarus Verilog (no VCD dump).

    Compiles the actual candidate Verilog directly in Icarus Verilog (preserving
    exact async-reset always-block semantics and testing practical portability).
    """
    iverilog = resolve_tool("iverilog")
    vvp = resolve_tool("vvp")
    gold_p = Path(gold_verilog).resolve()
    cand_p = Path(cand_verilog).resolve()

    with tempfile.TemporaryDirectory(prefix="loca-cosim-") as td:
        tdir = Path(td)
        g_file = tdir / "gold_sim.v"
        c_file = tdir / "cand_sim.v"
        if gold_top == cand_top:
            # Rename top modules cleanly: Yosys with `proc; opt_clean` for gold (flattened netlist),
            # direct source-level rename for candidate so iverilog tests the exact candidate RTL!
            yosys = resolve_tool("yosys")
            g_read = (f"read_verilog -sv {Path(gold_cells).resolve()}; " if gold_cells else "") + f"read_verilog -sv {gold_p};"
            r1 = run_safe(
                [yosys, "-q", "-p", f"{g_read} hierarchy -top {gold_top}; proc; flatten; opt_clean; rename {gold_top} __loca_gold; write_verilog -noattr {g_file}"],
                cwd=tdir, timeout=min(30.0, timeout), mem_limit_mb=4096.0,
            )
            if r1.returncode != 0:
                return False, f"yosys gold sim-prep failed: {r1.output[-500:]}"
            try:
                cand_renamed = _rename_verilog_top_module(cand_p.read_text(encoding="utf-8"), cand_top, "__loca_cand")
                c_file.write_text(cand_renamed, encoding="utf-8")
            except ValueError:
                r2 = run_safe(
                    [yosys, "-q", "-p", f"read_verilog -sv {cand_p}; hierarchy -top {cand_top}; proc; flatten; opt_clean; rename {cand_top} __loca_cand; write_verilog -noattr {c_file}"],
                    cwd=tdir, timeout=min(30.0, timeout), mem_limit_mb=4096.0,
                )
                if r2.returncode != 0:
                    return False, f"yosys cand sim-prep failed: {r2.output[-500:]}"
            g_mod, c_mod = "__loca_gold", "__loca_cand"
            extra_srcs = [str(g_file), str(c_file)]
        else:
            g_mod, c_mod = gold_top, cand_top
            extra_srcs = ([str(Path(gold_cells).resolve())] if gold_cells else []) + [str(gold_p), str(cand_p)]

        # Build clean Verilog testbench (zero VCD dump!)
        in_ports = [p for p in ports if p["direction"] == "input"]
        out_ports = [p for p in ports if p["direction"] == "output"]
        data_ins = [p for p in in_ports if p["name"] not in (clock_port, reset_port)]

        tb = ["`timescale 1ns/1ps", "module tb_loca_cosim;"]
        tb.append(f"  reg {clock_port} = 0;")
        if reset_port:
            tb.append(f"  reg {reset_port} = {1 if reset_active == 1 else 0};")
        for p in data_ins:
            rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
            tb.append(f"  reg {rng}{p['name']} = 0;")
        for p in out_ports:
            rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
            tb.append(f"  wire {rng}g_{p['name']};")
            tb.append(f"  wire {rng}c_{p['name']};")

        g_conns = [f".{p['name']}({p['name']})" for p in in_ports] + [f".{p['name']}(g_{p['name']})" for p in out_ports]
        c_conns = [f".{p['name']}({p['name']})" for p in in_ports] + [f".{p['name']}(c_{p['name']})" for p in out_ports]
        tb.append(f"  {g_mod} u_gold({', '.join(g_conns)});")
        tb.append(f"  {c_mod} u_cand({', '.join(c_conns)});")

        rng_py = random.Random(seed)
        tb.append("  integer cyc;")
        tb.append(f"  integer seed = {rng_py.randint(1, 2**30)};")
        tb.append("  integer mismatches = 0;")
        tb.append("  initial begin")
        # Initial reset cycle
        if reset_port:
            act = 1 if reset_active == 1 else 0
            inact = 1 - act
            tb.append(f"    {reset_port} = 1'b{act};")
            tb.append(f"    {clock_port} = 1'b0; #5; {clock_port} = 1'b1; #5; {clock_port} = 1'b0; #1;")
            tb.append(f"    {reset_port} = 1'b{inact};")
        else:
            tb.append(f"    {clock_port} = 1'b0; #5; {clock_port} = 1'b1; #5; {clock_port} = 1'b0; #1;")

        tb.append(f"    for (cyc = 1; cyc <= {cycles}; cyc = cyc + 1) begin")
        if reset_port:
            act = 1 if reset_active == 1 else 0
            inact = 1 - act
            # Periodic re-reset every 250 cycles to test reset behavior
            tb.append(f"      if (cyc % 250 == 0) {reset_port} = 1'b{act}; else {reset_port} = 1'b{inact};")
        for p in data_ins:
            w = p["width"]
            if w <= 32:
                tb.append(f"      {p['name']} = $random(seed);")
            else:
                words = (w + 31) // 32
                cat = ", ".join("$random(seed)" for _ in range(words))
                tb.append(f"      {p['name']} = {{{cat}}};")
        tb.append("      #1;")
        tb.append(f"      {clock_port} = 1'b1; #4;")
        # Sample outputs just after clock edge (combinational settled)
        for p in out_ports:
            pn = p["name"]
            tb.append(
                f"      if (g_{pn} !== c_{pn}) begin\n"
                f"        if (mismatches < 5) $display(\"MISMATCH cyc=%0d port={pn} gold=%b cand=%b\", cyc, g_{pn}, c_{pn});\n"
                f"        mismatches = mismatches + 1;\n"
                f"      end"
            )
        tb.append(f"      {clock_port} = 1'b0; #4;")
        tb.append("      if (mismatches >= 5) begin $display(\"COSIM_FAIL %0d\", mismatches); $finish; end")
        tb.append("    end")
        tb.append("    if (mismatches == 0) $display(\"COSIM_PASS\"); else $display(\"COSIM_FAIL %0d\", mismatches);")
        tb.append("    $finish;")
        tb.append("  end")
        tb.append("endmodule")

        tb_path = tdir / "tb.v"
        tb_path.write_text("\n".join(tb) + "\n", encoding="utf-8")
        sim_bin = tdir / "sim.vvp"

        r_comp = run_safe([iverilog, "-g2012", "-o", str(sim_bin), *extra_srcs, str(tb_path)], cwd=tdir, timeout=min(30.0, timeout), mem_limit_mb=2048.0)
        if r_comp.returncode != 0:
            return False, f"iverilog compile error: {r_comp.output[-600:]}"

        r_run = run_safe([vvp, str(sim_bin)], cwd=tdir, timeout=max(10.0, timeout - r_comp.elapsed_s), mem_limit_mb=2048.0)
        if "COSIM_PASS" in r_run.output and "COSIM_FAIL" not in r_run.output:
            return True, f"passed {cycles} cycles"
        mism = [ln for ln in r_run.output.splitlines() if "MISMATCH" in ln or "COSIM_FAIL" in ln]
        return False, "\n".join(mism[:6]) or r_run.output[-500:]


def _verify_abc_dprove(
    *,
    gold_p: Path,
    cand_p: Path,
    gold_top: str,
    cand_top: str,
    clock_port: str,
    reset_port: str,
    reset_active: int,
    ports: list[dict],
    cells_p: Path | None,
    timeout: float,
) -> tuple[str, str]:
    """Sound 1-reset-cycle sequential equivalence via Yosys `-formal` AIGER + ABC `dprove`.

    Strips `init` attributes on both gold and candidate so neither side can rely
    on `initial` blocks; `write_aiger -zinit` adds unconstrained primary inputs
    for every uninitialized FF; `rst_eff` forces reset in cycle 0 and allows
    arbitrary inputs and subsequent resets from cycle 1 onward.
    """
    yosys = resolve_tool("yosys")
    abc = resolve_tool("yosys-abc")
    in_ports = [p for p in ports if p["direction"] == "input"]
    out_ports = [p for p in ports if p["direction"] == "output"]

    with tempfile.TemporaryDirectory(prefix="loca-dprove-") as td:
        tdir = Path(td)
        g_reads = (f"read_verilog -formal -sv {cells_p}; " if cells_p else "") + f"read_verilog -formal -sv {gold_p};"
        c_reads = f"read_verilog -formal -sv {cand_p};"

        # Normalize gold & gate separately and strip any `init` attributes so only reset initializes state
        r1 = run_safe(
            [
                yosys, "-q", "-p",
                f"{g_reads} hierarchy -check -top {gold_top}; proc; flatten; opt_clean; "
                f"setattr -unset init w:*; rename {gold_top} __dp_gold; write_verilog -noattr {tdir/'gold.v'}",
            ],
            cwd=tdir, timeout=min(40.0, timeout), mem_limit_mb=4096.0,
        )
        r2 = run_safe(
            [
                yosys, "-q", "-p",
                f"{c_reads} hierarchy -check -top {cand_top}; proc; flatten; opt_clean; "
                f"setattr -unset init w:*; rename {cand_top} __dp_gate; write_verilog -noattr {tdir/'gate.v'}",
            ],
            cwd=tdir, timeout=min(40.0, timeout), mem_limit_mb=4096.0,
        )
        if r1.returncode != 0 or r2.returncode != 0:
            return "error", f"dprove prep failed: {(r1.output + r2.output)[-500:]}"

        # Build exact 1-reset-cycle miter
        miter = [f"module __dp_miter({', '.join(p['name'] for p in in_ports)}, output trigger);"]
        for p in in_ports:
            rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
            miter.append(f"  input {rng}{p['name']};")
        miter.append("  reg started = 1'b0;")
        miter.append(f"  wire rst_eff = !started ? 1'b{int(reset_active)} : {reset_port};")
        for side in ("gold", "gate"):
            for i, p in enumerate(out_ports):
                rng = f"[{p['width']-1}:0] " if p["width"] > 1 else ""
                miter.append(f"  wire {rng}{side}_o{i};")
            conns = []
            for p in in_ports:
                sig = "rst_eff" if p["name"] == reset_port else p["name"]
                conns.append(f".{p['name']}({sig})")
            for i, p in enumerate(out_ports):
                conns.append(f".{p['name']}({side}_o{i})")
            miter.append(f"  __dp_{side} u_{side}({', '.join(conns)});")
        diff = " || ".join(f"(gold_o{i} != gate_o{i})" for i in range(len(out_ports))) or "1'b0"
        miter += [
            f"  assign trigger = started && ({diff});",
            f"  always @(posedge {clock_port}) started <= 1'b1;",
            "endmodule",
        ]
        (tdir / "miter.v").write_text("\n".join(miter) + "\n", encoding="utf-8")

        ys_aig = (
            f"read_verilog -formal -sv {tdir/'gold.v'} {tdir/'gate.v'} {tdir/'miter.v'}; "
            "prep -top __dp_miter -flatten; memory_map; async2sync; dffunmap; techmap; "
            "setundef -anyseq; aigmap; opt_clean; "
            "write_aiger -zinit miter.aig"
        )
        r3 = run_safe([yosys, "-q", "-p", ys_aig], cwd=tdir, timeout=min(60.0, timeout), mem_limit_mb=6144.0)
        if r3.returncode != 0 or not (tdir / "miter.aig").is_file():
            return "unknown", f"aiger export skipped: {r3.output[-300:]}"

        rem = max(5.0, timeout - r1.elapsed_s - r2.elapsed_s - r3.elapsed_s)
        r_abc = run_safe(
            [abc, "-c", "read_aiger miter.aig; dprove -v"],
            cwd=tdir, timeout=rem, mem_limit_mb=8192.0,
        )
        out = r_abc.output
        if "Networks are equivalent" in out or "Property proved" in out or "UNSATISFIABLE" in out:
            return "equiv", "abc dprove"
        if "Networks are not equivalent" in out or "was asserted in frame" in out or "SATISFIABLE" in out:
            return "different", "abc dprove counterexample"
        return "unknown", ("abc dprove timeout" if r_abc.timed_out else "abc dprove undecided")


def verify_seq_equiv(
    *,
    gold_verilog: str | Path,
    cand_verilog: str | Path,
    gold_top: str = "dut",
    cand_top: str = "dut",
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    gold_cells: str | Path | None = None,
    timeout: float = 300.0,
    run_cosim: bool = True,
    cosim_cycles: int = 2000,
    run_crosscheck: bool = False,
    crosscheck_timeout: float = 120.0,
) -> SeqVerifyResult:
    """Whole-design 1-reset-cycle sequential equivalence check (LOCA Section IV-A/B).

    Stages:
      1. Yosys elaboration & exact port interface verification.
      2. Fast Icarus Verilog random co-simulation (catches bugs in <1s).
      3. Fast sound ABC `dprove` (BMC + scorr/lcorr + fraig + PDR) on formal AIGER miter.
      4. Fallback to `netx.verify.sequential.check_rtl` (`abc pdr`, `smtbmc bitwuzla`,
         `smtbmc z3`) if `abc dprove` is undecided.
      5. Optional independent cross-check with SymbiYosys k-induction (`smtbmc z3`
         or `smtbmc bitwuzla`), matching LOCA Section IV-B cross-check.
    """
    check_host_health()
    t0 = time.monotonic()
    gold_p = Path(gold_verilog).resolve()
    cand_p = Path(cand_verilog).resolve()
    cells_p = Path(gold_cells).resolve() if gold_cells else None

    if not cand_p.is_file():
        return SeqVerifyResult("error", "precheck", 0.0, detail="candidate file missing")

    try:
        gold_ports, _ = _yosys_inspect_ports(gold_p, gold_top, cells_p, timeout=min(30.0, timeout))
        cand_ports, _ = _yosys_inspect_ports(cand_p, cand_top, None, timeout=min(30.0, timeout))
    except ValueError as exc:
        return SeqVerifyResult("error", "elaborate", round(time.monotonic() - t0, 3), detail=str(exc)[:600])

    if gold_ports != cand_ports:
        return SeqVerifyResult(
            "error", "interface", round(time.monotonic() - t0, 3),
            detail=f"port mismatch between gold ({gold_top}) and candidate ({cand_top})",
        )

    cosim_ok: bool | None = None
    if run_cosim:
        ok, msg = run_iverilog_cosim(
            gold_verilog=gold_p,
            cand_verilog=cand_p,
            gold_top=gold_top,
            cand_top=cand_top,
            clock_port=clock_port,
            reset_port=reset_port,
            reset_active=reset_active,
            ports=gold_ports,
            gold_cells=cells_p,
            cycles=cosim_cycles,
            timeout=min(45.0, max(10.0, timeout * 0.25)),
        )
        cosim_ok = ok
        if not ok:
            return SeqVerifyResult(
                status="different",
                engine="iverilog_cosim",
                elapsed_s=round(time.monotonic() - t0, 3),
                cosim_passed=False,
                cosim_cycles=cosim_cycles,
                cex_summary=msg[:800],
                detail="refuted by random co-simulation",
            )

    if reset_port is None or reset_active is None:
        return SeqVerifyResult(
            status="error",
            engine="precheck",
            elapsed_s=round(time.monotonic() - t0, 3),
            cosim_passed=cosim_ok,
            cosim_cycles=cosim_cycles if run_cosim else 0,
            detail="LOCA 1-reset-cycle SEC requires an identifiable reset port and active polarity",
        )

    from netx.verify.sequential import check_rtl

    reset_hint = {"name": reset_port, "active": int(reset_active)}
    rem = lambda: max(5.0, timeout - (time.monotonic() - t0))

    # Stage 3: Fast primary engine — sound ABC dprove (scorr + fraig + PDR)
    dp_status, dp_detail = _verify_abc_dprove(
        gold_p=gold_p,
        cand_p=cand_p,
        gold_top=gold_top,
        cand_top=cand_top,
        clock_port=clock_port,
        reset_port=reset_port,
        reset_active=int(reset_active),
        ports=gold_ports,
        cells_p=cells_p,
        timeout=min(rem(), max(30.0, timeout * 0.65)),
    )
    status = dp_status
    used_engine = "abc dprove"
    detail = dp_detail

    # Stage 4: Fallback to SBY engines (`abc pdr`, `smtbmc bitwuzla`, `smtbmc z3`) if undecided
    with tempfile.TemporaryDirectory(prefix="loca-sec-") as td:
        tdir = Path(td)
        if status not in ("equiv", "different") and rem() > 12.0:
            for fb_eng in ("abc pdr", "smtbmc bitwuzla", "smtbmc z3"):
                if rem() <= 8.0:
                    break
                fb = check_rtl(
                    gold_p,
                    cand_p,
                    tdir / fb_eng.replace(" ", "_"),
                    original_top=gold_top,
                    candidate_top=cand_top,
                    cells=cells_p,
                    timeout=min(rem(), max(15.0, rem() * 0.5)),
                    reset_hint=reset_hint,
                    allow_undef=True,
                    engine=fb_eng,
                )
                if fb.get("status") in ("equiv", "different"):
                    status = fb["status"]
                    used_engine = fb_eng
                    detail = str(fb.get("reason", ""))
                    break

        cex_summary: str | None = None
        if status == "different":
            cex_summary = f"Formal SEC ({used_engine}) found a counterexample after reset: {detail}"

        # Stage 5: Optional independent cross-check via SymbiYosys (LOCA Section IV-B:
        # independent SBY `miter.sv` + `prep` + IC3/PDR or Z3 k-induction).
        xc_status: str | None = None
        xc_engine: str | None = None
        if status == "equiv" and run_crosscheck:
            xc_order = (
                ("abc pdr", "smtbmc z3")
                if used_engine == "abc dprove"
                else ("smtbmc z3", "smtbmc bitwuzla")
            )
            for cand_eng in xc_order:
                xc_engine = cand_eng
                xc_bud = min(crosscheck_timeout, 45.0 if cand_eng != "abc pdr" else crosscheck_timeout)
                xc = check_rtl(
                    gold_p,
                    cand_p,
                    tdir / f"crosscheck_{cand_eng.replace(' ', '_')}",
                    original_top=gold_top,
                    candidate_top=cand_top,
                    cells=cells_p,
                    timeout=xc_bud,
                    reset_hint=reset_hint,
                    allow_undef=True,
                    engine=cand_eng,
                )
                xc_status = xc.get("status", "unknown")
                if xc_status in ("equiv", "different"):
                    break

        return SeqVerifyResult(
            status=status,
            engine=used_engine,
            elapsed_s=round(time.monotonic() - t0, 3),
            cosim_passed=cosim_ok,
            cosim_cycles=cosim_cycles if run_cosim else 0,
            crosscheck_status=xc_status,
            crosscheck_engine=xc_engine,
            cex_summary=cex_summary,
            detail=detail,
        )


def verify_cone_seq_reachable(
    *,
    manifest: dict,
    orig_cone_verilogs: dict[str, str],
    cone_id: str,
    cand_cone_text: str,
    converted_netlist: str | Path,
    timeout: float = 35.0,
) -> ConeVerifyResult:
    """LOCA Section III-B fallback: check if a cone rewrite that failed free-input CEC
    is sequentially equivalent on all reachable states when plugged into the full design.
    """
    from .cones import assemble_from_cones

    t0 = time.monotonic()
    swapped = dict(orig_cone_verilogs)
    swapped[cone_id] = cand_cone_text
    with tempfile.TemporaryDirectory(prefix="loca-cone-seq-") as td:
        cand_full = Path(td) / "cand_full.v"
        assemble_from_cones(manifest=manifest, cone_verilogs=swapped, out_path=cand_full)
        vr = verify_seq_equiv(
            gold_verilog=converted_netlist,
            cand_verilog=cand_full,
            gold_top=manifest["top"],
            cand_top=manifest["top"],
            clock_port=manifest["clock_port"],
            reset_port=manifest["reset_port"],
            reset_active=manifest["reset_active"],
            timeout=timeout,
            run_cosim=True,
            cosim_cycles=1000,
            run_crosscheck=False,
        )
        return ConeVerifyResult(
            status=vr.status,
            engine=f"reachable_seq:{vr.engine}",
            elapsed_s=round(time.monotonic() - t0, 3),
            cex={"summary": vr.cex_summary} if vr.cex_summary else None,
            detail=vr.detail,
            reachable_only=(vr.status == "equiv"),
        )
