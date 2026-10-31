> Evaluation isolation correction: older NetX trials placed client/worker paths
> under case-labeled output directories. Retained MCP responses demonstrably
> exposed those trial labels. Their functional proofs and measured usage remain
> evidence, but descriptions below of those runs as anonymous are superseded by
> [the isolation audit](evaluation-isolation.md). Do not present them as strictly
> blinded comparisons or discard their original failures.

# GPT/MCP validation and artifact quality — 2026-10-28

This extends the historical baseline in `validation.md`. It is an engineering
checkpoint, not a SOTA claim. The user authorized reasoning-capable GPT models,
MCP client selection, contest time limits and unrestricted model spending.

## Evaluation configuration

The exercised model is `gpt-6-astra`, requested reasoning `high`, through an
isolated official Codex CLI 0.165.0 and the existing authenticated account. The
older installed 0.144.3 client was rejected by the model service. The user's
installation/configuration was not replaced. The client is a configurable
external dependency, not a vendored binary or a reproducible model snapshot.

`benchmarks.gpt_agent` runs the model with no shell, apps, plugins, web search,
project instructions or background agents. It supplies three target-bound MCP
tools: schema discovery, operation invocation and evidence reading. Both
policies exclude end-to-end `recover`, `solve` and `rectify_all`. `atomic` also
excludes overlay construction/lowering; `mixed` includes it. Availability does
not imply an agent actually used overlays: tool trajectories must establish that.

The runner ignores the model's final success claim. Reverse success requires a
proved `finalize` record; ECO requires a whole-patch proved `combine` record.
Actual artifacts, source/tool identities, MCP calls, usage, errors and timeouts
are retained. Unknowns are never accepted. Per-output checks are not complete
artifact proofs. The runner audits extraneous tool calls and invalidates them.

Defaults are 28,800 seconds for ICCAD2022-A and 3,600 for ICCAD2021-A, including
opening, model time and tool time. `--budget` explicitly marks a diagnostic run.
The original contest additionally required Linux and no parallel computation;
2022 Q&A disallows GPU inference. Cloud GPT on the current macOS host is a
research extension with contest time budgets, not original-resource compliance.
Arisca defaults to one heuristic worker; portfolio mode is explicit and recorded.

## Public corpus audit

All **30/30 reverse** and **14/14 ECO** cases were matched byte-for-byte to
archives linked on the official contest pages. Per-file SHA256, archive SHA256,
URLs and archive member names are in `benchmarks/iccad22/public_provenance.json`
and `benchmarks/iccad21/public_provenance.json`. No archive scripts were executed.
The hosted runner refuses unaudited/mismatched fixtures and reverse sidecars.

An initial retry was automatically blocked over uncertain input confidentiality.
The official archive hash match resolved this before the successful calls. The
first model pilot also encountered MCP approval configuration and produced no
algorithm result. It is retained separately, never counted as a solved case.

## Actual model runs

| Run | Budget | Elapsed | Strict semantic result | Reported input / cached / output tokens |
|---|---:|---:|---|---:|
| test01 reverse integration pilot | 300 s | 55.74 s | final emitted artifact proved | 161458 / 135424 / 754 |
| test14 reverse, mixed tools available | 28800 s | 90.08 s | final emitted artifact proved | 417046 / 321408 / 1752 |
| test01 ECO, atomic tools | 3600 s | 69.08 s | whole-patch equivalence proved | 134572 / 111488 / 931 |

These are selected integration/diagnostic cases, not a full or repeated blind
benchmark. No reference expressions were provided. All successful runs used only
the bound NetX MCP tools. Token values are client-reported; no dollar cost is
inferred from account authentication or these token counts.

The test14 artifact in that model run cost **1019** under the independent
published-rule audit and did NOT satisfy the 70% reduction threshold. Its semantic
proof must not be mistaken for a contest-accepted result. A fresh, explicitly
post-hoc revalidation of the same committed expression with the corrected
emitter proved cost **2**, original cost **107**, reduction **98.13%**. This is not
an additional agent run. ECO test01's model-run patch cost **17**; the subsequent
patch exporter improvement is likewise separate from that original run. A new
fixed-policy diagnostic proved the optimized actual patch at cost **5**, down
from 17. The reverse test01 export similarly dropped from cost 12 to **2**.

The updated full regression suite passes **98 tests**, with one skipped test
requiring the unavailable complete ICCAD2017 fixtures.

