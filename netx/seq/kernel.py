"""Minimal LCF-style Trusted Sequential Proof Kernel (`netx.seq.kernel`).

Design principle (LCF Trusted Computing Base):
  - Everything produced during LLM exploration (candidate Verilog, local scripts,
    and even deterministic control-flow rewrites) is UNTRUSTED until certified by
    this small TCB kernel.
  - Only this module mints a `SeqCertificate` recording the cryptographic hashes
    of the reference netlist, candidate RTL, formal AIGER miter, inference rule,
    and solver witness.
  - Three sound inference rules:
      1. `SEQ_DIRECT_IND` : Unbounded 1-reset-cycle sequential induction on an
         `init`-stripped formal miter (`memory_map` + parallel `abc dprove || pdr`,
         with word-level `smtbmc bitwuzla` fallback) + Icarus Verilog co-sim.
      2. `SEQ_TRANS`      : LCF equivalence transitivity — given a valid
         certificate `orig ≡_seq base`, proving `base ≡_seq cand` certifies
         `orig ≡_seq cand` with an explicit parent certificate chain.
      3. `SEQ_REFACTOR`   : 0-token deterministic combinational control-flow
         refactoring (delegating directly to `netx.verify.control_refactor`)
         accepted ONLY when strictly lower operator cost AND certified via
         `SEQ_TRANS` / `SEQ_DIRECT_IND`.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Any

from netx.loca.metrics import compare_candidate_rank, count_all_operators
from netx.loca.resources import check_host_health, resolve_tool, run_safe
from netx.loca.verify import _rename_verilog_top_module
from netx.providers.rtl_cost import sequential_source_cost as _ast_source_cost


def rtl_quality_rank(verilog: str, *, top: str = "dut") -> tuple[int, int, int, int]:
    """Joint reference-free RTL quality rank (smaller is better):
    `(seq_rtl_cost, n_bool_char, n_all_ops, line_count)`.
    Prioritizes unified NetX Sequential RTL Cost (`C_ops + C_state`) while breaking ties
    by Boolean operator count (LOCA R), total lexical ops, and line count.
    """
    m = count_all_operators(verilog)
    try:
        ast_cost = int(_ast_source_cost(verilog, top=top)["cost"])
    except Exception:
        ast_cost = 999_999
    return (ast_cost, m.n_bool_char, m.n_all_ops, m.line_count)

_WIRE_DECL_ASSIGN_RE = re.compile(
    r"^(?P<indent>[ \t]*)wire\s+(?P<lhs>[A-Za-z_][A-Za-z0-9_$]*)\s*=\s*(?P<rhs>[^;]+);\s*(?://[^\n]*)?$"
)
_IDENT_WORD_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_$]*\b")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@dataclass(frozen=True)
class SeqCertificate:
    """Machine-checkable LCF sequential equivalence certificate minted by TCB."""

    cert_id: str
    rule: str                    # "SEQ_DIRECT_IND" | "SEQ_TRANS" | "SEQ_REFACTOR"
    gold_sha256: str
    cand_sha256: str
    top: str
    clock_port: str
    reset_port: str | None
    reset_active: int | None
    engine: str
    miter_aig_sha256: str | None
    cosim_cycles: int
    crosscheck_status: str | None = None
    crosscheck_engine: str | None = None
    parent_cert_id: str | None = None
    elapsed_s: float = 0.0
    verified_at_utc: str = ""
    cand_top: str | None = None
    output_masks: dict[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def save(self, path: str | Path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        return p


@dataclass(frozen=True)
class GoldArtifacts:
    """Content-addressed elaborated reference netlist artifacts (elaborated ONCE)."""

    netlist_path: str
    netlist_sha256: str
    top: str
    gold_formal_path: str
    gold_sim_path: str
    ports: list[dict[str, Any]]
    cells_path: str | None = None


@dataclass(frozen=True)
class SeqProofResult:
    status: str                  # "equiv" | "different" | "unknown" | "error"
    engine: str
    elapsed_s: float
    cosim_passed: bool | None = None
    cosim_cycles: int = 0
    crosscheck_status: str | None = None
    crosscheck_engine: str | None = None
    cex_summary: str | None = None
    detail: str = ""
    certificate: SeqCertificate | None = None
    certified_cand_ni_ffs: list[str] | None = None

    @property
    def ok(self) -> bool:
        return self.status == "equiv" and self.certificate is not None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        return d


def _mint_certificate(
    *,
    rule: str,
    gold_sha256: str,
    cand_sha256: str,
    top: str,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    engine: str,
    miter_aig_sha256: str | None,
    cosim_cycles: int,
    crosscheck_status: str | None = None,
    crosscheck_engine: str | None = None,
    parent_cert_id: str | None = None,
    elapsed_s: float = 0.0,
    cand_top: str | None = None,
    output_masks: dict[str, str] | None = None,
) -> SeqCertificate:
    raw = f"{rule}|{gold_sha256}|{cand_sha256}|{miter_aig_sha256 or ''}|{engine}|{parent_cert_id or ''}"
    cert_id = "seqcert_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    return SeqCertificate(
        cert_id=cert_id,
        rule=rule,
        gold_sha256=gold_sha256,
        cand_sha256=cand_sha256,
        top=top,
        clock_port=clock_port,
        reset_port=reset_port,
        reset_active=reset_active,
        engine=engine,
        miter_aig_sha256=miter_aig_sha256,
        cosim_cycles=cosim_cycles,
        crosscheck_status=crosscheck_status,
        crosscheck_engine=crosscheck_engine,
        parent_cert_id=parent_cert_id,
        elapsed_s=round(elapsed_s, 3),
        verified_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        cand_top=cand_top,
        output_masks=output_masks,
    )


def preserve_init_aliases(mod: dict[str, Any], *, zero_uninit_ffs: bool = False) -> int:
    """Propagate explicit bit-level `init` (`0`/`1`) across aliased netnames and strip `src` paths.

    When `zero_uninit_ffs=True` (strictly for 2-state simulation, NEVER for formal proofs),
    also assigns `0` to every FF Q bit lacking an explicit initializer so `write_verilog -siminit`
    produces 100% deterministic X-free power-on state in Icarus Verilog.
    """
    mod.get("attributes", {}).pop("src", None)
    initial: dict[int, str] = {}
    for wire in mod.get("netnames", {}).values():
        attrs = wire.get("attributes")
        if attrs:
            attrs.pop("src", None)
            iv = attrs.get("init", "")
            if iv:
                for bit, ch in zip(wire["bits"], reversed(iv)):
                    if isinstance(bit, int) and ch in "01":
                        if bit in initial and initial[bit] != ch:
                            raise ValueError(f"conflicting initial values on bit {bit}")
                        initial[bit] = ch
    for cell in mod.get("cells", {}).values():
        attrs = cell.get("attributes")
        if attrs:
            attrs.pop("src", None)
        if zero_uninit_ffs and "dff" in str(cell.get("type", "")).lower():
            for bit in cell.get("connections", {}).get("Q", []):
                if isinstance(bit, int):
                    initial.setdefault(bit, "0")
    if initial:
        for wire in mod.get("netnames", {}).values():
            bits = wire["bits"]
            if any(isinstance(b, int) and b in initial for b in bits):
                wire.setdefault("attributes", {})["init"] = "".join(
                    initial.get(b, "x") for b in reversed(bits)
                )
    return len(initial)


def _elaborate_verilog_with_init(
    verilog_path: Path,
    *,
    top: str,
    new_top: str,
    out_verilog: Path,
    work_dir: Path,
    cells_path: Path | None = None,
    formal: bool = True,
    zero_uninit_ffs: bool = False,
    timeout: float = 45.0,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Elaborate a Verilog module preserving explicit FF initializers (and stripping `src`)."""
    yosys = resolve_tool("yosys")
    fflag = "-formal " if formal else ""
    reads = (f"read_verilog {fflag}-sv {cells_path}; " if cells_path else "") + f"read_verilog {fflag}-sv {verilog_path};"
    jpath = work_dir / f"{new_top}.json"
    if formal:
        prep_cmd = (
            f"{reads} hierarchy -check -top {top}; proc; flatten -noscopeinfo; memory_map; "
            f"opt_clean; opt_dff -keepdc; rename {top} {new_top}; write_json {jpath}"
        )
    else:
        prep_cmd = (
            f"{reads} hierarchy -top {top}; proc; flatten -noscopeinfo; memory_map; opt_clean; "
            f"setundef -zero -undriven -init -params; rename {top} {new_top}; write_json {jpath}"
        )
    r1 = run_safe([yosys, "-q", "-p", prep_cmd], cwd=work_dir, timeout=timeout, mem_limit_mb=4096.0)
    if r1.returncode != 0 or not jpath.is_file():
        return False, [], r1.output[-600:]

    data = json.loads(jpath.read_text(encoding="utf-8"))
    mod = data["modules"][new_top]
    n_init = preserve_init_aliases(mod, zero_uninit_ffs=zero_uninit_ffs)
    ports = [
        {"name": pn, "direction": pi["direction"], "width": len(pi["bits"])}
        for pn, pi in sorted(mod["ports"].items())
    ]
    jpath.write_text(json.dumps(data), encoding="utf-8")
    if formal:
        wv_opts = "" if n_init > 0 else "-noattr "
    else:
        wv_opts = "-noattr -siminit "
    r2 = run_safe(
        [yosys, "-q", "-p", f"read_json {jpath}; write_verilog {wv_opts}{out_verilog}"],
        cwd=work_dir,
        timeout=min(35.0, timeout),
        mem_limit_mb=4096.0,
    )
    jpath.unlink(missing_ok=True)
    if r2.returncode != 0 or not out_verilog.is_file():
        return False, ports, r2.output[-600:]
    return True, ports, ""


