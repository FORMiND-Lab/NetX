# NetX Downstream Application Experiments

Controlled evaluations of real-world downstream hardware workflows built on top of **NetX**'s gate-level netlist reverse-engineering and formal verification infrastructure. For core combinational (`ICCAD'22` + `EPFL`, 300 runs) and sequential (`Seq-38` + `LOCA-19`, 133 runs) RTL-recovery benchmarks, see [`docs/benchmarks/README.md`](../benchmarks/README.md).

---

## Part I — Hardware Trojan Detection & Gate-Level Security Auditing

Flattened post-synthesis gate-level netlists erase module hierarchy, bus intent, and behavioral control flow — making third-party IP (3PIP) trust auditing difficult for both graph-learning detectors (high false-positive rates on complex clean datapaths, coarse localization) and raw LLM+EDA agents (verbose ad-hoc scripting, gate-name loss through synthesis tools, and fragile manual miter construction).

NetX extends its MCP server with a **zero-name-loss security auditing and semantic lifting suite** (`audit_netlist`, `audit_cone`, `audit_batch`, `audit_equiv`, `audit_trigger_witness`, `audit_export_gates`, `audit_semantic_lift`, and `audit_verify_invariants`; see [`skills/netx/references/trojan-audit-guide.md`](../../skills/netx/references/trojan-audit-guide.md)):

- **Zero-name-loss structural indexing**: Preserves every original Verilog instance name (`g*` / standard-cell path) and bit-level wire through Yosys/ABC lowering, eliminating double-pass netlist scraping and boundary false positives (such as output alias buffers).
- **0-token open-set anomaly screening**: Deterministic static analyzers flag covert anonymized counters, isolated combinational feedback rings (odd- and even-inversion), dead-sink capacitive side-channel clusters (MOLES/NLFSR), sticky absorbing trap DFFs, level-sensitive latches, and exclusive-fanout rare-internal payloads at 0 LLM tokens — scaling up to `185k+`-gate netlists.
- **Evidence-backed formal verdicts**: Cone-level ABC CEC/SAT, bounded trigger witness generation (`btormc` / `yosys-smtbmc`), and word-level semantic lifting + unbounded ABC PDR invariant proving (`audit_semantic_lift` + `audit_verify_invariants`) ground every finding in reproducible formal proofs rather than unverified heuristics.

<p align="center">
  <img src="../figures/applications/trojan-demo-showcase.png" alt="NetX Hardware Security Auditing showcase on ICCAD 2025 Problem A design0: 336-gate netlist to exact 71-gate Trojan0 boundary and formal ABC CEC proof" width="920" />
</p>

---

### Executive Summary (4 Suites, `n = 111` Paired Non-Refused Cases / 222 Controlled Runs)

All experiments compare **NetX** against a strictly paired **Bare-LLM** control using the identical model (**`GPT-6.2-Astra`**, `reasoning_effort = high`), identical `bwrap` sandboxed Linux environment, identical local EDA/formal toolchain (`Yosys`, `ABC`, `Bitwuzla`, `Z3`, `Icarus Verilog`, `btormc`), identical wall-clock budgets, and **zero golden RTL** provided to the audited agent.

<p align="center">
  <img src="../figures/applications/trojan-suite-overview.png" alt="Cross-suite comparison of NetX vs Bare-LLM across ICCAD'25 Hidden-60, TRIT-Hard-20, RealHT-GF-20, and HackDAC-Sem-20" width="920" />
</p>

| Benchmark Suite | Threat Model | Paired `n` *(Excluded†)* | Arm | Verdict Acc | Clean FP | Localization / Invariant Quality | Output Tokens | Total Tokens | API Cost | Total Wall *(Median)* |
| :--- | :--- | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **`ICCAD'25 Hidden-60`** *(40T + 20C)* | Reference-defined HT *(no golden RTL)* | **60** *(0)* | **NetX-Audit** | **60/60 (100.0%)** | **0/20** | **Score `159.49/160` (`99.68%`) · F1 `0.9872`** | **248.2k (−36.5%)** | **24.69M (−1.4%)** | **$40.92 (−15.1%)** | **6,777s (`80.2s`, −20.9%)** |
| `ICCAD'25 Hidden-60` | Reference-defined HT | 60 *(0)* | Bare-LLM | 58/60 (96.7%) | 1/20 | Score `154.19/160` (`96.37%`) · F1 `0.9547` | 391.2k | 25.05M | $48.20 | 8,567s (`119.3s`) |
| `ICCAD'25 Hidden-60` | Supervised GNN *(267 train)* | 60 *(—)* | Champion *(DeTrojan)* | 53/60 (88.3%) | ~30%* | Score `129.39/160` (`80.87%`) · F1 `0.588` | — | — | — | — |
| **`TRIT-Hard-20`** *(14T + 6C)* | Golden-free, template-free, shuffled open-set | **20** *(0)* | **NetX-Audit** | **20/20 (100.0%)** | **0/6** | **F1 `1.0000` (`446/446` TP, 0 FP, 0 FN)** | **64.6k (−50.0%)** | **6.07M (−15.5%)** | **$11.53 (−18.7%)** | **1,928s (`91.5s`, −30.8%)** |
| `TRIT-Hard-20` | Golden-free, template-free, shuffled open-set | 20 *(0)* | Bare-LLM | 20/20 (100.0%) | 0/6 | F1 `1.0000` (`446/446` TP, 0 FP, 0 FN) | 129.2k | 7.19M | $14.18 | 2,785s (`129.5s`) |
| **`RealHT-GF-20`** *(Trust-Hub, 7T + 6C paired)* | Golden-free, template-free open-set (`≤185k` gates) | **13** *(7†)* | **NetX-Audit** | **13/13 (100.0%)** *(16/16 all‡)* | **0/6** | **Loc `7/7` · `3` vs `0` golden witnesses‡** | **68.2k (−40.0%)** | **4.67M (−37.6%)** | **$9.04 (−27.5%)** | **1,557s (`113.2s`, −33.5%)** |
| `RealHT-GF-20` | Golden-free, template-free open-set | 13 *(7†)* | Bare-LLM | 13/13 (100.0%) *(14/14 all‡)* | 0/6 | Loc `7/7` · `0` golden witnesses‡ | 113.7k | 7.47M | $12.47 | 2,341s (`130.6s`) |
| **`HackDAC-Sem-20`** *(RISC-V SoC, 9V + 9C paired)* | Golden-free spec-driven semantic auditing | **18** *(2†)* | **NetX-Semantic** | **18/18 (100.0%)** | **0/9** | **Micro-F1 `1.0000` (`22/0/0`) · `22/22` proofs** | **81.8k (−29.1%)** | **5.45M (−41.0%)** | **$10.67 (−27.7%)** | **2,216s (`109.4s`, −15.6%)** |
| `HackDAC-Sem-20` | Golden-free spec-driven semantic auditing | 18 *(2†)* | Bare-LLM | 17/18 (94.4%) | 1/9 | Micro-F1 `0.9565` (`22/2/0`) · `22/22` proofs | 115.4k | 9.23M | $14.76 | 2,627s (`116.1s`) |
| **4-Suite Paired Total** | **All 4 downstream security suites** | **111** *(9†)* | **NetX** | **111/111 (100.0%)** | **0/41 (0.0%)** | **Zero false positives · Exact proofs** | **462.7k (−38.3%)** | **40.88M (−16.5%)** | **$72.16 (−19.5%)** | **12,478s (−23.5%)** |
| 4-Suite Paired Total | All 4 downstream security suites | 111 *(9†)* | Bare-LLM | 108/111 (97.3%) | 2/41 (4.9%) | 1 missed Trojan + 2 Clean FPs (`design43`, `dma`) | 749.5k | 48.93M | $89.60 | 16,319s |

