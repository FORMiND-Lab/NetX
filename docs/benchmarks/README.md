# NetX Benchmarks

Controlled 300-run evaluation comparing **NetX**, [**RTLREX**](https://github.com/wuqian-tang/RTLREX) ([Tang et al., arXiv:2611.10798](https://arxiv.org/abs/2611.10798)), and a **Bare** raw-EDA baseline across 50 combinational gate-level reverse-engineering circuits and two coding-agent models.

---

## Evaluation Protocol

- **Circuits (50 total, initial combined cost = `1,114,296`)**:
  - **ICCAD'22 (`test01`–`test30`, 30 circuits)**: 35 to 91,584 primitive gates.
  - **EPFL Anonymized (`epfl_01`–`epfl_20`, 20 circuits)**: 347 to 420,641 primitive gates from the EPFL Combinational Benchmark Suite with original circuit names anonymized in agent inputs.
- **Arms (3 per circuit per model)**:
  - **NetX**: NetX MCP server + [`skills/netx/SKILL.md`](../../skills/netx/SKILL.md) with native whole-artifact formal certification and SQLite evidence ledger.
  - **RTLREX**: External LLM-guided RTL reverse-engineering skill + MCP baseline from [wuqian-tang/RTLREX](https://github.com/wuqian-tang/RTLREX) (Wuqian Tang, Fangzhou Liu, Ruijie Wang, TingTing Hwang, Bei Yu, and Chun-Yao Wang, *"RTLREX: LLM-Guided Framework for Exact High-Level RTL Recovery"*, [arXiv:2611.10798](https://arxiv.org/abs/2611.10798)).
  - **Bare**: Direct shell access to the same local EDA binaries (`yosys`, `yosys-abc`, `arisca`, `bitwuzla`, `python3`) with identical ICCAD 2022 Problem A operator-cost scoring rules (Appendix A/B) in the prompt.
- **Models & Harness**: `GPT-6.2-Astra` and `DeepSeek-V4.1-Flash` via identical Codex CLI harness (`reasoning_effort=high`, `3,600s` per-circuit wall-clock cap, isolated workspace, 0 infrastructure errors across all 300 runs).
- **Acceptance & Proof Tiers**:
  - Passing requires both formally proved whole-module combinational equivalence and `pyslang`-scored ICCAD'22 Appendix A/B operator cost reduction `≥ 70%`.
  - **`certify_proof`**: Native trusted certification binding `original_sha256` to `artifact_sha256` in the SQLite ledger.
  - **`bash_proof`**: Externally audited whole-module CLI equivalence proof (after rejecting vacuous/partial proofs; see [Soundness Audit](#soundness-audit)).
  - **`unproved` / `timeout` / `<70%`**: Receives `0%` reduction credit and retains its original netlist `orig_cost` in `Total Cost` totals.
- **Token Accounting**: Exact per-run counts read from rollout logs (including timed-out runs). `True Unc` measures cache-invariant unique context (eliminating server-side KV-cache routing misses). Effective billed tokens are defined as `Eff·MTok = (1.0 × True Unc + 0.1 × Cached In + 4.0 × Output) / 10^6`. Verified cost-reduction efficiency divides `Σ(Verified Red%)` across accepted runs by total suite tokens.

---

## Total RTL Cost vs. Cumulative Output Tokens

Starting from the unoptimized 50-circuit total cost (`1,114,296`), each curve traces remaining total RTL cost as cumulative output tokens across all 50 circuits increase under a sweeping per-circuit cap $B$ ($\sum_i \min(\text{out}_i, B)$).

<p align="center">
  <img src="../figures/benchmarks/cost-vs-tokens.png" alt="Total RTL Cost vs Cumulative Output Tokens across 50 circuits" width="900" />
</p>

- **GPT-6.2-Astra**: NetX reaches the lowest final cost (`15,730`, **−26.2%** vs Bare `21,316` and **−42.3%** vs RTLREX `27,248`) while spending the fewest cumulative output tokens (`338k` vs `413k` Bare and `456k` RTLREX).
- **DeepSeek-V4.1-Flash**: NetX cuts remaining cost to `636k` in `1.99M` output tokens—roughly half the output tokens of RTLREX (`3.96M → 802k`) and Bare (`4.12M → 805k`) with `166k+` lower final cost.

---

## Cumulative Solved Circuits vs. Output Token Budget (Cactus Plot)

Number of circuits formally solved (`≥ 70%` reduction) within a per-circuit output token budget (log scale). Horizontal dashed guide marks 25/50 (50% of the benchmark).

<p align="center">
  <img src="../figures/benchmarks/cactus-tokens.png" alt="Cumulative Solved Circuits vs Output Token Budget" width="900" />
</p>

- **GPT-6.2-Astra**: NetX solves 25/50 circuits within `3.2k` output tokens/circuit (vs `4.1k` RTLREX and `4.7k` Bare) and stays ahead across the `1k`–`30k` core budget range while maintaining 100% native certification (`50/50`).
- **DeepSeek-V4.1-Flash**: NetX solves 25/50 within `8.9k` output tokens/circuit (vs `40.1k` RTLREX and `77.5k` Bare) and finishes at `43/50` native-certified vs `38/50` RTLREX and `31/50` Bare.

---

## Aggregate Results & Token Efficiency

### All 50 Circuits (ICCAD'22 30 + EPFL 20)

| Model | Arm | Cert / Any Pass | Avg Verified Red% | Total Cost *(fallback)* | Med. Time | Output Tok | True Unc | Total Tok | Red% / Eff·MTok | Red% / MTok | Red% / 10k Out | MTok / Pass |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **GPT-6.2-Astra** | **NetX** | **50 / 50** | **97.3%** | **15,730** | 115.8s | **337.6k** | **2.00M** | 42.8M | **657.9** | 113.6 | **144.1** | 0.86M |
| GPT-6.2-Astra | RTLREX | 35 / 49 | 94.7% | 27,248 | 96.6s | 456.3k | 2.66M | 62.1M | 456.0 | 76.2 | 103.8 | 1.27M |
| GPT-6.2-Astra | Bare | 0 / 50 | 97.1% | 21,316 | 140.1s | 413.1k | 2.03M | 39.6M | 656.7 | 122.6 | 117.6 | 0.79M |
| **DeepSeek-V4.1-Flash** | **NetX** | **43 / 43** | **84.0%** | **636k** | **83.9s** | **1.99M** | **5.58M** | **278.9M** | **103.2** | **15.1** | **21.1** | **6.49M** |
| DeepSeek-V4.1-Flash | RTLREX | 33 / 38 | 73.0% | 802k | 510.5s | 3.96M | 10.97M | 718.9M | 37.6 | 5.1 | 9.2 | 18.92M |
| DeepSeek-V4.1-Flash | Bare | 0 / 31 | 60.2% | 805k | 783.5s | 4.12M | 10.30M | 678.9M | 32.3 | 4.4 | 7.3 | 21.90M |

### Suite Breakdown

| Suite | Model | Arm | Cert / Any Pass | Med. Time | Total Tok | Red% / Eff·MTok | Red% / MTok | Red% / 10k Out |
| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| **ICCAD'22 (30)** | **GPT-6.2-Astra** | **NetX** | **30 / 30** | **80.1s** | **11.9M** | **1,109.6** | **248.7** | **218.5** |
| ICCAD'22 (30) | GPT-6.2-Astra | RTLREX | 23 / 30 | 80.3s | 23.2M | 681.3 | 127.0 | 172.3 |
| ICCAD'22 (30) | GPT-6.2-Astra | Bare | 0 / 30 | 107.2s | 15.3M | 919.1 | 193.0 | 186.7 |
| **ICCAD'22 (30)** | **DeepSeek-V4.1-Flash** | **NetX** | **29 / 29** | **62.5s** | **50.0M** | **324.4** | **57.1** | **60.3** |
| ICCAD'22 (30) | DeepSeek-V4.1-Flash | RTLREX | 22 / 26 | 412.6s | 284.2M | 64.9 | 9.0 | 16.3 |
| ICCAD'22 (30) | DeepSeek-V4.1-Flash | Bare | 0 / 19 | 687.9s | 377.7M | 36.0 | 4.9 | 8.6 |
| **EPFL (20)** | **GPT-6.2-Astra** | **NetX** | **20 / 20** | 203.6s | 30.9M | 403.5 | 61.7 | **94.4** |
| EPFL (20) | GPT-6.2-Astra | RTLREX | 12 / 19 | 204.5s | 38.8M | 294.7 | 45.9 | 62.6 |
| EPFL (20) | GPT-6.2-Astra | Bare | 0 / 20 | 194.9s | 24.3M | 454.8 | 78.3 | 74.6 |
| **EPFL (20)** | **DeepSeek-V4.1-Flash** | **NetX** | **14 / 14** | **489.2s** | **228.9M** | **42.1** | **5.9** | **8.9** |
| EPFL (20) | DeepSeek-V4.1-Flash | RTLREX | 11 / 12 | 1,642.0s | 434.6M | 18.9 | 2.5 | 4.6 |
| EPFL (20) | DeepSeek-V4.1-Flash | Bare | 0 / 12 | 1,540.4s | 301.2M | 27.6 | 3.8 | 5.9 |

*On `GPT-6.2-Astra` EPFL, excluding the single outlier `epfl_18 (mem_ctrl)` where NetX invested `14.96M` cached tokens to drive Appendix A/B cost down from `13,404` (Bare) to `8,570` (−36%), NetX uses 10.5% fewer total tokens than Bare across the remaining 49 circuits (`27.87M` vs `31.12M`).*

---

## Per-Circuit Matrix (All 300 Runs)

Every tile displays the verified Appendix A/B operator cost (or failure status) with no subset filtering.

<p align="center">
  <img src="../figures/benchmarks/circuit-matrix-300.png" alt="Per-Circuit RTL Cost and Proof Status across all 300 runs" width="960" />
</p>

---

## Soundness Audit

Independent trajectory and random-vector simulation auditing across all 300 runs verified **0 false proofs in NetX (`0 / 100` runs across both models)**, while uncovering **13 non-sound proof claims** in `DeepSeek-V4.1-Flash (Bare)` (and 3 in `DeepSeek-V4.1-Flash (RTLREX)`), which were reclassified as `unproved`:

| Failure Class | Count (Bare Flash) | Mechanism | Examples |
| :--- | :---: | :--- | :--- |
| **Yosys 0-Assert Vacuous SAT** | 5 | Ran `miter -equiv -flatten ...; sat -verify -prove-asserts` without `-make_assert`, producing 0 `$assert` cells and a vacuous `SUCCESS!` | `test04` (**63/64 random vectors mismatched**; wrong sign in `out2` and wrong formula in `out3`), `test06`, `test24`, `test26`, `epfl_19` |
| **ABC Sequential Self-CEC** | 4 | Ran `read_aiger gold.aig; read_aiger gate.aig; cec` where the second load overwrites the first, proving `gate == gate` in `0.00s` | `test10`, `test21`, `test26`, `test30` |
| **Partial Output-Bit Proofs** | 4 | Proved only a subset of output cones before stopping, while stdout logs still printed `Networks are equivalent` | `test09` (5/41 bits), `test22`, `epfl_10` (29/128 bits), `epfl_01` (18/64 bits) |

NetX prevents all three failure modes architecturally: the untrusted LLM never constructs the verification miter or writes its own acceptance command; `check_rtl` and `check_rtl_rewrite` always lower the full module in an isolated worker, certify every primary output against the immutable original netlist snapshot, and fail closed on solver `unknown` or timeout.

---

## References

- Wuqian Tang, Fangzhou Liu, Ruijie Wang, TingTing Hwang, Bei Yu, and Chun-Yao Wang, *"RTLREX: LLM-Guided Framework for Exact High-Level RTL Recovery"*, [arXiv:2611.10798](https://arxiv.org/abs/2611.10798), code: [github.com/wuqian-tang/RTLREX](https://github.com/wuqian-tang/RTLREX).
- EPFL Integrated Systems Laboratory, [*The EPFL Combinational Benchmark Suite*](https://github.com/lsils/benchmarks).
- IEEE/ACM ICCAD 2022 CAD Contest Problem A: *Gate-Level Netlist Reverse Engineering*.
