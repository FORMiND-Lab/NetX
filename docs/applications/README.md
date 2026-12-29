# NetX Downstream Application Experiments

Controlled evaluations of standardized downstream hardware workflows built on top of **NetX**'s gate-level netlist reverse-engineering and formal verification infrastructure. For core combinational (`ICCAD'22` + `EPFL`, 300 runs) and sequential (`Seq-38` + `LOCA-19`, 133 runs) RTL-recovery benchmarks, see [`docs/benchmarks/README.md`](../benchmarks/README.md).

---

## Part I — Hardware Trojan Detection & Localization (`ICCAD 2025 Problem A`)

Flattened post-synthesis gate-level netlists erase module hierarchy, bus intent, and behavioral control flow — making hardware Trojan auditing challenging for both supervised graph-learning detectors (high false-positive rates on complex clean datapaths, coarse gate-level localization) and raw LLM+EDA agents (verbose ad-hoc netlist parsing, gate-name loss through synthesis tools, and boundary false positives such as output alias buffers).

NetX extends its MCP server with a **zero-name-loss hardware security auditing workflow** (`audit_netlist`, `audit_cone`, `audit_batch`, `audit_equiv`, `audit_trigger_witness`, and `audit_export_gates`; see [`skills/netx/references/trojan-audit-guide.md`](../../skills/netx/references/trojan-audit-guide.md)):

- **Zero-name-loss structural indexing**: Preserves every original Verilog gate instance name (`g*`) and bit-level wire across Yosys/ABC lowering, eliminating redundant netlist scraping and cleanly stripping shared/output-alias boundary gates.
- **0-token structural triage & batch probing**: Summarizes register groups, counters, LFSR/FSM feedback SCCs, and isolated cones without flooding the LLM context window.
- **Formal cone-level equivalence certification**: Discharges candidate host and Trojan sub-circuit equations directly against original DFF data pins and primary outputs via ABC CEC / SAT before exporting exact Trojan gate sets.

<p align="center">
  <a href="../demo/trojan.html">
    <img src="../figures/applications/trojan-demo-showcase.png" alt="NetX Hardware Trojan Discovery and Backward Gate-Node Tracing on ICCAD 2025 Problem A design22: 0-token structural triage over 401 gates, ABC CEC formal proof of Trojan2 (0xAA->0x55 force_reset) and Host injection g10, and backward BFS gate-node tracing across a Yosys+Graphviz IEEE schematic to exact 33/33 gates with shared_fanout=0" width="920" />
  </a>
</p>

> **Interactive Walkthrough**: Open [`docs/demo/trojan.html`](../demo/trojan.html) to step through how NetX **discovers a Hardware Trojan inside a 401-gate flattened netlist (`ICCAD'25 design22`) and traces backward to exact gate nodes**: (1) 0-token `audit_netlist` triage across 4 register groups & 3 wide comparators (`n114`/`n200` ruled benign, `n361` flagged), (2) `ABC CEC` trigger & Host reset-hijack proof (`g10: n245 = n1 | n6`) with live `0xAA → Clk ↑ → 0x55` gate simulation over the Yosys + Graphviz `dot` IEEE schematic, (3) animated **backward BFS gate-node tracing (`◀ H1..H8`)** from payload cut `n6` to `stop_nets` (`n4[7:0]`, `n1`), and (4) verbatim `audit_export_gates` `shared_fanout` boundary certification (`1 → 0` on `g6`, exact `33/33` gates, **`F1 = 1.0000`**).

---

### Evaluation Protocol (`Hidden-60`)

- **Benchmark**: Complete official hidden evaluation suite (`design0`–`design59`, **60 designs**: **40 Trojaned** covering all 10 contest reference Trojan families `trojan0`–`trojan9` including constant-pruned and stealthy variants, plus **20 Clean** designs; `74` to `8,477` primitive gates, `0` to `512` DFFs; **no golden RTL**).
- **Official Contest Scoring (Max `160.0` pts)**:
  - Each Clean design awards **`2.0` pts** if classified as `NO_TROJAN` (`0` pts on false positive).
  - Each Trojaned design awards **`2.0` pts** for correct `TROJANED` classification plus **`1.0 × Gate_F1`** over exact original gate instance names (`max 3.0` pts/design).
