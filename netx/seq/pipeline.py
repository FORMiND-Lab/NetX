"""NetX-Seq adaptive sequential netlist-to-RTL recovery pipeline.

Architecture:
  - Phase 0 (0 LLM tokens, ~0.1-1.8s):
      Run `analyze_sequential_netlist()` to extract DANA/WordRev ordered register
      groups, shared control signals with auto-decoded word predicates, behavioral
      hints, vector-collapsed algebraic equations (`folded_cones.v`, typically -86%
      lines vs raw netlist), exact small-FSM transition tables, and bit-exact
      combinational cones (`cones/`).
  - Phase 1 (Warm Single-Session Guided Recovery):
      Launch ONE isolated Codex worker (`gpt-6.2-astra`, `high`, NO `--ephemeral`)
      inside an opaque `/tmp/netx_seq_<uuid>/task/` sandbox armed with:
        - `dossier.md` + `folded_cones.v` (inlined in prompt when compact so
          Turn 1 starts recovering immediately with zero exploration calls)
        - `netx_seq.py` hermetic CLI (`verify` with hotspot feedback & automatic
          `_tmp/best_verified.v` tracking, `cone`, `check-cone`, `table`, `sim-diff`)
        - `netlist.v` + sanitized `cones/` + `design_meta.json`
      Prompt guides a tight 2-to-4-turn loop: recover -> one-shot `verify` ->
      1-2 targeted hotspot polish passes -> stop cleanly.
  - Phase 2 (Adaptive Fail-Safe Escalation):
      If Phase 1 does not converge to a formally verified lifted RTL (or if the
      design exceeds `escalate_gate_threshold`), automatically escalate to LOCA's
      cone-parallel partitioned pipeline (`netx.loca.pipeline.run_loca_pipeline`).
  - Phase 3 (Independent Host Grading):
      Exact same verification bar as LOCA and Bare: dual whole-design formal SEC
      (against both Stage-A converted netlist and original netlist), 10,000-cycle
      Icarus Verilog co-simulation, independent SBY `abc pdr` cross-check, LOCA
      compression metrics, `pyslang` cost, exact rollout token & USD cost, and
      `codex://threads/<thread_id>` deep-link publishing.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import uuid

from netx.loca.codex_runner import publish_codex_sessions, run_codex_worker
from netx.loca.metrics import compare_candidate_rank, compute_compression, count_all_operators
from netx.loca.pipeline import run_loca_pipeline
from netx.loca.resources import check_host_health
from netx.loca.verify import _yosys_inspect_ports, run_iverilog_cosim, verify_seq_equiv

from .analyze import SequentialDossier, analyze_sequential_netlist
from .toolbox import render_toolbox_script

# Official GPT-6.2 Astra Standard Speed API pricing ($ per 1M tokens)
PRICE_INPUT_PER_M = 8.00
PRICE_CACHE_WRITE_PER_M = 10.00
PRICE_CACHED_INPUT_PER_M = 0.40
PRICE_OUTPUT_PER_M = 40.00


@dataclass
class NetxSeqResult:
    design_id: str
    mode: str
    strategy_used: str            # "single_session" | "loca_fallback"
    model: str
    reasoning: str
    run_dir: str
    best_rtl_path: str | None
    cand_exists: bool
    lifted: bool
    equiv_converted: bool
    equiv_original: bool
    final_cosim_passed: bool
    crosscheck_status: str | None
    verify_engine: str
    verify_detail: str
    compression: dict
    pyslang_cost: int | None
    analyze_elapsed_s: float
    agent_elapsed_s: float
    total_elapsed_s: float
    timed_out: bool
    oom_killed: bool
    turns: int
    codex_link: str | None
    thread_id: str | None
    dossier_stats: dict
    token_usage: dict

    def to_dict(self) -> dict:
        return asdict(self)


def parse_rollout_token_usage(root_dir: Path) -> dict[str, int | float]:
    """Sum exact ground-truth `total_token_usage` across all rollout-*.jsonl under `root_dir`."""
    tot_in = 0
    tot_cached = 0
    tot_cache_write = 0
    tot_out = 0
    tot_reas = 0
    n_rollouts = 0
    for rp in sorted(root_dir.rglob("rollout-*.jsonl")):
        last = None
        try:
            with rp.open("r", encoding="utf-8", errors="replace") as fh:
                for ln in fh:
                    if '"token_count"' not in ln:
                        continue
                    ev = json.loads(ln)
                    info = (ev.get("payload") or {}).get("info")
                    if isinstance(info, dict) and info.get("total_token_usage"):
                        last = info["total_token_usage"]
        except Exception:
            continue
        if isinstance(last, dict):
            n_rollouts += 1
            tot_in += int(last.get("input_tokens") or 0)
            tot_cached += int(last.get("cached_input_tokens") or 0)
            tot_cache_write += int(last.get("cache_write_input_tokens") or 0)
            tot_out += int(last.get("output_tokens") or 0)
            tot_reas += int(last.get("reasoning_output_tokens") or 0)
    plain_uncached = max(0, tot_in - tot_cached - tot_cache_write)
    usd = (
        plain_uncached * PRICE_INPUT_PER_M
        + tot_cache_write * PRICE_CACHE_WRITE_PER_M
        + tot_cached * PRICE_CACHED_INPUT_PER_M
        + tot_out * PRICE_OUTPUT_PER_M
    ) / 1_000_000.0
    return {
        "n_rollouts": n_rollouts,
        "input_tokens": tot_in,
        "cached_input_tokens": tot_cached,
        "cache_write_input_tokens": tot_cache_write,
        "plain_uncached_input_tokens": plain_uncached,
        "uncached_total_input_tokens": max(0, tot_in - tot_cached),
        "output_tokens": tot_out,
        "reasoning_output_tokens": tot_reas,
        "total_tokens": tot_in + tot_out,
        "cost_usd": round(usd, 4),
    }


def build_sanitized_cone_index(manifest: dict) -> list[dict]:
    """Build a host-path-free cone index JSON for the agent's opaque workspace."""
    groups_by_id = {g["group_id"]: g["name"] for g in manifest.get("groups", [])}
    out: list[dict] = []
    for c in manifest.get("cones", []):
        if c.get("kind") == "reg_group":
            tname = groups_by_id.get(c.get("group_id"), c["cone_id"])
        else:
            tname = c["cone_id"]
        out.append(
            {
                "cone_id": c["cone_id"],
                "kind": c["kind"],
                "target_name": tname,
                "out_width": c["out_width"],
                "in_ports": [
                    {"name": ip["name"], "width": ip["width"], "source": ip.get("source", ip["name"])}
                    for ip in c.get("input_ports", [])
                ],
                "n_gates": c["n_gates"],
            }
        )
    return out