def prepare_gold_cache(
    netlist_path: str | Path,
    *,
    top: str,
    cache_dir: str | Path,
    cells_path: str | Path | None = None,
    timeout: float = 45.0,
) -> GoldArtifacts:
    """Elaborate immutable gold netlist once into content-addressed formal & sim files."""
    nl = Path(netlist_path).resolve()
    nl_sha = sha256_file(nl)
    cdir = Path(cache_dir).resolve() / f"{top}_{nl_sha[:16]}"
    meta_p = cdir / "meta.json"
    gf_p = cdir / "gold_formal.v"
    gs_p = cdir / "gold_sim.v"

    if meta_p.is_file() and gf_p.is_file() and gs_p.is_file():
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        if (
            meta.get("netlist_sha256") == nl_sha
            and meta.get("top") == top
            and meta.get("init_preserved_v2")
        ):
            return GoldArtifacts(
                netlist_path=str(nl),
                netlist_sha256=nl_sha,
                top=top,
                gold_formal_path=str(gf_p),
                gold_sim_path=str(gs_p),
                ports=meta["ports"],
                cells_path=str(Path(cells_path).resolve()) if cells_path else meta.get("cells_path"),
            )

    cdir.mkdir(parents=True, exist_ok=True)
    cells_p = Path(cells_path).resolve() if cells_path else None
    ok_f, ports, err_f = _elaborate_verilog_with_init(
        nl,
        top=top,
        new_top="__dp_gold",
        out_verilog=gf_p,
        work_dir=cdir,
        cells_path=cells_p,
        formal=True,
        zero_uninit_ffs=False,
        timeout=timeout,
    )
    if not ok_f:
        raise RuntimeError(f"Failed to elaborate cached formal gold `{top}`: {err_f}")
    ok_s, _, err_s = _elaborate_verilog_with_init(
        nl,
        top=top,
        new_top="__loca_gold",
        out_verilog=gs_p,
        work_dir=cdir,
        cells_path=cells_p,
        formal=False,
        zero_uninit_ffs=True,
        timeout=timeout,
    )
    if not ok_s:
        raise RuntimeError(f"Failed to elaborate cached sim gold `{top}`: {err_s}")

    meta_p.write_text(
        json.dumps(
            {
                "netlist_sha256": nl_sha,
                "top": top,
                "ports": ports,
                "cells_path": str(cells_p) if cells_p else None,
                "sim_zero_init": True,
                "init_preserved_v2": True,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return GoldArtifacts(
        netlist_path=str(nl),
        netlist_sha256=nl_sha,
        top=top,
        gold_formal_path=str(gf_p),
        gold_sim_path=str(gs_p),
        ports=ports,
        cells_path=str(cells_p) if cells_p else None,
    )


def _run_cosim_cached(
    gold: GoldArtifacts,
    cand_p: Path,
    *,
    cand_top: str | None = None,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str] | None = None,
    cycles: int = 2400,
    seed: int = 20261211,
    timeout: float = 45.0,
) -> tuple[bool, str]:
    """Fast Icarus Verilog co-simulation reusing cached `gold_sim.v`."""
    iverilog = resolve_tool("iverilog")
    vvp = resolve_tool("vvp")
    yosys = resolve_tool("yosys")
    ctop = cand_top or gold.top
    masks = output_masks or {}
    with tempfile.TemporaryDirectory(prefix="netx-cosim-") as td:
        tdir = Path(td)
        c_file = tdir / "cand_sim.v"
        # Flatten candidate with deterministic 2-state 0-init for unreset FFs (with `-siminit`)
        ok_c, _, err_c = _elaborate_verilog_with_init(
            cand_p,
            top=ctop,
            new_top="__loca_cand",
            out_verilog=c_file,
            work_dir=tdir,
            formal=False,
            zero_uninit_ffs=True,
            timeout=min(25.0, timeout),
        )
        if not ok_c or not c_file.is_file():
            try:
                c_file.write_text(
                    _rename_verilog_top_module(cand_p.read_text(encoding="utf-8"), ctop, "__loca_cand"),
                    encoding="utf-8",
                )
            except ValueError:
                return False, f"yosys cand sim-prep failed: {err_c}"

        ins = [p for p in gold.ports if p["direction"] == "input"]
        outs = [p for p in gold.ports if p["direction"] == "output"]
        dins = [p for p in ins if p["name"] not in (clock_port, reset_port)]

        tb = ["`timescale 1ns/1ps", "module tb_netx_cosim;"]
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
        tb.append(f"  __loca_gold u_gold({', '.join(gc)});")
        tb.append(f"  __loca_cand u_cand({', '.join(cc)});")
        tb.append(f"  integer cyc, seed = {int(seed)}, mm = 0;")
        tb.append("  initial begin")
        if reset_port:
            act = 1 if reset_active == 1 else 0
            tb.append(f"    {reset_port} = 1'b{act}; {clock_port} = 0; #5; {clock_port} = 1; #5; {clock_port} = 0; #1; {reset_port} = 1'b{1 - act};")
        else:
            tb.append(f"    {clock_port} = 0; #5; {clock_port} = 1; #5; {clock_port} = 0; #1;")
        tb.append(f"    for (cyc = 1; cyc <= {int(cycles)}; cyc = cyc + 1) begin")
        if reset_port:
            act = 1 if reset_active == 1 else 0
            # Keep initial window reset-free for deep dividers/UARTs, then periodic re-resets
            tb.append(f"      if (cyc >= 1800 && cyc % 500 == 300) {reset_port} = 1'b{act}; else {reset_port} = 1'b{1 - act};")
        for p in dins:
            w = p["width"]
            if w <= 32:
                tb.append(f"      {p['name']} = $random(seed);")
            else:
                tb.append(f"      {p['name']} = {{{', '.join('$random(seed)' for _ in range((w + 31) // 32))}}};")
        tb.append(f"      #1; {clock_port} = 1; #4;")
        for p in outs:
            pn = p["name"]
            guard = masks.get(pn)
            cond = f"(g_{guard} === 1'b1) && (g_{pn} !== c_{pn})" if guard else f"(g_{pn} !== c_{pn})"
            tb.append(
                f'      if ({cond}) begin '
                f'if (mm < 5) $display("MISMATCH cyc=%0d port={pn} gold=%h cand=%h", cyc, g_{pn}, c_{pn}); '
                f'mm = mm + 1; end'
            )
        tb.append(f'      {clock_port} = 0; #4; if (mm >= 5) begin $display("COSIM_FAIL"); $finish; end')
        tb.append("    end")
        tb.append('    if (mm == 0) $display("COSIM_PASS"); else $display("COSIM_FAIL"); $finish;')
        tb.append("  end")
        tb.append("endmodule")

        tb_p = tdir / "tb.v"
        tb_p.write_text("\n".join(tb) + "\n", encoding="utf-8")
        sim_bin = tdir / "sim.vvp"
        rc = run_safe(
            [iverilog, "-g2012", "-o", str(sim_bin), gold.gold_sim_path, str(c_file), str(tb_p)],
            cwd=tdir, timeout=min(25.0, timeout), mem_limit_mb=2048.0,
        )
        if rc.returncode != 0:
            return False, f"iverilog compile error: {rc.output[-600:]}"
        rr = run_safe([vvp, str(sim_bin)], cwd=tdir, timeout=max(10.0, timeout - rc.elapsed_s), mem_limit_mb=2048.0)
        if "COSIM_PASS" in rr.output and "COSIM_FAIL" not in rr.output:
            return True, f"passed {cycles} cycles"
        ml = [ln for ln in rr.output.splitlines() if "MISMATCH" in ln or "COSIM_FAIL" in ln]
        return False, "\n".join(ml[:6]) or rr.output[-500:]


def _build_miter_sv_text(
    miter_lines: list[str],
    *,
    clock_port: str,
) -> str:
    """Attach a formal safety assertion `assert(!trigger)` matching the AIGER bad-state output."""
    body = miter_lines[:-1]  # strip final `endmodule`
    return (
        "\n".join(
            body
            + [
                "  always @* assert(!trigger);",
                "endmodule",
            ]
        )
        + "\n"
    )


def _race_seq_portfolio(
    *,
    miter_aig: Path | None,
    sby_files: list[Path] | None,
    cwd: Path,
    timeout: float,
    mem_limit_mb: float = 6144.0,
    wave2: bool = True,
) -> tuple[str, str]:
    """Two-wave multi-engine sound sequential equivalence portfolio (<= 3 parallel workers).

    Wave 1 (parallel, instant sibling cancel):
      - `rIC3 ic3-inn` (bit-level IC3-INN over AIGER)
      - `abc dprove` (structural/retimed bit-level SEC over AIGER)
      - `smtbmc bitwuzla` (word-level k-induction/BMC over RTL SBY preserving `$add`/`$mul`/`memory`)
    Wave 2 (only if Wave 1 undecided and time remains):
      - `abc pdr` (bit-level PDR over AIGER)
      - `pono ic3sa` (word-level IC3SA over BTOR2)
    """
    t0 = time.monotonic()
    yosys = resolve_tool("yosys")

    def _run_wave(lanes: list[tuple[str, list[str], str]], wave_timeout: float) -> tuple[str, str]:
        if not lanes or wave_timeout < 2.0:
            return "unknown", "portfolio undecided"
        cancel = threading.Event()

        def _exec(name: str, cmd: list[str], kind: str) -> tuple[str, str]:
            r = run_safe(cmd, cwd=cwd, timeout=wave_timeout, mem_limit_mb=mem_limit_mb, cancel=cancel)
            out = r.output
            if kind == "ric3":
                if r.returncode == 20 or re.search(r"(?m)^UNSAT\b", out):
                    cancel.set()
                    return "equiv", name
                if r.returncode == 10 or re.search(r"(?m)^SAT\b", out):
                    cancel.set()
                    return "different", name
            elif kind == "abc":
                if any(k in out for k in ("Networks are equivalent", "Property proved", "UNSATISFIABLE")):
                    cancel.set()
                    return "equiv", name
                if any(k in out for k in ("Networks are not equivalent", "was asserted in frame", "SATISFIABLE")):
                    cancel.set()
                    return "different", name
            elif kind == "sby":
                if "DONE (PASS" in out:
                    cancel.set()
                    return "equiv", name
                if "DONE (FAIL" in out:
                    cancel.set()
                    return "different", name
            elif kind == "pono":
                lines = [ln.strip().lower() for ln in out.splitlines() if ln.strip()]
                head = lines[0] if lines else ""
                if r.returncode == 1 and head == "unsat":
                    cancel.set()
                    return "equiv", name
                if r.returncode == 0 and head == "sat":
                    cancel.set()
                    return "different", name
            return "unknown", (f"{name} timeout" if r.timed_out else f"{name} undecided")

        with concurrent.futures.ThreadPoolExecutor(max_workers=len(lanes)) as pool:
            futs = [pool.submit(_exec, name, cmd, kind) for name, cmd, kind in lanes]
            best = ("unknown", "portfolio undecided")
            for f in concurrent.futures.as_completed(futs):
                st, eng = f.result()
                if st in ("equiv", "different"):
                    best = (st, eng)
                    cancel.set()
                    break
            return best

    # Prepare Wave 1 lanes (capped at 3)
    w1_timeout = timeout if not wave2 else max(8.0, timeout * 0.65)
    w1_lanes: list[tuple[str, list[str], str]] = []
    if miter_aig and miter_aig.is_file() and miter_aig.stat().st_size > 0:
        try:
            ric3 = resolve_tool("rIC3")
            w1_lanes.append(("rIC3 ic3-inn-ctp", [ric3, "-e", "ic3", "--ic3-inn", "--ic3-ctp", str(miter_aig)], "ric3"))
        except FileNotFoundError:
            pass
        try:
            abc = resolve_tool("yosys-abc")
            w1_lanes.append(("abc dprove", [abc, "-c", f"read_aiger {miter_aig}; dprove"], "abc"))
        except FileNotFoundError:
            pass

    if sby_files:
        try:
            sby = resolve_tool("sby")
            sby_dir = cwd / f"sby_bw_{int(time.monotonic() * 1000) % 100000}"
            sby_dir.mkdir(parents=True, exist_ok=True)
            sby_f = sby_dir / "proof.sby"
            sby_t = max(5, int(w1_timeout))
            reads = " ".join(str(p) for p in sby_files)
            sby_f.write_text(
                f"[options]\nmode prove\ndepth 32\ntimeout {sby_t}\n"
                "[engines]\nsmtbmc bitwuzla\n"
                f"[script]\nread_verilog -formal -sv {reads}\n"
                "prep -top __dp_miter -flatten\nmemory_map\nasync2sync\ndffunmap\n"
                "setundef -anyseq\n",
                encoding="utf-8",
            )
            w1_lanes.append(("smtbmc bitwuzla", [sby, "-f", str(sby_f)], "sby"))
        except FileNotFoundError:
            pass

    st, eng = _run_wave(w1_lanes, w1_timeout)
    if st in ("equiv", "different") or not wave2:
        return st, eng

    rem = timeout - (time.monotonic() - t0)
    if rem < 8.0:
        return st, eng

    # Prepare Wave 2 lanes (up to 3: rIC3 diverse seed + abc pdr + word-level pono ic3sa)
    w2_lanes: list[tuple[str, list[str], str]] = []
    if miter_aig and miter_aig.is_file() and miter_aig.stat().st_size > 0:
        try:
            ric3 = resolve_tool("rIC3")
            w2_lanes.append(("rIC3 ic3-ctp-r9", [ric3, "-e", "ic3", "--ic3-ctp", "--rseed", "9", str(miter_aig)], "ric3"))
        except FileNotFoundError:
            pass
        try:
            abc = resolve_tool("yosys-abc")
            w2_lanes.append(("abc pdr", [abc, "-c", f"read_aiger {miter_aig}; pdr"], "abc"))
        except FileNotFoundError:
            pass
    if sby_files and rem >= 12.0:
        try:
            pono = resolve_tool("pono")
            btor_p = cwd / f"miter_{int(time.monotonic() * 1000) % 100000}.btor2"
            reads = " ".join(str(p) for p in sby_files)
            rb = run_safe(
                [
                    yosys, "-q", "-p",
                    f"read_verilog -formal -sv {reads}; prep -top __dp_miter -flatten; "
                    "memory_map; async2sync; dffunmap; setundef -anyseq; chformal -lower; "
                    f"write_btor -s {btor_p}",
                ],
                cwd=cwd,
                timeout=min(20.0, rem * 0.35),
                mem_limit_mb=4096.0,
            )
            if rb.returncode == 0 and btor_p.is_file() and btor_p.stat().st_size > 0:
                w2_lanes.append(("pono ic3sa", [pono, "-e", "ic3sa", "--static-coi", str(btor_p)], "pono"))
        except FileNotFoundError:
            pass

    rem2 = max(4.0, timeout - (time.monotonic() - t0))
    return _run_wave(w2_lanes, rem2)


def prove_seq_direct(
    *,
    gold: GoldArtifacts,
    cand_verilog: str | Path,
    cand_top: str | None = None,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str] | None = None,
    state_map: dict[str, Any] | None = None,
    certified_gold_ni_ffs: list[str] | None = None,
    try_bijection: bool = True,
    prefer_bijection: bool = False,
    timeout: float = 180.0,
    cosim_cycles: int = 2400,
    run_crosscheck: bool = False,
    crosscheck_timeout: float = 45.0,
    rule: str = "SEQ_DIRECT_IND",
    parent_cert_id: str | None = None,
    cert_gold_sha256: str | None = None,
) -> SeqProofResult:
    """LCF Rules `SEQ_DIRECT_IND` / `SEQ_BIJECTION_IND` / `SEQ_NONINTERF_STEP`:
    unbounded 1-reset-cycle formal SEC with explicit initializer preservation,
    auto-bijection + Chockler mutual-inductive pruning, and multi-engine portfolio.
    """
    check_host_health()
    t0 = time.monotonic()
    cand_p = Path(cand_verilog).resolve()
    if not cand_p.is_file():
        return SeqProofResult("error", "precheck", 0.0, detail="candidate file missing")
    cand_sha = sha256_file(cand_p)
    top = gold.top
    ctop = cand_top or top
    masks = output_masks or {}
    yosys = resolve_tool("yosys")

    with tempfile.TemporaryDirectory(prefix="netx-lcf-seq-") as td:
        tdir = Path(td)
        # 1. Elaborate candidate preserving explicit initializers (`opt_dff -keepdc`) and check ports
        gate_v = tdir / "gate.v"
        ok_el, cand_ports, err_el = _elaborate_verilog_with_init(
            cand_p,
            top=ctop,
            new_top="__dp_gate",
            out_verilog=gate_v,
            work_dir=tdir,
            formal=True,
            zero_uninit_ffs=False,
            timeout=min(35.0, timeout),
        )
        if not ok_el or not gate_v.is_file():
            return SeqProofResult("error", "elaborate", round(time.monotonic() - t0, 3), detail=err_el)
        if cand_ports != gold.ports:
            return SeqProofResult(
                "error", "interface", round(time.monotonic() - t0, 3),
                detail=f"port mismatch: expected {gold.ports}, got {cand_ports}",
            )

        # 2. Fast 2-state co-simulation pre-filter reusing cached gold_sim.v
        cosim_ok: bool | None = None
        if cosim_cycles > 0:
            ok_sim, msg_sim = _run_cosim_cached(
                gold, cand_p,
                cand_top=ctop,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=reset_active,
                output_masks=masks,
                cycles=cosim_cycles,
                timeout=min(45.0, max(10.0, timeout * 0.25)),
            )
            cosim_ok = ok_sim
            if not ok_sim:
                return SeqProofResult(
                    status="different",
                    engine="iverilog_cosim",
                    elapsed_s=round(time.monotonic() - t0, 3),
                    cosim_passed=False,
                    cosim_cycles=cosim_cycles,
                    cex_summary=msg_sim[:800],
                    detail="refuted by co-simulation",
                )

        if reset_port is None or reset_active is None:
            return SeqProofResult(
                status="error",
                engine="precheck",
                elapsed_s=round(time.monotonic() - t0, 3),
                cosim_passed=cosim_ok,
                cosim_cycles=cosim_cycles,
                detail="1-reset-cycle SEC requires reset_port and reset_active",
            )

        # 3. Build sound 1-reset-cycle formal miter (preserving explicit FF initializers & output_masks)
        ins = [p for p in gold.ports if p["direction"] == "input"]
        outs = [p for p in gold.ports if p["direction"] == "output"]
        out_idx_by_name = {p["name"]: i for i, p in enumerate(outs)}
        miter = [f"module __dp_miter({', '.join(p['name'] for p in ins)}, output trigger);"]
        for p in ins:
            rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
            miter.append(f"  input {rng}{p['name']};")
        miter.append("  reg started = 1'b0;")
        miter.append(f"  wire rst_eff = !started ? 1'b{int(reset_active)} : {reset_port};")
        for side in ("gold", "gate"):
            for i, p in enumerate(outs):
                rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
                miter.append(f"  wire {rng}{side}_o{i};")
            conns = [
                f".{p['name']}({'rst_eff' if p['name'] == reset_port else p['name']})"
                for p in ins
            ] + [f".{p['name']}({side}_o{i})" for i, p in enumerate(outs)]
            miter.append(f"  __dp_{side} u_{side}({', '.join(conns)});")
        diff_terms = []
        for i, p in enumerate(outs):
            guard = masks.get(p["name"])
            if guard and guard in out_idx_by_name:
                gi = out_idx_by_name[guard]
                diff_terms.append(f"(gold_o{gi} && (gold_o{i} != gate_o{i}))")
            else:
                diff_terms.append(f"(gold_o{i} != gate_o{i})")
        diff = " || ".join(diff_terms) or "1'b0"
        miter += [
            f"  assign trigger = started && ({diff});",
            f"  always @(posedge {clock_port}) started <= 1'b1;",
            "endmodule",
        ]
        miter_v = tdir / "miter.v"
        miter_v.write_text("\n".join(miter) + "\n", encoding="utf-8")
        miter_sv = tdir / "miter.sv"
        miter_sv.write_text(_build_miter_sv_text(miter, clock_port=clock_port), encoding="utf-8")

        gold_fp = Path(gold.gold_formal_path)
        miter_aig = tdir / "miter.aig"
        aig_ok = False
        miter_sha: str | None = None

        def _ensure_miter_aig() -> None:
            nonlocal aig_ok, miter_sha
            if aig_ok or miter_aig.is_file():
                return
            ys_aig = (
                f"read_verilog -formal -sv {gold_fp} {gate_v} {miter_v}; "
                "prep -top __dp_miter -flatten; memory_map; async2sync; dffunmap; techmap; "
                f"setundef -anyseq; aigmap; opt_clean; write_aiger -zinit {miter_aig}"
            )
            r_aig = run_safe(
                [yosys, "-q", "-p", ys_aig],
                cwd=tdir,
                timeout=min(45.0, max(6.0, timeout - (time.monotonic() - t0))),
                mem_limit_mb=6144.0,
            )
            aig_ok = r_aig.returncode == 0 and miter_aig.is_file() and miter_aig.stat().st_size > 0
            miter_sha = sha256_file(miter_aig) if aig_ok else None

        rem = lambda: max(4.0, timeout - (time.monotonic() - t0))
        status = "unknown"
        engine = "none"
        detail = ""
        used_rule = rule
        sby_inputs = [gold_fp, gate_v, miter_sv]

        # 4a. Fast Wave-1 probe first (skip if explicit state_map or prefer_bijection ordering hint is set)
        if state_map is None and not (prefer_bijection and try_bijection) and rem() >= 6.0:
            _ensure_miter_aig()
            quick_t = min(rem(), 10.0) if (try_bijection and rem() >= 24.0) else rem()
            status, engine = _race_seq_portfolio(
                miter_aig=miter_aig if aig_ok else None,
                sby_files=sby_inputs,
                cwd=tdir,
                timeout=quick_t,
                wave2=not (try_bijection and rem() >= 24.0),
            )
            detail = engine

        # 4b. LCF Rule `SEQ_BIJECTION_IND` / `SEQ_KIND_BIJECTION` / `SEQ_NONINTERF_STEP`
        strengthened_miter_v: str | None = None
        cand_ni_ffs_out: list[str] | None = None
        if status not in ("equiv", "different") and try_bijection and rem() >= 12.0:
            from .bijection import try_bijection_inductive_proof

            bij_budget = (
                min(max(185.0, timeout * 0.85), rem() * 0.88)
                if (state_map or prefer_bijection)
                else min(120.0, rem() * 0.65)
            )
            bij = try_bijection_inductive_proof(
                gold_formal_v=gold_fp,
                gate_formal_v=gate_v,
                gold_top="__dp_gold",
                gate_top="__dp_gate",
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=int(reset_active),
                output_masks=masks or None,
                state_map=state_map,
                certified_gold_ni_ffs=certified_gold_ni_ffs,
                timeout=bij_budget,
            )
            if bij.status == "equiv":
                status = "equiv"
                engine = bij.engine
                used_rule = bij.rule if rule == "SEQ_DIRECT_IND" else rule
                detail = bij.detail
                cand_ni_ffs_out = bij.certified_cand_ni_ffs
            else:
                if bij.strengthened_miter_v:
                    strengthened_miter_v = bij.strengthened_miter_v
                if bij.detail:
                    detail = bij.detail

        # 4c. Full remaining-budget Wave 1 + Wave 2 (on invariant-strengthened miter if available, else original)
        if status not in ("equiv", "different") and rem() >= 8.0:
            if strengthened_miter_v:
                inv_v = tdir / "miter_inv.v"
                inv_sv = tdir / "miter_inv.sv"
                inv_aig = tdir / "miter_inv.aig"
                inv_v.write_text(strengthened_miter_v, encoding="utf-8")
                inv_sv.write_text(
                    _build_miter_sv_text(strengthened_miter_v.splitlines(), clock_port=clock_port),
                    encoding="utf-8",
                )
                r_ia = run_safe(
                    [
                        yosys, "-q", "-p",
                        f"read_verilog -formal -sv {inv_v}; prep -top __dp_miter -flatten; "
                        "async2sync; dffunmap; techmap; setundef -anyseq; aigmap; opt_clean; "
                        f"write_aiger -zinit {inv_aig}",
                    ],
                    cwd=tdir,
                    timeout=min(30.0, rem() * 0.4),
                    mem_limit_mb=6144.0,
                )
                ia_ok = r_ia.returncode == 0 and inv_aig.is_file() and inv_aig.stat().st_size > 0
                if not ia_ok:
                    _ensure_miter_aig()
                st_inv, eng_inv = _race_seq_portfolio(
                    miter_aig=inv_aig if ia_ok else (miter_aig if aig_ok else None),
                    sby_files=[inv_sv],
                    cwd=tdir,
                    timeout=rem(),
                    wave2=True,
                )
                if st_inv in ("equiv", "different"):
                    status = st_inv
                    engine = f"inv+{eng_inv}"
                    used_rule = "SEQ_NONINTERF_STEP" if (st_inv == "equiv" and rule == "SEQ_DIRECT_IND") else rule
                    detail = f"{detail}; residual={eng_inv}"
            else:
                _ensure_miter_aig()
                status, engine = _race_seq_portfolio(
                    miter_aig=miter_aig if aig_ok else None,
                    sby_files=sby_inputs,
                    cwd=tdir,
                    timeout=rem(),
                    wave2=True,
                )
                detail = f"{detail}; {engine}" if detail else engine

        # 5. Optional independent secondary SBY cross-check (only when requested and no explicit init/mask mismatch)
        xc_status: str | None = None
        xc_engine: str | None = None
        if status == "equiv" and run_crosscheck and not masks and used_rule == "SEQ_DIRECT_IND":
            sby_xc_t = max(8, int(min(crosscheck_timeout, 25.0)))
            xc_engine = "abc pdr" if "bitwuzla" in engine or "rIC3" in engine else "smtbmc bitwuzla"
            if xc_engine == "abc pdr" and aig_ok:
                st_xc, _ = _race_seq_portfolio(
                    miter_aig=miter_aig,
                    sby_files=None,
                    cwd=tdir,
                    timeout=float(sby_xc_t),
                    wave2=True,
                )
                xc_status = st_xc
            else:
                st_xc, _ = _race_seq_portfolio(
                    miter_aig=None,
                    sby_files=sby_inputs,
                    cwd=tdir,
                    timeout=float(sby_xc_t),
                    wave2=False,
                )
                xc_status = st_xc

        elapsed = round(time.monotonic() - t0, 3)
        cert: SeqCertificate | None = None
        if status == "equiv":
            cert = _mint_certificate(
                rule=used_rule,
                gold_sha256=cert_gold_sha256 or gold.netlist_sha256,
                cand_sha256=cand_sha,
                top=top,
                clock_port=clock_port,
                reset_port=reset_port,
                reset_active=int(reset_active),
                engine=engine,
                miter_aig_sha256=miter_sha,
                cosim_cycles=cosim_cycles if cosim_ok else 0,
                crosscheck_status=xc_status,
                crosscheck_engine=xc_engine,
                parent_cert_id=parent_cert_id,
                elapsed_s=elapsed,
                cand_top=ctop,
                output_masks=masks or None,
            )

        return SeqProofResult(
            status=status,
            engine=engine,
            elapsed_s=elapsed,
            cosim_passed=cosim_ok,
            cosim_cycles=cosim_cycles if cosim_cycles > 0 else 0,
            crosscheck_status=xc_status,
            crosscheck_engine=xc_engine,
            cex_summary=(f"Formal SEC ({engine}) refuted after reset" if status == "different" else None),
            detail=detail,
            certificate=cert,
            certified_cand_ni_ffs=cand_ni_ffs_out,
        )


def _compose_state_maps(
    prev_sm: dict[str, Any] | None,
    cur_sm: dict[str, Any] | None,
) -> dict[str, str] | None:
    """Compose `orig -> prev` and `orig -> cur` maps into a `prev -> cur` hint map."""
    if not isinstance(prev_sm, dict) or not isinstance(cur_sm, dict):
        return None
    p_entries = prev_sm.get("map", prev_sm)
    c_entries = cur_sm.get("map", cur_sm)
    if not isinstance(p_entries, dict) or not isinstance(c_entries, dict):
        return None
    comp: dict[str, str] = {}
    for gk, pv in p_entries.items():
        if gk not in c_entries or not isinstance(pv, str):
            continue
        cv = c_entries[gk]
        if not isinstance(cv, str):
            continue
        p_inv = pv.startswith(("~", "!"))
        p_name = pv[1:].strip() if p_inv else pv.strip()
        c_inv = cv.startswith(("~", "!"))
        c_name = cv[1:].strip() if c_inv else cv.strip()
        if p_name in ("0", "1", "1'b0", "1'b1"):
            continue
        comp[p_name] = ("~" if (p_inv ^ c_inv) else "") + c_name
    return comp or None


def prove_seq_with_chain(
    *,
    gold: GoldArtifacts,
    chain_verilogs: list[Path],
    chain_state_maps: list[dict[str, Any] | None] | None = None,
    cand_top: str | None = None,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str] | None = None,
    state_map: dict[str, Any] | None = None,
    cache_dir: str | Path,
    timeout: float = 180.0,
) -> SeqProofResult:
    """Sound LCF replay of a multi-step transitivity chain `gold ≡ step_1 ≡ ... ≡ step_k`.

    Every step is treated as untrusted and independently verified by the TCB kernel;
    returns a certified `SEQ_TRANS` proof of `gold ≡ step_k` iff every link succeeds.
    """
    t0 = time.monotonic()
    raw_pairs: list[tuple[Path, dict[str, Any] | None]] = []
    for i, p in enumerate(chain_verilogs):
        rp = Path(p).resolve()
        if rp.is_file():
            sm_i = chain_state_maps[i] if (chain_state_maps and i < len(chain_state_maps)) else None
            raw_pairs.append((rp, sm_i))
    if not raw_pairs:
        return SeqProofResult("error", "lcf_chain", 0.0, detail="empty LCF chain")
    steps = [p for p, _ in raw_pairs]
    smaps = [s for _, s in raw_pairs]
    ctop = cand_top or gold.top
    per_step = max(25.0, timeout / max(1, len(steps)))

    prev_cache_env = os.environ.get("NETX_STEP_CACHE_DIR")
    os.environ["NETX_STEP_CACHE_DIR"] = str(Path(cache_dir) / "step_models")
    cur_cert: SeqCertificate | None = None
    cur_ni_ffs: list[str] | None = None
    engines: list[str] = []
    try:
        for idx, sp in enumerate(steps):
            rem = max(10.0, timeout - (time.monotonic() - t0))
            step_t = min(rem, max(95.0, per_step * 1.8) if idx == 0 else max(45.0, per_step))
            if cur_cert is None:
                sm0 = smaps[0] if smaps[0] is not None else (state_map if len(steps) == 1 else None)
                pr = prove_seq_direct(
                    gold=gold,
                    cand_verilog=sp,
                    cand_top=ctop,
                    clock_port=clock_port,
                    reset_port=reset_port,
                    reset_active=reset_active,
                    output_masks=output_masks,
                    state_map=sm0,
                    prefer_bijection=True,
                    timeout=step_t,
                    cosim_cycles=0,
                    run_crosscheck=False,
                )
            else:
                comp_sm = _compose_state_maps(smaps[idx - 1], smaps[idx])
                pr = prove_seq_trans(
                    parent_cert=cur_cert,
                    base_verilog=steps[idx - 1],
                    cand_verilog=sp,
                    cache_dir=cache_dir,
                    cand_top=ctop,
                    state_map=comp_sm,
                    certified_gold_ni_ffs=cur_ni_ffs,
                    prefer_bijection=True,
                    timeout=step_t,
                    cosim_cycles=0,
                )
            if not pr.ok or pr.certificate is None:
                return SeqProofResult(
                    status=pr.status,
                    engine=f"lcf_chain_step{idx + 1}({pr.engine})",
                    elapsed_s=round(time.monotonic() - t0, 3),
                    detail=f"chain link {idx + 1}/{len(steps)} failed: {pr.detail}",
                )
            cur_cert = pr.certificate
            cur_ni_ffs = pr.certified_cand_ni_ffs
            engines.append(pr.engine)
    finally:
        if prev_cache_env is None:
            os.environ.pop("NETX_STEP_CACHE_DIR", None)
        else:
            os.environ["NETX_STEP_CACHE_DIR"] = prev_cache_env

    assert cur_cert is not None
    final_cert = _mint_certificate(
        rule="SEQ_TRANS",
        gold_sha256=gold.netlist_sha256,
        cand_sha256=cur_cert.cand_sha256,
        top=gold.top,
        clock_port=clock_port,
        reset_port=reset_port,
        reset_active=int(reset_active) if reset_active is not None else None,
        engine=f"lcf_chain({'->'.join(engines)})",
        miter_aig_sha256=cur_cert.miter_aig_sha256,
        cosim_cycles=0,
        parent_cert_id=cur_cert.cert_id,
        elapsed_s=round(time.monotonic() - t0, 3),
        cand_top=ctop,
        output_masks=output_masks,
    )
    return SeqProofResult(
        status="equiv",
        engine=final_cert.engine,
        elapsed_s=final_cert.elapsed_s,
        detail=f"LCF chain replayed ({len(steps)} links)",
        certificate=final_cert,
    )


