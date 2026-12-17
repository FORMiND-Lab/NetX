# NetX Benchmarks (`v2.0.0`: Combinational + Sequential)

Controlled evaluations comparing **NetX** against external and raw-EDA baselines across both **combinational** (50 circuits × 2 models × 3 arms = 300 runs) and **sequential** (`bench_seq40` 38 solvable industrial circuits × 2 arms + `LOCA-19` 19 circuits × 3 arms = 133 runs on `GPT-6.2-Astra`) gate-level netlist reverse-engineering suites.

## Part I — Combinational Benchmarks (`ICCAD'22` + `EPFL`, 300 Runs)

---

## Evaluation Protocol

- **Circuits (50 total, initial combined cost = `1,114,296`)**:
  - **ICCAD'22 (`test01`–`test30`, 30 circuits)**: 35 to 91,584 primitive gates.
  - **EPFL Anonymized (`epfl_01`–`epfl_20`, 20 circuits)**: 347 to 420,641 primitive gates from the EPFL Combinational Benchmark Suite with original circuit names anonymized in agent inputs.
- **Fairness & Scoring Alignment**:
  - To ensure a strictly fair comparison, all three arms use **unified prompts** (stating the exact same ICCAD'22 Problem A Appendix A/B elaborated operator-cost rules and bounded 3-round post-pass refinement cap) and **unified cost accounting** (in RTLREX's isolated runtime copy, `RTL_cost_calculator.py` is aligned to the exact same `pyslang 11.0.0` elaborated operator-cost formula used by NetX and the final grader, without modifying any of RTLREX's recovery, sampling, or verification algorithms; all official RTLREX hash-bound strict proof certificates such as `&cec`, `dcec`, `verified_boolean_polynomial`, `embedded_word`, and `composition.py` chains are recognized as `certify_proof`).
- **Arms (3 per circuit per model)**:
  - **NetX (`v1.2.0`)**: NetX MCP server + [`skills/netx/SKILL.md`](../../skills/netx/SKILL.md) with native whole-artifact formal certification, word-level SMT/frontier & isolated LCF Python kernel (`lcf-python-kernel`), deterministic AST control-flow refactoring (`refactor_control=True`), content-addressed verification caches, and SQLite evidence ledger.
  - **RTLREX**: External LLM-guided RTL reverse-engineering skill + MCP baseline from [wuqian-tang/RTLREX](https://github.com/wuqian-tang/RTLREX) (Wuqian Tang, Fangzhou Liu, Ruijie Wang, TingTing Hwang, Bei Yu, and Chun-Yao Wang, *"RTLREX: LLM-Guided Framework for Exact High-Level RTL Recovery"*, [arXiv:2611.10798](https://arxiv.org/abs/2611.10798)).
  - **Bare**: Direct shell access to the same local EDA binaries (`yosys`, `yosys-abc`, `arisca`, `bitwuzla`, `z3`, `python3`) under the exact same requirements and scoring rules.
- **Models, Harness & Budgets**:
  - `GPT-6.2-Astra` and `DeepSeek-V4.1-Flash` via identical Codex CLI harness (`reasoning_effort=high`, memory disabled, isolated `workspace-write` sandbox, no reading outside workspace/skill, 0 infrastructure errors across all 300 runs).
  - **Time & concurrency caps**: hard **`3,600 s` (1 hour)** wall-clock budget per circuit across all 3 arms (`1,800 s` single-tool timeout cap), `NETX_MAX_CONCURRENT_PROOFS=2` per NetX session, with `4`-way to `8`-way cross-circuit scheduling on the 384-thread server.
  - **Save-first & bounded refinement (identical across all 3 arms)**: agents must verify whole-module combinational equivalence before saving `recovered.v` (simulation alone never suffices), immediately checkpoint their first verified RTL, and only overwrite with a strictly verified candidate of strictly lower operator cost. After saving the first verified passing RTL (`≥ 70%` cost reduction), agents are capped at **at most 3 optimization attempts** to further cut cost (stopping earlier if already near-minimal).
- **Acceptance, Cost Scoring & Proof Tiers**:
  - Passing requires both formally proved whole-module combinational equivalence (preserving exact module name, port order, names, directions, and widths) and **`≥ 70%` operator cost reduction** (`cost(recovered.v) ≤ 0.30 × primitive_gate_count(top_primitive.v)`), scored directly on the unoptimized Verilog AST (`pyslang 11.0.0`, ICCAD'22 Problem A Appendix A/B): word/arithmetic/comparison/shift/logical/reduction ops, `?:`, `if`, bit/part-selects, and primitive gates cost `1`; bitwise `&`/`|`/`^`/`~^`/`~` cost their output bit-width; concatenation `{e1, ..., ek}` costs `k` (replication expands `N` times); `case` costs `2` per item; elaborated `for`/`generate` loops, functions, and submodule instances are expanded and charged per occurrence.
  - **`certify_proof`**: Native trusted certification binding `original_sha256` to `artifact_sha256` in NetX's SQLite ledger (or RTLREX's official hash-bound proof certificates).
  - **`bash_proof`**: Externally audited whole-module CLI equivalence proof (after rejecting vacuous/partial proofs; see [Soundness Audit](#soundness-audit)).
  - **`unproved` / `timeout` / `<70%`**: Receives `0%` reduction credit and retains its original netlist `orig_cost` in `Total Cost` totals.
- **Token Accounting**: Exact per-run counts read from rollout logs (including timed-out runs). `True Unc` measures cache-invariant unique context (eliminating server-side KV-cache routing misses). Effective billed tokens are defined as `Eff·MTok = (1.0 × True Unc + 0.1 × Cached In + 4.0 × Output) / 10^6`. Verified cost-reduction efficiency divides `Σ(Verified Red%)` across accepted runs by total suite tokens.

### Evaluation Prompts

Both **NetX** and **RTLREX** receive the **byte-identical** prompt below (`timeout = 3600`):

```text
Recover compact, synthesizable, combinational high-level Verilog RTL for `top_primitive.v` in the current working directory, and save the final verified RTL to `recovered.v`.

Hard requirements:
1. Preserve the exact module name `top`, port list order, port names, directions, packed ranges, and widths of `top_primitive.v`.
2. Pure combinational, synthesizable Verilog only (no latches, registers, delays, black boxes, or lookup tables enumerating the input space).
3. Strictly verify combinational equivalence against `top_primitive.v` before accepting any candidate (random simulation alone is never sufficient).
4. As soon as you obtain a strictly verified equivalent RTL, immediately write/update `recovered.v` BEFORE doing any further optimization (and only overwrite `recovered.v` with a strictly verified candidate of strictly lower operator cost, so your best verified RTL is always safely on disk even if time runs out).
5. Achieve at least 70% operator cost reduction relative to `top_primitive.v` with clean high-level behavioral RTL (avoid trivial gate-by-gate copies). Operator cost is scored directly on the unoptimized Verilog AST (ICCAD 2022 Appendix A/B, without synthesis): arithmetic/comparison/shift/logical/reduction ops, `?:`, `if`, bit/part-select (`x[i]`, `x[a:b]`), and primitive gates each cost 1; bitwise `&`/`|`/`^`/`~^`/`~` cost their output bit-width; concatenation `{e1,...,ek}` costs `k` (and replication expands `N` times); `case` costs 2 per case item; elaborated `for`/`generate` loops, function calls, and submodule instances are expanded and charged per occurrence; the 70% threshold is `cost(recovered.v) <= 0.30 * primitive_gate_count(top_primitive.v)`. After saving your first strictly verified passing RTL (>=70% reduction) to `recovered.v`, you may make at most 3 optimization attempts to seek a strictly lower operator cost; stop cleanly after at most 3 refinement attempts (or earlier if cost is already near-minimal).
6. Use your installed skill and tools in the current working directory. Do NOT read or search files outside the current working directory or your installed skill directory.
7. Total wall-clock budget for this task is 3600 seconds. Leave margin and ensure your best verified RTL is already saved at `recovered.v` before finishing.
```

The **Bare** arm receives the identical prompt with Requirement 6 replaced by direct CLI tool availability (no skill or MCP server):

```text
6. Work in the current working directory using the standard EDA, verification, and scripting tools available on PATH: `yosys`, `yosys-abc`, `abc`, `arisca`, `amulet`, `iverilog`, `vvp`, `verilator`, `yosys-smtbmc`, `eqy`, `aigtoaig`, `z3`, `bitwuzla`, `cvc5`, `g++`, and `python3` (with `numpy`, `sympy`, `z3`, `scipy`, `pysat`, `networkx`, `pyslang`). Do NOT read or search files outside the current working directory.
```

### Hardware & Software Environment

All 300 runs across all three arms (**NetX**, **RTLREX**, **Bare**) were executed on the same CPU-only Linux server using identical local EDA binaries:

| Component | Benchmark Environment |
| :--- | :--- |
| **OS & Architecture** | `Debian GNU/Linux 12 (bookworm)`, Linux `6.1`, `x86_64` |
| **CPU** | `2 × AMD EPYC 9Y24` (192 physical cores / 384 logical threads, CPU-only, no local GPU) |
| **Memory** | `1.5 TiB` RAM |
| **EDA & SMT Toolchain** | `Yosys 0.68+206`, `ABC 1.01`, `Arisca`, `Bitwuzla`, `Z3 5.1.0`, `g++ 12.2.0` (C++17) |
| **Python Runtime** | `Python 3.12.14`, `pyslang 11.0.0`, `python-sat`, `mcp 1.30.0` |
| **NetX MCP Concurrency** | `NETX_MAX_CONCURRENT_PROOFS=2` per circuit session |

> **Reproducing on laptops / smaller workstations**:
> - Reported `Med. Time` includes both **remote LLM API round-trip latency** and **local EDA solver execution**.
> - Core EDA passes (`Yosys`, `ABC`, `Arisca`, `Bitwuzla`, `Z3`) are single-threaded per invocation, so small-to-medium circuits (`< 50k` gates) exhibit broadly comparable local verification times on modern x86 or Apple Silicon laptops.
> - Parallel cut-DAG waves, CEC portfolios, and NetX's 21–32-bit C++17 `std::thread` SIMD exhaustive simulator (default `min(64, max(4, ncpu // 4))` threads, overridable via `NETX_OMP_EPS_THREADS`) scale with available CPU cores — up to 64 threads on the benchmark server vs. 4–8 threads on a typical laptop.
> - Consequently, large EPFL circuits (such as 420k-gate `hyp` or 32-bit `log2`) will take noticeably longer wall-clock time on 8–16-core laptops (e.g., several minutes cold-cache on macOS arm64), while **formal proof soundness (`0` false proofs) and verified RTL operator costs remain identical**.

---

## Total RTL Cost vs. Cumulative Output Tokens

Starting from the unoptimized 50-circuit total cost (`1,114,296`), each curve traces remaining total RTL cost as cumulative output tokens across all 50 circuits increase under a sweeping per-circuit output-token cap $B$:

$$
\text{Cumulative Output Tokens}(B) = \sum_{i=1}^{50} \min(\text{out}_i,\, B)
$$

<p align="center">
  <img src="../figures/benchmarks/cost-vs-tokens.png" alt="Total RTL Cost vs Cumulative Output Tokens across 50 circuits" width="900" />
</p>

- **GPT-6.2-Astra**: NetX achieves **100% native certification (`50/50`)** vs. `32/50` for RTLREX and `0/50` for Bare while achieving the **lowest total RTL cost (`9,284`** vs. `12,002` RTLREX **−22.6%** and `21,316` Bare **−56.4%** — including `mem_ctrl` `5,512` vs. `7,673` RTLREX / `13,404` Bare, `sqrt` `60` vs. `450`, `log2` `16` vs. `237`, `sin` `23` vs. `53`, and native-certified `hyp` `57`) AND the **fewest cumulative output tokens of all three arms (`403.4k`** vs. `413.1k` Bare **−2.3%** and `506.2k` RTLREX **−20.3%**).
- **DeepSeek-V4.1-Flash**: NetX cuts remaining fallback cost to **`593k`** in **`2.38M`** output tokens — **−31.0% lower final cost** than RTLREX (`860k` in `3.32M` output tokens) and **−26.3% lower** than Bare (`805k` in `4.12M` output tokens), with **−28.4% / −42.3%** fewer output tokens.

---

## Cumulative Solved Circuits vs. Output Token Budget (Cactus Plot)

Number of circuits formally solved (`≥ 70%` reduction) within a per-circuit output token budget (log scale). Horizontal dashed guide marks 25/50 (50% of the benchmark).

<p align="center">
  <img src="../figures/benchmarks/cactus-tokens.png" alt="Cumulative Solved Circuits vs Output Token Budget" width="900" />
</p>

- **GPT-6.2-Astra**: NetX solves 25/50 circuits within **`3.3k`** output tokens/circuit (vs. `4.0k` RTLREX and `4.7k` Bare) and stays ahead across the `1k`–`50k` budget range while maintaining **100% native certification (`50/50`)**.
- **DeepSeek-V4.1-Flash**: NetX solves 25/50 within **`10.7k`** output tokens/circuit (**3.4× fewer** than RTLREX `36.6k` and **7.2× fewer** than Bare `77.5k`) and finishes at **`45/50`** (`44/50` native-certified) vs. `37/50` (`36/50` certified) RTLREX and `31/50` (`0/50` certified) Bare.

---

## Aggregate Results & Token Efficiency

### All 50 Circuits (ICCAD'22 30 + EPFL 20)

| Model | Arm | Cert / Any Pass | Avg Verified Red% | Total Cost *(fallback)* | Med. Time | Output Tok | True Unc | Total Tok | Red% / Eff·MTok | Red% / MTok | Red% / 10k Out | MTok / Pass |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **GPT-6.2-Astra** | **NetX** | **50 / 50** | **97.6%** | **9,284** | **115.1s** | **403.4k** | 2.12M | 45.8M | 605.9 | 106.6 | **121.0** | 0.92M |
| GPT-6.2-Astra | RTLREX | 32 / 50 | **97.6%** | 12,002 | 130.1s | 506.2k | 2.72M | 52.9M | 502.4 | 92.2 | 96.5 | 1.06M |
| GPT-6.2-Astra | Bare | 0 / 50 | 97.1% | 21,316 | 140.1s | 413.1k | **2.03M** | **39.6M** | **656.7** | **122.6** | 117.6 | **0.79M** |
| **DeepSeek-V4.1-Flash** | **NetX** | **44 / 45** | **87.2%** | **593k** | **109.7s** | **2.38M** | **6.83M** | **335.5M** | **89.1** | **13.0** | **18.3** | **7.46M** |
| DeepSeek-V4.1-Flash | RTLREX | 36 / 37 | 71.6% | 860k | 463.0s | 3.32M | 9.57M | 599.1M | 43.9 | 6.0 | 10.8 | 16.19M |
| DeepSeek-V4.1-Flash | Bare | 0 / 31 | 60.2% | 805k | 783.5s | 4.12M | 10.30M | 678.9M | 32.3 | 4.4 | 7.3 | 21.90M |

**Combined across both models (100 runs per arm, 300 total)**:
- **Native `certify_proof` pass rate (`≥ 70%`)**: NetX **`94/100` (94%)** vs. RTLREX `68/100` (68%, **+26 pp**) vs. Bare `0/100` (0%).
- **Head-to-head vs. RTLREX** (pass beats fail; lower cost wins on ties): **`38W / 54T / 8L`** under strict `certify_proof` (`23W / 25T / 2L` on Astra, `15W / 29T / 6L` on DeepSeek) and **`26W / 63T / 11L`** under relaxed `certify_proof + bash_proof` (`11W / 34T / 5L` on Astra, `15W / 29T / 6L` on DeepSeek).
- **Total suite runtime & tokens (100 runs)**: NetX averages **`444.2s`** (`−43.3%` vs. RTLREX `782.8s`, `−44.5%` vs. Bare `800.9s`), uses **`381.3M`** total tokens (`−41.5%` vs. RTLREX `652.0M`, `−46.9%` vs. Bare `718.5M`), **`2.78M`** output tokens (`−27.3%` vs. RTLREX `3.83M`, `−38.7%` vs. Bare `4.54M`), and **`8.94M`** True Uncached Input tokens (`−27.3%` vs. RTLREX `12.30M`, `−27.5%` vs. Bare `12.33M`).

### Suite Breakdown

| Suite | Model | Arm | Cert / Any Pass | Total Cost *(fallback)* | Med. Time | Total Tok | Red% / Eff·MTok | Red% / MTok | Red% / 10k Out |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **ICCAD'22 (30)** | **GPT-6.2-Astra** | **NetX** | **30 / 30** | **490** | **80.1s** | **11.1M** | **1,225.5** | **267.2** | **340.1** |
| ICCAD'22 (30) | GPT-6.2-Astra | RTLREX | 21 / 30 | 499 | 80.5s | 16.5M | 855.5 | 178.9 | 213.4 |
| ICCAD'22 (30) | GPT-6.2-Astra | Bare | 0 / 30 | 498 | 107.2s | 15.3M | 919.1 | 193.0 | 186.7 |
| **ICCAD'22 (30)** | **DeepSeek-V4.1-Flash** | **NetX** | **29 / 29** | **18,065** | **66.4s** | **55.6M** | **299.8** | **51.3** | **55.2** |
| ICCAD'22 (30) | DeepSeek-V4.1-Flash | RTLREX | 23 / 24 | 158k | 247.3s | 257.9M | 67.2 | 9.1 | 18.0 |
| ICCAD'22 (30) | DeepSeek-V4.1-Flash | Bare | 0 / 19 | 195k | 687.9s | 377.7M | 36.0 | 4.9 | 8.6 |
| **EPFL (20)** | **GPT-6.2-Astra** | **NetX** | **20 / 20** | **8,794** | 308.4s | 34.7M | 340.9 | 55.4 | 60.8 |
| EPFL (20) | GPT-6.2-Astra | RTLREX | 11 / 20 | 11,503 | 349.9s | 36.4M | 307.5 | 52.9 | 52.4 |
| EPFL (20) | GPT-6.2-Astra | Bare | 0 / 20 | 20,818 | **194.9s** | **24.3M** | **454.8** | **78.3** | **74.6** |
| **EPFL (20)** | **DeepSeek-V4.1-Flash** | **NetX** | **15 / 16** | **575k** | **521.5s** | **279.9M** | **38.2** | **5.4** | **8.1** |
| EPFL (20) | DeepSeek-V4.1-Flash | RTLREX | 13 / 13 | 702k | 1,401.2s | 341.3M | 26.3 | 3.6 | 6.1 |
| EPFL (20) | DeepSeek-V4.1-Flash | Bare | 0 / 12 | 610k | 1,540.4s | 301.2M | 27.6 | 3.8 | 5.9 |

*On `ICCAD'22 (30)`, NetX beats both RTLREX and Bare on **every single metric** across both models — 0 cost losses (`5W / 25T / 0L` on GPT-6.2-Astra with `−32.7%` total tokens and `−37.3%` output tokens vs. RTLREX, and `9W / 21T / 0L` on DeepSeek-V4.1-Flash with `4.6×` fewer total tokens and `3.7×` faster median latency). On `EPFL (20)`, NetX beats RTLREX on **every single metric** across both models — on GPT-6.2-Astra: `20/20` vs. `11/20` native certification, **`−23.6%` lower total cost** (`8,794` vs. `11,503` RTLREX and `20,818` Bare, including `mem_ctrl` `5,512` vs. `7,673` / `13,404`, `sqrt` `60` vs. `450`, `log2` `16` vs. `237`, `sin` `23` vs. `53`, and native-certified `hyp` `57`), faster median latency (`308.4s` vs. `349.9s`), and higher token efficiency across every token metric; on DeepSeek-V4.1-Flash: `15/16` vs. `13/13` RTLREX / `0/12` Bare, `−18.0%` lower cost, `2.7×` faster median latency, and `+45%` higher `Red% / Eff·MTok`.*

---

## Per-Circuit Matrix (All 300 Runs)

Every tile displays the verified Appendix A/B operator cost (or failure status) with no subset filtering.

<p align="center">
  <img src="../figures/benchmarks/circuit-matrix-300.png" alt="Per-Circuit RTL Cost and Proof Status across all 300 runs" width="960" />
</p>

---

## Soundness Audit

Independent trajectory and random-vector simulation auditing across all 300 runs verified **0 false proofs in NetX (`0 / 100` runs across both models)**, while uncovering **13 non-sound proof claims** in `DeepSeek-V4.1-Flash (Bare)` and **6 unproved claims** in `DeepSeek-V4.1-Flash (RTLREX)` (`test04`, `test10`, `test22`, `test24`, `test26`, `epfl_10`), which were reclassified as `unproved`:

| Failure Class | Count (Bare Flash) | Mechanism | Examples |
| :--- | :---: | :--- | :--- |
| **Yosys 0-Assert Vacuous SAT** | 5 | Ran `miter -equiv -flatten ...; sat -verify -prove-asserts` without `-make_assert`, producing 0 `$assert` cells and a vacuous `SUCCESS!` | `test04` (**63/64 random vectors mismatched**; wrong sign in `out2` and wrong formula in `out3`), `test06`, `test24`, `test26`, `epfl_19` |
| **ABC Sequential Self-CEC** | 4 | Ran `read_aiger gold.aig; read_aiger gate.aig; cec` where the second load overwrites the first, proving `gate == gate` in `0.00s` | `test10`, `test21`, `test26`, `test30` |
| **Partial Output-Bit Proofs** | 4 | Proved only a subset of output cones before stopping, while stdout logs still printed `Networks are equivalent` | `test09` (5/41 bits), `test22`, `epfl_10` (29/128 bits), `epfl_01` (18/64 bits) |

NetX prevents all three failure modes architecturally: the untrusted LLM never constructs the verification miter or writes its own acceptance command; `check_rtl` and `check_rtl_rewrite` always lower or elaborate the full module in an isolated worker, certify every primary output against the immutable original netlist snapshot (or compile LCF kernel steps into a zero-Python static replayable trace in `witnesses.json`), and fail closed on solver `unknown` or timeout.

---

## Part II — Sequential Benchmarks (`bench_seq40` 38 Circuits + `LOCA-19` 19 Circuits, 133 Runs)

Controlled evaluation on **`GPT-6.2-Astra`** (`reasoning=high`, isolated `bwrap` + `workspace-write` sandbox, exact `rollout-*.jsonl` token accounting with 0 omissions) across two complementary sequential gate-level netlist suites:

- **`bench_seq40` (38 solvable industrial circuits, `OrigCost = 306,152`, 2 arms: `NetX` vs. `Bare`)**: 5 difficulty tiers (T1 control/UART/arbiters through T4/T5 RISC-V CPU cores `Ibex`/`Hazard3`/`PicoRV32`/`SERV`, AXI/PCIe DMA, `CVFPU` FMA, retimed dividers, and blinded perturbed cores; excluding the 2 provably unsolvable benchmark anomalies `T3_07_dana_sha3` and `T4_01_cpu_pipe`).
- **`LOCA-19` (19 anonymized circuits, `OrigCost = 17,747`, 3 arms: `NetX v2.0.0` vs. `LOCA` vs. `Bare`)**: ITC'99 (`b01`–`b13`), `updown`, `fifo16x8`, `sasc`, `simple_spi`, `serv`, `systemcdes`, `ss_pcm`, `usb_phy`, `sockit_owm`, and `spi`, comparing unified **NetX `v2.0.0` MCP + Skill** against our faithful reproduction of **LOCA** (*Efe et al., arXiv:2611.25324*) and **Bare** raw EDA under identical `GPT-6.2-Astra (high)` and host LCF verification.
- **Unified Acceptance (`H`)**: Formal unbounded 1-reset-cycle sequential equivalence + `5,000`-cycle 2-state co-simulation **AND** hardened Route B `SeqRTLCost = C_ops + C_state <= 30% * (N_comb_gates + N_ffs)` (`>= 70.0%` reduction). Non-passing circuits retain `OrigCost` in fallback Total RTL Cost curves.

### Sequential Total RTL Cost vs. Cumulative Output Tokens

<p align="center">
  <img src="../figures/benchmarks/cost-vs-tokens-seq.png" alt="Sequential Total RTL Cost vs Cumulative Output Tokens across bench_seq40 (38) and LOCA-19 (19)" width="900" />
</p>

### Sequential Solved Circuits vs. Output Token Budget (Cactus Plot)

<p align="center">
  <img src="../figures/benchmarks/cactus-tokens-seq.png" alt="Sequential Solved Circuits vs Output Token Budget across bench_seq40 (38) and LOCA-19 (19)" width="900" />
</p>

### Sequential Aggregate Results (`GPT-6.2-Astra`, `reasoning=high`)

| Suite (`OrigCost`) | Arm | Native Cert | Strict `H` (`≥70%`) | Total Cost *(H fallback)* | All-Equiv Cost | 50%-Solved Out Budget | Output Tok | Total Tok | Mutual-`H` Cost | Total Wall |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`bench_seq40` (38, `306,152`)** | **NetX** | **38 / 38** | **38 / 38 (100.0%)** | **27,544 (−91.0%, −80.0% vs Bare)** | — | **16.6k (2.17×)** | **706.7k (−27.0%)** | **130.45M (−36.5%)** | **14,685 (−50.5%, 23/1/1)** | **23,331s (−3.4%)** |
| `bench_seq40` (38, `306,152`) | Bare | 0 / 38 | 25 / 38 (65.8%) | 137,835 (−55.0%) | — | 36.0k | 968.6k | 205.36M | 29,648 *(25)* | 24,156s |
| **`LOCA-19` (19, `17,747`)** | **NetX (`v2.0.0`)** | **19 / 19** | **19 / 19 (100.0%)** | **2,335 (−86.8%, −57.3% vs Bare)** | **2,335 (−86.8%)** | 4.9k *(5.1× vs LOCA)* | 108.4k *(−88.9% vs LOCA)* | **6.12M (−26.6% vs Bare)** | **1,143 (−4.5% vs Bare)** | **2,497s (−20.9% vs Bare)** |
| `LOCA-19` (19, `17,747`) | LOCA | 0 / 19 | 17 / 19 (89.5%) | 5,433 (−69.4%) | 2,646 (−85.1%) | 24.9k | 973.4k | 40.93M | 1,156 *(17)* | 32,504s |
| `LOCA-19` (19, `17,747`) | Bare | 0 / 19 | 17 / 19 (89.5%) | 5,474 (−69.2%) | 2,557 (−85.6%) | **4.3k** | **106.4k** | 8.34M | 1,197 *(17)* | 3,157s |

*On `LOCA-19`, both `LOCA` and `Bare` stop below the `70%` `SeqRTLCost` bar on the two hardest circuits (`serv`: `62.2%` LOCA / `65.8%` Bare; `systemcdes`: `66.8%` LOCA / `69.5%` Bare), whereas unified **NetX `v2.0.0` MCP** natively certifies **19/19 (100.0%)** and clears both (`serv` `457/1,539 = −70.3%`; `systemcdes` `735/2,738 = −73.2%`) — cutting **total tokens by −26.6% vs. Bare (`6.12M` vs. `8.34M`) and −85.0% (`6.7×`) vs. LOCA (`40.93M`)**, cutting **wall time by −20.9% vs. Bare (`2,497s` vs. `3,157s`) and −92.3% (`13.0×`) vs. LOCA (`32,504s`)**, and even across the 17 mutual-`H` circuits beating Bare on **every single metric** (`−4.5%` cost `1,143` vs. `1,197`, `−12.5%` output tokens `72.4k` vs. `82.7k`, `−45.7%` total tokens `3.88M` vs. `7.15M`, and `−33.8%` wall time `1,703s` vs. `2,572s`).*

---

## References

- Wuqian Tang, Fangzhou Liu, Ruijie Wang, TingTing Hwang, Bei Yu, and Chun-Yao Wang, *"RTLREX: LLM-Guided Framework for Exact High-Level RTL Recovery"*, [arXiv:2611.10798](https://arxiv.org/abs/2611.10798), code: [github.com/wuqian-tang/RTLREX](https://github.com/wuqian-tang/RTLREX).
- M. Efe et al., *"Verified Netlist-to-RTL Recovery with LLM Agents"* (LOCA), [arXiv:2611.25324](https://arxiv.org/abs/2611.25324).
- EPFL Integrated Systems Laboratory, [*The EPFL Combinational Benchmark Suite*](https://github.com/lsils/benchmarks).
- IEEE/ACM ICCAD 2022 CAD Contest Problem A: *Gate-Level Netlist Reverse Engineering*.