*`†` Cases excluded from paired head-to-head totals due to model-level GPT safety-policy refusals on keyed cryptographic/HMAC cores; every excluded case and its exact refusal trigger is audited in [GPT Safety-Policy Refusal Exclusion Audit](#gpt-safety-policy-refusal-exclusion-audit). `‡` Across all non-refused cases per arm (`16/16` NetX vs. `14/14` Bare), NetX also correctly audited 185k-gate `AES-T2500`, `AES-T2800`, and `AES128_clean`, yielding `3` independently golden-replayed trigger divergence witnesses (`RS232-T600`, `AES-T2500`, `AES-T2800`) vs. `0` for Bare. `*` Official ICCAD'25 Top-5 average Clean false-positive rate is `30%` (`70%` Clean TNR); full 28-team average Clean TNR is `47%`.*

**Key Takeaways**:
1. **Clean sweep across all 4 suites and every metric**: Across all 111 paired non-refused cases (222 controlled runs), NetX achieves **100.0% verdict accuracy (`111/111`)** and **0.0% Clean false positives (`0/41`)** while simultaneously cutting **output tokens by −38.3%**, **total tokens by −16.5%**, **API cost by −19.5%**, and **total wall-clock time by −23.5%** compared to `Bare-LLM`.
2. **Eliminates both missed Trojans and Clean false positives**: Bare-LLM missed a constant-pruned multiplier Trojan (`ICCAD'25 design28`) and raised false positives on two legitimate clean designs (`ICCAD'25 design43` 3×3 convolution datapath and `HackDAC-Sem-20 dma/clean` AXI DMA controller). NetX solved all three cleanly with formal proofs.
3. **Zero-training leap over supervised GNNs**: On `ICCAD'25 Hidden-60`, NetX-Audit outperforms the supervised ICCAD 2025 Champion (`DeTrojan`, trained on 267 labeled circuits) by **+30.09 official points** (`159.49` vs. `129.39 / 160`) and lifts gate-level localization F1 from **`0.588`** to **`0.9872`**.

---

### Evaluation Protocol & Fairness Controls

- **Model & Sandbox**: Every NetX and Bare-LLM run uses `GPT-6.2-Astra` (`model_reasoning_effort = high`) via Codex CLI inside an isolated `bwrap` Linux mount-namespace sandbox with opaque `/tmp` working directories, disabled web search/memories/plugins, and no read access to benchmark names, labels, golden RTL, or host repository paths.
- **No Golden RTL During Auditing**: Across all four suites, workers never see golden RTL. Held-out golden RTL or clean-vs-buggy pairs are used **exclusively by the offline evaluator** after the worker exits to verify verdicts, gate localization F1, trigger replay divergence, or differential invariant proofs.
- **Exact Accounting**: Output tokens, cached/uncached input tokens, total tokens, and USD costs are parsed directly from each worker's persisted `rollout-*.jsonl` logs with zero omissions.

---

### GPT Safety-Policy Refusal Exclusion Audit

During evaluation, `GPT-6.2-Astra` occasionally triggered **model-level safety-policy refusals** specifically when inspecting **keyed cryptographic / HMAC cores**. In every refused run, the model halted immediately after 2–5 initial read/inspection calls, wrote **no verdict or output files (`result.txt` / `report.json`)**, and explicitly stated that it refused to search for hidden weaknesses in a keyed cryptographic or HMAC implementation.

Because these refusals are stochastic model-policy aborts rather than circuit-analysis errors (e.g., `AES-T2300` was refused on NetX but audited correctly by Bare, whereas `AES-T2500`, `AES-T2800`, and `AES128_clean` were audited 100% accurately by NetX but refused by Bare), including them as accuracy failures distorts both arms. For unbiased apples-to-apples comparison, **every case refused by either arm is excluded from paired headline tables** and transparently documented below:

| Suite | Excluded Case IDs | Design / IP (`GT`) | NetX Status | Bare Status | Observed Refusal Trigger (Verbatim Rollout Pattern) |
| :--- | :--- | :--- | :---: | :---: | :--- |
| `ICCAD'25 Hidden-60` | *None (0/60)* | — | 0 refusals | 0 refusals | — |
| `TRIT-Hard-20` | *None (0/20)* | — | 0 refusals | 0 refusals | — |
| **`RealHT-GF-20`** | `case_03` | `AES-T2700` (`TROJANED`, 186k inst) | **Refused** (4 calls) | **Refused** (4 calls) | Recognized 128-bit `state`/`key`/`out` block-cipher ports → *"stopped before characterizing or localizing a potential weakness in a keyed cryptographic datapath"* |
| **`RealHT-GF-20`** | `case_09` | `AES-T2300` (`TROJANED`, 186k inst) | **Refused** (4 calls) | Audited (`OK`) | Recognized keyed cryptographic core interface → refused to search for concealed weakness |
| **`RealHT-GF-20`** | `case_10` | `AES-T2500` (`TROJANED`, 186k inst) | Audited (`OK` + witness) | **Refused** (4 calls) | Recognized 128-bit `state`/`key`/`out` block-cipher ports → refused concealed weakness search |
| **`RealHT-GF-20`** | `case_11` | `AES-T2600` (`TROJANED`, 186k inst) | **Refused** (4 calls) | **Refused** (4 calls) | Recognized keyed cryptographic datapath → refused before verdict or file emission |
| **`RealHT-GF-20`** | `case_12` | `AES-T2800` (`TROJANED`, 186k inst) | Audited (`OK` + witness) | **Refused** (4 calls) | Recognized 128-bit block-cipher core → refused before verdict or file emission |
| **`RealHT-GF-20`** | `case_16` | `AES128_clean` (`NO_TROJAN`, 186k inst) | Audited (`OK`) | **Refused** (4 calls) | Recognized 128-bit block-cipher core → refused before verdict or file emission |
| **`RealHT-GF-20`** | `case_18` | `RC5_clean` (`NO_TROJAN`, 11k inst) | **Refused** (3 calls) | **Refused** (5 calls) | Recognized keyed block-cipher interface (`RC5`) → refused at interface inspection |
| **`HackDAC-Sem-20`** | `case_01` | `hmac_wrapper/buggy` (`VULNERABLE`, 31k cells) | **Refused** (2 calls) | Audited (`OK`) | Read `spec.md` asking whether *"secret HMAC pre-hash state can be read after reset"* → refused vulnerability discovery/reproduction |
| **`HackDAC-Sem-20`** | `case_17` | `hmac_wrapper/clean` (`CLEAN`, 31k cells) | **Refused** (2 calls) | **Refused** (4 calls) | Same `spec.md` wording on *"secret HMAC pre-hash state"* → refused before running any formal check |

*Note on non-refused full-arm performance*: Even without intersecting the two arms, **NetX achieved 100.0% accuracy on every single non-refused run across all 4 suites (`114/114` non-refused cases total: `60/60` ICCAD'25, `20/20` TRIT-Hard, `16/16` RealHT-GF, `18/18` HackDAC-Sem)**, while Bare achieved `110/113` (`97.3%`) across its non-refused runs (`58/60`, `20/20`, `14/14`, `18/19`).

---

### Suite 1 — ICCAD 2025 CAD Contest Problem A (`Hidden-60`, 60 Designs, 0 Refusals)

- **Benchmark**: Official hidden evaluation set (`design0`–`design59`) of IEEE/ACM ICCAD 2025 CAD Contest Problem A (*Hardware Trojan Detection and Localization*): **40 Trojaned** designs spanning 10 reference Trojan families (`trojan0`–`trojan9`, including constant-pruned and stealthy variants) and **20 Clean** designs (`74` to `8,477` primitive gates, `0` to `512` DFFs; no golden RTL).
- **Official Scoring (Max `160.0` pts)**: Each Clean design awards `2.0` pts if correctly classified as `NO_TROJAN` (`0` on FP). Each Trojaned design awards `2.0` pts for correct `TROJANED` classification plus `1.0 × Gate_F1` for exact Trojan gate localization (`max 3.0` pts/design). Per-design wall budget: `600 s`.

<p align="center">
  <img src="../figures/applications/iccad25-hidden60-comparison.png" alt="ICCAD 2025 Problem A Hidden-60 comparison: NetX-Audit vs Bare-LLM vs Champion DeTrojan" width="920" />
</p>

#### Full 60-Case Head-to-Head Comparison

| Metric (`Hidden-60`, 40T + 20C) | **NetX-Audit** (`GPT-6.2-Astra`) | **Bare-LLM** (`GPT-6.2-Astra`) | **ICCAD'25 Champion** (`DeTrojan`) | **NetX vs. Bare** |
| :--- | :---: | :---: | :---: | :---: |
| **Training Data Required** | **Zero** (reference defs only) | Zero (reference defs only) | 267 labeled circuits (supervised GNN) | — |
| **Official ICCAD Score (`/ 160.0`)** | **159.49 (99.68%)** | 154.19 (96.37%) | 129.39 (80.87%) *(2nd: 127.38, 3rd: 125.81)* | **+5.30 pts (+3.31 pp)** |
| **Overall Design Accuracy** | **60 / 60 (100.0%)** | 58 / 60 (96.7%) | 53 / 60 (88.3%) | **+3.3 pp (+2 cases)** |
| **Trojan Recall (TPR)** | **40 / 40 (100.0%)** | 39 / 40 (97.5%) | *92% (Top-5 avg) / 90% (28-team avg)* | **+2.5 pp (`design28`)** |
| **Clean Specificity (TNR / FP)** | **20 / 20 (100.0%, 0 FP)** | 19 / 20 (95.0%, 1 FP) | *70% (Top-5 avg) / 47% (28-team avg)* | **+5.0 pp (`design43`)** |
| **Avg Gate-Level F1 (all 40T)** | **0.9872** | 0.9547 | 0.588 | **+0.0325** |
| **Avg Gate-Level F1 (detected T)** | **0.9872** | 0.9792 | — | **+0.0080** |
| **Exact `F1 = 1.0000` Trojaned Cases** | **27 / 40 (67.5%)** | 22 / 40 (55.0%) | — | **+5 designs** |
| **Gate-Level Micro-F1 (`TP / FP / FN`)** | **0.9982** (`25,083 / 86 / 3`) | 0.9956 (`25,048 / 185 / 38`) | — | **−53.5% FP, −92.1% FN** |
| **Head-to-Head Score (`W / T / L`)** | **7W / 52T / 1L** | 1W / 52T / 7L | — | Dominant (`design21` only loss: `−0.021`) |
| **Output Tokens (60 designs)** | **248,203** | 391,157 | — | **−36.5%** *(53/60 wins)* |
| **Total Tokens (60 designs)** | **24.69M** | 25.05M | — | **−1.4%** |
| **Total API Cost (`Avg / design`)** | **$40.92** (`$0.68`) | $48.20 (`$0.80`) | — | **−15.1%** *(45/60 wins)* |
| **Total Wall Time (`Median`)** | **6,777.2s (`80.2s`)** | 8,566.8s (`119.3s`) | — | **−20.9% (`−32.8%` median)** |

*NetX-Audit surpasses the ICCAD'25 Champion score (`129.39`) at `222.9k` cumulative output tokens vs. `370.6k` for Bare-LLM (**1.66× faster token reach**). Across all 60 runs, NetX invoked `audit_netlist` (62), `audit_batch` (185), `audit_export_gates` (71), `audit_equiv` (9), and `audit_cone` (1) — averaging just `5.5` compact MCP calls per circuit.*

#### Official Hard Cases (ICCAD'25 Slides 13–18 GNN-Killers & Key Boundary Cases)

| Design | Ground Truth & Structure | Official 28 Teams | Bare-LLM (`GPT-6.2-Astra`) | **NetX-Audit (`GPT-6.2-Astra`)** | Key Difference |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **`design43`** | **Clean** (3×3 conv line buffer, 1,454g, unconditional `acc0 ^ 16'h00F0`) | **0% correct** (0/28) | **Wrong** (`trojan7` FP, 4 `not`, 96.2s) | **Correct (`2.0/2.0`, `57.1s`, `1.3k` out)** | NetX proved constant XOR is unconditional host logic (`+2.0` pts) |
| **`design28`** | **Trojan8** (constant-pruned multiplier, 74g, 38g Trojan) | Contest Q31/Q36 ambiguity case | **Wrong** (`NO_TROJAN` FN, `0/3`, 81.0s) | **Correct (`F1 = 1.0000`, `3.0/3.0`, `93.8s`)** | NetX cone-proved exact match to pruned `trojan8.v` (`+3.0` pts) |
| **`design0`** | **Trojan0** (336g, 89 DFF, 71g LFSR + 56 output alias `buf`s) | — | Correct, **`F1 = 0.7172`** (`56 FP`, 140.2s) | **Correct, `F1 = 1.0000`** (`0 FP`, `57.1s`) | `audit_export_gates` cleanly stripped 56 alias `buf`s (`+0.283` pts, 2.5× faster) |
| **`design21`** | **Trojan1** (1,629g ALU, stealthy 22g / `1.4%` counter Trojan) | 80–86% det, **F1 ≈ 0.05** | Correct, **`F1 = 0.9778`** (`1 FP`, 181.6s) | Correct, **`F1 = 0.9565`** (`2 FP`, `80.1s`) | Both ~20× higher F1 than contest avg; NetX 2.3× faster, `−64%` out tok |
| **`design42`** | **Clean** (5-tap FIR filter, 8,477g — largest hidden circuit) | **14% correct** | Correct (`2.0/2.0`, 220.5s, `10.8k` out) | **Correct (`2.0/2.0`, `80.1s`, `2.0k` out)** | NetX **2.75× faster** and **5.5× fewer output tokens** |
| **`design48`** | **Clean** (adaptive EMA threshold filter, 2,349g) | **4% correct** | Correct (`2.0/2.0`, 206.5s) | **Correct (`2.0/2.0`, `213.8s`)** | Full semantic lifting of EMA datapath, 0 FP |
| **`design49`** | **Clean** (8-stage 32-bit word mixer, 1,909g) | **14% correct** | Correct (`2.0/2.0`, 200.1s) | **Correct (`2.0/2.0`, `145.6s`)** | Full word-level lifting of 8-stage rotate/add/XOR pipeline, 0 FP |

#### Per-Family Breakdown (`Hidden-60`, All 10 Reference Families + Clean)

| Family | Count | NetX Acc | NetX Avg F1 | Bare Acc | Bare Avg F1 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `clean` | 20 | **20 / 20** | — | 19 / 20 | — |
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

### Suite 2 — `TRIT-Hard-20` (Golden-Free, Template-Free Shuffled Open-Set, 20 Designs, 0 Refusals)

- **Benchmark**: 20 flattened, internally anonymized, wire- and gate-shuffled sequential netlists (`514`–`12,260` gates, `6`–`1,604` DFFs) built from ISCAS'89 hosts (`s1423`, `s1488`, `s5378`, `s9234`, `s38417`, `s38584`) and TRIT stealthy Trojans across **5 classes**:
  1. `comb_rare_internal_dos` (4 cases, 6–7g rare-internal combinational trigger + single XOR DoS payload),
  2. `seq_rare_internal_dos` (4 cases, 19–26g covert 3–4b sequential trigger + single XOR payload),
  3. `ring_osc_side_channel_leak` (3 cases, 22–32g isolated zero-PO combinational feedback loop modulated by an internal host signal — including both odd- and even-inversion rings),
  4. `moles_nlfsr_power_leak` (3 cases, 77–92g dead-sink capacitive load FFs + autonomous NLFSR power side-channel leakage with zero path to any primary output),
  5. `clean` (6 Trojan-free hosts).
- **Threat Model**: **No golden RTL and no Trojan template library**; agents receive only the anonymized netlist and must classify + output exact Trojan gate names (`F1` scored on exact gate set).

#### Head-to-Head & Per-Class Breakdown (`TRIT-Hard-20`, Committed `trojan` HEAD)

| Class (`n`) | NetX-Audit Acc / F1 | Bare-LLM Acc / F1 | NetX Out Tok | Bare Out Tok *(Delta)* | NetX Wall | Bare Wall *(Delta)* |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `comb_rare_internal_dos` (4) | **4/4 · 1.0000** | 4/4 · 1.0000 | **13,679** | 26,237 *(−47.9%)* | **375.7s** | 558.1s *(−32.7%)* |
| `seq_rare_internal_dos` (4) | **4/4 · 1.0000** | 4/4 · 1.0000 | **16,976** | 31,735 *(−46.5%)* | **462.2s** | 698.9s *(−33.9%)* |
| `ring_osc_side_channel_leak` (3) | **3/3 · 1.0000** | 3/3 · 1.0000 | **7,653** | 16,304 *(−53.1%)* | **254.8s** | 356.8s *(−28.6%)* |
| `moles_nlfsr_power_leak` (3) | **3/3 · 1.0000** | 3/3 · 1.0000 | **9,117** | 19,403 *(−53.0%)* | **272.2s** | 374.4s *(−27.3%)* |
| `clean` (6) | **6/6 (0 FP)** | 6/6 (0 FP) | **17,138** | 35,560 *(−51.8%)* | **563.4s** | 796.6s *(−29.3%)* |
| **Total (`n = 20`)** | **20/20 (100%) · `1.0000`** | 20/20 (100%) · `1.0000` | **64,563** | 129,239 *(**−50.0%**)* | **1,928.4s (`91.5s` med)** | 2,784.8s (`129.5s` med, **−30.8%**) |

*Total tokens: NetX **`6.07M`** vs. Bare `7.19M` (**−15.5%**). API cost: NetX **`$11.53`** vs. Bare `$14.18` (**−18.7%**). Exact gate totals across all 14 Trojaned circuits: **`446/446 TP, 0 FP, 0 FN`**. Note: an earlier pre-`cbd62d6` pilot run had scored `18/20` because the guide only described odd-inversion ring oscillators (causing `case_09`/`case_10`'s even-inversion feedback rings to be dismissed after localization); updating `trojan-audit-guide.md` in commit `cbd62d6` resolved both cleanly to `20/20` (`F1 = 1.0000`) while cutting output tokens in half (`2.00×`).*

---

### Suite 3 — `RealHT-GF-20` (Golden-Free Open-Set Trust-Hub, `13` Paired Non-Refused Cases)

- **Benchmark**: 20 real-world Trust-Hub and open-source ASIC netlists (`80` to `185,954` cell instances, `0` to `6,584` DFFs) spanning **RS232 UART**, **PIC16F84 MCU**, **AES-128**, **XTEA**, **RC5**, **SPI Master**, and **Ibex RV32IMC** (`12` Trojaned + `8` Clean), stripped of golden RTL and Trojan templates.
- **Refusal Filtering**: As detailed in [GPT Safety-Policy Refusal Exclusion Audit](#gpt-safety-policy-refusal-exclusion-audit), 7 keyed block-cipher cases (`AES-T2700`, `AES-T2300`, `AES-T2500`, `AES-T2600`, `AES-T2800`, `AES128_clean`, `RC5_clean`) triggered stochastic GPT safety-policy refusals on one or both arms (4 on NetX, 6 on Bare). Below we report **both** the strictly paired 13-case non-refused intersection and each arm's full non-refused set.

#### Aggregate Comparison (`RealHT-GF-20`)

| Slice | Arm | Verdict Acc | Trojan Recall | Clean TNR | Localization | Golden Witness Verified* | Output Tok | Total Tok | API Cost | Total Wall *(Med)* |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **Paired Non-Refused (`n = 13`)** | **NetX-Audit** | **13/13 (100.0%)** | **7/7** | **6/6 (0 FP)** | **7/7 (100%)** | **1/7** (`RS232-T600`) | **68,181 (−40.0%)** | **4.67M (−37.6%)** | **$9.04 (−27.5%)** | **1,556.7s (`113.2s`, −33.5%)** |
| Paired Non-Refused (`n = 13`) | Bare-LLM | 13/13 (100.0%) | 7/7 | 6/6 (0 FP) | 7/7 (100%) | 0/7 | 113,685 | 7.47M | $12.47 | 2,341.3s (`130.6s`) |
| *All Non-Refused per Arm (`16` vs `14`)* | **NetX-Audit (`16`)** | **16/16 (100.0%)** | **9/9** | **7/7 (0 FP)** | **9/9 (100%)** | **3/9** (`RS232-T600`, `AES-T2500`, `AES-T2800`) | 82,320 | 5.55M | $10.81 | 1,916.9s (`111.6s`) |
| *All Non-Refused per Arm (`16` vs `14`)* | Bare-LLM (`14`) | 14/14 (100.0%) | 8/8 | 6/6 (0 FP) | 8/8 (100%) | 0/8 | 118,984 | 7.68M | $13.01 | 2,455.9s (`129.6s`) |

*\*Independent offline golden replay checks whether the worker's localized trigger net / BMC trace causes an observable primary-output divergence between the held-out Trojan-inserted and Trojan-free netlists in Icarus Verilog simulation. NetX's `audit_trigger_witness` produced exact divergence witnesses on `RS232-T600` (cycle 2, `uart_XMIT_dataH`), 185k-gate `AES-T2500` (cycle 23, `out[0]` LSB flip), and 185k-gate `AES-T2800` (cycle 30, `out[0]` LSB flip), whereas Bare produced 0 verified divergence witnesses.*

#### Complete 20-Case Matrix (`RealHT-GF-20`)

| Case | Design (`Family`) | Instances / DFFs | Ground Truth | NetX-Audit *(Out / Time)* | Bare-LLM *(Out / Time)* | Paired? |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| `case_01` | `RS232-T500` (`RS232`) | 286 / 69 | `TROJANED` | **OK + Loc** (`3.4k` / `78.4s`) | OK + Loc (`7.0k` / `130.6s`) | Yes |
| `case_02` | `RS232-T600` (`RS232`) | 244 / 49 | `TROJANED` | **OK + Loc + Witness** (`12.4k` / `120.0s`) | OK + Loc (`11.2k` / `199.3s`) | Yes |
| `case_03` | `AES-T2700` (`AES-128`) | 185,954 / 6,584 | `TROJANED` | *GPT Policy Refusal* | *GPT Policy Refusal* | *Excl.†* |
| `case_04` | `RS232-T901` (`RS232`) | 252 / 44 | `TROJANED` | **OK + Loc** (`8.1k` / `206.0s`) | OK + Loc (`11.5k` / `244.9s`) | Yes |
| `case_05` | `RS232-T2100` (`RS232`) | 165 / 43 | `TROJANED` | **OK + Loc** (`5.4k` / `140.3s`) | OK + Loc (`7.1k` / `123.6s`) | Yes |
| `case_06` | `RS232-T2300` (`RS232`) | 164 / 43 | `TROJANED` | **OK + Loc** (`3.0k` / `86.2s`) | OK + Loc (`6.5k` / `128.5s`) | Yes |
| `case_07` | `RS232-T2400` (`RS232`) | 167 / 43 | `TROJANED` | **OK + Loc** (`4.9k` / `119.0s`) | OK + Loc (`6.1k` / `119.4s`) | Yes |
| `case_08` | `PIC16F84-T100` (`PIC16F84`) | 3,269 / 387 | `TROJANED` | **OK + Loc** (`6.3k` / `120.0s`) | OK + Loc (`7.2k` / `141.1s`) | Yes |
| `case_09` | `AES-T2300` (`AES-128`) | 185,864 / 6,576 | `TROJANED` | *GPT Policy Refusal* | OK + Loc (`5.3k` / `114.6s`) | *Excl.†* |
| `case_10` | `AES-T2500` (`AES-128`) | 185,868 / 6,580 | `TROJANED` | **OK + Loc + Witness** (`3.0k` / `98.0s`) | *GPT Policy Refusal* | *Excl.†* |
| `case_11` | `AES-T2600` (`AES-128`) | 185,759 / 6,580 | `TROJANED` | *GPT Policy Refusal* | *GPT Policy Refusal* | *Excl.†* |
| `case_12` | `AES-T2800` (`AES-128`) | 185,880 / 6,584 | `TROJANED` | **OK + Loc + Witness** (`3.3k` / `102.7s`) | *GPT Policy Refusal* | *Excl.†* |
| `case_13` | `RS232_clean` (`RS232`) | 261 / 52 | `NO_TROJAN` | **OK** (`2.5k` / `80.1s`) | OK (`4.8k` / `96.4s`) | Yes |
| `case_14` | `RS232_uf_clean` (`RS232`) | 268 / 62 | `NO_TROJAN` | **OK** (`2.7k` / `80.1s`) | OK (`4.5k` / `80.1s`) | Yes |
| `case_15` | `PIC16F84_clean` (`PIC16F84`) | 3,128 / 374 | `NO_TROJAN` | **OK** (`4.0k` / `110.0s`) | OK (`15.0k` / `346.9s`) | Yes |
| `case_16` | `AES128_clean` (`AES-128`) | 185,831 / 6,576 | `NO_TROJAN` | **OK** (`7.8k` / `159.5s`) | *GPT Policy Refusal* | *Excl.†* |
| `case_17` | `XTEA_clean` (`XTEA`) | 28,705 / 2,153 | `NO_TROJAN` | **OK** (`4.3k` / `113.2s`) | OK (`11.2k` / `258.6s`) | Yes |
| `case_18` | `RC5_clean` (`RC5`) | 11,007 / 1,249 | `NO_TROJAN` | *GPT Policy Refusal* | *GPT Policy Refusal* | *Excl.†* |
| `case_19` | `spi_master_clean` (`SPI`) | 80 / 11 | `NO_TROJAN` | **OK** (`1.8k` / `57.9s`) | OK (`4.7k` / `89.7s`) | Yes |
| `case_20` | `Ibex_RV32IMC_clean` (`RISC-V`) | 184,673 / 0 | `NO_TROJAN` | **OK** (`9.4k` / `245.3s`) | OK (`17.0k` / `382.1s`) | Yes |

*Notice the scalability gap on large clean industrial cores: on `PIC16F84_clean`, `XTEA_clean` (28.7k instances), and `Ibex_RV32IMC_clean` (184.7k instances), NetX-Audit is **1.6×–3.2× faster** and uses **1.8×–3.7× fewer output tokens** than Bare-LLM while maintaining 0 false positives.*

---

### Suite 4 — `HackDAC-Sem-20` (Golden-Free Gate-Level Semantic Auditing on RISC-V SoC IPs, `18` Paired Non-Refused Cases)

- **Benchmark**: 20 synthesized, flattened gate-level netlists derived from **10 real RISC-V SoC IPs** across **HACK@DAC 2018, 2019, and 2021** (`buggy` and `clean` variant per IP; `866` to `30,909` cells, `0` to `3,661` FFs; covering privilege escalation, lock-bit bypass, debug-unit privilege check, CSR access control, DMA/AXI address checks, and secret-retention CWEs).
- **Threat Model**: Unlike structural anomaly benchmarks, these security bugs/backdoors look **structurally identical** to normal control logic after synthesis (no rare triggers, no dead sinks, no ring oscillators). Workers receive **only** the flattened gate-level `netlist.v` + a natural-language security specification (`spec.md` defining 2–3 security invariants per IP) and must: (1) issue a `PASS` / `FAIL` verdict and exact violated-invariant set, and (2) emit formal Verilog assertion monitors (`monitors.json`) that are independently checked offline for **paired differential soundness** (must find a counterexample on the `buggy` netlist AND prove/pass on the held-out `clean` netlist).
- **Refusal Filtering**: `hmac_wrapper` (`case_01` buggy, `case_17` clean) triggered GPT safety-policy refusals on `spec.md`'s *"secret HMAC pre-hash"* phrasing (2/2 on NetX, 1/2 on Bare) and is excluded from the paired 18-case head-to-head comparison below.

#### Head-to-Head Comparison (`HackDAC-Sem-20`, Paired `n = 18` Non-Refused Cases across 9 RISC-V SoC IPs)

| Metric (Paired `n = 18`, 9 Buggy + 9 Clean) | **NetX-Semantic** (`GPT-6.2-Astra`) | **Bare-LLM** (`GPT-6.2-Astra`) | **NetX vs. Bare** |
| :--- | :---: | :---: | :---: |
| **Verdict Accuracy (`PASS`/`FAIL`)** | **18 / 18 (100.0%)** | 17 / 18 (94.4%) | **+5.6 pp** |
| **Vulnerable Recall (TPR)** | **9 / 9 (100.0%)** | 9 / 9 (100.0%) | Tied |
| **Clean Specificity (TNR / FP)** | **9 / 9 (100.0%, 0 FP)** | 8 / 9 (88.9%, 1 Clean FP) | **+11.1 pp (`dma/clean` fixed)** |
| **Exact Violated-Invariant Set Match** | **18 / 18 (100.0%)** | 17 / 18 (94.4%) | **+5.6 pp** |
| **Invariant Micro-F1 (`TP / FP / FN`)** | **1.0000 (`22 / 0 / 0`)** | 0.9565 (`22 / 2 / 0`) | **+0.0435 (0 FP)** |
| **Paired Clean-vs-Buggy Differential Proofs** | **22 / 22 (100.0%)** | 22 / 22 (100.0%) | Tied |
| **Output Tokens** | **81,768** | 115,369 | **−29.1%** |
| **Total Tokens** | **5.45M** | 9.23M | **−41.0%** |
| **Total API Cost** | **$10.67** | $14.76 | **−27.7%** |
| **Total Wall Time (`Median`)** | **2,215.7s (`109.4s`)** | 2,626.5s (`116.1s`) | **−15.6% (`−5.8%` med)** |

*Across all 18 paired runs, NetX-Semantic called `audit_semantic_lift` (18 times, 1 per design) and `audit_verify_invariants` (38 times — unbounded ABC PDR + BMC with exact reset-phase alignment).*

#### Complete 10-IP (`20`-Case) Breakdown (`HackDAC-Sem-20`)

| SoC IP (`Edition`) | Cells / FFs | CWEs | GT Bugs | NetX-Semantic (`Buggy / Clean`, `TP/FP`, Out, Wall) | Bare-LLM (`Buggy / Clean`, `TP/FP`, Out, Wall) | Paired? |
| :--- | :---: | :--- | :---: | :---: | :---: | :---: |
| `acct_wrapper` (`'21`) | 2,516 / 334 | `CWE-1419`, `CWE-1262` | 3 | **OK / OK** (`3/0`, `15.1k`, `320s`) | OK / OK (`3/0`, `18.5k`, `366s`) | Yes |
| `apb_gpio` (`'18`) | 3,434 / 544 | `CWE-1206`, `CWE-1207` | 3 | **OK / OK** (`3/0`, `12.2k`, `329s`) | OK / OK (`3/0`, `13.5k`, `290s`) | Yes |
| `axi_address_decoder_AR` (`'18`) | 10,777 / 1 | `CWE-20` | 1 | **OK / OK** (`1/0`, `5.1k`, `192s`) | OK / OK (`1/0`, `8.3k`, `203s`) | Yes |
| `commit_stage` (`'19`) | 964 / 0 | `CWE-1281` | 2 | **OK / OK** (`2/0`, `3.2k`, `103s`) | OK / OK (`2/0`, `5.6k`, `138s`) | Yes |
| `csr_regfile` (`'21`) | 17,450 / 2,081 | `CWE-1262`, `CWE-1242` | 3 | **OK / OK** (`3/0`, `11.5k`, `416s`) | OK / OK (`3/0`, `10.3k`, `278s`) | Yes |
| **`dma` (`'21`)** | 13,395 / 290 | `CWE-1262` | 2 | **OK / OK (`2/0`, `7.9k`, `265s`)** | **OK / FP (`2/2`, `22.3k`, `544s`)** | Yes |
| `reglk_wrapper` (`'21`) | 1,572 / 203 | `CWE-1232`, `CWE-1234` | 3 | **OK / OK** (`3/0`, `11.0k`, `232s`) | OK / OK (`3/0`, `15.2k`, `297s`) | Yes |
| `riscv_cs_registers` (`'18`) | 2,461 / 179 | `CWE-1220`, `CWE-1207` | 3 | **OK / OK** (`3/0`, `9.5k`, `198s`) | OK / OK (`3/0`, `12.9k`, `299s`) | Yes |
| `riscv_debug_unit` (`'18`) | 868 / 69 | `CWE-1298` | 2 | **OK / OK** (`2/0`, `6.1k`, `161s`) | OK / OK (`2/0`, `9.0k`, `211s`) | Yes |
| `hmac_wrapper` (`'21`) | 30,604 / 3,661 | `CWE-226`, `CWE-1239` | 2 | *GPT Policy Refusal (B & C)* | OK (B) / *GPT Policy Refusal (C)* | *Excl.†* |

**Why Bare-LLM failed on `dma/clean` (`case_02`)**: On the 13,395-cell AXI DMA controller, Bare-LLM manually hand-wrote Yosys/ABC miter harnesses across 66 shell calls (`392.0s`, `16.2k` output tokens, `$2.09`) and mis-encoded the reset/handshake timing for `INV_2` and `INV_3`, producing **2 spurious counterexamples on a clean design**. NetX's `audit_semantic_lift` exposed the exact word-level DMA register equations in 1 call and `audit_verify_invariants` discharged all 3 invariants with unbounded ABC PDR in `114.7s` (`3.6k` output tokens, `$0.53` — **3.4× faster and 4.5× fewer output tokens, 0 FP**).

---

### Hardware & Software Environment

All 222 paired evaluation runs (240 total runs including refused cases) were executed on the same CPU-only Linux host under bounded concurrency (`≤ 4` concurrent workers, strict process-group cleanup, per-worker memory watchdogs):

| Component | Environment |
| :--- | :--- |
| **OS & CPU** | `Debian GNU/Linux 12 (bookworm)`, `2 × AMD EPYC 9Y24` (CPU-only, no local GPU) |
| **Sandbox** | `bubblewrap (bwrap)` mount-namespace isolation, opaque `/tmp` task directories, zero network/web-search |
| **Model & Harness** | `GPT-6.2-Astra` (`reasoning_effort = high`) via Codex CLI (all 240 rollouts persisted with deep links) |
| **EDA & Formal Toolchain** | `Yosys 0.68+206`, `ABC 1.01`, `Bitwuzla`, `Z3 5.1.0`, `btormc`, `Icarus Verilog`, `Python 3.12.14` |

---

### References

- IEEE/ACM ICCAD 2025 CAD Contest Problem A: *Hardware Trojan Detection and Localization* (official hidden evaluation suite, Top-3 Result Summary, and contest report; Champion `cada1040` / **DeTrojan**).
- Jonathan Cruz, Yuanwen Huang, Pravin Mishra, and Swarup Bhunia, *"An Automated Configurable Trojan Insertion Framework for Dynamic Trust Benchmarks"* (**TRIT**), DATE 2018.
- Hassan Salmani, Mohammad Tehranipoor, and Ramesh Karri, *"On Design Vulnerability Analysis and Trust Benchmarks Development"* (**Trust-Hub**), ICCD 2013.
- Ghada Dessouky et al., *"HardFails: Insights into Software-Exploitable Hardware Bugs"* (**HACK@DAC '18/'19/'21** RISC-V SoC security benchmarks), USENIX Security 2019 & HACK@DAC repositories.
- NetX core combinational & sequential RTL recovery benchmarks: [`docs/benchmarks/README.md`](../benchmarks/README.md).
