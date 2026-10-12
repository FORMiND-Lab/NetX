# NetX

NetX exposes symbolic netlist operations to an LLM through MCP or a stateful
command-line session. The `netx/` package is the PoC implementation at
`d6eca65f7b1910184e9d77e2d6a5d6ac303f4758`, including its agent playbook and
Anthropic tool-use loop. File hashes are recorded in
[the source manifest](docs/provenance/poc.json).

## Install and run

Use Python 3.12+ for the complete e-graph stack, plus `yosys` and `yosys-abc`.

```bash
uv sync --all-extras
.venv/bin/netx-ops ops
.venv/bin/netx-mcp
```

`netx-mcp` runs the stdio MCP server (equivalently `python -m netx.mcp_server`).
The built-in agent loop requires `ANTHROPIC_API_KEY`; external agents can drive
MCP or the session CLI directly:

```bash
.venv/bin/netx-agent --help
.venv/bin/netx-ops -s /tmp/session load /absolute/path/to/netlist.v
.venv/bin/netx-ops -s /tmp/session status
```

Input must be supported structural Verilog or combinational AIGER. Prepared
anonymous real-design inputs are under `results/poc-real-20260924/inputs/` and
`results/reason_step/inputs/`; reference RTL and labels stay evaluator-only.
State-cut inputs describe arbitrary current-state outputs and next-state functions.

The dataset builder also supports whole-design sequential recovery packages,
with anonymous gate-level inputs separated from evaluator-only RTL and proofs.
See `benchmarks/dataset/README.md` and `python -m benchmarks.dataset hard-pilot --help`.
This data path does not turn the PoC's state-cut recovery into full sequential recovery.

## Layout

- `netx/api/`: sessions, operation registry, expression parsing and CLI.
- `netx/agent/`: playbook and built-in agent loop.
- `netx/circuit/`, `poly/`, `regress/`, `expr/`, `verify/`: symbolic components.
- `netx/flow/`: PoC and WolFEx fixed reference pipelines
  (`python -m netx.flow.runner --help`).
- `benchmarks/`: circuit fixtures and the RTL dataset builder
  (`python -m benchmarks.dataset --help`).
- `docs/`: PoC results and historical IR research notes.
- `results/`: retained conclusion reports and prepared inputs of earlier studies.

```bash
.venv/bin/python -m pytest -q --basetemp /tmp/netx-tests
```

## History

The experiment harness (`exp/`), its tests and the full study history up to
2026-10-12 are on branch `ir-before-cleanup-20261012`. The earlier IR
implementation is on `codex/ir-before-poc-20260929`. Raw run data of those
studies was moved out of the repository to `../netx-archive-20261012/`; the
retained reports link to paths there under `results/`.
