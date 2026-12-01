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

You have access to the **NetX MCP server** (`netx`). Even when the user gives a **one-sentence request** (e.g. *"帮我恢复这个网表 `design.v`"*, *"Verify `a.v` vs `b.v`"*, *"Fix `G1.v` to match `R2.v`"*), run the complete, proof-backed workflow below autonomously.

## 1. Quick Intent Router

| User Request | Mode | Start With |
| :--- | :--- | :--- |
| Recover / decompile a gate-level `.v` or `.aig` netlist | **Reverse RTL** (§2) | `open_target(path=<netlist>, task="reverse")` (set `structural_view=True` for `.aig`) |
| Verify two combinational Verilog files are equivalent | **Equivalence Check** (§2.4) | `open_target(path=<ref.v>, task="reverse")` → `check_rtl(session_id, verilog_path=<cand.v>)` |
| Simplify an already-verified RTL to lower operator cost | **Cost Reduction** (§2.5) | `audit_rtl_cost` → `check_rtl_rewrite` |
| Repair `G1.v` (old `R1.v`) to match golden `R2.v` | **Functional ECO** (§3) | `open_target(path=G1, task="eco", old_spec=R1, golden=R2)` |
| Weighted patch `F.v` to match `G.v` with `weight.txt` | **Weighted ECO** (§3) | `open_target(path=F, task="eco-weighted", golden=G, weights=W)` |

If any NetX call fails due to missing binaries (`yosys`, `yosys-abc`, `arisca`), call `check_environment()` first to diagnose and report exact remediation (`bash scripts/install.sh`).

---

## 2. Reverse RTL Recovery Playbook (One-Sentence Request Ready)

### Step 2.1 — Open & Inspect Budgets
1. Call `open_target(path=<absolute_netlist_path>, task="reverse")`.
2. Record `session_id`, original module ports/widths, original primitive gate count, and **`overview.recommended_timeouts`** (`abc_timeout`, `arithmetic_timeout`, `outer_timeout`, `cold_first_call_extra_s`).
3. If the target has `<= 50k` gates and looks like standard arithmetic or control idioms, you may run a short baseline probe with `recover_rtl(session_id, mode="idioms", timeout=120)` or `recover_rtl(session_id, mode="portfolio", timeout=120)` first. If it returns `status="proved"` with `quality_accepted=True`, you already have a verified baseline; otherwise move promptly to structural analysis rather than increasing `recover_rtl` budgets.

