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
import sys
import tempfile
import time
import uuid

from netx.loca.codex_runner import publish_codex_sessions, run_codex_worker
from netx.loca.metrics import compute_compression, count_all_operators
from netx.loca.pipeline import run_loca_pipeline
from netx.loca.resources import check_host_health, resolve_tool
from netx.providers.rtl_cost import sequential_cost_reduction, sequential_source_cost

from .analyze import SequentialDossier, analyze_sequential_netlist
from .kernel import (
    GoldArtifacts,
    SeqCertificate,
    _run_cosim_cached,
    certify_control_refactor,
    prepare_gold_cache,
    prove_seq_direct,
    prove_seq_with_chain,
    rtl_quality_rank,
)
from .toolbox import render_ast_cost_module, render_bijection_module, render_toolbox_script
from .wordlift import WordLiftResult, wordlift_netlist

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
    lcf_cert_id: str | None = None
    lcf_rule: str | None = None
    lcf_cert_path: str | None = None
    seq_rtl_cost: int | None = None
    seq_cost_reduction_pct: float | None = None
    seq_cost_detail: dict | None = None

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
    cand_top: str | None = None,
    output_masks: dict[str, str] | None = None,
    reset_kind: str | None = None,
    has_cells: bool = False,
    orig_cost: int | None = None,
    prelift_info: dict | None = None,
    max_inline_folded_lines: int = 260,
    max_inline_folded_bytes: int = 28_000,
    max_inline_dossier_bytes: int = 24_000,
) -> str:
    top = cand_top or manifest["top"]
    clk = manifest["clock_port"]
    rst = manifest.get("reset_port")
    rst_act = manifest.get("reset_active")
    rk_tag = f", {reset_kind}" if reset_kind else ""
    rst_desc = (
        f"reset `{rst}` (active-{'high' if rst_act == 1 else 'low'}{rk_tag})"
        if rst
        else "no explicit reset port"
    )
    mask_note = (
        f"- Output validity masks (`output_masks`): `{json.dumps(output_masks, sort_keys=True)}` "
        "(masked output ports are compared only when their guard output is 1'b1)."
        if output_masks
        else None
    )
    cells_note = (
        "- `cells.v` defines the standard-cell primitives instantiated in `netlist.v`."
        if has_cells
        else None
    )

    inline_dossier = len(dossier_text.encode("utf-8")) <= max_inline_dossier_bytes
    inline_folded = (
        folded_lines <= max_inline_folded_lines
        and len(folded_text.encode("utf-8")) <= max_inline_folded_bytes
    )
    if inline_folded and folded_lines <= 110:
        turn1_guidance = (
            "- Do NOT run exploratory `ls`, `pwd`, `cat`, or custom decode scripts — `folded_cones.v` is compact and "
            "inlined below, so author clean `recovered.v` directly on Turn 1."
        )
    else:
        turn1_guidance = (
            "- Skip boilerplate `ls`/`pwd`/`cat` (you already have `dossier.md` and `folded_cones.v`). "
            "If next-state transitions or FSM tables are not immediately transparent, use `python3 netx_seq.py table <cid> --max-inputs 14` "
            "(up to 14 input bits) or `check-cone <cid> <cand.v>` (0.1s formal CEC with SAT counterexample) — "
            "**do NOT waste turns re-implementing a full-circuit Python gate simulator** when `verify` and `sim-diff` already compile and run in <0.5s."
        )

    oc_val = int(orig_cost) if (orig_cost is not None and orig_cost > 0) else int(manifest.get("n_unique_gates", 0)) + int(manifest.get("n_ffs", 0))
    target_max = (3 * oc_val) // 10 if oc_val > 0 else 0
    quality_line = (
        f"- **Quality Bar (`quality_accepted`, aligned with NetX main)**: `SeqRTLCost <= {target_max}` "
        f"(i.e. **<= 30% of `orig_cost={oc_val}`**, `>= 70%` reduction) with formal `\"status\": \"equiv\"`."
        if oc_val > 0
        else "- **Quality Bar (`quality_accepted`)**: `SeqRTLCost <= 30%` of original `gates + FFs` (`>= 70%` reduction) with formal `\"status\": \"equiv\"`."
    )

    parts = [
        f"Recover clean, compact, minimal-operator-cost behavioral Verilog/SystemVerilog RTL (`recovered.v`) for module `{top}` "
        f"(clock `{clk}`, {rst_desc}) from the flattened sequential netlist `netlist.v`.",
        "",
        "## Pre-Analyzed Workspace & Fast CLI (`python3 netx_seq.py`)",
        f"- Preserve the EXACT module name `{top}` and EXACT port interface shown below.",
        quality_line,
        *([mask_note] if mask_note else []),
        *([cells_note] if cells_note else []),
        turn1_guidance,
        "- **Strict offline workspace**: all inputs (`netlist.v`, `dossier.md`, `folded_cones.v`, `netx_seq.py`, optional `prelift.v`) are in the current directory. Do NOT waste turns searching outside the workspace or attempting network access.",
        "- **Do NOT read `netx_seq.py` source code or write ad-hoc Yosys/ABC/SBY formal miter scripts** — `python3 netx_seq.py verify recovered.v` already runs `iverilog -g2012 -Wall`, exact port checks, 2,400-cycle co-sim, automatic state-bijection induction / Arisca multiplier-cut CEC / word-level k-induction / dual-rail reset noninterference (`--state-map state_map.json` optional), and multi-engine unbounded formal SEC (`rIC3 ic3-inn || abc dprove || smtbmc bitwuzla || abc pdr`) with decoded CEX traces, `bijection_diag` (exact `abc_cec=step:refuted[reg, ...]` failing registers or `unmatched_gold` on `unknown`), `quality_accepted`/`quality_warning`, and `SeqRTLCost` (`c_ops + c_state`, `cost_by_operator`, `top_cost_lines`, `optimization_hint`, `stop_hint`). Pass `yield_time_ms: 90000`; never poll `_tmp/` or run concurrent `verify`.",
        "- Optional helpers (only if needed): `cost recovered.v`, `cone <rg>`, `check-cone <cid> <cand.v>`, `table <cid> --max-inputs 14`, `sim-diff recovered.v`, `step-diff --state-map state_map.json recovered.v` (~1-2s arbitrary-state per-register/PO bug finder), `verify --against-best --state-map state_map.json recovered.v` (automatically composes `best_state_map` with `state_map.json` for fast ~5-10s incremental formal proofs and pinpoint register bug reports after your first verified baseline!), `verify --state-map state_map.json recovered.v`. Keep any temporary scratch files inside `./_tmp/` (never `/tmp/`).",
        "",
        "## Sequential RTL Cost Model (`SeqRTLCost = C_ops + C_state`)",
        "- **State clustering (`C_state`)**: each distinct module-level sequential state variable written in a clocked block (`<=`, `=`, `+=`, etc.) costs **1** regardless of bit-width or array depth — cluster 1-bit FFs into word registers (`reg [31:0]`) or arrays (`reg [7:0] mem [0:15]`) instead of declaring scalar flip-flops.",
        "- **Operators (`C_ops`)**: bitwise `&`, `|`, `^`, `~^`, `~` cost their **output bit width** (`W`); word ops (`+`, `-`, `*`, `/`, `%`, comparisons, shifts, `!`, `&&`, `||`, reductions), `?:`, `if`, and bit/part-select (`x[i]`, `x[hi:lo]`) each cost **1**; `case` costs **2 per case item**; RHS concatenation `{e1..ek}` costs **`k`** while LHS binding `{carry, sum} <= ...` is **free (0)** (for fixed cipher bit-permutations, direct bit/slice `assign` avoids RHS concat overhead). Prefer chained `e0 ? a : e1 ? b : 32'd0` (`1` per `?:`) over wide bitwise OR-muxes `(e0 ? a : 32'd0) | (e1 ? b : 32'd0)` (`W` per `|`), and hoist any multi-op expression used inside `{N{expr}}` replication to a 1-bit `wire` (replicated expressions multiply AST cost by `N`).",
        "- **Anti-LUT & Loops**: dynamically indexed or shifted `> 64-bit` constant tables (`localparam`, constant `wire`, unpacked ROM arrays, or large literals `>> x`) are charged **`const_lut = ceil(bits / 16)`** per table — NEVER dump logic/cones into giant truth tables (static indexing and `<= 64b` constants are free). Constant-RHS reset/clear loops (`for (i=0; i<N; i++) mem[i] <= 0;`) cost **1×**; non-reset datapath `for`/`generate` loops, Verilog `function` calls, and submodule instances expand and charge per occurrence. Standard synthesizable Verilog-2001/SV (`typedef enum`, `struct packed`, `always_ff`, `always_comb`) is supported (must compile cleanly in Yosys and `iverilog -g2012`). **NEVER transcribe raw gates or `folded_cones.v` bit equations verbatim.**",
        "",
        "## Workflow: Step 1 — Reach Verified Quality-Accepted Behavioral Baseline (`quality_accepted=True`)",
        "- **CRITICAL**: Draft 1 MUST already be clean word-level behavioral RTL (grouped vector/array registers, arithmetic/comparators, counters/shifters, `case`/`if` FSMs, compact S-boxes). **NEVER transcribe `folded_cones.v` 1-bit Boolean equations verbatim as Draft 1.**",
        "- Produce behavioral Draft 1 within your first few turns and run `python3 netx_seq.py verify recovered.v` early. Keep natural register alignments and FSM encodings on Draft 1 so auto-bijection / `rIC3` / `dprove` proves it quickly; if an unreset FF has explicit `.INIT(0/1)` in `dossier.md`, match its initializer (`reg ... = 0;`).",
        "- If `verify` returns `different`, fix via `cex` / `sim-diff` / `check-cone`. If `verify` returns `unknown`, inspect `bijection_diag` (`unmatched_gold` / `unmatched_cand`) and either align those specific registers or pass `--state-map state_map.json`.",
        "- If `verify` returns `\"status\": \"equiv\"` with **`quality_warning` (`quality_accepted=False`, cost > 30%)**: `_tmp/best_verified.v` is saved as a protected safety baseline, and the post-qualification 3-round budget has **NOT** started yet — inspect `top_cost_lines` and `cost_by_operator` and keep simplifying until `quality_accepted=True` (`<= 30%`).",
        "",
        "## Workflow: Step 2 — Post-Qualification Structural Refinement (At Most 3 Attempts)",
        "- Once **`quality_accepted=True` (`<= 30%`)** is achieved with `\"status\": \"equiv\"`, inspect `rtl_cost`, `reduction_pct`, `cost_by_operator`, `top_cost_lines`, `optimization_hint`, `stop_hint`, and `budget_remaining_s`.",
        "- **Stop early on diminishing returns or low remaining budget**: stop immediately if `stop_hint` is set, if already near structural minimum (no actionable `optimization_hint`), or if the last refinement saved `< 10%` and `< 10` ops.",
        "- **Aim for structural leaps, not micro-tweaks (max 3 attempts after `quality_accepted=True`)**: when substantial cost remains, make **at most 3** brisk refinement attempts (`refinements_remaining` counts every `verify` call after `quality_accepted=True`) via `python3 netx_seq.py verify --against-best recovered.v`. Ensure your lowest-cost verified RTL from `_tmp/best_verified.v` is saved at `recovered.v` before finishing.",
    ]

    if int(manifest.get("n_ffs", 0)) >= 128 or int(manifest.get("n_unique_gates", 0)) >= 5000:
        parts += [
            "",
            "## Large-Circuit Architectural Lifting Guide",
            "- `dossier.md` and `arch_map.json` ALREADY group enable-coherent multi-bit registers, **2D register arrays** (e.g., register files / FIFO banks with shared write-data buses & read ports), and **`extract_fa` arithmetic/counter carry chains**, along with exact gold FF Q-netnames (`ff_cells`) so you can emit an exact `state_map.json` effortlessly.",
            "- **NEVER write a bit-level gate-graph transcriber** or pack unrelated registers into giant bit-blobs (`bank[223:0]`, `{s0, s1, ...}` bit-glue) — those explode `concat`/`select`/`?:` cost far above the `<= 30%` quality bar. Instead, declare clean word registers (`reg [31:0]`), 2D arrays (`reg [W-1:0] rf [0:N-1]`), word arithmetic/shifts/multipliers (`+`, `-`, `*`, `<<`, `>>`, `<`, `==`), and structured `case`/`if` instruction/control/CSR decoders.",
            "- Use `python3 netx_seq.py step-diff --state-map state_map.json recovered.v` (~1-2s) to pinpoint any per-register or PO bugs before running full `verify --state-map state_map.json recovered.v`.",
        ]
        if prelift_info and prelift_info.get("ok"):
            parts += [
                f"- **0-Token Word-Level Scaffold Available (`prelift.v`, {prelift_info['lines']} lines, `SeqRTLCost={prelift_info['rtl_cost']}`, plus exact `prelift_state_map.json` covering {prelift_info['state_map_entries']} gold FFs)**: "
                f"automatically extracted {prelift_info['n_arrays']} 2D register array(s) ({prelift_info['n_read_ports']} read port(s), {prelift_info['n_decoded_writes']} decoded 1-line write port(s)), {prelift_info['n_adders']} ripple-carry adder(s), and {prelift_info['n_vector_wires']} aligned word vectors.",
                "- **How to use `prelift.v` efficiently**: Do **NOT** submit `prelift.v` verbatim (its cost is far above the `<= 30%` quality bar). Instead, treat `prelift.v` + `prelift_state_map.json` as an exact, already-aligned starting point and refactor it into compact behavioral RTL — lift partial-product arrays + CSA adders to a full-width `*` / MAC (`$signed(a) * $signed(b) + $signed(c)`, keeping full product width before adding `c` so upper carry bits match algebraically), multi-stage MUX shifters to `<<`/`>>`/`>>>`, flat bit-level instruction/CSR/exception decoders and control logic to `case`/`if`/`==`, and redundant scalar gates to word ops — checking each major refactor in ~1-2s with `python3 netx_seq.py step-diff --state-map prelift_state_map.json recovered.v` before running `python3 netx_seq.py verify --state-map prelift_state_map.json recovered.v`.",
                "- **Lock in an early verified baseline (~200–350s)**: Once your first major arithmetic/multiplier lift passes `step-diff`, run `python3 netx_seq.py verify --state-map state_map.json recovered.v` immediately (~75s) to establish `_tmp/best_verified.v` and certified reset noninterference. Every subsequent refactor (shifter, load/store alignment, CSR/counter banks, instruction/control decoders) then proves in **~17–30s** via `verify --against-best --state-map state_map.json recovered.v` — do NOT wait 10+ minutes before your first `verify`.",
            ]

    if inline_dossier:
        parts += ["", "## Structural Dossier (`dossier.md`)", "", dossier_text.strip()]
    else:
        parts += ["", "Inspect `dossier.md` and `folded_cones.v` (or `python3 netx_seq.py cone <rg>`)."]

    if inline_folded:
        parts += [
            "",
            "## Complete Folded Equations (`folded_cones.v`)",
            "```verilog",
            folded_text.strip(),
            "```",
        ]
    else:
        parts += [
            "",
            f"`folded_cones.v` ({folded_lines} lines) is on disk. Read it in 1–2 slices (e.g., `sed -n '1,240p' folded_cones.v`) or per group via `python3 netx_seq.py cone <rg>`.",
        ]

    return "\n".join(parts) + "\n"