## Implemented corrections

- Finalize rechecks every original output and every actually emitted output
  against the same expression, establishing equivalence by transitivity. It
  preserves each output's signed input interpretation through explicit casts.
  Focused/step views and unsupported internal bindings cannot become whole-design
  combinational certificates through this path.
- Bit-vector truncation, signed extension, comparison widening and output
  narrowing use typed wire declarations. This avoids charging wide masks and
  replicated zero concatenations while preserving AST semantics. Exhaustive
  tests cover signed/unsigned casts, comparisons, selections and concatenation.
- SCA AIG export encodes literal constants as the Boolean identity `x & ~x`
  when inputs exist. This avoids a residual constant-node symbol in the pinned
  Arisca version without changing the Boolean function; exhaustive AIG simulation
  validates the rewrite. A six-run 120-second diagnostic with Arisca then proved
  NetX test05/test06/test11 and local WolFEx test06/test11; WolFEx test05 remained
  unknown. These selected results are not a replacement full-corpus table.
- Original-versus-expression plus emitted-versus-expression certificates avoid
  re-solving unnecessarily hard original-versus-exported arithmetic miters.
  Candidate generation still cannot promote an unproved output.
- NetX's small-support search now considers mixed signed input subsets. Selected
  diagnostics proved test11 and test14 that were unknown in the old matrix; they
  are not retroactively substituted into that matrix.
- Arisca protocol logging is explicitly enabled, and failed process exits cannot
  be accepted from a success string. A residual polynomial remains a failed SCA
  attempt, not a demonstrated circuit counterexample.
- ECO optimizes the actual scalar patch artifact, preserves its complete port
  interface and requires independent patch CEC before selecting a cheaper rewrite.
  The original whole-patch proof plus substitution proof certifies the selected
  patch. Failed optimization keeps the original proved artifact.
- ECO cost now audits wire variables + sum(gate input count minus two) + distinct
  constants. AIG node count remains only a diagnostic proxy. Both task scorers are
  independent implementations of published rules, not official checker binaries.

## Reproduction

```sh
# Uses published deadlines, one local case at a time; Linux/resource compliance
# still needs independent verification on the final comparison host.
python -m benchmarks.framework --suite both --profile contest-time --jobs 1 \
  --out results/fixed-contest-time

python -m benchmarks.gpt_agent --client /path/to/codex --model gpt-6-astra \
  --reasoning high --suite reverse --case test14 --policy mixed \
  --out results/gpt-test14

python -m benchmarks.gpt_agent --client /path/to/codex --model gpt-6-astra \
  --reasoning high --suite eco2021 --case test01 --policy atomic \
  --out results/gpt-eco-test01
```

Freeze implementation and toolchain while a session runs; changing either
invalidates further calls. Output directories are exclusively created. Future
comparisons require full-corpus runs, repeated model trials, actual mixed-overlay
usage/ablation, contemporary reproduced baselines and quality scores for accepted
exports. The 2026 contest now lists a related LLM-assisted netlist problem; it is
a possible additional suite, not substituted for the user's agreed 2022/2021 tasks.