def _build_netx_seq_prompt(
    *,
    manifest: dict,
    dossier_text: str,
    folded_text: str,
    folded_lines: int,
    max_inline_folded_lines: int = 280,
    max_inline_folded_bytes: int = 24_000,
    max_inline_dossier_bytes: int = 20_000,
) -> str:
    top = manifest["top"]
    clk = manifest["clock_port"]
    rst = manifest.get("reset_port")
    rst_act = manifest.get("reset_active")
    rst_desc = (
        f"reset `{rst}` (active-{'high' if rst_act == 1 else 'low'})"
        if rst
        else "no explicit reset port"
    )

    inline_dossier = len(dossier_text.encode("utf-8")) <= max_inline_dossier_bytes
    inline_folded = (
        folded_lines <= max_inline_folded_lines
        and len(folded_text.encode("utf-8")) <= max_inline_folded_bytes
    )

    parts = [
        f"You are recovering clean, compact, readable high-level behavioral Verilog RTL (`recovered.v`) "
        f"from a flattened, anonymized sequential gate-level netlist (`netlist.v`).",
        "",
        "## Design Interface & Pre-Analyzed Workspace",
        f"- Top module: `{top}` (single clock `{clk}`, {rst_desc}). Preserve EXACT module name and port names/directions/widths (`design_meta.json`).",
        "- Pre-computed 100% bit-exact structural analysis is already ready in your directory:",
        "  - `dossier.md`: register groups (ordered LSB->MSB with reset values & hints), shared controls with decoded predicates, direct POs.",
        "  - `folded_cones.v`: complete algebraically folded next-state & output equations (muxes, shared controls, vector slices, small-FSM tables).",
        "  - `cones/` + `netlist.v`: per-group combinational cones and raw netlist (only needed if you want to inspect/check an individual cone).",
        "",
        "## Built-In Fast CLI (`python3 netx_seq.py`)",
        "The exact `module dut` header, FF clock/reset sensitivity, dossier, and folded equations are provided below — start directly from them (no need to inspect `netx_seq.py`, `design_meta.json`, or `netlist.v` unless debugging).",
        "- `python3 netx_seq.py verify recovered.v` — runs in one shot: (1) `iverilog -g2012 -Wall`, (2) exact port match, (3) 2,400-cycle co-sim (1,800 reset-free cycles + 1 mid-run reset), (4) 1-reset-cycle unbounded formal equivalence (`abc dprove` -> `abc pdr` -> `sby`), and (5) candidate-local structural audit (`total_ops` = all lexical ops + `case` items, `bool_ops` = `&`/`|`/`^`/`~` chars, `nonblocking_assigns`, `case_items`, `ternary`, `lines`, `hotspots`), auto-saving the lowest-operator verified snapshot to `_tmp/best_verified.v`. Do not run concurrent `verify` calls.",
        "- `python3 netx_seq.py cone <rg_or_cone_id>` — view one register group's folded equations & cone port interface.",
        "- `python3 netx_seq.py check-cone <cone_id> <cand_cone.v>` — instant (~0.1s) formal CEC + SAT counterexample on one combinational cone.",
        "- `python3 netx_seq.py table <cone_id>` — instant exhaustive truth table / hex LUT for small cones (FSMs, S-boxes, decoders).",
        "- `python3 netx_seq.py sim-diff recovered.v` — cycle-by-cycle stimulus & gold-vs-cand trace up to the first co-sim mismatch.",
        "",
        "## Recovery & Polish Protocol (Reference-Free)",
        "1. **Work briskly and lift directly to clean behavioral RTL**:",
        "   - Write a clean first-draft `recovered.v` promptly and verify with `python3 netx_seq.py verify recovered.v` rather than spending minutes reasoning upfront.",
        "   - Reconstruct word-level registers, register files/arrays (`reg [N-1:0][W-1:0]` or `reg [W-1:0] mem [0:N-1]`), counters (`+ 1`, `- 1`), shift registers (`{sr[W-2:0], din}`), adders/subtractors (`+`, `-`), comparators (`==`, `!=`, `<`, `>=`), multiplexers, and FSMs (`localparam` + `case (state)`).",
        "   - Keep natural counter/divider/register structure aligned with the netlist where clean (so formal proofs finish in seconds), while re-encoding messy gate-level FSMs or reversed bit-orders cleanly when helpful.",
        "   - Do NOT transcribe bit-level gate equations verbatim when they express arithmetic, comparisons, shifts, arrays, or FSMs, and do NOT hide datapath logic in giant enumerative lookup tables.",
        "   - Ensure clean Verilog-2001/SystemVerilog that compiles cleanly in both Yosys and Icarus Verilog (`iverilog -g2012`).",
        "2. **Verify in one shot**: run `python3 netx_seq.py verify recovered.v`. If it fails, use the reported `cex` or `sim-diff` / `check-cone` to fix cleanly.",
        "3. **Dedicated Structural Simplification Pass (1 quick warm pass after first `equiv`)**:",
        "   - Once `verify` first returns `\"status\": \"equiv\"`, inspect ALL of `cand_stats` (`total_ops`, `bool_ops`, `nonblocking_assigns`, `case_items`, `lines`, `hotspots`) and do **1 concise refactoring pass** (skip only for tiny already-minimal designs with `total_ops <= 15`) targeting the largest operator contributors:",
        "     - Factor repeated identical hardware blocks into one small reusable submodule (e.g., identical TX/RX FIFOs or identical shift lanes).",
        "     - Compact boilerplate reset/clear assignments using packed vectors or concatenations (e.g., `{a, b, c} <= 0;` instead of repeating many single-register resets).",
        "     - Collapse redundant intermediate registers, verbose `case` tables, and chained Boolean conditions (`&&`, `||`, `&`, `|`, `^`, `~`) into concise word-level arithmetic, comparisons, shifts, `case` decoders, or shared helper predicates.",
        "   - Re-run `python3 netx_seq.py verify recovered.v` (do a second pass only if Pass 1 achieved a big reduction and clear simplification opportunities still remain). Ensure your cleanest verified RTL is at `recovered.v` (or copy `_tmp/best_verified.v` back if an edit regressed).",
    ]

    if inline_dossier:
        parts += ["", "## Structural Dossier (`dossier.md`)", "", dossier_text.strip()]
    else:
        parts += ["", "Read `dossier.md` and `folded_cones.v` (or use `python3 netx_seq.py cone <rg>`) to inspect the design."]

    if inline_folded:
        parts += [
            "",
            "## Complete Folded Equations (`folded_cones.v` — already inlined in full)",
            "```verilog",
            folded_text.strip(),
            "```",
        ]
    else:
        parts += [
            "",
            f"`folded_cones.v` ({folded_lines} lines) is on disk in your working directory. "
            "Inspect it in 1–2 chunks (e.g. `sed -n '1,220p' folded_cones.v`) or per group via `python3 netx_seq.py cone <rg>`.",
        ]

    return "\n".join(parts) + "\n"