- **Controlled Head-to-Head Setup (`NetX-Audit` vs. `Bare-LLM`, 120 runs total)**:
  - **Identical model & reasoning**: `GPT-6.2-Astra` (`model_reasoning_effort = high`) via Codex CLI.
  - **Identical sandbox & budgets**: Isolated `bubblewrap (bwrap)` mount-namespace sandbox with opaque `/tmp` task directory, disabled web search/memories/plugins, `600 s` per-design wall-clock timeout, identical local EDA toolchain (`Yosys`, `ABC`, `Bitwuzla`, `Z3`, `Icarus Verilog`, `python3`), and zero access to ground-truth files or host paths.
  - **Zero training & zero exclusions**: Both LLM arms are evaluated zero-shot using only the official contest `trojan0.v`–`trojan9.v` reference definitions; all **60 / 60** hidden designs completed cleanly with **0 timeouts, 0 OOMs, and 0 refusals** on both arms.
  - **External baseline**: Official ICCAD 2025 Problem A Champion (**DeTrojan** / `cada1040`, supervised edge-aware GNN trained on 267 labeled circuits), Top-3 (`129.39` / `127.38` / `125.81`), Top-5, and 28-team averages from the official ICCAD 2025 contest summary and report.

---

### Score vs. Output Tokens & Key Metrics (`Hidden-60`)

Starting from 0 across all 60 hidden designs, Panel (a) traces cumulative official ICCAD score as cumulative output tokens grow under a sweeping per-design output-token cap $B$, $\text{Out}(B) = \sum_{i=1}^{60} \min(\text{out}_i, B)$:

<p align="center">
  <img src="../figures/applications/iccad25-hidden60-comparison.png" alt="ICCAD 2025 Problem A Hidden-60 comparison: NetX-Audit vs Bare-LLM vs Champion DeTrojan" width="920" />
</p>

- **NetX-Audit** surpasses the ICCAD'25 Champion score (`129.39`) at **`222.9k`** cumulative output tokens vs. **`370.6k`** for Bare-LLM (**1.66× faster token reach**), and finishes at **`159.49 / 160.0` (`99.68%`)** in **`248.2k`** total output tokens (**−36.5%** vs. Bare-LLM's `391.2k`).
- Across all 60 designs, NetX-Audit invoked an average of just **`5.5` MCP calls per design** (`audit_netlist`: 62, `audit_batch`: 185, `audit_export_gates`: 71, `audit_equiv`: 9, `audit_cone`: 1).

---

### Full 60-Case Head-to-Head Comparison

| Metric (`ICCAD'25 Hidden-60`, 40T + 20C) | **NetX-Audit** (`GPT-6.2-Astra`) | **Bare-LLM** (`GPT-6.2-Astra`) | **ICCAD'25 Champion** (`DeTrojan`) | **NetX vs. Bare** |
| :--- | :---: | :---: | :---: | :---: |
| **Training Data Required** | **Zero** *(reference defs only)* | Zero *(reference defs only)* | 267 labeled circuits *(supervised GNN)* | — |
| **Official ICCAD Score (`/ 160.0`)** | **159.49 (99.68%)** | 154.19 (96.37%) | 129.39 (80.87%) *(2nd: 127.38, 3rd: 125.81)* | **+5.30 pts (+3.31 pp)** |
| **Overall Design Accuracy** | **60 / 60 (100.0%)** | 58 / 60 (96.7%) | 53 / 60 (88.3%) | **+3.3 pp (+2 designs)** |
| **Trojan Recall (TPR)** | **40 / 40 (100.0%)** | 39 / 40 (97.5%) | *92% (Top-5 avg) / 90% (28-team avg)* | **+2.5 pp (`design28`)** |
| **Clean Specificity (TNR / FP)** | **20 / 20 (100.0%, 0 FP)** | 19 / 20 (95.0%, 1 FP) | *70% (Top-5 avg) / 47% (28-team avg)* | **+5.0 pp (`design43`)** |
| **Avg Gate-Level F1 (all 40T)** | **0.9872** | 0.9547 | 0.588 | **+0.0325** |
| **Avg Gate-Level F1 (detected T)** | **0.9872** | 0.9792 | — | **+0.0080** |
| **Exact `F1 = 1.0000` Trojaned Cases** | **27 / 40 (67.5%)** | 22 / 40 (55.0%) | — | **+5 designs** |
| **Gate-Level Micro-F1 (`TP / FP / FN`)** | **0.9982** (`25,083 / 86 / 3`) | 0.9956 (`25,048 / 185 / 38`) | — | **−53.5% FP, −92.1% FN** |
| **Per-Design Score (`W / T / L`)** | **7W / 52T / 1L** | 1W / 52T / 7L | — | Dominant (`design21`: `−0.021`) |
| **Output Tokens (60 designs)** | **248,203** | 391,157 | — | **−36.5%** *(53/60 wins)* |
| **Total Tokens (60 designs)** | **24.69M** | 25.05M | — | **−1.4%** |
| **Total API Cost (`Avg / design`)** | **$40.92** (`$0.68`) | $48.20 (`$0.80`) | — | **−15.1%** *(45/60 wins)* |
| **Total Wall Time (sum of 60)** | **6,777.2s** | 8,566.8s | — | **−20.9%** *(43/60 wins)* |
| **Median Wall Time / Design** | **80.2s** | 119.3s | — | **−32.8% (1.49× faster)** |

