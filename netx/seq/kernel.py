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
        if meta.get("netlist_sha256") == nl_sha and meta.get("top") == top and meta.get("sim_zero_init"):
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
    yosys = resolve_tool("yosys")
    cells_p = Path(cells_path).resolve() if cells_path else None
    f_reads = (f"read_verilog -formal -sv {cells_p}; " if cells_p else "") + f"read_verilog -formal -sv {nl};"
    s_reads = (f"read_verilog -sv {cells_p}; " if cells_p else "") + f"read_verilog -sv {nl};"

    ys = (
        f"{f_reads} hierarchy -check -top {top}; proc; flatten; opt_clean; "
        f"setattr -unset init w:*; rename {top} __dp_gold; "
        f"write_verilog -noattr {gf_p}; write_json {cdir / 'gold.json'}; "
        f"design -reset; "
        f"{s_reads} hierarchy -top {top}; proc; flatten; opt_clean; "
        f"setundef -zero -undriven -init -params; "
        f"rename {top} __loca_gold; write_verilog -noattr {gs_p}"
    )
    r = run_safe([yosys, "-q", "-p", ys], cwd=cdir, timeout=timeout, mem_limit_mb=4096.0)
    if r.returncode != 0 or not gf_p.is_file() or not gs_p.is_file():
        raise RuntimeError(f"Failed to elaborate cached gold `{top}`: {r.output[-600:]}")

    data = json.loads((cdir / "gold.json").read_text(encoding="utf-8"))
    mod = data["modules"]["__dp_gold"]
    ports = [
        {"name": pn, "direction": pi["direction"], "width": len(pi["bits"])}
        for pn, pi in sorted(mod["ports"].items())
    ]
    (cdir / "gold.json").unlink(missing_ok=True)
    meta_p.write_text(
        json.dumps(
            {
                "netlist_sha256": nl_sha,
                "top": top,
                "ports": ports,
                "cells_path": str(cells_p) if cells_p else None,
                "sim_zero_init": True,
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
        # Flatten candidate with deterministic 0-init for unreset FFs so 2-state co-sim matches formal init
        r2 = run_safe(
            [
                yosys, "-q", "-p",
                f"read_verilog -sv {cand_p}; hierarchy -check -top {ctop}; proc; flatten; memory -nomap; opt_clean; "
                f"setundef -zero -undriven -init -params; rename {ctop} __loca_cand; write_verilog -noattr {c_file}",
            ],
            cwd=tdir, timeout=min(25.0, timeout), mem_limit_mb=4096.0,
        )
        if r2.returncode != 0 or not c_file.is_file():
            try:
                c_file.write_text(
                    _rename_verilog_top_module(cand_p.read_text(encoding="utf-8"), ctop, "__loca_cand"),
                    encoding="utf-8",
                )
            except ValueError:
                return False, f"yosys cand sim-prep failed: {r2.output[-500:]}"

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


def _race_abc_portfolio(
    miter_aig: Path,
    *,
    cwd: Path,
    timeout: float,
    mem_limit_mb: float = 6144.0,
) -> tuple[str, str]:
    """Race `abc dprove`, `abc pdr`, and `rIC3 --ic3-inn` in parallel on the same sound AIGER miter.

    First definitive verdict (`equiv` or `different`) immediately cancels sibling
    process groups so no solver ever lingers or leaks memory on 0-swap hosts.
    """
    abc = resolve_tool("yosys-abc")
    cancel = threading.Event()
    lanes: list[tuple[str, list[str], str]] = [
        ("abc dprove", [abc, "-c", f"read_aiger {miter_aig}; dprove"], "abc"),
        ("abc pdr", [abc, "-c", f"read_aiger {miter_aig}; pdr"], "abc"),
    ]
    try:
        ric3 = resolve_tool("rIC3")
        lanes.append(("rIC3 ic3-inn", [ric3, "-e", "ic3", "--ic3-inn", str(miter_aig)], "ric3"))
    except FileNotFoundError:
        pass

    def _run_lane(name: str, cmd: list[str], kind: str) -> tuple[str, str]:
        r = run_safe(cmd, cwd=cwd, timeout=timeout, mem_limit_mb=mem_limit_mb, cancel=cancel)
        out = r.output
        if kind == "ric3":
            if r.returncode == 20 or re.search(r"(?m)^UNSAT\b", out):
                cancel.set()
                return "equiv", name
            if r.returncode == 10 or re.search(r"(?m)^SAT\b", out):
                cancel.set()
                return "different", name
        else:
            if any(k in out for k in ("Networks are equivalent", "Property proved", "UNSATISFIABLE")):
                cancel.set()
                return "equiv", name
            if any(k in out for k in ("Networks are not equivalent", "was asserted in frame", "SATISFIABLE")):
                cancel.set()
                return "different", name
        return "unknown", (f"{name} timeout" if r.timed_out else f"{name} undecided")

    with concurrent.futures.ThreadPoolExecutor(max_workers=len(lanes)) as pool:
        futs = [pool.submit(_run_lane, name, cmd, kind) for name, cmd, kind in lanes]
        best = ("unknown", "aig portfolio undecided")
        for f in concurrent.futures.as_completed(futs):
            st, eng = f.result()
            if st in ("equiv", "different"):
                best = (st, eng)
                cancel.set()
                break
        return best


def prove_seq_direct(
    *,
    gold: GoldArtifacts,
    cand_verilog: str | Path,
    cand_top: str | None = None,
    clock_port: str,
    reset_port: str | None,
    reset_active: int | None,
    output_masks: dict[str, str] | None = None,
    timeout: float = 180.0,
    cosim_cycles: int = 2400,
    run_crosscheck: bool = False,
    crosscheck_timeout: float = 45.0,
    rule: str = "SEQ_DIRECT_IND",
    parent_cert_id: str | None = None,
    cert_gold_sha256: str | None = None,
) -> SeqProofResult:
    """LCF Rule `SEQ_DIRECT_IND`: unbounded 1-reset-cycle formal SEC with AIGER witness."""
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
        # 1. Elaborate candidate with init-stripping and verify exact port signature
        gate_v = tdir / "gate.v"
        r_el = run_safe(
            [
                yosys, "-q", "-p",
                f"read_verilog -formal -sv {cand_p}; hierarchy -check -top {ctop}; proc; flatten; opt_clean; "
                f"setattr -unset init w:*; rename {ctop} __dp_gate; "
                f"write_verilog -noattr {gate_v}; write_json {tdir / 'gate.json'}",
            ],
            cwd=tdir, timeout=min(35.0, timeout), mem_limit_mb=4096.0,
        )
        if r_el.returncode != 0 or not gate_v.is_file():
            return SeqProofResult("error", "elaborate", round(time.monotonic() - t0, 3), detail=r_el.output[-600:])

        gmod = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))["modules"]["__dp_gate"]
        cand_ports = [
            {"name": pn, "direction": pi["direction"], "width": len(pi["bits"])}
            for pn, pi in sorted(gmod["ports"].items())
        ]
        if cand_ports != gold.ports:
            return SeqProofResult(
                "error", "interface", round(time.monotonic() - t0, 3),
                detail=f"port mismatch: expected {gold.ports}, got {cand_ports}",
            )

        # 2. Fast co-simulation pre-filter reusing cached gold_sim.v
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

        # 3. Build sound 1-reset-cycle formal miter (memory_map BEFORE aigmap, honoring output_masks!)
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

        miter_aig = tdir / "miter.aig"
        ys_aig = (
            f"read_verilog -formal -sv {gold.gold_formal_path} {gate_v} {miter_v}; "
            "prep -top __dp_miter -flatten; memory_map; async2sync; dffunmap; techmap; "
            f"setundef -anyseq; aigmap; opt_clean; write_aiger -zinit {miter_aig}"
        )
        r_aig = run_safe([yosys, "-q", "-p", ys_aig], cwd=tdir, timeout=min(45.0, timeout), mem_limit_mb=6144.0)

        rem = lambda: max(5.0, timeout - (time.monotonic() - t0))
        status = "unknown"
        engine = "none"
        detail = ""
        miter_sha: str | None = None

        if r_aig.returncode == 0 and miter_aig.is_file() and miter_aig.stat().st_size > 0:
            miter_sha = sha256_file(miter_aig)
            status, engine = _race_abc_portfolio(
                miter_aig, cwd=tdir, timeout=min(rem(), max(20.0, timeout * 0.65))
            )
            detail = engine

        # 4. Word-level SMT fallback (`smtbmc bitwuzla` / `abc pdr`) if undecided
        if status not in ("equiv", "different") and rem() > 12.0:
            if not masks:
                from netx.verify.sequential import check_rtl

                reset_hint = {"name": reset_port, "active": int(reset_active)}
                cells_p = Path(gold.cells_path) if gold.cells_path else None
                for fb_eng in ("smtbmc bitwuzla", "smtbmc yices", "abc pdr"):
                    if rem() <= 8.0:
                        break
                    fb = check_rtl(
                        Path(gold.netlist_path),
                        cand_p,
                        tdir / fb_eng.replace(" ", "_"),
                        original_top=top,
                        candidate_top=ctop,
                        cells=cells_p,
                        timeout=min(rem(), max(15.0, rem() * 0.5)),
                        reset_hint=reset_hint,
                        allow_undef=True,
                        engine=fb_eng,
                    )
                    if fb.get("status") in ("equiv", "different"):
                        status = fb["status"]
                        engine = fb_eng
                        detail = str(fb.get("reason", ""))
                        break
            else:
                # Masked word-level SBY `smtbmc bitwuzla` fallback directly on masked miter
                sby = resolve_tool("sby")
                sm_sv = tdir / "masked_miter.sv"
                sm_sv.write_text(
                    "\n".join(
                        miter[:-2]
                        + [
                            f"  always @(posedge {clock_port}) begin",
                            "    if (started) assert(!trigger);",
                            "    started <= 1'b1;",
                            "  end",
                            "endmodule",
                        ]
                    )
                    + "\n",
                    encoding="utf-8",
                )
                sby_t = max(10, int(min(rem() - 3.0, 90.0)))
                sby_f = tdir / "masked_bw.sby"
                sby_f.write_text(
                    f"[options]\nmode prove\ndepth 32\ntimeout {sby_t}\n"
                    "[engines]\nsmtbmc bitwuzla\n"
                    f"[script]\nread_verilog -formal -sv {gold.gold_formal_path} {gate_v} {sm_sv}\n"
                    "prep -top __dp_miter -flatten\nmemory_map\nasync2sync\ndffunmap\n",
                    encoding="utf-8",
                )
                rs = run_safe([sby, "-f", str(sby_f)], cwd=tdir, timeout=sby_t + 5.0, mem_limit_mb=6144.0)
                if "DONE (PASS" in rs.output:
                    status, engine, detail = "equiv", "smtbmc bitwuzla", "masked smtbmc bitwuzla"
                elif "DONE (FAIL" in rs.output:
                    status, engine, detail = "different", "smtbmc bitwuzla", "masked smtbmc bitwuzla counterexample"

        # 5. Optional independent secondary SBY cross-check (single bounded engine, zero wasted retries)
        xc_status: str | None = None
        xc_engine: str | None = None
        if status == "equiv" and run_crosscheck and not masks:
            from netx.verify.sequential import check_rtl

            reset_hint = {"name": reset_port, "active": int(reset_active)}
            cells_p = Path(gold.cells_path) if gold.cells_path else None
            xc_engine = "abc pdr" if engine in ("abc dprove", "rIC3 ic3-inn") else "smtbmc bitwuzla"
            xc = check_rtl(
                Path(gold.netlist_path),
                cand_p,
                tdir / f"xc_{xc_engine.replace(' ', '_')}",
                original_top=top,
                candidate_top=ctop,
                cells=cells_p,
                timeout=max(10.0, float(crosscheck_timeout)),
                reset_hint=reset_hint,
                allow_undef=True,
                engine=xc_engine,
            )
            xc_status = str(xc.get("status", "unknown"))

        elapsed = round(time.monotonic() - t0, 3)
        cert: SeqCertificate | None = None
        if status == "equiv":
            cert = _mint_certificate(
                rule=rule,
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
        )


def prove_seq_trans(
    *,
    parent_cert: SeqCertificate,
    base_verilog: str | Path,
    cand_verilog: str | Path,
    cache_dir: str | Path,
    cand_top: str | None = None,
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
