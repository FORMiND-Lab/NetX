# Installation & Setup

NetX runs as a local MCP server, CLI, and agent Skill on **Linux** and **macOS** (Python 3.10+ and [`uv`](https://docs.astral.sh/uv/)).

---

## Release Channel: Stable vs. Development Branch (`trojan`)

| Channel | Included Capabilities | How to Install |
| :--- | :--- | :--- |
| **Development branch (`trojan`)** | Combinational & sequential RTL recovery, formal equivalence verification, RTL simplification, **and Hardware Trojan auditing (`audit_*`)** | Source checkout (below) |
| **Stable PyPI (`netx-eda v2.0.0`)** | Combinational & sequential RTL recovery, formal equivalence verification, and RTL simplification *(does not yet include `audit_*` Trojan tools)* | `uvx netx-eda setup` |

### Install from source (`trojan` branch — full feature set including Hardware Trojan auditing)

```sh
git clone -b trojan https://github.com/FORMiND-Lab/NetX.git
cd NetX
uv sync
uv run netx setup
```

Running `uv run netx setup` from a local checkout registers the checkout's Python environment (`-m netx.server.mcp` with `PYTHONPATH` set to your repo) and installs the updated `skills/netx/` skill files (including `trojan-audit-guide.md`).

### Install stable release (`v2.0.0` from PyPI — RTL recovery & formal equivalence)

```sh
uvx netx-eda setup
```

---

## What `setup` Does

1. **Checks and installs local EDA binaries** privately into `~/.netx/toolchain` without modifying system packages:
   - **Required**: `yosys` (RTL elaboration & AIG lowering), `yosys-abc` (CEC, `dprove`, PDR)
   - **Recommended / Optional**: `iverilog` & `vvp` (sequential co-simulation & `sim_diff`), `arisca` (algebraic SCA verification for wide multipliers/MACs), `bitwuzla` (word-level SMT & k-induction), `sby` (optional SymbiYosys frontend)
2. **Auto-detects installed coding agents** and previews config changes before writing:
   - **Claude Code** (`--agent claude`)
   - **Codex CLI** (`--agent codex`)
   - **DeepSeek DSH** (`--agent dsh`)
   - **Any other local MCP agent** (`--agent generic` prints a ready-to-paste stdio MCP config invoking `netx-mcp` / `python -m netx.server.mcp`)
3. **Installs the NetX Skill** (`SKILL.md` + reference guides) so your agent routes recovery, equivalence, simplification, and Trojan-audit requests automatically.

Restart your coding agent after `setup` completes.

---

## Verify, Update, and Uninstall

```sh
# Check local EDA binaries and Python dependencies
uv run netx doctor           # from a source checkout
uvx netx-eda doctor          # for the PyPI install

# Install missing EDA binaries only
uv run netx install-tools

# Upgrade PyPI install and refresh agent skills
uvx netx-eda@latest setup

# Preview or remove NetX MCP + Skill entries from agents
uv run netx uninstall --dry-run
uv run netx uninstall
```

---

## Troubleshooting

- **Missing EDA tools**: Run `netx doctor` to see which binary failed to resolve, then re-run `netx install-tools` or set explicit paths via `NETX_YOSYS`, `NETX_ABC`, `NETX_ARISCA`, `NETX_BITWUZLA`, `NETX_IVERILOG`, `NETX_VVP`, or `NETX_SBY`.
- **Agent does not see `audit_*` tools**: Verify you installed from the `trojan` source checkout (`uv run netx setup` inside the cloned repository) rather than PyPI `netx-eda v2.0.0`, then restart your coding agent.
- **Custom workspace location**: Pass `--workspace /path/to/dir` or set `NETX_WORKSPACE` in the MCP server environment.
- **Running the interactive Trojan HTML demo locally**: Open [`docs/demo/trojan.html`](../demo/trojan.html) directly in a local browser from your cloned repository (`open docs/demo/trojan.html` on macOS or `xdg-open docs/demo/trojan.html` on Linux).
