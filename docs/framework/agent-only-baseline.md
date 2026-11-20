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

On macOS, executed programs use a default-deny `sandbox-exec` profile with
read access to the case and the standard system/Homebrew runtimes. On Linux,
the lab requires `/usr/bin/bwrap` with unprivileged user namespaces and
`--disable-userns` support. It mounts the case at `/case` with separate
writable mounts for `work/` and `tmp/`, read-only distribution runtimes and
individual trusted executables outside those runtimes. Use distribution Python,
Yosys and ABC, or standalone tool binaries. Both backends give tool subprocesses
a clean environment and deny networking. Python uses `-I -S`.
File APIs use directory file descriptors, reject symlink
traversal, and open nonblocking before rejecting every nonregular file with
`fstat` (including FIFO/device files). Input files are read-only. The standard programs include the same
Yosys, ABC and Arisca executables used by NetX. Agent Python can also invoke
system programs within the same sandbox; this is generic programming access,
not an executable whitelist restricted to only four binaries.

Before every trial, the harness fails closed unless it observes all required
isolation probes. Python and all three EDA programs must start, case inputs
must be readable and immutable from tools, and out-of-case paths, NetX
imports, link traversal and direct network access must be denied. The launcher
profile, hashes, probe output and raw model/tool trajectories are retained.
The harness enforces contest wall deadlines and records worker observations.
Competition hardware and single-worker compliance require separate
measurement.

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

The [published ICCAD2021 A paired report](agent-eco-guided-3609de4.json)
contains its original execution order. With Codex CLI and the EDA tools
available on Linux, run that schedule on the current checkout with

```sh
.venv/bin/python -m benchmarks.agent_only \
  --paired-plan docs/framework/agent-eco-guided-3609de4.json \
  --client /absolute/path/codex --arisca /absolute/path/arisca \
  --out /absolute/path/new-matched-eco-run
```

The runner checks the public input hashes and requires one pure and one
NetX-assisted trial per case with the same model, reasoning and grader. It
keeps the original order and the contest workflow limits. Each trial has
an isolated workspace and its own final grade and token receipt.
`summary.json` lists matched time, verified cost and both token counts once
both arms of a case finish.

For large reverse artifacts, `--grader partitioned` lets either arm submit
`work/partition_plan.json` alongside an artifact-bound decomposition in
`work/witnesses.json`. The plan names raw controls and requests bounded
ranges. The evaluator constructs the actual component pairs and runs its own
proofs in a fresh session. If a batch can prove only a contiguous prefix
within its call limits, the evaluator resumes at the first uncovered context.
The final check authenticates each saved interval and requires every context
exactly once, the original source bridge, and all component inputs and public
outputs. The Agent runs under its contest
workflow deadline, and this external grader has a separate 7,200-second cap.
Either arm can also submit an intermediate `work/reference.v`, with optional
`work/reference_witnesses.json` and `work/reference_partition_plan.json` bound
to that file's SHA-256. The evaluator proves the reference against the original
before checking equivalence between the reference and `work/candidate.v`.
Both checks share the external cap. The evaluator scores the final candidate's
bytes, and the reference never contributes a score.
Compare its results under the same grader mode and keep prior raw and hybrid
runs as separate profiles.

`--grader partitioned-extended` uses the same partition and rewrite checks.
For a file with valid artifact-bound PI expression witnesses and no
decomposition, it allows 300 seconds per proof backend instead of 120.
The evaluator records the selected budget and independently proves the
witnesses against the original gates and the submitted RTL. Both arms can use
this profile under the same 7,200-second external cap. Record its grades
separately when replaying artifacts from a frozen `partitioned` run.

On PA-30 `test09`, the frozen NetX-assisted trial produced cost-3 RTL in
370.648 seconds. Its 120-second backend cap left the original circuit's
equivalence to the output witness unknown. The same submission and witnesses
passed the extended grade in 150.765 seconds on one Debian ARM64 vCPU with
identical solver binaries. Both output proof obligations passed using
shifted-polynomial proof with Arisca, and the RTL preserved the positional
interface. The replay used zero additional model calls. The exact submitted
bytes and both grades are recorded in the
[test09 replay manifest](agent-reverse-test09-witness-replay.json).