### Step 2.2 — Semantic-First Goal, Structural Analysis & Appendix A/B Cost Rules
Do **NOT** emit a flat gate-level copy or a monolithic bit-packed encoding of the whole circuit just because it is easy to prove — always aim to recover the **true high-level word-level or microarchitectural semantics** first (note: when a circuit's genuine hardware architecture combines compact lookup/coefficient tables with word-level arithmetic, shifter, or control stages, representing that table + word-level datapath cleanly is valid high-level RTL if it meets the cost threshold):
- **Quality target**: Appendix A/B source-operator cost **`<= 30%`** of original primitive gate count (`>= 70%` reduction), preserving exact top module name `top` and exact original port names/widths (closed two-state combinational Verilog; no latches, `x`/`z`, combinational loops, preprocessor directives, or black boxes).
- **Exact Appendix A/B pricing**:
  - **Bitwise operators** (`&`, `|`, `^`, `~`, `~&`, `~|`, `~^`) are charged **by their bit width** (a 128-bit `&` costs 128!).
  - **Word-level operators** (`+`, `-`, `*`, `/`, `%`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `<<`, `>>`, `?:`) cost **1 regardless of bit width**!
  - Concatenation `{a, b, ...}` costs its operand count; bit/slice selection `x[hi:lo]` costs 1; wire declarations and constants cost 0.
- **Structural + behavioral analysis (especially for `>5k` gate netlists)**:
  - Derive behavior strictly from the netlist itself rather than assuming semantics from filenames or guessing closed-form formulas from top-level I/O samples alone.
  - Combine **white-box graph analysis** with **internal-bus simulation** and NetX `invoke` ops (`cone`, `frontier`, `simulate`, `fit_linear`, `propose_shifted_hierarchy`): compute per-node input-support bitmasks and fanouts, locate **support-restricted boundaries** (nodes driven by narrow control/index subsets whose fanouts cross into wider datapaths — exposing decoders, selects, or lookup/coefficient tables), identify high-fanout hubs and repeated datapath structures (carry chains, XOR/adder trees, partial-product/MAC arrays, barrel shifters), and fit word-level operations on intermediate buses stage by stage.
  - Keep temporary analysis/simulation scripts in a scratch directory (e.g. `/tmp/netx-scratch/`) rather than beside the user's netlist; only write the deliverable RTL to the target directory.

### Step 2.3 — Fast Pre-Proof Loop (Zero Token Waste)
Write your candidate RTL to a file on disk (e.g. `recovered_candidate.v`) and pass **`verilog_path`** instead of copying large Verilog inline:
1. **Cost audit (<0.5s warm)**: `audit_rtl_cost(session_id, verilog_path=...)`
   - Check `passes_reduction_threshold`, `remaining_cost_to_cut`, `quality_warning`, and `top_cost_lines` hotspots.
   - If cost exceeds 30%, refactor the hottest lines to word-level ops before spending time on formal proofs.
2. **Fast screen (`sim_only=True`)**: `check_rtl(session_id, verilog_path=..., sim_only=True)`
   - Checks strict two-state combinational synthesis legality, port interface, CEX-bank replay, multi-density simulation, and fault localization.
   - If `status="refuted"`, inspect **`fault_localization`** (minimal care-bit CEX cube + suspect RTL line numbers) and fix locally.
   - **NEVER treat `sim_only=True` (`status="candidate"`) or custom simulation scripts as a proof!**

### Step 2.4 — Formal Proof & Declarative Proof Strategies
1. Call `check_rtl(session_id, verilog_path=...)` (with `sim_only=False`).
   - Omit timeout parameters to automatically use `overview.recommended_timeouts`, OR set explicit values at least as large as `recommended_timeouts`.
   - **Never abandon a candidate or conclude NetX cannot prove it after an under-budgeted call** (watch `budget_warning`; wide 128×128 arithmetic SCA cuts routinely need 15–60s).
2. If `check_rtl` returns `status="unknown"`:
   - Inspect **`timeout_telemetry`** (`proved_outputs`, cross-AIG matched cut frontier, bit cliff, XOR density, lookahead splitters, dependency priority).
   - Propose an untrusted declarative **`strategy`** (`cuts`, `split`, or `bridge`) rather than blindly retrying monolithic CEC! Read [references/strategy-guide.md](references/strategy-guide.md) for exact schemas and worked recipes (wide arithmetic `spec` cuts, Assume-Guarantee `invariant` cuts, control-word `split`, and transitive `bridge`).

### Step 2.5 — Iterative Simplification & Safe Delivery
1. As soon as you obtain a `status="proved"` candidate, **protect it** (save its exact file + record its `evidence_id` and `artifact_sha256`).
2. If `quality_warning` indicates cost > 30% (or you want an even cleaner RTL), simplify iteratively and verify against the proved baseline with:
   `check_rtl_rewrite(session_id, evidence_id=<proved_id>, artifact_sha256=<proved_sha>, verilog_path=<new_file>)`
3. **NEVER overwrite the final proved RTL file with an unproved or higher-cost candidate.** If a rewrite returns `unknown` or `refuted`, keep the last proved version.
4. Save the final proved file (using `export_artifact` if enabled, or writing/keeping the verified file at the user's requested output path).

---

## 3. Functional ECO Workflow

1. Open the ECO session:
   - **ICCAD 2021 style**: `open_target(path=<G1.v>, task="eco", old_spec=<R1.v>, golden=<R2.v>)`
   - **ICCAD 2017 weighted style**: `open_target(path=<F.v>, task="eco-weighted", golden=<G.v>, weights=<weight.txt>)`
2. Discover available ECO operations with `operations(session_id, summary=True)` (e.g. `solve`, `propose_patch`, `combine`, `improve_patch`).
3. Run bounded search (`invoke(session_id, "solve", {"strategy": "guided", "budget_s": 160}, timeout=240)` for `eco`, or `strategy="sequential"` for `eco-weighted`), verify `cec == "equiv"` / `status == "proved"`, then optionally call `improve_patch` with the proved `evidence_id` and `artifact_sha256` to minimize patch cost.

---

## 4. Non-Negotiable Soundness, Isolation & Reporting Rules

- **Only `status="proved"` establishes equivalence.** Never report `candidate`, `observed`, `sim_only`, `unknown`, or a custom Python/C simulation script as formally proved.
- **Self-contained analysis only.** Never use web search, web fetch, or `curl`/`git` to look up or download external reference implementations or public benchmarks — analyze only the provided netlist with local and NetX tools (protecting both evaluation integrity and proprietary designs).
- **Final response must include**:
  1. Output file path & exact `artifact_sha256`
  2. Verification verdict (`proved` / `unknown` / `refuted`), proof method, and NetX `evidence_id`
  3. Appendix A/B `candidate_cost`, original primitive gate count, and `reduction_pct` (noting whether `<=30%` / `>=70%` threshold passed)
  4. Any remaining caveats or unresolved outputs if not `proved`.