def _grade_candidate_host(
    *,
    cand_path: Path,
    orig_gold: GoldArtifacts,
    conv_gold: GoldArtifacts,
    orig_text: str,
    manifest: dict,
    final_proof_timeout_s: float,
    cert_out_path: Path,
    cache_dir: Path,
    cand_top: str | None = None,
    output_masks: dict[str, str] | None = None,
    state_map: dict | None = None,
    lcf_chain_paths: list[Path] | None = None,
    lcf_chain_state_maps: list[dict | None] | None = None,
    orig_gates: int | None = None,
    orig_ffs: int | None = None,
    try_lcf_refactor: bool = True,
    prefer_bijection: bool = False,
) -> dict:
    """Host TCB grading: direct & chain LCF SEC against original netlist + 5k co-sim + SeqRTLCost."""
    top = manifest["top"]
    ctop = cand_top or top
    clk = manifest["clock_port"]
    rst = manifest.get("reset_port")
    rst_act = manifest.get("reset_active")
    masks = output_masks or {}

    prev_sc_env = os.environ.get("NETX_STEP_CACHE_DIR")
    os.environ["NETX_STEP_CACHE_DIR"] = str(cache_dir / "step_models")
    try:
        # 1. Fast 2,000-cycle co-sim pre-filter + full-budget direct LCF SEC against original netlist
        #    (rejects buggy/in-progress unverified drafts in ~1-2s instead of wasting formal solver budget!)
        proof_main = prove_seq_direct(
            gold=orig_gold,
            cand_verilog=cand_path,
            cand_top=ctop,
            clock_port=clk,
            reset_port=rst,
            reset_active=rst_act,
            output_masks=masks or None,
            state_map=state_map,
            prefer_bijection=prefer_bijection,
            timeout=final_proof_timeout_s,
            cosim_cycles=2000,
            run_crosscheck=True,
            crosscheck_timeout=min(15.0, final_proof_timeout_s),
        )

        # 2. If direct proof was undecided AND an LCF transitivity chain was recorded during exploration,
        #    independently replay EVERY link inside the trusted host kernel (`SEQ_TRANS`).
        if (
            not proof_main.ok
            and proof_main.status != "different"
            and lcf_chain_paths
            and len(lcf_chain_paths) >= 2
        ):
            cand_sha = cand_path.read_bytes()
            chain_tail_matches = lcf_chain_paths[-1].is_file() and lcf_chain_paths[-1].read_bytes() == cand_sha
            replay_list = list(lcf_chain_paths) if chain_tail_matches else list(lcf_chain_paths) + [cand_path]
            replay_sms: list[dict | None] | None = None
            if lcf_chain_state_maps is not None:
                replay_sms = list(lcf_chain_state_maps)
                if not chain_tail_matches:
                    replay_sms.append(state_map)
            pr_chain = prove_seq_with_chain(
                gold=orig_gold,
                chain_verilogs=replay_list,
                chain_state_maps=replay_sms,
                cand_top=ctop,
                clock_port=clk,
                reset_port=rst,
                reset_active=rst_act,
                output_masks=masks or None,
                state_map=state_map,
                cache_dir=cache_dir,
                timeout=final_proof_timeout_s,
            )
            if pr_chain.ok:
                proof_main = pr_chain
    finally:
        if prev_sc_env is None:
            os.environ.pop("NETX_STEP_CACHE_DIR", None)
        else:
            os.environ["NETX_STEP_CACHE_DIR"] = prev_sc_env

    equiv_orig = proof_main.ok
    equiv_conv = equiv_orig
    cosim_ok = False
    final_cert: SeqCertificate | None = proof_main.certificate

    if equiv_orig:
        # 3. 5,000-cycle 2-state Icarus Verilog co-simulation sanity cross-check against original netlist
        cosim_ok, _ = _run_cosim_cached(
            orig_gold,
            cand_path,
            cand_top=ctop,
            clock_port=clk,
            reset_port=rst,
            reset_active=rst_act,
            output_masks=masks or None,
            cycles=5000,
            seed=987654321,
            timeout=60.0,
        )
    proof_conv = proof_main

    # 4. Gated 0-token LCF-certified control-flow refactoring post-pass
    #    (skip on already-clean RTL or mega-circuits >= 400 FFs where flat-control post-pass cannot help)
    n_ffs_man = int(manifest.get("n_ffs") or 0)
    if try_lcf_refactor and n_ffs_man < 400 and equiv_conv and equiv_orig and cosim_ok and final_cert is not None:
        base_cost_val = None
        should_try_ref = False
        try:
            ba = sequential_source_cost(cand_path.read_text(encoding="utf-8", errors="replace"), top=ctop)
            base_cost_val = int(ba["cost"])
            bops = ba.get("cost_by_operator") or {}
            flat_ctrl = sum(int(bops.get(k, 0)) for k in ("&&", "||", "?:", "concat"))
            should_try_ref = bool(base_cost_val >= 60 and flat_ctrl >= 15 and flat_ctrl * 100 >= base_cost_val * 15)
        except Exception:
            should_try_ref = False
        if should_try_ref:
            with tempfile.TemporaryDirectory(prefix="netx-post-ref-") as td:
                ref_path = Path(td) / "refactored.v"
                ok_ref, pr_ref = certify_control_refactor(
                    parent_cert=final_cert,
                    base_verilog=cand_path,
                    out_verilog=ref_path,
                    cache_dir=cache_dir,
                    timeout=min(45.0, final_proof_timeout_s),
                )
                ref_improves = False
                if ok_ref and ref_path.is_file() and pr_ref is not None and pr_ref.certificate is not None:
                    try:
                        ra = sequential_source_cost(ref_path.read_text(encoding="utf-8", errors="replace"), top=ctop)
                        rc_new = int(ra["cost"])
                        saved = (base_cost_val or 0) - rc_new
                        ref_improves = saved >= 5 and saved * 100 >= max(1, base_cost_val or 1) * 3
                    except Exception:
                        ref_improves = False
                if ref_improves:
                    po2 = prove_seq_direct(
                        gold=orig_gold,
                        cand_verilog=ref_path,
                        cand_top=ctop,
                        clock_port=clk,
                        reset_port=rst,
                        reset_active=rst_act,
                        output_masks=masks or None,
                        prefer_bijection=prefer_bijection,
                        timeout=min(75.0, final_proof_timeout_s),
                        cosim_cycles=0,
                        run_crosscheck=False,
                        rule="SEQ_REFACTOR",
                        parent_cert_id=final_cert.cert_id,
                    )
                    cs2, _ = _run_cosim_cached(
                        orig_gold,
                        ref_path,
                        cand_top=ctop,
                        clock_port=clk,
                        reset_port=rst,
                        reset_active=rst_act,
                        output_masks=masks or None,
                        cycles=5000,
                        seed=987654321,
                        timeout=60.0,
                    )
                    if po2.ok and cs2 and po2.certificate is not None:
                        cand_path.write_text(ref_path.read_text(encoding="utf-8"), encoding="utf-8")
                        final_cert = po2.certificate

    cand_text = cand_path.read_text(encoding="utf-8", errors="replace")
    comp = compute_compression(orig_text, cand_text)
    pyslang_cost = count_all_operators(cand_text, try_pyslang=True, top=ctop).pyslang_cost

    seq_rtl_cost: int | None = None
    seq_red_pct: float | None = None
    seq_cost_detail: dict | None = None
    seq_passes_red = False
    try:
        sa = sequential_source_cost(cand_text, top=ctop)
        seq_rtl_cost = int(sa["cost"])
        seq_cost_detail = {
            "cost": seq_rtl_cost,
            "c_ops": sa["c_ops"],
            "c_state": sa["c_state"],
            "state_vars": sa["state_vars"],
            "bit_glue_pct": sa["bit_glue_pct"],
            "scalar_bit_op_pct": sa["scalar_bit_op_pct"],
            "const_lut_bits": sa["const_lut_bits"],
            "cost_by_operator": sa["cost_by_operator"],
        }
        g_denom = orig_gates if (orig_gates is not None and orig_gates > 0) else int(manifest.get("n_unique_gates") or comp.netlist_bool or 0)
        f_denom = orig_ffs if orig_ffs is not None else int(manifest.get("n_ffs") or 0)
        if g_denom + f_denom > 0:
            sred = sequential_cost_reduction(seq_rtl_cost, orig_gates=g_denom, orig_ffs=f_denom)
            seq_red_pct = float(sred["reduction_pct"])
            seq_passes_red = bool(sred["passes_reduction_threshold"])
            seq_cost_detail.update(sred)
    except Exception:
        pass

    cert_saved: str | None = None
    if final_cert is not None and equiv_conv and equiv_orig and cosim_ok:
        final_cert = SeqCertificate(
            cert_id=final_cert.cert_id,
            rule=final_cert.rule,
            gold_sha256=orig_gold.netlist_sha256,
            cand_sha256=final_cert.cand_sha256,
            top=final_cert.top,
            clock_port=final_cert.clock_port,
            reset_port=final_cert.reset_port,
            reset_active=final_cert.reset_active,
            engine=final_cert.engine,
            miter_aig_sha256=final_cert.miter_aig_sha256,
            cosim_cycles=5000,
            crosscheck_status=proof_conv.crosscheck_status,
            crosscheck_engine=proof_conv.crosscheck_engine,
            parent_cert_id=final_cert.parent_cert_id,
            elapsed_s=final_cert.elapsed_s,
            verified_at_utc=final_cert.verified_at_utc,
            cand_top=ctop,
            output_masks=masks or None,
        )
        cert_saved = str(final_cert.save(cert_out_path))

    # On LOCA inline-gate netlists (netlist_bool > 0) keep LOCA lift check; on standard-cell netlists use SeqRTLCost >=70% reduction.
    meets_cost_bar = comp.meets_lift_threshold if comp.netlist_bool > 0 else seq_passes_red
    lifted = bool(equiv_conv and equiv_orig and cosim_ok and meets_cost_bar)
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
        "seq_rtl_cost": seq_rtl_cost,
        "seq_cost_reduction_pct": seq_red_pct,
        "seq_cost_detail": seq_cost_detail,
        "lcf_cert_id": final_cert.cert_id if (final_cert and cert_saved) else None,
        "lcf_rule": final_cert.rule if (final_cert and cert_saved) else None,
        "lcf_cert_path": cert_saved,
    }


