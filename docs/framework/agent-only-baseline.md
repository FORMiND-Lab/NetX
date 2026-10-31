# Agent without NetX baseline

This baseline tests whether an Agent can perform the same task using raw input
files, its own scripts and standard EDA programs, without NetX recovery,
analysis, IR, patching or verification capabilities. It is a workflow baseline;
atomic/mixed NetX remains the separate IR ablation.

The predeclared pilot has four cases in this order: reverse test01, ECO2021
test01, reverse test02, ECO2021 test02. It uses `gpt-6-astra`, reasoning `high`,
the same authenticated Codex CLI 0.165.0, and the full case deadlines of 28800
and 3600 seconds. These cases are a small pilot, not a representative corpus
ranking. Preserve all failures, timeouts and planned cases in the denominator.

The Agent sees a random directory name and `inputs/circuit.v` or
`inputs/G1.v`, `R1.v`, `R2.v`. Benchmark identifiers, other experiment outputs,
NetX sources and reference answers are not exposed. The client disables native
shell tools, web search, plugins, skills, memory and nested agents. A separate
MCP server exposes only `list_files`, `read_file`, `write_file`, and
`run_program`. It imports no NetX modules. Agent code may build new analysis,
simulation, transformation and proof scripts from scratch.

Every executed program is wrapped in a macOS `sandbox-exec` default-deny
profile. Readable data are the anonymous case, standard system/Homebrew
runtimes and the Arisca executable; writes are restricted to `work/` and
`tmp/`. Tool subprocess networking is denied. Python uses `-I -S` and a clean
environment. File APIs use directory file descriptors, reject symlink
traversal, and open nonblocking before rejecting every nonregular file with
`fstat` (including FIFO/device files). Input files are read-only. The standard programs include the same
Yosys, ABC and Arisca executables used by NetX. Agent Python can also invoke
system programs within the same sandbox; this is generic programming access,
not an executable whitelist restricted to only four binaries.

Before every trial, the harness fails closed unless it observes all required
isolation probes: allowed Python and all three EDA programs work; external
file access, NetX source access, normal/explicit NetX imports, parent directory
enumeration, hardlink/symlink escape and direct network access fail. The
profile, hashes, raw probe output and raw model/tool trajectories are retained.
These checks establish the observed restrictions, not immunity to every OS
vulnerability. Runtime directories remain readable. This setup matches contest
wall deadlines; macOS, cloud inference and concurrent host load do not certify
original contest hardware or no-parallelism compliance.

The Agent must write `work/candidate.v` for reverse engineering or
`work/patch.v` for ECO. It receives no task-specific final-grader feedback.
After the client exits, a trusted evaluator checks the actual artifact. For
reverse, it checks the full original interface and Yosys/ABC equivalence,
then uses the same independent published-formula cost audit and 70% reduction
threshold. ECO uses the independent raw-source patch verifier and the same
scalar-primitive cost audit. The Agent cannot call or read this evaluator.

For paired comparisons, both arms' actual artifacts go through that same
external grader. Preserve the original NetX proof status as a separate column:
a timeout of the common checker cannot erase an existing valid SCA proof.
External grading time is reported separately. Include backend hash, input
provenance, model, reasoning, client and budget matches in the comparison.
NetX source versions and tool-interface/prompt differences remain explicit
confounders; a few cases cannot establish an overall NetX advantage.

Reports retain raw provider `input_tokens`, `cached_input_tokens`,
`output_tokens`, and `reasoning_output_tokens`. Cached input is a subset of
input, and reasoning output is a subset of output: add only input plus output
for a total token count. Missing usage is unavailable, not zero; usage from a
truncated/failed turn may be incomplete. Tool handler wall time is measured;
remaining wall time includes model, network, client and MCP overhead and is
not claimed to be pure inference time. Child CPU measurements use process-wide
`RUSAGE_CHILDREN` differences and may overlap if generic calls run concurrently.

The pilot runner is `python -m benchmarks.agent_only --pilot ...`; run it from
a frozen source snapshot. `benchmarks.agent_only_compare` produces an external
paired table without selecting the best NetX policy or discarding failed cases.

The revised harness records direct Arisca portfolio arguments and possible
portfolio strings in Python calls. It cannot fully enforce or audit worker
counts inside arbitrary Agent-written Python/system programs. Do not describe
this as a certified single-worker comparison. For the original frozen pilot,
independently audit actual tool arguments, overlapping execution intervals and
regular output files rather than retroactively changing the running harness.

The revised harness privately snapshots each changed final-artifact file after
each tool returns. It stores content-addressed source bytes, SHA-256 and a
monotonic-clock observation offset outside the anonymous case, without giving
proof/score feedback to the Agent. Offline grading can then measure first
observed valid/quality-accepted artifact versions. Observation times are upper
bounds on creation latency; changes within one long program invocation may
not all be observed. Existing pilot logs have no complete version history, so
first-valid-artifact latency remains unavailable and is not inferred from mtime.

Trial and comparison records also bind the trusted evaluator's NetX package
implementation hash, directly used source hashes, actual import paths, grading
tool hashes and package versions. Original pilot provenance is a separate
supplement describing its unchanged frozen snapshot; its raw manifests are
not rewritten. Whole-trial wall time, timeout and client-network diagnostics
must be shown together. Network-disturbed rows cannot establish pure algorithm
speed, even if their final artifacts remain valid.

Example (macOS with the tested sandbox runtime):

```sh
.venv/bin/python -m benchmarks.agent_only --pilot \
  --client /absolute/path/codex --model gpt-6-astra --reasoning high \
  --arisca /absolute/path/arisca --out /absolute/path/new-agent-only-run
```

Use `--suite reverse --case test01` (or `--suite eco2021 --case test01`)
instead of `--pilot` for one audited fixture. The output directory must be new.
Record the exact plain Python, Yosys, ABC and Arisca binaries; override their
paths explicitly when the defaults do not match the NetX comparison arm.


### Snapshot time semantics

`agent-only-artifact-observation.v2` records monotonic capture start and
completion separately. The legacy `observed_elapsed_seconds` field remains a
capture-start timestamp and is explicitly labeled as such. Only completion
bounds when the captured bytes became available; it is not an exact artifact
creation time. An independently proved snapshot may establish a first-valid
**observed** result by that completion time. An earlier unobserved version may
have been valid already. Grading time remains separate from Agent runtime.

Historical v1 records did not store completion. Do not reinterpret their
start as a completion upper bound or infer missing times from file mtime.
A demonstrably serial subsequent observation can bound the preceding capture;
otherwise the completed trial end is only a conservative upper bound. Live
frozen experiments retain their original schema and evidence.