def prove_seq_trans(
    *,
    parent_cert: SeqCertificate,
    base_verilog: str | Path,
    cand_verilog: str | Path,
    cache_dir: str | Path,
    cand_top: str | None = None,
    state_map: dict[str, Any] | None = None,
    certified_gold_ni_ffs: list[str] | None = None,
    prefer_bijection: bool = False,
    timeout: float = 90.0,
    cosim_cycles: int = 2400,
    rule: str = "SEQ_TRANS",
) -> SeqProofResult:
    """LCF Rule `SEQ_TRANS`: certify `orig ≡_seq cand` via `orig ≡_seq base` and `base ≡_seq cand`."""
    base_p = Path(base_verilog).resolve()
    if sha256_file(base_p) != parent_cert.cand_sha256:
        return SeqProofResult(
            status="error",
            engine="lcf_trans",
            elapsed_s=0.0,
            detail="LCF transitivity violation: base_verilog SHA-256 does not match parent certificate",
        )
    btop = parent_cert.cand_top or parent_cert.top
    ctop = cand_top or btop
    base_gold = prepare_gold_cache(base_p, top=btop, cache_dir=cache_dir)
    return prove_seq_direct(
        gold=base_gold,
        cand_verilog=cand_verilog,
        cand_top=ctop,
        clock_port=parent_cert.clock_port,
        reset_port=parent_cert.reset_port,
        reset_active=parent_cert.reset_active,
        output_masks=parent_cert.output_masks,
        state_map=state_map,
        certified_gold_ni_ffs=certified_gold_ni_ffs,
        prefer_bijection=prefer_bijection,
        timeout=timeout,
        cosim_cycles=cosim_cycles,
        run_crosscheck=False,
        rule=rule,
        parent_cert_id=parent_cert.cert_id,
        cert_gold_sha256=parent_cert.gold_sha256,
    )


