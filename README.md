<div align="center">

<h1>NetX</h1>

<p><strong>From netlists to semantics.</strong></p>

<p>
  Give your coding agent a gate-level netlist.<br />
  Recover readable behavioral RTL and formally prove equivalence — with built-in downstream workflows such as golden-free Hardware Trojan auditing.
</p>

<p>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-18181B?style=flat-square" alt="License: Apache-2.0" /></a>
  <a href="https://pypi.org/project/netx-eda/"><img src="https://img.shields.io/pypi/v/netx-eda?style=flat-square&color=15803D" alt="PyPI" /></a>
  <a href="pyproject.toml"><img src="https://img.shields.io/badge/python-3.10%2B-3F3F46?style=flat-square" alt="Python 3.10+" /></a>
  <a href="docs/guides/installation.md"><img src="https://img.shields.io/badge/platform-Linux%20%7C%20macOS-52525B?style=flat-square" alt="Platform: Linux | macOS" /></a>
  <a href="skills/netx/SKILL.md"><img src="https://img.shields.io/badge/interface-MCP%20%C2%B7%20CLI%20%C2%B7%20Skill-18181B?style=flat-square" alt="Interface: MCP, CLI, Skill" /></a>
</p>

<p>
  <a href="#quick-start">Quick Start</a> ·
  <a href="#what-netx-can-do">Capabilities</a> ·
  <a href="#interactive-showcases">Showcases</a> ·
  <a href="#how-netx-works">How It Works</a> ·
  <a href="#documentation">Documentation</a>
</p>

<br />

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/figures/netx-hero-dark.png" />
  <source media="(prefers-color-scheme: light)" srcset="docs/figures/netx-hero.png" />
  <img src="docs/figures/netx-hero.png" alt="NetX turns a 190-primitive flattened sequential gate-level netlist into a formally proved 12-bit up/down counter in readable behavioral Verilog" width="900" />
</picture>

</div>

---

## Quick Start

