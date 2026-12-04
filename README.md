# NetX

**Reverse engineer gate-level netlists and synthesize functional ECO patches with AI coding agents — backed by formal proofs, immutable evidence, and local EDA solvers.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Protocol](https://img.shields.io/badge/protocol-MCP%20%2B%20Skill%20%2B%20CLI-green.svg)](skills/netx/SKILL.md)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)](scripts/install.sh)

> **Design Inspiration & Attribution — [REA](https://github.com/morluto/rea)**
>
> NetX's architecture, local-first investigation workflow, and MCP + CLI + Skill packaging are explicitly inspired by and adapted from **[REA (Reverse Engineer Anything)](https://github.com/morluto/rea)** by [@morluto](https://github.com/morluto) (inspected at [`40b9c03f`](https://github.com/morluto/rea/tree/40b9c03f996270e944ff07cafb63be15ce903708) and `6.10.1`). Where REA connects AI agents to binary/application reverse-engineering engines with structured evidence and explicit limitations, NetX brings that same disciplined architecture to **gate-level hardware netlists, formal combinational equivalence verification, RTL simplification, and functional ECO**. NetX is an architectural adaptation for circuits, not a fork of REA.

---

## Why NetX?

AI coding agents are great at reasoning over hardware patterns, writing Python graph-analysis scripts, and refactoring RTL — but without formal tooling they hallucinate semantics, break edge cases, or stall on large synthesized netlists.

NetX bridges AI agents (**Claude Code**, **OpenAI Codex CLI**, **DeepSeek Harness / DSH**, or any MCP client) and human engineers to deterministic EDA and formal-verification engines (**Yosys**, **ABC**, **Arisca**, **Bitwuzla**, **PySAT**, **pyslang**):

- **Local-first & private**: Everything runs locally on your machine; netlists and proof artifacts never leave your workspace.
- **Proof-backed, never guess-backed**: `candidate`, `observed`, `sim_only`, and `unknown` are *never* treated as proofs — only independent whole-artifact formal certification (`status = "proved"`) establishes equivalence.
- **One shared durable engine**: CLI, MCP server, and built-in agent all drive the exact same `Investigation` application, transactional SQLite evidence ledger, and isolated disposable worker processes.
- **One-sentence usability**: Ships with a portable Agent Skill ([`skills/netx/SKILL.md`](skills/netx/SKILL.md)) and file-path-friendly MCP tools so users can start an end-to-end recovery or ECO workflow with a single sentence.

> **Practical note on model strength**: NetX's formal verifier guarantees **zero false proofs** regardless of which LLM drives it. On small-to-medium circuits and standard arithmetic/control blocks, built-in idioms and portfolio solvers often converge automatically; on large, deeply synthesized nonlinear netlists (tens to hundreds of thousands of gates), semantic recovery quality scales strongly with the reasoning capability of the host coding agent.

---

## Demo

> *"Recover compact high-level behavioral Verilog from `test02/top_primitive.v` (58 primitive gates) and formally prove equivalence."*

<p align="center">
  <a href="https://formind-lab.github.io/NetX/demo/">
    <img src="docs/figures/demo/test02-before-after.png" alt="NetX Before and After Walkthrough on ICCAD'22 test02: 58 primitive gates to 2 verified RTL operators" width="900" />
  </a>
</p>

- **Interactive walkthrough**: Launch the [**live interactive demo**](https://formind-lab.github.io/NetX/demo/) (or open [`docs/demo/index.html`](docs/demo/index.html) locally) to step through all 5 stages with live signal-flow simulation across the 58 Yosys/Graphviz IEEE gates, per-bit cone isolation, UNSAT-core CEX line localization, and a draggable Before / After curtain.
- **Closed loop on `ICCAD'22 test02`**: `open_target` (locks immutable `source_sha256`) → `cone` → `check_artifact` (refutes sign bug with minimal CEX + Line 8 localization in `0.03s`) → `check_artifact` (`proved`, `0.08s`, cost `15`) → cost rewrite (`58 → 15 → 2`, `−96.6%`, proved equivalent across all `4,096` input vectors).

---

## Quick Start

### 1. Probe-First One-Command Install & Agent Setup

Run the installer from the repository checkout. It probes your local machine first, reuses existing EDA binaries (`yosys`, `yosys-abc`, `arisca`, `bitwuzla`), installs only what is missing together with `netx[all]`, and registers NetX's MCP server and Skill into your coding agents:

```sh
git clone https://github.com/FORMiND-Lab/NetX.git
cd NetX

# Install toolchain + Python package, and register MCP + Skill for Claude Code, Codex, and DSH:
bash scripts/install.sh --agents claude,codex,dsh

# Or install NetX + missing EDA tools without modifying agent configs:
bash scripts/install.sh

# Probe local environment only (no modifications):
bash scripts/install.sh --check-only
```

Prefer manual Python setup with [`uv`](https://docs.astral.sh/uv/) (Python 3.12+ for all extras, `yosys` and `yosys-abc` on `PATH`)?

```sh
uv sync --all-extras --locked
.venv/bin/netx doctor
```

### 2. Restart Your Agent & Ask in One Sentence

After restarting Claude Code, Codex CLI, or DeepSeek Harness (DSH), invoke NetX naturally (or via `/netx`):

- *"Recover compact high-level behavioral Verilog from `/path/to/top_primitive.v` and formally prove equivalence."*
- *"Verify combinational equivalence between `orig.v` and `candidate.v`."*
- *"Audit and reduce the operator cost of `candidate.v` while keeping a formal proof."*
- *"Synthesize a minimal functional ECO patch for `G1.v` (old spec `R1.v`, golden `R2.v`)."*

---

## What NetX Can Analyze

| Task | Supported Inputs | Key Capabilities | Certification Boundary |
| :--- | :--- | :--- | :--- |
| **Gate-Level Reverse Engineering** | Structural Verilog (`.v` primitives / Yosys gate cells), combinational AIGER (`.aig`/`.aag` via `structural_view=True`) | Mixed bit/word IR, white-box cone/frontier inspection, simulation & fitting, automatic idiom/arithmetic/portfolio recovery, official Appendix A/B cost audit | Independent Yosys lowering + whole-artifact hybrid formal proof (`ABC cec`, exact polynomial / SCA via Arisca) |
| **Formal Equivalence & Proof Strategies** | Any two closed two-state combinational Verilog modules | Fast `sim_only` screening + fault localization (minimal care-bit CEX cube & suspect lines), `timeout_telemetry`, declarative `strategy: {cuts, split, bridge}`, Assume-Guarantee `invariant` cuts, automatic **Same-Cone Cut-Stitching** | Untrusted hints/cuts/strategies are independently certified; solver `unknown`/timeout always fails closed |
| **RTL Cost Simplification** | Previously proved RTL artifact in the same session | Exact Appendix A/B `pyslang` operator cost breakdown (`top_cost_lines`), `check_rtl_rewrite`, `pack_weighted_sum` | Transitive equivalence proof anchored to the original proved `evidence_id` and `artifact_sha256` |
| **Functional & Weighted ECO** | `G1.v` + `R1.v` + `R2.v` (`eco`), or `F.v` + `G.v` + `weight.txt` (`eco-weighted`) | Guided functional ECO, sequential/joint resource-aware rectification, `improve_patch`, exact SAT lower-bound certification (`prove_eco_bound`) | Whole-patch CEC (`cec = equiv`) against golden; support proofs never substitute for whole-patch equivalence |

**Explicit Scope & Limitations**: NetX certifies **closed, acyclic, two-state combinational equivalence** (and explicit step-view transition relations where configured). Clocked sequential equivalence across resets, multiple clock domains, latches, black boxes, preprocessor directives, and four-state `X`/`Z` semantics are explicitly outside proof scope and rejected fail-closed.

---

## Setting Up Your Agent (MCP + Skill)

NetX ships with a production async stdio MCP server (`netx-mcp` / `python -m netx.server.mcp`) and a portable Agent Skill ([`skills/netx/SKILL.md`](skills/netx/SKILL.md) + [`skills/netx/references/strategy-guide.md`](skills/netx/references/strategy-guide.md)).

### Automatic Registration (`netx setup-agent`)

Preview (default) or install (`--install`) both the MCP server entry (with detected absolute binary paths and `NETX_ALLOW_EXPORT_PATH=1`) and `SKILL.md`:

```sh
# Claude Code (~/.claude.json + ~/.claude/skills/netx)
.venv/bin/netx setup-agent --agent claude --install

# OpenAI Codex CLI (~/.codex/config.toml with tool_timeout_sec=600 + ~/.agents/skills/netx)
.venv/bin/netx setup-agent --agent codex --install

# DeepSeek Harness / DSH (idempotently merges into ~/.dsh/profiles/desktop/cordis.patch.yml + ~/.dsh/skills/netx)
.venv/bin/netx setup-agent --agent dsh --install
# Or target another DSH profile:
.venv/bin/netx setup-agent --agent dsh --dsh-profile web --install

# Preview configurations without modifying any files:
.venv/bin/netx setup-agent --agent all
```

### Generic MCP Client Configuration

For any other stdio MCP client (Cursor, Windsurf, custom harnesses):

```json
{
  "mcpServers": {
    "netx": {
      "command": "/absolute/path/to/NetX/.venv/bin/python",
      "args": ["-m", "netx.server.mcp"],
      "env": {
        "NETX_WORKSPACE": "/absolute/path/to/netx-workspace",
        "NETX_RESPONSE_VIEW": "compact",
        "NETX_ALLOW_EXPORT_PATH": "1"
      }
    }
  }
}
```

### MCP Tool Surface

| Category | Tools | Purpose |
| :--- | :--- | :--- |
| **Ergonomic File-Path Workflow** | `check_environment`, `open_target`, `audit_rtl_cost`, `check_rtl`, `check_rtl_rewrite`, `recover_rtl`, `export_artifact` | Pass `verilog_path` directly on disk (no copying huge RTL through LLM context), auto-apply size-scaled timeouts, fast `sim_only` screening, declarative proof `strategy`, and 120s baseline `recover_rtl` probes |
| **Symbolic Ops & Immutable Ledger** | `operations`, `invoke`, `invoke_batch`, `list_sessions`, `inspect_evidence`, `list_evidence`, `list_unknowns`, `record_unknown`, `update_unknown`, `list_unknown_registry`, `export_evidence_bundle` | Schema-discovered atomic symbolic operations (`cone`, `frontier`, `simulate`, `fit_linear`, `propose_shifted_hierarchy`, `solve`, `prove_eco_bound`, etc.) and auditable SQLite evidence queries |

### Production Server Reliability

- **Non-blocking async runtime**: All tools run asynchronously off the event loop so lightweight metadata/status calls (`check_environment`, `operations`, `list_sessions`, `audit_rtl_cost`, `list_evidence`) remain responsive even while formal proofs are running.
- **Heavy-proof concurrency limiting**: `NETX_MAX_CONCURRENT_PROOFS` (default `3`) bounds concurrent heavy proof/recovery workers under multi-agent load without throttling lightweight calls.
- **Progress heartbeats & process-tree cancellation**: Long calls emit periodic MCP progress notifications and immediately kill the isolated worker process group (`yosys`/`abc`/`arisca`) if the client cancels the request.
- **Built-in rotating server log**: Automatically writes lifecycle, queueing, timing, cancellation, and full error tracebacks to `$NETX_WORKSPACE/mcp-server.log` (override with `NETX_MCP_LOG_PATH`, or `off`) without touching stdio protocol streams. Call `check_environment()` to inspect live server PID, active proof slots, and log path.

---

## Using NetX from the Terminal (CLI)

Every MCP capability is backed by the exact same CLI (`netx`) sharing the same durable SQLite workspace (`$NETX_WORKSPACE` or `.netx`):

### Reverse Engineering

```sh
.venv/bin/netx --workspace .netx open /absolute/path/design.v
# Copy session_id from the JSON output:
.venv/bin/netx --workspace .netx operations SESSION_ID --summary
.venv/bin/netx --workspace .netx call SESSION_ID overview
.venv/bin/netx --workspace .netx call SESSION_ID audit_cost \
  --args '{"verilog":"module top(...); ... endmodule"}'
.venv/bin/netx --workspace .netx call SESSION_ID check_artifact \
  --args '{"verilog":"module top(...); ... endmodule"}' --timeout 180
.venv/bin/netx --workspace .netx call SESSION_ID recover_portfolio --timeout 120
.venv/bin/netx --workspace .netx evidence EVIDENCE_ID
.venv/bin/netx --workspace .netx export SESSION_ID evidence-bundle.json
```

For combinational AIGER targets, pass `--structural-view` on `open` to analyze a primitive-gate Verilog view proved equivalent to the `.aig` by name-matched ABC `cec`. Use `--revision N` to reject stale concurrent updates.

### Functional & Weighted ECO

```sh
# Functional ECO (ICCAD 2021 style: G1 + old R1 + golden R2)
.venv/bin/netx --workspace .netx open /case/g1.v --task eco \
  --old-spec /case/r1.v --golden /case/r2.v
.venv/bin/netx --workspace .netx call SESSION_ID solve \
  --args '{"strategy":"guided","budget_s":160}' --timeout 165

# Exact SAT lower-bound proof on scalar patch cost
.venv/bin/netx --workspace .netx call SESSION_ID prove_eco_bound \
  --args '{"max_cost":5}' --timeout 3600

# Resource-aware rectification (ICCAD 2017 style: F + golden G + weight.txt)
.venv/bin/netx --workspace .netx open /case/F.v --task eco-weighted \
  --golden /case/G.v --weights /case/weight.txt
.venv/bin/netx --workspace .netx call SESSION_ID solve \
  --args '{"strategy":"sequential","budget_s":1200}' --timeout 1260
```

*(Earlier `eco2021` and `eco2017` task spellings remain accepted as aliases. Use `netx export-artifact` with an explicit proved `evidence_id` and `artifact_sha256` to save the verified artifact.)*

### Contest Adapters & Standalone Agent

```sh
# Contest-format single-command entry points (Linux toolchain + scoring/solver extras):
.venv/bin/eco R1.v R2.v G1.v patch.v
.venv/bin/netx-iccad22 -input netlist.v -output recovered.v

# Built-in standalone Anthropic tool-use agent (requires ANTHROPIC_API_KEY):
.venv/bin/netx-agent SESSION_ID --workspace .netx --model MODEL_ID \
  --max-turns 40 --seconds 600 --operation-seconds 60 --token-budget 100000
```

---

## Architecture

<p align="center">
  <img src="docs/figures/netx-architecture.png" alt="NetX Closed-Loop Reverse Engineering and Formal Verification Architecture" width="900" />
</p>

NetX closes the loop between an AI coding agent (**LLM**) and deterministic EDA/formal backends around an immutable original gate-level netlist:

1. **Analyze & Probe (`Netlist SDK`)**: The agent inspects cones, frontiers, simulations, algebraic fits, and structural idioms through MCP or CLI while the original `Gate-Level Netlist` snapshot feeds directly into `Verification` as the untouched ground truth.
2. **Propose & Strategize**: The agent proposes a `Candidate RTL` and (when monolithic CEC times out) supplies a declarative `Proof Strategy` (`cuts`, `split`, or `bridge`).
3. **Verify & Close the Loop**: `Verification` (`Yosys · ABC · Arisca · Cut-Stitching`) returns one of three formal outcomes:
   - `unknown (timeout)` → **`Diagnose (Telemetry)`** (`proved outputs · cut frontier · bit cliff · XOR density · solver budget`) → *adjust proof strategy*.
   - `refuted (CEX)` → **`Locate`** (`CEX · line-level localization`) → *repair RTL*.
   - `proved` → **`Evaluate`** (`cost & quality`) → *refine / rewrite*, or **`Pass` (`≥ 70%` cost reduction)** → **`Final` Verified RTL** with an immutable SQLite proof receipt.

### Key Verification & Recovery Engines

- **Mixed Bit/Word Recovery**: The immutable bit graph remains canonical semantics. `group`/`locate`/fitting propose hypotheses; `replace` admits a word expression only after formal proof; `retract` unwinds abstractions cleanly; `finalize(mode="mixed")` lowers proved words plus residual gates and certifies the emitted module against all original outputs.
- **Declarative Compositional Proof Strategies**: When monolithic CEC times out on wide arithmetic or deep datapaths, `check_rtl` accepts an untrusted `strategy` (`cuts`, `split`, or `bridge`):
  - **`cuts`**: Auto-locates internal cut buses in the original netlist, proves local arithmetic cuts via Arisca/SCA + PolynomialRTL, supports Assume-Guarantee `invariant` predicates, and automatically applies **Same-Cone Cut-Stitching** when synthesis optimization shares/bypasses internal carries across cut boundaries.
  - **`split`**: Batched cofactor splitting over control bits with counterexample lifting.
  - **`bridge`**: Transitive equivalence through an easier intermediate RTL representation.
- **Cost-Aware Rewriting**: `audit_rtl_cost` reports exact official Appendix A/B `pyslang` cost hotspots in `<0.5s` warm; `pack_weighted_sum` and `check_rtl_rewrite` simplify proved RTL without ever risking an unverified overwrite.

See [`skills/netx/SKILL.md`](skills/netx/SKILL.md) and [`skills/netx/references/strategy-guide.md`](skills/netx/references/strategy-guide.md) for the complete operational workflow and compositional proof-strategy guide.

---

## Benchmarks

Across 300 controlled runs (50 combinational circuits from ICCAD'22 and anonymized EPFL × 2 models × 3 arms under identical 3,600s budgets and official Appendix A/B `≥ 70%` cost-reduction criteria), NetX achieves **0/100 false proofs**, **100% native certification on GPT-6.2-Astra** (`50/50`, `−26.2%` total RTL cost and `−18.3%` output tokens vs. Bare raw EDA), and **3.2× token efficiency with 9.3× faster median latency on DeepSeek-V4.1-Flash** (`43/50` certified vs. `31/50` Bare).

<p align="center">
  <img src="docs/figures/benchmarks/cost-vs-tokens.png" alt="Total RTL Cost vs Cumulative Output Tokens across 50 circuits" width="900" />
</p>

See [`docs/benchmarks/README.md`](docs/benchmarks/README.md) for the full 300-run per-circuit matrix, cactus curves, token-efficiency tables, evaluation protocol, and soundness audit.

---

## Supported Backends & Configuration

| Backend / Extra | Role | Environment Variable / Extra |
| :--- | :--- | :--- |
| **Yosys** (required) | RTL elaboration, synthesis legality checks, AIG lowering | `NETX_YOSYS` |
| **ABC / `yosys-abc`** (required) | Combinational equivalence checking (`cec`, SAT sweeping) | `NETX_ABC` |
| **Arisca** (recommended) | Exact symbolic computer algebra (SCA) for wide multipliers & arithmetic cuts | `NETX_ARISCA` |
| **Bitwuzla** (optional) | SMT bit-vector backend | `NETX_BITWUZLA` |
| **AMulet** (optional) | Arithmetic multiplier verifier | `NETX_AMULET` |
| **Python extras** | `pyslang` (`scoring`), `python-sat`/`scipy` (`sat`), `mcp` (`mcp`), `egglog` (`egraph`), `anthropic` (`agent`), or `all` | `uv sync --all-extras` |
| **MCP server tuning** | Workspace dir, proof concurrency cap (default `3`), rotating log path, path export toggle | `NETX_WORKSPACE`, `NETX_MAX_CONCURRENT_PROOFS`, `NETX_MCP_LOG_PATH`, `NETX_ALLOW_EXPORT_PATH` |

*Standard `~/.local/bin`, `~/.local/opt/arisca`, Homebrew, and `oss-cad-suite` locations are probed automatically. Missing optional backends never produce false proofs. Bounded process-group workers currently require POSIX (Linux or macOS).*

---

## Repository Layout

- `netx/contracts/`, `netx/domain/`: boundary request/strategy schemas and pure provenance identities.
- `netx/application/`: `Investigation` service, SQLite transactional ledger, toolchain probes, and isolated worker management.
- `netx/providers/`: reverse-engineering, mixed-IR, cost-audit, and ECO providers.
- `netx/server/`, `netx/cli.py`, `netx/agent/`: async MCP server, cross-agent setup (`setup-agent`), JSON CLI, and standalone agent.
- `netx/api/`, `circuit/`, `poly/`, `regress/`, `expr/`, `verify/`, `sat/`, `eco/`: symbolic analysis, SAT/CEC, SCA, compositional proof strategies, and ECO engines.
- `skills/netx/`: portable Agent Skill (`SKILL.md` and `references/strategy-guide.md`).
- `scripts/install.sh`: probe-first one-command toolchain, package, and agent installer.
- `docs/demo/`: standalone interactive HTML walkthrough of NetX's closed-loop recovery and formal verification (`index.html`).
- `docs/benchmarks/`: controlled 300-run evaluation report, protocol, token-efficiency tables, and soundness audit.
- `docs/figures/`: vector architecture, demo, and benchmark diagrams (`svg`, `pdf`, `pptx`, `png`).
- `benchmarks/`: benchmark harnesses and contest adapters.

*(Legacy interfaces remain available as `netx-ops`, `netx-legacy-mcp`, and `netx-legacy-agent` for historical reference only; they do not provide the durable ledger and proof-admission guarantees of the main application.)*

---

## Acknowledgments & License

- **Architectural Inspiration**: Grateful to [@morluto](https://github.com/morluto) and **[REA (Reverse Engineer Anything)](https://github.com/morluto/rea)**, whose local-first MCP/CLI investigation framework, immutable evidence model, and bounded worker architecture directly inspired NetX's design.
- **Open-Source EDA & Formal Ecosystem**: Built atop [Yosys](https://github.com/YosysHQ/yosys), [ABC](https://github.com/berkeley-abc/abc), [Arisca](https://github.com/jku-cps/arisca), [slang / pyslang](https://github.com/MikePopoloski/slang), [PySAT](https://pysathq.github.io/), and [Z3](https://github.com/Z3Prover/z3).
- **License**: [Apache License 2.0](LICENSE).