def _try_refactor_seq_comb_section(verilog: str, *, top: str = "dut") -> str | None:
    """Extract contiguous 1-bit combinational `wire`/`assign` control forests in a sequential
    module, refactor them using `netx.verify.control_refactor.refactor_control_rtl()`, and
    splice the latch-free `always @*` blocks back in place.

    Strictly an UNTRUSTED candidate generator: callers MUST certify equivalence via TCB.
    """
    from netx.verify.control_refactor import refactor_control_rtl

    # Only run on single-module files to keep splicing clean and deterministic
    if len(re.findall(r"^\s*module\b", verilog, re.MULTILINE)) != 1:
        return None

    lines = verilog.splitlines()
    # Find runs of pure 1-bit `wire foo = expr;` or `assign foo = expr;` with shared control ops
    # Collect all declared/assigned LHS names in the module to avoid touching multi-bit or reg targets
    output_names = set(re.findall(r"\boutput\s+(?:wire\s+)?(?:reg\s+)?(?:\[[^\]]+\]\s+)?([A-Za-z_][A-Za-z0-9_$]*)", verilog))
    vec_names = set(re.findall(r"\b(?:input|output|wire|reg|logic)\s+(?:signed\s+)?\[[^\]]+\]\s*([^;]+)", verilog))
    multibit_syms: set[str] = set()
    for chunk in vec_names:
        multibit_syms.update(_IDENT_WORD_RE.findall(chunk))

    # Extract maximal contiguous blocks of single-line 1-bit `wire name = rhs;`
    best_candidate: str | None = None
    best_rank = rtl_quality_rank(verilog, top=top)

    _KW = {"if", "else", "begin", "end", "wire", "reg", "assign", "and", "or", "not"}

    def _is_pure_1bit_rhs(rhs: str, known_1bit: set[str]) -> bool:
        if any(tok in rhs for tok in ("{", "+", "-", "*", "<<", ">>", "==", "!=", "<", ">", "|")):
            # Allow logical `||`, forbid bitwise `|` / reduction `|`
            if any(tok in rhs for tok in ("{", "+", "-", "*", "<<", ">>", "==", "!=", "<", ">")):
                return False
            if re.search(r"(?<!\|)\|(?!\|)", rhs):
                return False
        if re.search(r"(?<!&)&(?!&)", rhs):
            return False
        for w in _IDENT_WORD_RE.findall(rhs):
            if w in known_1bit or w in _KW or w[0].isdigit():
                continue
            if w in multibit_syms and re.search(rf"\b{re.escape(w)}\b(?!\s*\[\d+\])", rhs):
                return False
        return True

    # Collect maximal contiguous runs of pure 1-bit `wire x = expr;` statements
    runs: list[tuple[int, int, list[tuple[str, str, str]]]] = []
    known_1bit: set[str] = set()
    i = 0
    while i < len(lines):
        m = _WIRE_DECL_ASSIGN_RE.match(lines[i])
        if m and m.group("lhs") not in multibit_syms:
            lhs0 = m.group("lhs")
            rhs0 = m.group("rhs").strip()
            known_1bit.add(lhs0)
            if _is_pure_1bit_rhs(rhs0, known_1bit):
                start = i
                items: list[tuple[str, str, str]] = [(m.group("indent"), lhs0, rhs0)]
                i += 1
                last_item_end = i
                while i < len(lines):
                    s = lines[i].strip()
                    if not s or s.startswith("//"):
                        i += 1
                        continue
                    m2 = _WIRE_DECL_ASSIGN_RE.match(lines[i])
                    if m2 and m2.group("lhs") not in multibit_syms:
                        l2 = m2.group("lhs")
                        r2 = m2.group("rhs").strip()
                        known_1bit.add(l2)
                        if _is_pure_1bit_rhs(r2, known_1bit):
                            items.append((m2.group("indent"), l2, r2))
                            i += 1
                            last_item_end = i
                            continue
                    break
                flat_ops = sum(rhs.count("&&") + rhs.count("||") + rhs.count("?") for _, _, rhs in items)
                if len(items) >= 3 and flat_ops >= 3:
                    runs.append((start, last_item_end, items))
                continue
        i += 1

    if not runs:
        return None

    # Try refactoring eligible runs; compose strictly improving rewrites
    cur_lines = list(lines)
    offset = 0
    changed = False
    for start, end, items in runs:
        lhs_list = [lhs for _, lhs, _ in items]
        lhs_set = set(lhs_list)
        seen_ext: set[str] = set()
        for _, _, rhs in items:
            for w in _IDENT_WORD_RE.findall(rhs):
                if w in lhs_set or w in _KW or w[0].isdigit():
                    continue
                seen_ext.add(w)

        # Map `multibit[k]` expressions to synthetic 1-bit ports so `control_refactor` sees clean 1-bit PIs
        bit_alias: dict[str, str] = {}
        alias_back: dict[str, str] = {}

        def _alias_bits(expr: str) -> str:
            def _sub(m_idx: re.Match[str]) -> str:
                key = f"{m_idx.group(1)}[{m_idx.group(2)}]"
                if key not in bit_alias:
                    an = f"_nxb_{len(bit_alias)}"
                    bit_alias[key] = an
                    alias_back[an] = key
                return bit_alias[key]
            return re.sub(r"\b([A-Za-z_][A-Za-z0-9_$]*)\[(\d+)\]", _sub, expr)

        aliased_items = [(ind, lhs, _alias_bits(rhs)) for ind, lhs, rhs in items]
        pi_names = sorted((seen_ext - multibit_syms) | set(bit_alias.values()))
        # Build synthetic pure combinational module for `v1.2.0` `refactor_control_rtl`
        synth = [
            f"module _nx_comb({', '.join(pi_names + lhs_list)});",
            *[f"  input {p};" for p in pi_names],
            *[f"  output {o};" for o in lhs_list],
            *[f"  assign {lhs} = {rhs};" for _, lhs, rhs in aliased_items],
            "endmodule\n",
        ]
        try:
            ref_mod = refactor_control_rtl("\n".join(synth), top="_nx_comb", hoist_input_negations=False)
        except Exception:
            continue

        # Extract generated `reg`/`wire`/`assign`/`always @*` body in one clean pass and un-alias
        indent = items[0][0]
        declared_regs: set[str] = set()
        clean_body: list[str] = []
        for rln in ref_mod.splitlines():
            s = rln.strip()
            if not s or s.startswith(("module ", "input ", "output ")) or s == "endmodule":
                continue
            rln_u = rln
            for lhs in lhs_list:
                rln_u = re.sub(rf"\b_nx_r_{re.escape(lhs)}\b", lhs, rln_u)
            for an, orig_ref in alias_back.items():
                rln_u = re.sub(rf"\b{re.escape(an)}\b", orig_ref, rln_u)
            su = rln_u.strip()
            if re.fullmatch(r"assign\s+([A-Za-z_][A-Za-z0-9_$]*)\s*=\s*\1\s*;", su):
                continue
            m_reg = re.match(r"^reg\s+([A-Za-z_][A-Za-z0-9_$]*)\s*;", su)
            if m_reg:
                declared_regs.add(m_reg.group(1))
            rel = rln_u[2:] if rln_u.startswith("  ") else rln_u
            clean_body.append(indent + rel)

        if not clean_body:
            continue
        decls = [f"{indent}wire {lhs};" for lhs in lhs_list if lhs not in declared_regs and lhs not in output_names]
        replacement = decls + clean_body
        trial_lines = cur_lines[: start + offset] + replacement + cur_lines[end + offset :]
        trial_text = "\n".join(trial_lines) + "\n"
        trial_rank = rtl_quality_rank(trial_text, top=top)
        # Accept ONLY when true elaborated AST cost strictly drops (or ties with >=4 fewer bool ops)
        if trial_rank[0] < best_rank[0] or (
            trial_rank[0] == best_rank[0] and trial_rank[1] + 4 <= best_rank[1]
        ):
            cur_lines = trial_lines
            offset += len(replacement) - (end - start)
            best_rank = trial_rank
            best_candidate = trial_text
            changed = True

    return best_candidate if changed else None


