---
name: netx
description: >-
  Neuro-symbolic combinational gate-level RTL reverse engineering, formal equivalence verification,
  and RTL cost simplification using the NetX MCP server.
  Use whenever the user asks to recover/decompile/reverse-engineer a combinational gate-level netlist (.v or .aig)
  into compact behavioral Verilog ("帮我恢复这个网表", "反编译网表", "recover RTL", "reverse engineer netlist"),
  formally verify equivalence between two combinational Verilog modules ("验证等价性", "CEC", "check equivalence"),
  or simplify / cut operator cost of RTL while preserving formal equivalence ("化简 RTL", "降低算子成本").
---

# NetX — Combinational Gate-Level Reverse Engineering & Verification Skill

You have access to the **NetX MCP server** (`netx`). Even on a one-sentence request (e.g. *"帮我恢复这个网表 `design.v`"*, *"Verify `a.v` vs `b.v`"*), run the proof-backed workflow below autonomously.

## 1. Quick Intent Router

| User Request | Start With |
| :--- | :--- |
| Recover / decompile a combinational gate-level `.v` or `.aig` netlist | `open_target(path=..., task="reverse")` → `recover_rtl(session_id)` |
| Verify two combinational Verilog files are equivalent | `open_target(path=<ref.v>, task="reverse")` → `check_rtl(session_id, verilog_path=<cand.v>)` |
| Simplify an already-verified RTL to lower operator cost | `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, verilog_path=...)` |

---

## 2. Reverse RTL Recovery Playbook (4 Steps)

### Step 2.1 — Open & Run Bounded Portfolio Probe
1. Call `open_target(path=<absolute_netlist_path>, task="reverse")` (set `structural_view=True` for `.aig`; defaults to `300s` timeout). Never pass behavioral Verilog (`generate`/`always`) to `open_target` — to compare behavioral RTL against a proved baseline, always use `check_rtl_rewrite`.
   - Read `session_id`, ports/widths, `gates`, `gate_histogram`, `max_depth`, and `recommended_timeouts`.
2. Immediately run the bounded automatic baseline probe:
   `recover_rtl(session_id)` *(defaults to `mode="portfolio"`, `timeout=90s`, `background=False`)*.
   - **If `status="proved"` and `quality_accepted=True`** (cost `<= 30%` of original primitive gates): immediately materialize to the requested output path via:
     `export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>)`
     You now have a protected proved baseline on disk. Immediately inspect `rtl_cost_audit` (operator breakdown and cost hotspots) and proceed to Step 2.4 to minimize absolute operator cost within the refinement budget (at most 3 optimization attempts); do **not** stop early solely because the percentage reduction looks high (`>= 99%`) when substantial absolute operator cost remains (e.g., wide bitwise logic, unrolled/repeated expressions, redundant mux/case branches, or higher-level arithmetic/word simplifications).
   - **If `status="proved"` with `quality_warning` (cost > 30%)**: protect that baseline and simplify iteratively via `check_rtl_rewrite`.
   - **If `status="unknown"`**: do **NOT** blindly re-run `recover_rtl` with huge timeouts — move immediately to Step 2.2.

