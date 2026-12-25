---
name: netx
description: >-
  Neuro-symbolic combinational and sequential gate-level RTL reverse engineering, formal equivalence verification,
  RTL cost simplification, and Hardware Trojan security auditing using the NetX MCP server.
  Use whenever the user asks to recover/decompile/reverse-engineer a combinational or sequential gate-level netlist (.v, .sv, or .aig)
  into compact behavioral Verilog ("帮我恢复这个网表", "反编译网表", "recover RTL", "reverse engineer netlist"),
  formally verify equivalence between two combinational or sequential Verilog modules ("验证等价性", "CEC", "SEC", "check equivalence"),
  simplify / cut operator cost of RTL while preserving formal equivalence ("化简 RTL", "降低算子成本"),
  or audit a gate-level netlist for Hardware Trojans and localize Trojan gates ("硬件木马检测", "木马定位", "Trojan audit", "detect Hardware Trojan").
---

# NetX — Unified Combinational & Sequential Reverse Engineering & Verification Skill

You have access to the **NetX MCP server** (`netx`). Even on a one-sentence request (e.g. *"帮我恢复这个网表 `design.v`"*, *"Verify `a.v` vs `b.v`"*), run the proof-backed workflow below autonomously. NetX **automatically detects** whether the target netlist is **combinational** or **sequential** on `open_target` and routes every subsequent tool call seamlessly.

## 1. Quick Intent Router

| User Request | Start With |
| :--- | :--- |
| Recover / decompile a combinational or sequential `.v`/`.sv`/`.aig` netlist | `open_target(path=...)` → `recover_rtl(session_id)` |
| Verify two combinational or sequential Verilog files are equivalent | `open_target(path=<ref.v>)` → `check_rtl(session_id, verilog_path=<cand.v>)` |
| Simplify an already-verified RTL to lower operator cost | `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, verilog_path=...)` |
| Audit a gate-level netlist for Hardware Trojans / localize Trojan gates | `audit_netlist(path=...)` → `audit_batch` / `audit_cone` / `audit_equiv` → `audit_export_gates` (see [references/trojan-audit-guide.md](references/trojan-audit-guide.md)) |

---

## 2. Unified Reverse RTL Recovery Playbook (4 Steps)

### Step 2.1 — Open Target (Auto-Detects Combinational vs. Sequential)
1. Call `open_target(path=<absolute_netlist_path>, task="reverse")` *(set `structural_view=True` for `.aig`; sibling `cells.v` and `contract.json` are snapshotted automatically; for standalone sequential netlists with ambiguous clock/reset you may optionally pass `cells_path`, `top`, `clock`, `reset`, `reset_active`)*.
   - Read `session_id`, **`circuit_kind`** (`"combinational"` or `"sequential"`), `module_header` (exact Verilog port declaration — reuse verbatim instead of reading `netlist.v`!), `candidate_top`, cost denominator (`gates` for comb, `orig_total_cost = orig_comb_gates + orig_ffs` for seq), `max_allowed_cost` (`<= 30%`), and `recommended_timeouts`.
   - Open **one** session per target and reuse its `session_id` across all calls. Never pass behavioral RTL to `open_target` — to compare behavioral RTL against a proved baseline, always use `check_rtl_rewrite`.
2. **Sequential Fast Path (`fast_path=True` returned by `open_target`)**:
   - On small/medium sequential designs (`orig_total_cost <= 2,500`, `orig_ffs <= 250`), `open_target` **already runs Stage-A** and returns `module_header`, `dossier_summary`, and `folded_cones_inline` (or `analysis_files.folded_cones_v`) immediately!
   - **Skip `recover_rtl`, `head netlist.v`, `audit_rtl_cost`, `sim_only`, and shell `iverilog`/`yosys` pre-checks**: author clean behavioral Verilog directly using `module_header` and call `check_rtl(session_id, verilog=<source>)` inline (or `verilog_path` if large) — `check_rtl` runs Yosys, `iverilog -g2012` co-sim, formal SEC, and exact `rtl_cost_audit` in a single ~1–3s call!