def certify_control_refactor(
    *,
    parent_cert: SeqCertificate,
    base_verilog: str | Path,
    out_verilog: str | Path,
    cache_dir: str | Path,
    timeout: float = 60.0,
) -> tuple[bool, SeqProofResult | None]:
    """0-token LCF-certified sequential-safe combinational control-flow post-pass.

    Generates a refactored candidate using `netx.verify.control_refactor`, checks strict
    operator reduction, and certifies equivalence via `SEQ_TRANS` before writing `out_verilog`.
    """
    base_p = Path(base_verilog).resolve()
    base_text = base_p.read_text(encoding="utf-8", errors="replace")
    ctop = parent_cert.cand_top or parent_cert.top
    cand_text = _try_refactor_seq_comb_section(base_text, top=ctop)
    if cand_text is None:
        return False, None

    with tempfile.TemporaryDirectory(prefix="netx-ref-cert-") as td:
        cand_p = Path(td) / "refactored.v"
        cand_p.write_text(cand_text, encoding="utf-8")
        pr = prove_seq_trans(
            parent_cert=parent_cert,
            base_verilog=base_p,
            cand_verilog=cand_p,
            cache_dir=cache_dir,
            cand_top=ctop,
            timeout=timeout,
            cosim_cycles=2400,
            rule="SEQ_REFACTOR",
        )
        if pr.ok:
            Path(out_verilog).write_text(cand_text, encoding="utf-8")
            return True, pr
    return False, pr