In a matched pilot at `079cd78`, GPT-6-astra with high reasoning completed
all six trials under the 28,800-second case cap. Both
`test09` artifacts have identical bytes and preserve the positional
interface. Their frozen grades were both unknown. The two original witness
expressions independently proved the same submitted RTL under the
300-second profile. The weighted residual proof at `776f6a3` then proved
both with the original 120-second backend cap, taking 19.913 seconds for
the NetX submission and 17.544 seconds for the pure submission on one Debian
ARM64 vCPU. Both `test12` submissions passed the original external grader.

| Case | Verified cost, either arm | Pure seconds | NetX seconds | Pure tokens | NetX tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| `test09` | 3 | 883.005 | 370.648 | 3,070,637 | 877,477 |
| `test12` | 23 | 306.289 | 99.124 | 1,542,595 | 205,728 |

Workflow times exclude external grading. Tokens include cached input.
On `test26`, the NetX arm submitted the exact
[published RTL](artifacts/iccad2022-a/test26.v) at cost 46 in 1,136.773
seconds using 2,908,045 tokens. Its separate final grade passed in 454.596
seconds. Pure submitted its cost-882 RTL in 1,201.320 seconds using
6,832,349 tokens. Its decomposition used an existing output name for an
internal word label. Both output miters subsequently reached their time
limits, leaving the frozen grade unknown.

An independent replay at `37e9cd9` checked both exact `test26` submissions
against the same original-source-proved RTL. The typed verifier discharged
both outputs in each arm on one Debian ARM64 vCPU. The pure submission's
comparison took 3.683 seconds including baseline lowering. Combining the
frozen proofs with the separate `test09` and `test26` replays verifies all
three submitted artifacts in each arm, with total RTL costs of 72
for NetX and 908 for pure. The replay preserves the original scores and
uses no model calls.

A second replay proved the byte-identical pure submission directly against
the original netlist in 1,335.220 seconds on macOS ARM64. It renamed the
colliding scope label in the untrusted witness and partition metadata.
The grader independently checked 13 component relations, including 59
partition chunks, then proved their wiring and both 16-bit outputs.
This external grading time is separate from the model workflow.
[Direct source proof and replay inputs](agent-reverse-test26-direct-replay.json)

Across all three cases, frozen grades accepted two NetX submissions and
one pure submission. NetX used 1,606.546 workflow seconds and 3,991,250
tokens. Pure used 2,390.613 seconds and 11,445,581 tokens. Uncached input
plus output totaled 173,394 tokens with NetX and 360,781 with pure.
[Per-trial usage, both grader versions and exact submissions](agent-reverse-positional-pilot-079cd78.json)

### Frozen reverse test26 follow-up

Both arms used NetX source snapshot `4de5770`, GPT-6 Astra with high reasoning,
fresh anonymous cases, the same input and generic tools, and a 28,800-second
workflow deadline. The NetX arm also received the arithmetic MCP operations.
The external grader had the same separate 7,200-second partition budget for
both arms. It validated the exact final files submitted at workflow exit.

| Arm | External grade | Final RTL cost | Workflow (s) | External grading (s) | Input + output tokens | Uncached input + output tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| Generic lab | Unknown | 102 | 3,489.729 | 3,266.323 | 16,624,334 | 181,198 |
| Generic lab + NetX | Proved | 46 | 4,214.844 | 3,071.940 | 10,164,831 | 152,671 |

The generic lab proof completed 60 local batches. Its 512-context `weights`
batch reached the 1,800-second call limit, and the scheduled whole-RTL fallback
was inconclusive. After both model turns, a separate ABC miter proved the two
exact final RTL files equivalent across every public output in 6.23 seconds.
The NetX endpoint already had a sealed all-output proof against the original
with no input assumptions. This establishes functional equivalence of the
generic lab artifact by transitivity. The frozen grade remains unknown.

The first captured copies of the exact final bytes completed by 187.775
seconds for the generic lab and 4,191.255 seconds for the NetX arm. These
timestamps measure post-tool capture completion. The provider usage is
complete in both rows. This is one public development case on a shared macOS
host with cloud inference.

With evaluator `28c8e3c`, a fresh replay of the same generic lab bytes and
partition plan proved both public output words directly against the original
netlist in 2,620.47 seconds. All 24,320 declared contexts across the twelve
components were covered exactly once. The largest batch proved all 512
`weights` contexts in 1,666.74 seconds. The replay used only the original
input and generic lab submission. Its certificate is separate from the
earlier experiment's frozen grade and recorded model usage.