### Step 2.2 — White-Box Analysis & Semantic-First RTL Authoring
When `recover_rtl` does not prove a complete low-cost baseline, analyze the netlist locally (Python / Yosys / shell) to recover the **true high-level word-level or microarchitectural semantics** (never emit a flat gate copy):
- **RTL operator cost model** (ICCAD 2022 Appendix A/B, 70% reduction denominator = original primitive gate count):
  - Bitwise `&`, `|`, `^`, `~^`, `~` cost **their output bit width** (a 128-bit `&` costs 128).
  - Word/arithmetic/comparison/shift/logical/reduction ops (`+`, `-`, unary `-`, `*`, `/`, `%`, `**`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `<<`, `>>`, `<<<`, `>>>`, `!`, `&&`, `||`, reduction `&`/`|`/`^`/`~&`/`~|`/`~^`), `?:`, `if`, bit/part-select (`x[i]`, `x[hi:lo]`), and primitive gates each cost **1** regardless of width; `case` costs **2 per case item**; concatenation `{e1, ..., ek}` costs `k` (replication expands `N` times); wires/constants cost **0**.
  - Elaborated `for`/`generate` loops, Verilog `function` calls, and submodule instances are **expanded and charged per occurrence** (check true elaborated cost with `audit_rtl_cost` / `rtl_cost_audit`).
  - **Supported system functions**: only `$signed`, `$unsigned`, `$clog2`, `$bits`, `$size`, `$left`, `$right`, `$low`, and `$high` are permitted in closed combinational RTL. Express popcount / Hamming-weight / majority logic with an explicit Verilog `for`-loop or adder tree rather than `$countones` (excluded by the ICCAD'22 operator-cost rules).
- **White-box analysis tips (especially for `>5k`-gate anonymous netlists)**:
  - Compute per-node input-support bitmasks and fanouts to find **support-restricted boundaries** (narrow control/index signals crossing into wide datapaths — revealing decoders, mux trees, or coefficient/LUT tables) and repeated datapath stages (carry chains, CSA/adder trees, partial-product arrays, barrel shifters).
  - Keep temporary analysis scripts in a scratch directory (e.g. `/tmp/netx-scratch/` or `.recovery/`) and write candidate RTL to disk so you pass `verilog_path` instead of copying large Verilog inline.

### Step 2.3 — Structure-Aware Formal Verification
You authored the candidate RTL and know its high-level structure best. Before calling `check_rtl`, choose the verification route that matches how your RTL relates to the original netlist rather than blindly running monolithic CEC on a hard multi-stage circuit:

1. **Choose the proof route from your RTL's high-level structure**:
   - **Direct `check_rtl(session_id, verilog_path=<cand.v>)`**: best when your RTL is single-stage arithmetic/polynomial, combinational control logic, small/medium, or structurally close to the gate netlist. NetX runs synthesis checks, CEX replay, multi-density simulation, source-RTL operator cost audit, auto-SCA (with effective bit-width cutting), `cec`/`dcec`, and auto-frontier in one call.
   - **Proactive compositional `cuts` (with optional `spec` / `invariant`)**: when your RTL is a **multi-stage nonlinear or deep arithmetic pipeline** whose intermediate word boundaries split the global obligation into tractable sub-proofs, pass `strategy={"schema": "netx.proof_strategy.v1", "cuts": [...]}` upfront instead of waiting for a monolithic timeout. Always declare explicit `inputs` on independent cuts so NetX can prove each DAG wave in parallel; when cutting a nonlinear sub-block whose outputs carry algebraic bit correlations (e.g. parity/carry invariants) exploited by downstream logic, either place the cut at the sealed downstream bus (zero leaked primary inputs) or supply an Assume-Guarantee `invariant` predicate on the cut.
   - **Proactive control cofactor `split`**: when your RTL dispatches on a **narrow control/mode/opcode field** (`<= 8..10` bits) into distinct datapaths whose individual cases simplify cleanly, pass `strategy={"schema": "netx.proof_strategy.v1", "split": {"controls": [...]}}` upfront.
   - **Structural-alignment bridge (`check_rtl` → `check_rtl_rewrite`, or `strategy.bridge`)**: when your most compact behavioral RTL is **structurally or algorithmically far** from the original netlist, prove a structurally aligned intermediate RTL against the netlist first, then prove the compact refactored RTL against that proved baseline via `check_rtl_rewrite` (transitivity).
   See [references/strategy-guide.md](references/strategy-guide.md) for declarative `strategy` schemas and proof-decomposition principles.

2. **Execution discipline**:
   - Open **one** `open_target` session per target netlist and reuse its `session_id` across all calls — never open duplicate sessions or launch overlapping heavy `check_rtl` jobs on the same target (always call `cancel_job` before launching a replacement job).
   - Omit timeout arguments by default so `check_rtl` auto-applies `recommended_timeouts`, and keep **`background=False`** so fast proofs return immediately in the same call.
   - Only call `audit_rtl_cost` alone when comparing draft costs, or `check_rtl(..., sim_only=True)` during rapid multi-iteration debugging where you expect functional mismatches.
   - If a long proof detaches and returns `status="pending"` with a `job_id`, call `poll_job(job_id=..., wait_seconds=45)` until completion (returns immediately when done — never poll in 1-second loops), or `cancel_job(job_id=...)` to abort a dead-end proof.

3. **Diagnose failures & enforce the failure circuit-breaker**:
   - **`status="refuted"`**: inspect `fault_localization` (minimal care-bit CEX + suspect RTL lines) and fix locally.
   - **`status="unknown"`**: combine your understanding of the RTL's internal stages/controls with `timeout_telemetry` (proved outputs, cut frontier, bit cliff, splitter hints) to refine your `cuts`/`split`/`bridge`/`proof` strategy rather than blindly retrying monolithic CEC with larger timeouts.
   - **Failure circuit-breaker (2-strike rule)**: if `check_rtl` or `check_rtl_rewrite` returns `unknown` **twice** on the same candidate architecture/proof route, do **NOT** keep retrying minor tweaks or treat ad-hoc bash proof scripts as your final verdict. Immediately switch proof paradigm (e.g., structurally aligned intermediate RTL + `cuts` omitting fragile manual `original_nets`, `strategy.split`, or cross-algorithmic LCF `proof_script_path` / `strategy.proof`), or—if you already have a NetX-proved baseline on disk—stop cleanly and deliver the best already-proved artifact.

### Step 2.4 — Free Exploration & Low-Cost Final Certification (Max 3 Rewrite Attempts)
1. **Anchor first**: as soon as you have a `status="proved"` baseline, immediately materialize it BEFORE any further optimization:
   `export_artifact(session_id, evidence_id, artifact_sha256, path=<target_file>)`
   *(With `protect_proved=True` default, `export_artifact` refuses to overwrite an existing proved file with an unproved or higher-cost candidate.)*
2. **Explore freely locally (do NOT certify intermediate dead ends)**:
   - Inspect per-operator hotspots and any `optimization_hint` from `rtl_cost_audit` (or `audit_rtl_cost`). **Stop early on diminishing returns**: skip unnecessary optimization rounds if the proved baseline is already at or near its structural minimum (e.g. cost `<= 5`, a single irreducible word expression, or an irreducible linear reduction over wide inputs). Never spend heavy reasoning or multi-step LCF proof effort chasing marginal savings (`< 10%` relative cost drop or `< 10` operators saved); only invest a refinement attempt when `audit_rtl_cost` on a local draft confirms a substantial structural drop (`>= 15%` or a paradigm shift).
   - Whenever substantial absolute operator cost remains—such as wide bitwise logic, flat per-output `?:`/`&&`/`concat` control forests, or unrolled `O(W)` bit-by-bit/digit-by-digit loops—**freely use your own local Python / simulation / Z3 scripts and `audit_rtl_cost`** to compare at least two structural formulations locally (e.g., flat dataflow vs. shared `always @(*)` `if`/`case` control trees, or `O(W)` iteration vs. `O(log W)` / quadratically converging / closed-form word-level algorithms).
   - **Aim for paradigm jumps, not micro-tweaks**: do **not** waste refinement attempts on constant-factor refactorings of the same unrolled `O(W)` loop or partial per-bus cleanups when a higher-level control tree (`if`/`case`) or `O(log W)` word-level formulation using `*`/`/`/`%`/shifts can drop absolute cost dramatically in one shot. Only count NetX-proved (`status="proved"`) baseline/refinements as verified checkpoints, iterate locally until you have your lowest-cost candidate, then certify the winning leap directly via `check_rtl_rewrite` (at most **3 optimization attempts** total).
   - *(Local scripts and ad-hoc Z3 are for fast exploration only—NEVER the final verification verdict.)*
3. **One-shot formal certification via `check_rtl_rewrite`**:
   `check_rtl_rewrite(session_id, evidence_id=<proved_id>, artifact_sha256=<proved_sha>, verilog_path=<best.v>, proof_script_path=<optional>, strategy=<optional>)`
   - **Automatic control-flow refactoring (`refactor_control=True`)**: if `optimization_hint` reports a deterministic control-flow refactoring saving on flat `concat`/`?:`/`&&`/`||` control RTL, call `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, refactor_control=True)` (no `verilog` needed) to lift it into certified latch-free `always @* if/else` blocks in one step.
   - **Automatic word-level path (no strategy/script)**: `check_rtl_rewrite` runs word-level `PolynomialRTL`, multi-solver BV-SMT (`bitwuzla`/`z3`/`cvc5`), and automatic word-level frontier sweeping **BEFORE** AIG bit-blasting, followed by auto-SCA and the full CEC/frontier/SIMD portfolio.
   - **Cross-algorithmic LCF Python kernel (`proof_script_path="proof.py"`, preferred for deep algorithmic rewrites)**: when replacing an unrolled iterative structure with a compact word-level or faster-converging algorithm using wide `*`/`/`/`%`, write a standard Python proof script using NetX's pre-injected isolated LCF kernel handle `k` (`k.ports()`, `k.signals()`, `k.width()`, `k.define()`, `k.signed()`, `k.bv()`, `k.eval()`, `k.math()`). You write normal Python loops, helpers, and `print()` diagnostics—while NetX enforces full TCB soundness on real Yosys Stage-1 RTLIL + Z3 (`QF_BV`/`QF_NRA`), checks non-overflow and nonzero-divisor obligations automatically, returns exact per-step counterexamples on failure without bit-blasting wide operators, and compiles a pure static replayable trace into `witnesses.json`. *(Declarative JSON `strategy.proof` / `cuts` / `split` / `bridge` remain supported too; see [references/strategy-guide.md](references/strategy-guide.md).)*
   - Immediately `export_artifact` each strictly cheaper `status="proved"` candidate so the best verified RTL is always safely on disk. Stop cleanly after at most 3 refinement attempts (or earlier if already near-minimal or after hitting the 2-strike circuit-breaker).

---

## 3. Non-Negotiable Soundness, Isolation & Reporting Rules

- **Only `status="proved"` establishes equivalence.** Never report `candidate`, `observed`, `sim_only`, `pending`, `unknown`, or custom simulation as proved, and never rely on ad-hoc shell scripts as your final verification verdict — always certify the final delivered RTL through NetX (`check_rtl` or `check_rtl_rewrite`, `status="proved"`) and materialize via `export_artifact`.
- **Self-contained analysis only.** Never look up external reference implementations or public benchmarks; analyze only the provided netlist with local and NetX tools.
- **Final response must include**:
  1. Output file path & exact `artifact_sha256`
  2. Verification verdict (`proved` / `unknown` / `refuted`), proof method, and NetX `evidence_id`
  3. RTL operator `candidate_cost`, original primitive gate count, and `reduction_pct` (noting whether `<= 30%` / `>= 70%` passed)
  4. Any unresolved outputs or caveats if not `proved`.
