# NetX

**From netlists to semantics — enabling LLMs to truly understand hardware circuits.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Release](https://img.shields.io/badge/release-v1.0.0-brightgreen.svg)](https://github.com/FORMiND-Lab/NetX/releases/latest)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](pyproject.toml)
[![Protocol](https://img.shields.io/badge/protocol-MCP%20%2B%20Skill%20%2B%20CLI-green.svg)](skills/netx/SKILL.md)
[![Platforms](https://img.shields.io/badge/platform-Linux%20%7C%20macOS-lightgrey.svg)](scripts/install.sh)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](#contributing--contact)

> Inspired by the architecture of [REA (Reverse Engineer Anything)](https://github.com/morluto/rea), NetX brings an MCP + CLI + Skill investigation workflow with durable formal evidence to **combinational gate-level netlist reverse engineering**: lifting flattened, unreadable combinational gate-level netlists back into compact, formally verified behavioral RTL, enabling downstream workflows such as **formal verification, hardware security auditing, and functional ECO**.

---

## Quick start

### 1. Install NetX (`uv tool` or `pip`)

Install the `netx` CLI and MCP server globally via [`uv`](https://docs.astral.sh/uv/) (recommended, Python 3.10+ — no manual `git clone` or shell piping required):

```sh
# Install latest NetX globally via uv:
uv tool install git+https://github.com/FORMiND-Lab/NetX.git

# Or install directly via pip:
pip install git+https://github.com/FORMiND-Lab/NetX.git
```

### 2. Connect your coding agent (`netx setup`)

Run `netx setup` to probe local EDA binaries (`yosys`, `yosys-abc`, `bitwuzla`, `arisca`) and installed coding agents (Claude Code, Codex CLI, DeepSeek DSH), optionally install missing EDA tools into `~/.local`, preview the exact files to update, and register the NetX MCP server + Skill:

```sh
# Interactive setup (auto-detects EDA tools & installed agents, confirms before writing):
netx setup

# Or non-interactive one-shot setup (auto-detects installed agents):
netx setup --install --install-tools
```

Restart your agent, then ask directly or via `/netx`:

- *"Recover compact high-level behavioral Verilog from `/path/to/top_primitive.v` and formally prove equivalence."*
- *"Verify combinational equivalence between `orig.v` and `candidate.v`."*
- *"Simplify the verified RTL to further reduce operator cost while preserving formal equivalence."*

### 3. Check & update (`netx doctor` / `netx update`)

```sh
netx doctor                 # check local EDA binaries and Python environment
netx update                 # upgrade NetX (uv tool / pip / git checkout) & refresh managed skills
netx update --release       # upgrade to the latest tagged GitHub release (v*)
netx update --check-only    # check whether a newer release is available
```

<details>
<summary>Advanced: explicit agent flags, generic MCP JSON (Cursor / Windsurf), source checkout &amp; JSON CLI</summary>

**Explicit agent override** (when configuring a specific client or backing up a custom Skill with `--force`):

```sh
netx setup --agent claude --install     # Claude Code (~/.claude.json + ~/.claude/skills/netx)
netx setup --agent codex  --install     # OpenAI Codex CLI (~/.codex/config.toml + ~/.agents/skills/netx)
netx setup --agent dsh    --install     # DeepSeek Harness / DSH (~/.dsh/profiles/.../cordis.patch.yml)
netx setup --agent generic              # print generic stdio MCP JSON without writing files
```

**Generic stdio MCP client** (Cursor, Windsurf, custom harnesses):

```json
{
  "mcpServers": {
    "netx": {
      "command": "netx-mcp",
      "env": {
        "NETX_WORKSPACE": "/absolute/path/to/netx-workspace",
        "NETX_RESPONSE_VIEW": "compact",
        "NETX_ALLOW_EXPORT_PATH": "1"
      }
    }
  }
}
```

**Local source checkout / bootstrap script**:

```sh
git clone https://github.com/FORMiND-Lab/NetX.git
cd NetX
uv sync --locked
bash scripts/install.sh                 # optional: also installs missing EDA binaries & wrappers
```

**Scripting & CI without MCP**: every MCP capability is also exposed via the one-shot JSON CLI (`netx --help`).

</details>

---

## How NetX works

Logic synthesis flattens human-readable RTL into opaque graphs of primitive gates, stripping away the arithmetic structure, control intent, and modularity needed for post-synthesis verification, third-party IP trust auditing, and late-stage ECO.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/figures/netx-architecture-dark.png" />
    <source media="(prefers-color-scheme: light)" srcset="docs/figures/netx-architecture.png" />
    <img src="docs/figures/netx-architecture.png" alt="NetX closed-loop reverse engineering and formal verification architecture" width="900" />
  </picture>
</p>

1. **Agent calls NetX over MCP**: Your coding agent opens a structural netlist into an isolated local workspace. NetX hashes the untouched netlist snapshot (`original_source_sha256`) into a transactional SQLite evidence ledger.
2. **White-box structural probing**: Instead of reading raw gate text, the agent queries fan-in cones, frontiers, simulations, algebraic fits, and structural idioms to recover word boundaries and datapath semantics.
3. **Closed-loop formal verification**: The agent submits candidate RTL (and, when monolithic CEC times out, a declarative proof strategy: `cuts`, `split`, or `bridge`). Isolated solver workers (`Yosys`, `ABC`, `Arisca`, cut-stitching) return one of three outcomes:
   - `refuted` — minimal care-bit counterexample + UNSAT-core line localization to repair the RTL;
   - `unknown (timeout)` — structured solver telemetry (`proved outputs`, `cut frontier`, `bit cliff`, `XOR density`) to adjust the proof strategy;
   - `proved` — formal equivalence certification with source-RTL operator cost hotspots (`pyslang`) to guide further refinement or finalize.
4. **Immutable proof receipt**: Only whole-artifact formal equivalence checking yields `status = "proved"`, binding `original_source_sha256` to `artifact_sha256` in SQLite. Simulation and heuristic observations (`observed`, `sim_only`, `unknown`) are never treated as proofs.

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

Across 50 combinational circuits (30 ICCAD'22 + 20 anonymized EPFL × 2 models × 3 arms — **NetX**, [**RTLREX**](https://github.com/wuqian-tang/RTLREX) [[arXiv:2611.10798](https://arxiv.org/abs/2611.10798)], and **Bare** raw EDA — under identical single-shot runs, 1-hour (`3,600s`) per-circuit wall-clock caps, at most 3 post-pass optimization rounds, and the ICCAD'22 Problem A operator-cost scoring criterion (`≥ 70%` reduction)), NetX achieves **0/100 false proofs**, **100% native certification on GPT-6.2-Astra** (`50/50`, `−26.2%` total RTL cost vs. Bare and `−42.3%` vs. RTLREX, with `−18.3%` / `−26.0%` fewer output tokens), and **3.2× token efficiency with 9.3× faster median latency on DeepSeek-V4.1-Flash** (`43/50` certified vs. `38/50` RTLREX and `31/50` Bare).

<p align="center">
  <img src="docs/figures/benchmarks/cost-vs-tokens.png" alt="Total RTL Cost vs Cumulative Output Tokens across 50 circuits" width="900" />
</p>

See [`docs/benchmarks/README.md`](docs/benchmarks/README.md) for the complete 300-run per-circuit matrix, cactus curves, multi-metric token-efficiency tables, evaluation protocol, and soundness audit.

> **Hardware & runtime note**: All 300 benchmark runs were executed CPU-only on a Linux server (`Debian 12 x86_64`, `2 × AMD EPYC 9Y24`, 192 cores / 384 threads, `1.5 TiB` RAM; `Yosys 0.68+206`, `ABC 1.01`, `Arisca`, `Bitwuzla`). Reported wall-clock times include remote LLM API latency and scale with local core count on parallel cut-DAG and multi-threaded SIMD proofs—expect longer runtimes on laptops for the largest EPFL circuits (e.g. 420k-gate `hyp`, 32-bit `log2`), while formal equivalence guarantees and verified RTL costs remain unchanged. See [`Hardware & Software Environment`](docs/benchmarks/README.md#hardware--software-environment) for details.

---

## Roadmap

The current release focuses on **combinational gate-level netlist reverse engineering and formal equivalence verification**. The following capabilities are under active development:

- **Sequential circuit reverse engineering**: register-boundary analysis, FSM/control-path recovery, and sequential equivalence verification.
- **Functional ECO**: neuro-symbolic netlist repair and resource-aware patch synthesis built on top of NetX's formal verification primitives.

---

## Contributing & Contact

Contributions, bug reports, and ideas are warmly welcome!

- **Bug reports & feature requests**: Please open a [GitHub Issue](https://github.com/FORMiND-Lab/NetX/issues).
- **Pull requests**: Feel free to open a [Pull Request](https://github.com/FORMiND-Lab/NetX/pulls) for fixes, new verification tactics, or documentation improvements.
- **Questions & collaboration**: Feel free to email [xudonghu@seu.edu.cn](mailto:xudonghu@seu.edu.cn).

---

## Acknowledgments, references & license

- Architecture inspired by [REA (Reverse Engineer Anything)](https://github.com/morluto/rea).
- Evaluation circuits drawn from ICCAD 2022 Problem A (Gate-Level Netlist Reverse Engineering) and the [EPFL Combinational Benchmark Suite](https://github.com/lsils/benchmarks).
- Built atop [Yosys](https://github.com/YosysHQ/yosys), [ABC](https://github.com/berkeley-abc/abc), [Arisca](https://github.com/LittleBlackCQ/arisca), [slang / pyslang](https://github.com/MikePopoloski/slang), and [PySAT](https://pysathq.github.io/).
- Licensed under [Apache License 2.0](LICENSE).