A separate replay with evaluator `1eac76f` again proved the exact cost-102
submission. All 24,320 contexts and both original outputs passed independently.
Its full regrade took 2,720.97 seconds on the shared macOS host. The two
whole-artifact replays establish proof repeatability at their recorded
settings. They were unsynchronized runs under different host load.

### Frozen test26 Agent pair on Debian ARM64

Both arms used GPT-6 Astra with high reasoning, one Linux vCPU for local
work, the original gate netlist, source snapshot `b317f01`, and the same
partitioned external evaluator. The workflow cap was 28,800 seconds and
the separate evaluation cap was 7,200 seconds. Both exact final RTL
files passed the full original-output grade. The NetX arm used the
arithmetic MCP policy.

| Arm | RTL cost | Workflow (s) | External grading (s) | Input + output tokens | Uncached input + output tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Generic lab | 90 | 1,706.112 | 3,479.925 | 5,688,497 | 122,289 |
| Generic lab + NetX | 46 | 3,495.046 | 2,896.058 | 17,192,035 | 180,707 |

The cost reduction came with 1,788.933 additional workflow seconds and
11,503,538 additional total tokens. Both arms reported complete provider
usage. The generic-lab tool log contains the exact proved final bytes by
1,680.239 workflow seconds. The comparison measures one case under this
model and policy.

### Frozen ECO test10 and test12 follow-up

The two paired cases used NetX `6d9a6de`, GPT-6 Astra with high reasoning, a
3,600-second workflow cap, fresh task contexts, and the same external raw ECO
checker. Test12 used fresh trials after the earlier interruption. Proofs of the
final files use the same scalar primitive cost audit.

| Case | Tools | Final cost | Workflow seconds | First observed at final cost (s) | Input + output tokens | Uncached input + output tokens |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| test10 | Generic lab | 7 | 787.8 | 81.5 | 944,938 | 74,538 |
| test10 | Generic lab + NetX | 7 | 573.2 | 406.2 | 2,521,074 | 104,178 |
| test12 | Generic lab | 16 | 480.1 | 228.5 | 614,235 | 49,243 |
| test12 | Generic lab + NetX | 16 | 715.7 | 197.6 | 2,682,350 | 115,310 |

First-observed times come from post-tool captures graded independently after
the agents finished. A capture can occur after file creation. Both cases are
public development examples. Workflow timings include time spent trying
further improvements after the final-cost artifact had been observed. The
shared macOS host and cloud inference give wall-time measurements with the
contest case deadline, with separate certification still needed for the
competition resource profile.
Record the exact plain Python, Yosys, ABC and Arisca binaries; override their
paths explicitly when the defaults do not match the NetX comparison arm.

### Linux recheck of the full frozen ECO cohort

We replayed the 28 exact final patches from `b0616a39` against the official
G1/R2 files with the raw-source checker on a one-vCPU Debian ARM64 guest.
Stock Yosys and ABC proved all original outputs for all 14 designs in each
arm. The typed patch cost sums were 154 for the NetX arm and 156 for the
generic lab. Every row retained its patch digest, both
original-netlist digests, and ABC verdict.

The run used already generated artifacts. The original model workflow
timings and resource evidence remain bound to their original trials.

### Linux toolchain and transport check

A one-vCPU Debian ARM64 guest ran the 14 startup isolation probes with its
distribution Python, Yosys and ABC and a locally built Arisca. The Arisca
binary was built offline from the pinned source and AIGER submodule using
Rust 1.88. It proved the upstream adder example inside the generic lab.
The fixed runner proved both ICCAD suites' `test01` cases. MCP proved the
reverse artifact and the ECO repair, and the CLI recorded a new reverse proof
in the same session opened through MCP. These checks used symbolic tools
and independent proof under the guest's single virtual CPU.

On the same guest, the fixed ECO portfolio ran serially on all 14 official
G1/R1/R2 cases from a fresh start. It generated and proved all 14 patches in
646.61 seconds with a total cost of 833. This measures the fixed frontier and
bitwise strategies. The model workflows used the wider set of symbolic
operations and their own program analysis.

At `b317f01`, we paired the frontier/bitwise portfolio with the fixed
shared-material portfolio on all 14 ICCAD2021 cases. Both arms used fresh
G1/R1/R2 inputs, the same offline one-vCPU Debian toolchain and a 3,600-second
case limit. We alternated arm order per case. All 28 generated patches passed
an all-output raw-source G1/R2 check. The source cost sum was 833 for the
control and 792 with shared material. `test02` improved from 42 to 2 and
`test05` from 2 to 1. The other 12 costs tied. Total measured workflow time
was 651.28 and 844.00 seconds, respectively. The audit independently parsed
each patch's cost and checked its digest against the retained proof and the
original input digests. This pair used zero model calls.

