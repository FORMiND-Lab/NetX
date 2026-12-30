# Installation & Setup

NetX runs as a local MCP server, CLI, and agent Skill on **Linux** and **macOS** (Python 3.10+ and [`uv`](https://docs.astral.sh/uv/)).

---

## Install NetX

```sh
uvx netx-eda setup
```

### Install from source (development)

```sh
git clone https://github.com/FORMiND-Lab/NetX.git
cd NetX
uv sync
uv run netx setup
```

Running `uv run netx setup` from a local checkout registers the checkout's Python environment (`-m netx.server.mcp` with `PYTHONPATH` set to your repo) and installs the local `skills/netx/` skill files.

---

## What `setup` Does

1. **Checks and installs local EDA binaries** privately into `~/.netx/toolchain` without modifying system packages:
   - **Required**: `yosys` (RTL elaboration & AIG lowering), `yosys-abc` (CEC, `dprove`, PDR)
   - Hardware Trojan trigger witnesses and sequential invariant checks require `btormc`. Both the prebuilt bundle and the OSS CAD Suite installer include it.
   - **Recommended / Optional**: `iverilog` & `vvp` (sequential co-simulation & `sim_diff`), `arisca` (algebraic SCA verification for wide multipliers/MACs), `bitwuzla` (word-level SMT & k-induction), `sby` (optional SymbiYosys frontend)
2. **Auto-detects installed coding agents** and previews config changes before writing:
   - **Claude Code** (`--agent claude`)
   - **Codex CLI** (`--agent codex`)
   - **DeepSeek DSH** (`--agent dsh`)
   - **Any other local MCP agent** (`--agent generic` prints a ready-to-paste stdio MCP config invoking `netx-mcp` / `python -m netx.server.mcp`)
3. **Installs the NetX Skill** (`SKILL.md` + reference guides) so your agent routes RTL recovery, equivalence verification, simplification, and Hardware Trojan auditing requests automatically.

Restart your coding agent after `setup` completes.

---

## Verify, Update, and Uninstall

```sh
# Check local EDA binaries and Python dependencies
uvx netx-eda doctor

# Install missing EDA binaries only
uvx netx-eda install-tools

# Upgrade NetX and refresh agent skills
uvx netx-eda@latest setup

# Preview or remove NetX MCP + Skill entries from agents
uvx netx-eda uninstall --dry-run
uvx netx-eda uninstall
```

---

## Troubleshooting

- **Missing EDA tools**: Run `uvx netx-eda doctor` to see which binary failed to resolve, then re-run `uvx netx-eda install-tools` or set explicit paths via `NETX_YOSYS`, `NETX_ABC`, `NETX_ARISCA`, `NETX_BITWUZLA`, `NETX_BTORMC`, `NETX_IVERILOG`, `NETX_VVP`, or `NETX_SBY`.
- **Custom workspace location**: Pass `--workspace /path/to/dir` or set `NETX_WORKSPACE` in the MCP server environment.
- **Running HTML demos locally**: Open [`docs/demo/index.html`](../demo/index.html) or [`docs/demo/trojan.html`](../demo/trojan.html) directly in a local browser from a cloned repository (`open docs/demo/trojan.html` on macOS or `xdg-open docs/demo/trojan.html` on Linux).
