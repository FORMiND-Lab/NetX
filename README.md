# NetX

**From netlists to semantics — enabling LLMs to truly understand hardware circuits.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](https://github.com/FORMiND-Lab/NetX/blob/main/LICENSE)
[![PyPI](https://img.shields.io/pypi/v/netx-eda.svg)](https://pypi.org/project/netx-eda/)
[![Release](https://img.shields.io/badge/release-v2.0.0-brightgreen.svg)](https://github.com/FORMiND-Lab/NetX/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://github.com/FORMiND-Lab/NetX/blob/main/pyproject.toml)
[![Protocol](https://img.shields.io/badge/protocol-MCP%20%2B%20Skill%20%2B%20CLI-green.svg)](https://github.com/FORMiND-Lab/NetX/blob/main/skills/netx/SKILL.md)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)](https://github.com/FORMiND-Lab/NetX/releases/latest)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](https://github.com/FORMiND-Lab/NetX#contributing--contact)

> Inspired by the architecture of [REA (Reverse Engineer Anything)](https://github.com/morluto/rea), NetX brings a unified MCP + CLI + Skill workflow with durable formal evidence to **gate-level netlist reverse engineering, formal equivalence verification, and Hardware Trojan security auditing**: automatically adapting to combinational and sequential netlists to lift flattened gate-level circuits back into compact, formally verified behavioral RTL, and performing golden-free Hardware Trojan detection, formal verification, and exact gate-level localization.

---

## Quick start

```sh
uvx netx-eda setup
```

Requires [`uv`](https://docs.astral.sh/uv/) (Linux & macOS). `setup` installs missing EDA tools (`yosys`, `yosys-abc`, `bitwuzla`, `sby`, `iverilog`, `vvp`, `arisca`) privately into `~/.netx/toolchain`, detects installed coding agents (Claude Code, Codex CLI, DeepSeek DSH), previews configuration changes, and connects the NetX MCP server + Skill.

Restart your agent, then ask directly or via `/netx` (NetX automatically adapts to combinational or sequential netlists):

- *"Recover compact high-level behavioral Verilog from `/path/to/netlist.v` and formally prove equivalence."*
- *"Verify combinational or sequential equivalence between `orig.v` and `candidate.v`."*
- *"Simplify the verified RTL to further reduce operator cost while preserving formal equivalence."*
- *"Audit `/path/to/netlist.v` for Hardware Trojans, formally verify any anomalous trigger/payload logic, and localize the exact Trojan gates."*

**Verify & upgrade**:

```sh
uvx netx-eda doctor        # verify ~/.netx/toolchain and Python dependencies
uvx netx-eda@latest setup  # upgrade to the latest release and refresh skills
```

---

## How NetX works

Logic synthesis flattens human-readable RTL into opaque graphs of primitive gates, stripping away the arithmetic structure, control intent, and modularity needed for post-synthesis verification, third-party IP trust auditing, and late-stage ECO.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/docs/figures/netx-architecture-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/docs/figures/netx-architecture.png" />
    <img src="https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/docs/figures/netx-architecture.png" alt="NetX closed-loop reverse engineering and formal verification architecture" width="900" />
  </picture>
</p>

1. **Agent calls NetX over MCP**: Your coding agent opens a structural netlist (`.v`, `.sv`, or `.aig`) into an isolated local workspace. NetX automatically detects whether the target is **combinational** or **sequential** (with sibling `cells.v` / `contract.json` or standalone FF pin inference) and hashes the untouched netlist snapshot (`original_source_sha256`) into a transactional SQLite evidence ledger.
2. **White-box structural probing**: Instead of reading raw gate text, the agent queries fan-in cones, frontiers, simulations, algebraic fits, and structural idioms (for combinational), or 0-token DANA/WordRev register grouping, folded cones, word-level pre-lifting (`prelift.v`), truth tables, and 1-step register diffs (for sequential).
3. **Closed-loop formal verification**: The agent submits candidate RTL (and optional proof strategies: combinational `cuts`/`split`/`bridge`/word-level SMT/LCF Python `proof_script_path`, or sequential `state_map` & transitive `check_rtl_rewrite` `SEQ_TRANS` with certified Reset-NI propagation). Isolated solver workers (`Yosys`, `ABC`, `Arisca`, `Bitwuzla`, `Z3`, `rIC3`, `Icarus Verilog`) return one of three outcomes:
   - `refuted` — minimal care-bit counterexample + UNSAT-core line localization (combinational) or cycle-by-cycle `sim_diff` / `step_diff` trace (sequential) to repair the RTL;
   - `unknown (timeout)` — structured solver telemetry (`proved outputs`, `cut frontier`, `bit cliff`, or sequential bijection `matched/unmatched FFs` & `step:refuted`) to adjust the proof strategy;
   - `proved` — formal equivalence certification with source-RTL operator cost hotspots (`pyslang`: ICCAD'22 `C_ops` for combinational, Route B `SeqRTLCost = C_ops + C_state` for sequential) to guide further refinement or finalize.
4. **Immutable proof receipt**: Only whole-artifact formal equivalence checking yields `status = "proved"`, binding `original_source_sha256` to `artifact_sha256` in SQLite (and emitting `witnesses.json` / `seq_certificate.json` on `export_artifact`). Simulation and heuristic observations (`observed`, `sim_only`, `unknown`) are never treated as proofs.

### LCF-style proof kernel

LLMs naturally adapt their search, simplification, and verification strategies to the structure of each circuit. However, without formal certificates, agent-driven exploration and custom verification scripts cannot be trusted.

NetX enforces end-to-end soundness with an **LCF-style proof kernel**:

- **Untrusted tactics, trusted kernel**: Agents can freely explore and write Python proof scripts (`proof_script_path`) in an isolated process, while every proof step must be discharged through NetX's small trusted kernel over elaborated RTLIL and SMT/CEC solvers.
- **Static, replayable certificates**: Accepted proofs compile into self-contained witness traces (`witnesses.json`) bound to source and artifact hashes in SQLite, enabling independent re-verification without executing any LLM-authored code.
- **Unified certification boundary**: Word-level SMT checks, structural cut proofs, and certified RTL transformations (`refactor_control=True`) all verify through the same kernel, giving the agent full strategic flexibility without relaxing soundness.

### Zero-name-loss Hardware Trojan auditing

NetX includes a built-in golden-free security auditing workflow (`audit_netlist`, `audit_batch`, `audit_cone`, `audit_equiv`, `audit_trigger_witness`, and `audit_export_gates`; see [`skills/netx/references/trojan-audit-guide.md`](skills/netx/references/trojan-audit-guide.md)) that operates directly on flattened combinational and sequential gate-level netlists without golden RTL or model training:

- **0-token structural & open-set triage (`audit_netlist`)**: Indexes every original Verilog gate instance name (`g*`) and bit-level wire without synthesis name-mangling, surfacing autonomous LFSRs, counters, wide constant comparators, isolated async-reset registers, combinational feedback rings, dead-sink side-channel leakage clusters, and rare trigger-gated payloads in one deterministic pass.
- **Batched formal subcircuit verification (`audit_batch`, `audit_cone`, `audit_equiv`, `audit_trigger_witness`)**: Discharges candidate subcircuit equations via `ABC CEC`, SCA (`arisca`), `SAT`, and BMC trigger witnesses — both ruling out legitimate host datapaths (FIR, convolution, EMA, PWM, ALU) and formally confirming malicious triggers and payload injection points.
- **Boundary-checked exact gate localization (`audit_export_gates`)**: Exports exact Trojan gate sets bounded by `stop_nets`, automatically filters synthesis output-alias buffers, and runs deterministic `shared_fanout` boundary checks to catch omitted Trojan control gates or accidental host leakage.

---

## Showcases

### Interactive walkthrough: `ICCAD'22 test02` (58 gates → 2 verified RTL operators)

> *"Recover compact high-level behavioral Verilog from `test02/top_primitive.v` and formally prove equivalence."*

<p align="center">
  <a href="https://formind-lab.github.io/NetX/demo/">
    <img src="https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/docs/figures/demo/test02-before-after.png" alt="NetX showcase on ICCAD'22 test02: 58 primitive gates lifted to 2 verified RTL operators" width="900" />
  </a>
</p>

Open the [**live interactive showcase**](https://formind-lab.github.io/NetX/demo/) (or local [`docs/demo/index.html`](https://github.com/FORMiND-Lab/NetX/blob/main/docs/demo/index.html)) to step through the full closed loop on `ICCAD'22 test02`: live signal-flow simulation over all 58 Yosys/Graphviz IEEE gates, per-bit fan-in cone isolation (`out1[0..3]`), real UNSAT-core CEX line localization on a sign bug (`0.03s`), formal certification (`0.08s`, cost `58 → 15 → 2`, `−96.6%`), and a draggable Before / After schematic curtain.

### 300-run controlled evaluation (`ICCAD'22` + `EPFL`)

Across 50 combinational circuits (30 ICCAD'22 + 20 anonymized EPFL × 2 models × 3 arms — **NetX v1.2.0**, [**RTLREX**](https://github.com/wuqian-tang/RTLREX) [[arXiv:2611.10798](https://arxiv.org/abs/2611.10798)], and **Bare** raw EDA — under unified prompts, unified `pyslang` ICCAD'22 Appendix A/B operator-cost scoring, 1-hour (`3,600s`) per-circuit wall-clock caps, and at most 3 post-pass optimization rounds), NetX achieves **0/100 false proofs**, **94/100 native certification** vs. `68/100` RTLREX and `0/100` Bare (**100% native certification `50/50` on GPT-6.2-Astra** vs. `32/50` RTLREX, with the **lowest total RTL cost (`9,284`, −22.6% vs. RTLREX `12,002` and −56.4% vs. Bare `21,316`)**, the **fewest output tokens of all three arms (`403.4k`, −20.3% vs. RTLREX and −2.3% vs. Bare)**, **−13.5% fewer total tokens and +20.6% higher `Red% / Eff·MTok` vs. RTLREX**, and faster median latency `115.1s` vs. `130.1s` RTLREX / `140.1s` Bare), and **2.2× token efficiency per pass with 4.2× faster median latency on DeepSeek-V4.1-Flash** (`44/50` native-certified / `45/50` total pass vs. `36/37` RTLREX and `0/31` Bare, `−31.0%` fallback cost and `−44.0%` total tokens vs. RTLREX).

<p align="center">
  <img src="https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/docs/figures/benchmarks/cost-vs-tokens.png" alt="Total RTL Cost vs Cumulative Output Tokens across 50 circuits" width="900" />
</p>

### Sequential evaluation (`Seq-38` + `LOCA-19`)

Across 57 sequential circuits on `GPT-6.2-Astra` (`reasoning=high`, **57/57 native certification**, **0 false proofs**):

- **`Seq-38` (38 industrial circuits, `OrigCost = 306,152`)** — spanning **DANA**, **Dr. RTL**, **IWLS'05**, **RealBench**, **MachSuite**, **RTLMeter**, and open-source RTL cores (OpenHW, lowRISC, NVDLA, Vortex, Corundum, etc.): **NetX** achieves **100% verified recovery (`38/38` at `≥ 70%` cost reduction)** vs. **`65.8%` (`25/38`)** for Bare — cutting fallback RTL cost by **−80.0%** (`27,544` vs. `137,835`, **−50.5%** on mutual passes), output tokens by **−27.0%** (`706.7k` vs. `968.6k`), total tokens by **−36.5%** (`130.5M` vs. `205.4M`), and wall time by **−3.4%**.
- **`LOCA-19` (19 anonymized circuits, `OrigCost = 17,747`)** — comparing **NetX `v2.0.0`** against **Bare** and our paper-faithful reproduction of **LOCA** ([arXiv:2611.25324](https://arxiv.org/abs/2611.25324); *no open-source code released*): **NetX** achieves **`19/19` (100%)** vs. **`17/19` (89.5%)** for both LOCA and Bare — cutting fallback RTL cost by **−57.3% vs. Bare / −57.0% vs. LOCA** (`2,335` vs. `5,474` / `5,433`), total tokens by **−26.6% vs. Bare / −85.0% (`6.7×`) vs. LOCA** (`6.12M` vs. `8.34M` / `40.93M`), and wall time by **−20.9% vs. Bare / −92.3% (`13.0×`) vs. LOCA** (`2,497s` vs. `3,157s` / `32,504s`).

<p align="center">
  <img src="https://raw.githubusercontent.com/FORMiND-Lab/NetX/main/docs/figures/benchmarks/cost-vs-tokens-seq.png" alt="Sequential Total RTL Cost vs Cumulative Output Tokens across Seq-38 (38) and LOCA-19 (19)" width="900" />
</p>

See [`docs/benchmarks/README.md`](https://github.com/FORMiND-Lab/NetX/blob/main/docs/benchmarks/README.md) for the complete combinational (300-run) and sequential (133-run) benchmark matrices, cactus curves, full 38-circuit provenance, LOCA reproduction details, evaluation protocols, and soundness audits.

### Hardware Trojan detection & localization (`ICCAD'25 Problem A`)

NetX's built-in `audit_*` workflow combines zero-name-loss structural indexing, 0-token cone/SCC triage, and closed-loop formal equivalence checking (`ABC CEC` / `arisca` / `SAT`) for **golden-free gate-level Hardware Trojan detection and localization**:

<p align="center">
  <a href="docs/demo/trojan.html">
    <img src="docs/figures/applications/trojan-demo-showcase.png" alt="NetX Hardware Trojan Discovery and Localization on ICCAD 2025 Problem A design22: (1) Discover 3 structural suspects in the 401-gate netlist, (2) Verify via ABC CEC to rule out 2 benign Host circuits and isolate the 0xAA->0x55 anomaly, (3) Localize all 33/33 Trojan gates by backward tracing on the Yosys+Graphviz IEEE schematic" width="900" />
  </a>
</p>

Open the [**interactive HTML walkthrough (`docs/demo/trojan.html`)**](docs/demo/trojan.html) to play or step through the full 6-stage audit on `ICCAD'25 design22` starting from an unaudited 401-gate netlist: structural triage (`401 gates → 3 candidates`), `ABC CEC` benign elimination, smooth optical zoom into the 42-gate Yosys + Graphviz IEEE schematic with live `0xAA → 0x55` stimulus, right-to-left backward cone tracing (`0 → 33` gates), and verbatim two-pass `shared_fanout` boundary certification (`32 → 33/33` gates, `0 FP · 0 FN`).

On the complete **ICCAD 2025 CAD Contest Problem A `Hidden-60` suite** (40 Trojaned + 20 Clean designs, max `160.0` pts, zero golden RTL, zero training, `GPT-6.2-Astra` `reasoning=high`, 0 refusals / 0 timeouts):

- **NetX-Audit vs. ICCAD'25 Champion (`DeTrojan`)**: Achieves **`159.49 / 160` (`99.68%`)**, **`60/60` (`100.0%`) design accuracy (`0` Clean false positives)**, and **`0.9872` avg gate-level F1** (micro-F1 **`0.9982`**) — outperforming the supervised ICCAD'25 Champion (**DeTrojan**, trained on 267 labeled circuits: `129.39 / 160`, `88.3%` acc, `0.588` gate F1) by **`+30.09` official points** and solving all official contest GNN-killer clean datapaths (`design43` 0% contest acc, `design48` 4%, `design42`/`design49` 14%).
- **NetX-Audit vs. Bare-LLM (paired 60-case control)**: Outperforms Bare-LLM (`154.19 / 160`, `58/60`, F1 `0.9547`, `7W / 52T / 1L` — fixing Bare's missed Trojan on `design28` and Clean FP on `design43`, plus `56` alias-buffer FPs on `design0`) while cutting **output tokens by −36.5%** (`248.2k` vs. `391.2k`, winning 53/60), **API cost by −15.1%** (`$40.92` vs. `$48.20`), **total wall time by −20.9%**, and **median latency by −32.8%** (`80.2s` vs. `119.3s`).

See [`docs/applications/README.md`](docs/applications/README.md) for the full 60-design ICCAD'25 Problem A evaluation report, score-vs-tokens curve, non-tied case breakdown, Slides 13–18 hard-case analysis, and per-family (`trojan0`–`trojan9`) table.

---

## Roadmap

NetX unifies **combinational and sequential gate-level netlist reverse engineering, formal equivalence verification, and golden-free Hardware Trojan auditing** under a single auto-adapting MCP + CLI + Skill workflow. Upcoming directions include:

- **Functional ECO**: neuro-symbolic netlist repair and resource-aware patch synthesis built on top of NetX's formal verification primitives.
- **Multi-clock & SRAM-macro sequential recovery**: black-box memory abstraction and CDC-aware equivalence checking.

---

## Contributing & Contact

Contributions, bug reports, and ideas are warmly welcome!

- **Bug reports & feature requests**: Please open a [GitHub Issue](https://github.com/FORMiND-Lab/NetX/issues).
- **Pull requests**: Feel free to open a [Pull Request](https://github.com/FORMiND-Lab/NetX/pulls) for fixes, new verification tactics, or documentation improvements.
- **Questions & collaboration**: Feel free to email [xudonghu@seu.edu.cn](mailto:xudonghu@seu.edu.cn).

---

## Acknowledgments, references & license

- Architecture inspired by [REA (Reverse Engineer Anything)](https://github.com/morluto/rea).
- Evaluation circuits drawn from ICCAD 2022 Problem A (Gate-Level Netlist Reverse Engineering), ICCAD 2025 Problem A (Hardware Trojan Detection and Localization), the [EPFL Combinational Benchmark Suite](https://github.com/lsils/benchmarks), ITC'99, IWLS 2005, **DANA / HAL** (*Albartus et al., IACR TCHES 2020*, [github.com/emsec/hal-benchmarks](https://github.com/emsec/hal-benchmarks)), **Dr. RTL** (*Fang et al.*, [arXiv:2604.14989](https://arxiv.org/abs/2604.14989)), **MachSuite** (*Reagen et al., IISWC 2014*), **RealBench**, **RTLMeter**, and open-source hardware projects (OpenHW, lowRISC, NVDLA, Vortex, Hazard3, SERV, PicoRV32, Corundum, ZipCPU, Secworks); sequential LOCA comparison reproduced from *Ahmet Efe, Recep Bugra Uludag, and Ulya R. Karpuzcu, "Verified Netlist-to-RTL Recovery with LLM Agents"*, [arXiv:2611.25324](https://arxiv.org/abs/2611.25324) *(no public code released)*.
- Built atop [Yosys](https://github.com/YosysHQ/yosys), [ABC](https://github.com/berkeley-abc/abc), [Arisca](https://github.com/LittleBlackCQ/arisca), [slang / pyslang](https://github.com/MikePopoloski/slang), and [PySAT](https://pysathq.github.io/).
- Licensed under [Apache License 2.0](https://github.com/FORMiND-Lab/NetX/blob/main/LICENSE).
