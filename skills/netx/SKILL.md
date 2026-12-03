---
name: netx
description: >-
  Neuro-symbolic gate-level RTL reverse engineering, combinational equivalence verification,
  RTL cost simplification, and functional ECO patch synthesis using the NetX MCP server.
  Use whenever the user asks to recover/decompile/reverse-engineer a gate-level netlist (.v or .aig)
  into compact behavioral Verilog ("帮我恢复这个网表", "反编译网表", "recover RTL", "reverse engineer netlist"),
  formally verify equivalence between two combinational Verilog modules ("验证等价性", "CEC", "check equivalence"),
  simplify or cut operator cost of RTL while preserving proof ("化简 RTL", "降低算子成本"),
  or synthesize/improve a functional ECO patch ("生成 ECO 补丁", "netlist repair", "ICCAD ECO").
---

# NetX — Gate-Level Reverse Engineering, Verification & ECO Skill

You have access to the **NetX MCP server** (`netx`). Even on a one-sentence request (e.g. *"帮我恢复这个网表 `design.v`"*, *"Verify `a.v` vs `b.v`"*, *"Fix `G1.v` to match `R2.v`"*), run the proof-backed workflow below autonomously.

## 1. Quick Intent Router

| User Request | Start With |
| :--- | :--- |
| Recover / decompile a gate-level `.v` or `.aig` netlist | `open_target(path=..., task="reverse")` → `recover_rtl(session_id)` |
| Verify two combinational Verilog files are equivalent | `open_target(path=<ref.v>, task="reverse")` → `check_rtl(session_id, verilog_path=<cand.v>)` |
| Simplify an already-verified RTL to lower operator cost | `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, verilog_path=...)` |
| Repair `G1.v` (old `R1.v`) to match golden `R2.v` | `open_target(path=G1, task="eco", old_spec=R1, golden=R2)` → `solve_eco(session_id)` |
| Weighted patch `F.v` to match `G.v` with `weight.txt` | `open_target(path=F, task="eco-weighted", golden=G, weights=W)` → `solve_eco(session_id)` |

---

## 2. Reverse RTL Recovery Playbook (4 Steps)

### Step 2.1 — Open & Run Bounded Portfolio Probe
1. Call `open_target(path=<absolute_netlist_path>, task="reverse")` (set `structural_view=True` for `.aig`).
   - Read `session_id`, ports/widths, `gates`, `gate_histogram`, `max_depth`, and `recommended_timeouts`.
2. Immediately run the bounded automatic baseline probe:
   `recover_rtl(session_id)` *(defaults to `mode="portfolio"`, `timeout=90s`, `background=False`)*.
   - **If `status="proved"` and `quality_accepted=True`** (cost `<= 30%` of original primitive gates): immediately materialize to the requested output path via:
     `export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>)`
     You now have a protected proved baseline on disk. If `rtl_cost_audit` shows meaningful room to cut operator cost further and time permits, proceed to Step 2.4 (at most 3 optimization attempts); if the candidate already achieves `>= 99%` reduction or is a clean low-cost expression with no obvious redundant operators, finish cleanly rather than spending minutes in shell exploration chasing minor 1–2 operator tweaks.
   - **If `status="proved"` with `quality_warning` (cost > 30%)**: protect that baseline and simplify iteratively via `check_rtl_rewrite`.
   - **If `status="unknown"`**: do **NOT** blindly re-run `recover_rtl` with huge timeouts — move immediately to Step 2.2.

### Step 2.2 — White-Box Analysis & Semantic-First RTL Authoring
When `recover_rtl` does not prove a complete low-cost baseline, analyze the netlist locally (Python / Yosys / shell) to recover the **true high-level word-level or microarchitectural semantics** (never emit a flat gate copy):
- **Appendix A/B cost rules** (70% reduction denominator = original primitive gate count):
  - Bitwise `&`, `|`, `^`, `~`, `~&`, `~|`, `~^` cost **their bit width** (a 128-bit `&` costs 128).
  - Word operators `+`, `-`, `*`, `/`, `%`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `<<`, `>>`, `?:` cost **1 regardless of width**.
  - Concatenation `{a, b, ...}` costs operand count; bit/slice select `x[hi:lo]` costs 1; wires/constants cost 0.
- **White-box analysis tips (especially for `>5k`-gate anonymous netlists)**:
  - Compute per-node input-support bitmasks and fanouts to find **support-restricted boundaries** (narrow control/index signals crossing into wide datapaths — revealing decoders, mux trees, or coefficient/LUT tables) and repeated datapath stages (carry chains, CSA/adder trees, partial-product arrays, barrel shifters).
  - Keep temporary analysis scripts in a scratch directory (e.g. `/tmp/netx-scratch/` or `.recovery/`) and write candidate RTL to disk so you pass `verilog_path` instead of copying large Verilog inline.

### Step 2.3 — Structure-Aware Formal Verification
You authored the candidate RTL and know its high-level structure best. Before calling `check_rtl`, choose the verification route that matches how your RTL relates to the original netlist rather than blindly running monolithic CEC on a hard multi-stage circuit:

1. **Choose the proof route from your RTL's high-level structure**:
   - **Direct `check_rtl(session_id, verilog_path=<cand.v>)`**: best when your RTL is single-stage arithmetic/polynomial, combinational control logic, small/medium, or structurally close to the gate netlist. NetX runs synthesis checks, CEX replay, multi-density simulation, official Appendix A/B cost audit, auto-SCA (with effective bit-width cutting), `cec`/`dcec`, and auto-frontier in one call.
   - **Proactive compositional `cuts` (with optional `spec` / `invariant`)**: when your RTL is a **multi-stage nonlinear or deep arithmetic pipeline** whose intermediate word boundaries split the global obligation into tractable sub-proofs, pass `strategy={"schema": "netx.proof_strategy.v1", "cuts": [...]}` upfront instead of waiting for a monolithic timeout. Always declare explicit `inputs` on independent cuts so NetX can prove each DAG wave in parallel; when cutting a nonlinear sub-block whose outputs carry algebraic bit correlations (e.g. parity/carry invariants) exploited by downstream logic, either place the cut at the sealed downstream bus (zero leaked primary inputs) or supply an Assume-Guarantee `invariant` predicate on the cut.
   - **Proactive control cofactor `split`**: when your RTL dispatches on a **narrow control/mode/opcode field** (`<= 8..10` bits) into distinct datapaths whose individual cases simplify cleanly, pass `strategy={"schema": "netx.proof_strategy.v1", "split": {"controls": [...]}}` upfront.
   - **Structural-alignment bridge (`check_rtl` → `check_rtl_rewrite`, or `strategy.bridge`)**: when your most compact behavioral RTL is **structurally or algorithmically far** from the original netlist, prove a structurally aligned intermediate RTL against the netlist first, then prove the compact refactored RTL against that proved baseline via `check_rtl_rewrite` (transitivity).
   See [references/strategy-guide.md](references/strategy-guide.md) for declarative `strategy` schemas and proof-decomposition principles.

2. **Execution discipline**:
   - Omit timeout arguments by default so `check_rtl` auto-applies `recommended_timeouts`, and keep **`background=False`** so fast proofs return immediately in the same call.
   - Only call `audit_rtl_cost` alone when comparing draft costs, or `check_rtl(..., sim_only=True)` during rapid multi-iteration debugging where you expect functional mismatches.
   - If a long proof detaches and returns `status="pending"` with a `job_id`, call `poll_job(job_id=..., wait_seconds=45)` until completion (returns immediately when done — never poll in 1-second loops), or `cancel_job(job_id=...)` to abort a dead-end proof.

3. **Diagnose failures with both semantic knowledge and tool feedback**:
   - **`status="refuted"`**: inspect `fault_localization` (minimal care-bit CEX + suspect RTL lines) and fix locally.
   - **`status="unknown"`**: combine your understanding of the RTL's internal stages/controls with `timeout_telemetry` (proved outputs, cut frontier, bit cliff, splitter hints) to refine your `cuts`/`split`/`bridge` strategy rather than blindly retrying monolithic CEC with larger timeouts.

### Step 2.4 — Bounded Cost Minimization (Max 3 Attempts) & Protected Delivery
1. As soon as you have a `status="proved"` candidate, immediately materialize it BEFORE any further optimization:
   `export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>)`
   *(With `protect_proved=True` default, `export_artifact` refuses to overwrite an existing proved file with an unproved or higher-cost candidate.)*
2. After saving your first strictly proved passing baseline (`<= 30%` cost), inspect the per-operator cost breakdown from `rtl_cost_audit` (or `audit_rtl_cost`). If meaningful cost reduction is still possible and time permits, run **at most 3 optimization attempts** via:
   `check_rtl_rewrite(session_id, evidence_id=<proved_id>, artifact_sha256=<proved_sha>, verilog_path=<simpler.v>)`
   Immediately `export_artifact` each strictly cheaper proved artifact so the best verified RTL is always safely on disk. Stop cleanly after at most 3 refinement attempts (or earlier if cost is already near-minimal).

---

## 3. Functional & Weighted ECO Workflow

1. Open the ECO session:
   - **ICCAD 2021 functional ECO**: `open_target(path=<G1.v>, task="eco", old_spec=<R1.v>, golden=<R2.v>)`
   - **ICCAD 2017 weighted ECO**: `open_target(path=<F.v>, task="eco-weighted", golden=<G.v>, weights=<weight.txt>)`
2. Run `solve_eco(session_id, budget_s=160)` (defaults to `strategy="guided"` for `eco`, `"sequential"` for `eco-weighted`).
3. Verify `status="proved"` / `cec="equiv"`, then export via `export_artifact(session_id, evidence_id, artifact_sha256, path=<patch_file>)`.

---

## 4. Non-Negotiable Soundness, Isolation & Reporting Rules

- **Only `status="proved"` establishes equivalence.** Never report `candidate`, `observed`, `sim_only`, `pending`, `unknown`, or custom simulation as proved, and never rely on ad-hoc shell scripts as your final verification verdict — always certify the final delivered RTL through NetX (`check_rtl` or `check_rtl_rewrite`, `status="proved"`) and materialize via `export_artifact`.
- **Self-contained analysis only.** Never look up external reference implementations or public benchmarks; analyze only the provided netlist with local and NetX tools.
- **Final response must include**:
  1. Output file path & exact `artifact_sha256`
  2. Verification verdict (`proved` / `unknown` / `refuted`), proof method, and NetX `evidence_id`
  3. Appendix A/B `candidate_cost`, original primitive gate count, and `reduction_pct` (noting whether `<= 30%` / `>= 70%` passed)
  4. Any unresolved outputs or caveats if not `proved`.