3. **Combinational or Large Sequential (`fast_path=False` or `circuit_kind == "combinational"`)**:
   - Run `recover_rtl(session_id)` *(defaults to `mode="portfolio"`, `timeout=90s`, `background=False`)*.
   - **Combinational**: runs arithmetic + weighted + idioms portfolio.
   - **Large Sequential**: runs 0-token structural register grouping, cone folding, and word-level pre-lifting (`dossier.md`, `folded_cones.v`, `prelift.v`, `prelift_state_map.json`, `arch_map.json`), and certifies `prelift.v` as an anchored parent for `SEQ_TRANS`.
   - **If `status="proved"` and `quality_accepted=True`** (`<= 30%` cost): immediately materialize via `export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>)`, then proceed to Step 2.4.
   - **If `status="proved"` with `is_prelift_scaffold=True` (`quality_accepted=False`, cost > 30%)**: **NEVER call `export_artifact` on a `prelift.v` scaffold** — keep its `evidence_id` + `artifact_sha256` in memory as parent for `check_rtl_rewrite`, read `dossier_summary` + `folded_cones_v` (or `folded_cones_inline`), write clean behavioral RTL directly, and certify it!
   - **If `status="observed"` / `"unknown"`**: move directly to Step 2.2.

### Step 2.2 — White-Box Analysis & Semantic-First RTL Authoring
Recover true high-level word-level / microarchitectural semantics (never emit a flat gate copy):
- **Unified RTL Cost Model** (`<= 30%` cost / `>= 70%` reduction target; verify exact elaborated score via `audit_rtl_cost`):
  - **Combinational (`C_ops` / `N_orig_gates`)**: ICCAD'22 Appendix A/B — bitwise `&`, `|`, `^`, `~^`, `~` cost their **output bit width**; word/arithmetic/comparison/shift/logical/reduction ops, `?:`, `if`, bit/part-selects, and primitive gates cost **1**; `case` costs **2 per item**; `{e1,...,ek}` costs `k` (replications expand `N` times); elaborated `for`/`generate` loops, functions, and submodule instances are expanded and charged per occurrence.
  - **Sequential (`SeqRTLCost = C_ops + C_state` / `(N_comb_gates + N_ffs)`)**: uses the same AST operator pricing `C_ops` plus `C_state` (each distinct sequential state variable / register array counts `1` instead of per-bit FFs, while ungrouped 1-bit flip-flops count `1` each). Bit-level glue and expanded constant tables inflate cost — prefer word-level registers, 2D register arrays, arithmetic (`+`, `-`, `*`), shifts, and structured `always @(*)` `if`/`case` control trees.
- **Combinational analysis tips**: compute per-node input-support bitmasks and fanouts to locate support-restricted control boundaries, carry chains, CSA/adder trees, and barrel shifters.
- **Sequential analysis tips**: read `dossier_summary` and `folded_cones_inline` returned directly by `open_target` (or `recover_rtl`) first; only open `folded_cones_v` / `arch_map_json` / `prelift_v` on disk when larger than inline. Only read [references/sequential-guide.md](references/sequential-guide.md) or call `invoke` probes (`seq_cone`, `seq_table`, `seq_check_cone`, `seq_sim_diff`, `seq_step_diff`) if you need deeper cone decoding or hit `refuted`/`unknown`. Do NOT run redundant `date`, `ls`, `head netlist.v`, or pre-proof `audit_rtl_cost` / `iverilog` / `yosys` turns on small/medium designs (`orig_total_cost <= 2,500`).

### Step 2.3 — Structure-Aware Formal Verification
Submit candidate RTL via `check_rtl(session_id, verilog_path=<cand.v>)` (or `check_rtl_rewrite` when refactoring an already-proved baseline — **strongly preferred on large sequential designs!**).

- **Combinational routes** (see [references/strategy-guide.md](references/strategy-guide.md)):
  - **Direct `check_rtl`**: single-stage arithmetic, control, or structurally-close RTL.
  - **Proactive `strategy.cuts`** (with optional `inputs`, `spec`, `invariant`): deep multi-stage nonlinear/arithmetic pipelines.
  - **Proactive `strategy.split`**: narrow-control (`<= 8..10` bits) dispatched datapaths.
  - **Bridge (`check_rtl` → `check_rtl_rewrite`, or `strategy.bridge`)**: prove a structurally aligned intermediate RTL first, then prove the compact refactor by transitivity.