def _grade_candidate_host(
    *,
    cand_path: Path,
    orig_netlist_path: Path,
    converted_netlist_path: Path,
    manifest: dict,
    final_proof_timeout_s: float,
) -> dict:
    """Run exact host-side grading (dual formal SEC + 10k co-sim + SBY cross-check + metrics)."""
    top = manifest["top"]
    clk = manifest["clock_port"]
    rst = manifest.get("reset_port")
    rst_act = manifest.get("reset_active")

    orig_text = orig_netlist_path.read_text(encoding="utf-8")
    cand_text = cand_path.read_text(encoding="utf-8", errors="replace")
    comp = compute_compression(orig_text, cand_text)
    pyslang_cost = count_all_operators(cand_text, try_pyslang=True, top=top).pyslang_cost

    proof_conv = verify_seq_equiv(
        gold_verilog=converted_netlist_path,
        cand_verilog=cand_path,
        gold_top=top,
        cand_top=top,
        clock_port=clk,
        reset_port=rst,
        reset_active=rst_act,
        timeout=final_proof_timeout_s,
        run_cosim=True,
        cosim_cycles=2000,
        run_crosscheck=True,
        crosscheck_timeout=min(180.0, final_proof_timeout_s),
    )
    equiv_conv = proof_conv.ok
    equiv_orig = False
    cosim_ok = False

    if equiv_conv:
        proof_orig = verify_seq_equiv(
            gold_verilog=orig_netlist_path,
            cand_verilog=cand_path,
            gold_top=top,
            cand_top=top,
            clock_port=clk,
            reset_port=rst,
            reset_active=rst_act,
            timeout=final_proof_timeout_s,
            run_cosim=False,
            run_crosscheck=False,
        )
        equiv_orig = proof_orig.ok

        ports_meta, _ = _yosys_inspect_ports(orig_netlist_path, top, None, timeout=30.0)
        cosim_ok, _ = run_iverilog_cosim(
            gold_verilog=orig_netlist_path,
            cand_verilog=cand_path,
            gold_top=top,
            cand_top=top,
            clock_port=clk,
            reset_port=rst,
            reset_active=rst_act,
            ports=ports_meta,
            cycles=10000,
            seed=987654321,
            timeout=90.0,
        )

    lifted = bool(equiv_conv and equiv_orig and cosim_ok and comp.meets_lift_threshold)
    return {
        "lifted": lifted,
        "equiv_converted": equiv_conv,
        "equiv_original": equiv_orig,
        "final_cosim_passed": cosim_ok,
        "crosscheck_status": proof_conv.crosscheck_status,
        "verify_engine": proof_conv.engine,
        "verify_detail": proof_conv.detail,
        "compression": comp.to_dict(),
        "pyslang_cost": pyslang_cost,
    }