Two later one-vCPU Linux runs used the same original inputs and EDA binaries.
`cb5146b` added factored sharing of raw input bits and proved all 14 patches
at total cost 630 in 891.47 seconds. `test06` and `test07` fell from 79 and
87 to 2 each. `21751b4` added bounded paired-input Boolean functions and
proved all 14 at total cost 414 in 1,012.02 seconds. `test03` fell from 227
to 11. The other cost results agreed with the preceding run. These separate
cohorts describe observed workflow time. No model was used in either run.
The targeted `a75c2a1` Linux check added word-level input rewiring and reduced
`test13` from 111 to 39, with independent all-output proof. It used the same
input and EDA digests as the preceding cohort and took 9.47 seconds.

At `7c9fa60`, the fixed portfolio added word rewiring and control-dependent
phase repairs to the existing stages. It generated and proved patches for
all 14 original cases on the same one-vCPU Debian toolchain. The total
source cost was 191 in 1,217.43 workflow seconds. The original G1/R1/R2
digests and EDA digests matched the `21751b4` cohort. The independent audit
checked each exact patch hash, the raw-source all-output proof and the
published-formula source cost.

| Case | `21751b4` cost | `7c9fa60` cost | Selected stage |
| --- | ---: | ---: | --- |
| `test01` | 5 | 3 | Word rewire |
| `test09` | 9 | 5 | Word rewire |
| `test11` | 12 | 11 | Word rewire |
| `test13` | 111 | 39 | Word rewire |
| `test14` | 198 | 54 | Control phase |

The other nine patch costs tied. The 3 GiB guest killed two Yosys processes
in fallback work on `test03`. The retained patch from the paired-input stage
passed the complete raw-source proof. The aggregate elapsed time describes
this resource-constrained run.

The targeted Linux run of `71c136e` used the same original inputs and tools
for `test12`. Single-input phase repair with residual output correction
reduced its cost from 30 to 16, with complete raw-source proof in a
9.15-second workflow. A separate macOS stdio MCP run at `7c9fa60` generated
the same initial `test14` control-phase artifact as the 14-case Linux run.
The macOS scalar rewrite and whole-output proof accepted a cost-51 patch.
An independent Linux replay also proved that exact cost-51 patch against the
original sources. In the Linux generation run, Yosys 0.52 interpreted the
second item of the scalar ABC gate list as a command and the application
retained the verified cost-54 candidate. Passing the same commands through
a Yosys script file produced the byte-identical cost-51 patch on Debian and
passed the raw-source proof.

Targeted Linux runs of `46ac354` used the same original inputs and tools.
The larger direct-import library reduced `test08` from 7 to 4. The
two-import, one-binary-root library reduced `test09` from 5 to 4. Both
patches passed the independent raw-source proof. The workflows took 58.67
and 257.25 seconds, respectively. The `test12`, `test08` and `test09` runs
are case-specific evaluations of their respective snapshots.

The subsequent `23c36d7` full Linux matrix used the same 14 original cases,
one-vCPU Debian toolchain, and 3,600-second case cap. All patches passed the
independent all-output check in 1,582.54 total workflow seconds. Source cost
fell from 191 to 170. `test08` and `test09` both reached 4, `test12` reached
16 and `test14` reached 51. The other ten costs tied. Two Yosys fallback
processes on `test03` were killed by the 3 GiB guest's memory limit. Its
separately proved cost-11 patch was retained.

At `dab6305`, a targeted macOS fixed-runner evaluation for `test10` used the
original G1/R1/R2 files and proved a cost-7 patch. The bitwise stage in the
same run had produced a proved cost-23 patch. Unary-boundary search selected
three rectification points from original inverter and buffer outputs and
used primary inputs and the unary gates' fanins as imports. The fixed
workflow took 188.19 seconds. A separate stdio MCP session with the same
inputs derived and proved a cost-7 patch in 5.83 seconds from target open
through proof export. The public case's repair shape informed the search
scope. Both discovery runs used only the original case files and the same
bounded structural search policy.
The targeted one-vCPU Debian run at `dab6305` also selected the cost-7
unary-boundary patch and verified all outputs from the original inputs.
The full fixed workflow took 192.18 seconds.

