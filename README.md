# NetX

**From netlists to semantics — enabling LLMs to truly understand hardware circuits.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Protocol](https://img.shields.io/badge/protocol-MCP%20%2B%20Skill%20%2B%20CLI-green.svg)](skills/netx/SKILL.md)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)](scripts/install.sh)

> Inspired by the architecture of [REA (Reverse Engineer Anything)](https://github.com/morluto/rea), NetX brings a local-first MCP + CLI + Skill investigation workflow with durable formal evidence to hardware circuits. At its core is **gate-level netlist reverse engineering**: lifting flattened, unreadable gate-level netlists back into formally verified behavioral RTL, thereby enabling downstream workflows such as **formal verification, hardware security auditing, and functional ECO**.

---

## Quick start

### 1. Install NetX and connect your agent

Run the installer from the repository checkout. It probes your machine first, reuses existing EDA binaries (`yosys`, `yosys-abc`, `arisca`, `bitwuzla`), installs what is missing alongside `netx[all]`, and registers the MCP server and Skill into your coding agents:

```sh
git clone https://github.com/FORMiND-Lab/NetX.git
cd NetX

# Install toolchain + Python package and register MCP + Skill for Claude Code, Codex, and DSH:
bash scripts/install.sh --agents claude,codex,dsh

# Or install NetX + missing EDA tools without modifying agent configs:
bash scripts/install.sh

# Probe local environment only:
bash scripts/install.sh --check-only
```

Manual setup with [`uv`](https://docs.astral.sh/uv/) (Python 3.12+ for all extras; `yosys` and `yosys-abc` on `PATH`):

```sh
uv sync --all-extras --locked
.venv/bin/netx doctor
```

### 2. Restart your agent and ask

Once connected (Claude Code, Codex CLI, DeepSeek Harness / DSH, or any stdio MCP client), invoke NetX directly or via `/netx`:

- *"Recover compact high-level behavioral Verilog from `/path/to/top_primitive.v` and formally prove equivalence."*
- *"Verify combinational equivalence between `orig.v` and `candidate.v`."*
- *"Synthesize a minimal functional ECO patch for `G1.v` (old spec `R1.v`, golden `R2.v`)."*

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

### Register MCP + Skill (`netx setup-agent`)

```sh
# Claude Code (~/.claude.json + ~/.claude/skills/netx)
.venv/bin/netx setup-agent --agent claude --install

# OpenAI Codex CLI (~/.codex/config.toml + ~/.agents/skills/netx)
.venv/bin/netx setup-agent --agent codex --install

# DeepSeek Harness / DSH (~/.dsh/profiles/desktop/cordis.patch.yml + ~/.dsh/skills/netx)
.venv/bin/netx setup-agent --agent dsh --install
.venv/bin/netx setup-agent --agent dsh --dsh-profile web --install

# Preview configurations without writing files:
.venv/bin/netx setup-agent --agent all
```

For any generic stdio MCP client (Cursor, Windsurf, custom harnesses):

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

| MCP Category | Tools |
| :--- | :--- |
| **File-Path Workflow** | `check_environment`, `open_target`, `audit_rtl_cost`, `check_rtl`, `check_rtl_rewrite`, `recover_rtl`, `export_artifact` |
| **Symbolic Ops & Evidence** | `operations`, `invoke`, `invoke_batch`, `list_sessions`, `inspect_evidence`, `list_evidence`, `list_unknowns`, `record_unknown`, `update_unknown`, `list_unknown_registry`, `export_evidence_bundle` |

### Terminal usage (`netx`)

```sh
# Gate-level reverse engineering
.venv/bin/netx --workspace .netx open /absolute/path/design.v
.venv/bin/netx --workspace .netx operations SESSION_ID --summary
.venv/bin/netx --workspace .netx call SESSION_ID overview
.venv/bin/netx --workspace .netx call SESSION_ID audit_cost \
  --args '{"verilog":"module top(...); ... endmodule"}'
.venv/bin/netx --workspace .netx call SESSION_ID check_artifact \
  --args '{"verilog":"module top(...); ... endmodule"}' --timeout 180
.venv/bin/netx --workspace .netx call SESSION_ID recover_portfolio --timeout 120
.venv/bin/netx --workspace .netx evidence EVIDENCE_ID
.venv/bin/netx --workspace .netx export SESSION_ID evidence-bundle.json

# Functional ECO (G1 + old spec R1 + golden R2)
.venv/bin/netx --workspace .netx open /case/g1.v --task eco \
  --old-spec /case/r1.v --golden /case/r2.v
.venv/bin/netx --workspace .netx call SESSION_ID solve \
  --args '{"strategy":"guided","budget_s":160}' --timeout 165
.venv/bin/netx --workspace .netx call SESSION_ID prove_eco_bound \
  --args '{"max_cost":5}' --timeout 3600

# Resource-aware weighted ECO (F + golden G + weight.txt)
.venv/bin/netx --workspace .netx open /case/F.v --task eco-weighted \
  --golden /case/G.v --weights /case/weight.txt
.venv/bin/netx --workspace .netx call SESSION_ID solve \
  --args '{"strategy":"sequential","budget_s":1200}' --timeout 1260

# Standalone Anthropic tool-use agent (requires ANTHROPIC_API_KEY)
.venv/bin/netx-agent SESSION_ID --workspace .netx --model MODEL_ID \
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

Across 50 combinational circuits (30 ICCAD'22 + 20 anonymized EPFL × 2 models × 3 arms under identical 3,600s budgets and official Appendix A/B `≥ 70%` reduction criteria), NetX achieves **0/100 false proofs**, **100% native certification on GPT-6.2-Astra** (`50/50`, `−26.2%` total RTL cost and `−18.3%` output tokens vs. Bare raw EDA), and **3.2× token efficiency with 9.3× faster median latency on DeepSeek-V4.1-Flash** (`43/50` certified vs. `31/50` Bare).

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

## Acknowledgments & license

- Inspired by [REA (Reverse Engineer Anything)](https://github.com/morluto/rea).
- Built atop [Yosys](https://github.com/YosysHQ/yosys), [ABC](https://github.com/berkeley-abc/abc), [Arisca](https://github.com/LittleBlackCQ/arisca), [slang / pyslang](https://github.com/MikePopoloski/slang), [PySAT](https://pysathq.github.io/), and [Z3](https://github.com/Z3Prover/z3).
- Licensed under [Apache License 2.0](LICENSE).