- **Sequential routes** (see [references/sequential-guide.md](references/sequential-guide.md)):
  - **Direct `check_rtl`**: runs syntax/port checks, 5,000-cycle co-sim, and unbounded 1-reset-cycle LCF SEC (1-step bijection ABC CEC + Dual-Rail X-Barrier Reset-NI + Arisca mul-cut + word-level Bitwuzla k-induction + rIC3 + ABC `dprove`/`pdr`). Pass `strategy={"state_map_path": "..."}` (or `{"state_map": {...}}`) when supplying explicit FF bindings.
  - **Incremental `check_rtl_rewrite` (LCF `SEQ_TRANS`)**: on medium/large sequential designs, start from the proved `prelift.v` baseline (or an early proved behavioral baseline) and refactor incrementally via `check_rtl_rewrite` — NetX automatically propagates certified Reset-NI flip-flops across chained certificates!
  - **Fast debugging on failures**: use `check_rtl(..., sim_only=True)` or `invoke(session_id, "seq_sim_diff", {"verilog_path": ...})` for cycle-by-cycle traces on co-sim mismatches, and `invoke(session_id, "seq_step_diff", {"verilog_path": ...})` when bijection reports `step:refuted` or unmatched FFs.
- **Execution discipline & 2-strike circuit-breaker**:
  - Keep `background=False` by default so fast proofs return immediately; only call `poll_job(job_id=..., wait_seconds=45)` if `status="pending"` is returned, or `cancel_job(job_id=...)` to abort a dead-end job.
  - If `check_rtl` or `check_rtl_rewrite` returns `unknown` **twice** on the same candidate architecture/route, switch proof paradigm or deliver the best already-proved artifact.

### Step 2.4 — Anchor First, Explore Locally & Certify Final Refinements (Max 3 Attempts)
1. **Anchor first**: immediately materialize your first passing (`quality_accepted=True`, `<= 30%`) `status="proved"` behavioral RTL BEFORE optimizing:
   `export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>)`
   *(With `protect_proved=True` default, `export_artifact` refuses to overwrite a proved file with an unproved or higher-cost candidate. Never call `export_artifact` on an unaccepted `prelift.v` scaffold.)*
2. **Stop immediately when already lean**: if your first proved behavioral RTL already achieves **`cost <= 25` OR `reduction >= 90%`** (or `>= 85%` with `bit_glue_pct <= 10%` and no obvious unlifted datapath/mux forest), **export and stop immediately** — do NOT burn extra turns chasing 1–5 operator tweaks! On harder designs still `> 30%` cost, make bold structural/semantic reductions guided by `rtl_cost_audit.top_cost_lines` rather than tiny incremental micro-edits.
3. **Certify winning leaps via `check_rtl_rewrite`** (at most **3 optimization attempts** after the first passing `<= 30%` baseline, stopping early if savings are `< 10%` relative and `< 10` operators):
   - **Automatic control-flow lifting (`refactor_control=True`)**: works on both combinational and sequential baselines in one certified step.
   - **Combinational cross-algorithmic rewrites**: word-level PolynomialRTL / BV-SMT / frontier sweeping run automatically; pass `proof_script_path` (isolated LCF Python kernel `k`) or `strategy` for deep algebraic leaps.
   - **Sequential rewrites**: `check_rtl_rewrite` discharges `SEQ_TRANS` against the anchored baseline with Reset-NI propagation and mints a chained `SeqCertificate` **transitively proving equivalence against the original netlist**.
   - Immediately `export_artifact` each strictly cheaper `status="proved"` candidate.
4. **Zero redundant post-export checks**: `check_rtl` and `check_rtl_rewrite` ALREADY execute full Yosys elaboration, `iverilog -g2012` compilation + 5,000-cycle co-simulation (for sequential), unbounded formal equivalence against the original netlist, and exact `rtl_cost_audit` in one call. Once `export_artifact` writes your final proved RTL, **finish immediately** — NEVER re-run `check_rtl`, `audit_rtl_cost`, `iverilog`, `yosys`, or `sha256sum` afterwards!

---

## 3. Non-Negotiable Soundness, Isolation & Reporting Rules

- **Only `status="proved"` establishes equivalence.** Never report `candidate`, `observed`, `sim_only`, `pending`, `unknown`, `seq_check_cone`, or ad-hoc simulation as a whole-design proof — always certify the final delivered RTL through NetX (`check_rtl`, `check_rtl_rewrite`, or proved `recover_rtl`) and materialize via `export_artifact`.
- **Self-contained analysis only.** Never look up external reference implementations or public benchmarks; analyze only the provided netlist with local and NetX tools.
- **Final response must include**:
  1. Output file path & exact `artifact_sha256`
  2. Circuit kind (`combinational` / `sequential`), verification verdict (`proved` / `unknown` / `refuted`), proof method/engine, and NetX `evidence_id`
  3. RTL `candidate_cost`, original denominator cost (`original_gate_count` / `orig_total_cost`), and `reduction_pct` (noting whether `<= 30%` / `>= 70%` passed)
  4. Any unresolved outputs or caveats if not `proved`.