Sources: [2022 official problems and downloads](https://www.iccad-contest.org/2022/Problems.html),
[2021 official problems and downloads](https://www.iccad-contest.org/2021/Problems.html),
[2026 official problems](https://www.iccad-contest.org/Problems).


## Subsequent ECO artifact boundary repair

The `0ee7cb0` checkpoint exposed an additional boundary problem on cases beyond
ECO test01: internal canonical `w<netid>` support names could be serialized as
patch ports even when those names did not exist in original G1. Frontier-copy
exports also retained canonical output names and unused bus ports. Internal
whole-design CEC alone was therefore not sufficient to accept those files as
contest artifacts. The frozen checkpoint matrix is retained without changing
its implementation mid-run; its ECO results require this qualification.

Current code maps emitter-owned canonical references back to exact original G1
signals and emits scalar escaped ports. It then applies the actual emitted patch
to original G1 using the official all-fanout rules and independently proves the
result against R2. `_in` reads the original driver side; that driver's fanins
still receive other all-fanout changes. Primary-input rectification is supported
by the artifact checker, as required by the problem's Table 5. Unknown names,
duplicate drivers, cycles and floating composition are rejected. A failed final
application check cannot save a solution, even if the internal solver claimed
CEC success. Scalar wire/constant assignments are allowed by official Q&A Q4
and are now accepted by the cost audit.

A post-hoc diagnostic repaired the external names of the 11 historically proved
ECO artifacts and proved all 11 against original G1/R2. This does not rewrite the
historical benchmark: it is a separate validation of repaired exports.

The actual GPT+MCP **ECO test08** run used the repaired implementation, a 3600-second
budget, and finished in **81.97 seconds**. It repaired seven differing output bits;
the final actual-patch application proof passed and the independently audited
cost was **6**. Client-reported usage was 215853 input, 183296 cached input and
1534 output tokens. It used only bound MCP tools. It inspected internal target
candidates but chose output-bit rectifications; this run does not demonstrate
an advantage from internal-target selection. Its implementation hash matches
the ECO artifact-repair checkpoint (`5e60892`), before subsequent mixed-public-export changes:
`49ebaf9a7ed26c3b3b9db9ccb33c14cc38d73cec084034bdd72f2d5fafea1959`.

`targets` and `rectify_target` expose bounded trials at internal G1 gate outputs.
The internal solver now cuts the actual canonical driver while preserving all
output aliases, fixing the former mismatch between original and canonical target
names. A regression demonstrates one internal repair fixing two outputs. Full
regression passed 105 tests with one unavailable-fixture skip; the subsequently
added rejection test passed in an eight-test artifact-boundary run, for 106 tested
cases in the current suite. The frozen long-budget matrix also exposed an
unresolved-output dependency in the local WolFEx reproduction; this is now
reported as unknown instead of raising a missing-variable exception.


## Mixed public artifact acceptance

Partial word recovery can now be finalized as a mixed bit/word module with the
original public ports. Unrecovered logic stays in the residual gate graph. The
actual exported public interface is independently checked against every original
output bit; an output-slice mutation regression must fail. Pure expression export
remains selectable with `mode="expressions"`. No-replacement gate copies are not
accepted as recovery by the mixed finalizer.

The GPT runner records `quality_accepted` separately from semantic proof: reverse
requires the published 70% cost reduction, while ECO requires a valid cost audit
and a proved application of the actual patch to original G1. Optional arithmetic
prover configuration is explicitly propagated to the target-bound MCP server.
Full regression after these changes: **108 passed, 1 optional-fixture skip**.


## Explicit input-view proof bridge and budget control

A subsequent test04 GPT run proved its output expressions but exposed a finalizer
bottleneck: explicit native-width unsigned input casts made a polynomial appear
unsupported by the arithmetic prover, forcing a hard SAT miter. The SCA bridge
now translates native/narrow input casts and in-range input slices into exact
AIG input-bit polynomials, including signed casts. General truncation of an
arithmetic expression is still rejected unless it preserves all observed bits.
Exhaustive small-word tests compare this translation against expression semantics
across all signed-view combinations.

A separate **post-hoc** revalidation of the test04 expressions proved the actual
export, with source cost **7** against **8196**, in **133.63 seconds**. This is not
a new blind GPT success. The frozen GPT trajectory remains separate.

A fixed NetX control with the same **120-second per-proof** setting also proved
test04 at cost **7**, in **132.38 seconds**, whereas the earlier matrix used 10
seconds per proof. This case therefore does not establish an Agent advantage.
The corresponding local WolFEx control also proved cost 7 in 134.82 seconds.
These diagnostic times share a host with other running work and must not be
treated as controlled runtime comparisons. `benchmarks.framework` now exposes
`--proof-timeout` and records it separately from the whole-case deadline.

`python -m benchmarks.gpt_matrix` runs complete corpus comparisons serially,
alternates atomic/mixed policy order, retains every planned case in denominators,
and records incomplete summaries. `--resume` rejects changed source, toolchain
or configuration and never overwrites an unfinished trajectory. Repeated trials
are selected with `--repeats`; no combined SOTA result is asserted by this runner.

Client/authentication failures are reported as infrastructure errors rather than
algorithm unknowns. Three consecutive infrastructure failures stop the matrix,
retain the completed records and leave the remaining cases explicitly pending.


## Partial mixed-artifact diagnostic

A test04 post-hoc mixed validation replaced two output words and left **143
residual gates** from **7416 original gates**. The attempted second-word
replacement incorrectly used original inputs across an existing cut and was
rejected; it did not enter the overlay. The finalizer proved all three outputs:
two through independent original/emitted arithmetic certificates, and the
remaining output through a direct gate miter. Actual exported source cost was
**286 / 8196**, a **96.51%** reduction, with total diagnostic time **127.81 s**.
The evidence retains the rejected attempt. This is a deliberately labeled
post-hoc diagnostic, not a new blind GPT result or a runtime comparison.

The old `62bb6a6` GPT test04 diagnostic was manually stopped after 1365.72 s
when the finalization bottleneck was independently repaired and the fresh
`cb683db` full matrix was running. Its parent exported all 95 evidence revisions;
`intervention.json` records the operator stop. It is neither a completed
contest-time run nor an algorithm failure, and is excluded from the new matrix.


## SAT cube generation for ECO

Exact single-target realization now generalizes SAT onset witnesses into cubes.
Each cube is proved disjoint from the required-zero set, and final onset UNSAT
proves complete required-one coverage. Unknowns and incomplete covers return
no exact patch. Whole-design CEC and actual-patch application remain mandatory.
A 32-input OR regression covers 2^31 positive assignments with 32 one-literal
cubes; exhaustive small truth tables and care-set tests check correctness.

In a separate 180-second diagnostic, test13 completed in 2.128 s with actual
patch cost 94, and test14 in 148.087 s with cost 180. Both actual patches passed
G1/R2 CEC. Test03 exhausted 180 s and remains unknown at that budget. These are
not complete contest-time scores or controlled host-runtime comparisons. The
exact diagnostic implementation is `964e34e1a16a6a920795e5f47ad2db3a84f7c9b4e743707e28d0da8c02071afa`;
a source snapshot was reconstructed and hash-verified before subsequent edits.

Support optimality reporting was separately repaired: a time-limited MILP
incumbent may still provide a feasible support, but cannot establish optimality.
The new flag requires solver success and a closed MIP gap; the requested gap is
zero, and each cover call is bounded by remaining search time. This certifies
support weight within the eligible candidate pool, not globally minimum patch
cost. Old trajectories keep their original flags and must be interpreted with
this caveat. Full regression after both changes: **123 passed, one skip**.

## Optional fixed preflight followed by Agent

`benchmarks.gpt_agent` and `benchmarks.gpt_matrix` accept
`--preflight-seconds 30 --preflight-proof-timeout 5` for `--suite reverse`.
The default is disabled. This explicitly selects a hybrid policy: the fixed
local WolFEx reproduction first runs `recover`, then the configured atomic or
mixed Agent tool policy handles unresolved work. It is not a pure IR ablation.

Opening and fixed recovery consume the configured prefix of the original case
clock. The per-backend request is capped by one quarter of the remaining prefix;
the operation has that remaining prefix as its outer limit. Cost gating and
cleanup also consume the original case budget. The Agent receives the same
session and absolute MCP deadline, the preflight evidence ID, and only the
remaining time. No second full contest budget is allocated. Failed attempts and
unknowns remain in the ledger; a timeout does not apply partial worker state.

Early success requires a proved recovery record, complete original and emitted
output certificates, an artifact hash matching the actual Verilog, and an
independently recomputed 70% RTL cost reduction. The cached quality flag cannot
admit a result. A proved but insufficiently compact result falls back to Agent.
The fixed result is reported as `solution_source: preflight`, with no model
process, empty model trajectory and explicit zero input/output tokens. Agent
results have `solution_source: agent`. Missing usage from an attempted model run
stays missing and `usage_complete` is false; it is never interpreted as zero.

Manifests bind the preflight configuration and helper source hash. Matrix resume
rejects changes to these settings or source. Reports separate preflight,
`model_seconds`, remaining Agent budget, and `postprocess_seconds`; the existing
`seconds` field includes opening, preflight acceptance work and model/tool time,
while subsequent evidence export/artifact audit is reported separately. Cleanup
may exceed a nominal deadline slightly; retain measured times. An entirely late
preflight acceptance is rejected. Timing remains on a shared host, not certified
contest hardware.

The earlier 30-second fixed-flow diagnostic is not an end-to-end hybrid result.
New hybrid trials must run from fresh sessions and preserve their own trajectories;
never splice successful preflight rows into historical Agent runs to claim a
measured token or runtime improvement. A passed early quality gate can also stop
before the smallest possible artifact is found, so compare cost as well as time.
