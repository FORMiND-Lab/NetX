# NetX

**From netlists to semantics — enabling LLMs to truly understand hardware circuits.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/release-v1.0.0-brightgreen.svg)](https://github.com/FORMiND-Lab/NetX/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Protocol](https://img.shields.io/badge/protocol-MCP%20%2B%20Skill%20%2B%20CLI-green.svg)](skills/netx/SKILL.md)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)](scripts/install.sh)

> Inspired by the architecture of [REA (Reverse Engineer Anything)](https://github.com/morluto/rea), NetX brings a local-first MCP + CLI + Skill investigation workflow with durable formal evidence to **combinational gate-level netlist reverse engineering**: lifting flattened, unreadable combinational gate-level netlists (`.v` / `.aig`) back into compact, formally verified behavioral RTL, enabling downstream workflows such as **formal verification, hardware security auditing, and functional ECO**.

---

## Quick start

### 1. Install NetX (`uv tool` or `pip`)

Install the `netx` CLI and MCP server globally via [`uv`](https://docs.astral.sh/uv/) (recommended, Python 3.12+ for all extras — no manual `git clone` or shell piping required):

```sh
# Install latest NetX globally via uv:
uv tool install --python 3.12 "netx[all] @ git+https://github.com/FORMiND-Lab/NetX.git"

# Or install directly via pip:
pip install "netx[all] @ git+https://github.com/FORMiND-Lab/NetX.git"
```

### 2. Run interactive setup (`netx setup`)

Run `netx setup` to probe local EDA binaries (`yosys`, `yosys-abc`, `bitwuzla`, `arisca`), optionally install only what is missing into `~/.local`, and register the NetX MCP server + Skill into your coding agents:

```sh
# Interactive setup wizard (checks/installs EDA tools + selects Claude Code / Codex / DSH):
netx setup

# Or non-interactive one-shot setup:
netx setup --agent claude --install --install-tools   # Claude Code
netx setup --agent codex  --install --install-tools   # OpenAI Codex CLI
netx setup --agent dsh    --install --install-tools   # DeepSeek Harness / DSH
```

Restart your agent, then ask directly or via `/netx`:

- *"Recover compact high-level behavioral Verilog from `/path/to/top_primitive.v` and formally prove equivalence."*
- *"Verify combinational equivalence between `orig.v` and `candidate.v`."*
- *"Simplify the verified RTL to further reduce Appendix A/B operator cost while preserving formal equivalence."*

### 3. Update NetX (`netx update`)

```sh
netx update                 # upgrade NetX (auto-detects uv tool / pip / git checkout) & refresh skills
netx update --release       # upgrade to the latest tagged GitHub release (v*)
netx update --check-only    # check whether a newer release is available
```

<details>
<summary>Alternative: local source checkout / all-in-one bootstrap script</summary>

```sh
git clone https://github.com/FORMiND-Lab/NetX.git
cd NetX
uv sync --all-extras --locked
bash scripts/install.sh --agents claude,codex,dsh   # optional: also installs EDA binaries & wrappers
```

</details>

---

## How NetX works

Logic synthesis flattens human-readable RTL into opaque graphs of primitive gates, stripping away the arithmetic structure, control intent, and modularity needed for post-synthesis verification, third-party IP trust auditing, and late-stage ECO.

<p align="center">
  <img src="docs/figures/netx-architecture.png" alt="NetX closed-loop reverse engineering and formal verification architecture" width="900" />
</p>

1. **Agent calls NetX over MCP or CLI**: Your coding agent opens a structural netlist into an isolated local workspace. NetX hashes the untouched netlist snapshot (`original_source_sha256`) into a transactional SQLite evidence ledger.
2. **White-box structural probing**: Instead of reading raw gate text, the agent queries fan-in cones, frontiers, simulations, algebraic fits, and structural idioms (`netx` symbolic SDK) to recover word boundaries and datapath semantics.
3. **Closed-loop formal verification**: The agent submits candidate RTL (and, when monolithic CEC times out, a declarative proof strategy: `cuts`, `split`, or `bridge`). Isolated solver workers (`Yosys`, `ABC`, `Arisca`, cut-stitching) return one of three outcomes:
   - `refuted` — minimal care-bit counterexample + UNSAT-core line localization to repair the RTL;
   - `unknown (timeout)` — structured solver telemetry (`proved outputs`, `cut frontier`, `bit cliff`, `XOR density`) to adjust the proof strategy;
   - `proved` — formal equivalence certification with Appendix A/B operator cost hotspots (`pyslang`) to guide further refinement or finalize.
4. **Immutable proof receipt**: Only whole-artifact formal equivalence checking yields `status = "proved"`, binding `original_source_sha256` to `artifact_sha256` in SQLite. Simulation and heuristic observations (`observed`, `sim_only`, `unknown`) are never treated as proofs.

---

## Agent setup & CLI

### Register MCP + Skill (`netx setup` / `netx setup-agent`)

```sh
# Claude Code (~/.claude.json + ~/.claude/skills/netx)
netx setup --agent claude --install

# OpenAI Codex CLI (~/.codex/config.toml + ~/.agents/skills/netx)
netx setup --agent codex --install

# DeepSeek Harness / DSH (~/.dsh/profiles/desktop/cordis.patch.yml + ~/.dsh/skills/netx)
netx setup --agent dsh --install
netx setup --agent dsh --dsh-profile web --install

# Preview configurations without writing files:
netx setup --agent all
```

For any generic stdio MCP client (Cursor, Windsurf, custom harnesses):

```json
{
  "mcpServers": {
    "netx": {
      "command": "/absolute/path/to/netx/.venv/bin/python",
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

| MCP Category | Tools |
| :--- | :--- |
| **Core Workflow (`NETX_MCP_TOOLSET=core`)** | `open_target`, `audit_rtl_cost`, `check_rtl`, `check_rtl_rewrite`, `recover_rtl`, `poll_job`, `cancel_job`, `inspect_evidence`, `export_artifact` |
| **Full Toolset Extras (`NETX_MCP_TOOLSET=full`)** | `check_environment`, `operations`, `invoke`, `invoke_batch`, `list_sessions`, `list_evidence`, `list_unknowns`, `record_unknown`, `update_unknown`, `list_unknown_registry`, `export_evidence_bundle` |

### Terminal usage (`netx`)

```sh
# Environment check, EDA tools, version & self-update
netx --version
netx doctor
netx install-tools --check-only
netx update --check-only

# Combinational gate-level reverse engineering
netx --workspace .netx open /absolute/path/design.v
netx --workspace .netx operations SESSION_ID --summary
netx --workspace .netx call SESSION_ID overview
netx --workspace .netx call SESSION_ID audit_cost \
  --args '{"verilog":"module top(...); ... endmodule"}'
netx --workspace .netx call SESSION_ID check_artifact \
  --args '{"verilog":"module top(...); ... endmodule"}' --timeout 180
netx --workspace .netx call SESSION_ID recover_portfolio --timeout 120
netx --workspace .netx evidence EVIDENCE_ID
netx --workspace .netx export SESSION_ID evidence-bundle.json

# Standalone Anthropic tool-use agent (requires ANTHROPIC_API_KEY)
netx-agent SESSION_ID --workspace .netx --model MODEL_ID \
  --max-turns 40 --seconds 600 --operation-seconds 60 --token-budget 100000
```

For combinational AIGER targets, pass `--structural-view` on `open`. Use `--revision N` to guard concurrent updates, and `netx export-artifact` with an explicit proved `evidence_id` and `artifact_sha256` to write verified RTL to disk.

---

## Showcases

### Interactive walkthrough: `ICCAD'22 test02` (58 gates → 2 verified RTL operators)

> *"Recover compact high-level behavioral Verilog from `test02/top_primitive.v` and formally prove equivalence."*

<p align="center">
  <a href="https://formind-lab.github.io/NetX/demo/">
    <img src="docs/figures/demo/test02-before-after.png" alt="NetX showcase on ICCAD'22 test02: 58 primitive gates lifted to 2 verified RTL operators" width="900" />
  </a>
</p>

Open the [**live interactive showcase**](https://formind-lab.github.io/NetX/demo/) (or local [`docs/demo/index.html`](docs/demo/index.html)) to step through the full closed loop on `ICCAD'22 test02`: live signal-flow simulation over all 58 Yosys/Graphviz IEEE gates, per-bit fan-in cone isolation (`out1[0..3]`), real UNSAT-core CEX line localization on a sign bug (`0.03s`), formal certification (`0.08s`, cost `58 → 15 → 2`, `−96.6%`), and a draggable Before / After schematic curtain.

### 300-run controlled evaluation (`ICCAD'22` + `EPFL`)

Across 50 combinational circuits (30 ICCAD'22 + 20 anonymized EPFL × 2 models × 3 arms — **NetX**, [**RTLREX**](https://github.com/wuqian-tang/RTLREX) [[arXiv:2611.10798](https://arxiv.org/abs/2611.10798)], and **Bare** raw EDA — under identical 3,600s budgets and official Appendix A/B `≥ 70%` reduction criteria), NetX achieves **0/100 false proofs**, **100% native certification on GPT-6.2-Astra** (`50/50`, `−26.2%` total RTL cost vs. Bare and `−42.3%` vs. RTLREX, with `−18.3%` / `−26.0%` fewer output tokens), and **3.2× token efficiency with 9.3× faster median latency on DeepSeek-V4.1-Flash** (`43/50` certified vs. `38/50` RTLREX and `31/50` Bare).

<p align="center">
  <img src="docs/figures/benchmarks/cost-vs-tokens.png" alt="Total RTL Cost vs Cumulative Output Tokens across 50 circuits" width="900" />
</p>

See [`docs/benchmarks/README.md`](docs/benchmarks/README.md) for the complete 300-run per-circuit matrix, cactus curves, multi-metric token-efficiency tables, evaluation protocol, and soundness audit.

---

## Supported backends

| Backend / Extra | Role | Configuration |
| :--- | :--- | :--- |
| **Yosys** (required) | RTL elaboration, synthesis legality checks, AIG lowering | `NETX_YOSYS` |
| **ABC / `yosys-abc`** (required) | Combinational equivalence checking (`cec`, SAT sweeping) | `NETX_ABC` |
| **Arisca** (recommended) | Exact symbolic computer algebra (SCA) for wide multipliers and arithmetic cuts | `NETX_ARISCA` |
| **Bitwuzla** (optional) | SMT bit-vector backend | `NETX_BITWUZLA` |
| **AMulet** (optional) | Arithmetic multiplier verifier | `NETX_AMULET` |
| **Python extras** | `pyslang` (`scoring`), `python-sat`/`scipy` (`sat`), `mcp` (`mcp`), `egglog` (`egraph`), `anthropic` (`agent`), or `all` | `uv sync --all-extras` |
| **MCP server tuning** | Workspace path, heavy-proof concurrency cap (default `3`), rotating log, path export | `NETX_WORKSPACE`, `NETX_MAX_CONCURRENT_PROOFS`, `NETX_MCP_LOG_PATH`, `NETX_ALLOW_EXPORT_PATH` |

*Standard `~/.local/bin`, `~/.local/opt/arisca`, Homebrew, and `oss-cad-suite` locations are probed automatically. Bounded process-group workers currently require POSIX (Linux or macOS).*

---

## Roadmap

The current release focuses on **combinational gate-level netlist reverse engineering and formal equivalence verification**. The following capabilities are under active development:

- **Sequential circuit reverse engineering**: register-boundary analysis, FSM/control-path recovery, and sequential equivalence verification.
- **Functional ECO**: neuro-symbolic netlist repair and resource-aware patch synthesis built on top of NetX's formal verification primitives.

---

## Acknowledgments, references & license

- Architecture inspired by [REA (Reverse Engineer Anything)](https://github.com/morluto/rea).
- Prior art & benchmark baseline: [**RTLREX**](https://github.com/wuqian-tang/RTLREX) — Wuqian Tang, Fangzhou Liu, Ruijie Wang, TingTing Hwang, Bei Yu, and Chun-Yao Wang, *"RTLREX: LLM-Guided Framework for Exact High-Level RTL Recovery"* ([arXiv:2611.10798](https://arxiv.org/abs/2611.10798)).
- Evaluation circuits drawn from ICCAD 2022 Problem A (Gate-Level Netlist Reverse Engineering) and the [EPFL Combinational Benchmark Suite](https://github.com/lsils/benchmarks).
- Built atop [Yosys](https://github.com/YosysHQ/yosys), [ABC](https://github.com/berkeley-abc/abc), [Arisca](https://github.com/LittleBlackCQ/arisca), [slang / pyslang](https://github.com/MikePopoloski/slang), [PySAT](https://pysathq.github.io/), and [Z3](https://github.com/Z3Prover/z3).
- Licensed under [Apache License 2.0](LICENSE).