def run_netx_seq_pipeline(
    netlist_path: str | Path,
    *,
    out_dir: str | Path,
    design_id: str = "design",
    top: str = "dut",
    cells_path: str | Path | None = None,
    clock_port: str | None = None,
    reset_port: str | None = None,
    reset_active: int | None = None,
    model: str = "gpt-6.2-astra",
    reasoning: str = "high",
    timeout_s: float = 2400.0,
    check_timeout_s: int = 120,
    final_proof_timeout_s: float = 300.0,
    escalate_gate_threshold: int = 5000,
    allow_loca_fallback: bool = True,
    max_inline_folded_lines: int = 280,
    publish_sessions: bool = True,
) -> NetxSeqResult:
    """Run the complete adaptive NetX-Seq recovery pipeline on one sequential netlist."""
    check_host_health()
    t_all = time.monotonic()

    netlist_p = Path(netlist_path).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    orig_text = netlist_p.read_text(encoding="utf-8")

    # === Phase 0: 0-token structural/algebraic analysis ===
    t_an = time.monotonic()
    dossier: SequentialDossier = analyze_sequential_netlist(
        netlist_p,
        out_dir=out_dir / "analysis",
        top=top,
        cells_path=cells_path,
        clock_port=clock_port,
        reset_port=reset_port,
        reset_active=reset_active,
    )
    analyze_elapsed = round(time.monotonic() - t_an, 3)

    manifest = json.loads(Path(dossier.manifest_path).read_text(encoding="utf-8"))
    converted_p = Path(dossier.converted_verilog)
    dossier_text = Path(dossier.dossier_md_path).read_text(encoding="utf-8")
    folded_text = Path(dossier.folded_cones_path).read_text(encoding="utf-8")

    dossier_stats = {
        "n_ffs": dossier.n_ffs,
        "n_unique_gates": dossier.n_unique_gates,
        "n_groups": dossier.n_groups,
        "n_cones": dossier.n_cones,
        "n_shared_controls": dossier.n_shared_controls,
        "raw_lines": dossier.raw_lines,
        "folded_lines": dossier.folded_lines,
    }

    # Build sanitized cone index (ZERO host paths!)
    sanitized_cones = build_sanitized_cone_index(manifest)

    # === Phase 1: Warm Single-Session Guided Recovery ===
    strategy_used = "single_session"
    cand_saved = out_dir / "recovered.v"
    best_snapshot_saved = out_dir / "best_verified_snapshot.v"
    cand_exists = False
    agent_elapsed = 0.0
    timed_out = False
    oom_killed = False
    turns = 0
    codex_link: str | None = None
    thread_id: str | None = None
    grade: dict | None = None

    skip_single_session = (
        allow_loca_fallback
        and escalate_gate_threshold > 0
        and dossier.n_unique_gates > escalate_gate_threshold
    )

    if not skip_single_session:
        opaque_root = Path(tempfile.gettempdir()) / f"netx_seq_{uuid.uuid4().hex[:10]}"
        work_dir = opaque_root / "task"
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            (work_dir / "netlist.v").write_text(orig_text, encoding="utf-8")
            (work_dir / "dossier.md").write_text(dossier_text, encoding="utf-8")
            (work_dir / "folded_cones.v").write_text(folded_text, encoding="utf-8")
            (work_dir / "design_meta.json").write_text(
                json.dumps(
                    {
                        "top": manifest["top"],
                        "clock_port": manifest["clock_port"],
                        "reset_port": manifest["reset_port"],
                        "reset_active": manifest["reset_active"],
                        "ports": manifest["ports"],
                        "check_timeout_s": check_timeout_s,
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            cones_dst = work_dir / "cones"
            cones_dst.mkdir(parents=True, exist_ok=True)
            for c in manifest.get("cones", []):
                src_c = Path(c["verilog_path"])
                if src_c.is_file():
                    shutil.copy2(src_c, cones_dst / f"{c['cone_id']}.v")
            (cones_dst / "index.json").write_text(
                json.dumps(sanitized_cones, indent=2), encoding="utf-8"
            )
            (work_dir / "netx_seq.py").write_text(render_toolbox_script(), encoding="utf-8")

            prompt = _build_netx_seq_prompt(
                manifest=manifest,
                dossier_text=dossier_text,
                folded_text=folded_text,
                folded_lines=dossier.folded_lines,
                max_inline_folded_lines=max_inline_folded_lines,
            )

            cr = run_codex_worker(
                prompt=prompt,
                work_dir=work_dir,
                session_dir=out_dir / "session",
                model=model,
                reasoning=reasoning,
                timeout_s=timeout_s,
                mem_limit_mb=8192.0,
                extra_env={"PATH": "/opt/oss-cad-suite/bin:" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")},
            )
            agent_elapsed = cr.elapsed_s
            timed_out = cr.timed_out
            oom_killed = cr.oom_killed
            turns = cr.turns
            codex_link = cr.codex_link
            thread_id = cr.thread_id

            # Harvest BOTH recovered.v and _tmp/best_verified.v (safety net!)
            cand_paths: list[Path] = []
            w_rec = work_dir / "recovered.v"
            w_best = work_dir / "_tmp" / "best_verified.v"
            if w_rec.is_file():
                cand_saved.write_text(w_rec.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
                cand_paths.append(cand_saved)
            if w_best.is_file():
                best_txt = w_best.read_text(encoding="utf-8", errors="replace")
                best_snapshot_saved.write_text(best_txt, encoding="utf-8")
                if not cand_paths or best_txt != cand_saved.read_text(encoding="utf-8", errors="replace"):
                    cand_paths.append(best_snapshot_saved)
        finally:
            shutil.rmtree(opaque_root, ignore_errors=True)

        # Pick the lowest-operator candidate that passes full host grading!
        if cand_paths:
            cand_paths.sort(key=lambda p: compare_candidate_rank(p.read_text(encoding="utf-8", errors="replace")))
            for cp in cand_paths:
                g = _grade_candidate_host(
                    cand_path=cp,
                    orig_netlist_path=netlist_p,
                    converted_netlist_path=converted_p,
                    manifest=manifest,
                    final_proof_timeout_s=final_proof_timeout_s,
                )
                if g["lifted"]:
                    if cp != cand_saved:
                        cand_saved.write_text(cp.read_text(encoding="utf-8"), encoding="utf-8")
                    grade = g
                    cand_exists = True
                    break
                if grade is None or (g["equiv_converted"] and not grade["equiv_converted"]):
                    grade = g
                    cand_exists = True
                    if cp != cand_saved and g["equiv_converted"]:
                        cand_saved.write_text(cp.read_text(encoding="utf-8"), encoding="utf-8")

    # === Phase 2: Adaptive LOCA Cone-Parallel Escalation (Fail-Safe) ===
    if allow_loca_fallback and (grade is None or not grade["lifted"]):
        strategy_used = "loca_fallback"
        loca_res = run_loca_pipeline(
            design_id=design_id,
            netlist_path=netlist_p,
            out_dir=out_dir / "loca_fallback",
            top=top,
            cells_path=cells_path,
            clock_port=manifest["clock_port"],
            reset_port=manifest["reset_port"],
            reset_active=manifest["reset_active"],
            model=model,
            reasoning=reasoning,
            final_proof_timeout_s=final_proof_timeout_s,
        )
        if loca_res.best_rtl_path and Path(loca_res.best_rtl_path).is_file():
            loca_txt = Path(loca_res.best_rtl_path).read_text(encoding="utf-8", errors="replace")
            cand_saved.write_text(loca_txt, encoding="utf-8")
            cand_exists = True
            grade = {
                "lifted": loca_res.lifted,
                "equiv_converted": loca_res.equiv_converted,
                "equiv_original": loca_res.equiv_original,
                "final_cosim_passed": loca_res.final_cosim_passed,
                "crosscheck_status": loca_res.crosscheck_status,
                "verify_engine": "loca_fallback",
                "verify_detail": "escalated_to_loca",
                "compression": loca_res.compression,
                "pyslang_cost": count_all_operators(loca_txt, try_pyslang=True, top=top).pyslang_cost,
            }
            agent_elapsed = round(agent_elapsed + loca_res.total_elapsed_s, 3)

    if grade is None:
        grade = {
            "lifted": False,
            "equiv_converted": False,
            "equiv_original": False,
            "final_cosim_passed": False,
            "crosscheck_status": None,
            "verify_engine": "none",
            "verify_detail": "no_candidate",
            "compression": compute_compression(orig_text, orig_text).to_dict(),
            "pyslang_cost": None,
        }

    # Clean large intermediate Stage-A JSON after grading (keep dossier.md, folded_cones.v, recovered.v, sessions)
    conv_json = out_dir / "analysis" / "stage_a" / "converted.json"
    if conv_json.is_file():
        try:
            conv_json.unlink()
        except OSError:
            pass

    if publish_sessions:
        publish_codex_sessions(out_dir, section_prefix="NetX-Seq")

    tok = parse_rollout_token_usage(out_dir)
    total_elapsed = round(time.monotonic() - t_all, 3)

    res = NetxSeqResult(
        design_id=design_id,
        mode="netx_seq",
        strategy_used=strategy_used,
        model=model,
        reasoning=reasoning,
        run_dir=str(out_dir),
        best_rtl_path=str(cand_saved) if cand_exists else None,
        cand_exists=cand_exists,
        lifted=bool(grade["lifted"]),
        equiv_converted=bool(grade["equiv_converted"]),
        equiv_original=bool(grade["equiv_original"]),
        final_cosim_passed=bool(grade["final_cosim_passed"]),
        crosscheck_status=grade["crosscheck_status"],
        verify_engine=str(grade["verify_engine"]),
        verify_detail=str(grade["verify_detail"]),
        compression=grade["compression"],
        pyslang_cost=grade["pyslang_cost"],
        analyze_elapsed_s=analyze_elapsed,
        agent_elapsed_s=agent_elapsed,
        total_elapsed_s=total_elapsed,
        timed_out=timed_out,
        oom_killed=oom_killed,
        turns=turns,
        codex_link=codex_link,
        thread_id=thread_id,
        dossier_stats=dossier_stats,
        token_usage=tok,
    )
    (out_dir / "netx_seq_result.json").write_text(
        json.dumps(res.to_dict(), indent=2) + "\n", encoding="utf-8"
    )
    return res
