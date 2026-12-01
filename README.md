# NetX

An agent-driven investigation framework for gate-level reverse engineering and
functional ECO. CLI, MCP and the built-in agent share one durable application,
with bounded symbolic workers, immutable evidence and explicit proof scopes.

This branch adapts [REA's architecture](https://github.com/morluto/rea/tree/40b9c03f996270e944ff07cafb63be15ce903708)
to circuits. It builds on NetX's `ir` branch and integrates its `eco` branch.
See [architecture and REA correspondence](docs/framework/architecture.md),
[agent workflow](docs/framework/agent-workflow.md), and
[evaluation protocol](docs/framework/evaluation.md), and
[executed validation/results](docs/framework/validation.md).

The installed Linux commands at `159ff8d` passed all 44 original contest
cases under their respective deadlines. On ICCAD2022 A, NetX recovered
30 of 30 cases with total typed RTL cost **491** versus **498** for RTLREX.
On ICCAD2021 A, NetX proved 14 of 14 patches with total cost **152** versus
**431** for FunctionalECO.
[Installed replay and proof receipts](docs/framework/reverse-live-pair-reuse-results.json)

The published [recovered RTL](docs/framework/artifacts/iccad2022-a) and
[functional ECO patches](docs/framework/artifacts/iccad2021-a) include
source-bound proof records. All 30 recovered top modules retain the formal
port order of the original source.
The [evaluation](docs/framework/evaluation.md#source-verified-public-contest-results)
records proof methods, deadlines and the matched Agent baseline. Run
`python -m benchmarks.public_artifacts` from the checkout to re-score and
prove the released files.
In the [same-environment ECO run](docs/framework/evaluation.md#same-environment-eco-runtime),
both solvers passed 14/14 cases. NetX used 850.403 seconds at total cost 152.
FunctionalECO used 41.732 seconds at total cost 431.

Against every published per-case result available (RTLREX, the reported
contest best, WolFEx and Hybrid-DATE for ICCAD 2022; the per-case contest best,
the Beta rank-one entries and FunctionalECO for ICCAD 2021), NetX is never
higher on any case. [State-of-the-art scope and caveats](docs/framework/evaluation.md#state-of-the-art-against-every-published-per-case-result)

NetX makes the Agent itself faster and better. In two complete matched
30-pair ICCAD2022 A cohorts (same model, inputs, deadline and grader), the
Agent with NetX accepted 30/30 cases at total cost 492 and 491. The Agent
without NetX accepted 28 and 25. NetX cut workflow time by 49% and 46% and
uncached tokens by about a third. On ICCAD2021 A, the matched guided-ECO
cohort passed 14/14 in both arms, and the NetX arm used 38% less time.
[Matched Agent cohorts](docs/framework/evaluation.md#complete-matched-reverse-agent-cohorts-with-the-portfolio-policy-2026-11-22)

On ICCAD 2017 Problem A (resource-aware patch generation; all 20 units,
1,800 s each), NetX produces an independently proved patch for every unit.
Its cost is below every published top-three entry on 4 units and equals the
best on 14. It ranks first on 11 units. Applying the contest's rank scoring to
NetX and the published top three gives NetX 154 points, against 137 for the
first-place team, 111 for the second and 97 for the third. The other eleven
teams' results are unpublished.
[ICCAD 2017 evaluation](docs/framework/iccad2017.md)

The MCP surface is kept problem-generic rather than contest-specific: generic
task names, general RTL idiom recovery, more netlist front ends and a
held-out EPFL benchmark suite. On the 20 EPFL netlists, the fixed portfolio
went from 1 to 9 proved recoveries. In a matched 20-pair EPFL Agent cohort,
the Agent with NetX accepted 15 cases and the Agent without NetX accepted 10.
On jointly solved cases, cost was 653 vs 2,800 and NetX was 11% faster. NetX
spent more total time, because it pursued and solved harder cases.
[Generality beyond the contests](docs/framework/generality.md)

## Install (Probe-First One-Command Installer)

Run the probe-first installer to reuse any locally installed EDA tools (`yosys`, `yosys-abc`, `bitwuzla`, `arisca`) and automatically install only what is missing together with `netx[all]`:

```sh
bash scripts/install.sh
# Or install and register NetX MCP + Skill in Claude Code, Codex CLI, and DeepSeek Harness (DSH):
bash scripts/install.sh --agents claude,codex,dsh
# Probe local environment without installing:
bash scripts/install.sh --check-only
```

Or install Python dependencies manually with `uv` (Python 3.12+ for all extras, `yosys` + `yosys-abc` on PATH):

```sh
uv sync --all-extras --locked
.venv/bin/netx doctor
.venv/bin/netx --help
.venv/bin/netx-agent --help
```

The basic package supports Python 3.10+. Optional extras include `all`, `mcp`, `agent`,
`sat`, `egraph`, `scoring` and `dev`. `NETX_YOSYS`, `NETX_ABC`, `NETX_ARISCA`, `NETX_BITWUZLA`,
and `NETX_AMULET` select checker executables (standard `~/.local/bin` and `oss-cad-suite`
locations are also probed automatically). Missing backends do not count as proofs. The bounded
worker currently requires POSIX process groups (Linux/macOS).

## Agent Integration: MCP + Skill (Claude Code / Codex / DeepSeek DSH)

NetX ships with a production stdio MCP server (`netx-mcp` / `python -m netx.server.mcp`) and a
portable Agent Skill ([`skills/netx/SKILL.md`](skills/netx/SKILL.md) +
[`skills/netx/references/strategy-guide.md`](skills/netx/references/strategy-guide.md)) designed
so users can invoke NetX with a single natural-language sentence (e.g., *"帮我恢复这个网表 `design.v`"*,
*"Reverse-engineer `circuit.v` into compact behavioral Verilog"*, or *"Generate an ECO patch for `G1.v`"*).

Use `netx setup-agent` to preview (default) or install (`--install`) both the MCP server config
(with detected absolute binary paths and `NETX_ALLOW_EXPORT_PATH=1`) and `SKILL.md`:

```sh
# Claude Code (~/.claude.json + ~/.claude/skills/netx)
netx setup-agent --agent claude --install

# OpenAI Codex CLI (~/.codex/config.toml with tool_timeout_sec=600 + ~/.agents/skills/netx)
netx setup-agent --agent codex --install

# DeepSeek Harness / DSH (auto-merges `- insert:` into ~/.dsh/profiles/desktop/cordis.patch.yml + ~/.dsh/skills/netx)
netx setup-agent --agent dsh --install
# Or target a specific DSH profile / directory:
netx setup-agent --agent dsh --dsh-profile web --install

# Preview configs without modifying files
netx setup-agent --agent all
```

High-level file-path-friendly MCP tools (avoid copying large Verilog inline):
`check_environment`, `open_target`, `audit_rtl_cost`, `check_rtl` (supports `verilog_path`,
`sim_only=True`, auto-applied `recommended_timeouts`, and declarative `strategy: {cuts, split, bridge}`),
`check_rtl_rewrite`, `recover_rtl`, `export_artifact`, plus the full immutable-ledger tools
(`operations`, `invoke`, `invoke_batch`, `inspect_evidence`, `list_evidence`, `list_unknowns`,
`export_evidence_bundle`).

## ICCAD command-line entry points

Install the scoring and solver extras and use a Linux toolchain. The installed
executables accept the contest argument order and write a single Verilog
output file.

```sh
.venv/bin/eco R1.v R2.v G1.v patch.v
.venv/bin/netx-iccad22 -input netlist.v -output recovered.v
```

The adapters use the same proved guided ECO and arithmetic portfolio operations
as the interactive application. Each sets the contest wall-time limit and uses
one logical CPU on Linux. The reverse adapter reads only the specified netlist
and can automatically pack a proved weighted accumulator to lower its source
cost. It checks the original top-level port order, types and 70% gate-count
reduction rule. Both require a full source-bound proof before publishing output
and replace the destination atomically. Install Yosys, ABC and the arithmetic
proof backend as described above.

[Installed command smoke results](docs/framework/contest-entry-smoke.json)

## Shared CLI and MCP

```sh
.venv/bin/netx --workspace .netx open /absolute/path/design.v
# Copy session_id from the JSON response:
.venv/bin/netx --workspace .netx operations SESSION_ID
.venv/bin/netx --workspace .netx call SESSION_ID overview
.venv/bin/netx --workspace .netx call SESSION_ID check \
  --args '{"po":"out1","expr":"in1 + in2"}' --timeout 30
.venv/bin/netx --workspace .netx evidence EVIDENCE_ID
.venv/bin/netx --workspace .netx export SESSION_ID new-evidence.json
```

Use `--revision N` on a call to reject stale concurrent updates. Sessions survive
process restarts. Target files are snapshotted on open; source-code or configured
checker changes require a new session. Export creates a new file and refuses to
overwrite one. Default workspace is `$NETX_WORKSPACE` or `.netx`.

`netx-mcp` serves stdio. A client configuration is:

```json
{
  "mcpServers": {
    "netx": {
      "command": "/absolute/path/NetX/.venv/bin/netx-mcp",
      "env": {"NETX_WORKSPACE": "/absolute/path/netx-investigations"}
    }
  }
}
```

Tools: `open_target`, `list_sessions`, `operations`, `invoke`,
`inspect_evidence`, `list_evidence`, `list_unknowns`, `export_evidence_bundle`.
After opening a target, discover its exact symbolic operation schemas with
`operations`. CLI and MCP have identical application semantics.

## Mixed bit/word recovery

Keep the bit graph as canonical semantics. `group` adds an ordered word view;
`locate`, simulation and fitting propose hypotheses. `replace` admits a word
expression only after a proof. Other gates remain at bit level. `retract` removes
an abstraction and its dependent definitions. `inspect_ir` exposes both levels,
including stable word identities and proof-revision references.

`export_ir` emits the composed word definitions and residual gates. `verify_ir`
checks that emitted design against all original output bits. Outputs are packed
into `netx_all` (the emitter may encode its identifier); this is an analysis
artifact, not a drop-in module preserving original output port names.

`recover_portfolio` runs the fixed arithmetic and hierarchical recovery
portfolio through the shared CLI and MCP API. It starts from the original
snapshot and publishes one selected artifact with its proof. If no
arithmetic or hierarchy strategy proves, its last stage is `recover_idioms`.
`recover_idioms` is also an operation of its own. It matches general RTL
idioms per output: shifts and rotations, decoders, priority and leading-zero
encoders, popcount thresholds, reductions, min/max with index, multiplexers,
grants, and lookup tables for small supports. It keeps unmatched outputs as
their original gates and admits the module only through the whole-artifact
check.

```sh
.venv/bin/netx --workspace .netx call SESSION_ID recover_portfolio --timeout 28800
```

`pack_weighted_sum` takes a proved artifact's evidence ID and SHA-256 from
the same session. Select an initialized accumulator wire in a parameter-free
module. NetX links the identity for a contiguous run of constant products
to the original netlist proof. For non-contiguous terms, pass `group_sizes`
to partition all eligible positive products, including products of sums of
two unsigned inputs. The group sizes must sum to the number of eligible
terms and the total must be at most 16. The operation uses the source scoring
extra. The optional `order_trials` argument compares lowered AIG size across
lane layouts. Omit both `module` and `signal` to select a target automatically
using source cost.

```sh
.venv/bin/netx --workspace .netx call SESSION_ID pack_weighted_sum --timeout 600 \
  --args '{"evidence_id":"PROOF_ID","artifact_sha256":"BASELINE_SHA256","module":"top","signal":"sum"}'
```

Use the same arguments with MCP `invoke`. Export a proved result using its
new evidence ID and artifact SHA-256.

`recover` provides fixed `netx` and `wolfex` comparison policies. It independently
rechecks output expressions and, before declaring success, the emitted full RTL.
The WolFEx policy is a local reproduction, not author-provided reference software.

Supported inputs: structural gate-level Verilog (Verilog primitives or Yosys
internal gate cells) and combinational AIGER. For AIGER,
`open --structural-view` analyzes a primitive-gate Verilog view, proved
equivalent to the AIGER by name-matched ABC `cec`, so Verilog-only proof
backends also apply. Cell-library inputs with the existing explicit step-view contract can be analyzed
as arbitrary-state transition relations. Two-state combinational/step equivalence
does not establish reset-based sequential equivalence. Clocked RTL recovery,
multiple clock domains and four-state X/Z semantics are not certified here.

## ECO

```sh
.venv/bin/netx --workspace .netx open /case/g1.v --task eco \
  --old-spec /case/r1.v --golden /case/r2.v
.venv/bin/netx --workspace .netx call SESSION_ID solve \
  --args '{"strategy":"guided","budget_s":160}' --timeout 165
```

Guided ECO reports the lowest-cost independently proved patch it finds.
Use the returned evidence ID and patch SHA-256 with `netx export-artifact`
to save the selected patch.

```sh
.venv/bin/netx --workspace .netx call SESSION_ID prove_eco_bound \
  --args '{"max_cost":5}' --timeout 3600
```

`prove_eco_bound` also works through MCP `invoke`. It checks the original
G1 and R2 across all named repair sites in the acyclic, two-state scalar
patch model. It returns `lower_bound` once every import partition is excluded.
Use `imports` to request one partition and `samples` to replay a bank of
complete input-word assignments. The proof receipt binds the original source
hashes and reports each partition's SAT dimensions and DIMACS hash. Each
partition uses the first `sample_count` assignments from the recorded bank.
Set `solver` to `Kissat404` or `Cadical300` to solve a fixed bank under
the call deadline. The default CEGIS solver can extend the bank with
counterexamples. A satisfiable fixed bank records an unknown partition.

The ECO2021 provider also exposes `rectify`, `rectify_all`, `combine`, `status`
and `overview`. Resource-aware rectification is available through
`--task eco-weighted --golden G.v --weights weight.txt` with `F.v` as the input.
Its `solve` patches targets one at a time with later targets free, using
golden-cone transplants and weighted SAT supports (`strategy: sequential`, the
default). `joint` searches one shared support, and `rectify_sequential` runs
one ordered pass.
Task names are generic: `eco` is functional ECO (implementation, old spec,
new spec) and `eco-weighted` is resource-aware rectification. The earlier
`eco2021` and `eco2017` spellings are still accepted as aliases.
A support proof is distinct from patch correctness. Only final whole-patch CEC
certifies a patch; returned evidence retains its Verilog artifact.

## Agent

External agents can use MCP directly. The built-in Anthropic tool-use agent
requires `ANTHROPIC_API_KEY` and an explicitly selected model:

```sh
.venv/bin/netx-agent SESSION_ID --workspace .netx --model MODEL_ID \
  --max-turns 40 --seconds 600 --operation-seconds 60 --token-budget 100000
```

Agent trajectories persist under `.netx/agent-runs/` and reference application
evidence. A model's `finish` summary is an analyst statement, never a proof.
Token budget stops after observed usage; input tokens can cross that limit.
The model request uses the remaining timeout and disables SDK retries; this is
not a billing cap. No paid model run is required for CLI/MCP or symbolic baselines.

## Validation and experiments

```sh
.venv/bin/python -m pytest -q
.venv/bin/python -m benchmarks.framework --suite both --flows netx,wolfex \
  --timeout 60 --jobs 4 --out results/a-new-run
```

The runner retains all cases, including errors and timeouts, and writes input,
implementation, toolchain and dependency identities, budgets, evidence and
per-case results. Expression cost, independent source-RTL cost audit and patch
AIG size are labeled separately. The short-budget command above is for local
diagnostics. The [evaluation](docs/framework/evaluation.md) records the full
contest-time runs and controlled Agent comparisons. Benchmark input provenance
is documented under [benchmarks](benchmarks/README.md).

The installed ICCAD 2022 A command passed all 30 PA-30 cases with a total RTL
source cost of **491**, compared with **498** for the published RTLREX outputs.
[Installed-command results](docs/framework/installed-pa30-low-slice-results.json)

The installed ICCAD 2021 A command passed all 14 cases. NetX's total patch
cost was **152**, compared with **431** for the published FunctionalECO outputs.
[Installed ECO results](docs/framework/installed-eco-cone-pruning-results.json)
and [paired runtime comparison](docs/framework/eco-paired-native-results.json)

The [Agent-without-NetX baseline](docs/framework/agent-only-baseline.md) gives
the same model anonymous raw inputs and generic sandboxed file/program tools.
It records actual artifact quality, whole-run time, cached/uncached usage and
a separate common final check. The
[full matched cohorts](docs/framework/evaluation.md#complete-matched-agent-cohort-at-b317f01)
report both tracks.

## Layout

- `netx/contracts/`, `domain/`: boundary request models and pure identities.
- `netx/application/`: provider dispatch, transactional ledger and process ownership.
- `netx/providers/`: reverse, mixed-representation and ECO adapters.
- `netx/server/`, `cli.py`, `agent/investigator.py`: thin entry points and orchestration.
- `netx/api/`, `circuit/`, `poly/`, `regress/`, `expr/`, `verify/`, `sat/`, `eco/`: symbolic engines.
- `netx/flow/`: fixed comparison policies; `benchmarks/`: fixtures and evaluation.

Legacy interfaces remain as `netx-ops`, `netx-legacy-mcp` and
`netx-legacy-agent`. They do not provide the new application's persistence and
proof-admission guarantees. Historical reports under `docs/` describe their
original revisions and must not be quoted as measurements of this branch.