Requires **Linux or macOS**, **Python 3.10+**, and [`uv`](https://docs.astral.sh/uv/). Works with **Claude Code**, **Codex CLI**, **DeepSeek DSH**, and any local MCP-compatible coding agent.

**Core framework (`netx-eda v2.0.0` from PyPI — combinational & sequential RTL recovery, formal equivalence, verified simplification)**:

```sh
uvx netx-eda setup
```

**With Hardware Trojan auditing (`trojan` branch source checkout — adds golden-free `audit_*` tools)**:

```sh
git clone -b trojan https://github.com/FORMiND-Lab/NetX.git
cd NetX
uv sync
uv run netx setup
```

> `setup` installs local EDA solvers privately into `~/.netx/toolchain`, detects installed coding agents, previews configuration changes, and connects the NetX MCP server and Skill. Restart your coding agent when finished. See [Installation & Setup](docs/guides/installation.md) for toolchain details, `--agent generic`, upgrades, `doctor`, and troubleshooting.

### Try asking your agent

Once connected, prompt your agent directly (or invoke `/netx`):

- *"Recover readable behavioral Verilog from `/path/to/netlist.v` and formally prove equivalence."*
- *"Verify combinational or sequential equivalence between `orig.v` and `candidate.v`."*
- *"Simplify the verified RTL to reduce operator cost while preserving formal equivalence."*
- *"Audit `/path/to/netlist.v` for Hardware Trojans, verify any anomalous trigger or payload logic, and localize the exact Trojan gates."*

---

## What NetX Can Do

NetX is a **core framework for gate-level netlist semantic recovery and formal verification**, together with **downstream security and EDA workflows** built on the same structural analysis and formal solver primitives.

### Core Framework

Auto-detects combinational and sequential targets (`.v`, `.sv`, `.aig`) along with optional sibling `cells.v` and `contract.json` files:

| Capability | Input | What You Get | Formal Evidence |
| :--- | :--- | :--- | :--- |
| **Combinational reverse engineering** | Flattened `.v`, `.sv`, or `.aig` | Compact, readable behavioral Verilog | Whole-circuit CEC / SMT / SCA proof receipt (`witnesses.json`) |
| **Sequential RTL recovery** | Gate-level sequential netlist (`DFF`s) | Word-level `always @(posedge clk)` RTL | Unbounded SEC + register bijection & Reset-NI certificate (`seq_certificate.json`) |
| **Formal equivalence verification** | Original netlist + candidate RTL | `proved`, `refuted`, or `unknown` verdict | Counterexample + UNSAT-core lines (comb.) or cycle-by-cycle `sim_diff` (seq.) |
| **Verified RTL simplification** | Verified behavioral RTL | Lower-cost refactored RTL (`pyslang` audit) | Transitive equivalence rewrite (`check_rtl_rewrite`, `SEQ_TRANS`) |

### Downstream Applications

- **Hardware Trojan detection & gate-level localization** *(available on `trojan`)*: Runs **golden-free** directly on flattened gate-level Verilog by **reusing NetX's structural analysis, agent-guided semantic reasoning, and local formal verification** — without requiring whole-circuit RTL recovery first. Zero-token structural triage flags anomalous cones, local formal checks (`ABC CEC` + bounded model checking) prove trigger and payload semantics, and backward boundary tracing (`shared_fanout = 0`) exports exact original Verilog Trojan gate instances.
- **Extensible to future EDA tasks**: The same structural probing, semantic lifting, and formal verification kernel naturally extends to **Functional ECO**, **IP auditing**, and **verified circuit optimization**.

---

## Interactive Showcases

### Core RTL Recovery — `ICCAD'22 test02`

> *"Recover compact high-level behavioral Verilog from `test02/top_primitive.v` and formally prove equivalence."*

<p align="center">
  <a href="https://formind-lab.github.io/NetX/demo/">
    <img src="docs/figures/demo/test02-before-after.png" alt="NetX RTL recovery showcase on ICCAD'22 test02: 58 primitive gates lifted to 2 verified RTL operators" width="900" />
  </a>
</p>

NetX lifts a **58-gate** flattened carry-save netlist into **`assign out1 = (in1 * in2) + in3;`** (**2 RTL operators**, **−96.6%** cost). In the walkthrough, NetX isolates per-bit fan-in cones (`out1[0..3]`), catches a sign bug via UNSAT-core counterexample localization, and certifies whole-circuit equivalence against the untouched gate netlist.

[Explore live interactive demo](https://formind-lab.github.io/NetX/demo/) · [Local HTML](docs/demo/index.html) · [View benchmark results](docs/benchmarks/README.md)

---

### Downstream Application: Hardware Trojan Auditing — `ICCAD'25 design22`

> *"Audit `design22.v` for Hardware Trojans without golden RTL, verify any suspicious subcircuits, and export the exact Trojan gates."*

<p align="center">
  <a href="docs/demo/trojan.html">
    <img src="docs/figures/applications/trojan-demo-showcase.png" alt="NetX Hardware Trojan discovery, verification, and localization on ICCAD 2025 Problem A design22: 401 gates to 3 structural candidates to 33/33 localized Trojan gates" width="900" />
  </a>
</p>

Starting from an unaudited **401-gate** sequential netlist with zero golden RTL, NetX flags **3 structural candidates**, uses formal cone equivalence (`ABC CEC`) to rule out **2 benign Host circuits**, and isolates a 2-cycle **`0xAA → 0x55`** trigger feeding Host output `n245`. Backward tracing from cut `n6` and a `shared_fanout` boundary check catch an omitted private reset inverter (`g6`), localizing all **33 / 33 Trojan gates** (`0 FP · 0 FN`).

[Interactive HTML walkthrough (open locally from repo)](docs/demo/trojan.html) · [View evaluation report](docs/applications/README.md)  
<sub>*Open `docs/demo/trojan.html` locally in a browser from a cloned checkout (hosted GitHub Pages link will go live after `trojan` merges to `main`).*</sub>

---

## How NetX Works

NetX couples **deterministic structural analysis**, **agent-guided semantic lifting**, and **local formal verification** in one counterexample-guided loop:

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/figures/netx-architecture-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/figures/netx-architecture.png" />
    <img src="docs/figures/netx-architecture.png" alt="NetX core architecture on ICCAD'22 test02: Gate-Level Netlist to Structural Analysis, Agent-Guided Semantic Recovery, Formal Verification miter with local counterexample feedback, and Verified Behavioral RTL" width="900" />
  </picture>
</p>

1. **Gate-level netlist ingestion**: Loads flattened `.v`, `.sv`, or `.aig` netlists and binds an immutable hash (`original_source_sha256`) to the untouched source.
2. **Structural analysis**: Runs deterministic 0-token fan-in cone extraction, register grouping, and structural probing before spending LLM tokens.
3. **Agent-guided semantic recovery**: Your coding agent queries compact cones over MCP, recognizes arithmetic and control structures, and synthesizes candidate behavioral RTL.
4. **Formal verification & counterexample refinement**: Local solvers (`Yosys`, `ABC`, `Arisca`, `Bitwuzla`, `Z3`, `rIC3`, `SBY`, `Icarus Verilog`) check the candidate against the original netlist. Concrete counterexamples (`refuted`) and structured solver telemetry (`unknown`) loop straight back to the agent for targeted refinement.
5. **Verified behavioral RTL**: Once formally discharged (`proved`), NetX emits compact behavioral Verilog backed by a replayable equivalence certificate — and optionally simplifies operator cost while preserving transitive equivalence.

Downstream workflows such as **Hardware Trojan auditing** reuse these same structural probing, semantic reasoning, and local formal verification primitives directly on suspicious subcircuits without needing whole-circuit RTL recovery first.

---

## Formal Verification & Trust Model

**The agent proposes an explanation. NetX checks it against the circuit.**

| Outcome | Meaning | Returned Evidence |
| :--- | :--- | :--- |
| **`proved`** | Formally discharged against the original netlist | Hash-bound SQLite receipt (`orig_sha256 ↔ rtl_sha256`), `pyslang` cost audit, replayable certificate |
| **`refuted`** | Concrete functional mismatch found | Minimal counterexample + UNSAT-core lines (comb.) or `sim_diff` / `step_diff` trace (seq.) |
| **`unknown`** | Solver budget exhausted | Structured telemetry (`proved outputs`, `cut frontier`, `bit cliff`, matched/unmatched FFs) |

- **LCF-style trusted kernel**: Agent exploration and custom Python proof scripts (`proof_script_path`) stay untrusted; every primitive obligation discharges through NetX's trusted kernel into static, replayable certificates.
- **Explicit epistemic boundaries**: Structural triage (`audit_netlist`) and simulation (`sim_only`) are never treated as formal proofs; cone checks (`audit_equiv`) prove subcircuit behavior and bounded BMC checks finite-cycle reachability; only whole-artifact checks yield `status = "proved"`.

See [Formal Verification & Trust Model](docs/guides/verification.md) for full details.

---

## Documentation

| Topic | Document |
| :--- | :--- |
| **Installation, channels & toolchain** | [`docs/guides/installation.md`](docs/guides/installation.md) |
| **Formal verification & trust model** | [`docs/guides/verification.md`](docs/guides/verification.md) |
| **Agent Skill & MCP routing overview** | [`skills/netx/SKILL.md`](skills/netx/SKILL.md) |
| **Combinational proof strategies** | [`skills/netx/references/strategy-guide.md`](skills/netx/references/strategy-guide.md) |
| **Sequential recovery & SEC guide** | [`skills/netx/references/sequential-guide.md`](skills/netx/references/sequential-guide.md) |
| **Hardware Trojan auditing workflow** | [`skills/netx/references/trojan-audit-guide.md`](skills/netx/references/trojan-audit-guide.md) |
| **Combinational & sequential benchmarks** | [`docs/benchmarks/README.md`](docs/benchmarks/README.md) |
| **Hardware Trojan evaluation report (`ICCAD'25`)** | [`docs/applications/README.md`](docs/applications/README.md) |
| **Interactive demos** | [RTL recovery (live)](https://formind-lab.github.io/NetX/demo/) · [RTL recovery (local)](docs/demo/index.html) · [Trojan audit (local)](docs/demo/trojan.html) |

---

## FAQ

<details>
<summary><strong>What netlist formats does NetX support?</strong></summary>

`open_target` supports combinational and sequential `.v`, `.sv`, and `.aig` netlists (with optional sibling `cells.v` / `contract.json`). Hardware Trojan auditing (`audit_netlist`) parses flattened gate-level `.v` files directly without `cells.v`.
</details>

<details>
<summary><strong>Do I need golden RTL?</strong></summary>

No. Both RTL recovery and Hardware Trojan auditing run **golden-free** from the target netlist alone. Existing RTL can also be checked directly via formal equivalence verification.
</details>

<details>
<summary><strong>Does Hardware Trojan auditing require full RTL recovery first?</strong></summary>

No. Trojan auditing reuses NetX's 0-token structural analysis, semantic reasoning, and local formal verification directly on suspicious subcircuits and cone cuts without lifting the entire host netlist to RTL.
</details>

<details>
<summary><strong>Which coding agents are supported?</strong></summary>

`netx setup` auto-detects **Claude Code**, **Codex CLI**, and **DeepSeek DSH**; any other local MCP client connects via `netx setup --agent generic`.
</details>

<details>
<summary><strong>What happens when a solver times out?</strong></summary>

NetX returns `unknown` — never a false proof — with structured solver telemetry (proved outputs, cut frontier, bit cliff, or FF match status) so the agent can refine its proof strategy.
</details>

<details>
<summary><strong>Does my netlist leave my machine?</strong></summary>

All EDA parsing, AIG snapshots, formal solvers, and SQLite ledgers run strictly **locally**. Compact tool outputs returned over stdio MCP (dossiers, cone summaries, candidate RTL, diagnostics) are sent by your coding agent to its configured LLM API provider unless you use a local model.
</details>

---

## Roadmap

Core combinational & sequential RTL recovery, formal equivalence verification, verified RTL simplification, and downstream Hardware Trojan auditing are built in today. Upcoming directions:

- **Functional ECO**: neuro-symbolic netlist repair and resource-aware patch synthesis atop NetX's structural and formal kernel.
- **IP auditing & verified circuit optimization**: extending semantic lifting and equivalence-preserving rewrites to broader post-synthesis workflows.
- **Multi-clock & SRAM-macro sequential recovery**: black-box memory abstraction and CDC-aware sequential equivalence checking.

---

## Contributing & Contact

Contributions, bug reports, and ideas are welcome:

- **Issues & feature requests**: [GitHub Issues](https://github.com/FORMiND-Lab/NetX/issues)
- **Pull requests**: [GitHub Pull Requests](https://github.com/FORMiND-Lab/NetX/pulls)
- **Email**: [xudonghu@seu.edu.cn](mailto:xudonghu@seu.edu.cn)

---

## Acknowledgments & License

- Workflow architecture inspired by [REA (Reverse Engineer Anything)](https://github.com/morluto/rea).
- Built atop [Yosys](https://github.com/YosysHQ/yosys), [ABC](https://github.com/berkeley-abc/abc), [Arisca](https://github.com/LittleBlackCQ/arisca), [Bitwuzla](https://bitwuzla.github.io/), [Z3](https://github.com/Z3Prover/z3), [slang / pyslang](https://github.com/MikePopoloski/slang), [PySAT](https://pysathq.github.io/), and [Icarus Verilog](https://steveicarus.github.io/iverilog/).
- Showcases and evaluation suites draw from ICCAD 2022 Problem A, ICCAD 2025 Problem A, the [EPFL Combinational Benchmark Suite](https://github.com/lsils/benchmarks), DANA / HAL, Dr. RTL, IWLS'05, ITC'99, MachSuite, RealBench, RTLMeter, and open-source RTL cores (see [`docs/benchmarks/README.md`](docs/benchmarks/README.md) and [`docs/applications/README.md`](docs/applications/README.md) for full provenance).
- Licensed under the [Apache License 2.0](LICENSE).