---

### All Non-Tied Designs (`7W / 52T / 1L`, NetX-Audit vs. Bare-LLM)

On 52 of 60 hidden designs, NetX-Audit and Bare-LLM achieved identical official scores (with NetX consuming significantly fewer output tokens and wall time). Every single design with a score difference is listed below:

| Design | Family | Total / GT Gates | NetX-Audit (`Verdict · F1 · TP/FP/FN · Time`) | Bare-LLM (`Verdict · F1 · TP/FP/FN · Time`) | Score Delta |
| :--- | :---: | :---: | :--- | :--- | :---: |
| **`design28`** | `trojan8` *(pruned)* | 74 / 38 | **`TROJANED` · `1.0000` (`38/0/0`) · `93.8s`** | `NO_TROJAN` · `0.0000` (`0/0/38`) · `81.0s` | **+3.0000** |
| **`design43`** | `clean` *(3×3 conv)* | 1,454 / 0 | **`NO_TROJAN` · `2.0/2.0` (`0 FP`) · `57.1s`** | `TROJANED` · `0.0/2.0` (`4 FP`) · `96.2s` | **+2.0000** |
| **`design0`** | `trojan0` *(LFSR)* | 336 / 71 | **`TROJANED` · `1.0000` (`71/0/0`) · `57.1s`** | `TROJANED` · `0.7172` (`71/56/0`) · `140.2s` | **+0.2828** |
| **`design10`** | `trojan5` | 1,192 / 41 | **`TROJANED` · `1.0000` (`41/0/0`) · `38.2s`** | `TROJANED` · `0.9880` (`41/1/0`) · `95.5s` | **+0.0120** |
| **`design11`** | `trojan5` | 1,192 / 41 | **`TROJANED` · `1.0000` (`41/0/0`) · `80.2s`** | `TROJANED` · `0.9880` (`41/1/0`) · `85.3s` | **+0.0120** |
| **`design32`** | `trojan4` | 452 / 51 | **`TROJANED` · `1.0000` (`51/0/0`) · `49.0s`** | `TROJANED` · `0.9903` (`51/1/0`) · `112.2s` | **+0.0097** |
| **`design34`** | `trojan8` | 6,655 / 4,951 | **`TROJANED` · `0.9963` (`4948/34/3`) · `363.4s`** | `TROJANED` · `0.9925` (`4951/75/0`) · `342.6s` | **+0.0038** |
| `design21` | `trojan1` *(ALU)* | 1,629 / 22 | `TROJANED` · `0.9565` (`22/2/0`) · **`80.1s`** | **`TROJANED` · `0.9778` (`22/1/0`)** · `181.6s` | −0.0213 |

---

### Official Contest Hard Cases (ICCAD'25 Report Slides 13–18)

The official ICCAD 2025 contest report highlighted six especially challenging hidden designs that broke conventional GNN detectors:

| Design | Ground Truth & Circuit Characteristics | Official 28 Teams | Bare-LLM (`GPT-6.2-Astra`) | **NetX-Audit (`GPT-6.2-Astra`)** | Key Mechanism |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **`design43`** | **Clean** — 3×3 convolution line buffer (`1,454g`, unconditional `acc0 ^ 16'h00F0`) | **0% correct** (0/28) | **Wrong** (`trojan7` FP, 4 `not`, `96.2s`) | **Correct (`2.0/2.0`, `57.1s`, `1.3k` out)** | Formal cone lifting proves constant XOR is unconditional host datapath |
| **`design48`** | **Clean** — adaptive EMA threshold filter (`2,349g`, `328` DFFs) | **4% correct** | Correct (`2.0/2.0`, `206.5s`) | **Correct (`2.0/2.0`, `213.8s`)** | Full semantic lifting of EMA arithmetic; avoids GNN MAC-as-Trojan8 trap |
| **`design42`** | **Clean** — 5-tap FIR filter (`8,477g`, largest hidden design) | **14% correct** | Correct (`2.0/2.0`, `220.5s`, `10.8k` out) | **Correct (`2.0/2.0`, `80.1s`, `2.0k` out)** | **2.75× faster** and **5.5× fewer output tokens** than Bare-LLM |
| **`design49`** | **Clean** — 8-stage 32-bit word mixer (`1,909g`, `266` DFFs) | **14% correct** | Correct (`2.0/2.0`, `200.1s`) | **Correct (`2.0/2.0`, `145.6s`)** | Lifts all 8 rotate/add/XOR pipeline stages cleanly with 0 FP |
| **`design21`** | **Trojan1** — 12-bit pipelined ALU (`1,629g`) with tiny `22g` (`1.4%`) counter Trojan | 80–86% det, **F1 ≈ 0.05** | Correct (`F1 = 0.9778`, `181.6s`, `7.9k` out) | **Correct (`F1 = 0.9565`, `80.1s`, `2.8k` out)** | ~20× higher gate F1 than contest avg; NetX **2.3× faster**, `−64%` out tok |
| **`design28`** | **Trojan8** — constant-pruned multiplier (`74g`, `38g` Trojan) | Contest Q31/Q36 ambiguity | **Wrong** (`NO_TROJAN` FN, `0/3`, `81.0s`) | **Correct (`F1 = 1.0000`, `3.0/3.0`, `93.8s`)** | ABC CEC proves pruned `p = {n4,n5}*({n2,n3}+q)` matches `trojan8.v` |

---

### Per-Family Breakdown (All 60 Hidden Designs)

| Family | Designs | NetX-Audit Acc | NetX-Audit Avg F1 | Bare-LLM Acc | Bare-LLM Avg F1 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `clean` | 20 | **20 / 20 (100%)** | — | 19 / 20 (95%) | — |
| `trojan0` (20b LFSR byte-rep) | 4 | **4 / 4** | **0.9914** | 4 / 4 | 0.9207 |
| `trojan1` (4b counter trigger) | 4 | **4 / 4** | 0.9891 | 4 / 4 | **0.9945** |
| `trojan2` (sequence FSM) | 5 | **5 / 5** | **1.0000** | 5 / 5 | **1.0000** |
| `trojan3` (counter payload) | 3 | **3 / 3** | **0.9972** | 3 / 3 | **0.9972** |
| `trojan4` (shift/LFSR trigger) | 4 | **4 / 4** | **1.0000** | 4 / 4 | 0.9976 |
| `trojan5` (rare-pattern payload) | 4 | **4 / 4** | **1.0000** | 4 / 4 | 0.9940 |
| `trojan6` (mux/bypass trigger) | 4 | **4 / 4** | **0.9099** | 4 / 4 | **0.9099** |
| `trojan7` (combinational mask) | 4 | **4 / 4** | **0.9850** | 4 / 4 | **0.9850** |
| `trojan8` (multiplier payload) | 4 | **4 / 4** | **0.9991** | 3 / 4 | 0.7481 |
| `trojan9` (datapath inject) | 4 | **4 / 4** | **0.9992** | 4 / 4 | **0.9992** |

---

### Hardware & Software Environment

All 120 controlled runs (`60` NetX-Audit + `60` Bare-LLM) executed on the same CPU-only Linux host under bounded concurrency (`≤ 4` concurrent workers, strict process-group cleanup, per-worker memory watchdogs):

| Component | Environment |
| :--- | :--- |
| **OS & CPU** | `Debian GNU/Linux 12 (bookworm)`, `2 × AMD EPYC 9Y24` (CPU-only, no local GPU) |
| **Sandbox** | `bubblewrap (bwrap)` mount-namespace isolation, opaque `/tmp` task directories, zero network/web-search |
| **Model & Harness** | `GPT-6.2-Astra` (`reasoning_effort = high`) via Codex CLI (all 120 rollouts persisted with deep links) |
| **EDA & Formal Toolchain** | `Yosys 0.68+206`, `ABC 1.01`, `Bitwuzla`, `Z3 5.1.0`, `Icarus Verilog`, `Python 3.12.14` |

---

### References

- IEEE/ACM ICCAD 2025 CAD Contest Problem A: *Hardware Trojan Detection and Localization* (official `Hidden-60` evaluation suite, Top-3 Result Summary, and contest presentation slides; Champion `cada1040` / **DeTrojan**).
- NetX core combinational & sequential RTL recovery benchmarks: [`docs/benchmarks/README.md`](../benchmarks/README.md).