The full one-vCPU Debian rerun used the same original inputs, tool
executables and 3,600-second case cap. All 14 patches passed independent
all-output checks in 1,614.51 total workflow seconds. Source cost moved
from 170 to 154 because `test10` fell from 23 to 7. The other thirteen costs
tied. Two Yosys fallback processes on `test03` hit the 3 GiB guest memory
limit, and the portfolio retained the independently proved cost-11 patch.
An inventory of the guest archive matched every tracked NetX Python file
to `dab6305`. The guest fingerprint also counted eight inert macOS
AppleDouble metadata files.

Matching published case labels against the minimum reported costs of
Table 5.1 and Table 5.3 in Yen-Ju Lee's 2024 thesis gives eleven lower costs
and three ties. The thesis omits input hashes and emitted patches, so this
comparison is conditional on the case-label correspondence.
[Thesis, pp. 35–36](https://doi.org/10.6342/NTU202403494)

The exact SOP fallback at `7ff6357` shares identical inversions and binary
subexpressions before Verilog emission. A targeted macOS `test03` replay
emitted both the previous and shared representations of each of the same 13
SAT-derived covers within the synthesis process. Their combined gate
operation count fell from 154,286 to 28,977 with identical supports. The
shared fallback produced a patch whose optimized source cost was 17,446.
The actual patch passed the parsed-graph check and an independent all-output
raw-source CEC against the original G1/R2. This diagnostic measures the
bitwise fallback. The fixed portfolio had already produced a proved
cost-11 candidate using its paired-input stage.

On the same one-vCPU, 3 GiB Debian toolchain, the original-input
`test03` portfolio at `7ff6357` finished in 467.65 seconds. Its bitwise
fallback passed independent raw-source CEC at optimized source cost
18,081. The earlier fallback was unresolved after two kernel OOM kills.
The new run recorded zero kernel OOM kills and retained the byte-identical
cost-11 paired-input patch as the final candidate. The guest's tracked
implementation files matched `7ff6357`. Eleven inert AppleDouble metadata
files contributed to the reported guest implementation fingerprint.

A clean source-locked Debian replay at the same revision then covered all
14 original cases. The runner verified its fingerprint against all 148
tracked Python implementation modules before opening any case. All selected
patches passed the independent raw checks, with total cost 154 in 1,546.12
workflow seconds. The run recorded zero kernel OOM kills, and the
`test03` bitwise fallback again completed and proved at cost 18,081.

### Paired Agent pilot with Linux tools and grading

At `b317f01`, the authenticated model client ran on the host and forwarded
MCP stdio over a local virtio console. The case harness, generic lab, bound
NetX server and independent final evaluator ran in a one-vCPU Debian ARM64
guest without a network interface. All four trials passed 14 isolation probes.
Both arms used `gpt-6-astra` with `high` reasoning, the same case digests,
client and EDA executable hashes, and the published per-case wall-clock cap.
The ECO pair ran the plain arm first. The reverse pair ran the NetX arm first.

| Task / case | Arm | Independent grade | Cost | Workflow seconds | Total tokens |
| --- | --- | --- | ---: | ---: | ---: |
| ECO 2021 / `test02` | Generic lab | Proved | 2 | 604.56 | 655,559 |
| ECO 2021 / `test02` | Lab plus NetX mixed | Proved | 2 | 277.48 | 954,069 |
| Reverse 2022 / `test01` | Generic lab | Proved | 2 | 56.79 | 77,236 |
| Reverse 2022 / `test01` | Lab plus NetX arithmetic | Proved | 2 | 80.86 | 136,489 |

Token totals count provider input plus output and include cached input once.
Workflow wall time includes model, client, transport and tools. Final grading
is timed separately. A single guest vCPU limits concurrent local execution.
The host model client uses cloud inference. These are one-repeat matched pilots
on the two listed cases.

In the separate full-cohort experiment at the same frozen revision, the
NetX arm of reverse `test26` submitted a cost-46 RTL in 3,495.05 seconds
within the 28,800-second contest workflow cap. It used 17,192,035
input-plus-output tokens including cached input, and 180,707
uncached-input-plus-output tokens. The final checker independently proved
both 16-bit outputs against the original netlist in 2,896.06 seconds under
its separate 7,200-second partition cap. A separate direct word-level SMT
miter passed both outputs against the published RTLREX artifact, whose
source cost was also 46. This row is a single completed arm of the native
pair. The matched generic-lab result remains pending at this checkpoint.

The native ECO `test02` trace isolated two large discovery responses. Focused
MCP views now page long constant-repair histories and shared-material witness
lists through the existing evidence reader. In an offline replay of the exact
records, the two response texts fell from 18,011 to 6,857 bytes and from
23,860 to 16,070 bytes. The paged fields have content digests and exact read
arguments. Status, scope and the other provider fields were equal. This replay
measured serialized response bytes, with zero additional model calls.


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

A separate readback audit can recover a bound from a frozen run whose
native archive retained tool logs and MCP responses. It joins a complete
lab file-read response by its exact result digest, checks the response bytes
against the independently proved final artifact, and uses the guest wall
timestamp and the recorded case deadline. This bounds the availability of
those exact bytes. Earlier unread revisions and the exact creation time
remain unobserved.

For the frozen native ECO `test09` NetX arm, a full lab read logged at
59.55 seconds contained the exact independently proved cost-4 patch.
The model workflow then continued to its deadline without a completed
turn or complete provider usage. The artifact readback and the original
workflow timeout are both retained.

The matched native `test09` generic-lab arm independently proved another
cost-4 patch. Its workflow finished in 477.69 seconds with 671,598
input-plus-output tokens including cached input. Through this case the
frozen campaign had nine sealed pairs. Both arms proved every selected
patch. All nine generic workflows finished inside the deadline, as did
eight NetX workflows. The NetX cumulative token total for these nine
trials is unavailable because the timed-out turn omitted usage.

The offline command reads one or more trusted archived trial directories and
emits JSON. It uses a matching version-2 monotonic snapshot where available.
With older archives it can use a complete readback tied to the local tool log
and the evaluated final artifact digest.

```sh
python -m benchmarks.agent_artifact_timing /path/to/archived/trial
```


### Fixed full-corpus evaluation and completed ECO audit

The full follow-on plan uses the same baseline isolation and accounting rules:
14 ECO cases plus 30 reverse cases, one predeclared Agent-only trial per case.
It is a separate frozen run from the four-case pilot. A live snapshot is not a
completed corpus result; preserve its planned denominator and every original
unknown, timeout, missing artifact and quality-threshold failure.

The completed ECO audit compares the fixed Agent-only round with all three
original NetX rounds from `ce277c1`, without selecting best-of results:

| Arm | Actual proved patches / planned | Patch cost sum | Input + output tokens | Whole trial seconds |
|---|---:|---:|---:|---:|
| Agent-only r1 | 14 / 14 | 161 | 4,841,775 | 4,784.525 |
| NetX r1 | 11 / 14 | 145 (11 available) | 15,963,332 (10 available) | 9,201.893 (14 trials) |
| NetX r2 | 14 / 14 | 158 | 18,242,952 | 6,019.748 |
| NetX r3 | 14 / 14 | 157 | 18,962,197 | 5,541.380 |

These are source-versioned workflow results, not a claim about every later
NetX revision. NetX r1 has three original infrastructure failures without
artifacts and one proved/timed-out run with missing usage. Totals with different
availability denominators are not comparable. Even the two complete NetX
rounds use substantially more tokens than Agent-only for a small patch-cost
improvement. Do not claim an overall NetX efficiency advantage from this table.

Agent-only's original external grading adds 2.054390 seconds, separately from
its whole-trial time. The later 56-row audit made 14 fresh raw-source patch
checks for r3 and reused older checks only through exact artifact/input/tool
identities. New audit-loop wall time was 3.986747 seconds; reused historical
verification time is not recorded as new runtime. Evidence artifacts are
`netx-agent-only-eco-three-rounds-{comparison.json,evidence.zip,manifest.json}`.
There is one Agent-only round versus three NetX rounds; this does not measure
Agent-only run-to-run variance or establish statistical significance.


### NetX comparison-arm identity exposure

An audit after the original runs confirmed that older NetX MCP responses could
contain case-labeled workspace paths. Agent-only uses a separately randomized
case directory; the same exact trial-label scan found no hits in its inspected
responses, which by itself is not a complete anonymity proof. Therefore the old
paired results have an additional identity/prior-knowledge confound, and must
not be described as strictly blinded model comparisons. Original proof, token,
wall and failure records remain unchanged. See [evaluation-isolation.md](evaluation-isolation.md).