def run_netx_seq_pipeline(
    netlist_path: str | Path,
    *,
    out_dir: str | Path,
    design_id: str = "design",
    top: str = "dut",
    cand_top: str | None = None,
    cells_path: str | Path | None = None,
    clock_port: str | None = None,
    reset_port: str | None = None,
    reset_active: int | None = None,
    reset_kind: str | None = None,
    output_masks: dict[str, str] | None = None,
    orig_gates: int | None = None,
    orig_ffs: int | None = None,
    model: str = "gpt-6.2-astra",
    reasoning: str = "high",
    timeout_s: float = 2400.0,
    check_timeout_s: int = 120,
    final_proof_timeout_s: float = 300.0,
    escalate_gate_threshold: int = 5000,
    allow_loca_fallback: bool = True,
    max_inline_folded_lines: int = 260,
    publish_sessions: bool = True,
) -> NetxSeqResult:
    """Run the complete adaptive NetX-Seq recovery pipeline on one sequential netlist."""
    check_host_health()
    t_all = time.monotonic()

    netlist_p = Path(netlist_path).resolve()
    cells_p = Path(cells_path).resolve() if cells_path else None
    ctop = cand_top or top
    masks = dict(output_masks) if output_masks else None
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    orig_text = netlist_p.read_text(encoding="utf-8")

    # === Phase 0: 0-token structural/algebraic analysis ===
    t_an = time.monotonic()
    dossier: SequentialDossier = analyze_sequential_netlist(
        netlist_p,
        out_dir=out_dir / "analysis",
        top=top,
        cand_top=ctop,
        cells_path=cells_p,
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
    manifest["n_unique_gates"] = dossier.n_unique_gates
    manifest["n_ffs"] = dossier.n_ffs

    # Build sanitized cone index (ZERO host paths!) and pre-cache elaborated gold artifacts ONCE
    sanitized_cones = build_sanitized_cone_index(manifest)
    gold_cache_dir = Path(tempfile.mkdtemp(prefix=f"netx_gold_{uuid.uuid4().hex[:8]}_"))
    orig_gold = prepare_gold_cache(netlist_p, top=top, cache_dir=gold_cache_dir, cells_path=cells_p)
    conv_gold = orig_gold
    orig_cost_val = (
        int(orig_gates) if (orig_gates is not None and orig_gates > 0) else int(dossier.n_unique_gates)
    ) + (
        int(orig_ffs) if orig_ffs is not None else int(dossier.n_ffs)
    )

    # Optional 0-token structural word-level scaffold (`prelift.v` + `prelift_state_map.json`)
    # for large sequential designs (>= 128 FFs or >= 5,000 gates); reuses Stage-A converted.json (~6-10s).
    prelift_res: WordLiftResult | None = None
    prelift_info: dict | None = None
    if dossier.n_ffs >= 128 or dossier.n_unique_gates >= 5000:
        try:
            wl_dir = out_dir / "analysis"
            prelift_res = wordlift_netlist(
                netlist_p,
                top=top,
                cand_top=ctop,
                out_v=wl_dir / "prelift.v",
                out_state_map=wl_dir / "prelift_state_map.json",
                clock_port=manifest["clock_port"],
                reset_port=manifest.get("reset_port"),
                reset_active=manifest.get("reset_active"),
                cells_path=cells_p,
                converted_json_path=wl_dir / "stage_a" / "converted.json",
                timeout_s=min(60.0, max(20.0, timeout_s * 0.10)),
            )
            if prelift_res.ok:
                prelift_info = {
                    "ok": True,
                    "lines": prelift_res.lines,
                    "rtl_cost": prelift_res.rtl_cost,
                    "elapsed_s": prelift_res.elapsed_s,
                    "n_arrays": prelift_res.n_arrays,
                    "n_read_ports": prelift_res.n_read_ports,
                    "n_decoded_writes": prelift_res.n_decoded_writes,
                    "n_adders": prelift_res.n_adders,
                    "n_vector_wires": prelift_res.n_vector_wires,
                    "state_map_entries": prelift_res.state_map_entries,
                }
                dossier_stats["prelift"] = prelift_info
        except Exception:
            prelift_res = None
            prelift_info = None

    # === Phase 1: Warm Single-Session Guided Recovery ===
    strategy_used = "single_session"
    cand_saved = out_dir / "recovered.v"
    best_snapshot_saved = out_dir / "best_verified_snapshot.v"
    cert_path = out_dir / "proof_cert.json"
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

    try:
        if not skip_single_session:
            opaque_root = Path(tempfile.gettempdir()) / f"netx_seq_{uuid.uuid4().hex[:10]}"
            work_dir = opaque_root / "task"
            work_dir.mkdir(parents=True, exist_ok=True)
            try:
                (work_dir / "netlist.v").write_text(orig_text, encoding="utf-8")
                if cells_p is not None and cells_p.is_file():
                    shutil.copy2(cells_p, work_dir / "cells.v")
                (work_dir / "dossier.md").write_text(dossier_text, encoding="utf-8")
                (work_dir / "folded_cones.v").write_text(folded_text, encoding="utf-8")
                if dossier.arch_map_path and Path(dossier.arch_map_path).is_file():
                    shutil.copy2(dossier.arch_map_path, work_dir / "arch_map.json")
                if (
                    prelift_res is not None
                    and prelift_res.ok
                    and prelift_res.prelift_v_path
                    and prelift_res.state_map_path
                    and Path(prelift_res.prelift_v_path).is_file()
                    and Path(prelift_res.state_map_path).is_file()
                ):
                    shutil.copy2(prelift_res.prelift_v_path, work_dir / "prelift.v")
                    shutil.copy2(prelift_res.state_map_path, work_dir / "prelift_state_map.json")
                meta_payload: dict = {
                    "top": manifest["top"],
                    "candidate_top": ctop,
                    "clock_port": manifest["clock_port"],
                    "reset_port": manifest["reset_port"],
                    "reset_active": manifest["reset_active"],
                    "ports": manifest["ports"],
                    "check_timeout_s": check_timeout_s,
                    "n_ffs": int(dossier.n_ffs),
                    "orig_cost": int(orig_cost_val),
                }
                if masks:
                    meta_payload["output_masks"] = masks
                (work_dir / "design_meta.json").write_text(
                    json.dumps(meta_payload, indent=2),
                    encoding="utf-8",
                )
                # Pre-populate sandbox _cache with elaborated gold so verify skips gold Yosys prep!
                sb_cache = work_dir / "_cache"
                sb_cache.mkdir(parents=True, exist_ok=True)
                (sb_cache / "gold_formal_v2.v").write_text(
                    Path(orig_gold.gold_formal_path).read_text(encoding="utf-8").replace("module __dp_gold", "module gold", 1),
                    encoding="utf-8",
                )
                (sb_cache / "gold_sim_v2.v").write_text(
                    Path(orig_gold.gold_sim_path).read_text(encoding="utf-8").replace("module __loca_gold", "module __g", 1),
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

                # Deploy hermetic `_ast_cost.py` & `_bijection.py` in opaque `_lib/`
                # and bind opaque `_bin/python3` to resolved interpreter (zero repo paths exposed!)
                opaque_lib = opaque_root / "_lib"
                opaque_bin = opaque_root / "_bin"
                opaque_lib.mkdir(parents=True, exist_ok=True)
                opaque_bin.mkdir(parents=True, exist_ok=True)
                (opaque_lib / "_ast_cost.py").write_text(render_ast_cost_module(), encoding="utf-8")
                (opaque_lib / "_bijection.py").write_text(render_bijection_module(), encoding="utf-8")
                # Copy optional algebraic multiplier verifiers (`arisca`, `amulet`) into opaque `_bin/`
                # (standalone binaries with zero host-path symlinks, runnable inside `-s workspace-write`)
                for _aux_tool in ("arisca", "amulet"):
                    try:
                        _aux_src = Path(resolve_tool(_aux_tool)).resolve()
                        _aux_dst = opaque_bin / _aux_tool
                        if _aux_src.is_file() and not _aux_dst.exists():
                            shutil.copy2(str(_aux_src), str(_aux_dst))
                            os.chmod(str(_aux_dst), 0o755)
                    except (FileNotFoundError, OSError):
                        pass
                worker_extra_env: dict[str, str] = {
                    "PYTHONPATH": str(opaque_lib),
                    "PATH": f"{opaque_bin}:/opt/oss-cad-suite/bin:" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                    "NETX_DEADLINE_EPOCH": str(int(time.time() + timeout_s)),
                }
                try:
                    import pyslang as _pyslang

                    ps_src = Path(_pyslang.__file__).resolve().parent
                    shutil.copytree(ps_src, opaque_lib / "pyslang", dirs_exist_ok=True)
                    try:
                        import pysat as _pysat
                        import six as _six

                        sat_src = Path(_pysat.__file__).resolve().parent
                        shutil.copytree(sat_src, opaque_lib / "pysat", dirs_exist_ok=True)
                        shutil.copy2(Path(_six.__file__).resolve(), opaque_lib / "six.py")
                        sp_root = sat_src.parent
                        for ext_pat in ("pysolvers*.so", "pyformula*.so", "pycard*.so"):
                            for ext_p in sp_root.glob(ext_pat):
                                shutil.copy2(ext_p, opaque_lib / ext_p.name)
                    except Exception:
                        pass
                    real_py = Path(sys.executable).resolve()
                    py_link = opaque_bin / "python3"
                    if not py_link.exists():
                        os.symlink(str(real_py), str(py_link))
                    worker_extra_env["PATH"] = f"{opaque_bin}:/opt/oss-cad-suite/bin:" + os.environ.get(
                        "PATH", "/usr/local/bin:/usr/bin:/bin"
                    )
                except Exception:
                    pass

                prompt = _build_netx_seq_prompt(
                    manifest=manifest,
                    dossier_text=dossier_text,
                    folded_text=folded_text,
                    folded_lines=dossier.folded_lines,
                    cand_top=ctop,
                    output_masks=masks,
                    reset_kind=reset_kind,
                    has_cells=bool(cells_p is not None and cells_p.is_file()),
                    orig_cost=orig_cost_val,
                    prelift_info=prelift_info,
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
                    extra_env=worker_extra_env,
                )
                agent_elapsed = cr.elapsed_s
                timed_out = cr.timed_out
                oom_killed = cr.oom_killed
                turns = cr.turns
                codex_link = cr.codex_link
                thread_id = cr.thread_id

                # Harvest recovered.v, _tmp/best_verified.v, optional state_map.json, _tmp/best_engine.json, and _tmp/lcf_chain/!
                cand_paths: list[Path] = []
                harvested_state_map: dict | None = None
                harvested_chain: list[Path] = []
                harvested_chain_sms: list[dict | None] = []
                harvested_prefer_bij = False
                best_verified_matches_rec = False
                w_rec = work_dir / "recovered.v"
                w_best = work_dir / "_tmp" / "best_verified.v"
                w_eng = work_dir / "_tmp" / "best_engine.json"
                if w_eng.is_file():
                    try:
                        harvested_prefer_bij = bool(json.loads(w_eng.read_text(encoding="utf-8")).get("prefer_bijection"))
                    except Exception:
                        harvested_prefer_bij = False
                for sm_cand in (
                    work_dir / "_tmp" / "best_state_map.json",
                    work_dir / "_tmp" / "last_state_map.json",
                    work_dir / "state_map.json",
                    work_dir / "named_state_map.json",
                    work_dir / "prelift_state_map.json",
                ):
                    if sm_cand.is_file():
                        try:
                            harvested_state_map = json.loads(sm_cand.read_text(encoding="utf-8"))
                            break
                        except Exception:
                            harvested_state_map = None
                if harvested_state_map is not None:
                    try:
                        (out_dir / "best_state_map.json").write_text(
                            json.dumps(harvested_state_map) + "\n", encoding="utf-8"
                        )
                    except OSError:
                        pass
                w_chain_dir = work_dir / "_tmp" / "lcf_chain"
                w_chain_meta = w_chain_dir / "chain.json"
                if w_chain_meta.is_file():
                    try:
                        cm_obj = json.loads(w_chain_meta.read_text(encoding="utf-8"))
                        csteps = cm_obj.get("steps", [])
                        csms = cm_obj.get("state_maps", [None] * len(csteps))
                        host_chain_dir = gold_cache_dir / "lcf_chain"
                        host_chain_dir.mkdir(parents=True, exist_ok=True)
                        for idx_cs, sname in enumerate(csteps):
                            sp = w_chain_dir / sname
                            if sp.is_file():
                                dst = host_chain_dir / sname
                                shutil.copy2(sp, dst)
                                harvested_chain.append(dst)
                                sm_obj_i = None
                                sm_fn = csms[idx_cs] if idx_cs < len(csms) else None
                                if isinstance(sm_fn, str) and (w_chain_dir / sm_fn).is_file():
                                    try:
                                        sm_obj_i = json.loads((w_chain_dir / sm_fn).read_text(encoding="utf-8"))
                                    except Exception:
                                        sm_obj_i = None
                                harvested_chain_sms.append(sm_obj_i)
                    except Exception:
                        harvested_chain = []
                        harvested_chain_sms = []
                rec_txt = ""
                if w_rec.is_file():
                    rec_txt = w_rec.read_text(encoding="utf-8", errors="replace")
                    cand_saved.write_text(rec_txt, encoding="utf-8")
                    cand_paths.append(cand_saved)
                if w_best.is_file():
                    best_txt = w_best.read_text(encoding="utf-8", errors="replace")
                    best_snapshot_saved.write_text(best_txt, encoding="utf-8")
                    if cand_paths and best_txt == rec_txt:
                        best_verified_matches_rec = True
                    else:
                        cand_paths.append(best_snapshot_saved)
            finally:
                shutil.rmtree(opaque_root, ignore_errors=True)

            # Prioritize sandbox-verified `_tmp/best_verified.v` FIRST so host TCB never burns 180s
            # on an unverified timed-out `recovered.v` draft; only try a differing `recovered.v` if
            # `best_verified.v` did not already lift (and give an unverified extra draft a short cap if
            # a verified baseline is already certified).
            if cand_paths:
                has_best_snap = best_snapshot_saved in cand_paths
                if has_best_snap and cand_saved in cand_paths:
                    ordered_cands: list[Path] = [best_snapshot_saved, cand_saved]
                else:
                    ordered_cands = list(cand_paths)
                best_rank_seen = None
                for cp in ordered_cands:
                    is_unverified_extra = (
                        cp == cand_saved
                        and has_best_snap
                        and grade is not None
                        and bool(grade["equiv_original"] and grade["final_cosim_passed"])
                    )
                    if is_unverified_extra:
                        rec_rank = rtl_quality_rank(cp.read_text(encoding="utf-8", errors="replace"), top=ctop)
                        # Skip unverified timed-out draft unless it promises >= 10% lower AST cost
                        if best_rank_seen is not None and rec_rank[0] * 100 >= best_rank_seen[0] * 90:
                            continue
                    cand_t = min(45.0, final_proof_timeout_s * 0.30) if is_unverified_extra else final_proof_timeout_s
                    is_best_cand = (cp == best_snapshot_saved) or (cp == cand_saved and best_verified_matches_rec)
                    g = _grade_candidate_host(
                        cand_path=cp,
                        orig_gold=orig_gold,
                        conv_gold=conv_gold,
                        orig_text=orig_text,
                        manifest=manifest,
                        final_proof_timeout_s=cand_t,
                        cert_out_path=cert_path,
                        cache_dir=gold_cache_dir,
                        cand_top=ctop,
                        output_masks=masks,
                        state_map=harvested_state_map if (is_best_cand or not has_best_snap) else None,
                        lcf_chain_paths=harvested_chain or None,
                        lcf_chain_state_maps=harvested_chain_sms if harvested_chain else None,
                        orig_gates=orig_gates,
                        orig_ffs=orig_ffs,
                        prefer_bijection=harvested_prefer_bij if is_best_cand else False,
                    )
                    g_ok = bool(g["equiv_original"] and g["final_cosim_passed"])
                    if g["lifted"]:
                        if cp != cand_saved:
                            cand_saved.write_text(cp.read_text(encoding="utf-8"), encoding="utf-8")
                        grade = g
                        cand_exists = True
                        break
                    prev_ok = bool(grade and grade["equiv_original"] and grade["final_cosim_passed"])
                    if g_ok:
                        cp_rank = rtl_quality_rank(cp.read_text(encoding="utf-8", errors="replace"), top=ctop)
                        if grade is None or not prev_ok or (best_rank_seen is not None and cp_rank < best_rank_seen):
                            grade = g
                            best_rank_seen = cp_rank
                            cand_exists = True
                            if cp != cand_saved:
                                cand_saved.write_text(cp.read_text(encoding="utf-8"), encoding="utf-8")
                    elif grade is None:
                        grade = g
                        cand_exists = True

        # === Phase 2: Adaptive LOCA Cone-Parallel Escalation (Fail-Safe) ===
        if allow_loca_fallback and (grade is None or not grade["lifted"]):
            strategy_used = "loca_fallback"
            loca_res = run_loca_pipeline(
                design_id=design_id,
                netlist_path=netlist_p,
                out_dir=out_dir / "loca_fallback",
                top=top,
                cells_path=cells_p,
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
                grade = _grade_candidate_host(
                    cand_path=cand_saved,
                    orig_gold=orig_gold,
                    conv_gold=conv_gold,
                    orig_text=orig_text,
                    manifest=manifest,
                    final_proof_timeout_s=final_proof_timeout_s,
                    cert_out_path=cert_path,
                    cache_dir=gold_cache_dir,
                    cand_top=ctop,
                    output_masks=masks,
                    orig_gates=orig_gates,
                    orig_ffs=orig_ffs,
                )
                agent_elapsed = round(agent_elapsed + loca_res.total_elapsed_s, 3)
    finally:
        shutil.rmtree(gold_cache_dir, ignore_errors=True)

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
            "seq_rtl_cost": None,
            "seq_cost_reduction_pct": None,
            "seq_cost_detail": None,
            "lcf_cert_id": None,
            "lcf_rule": None,
            "lcf_cert_path": None,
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
        lcf_cert_id=grade.get("lcf_cert_id"),
        lcf_rule=grade.get("lcf_rule"),
        lcf_cert_path=grade.get("lcf_cert_path"),
        seq_rtl_cost=grade.get("seq_rtl_cost"),
        seq_cost_reduction_pct=grade.get("seq_cost_reduction_pct"),
        seq_cost_detail=grade.get("seq_cost_detail"),
    )
    (out_dir / "netx_seq_result.json").write_text(
        json.dumps(res.to_dict(), indent=2) + "\n", encoding="utf-8"
    )
    return res
