# Real-design recovery study — 2026-09-23

This development study tests one uniform recovery policy per revision across the
converted real-design suite. It is not a held-out or repeated-trial speedup claim.
Recovery sees anonymous implementation gates and interfaces, never `rtl.v`,
reference expressions, circuit names, provenance, or evaluation targets.

V2 improves formal coverage from 16/40 to 18/40 and complete candidate coverage
from 25/40 to 28/40. V4 keeps 18 proofs, but loses the unproved CVW candidate and
finishes with 27 complete candidates. It improves some template costs without
establishing an overall recovery speedup. V2 remains the coverage comparison
point; V4 is an experimental representation with a measured tradeoff.

## Completed results

| Run | Formally proved | Complete but unproved | No passing complete candidate | Invalid / pending |
|---|---:|---:|---:|---:|
| baseline-v1 | 16 | 9 | 15 | 0 / 0 |
| strategy-v2 | 18 | 10 | 12 | 0 / 0 |
| strategy-v4 | 18 | 9 | 13 | 0 / 0 |

There are no refuted selected candidates in these totals. Failures and refuted
intermediate hypotheses remain in the logs. Collapsing the identical NVDLA
sources gives 35 source groups, with 11, 13 and 13 formally proved groups.
All six duplicate cases have the same final status in each run.

| Changed case | Baseline | V2 | V4 |
|---|---|---|---|
| `miaow_scalar_arith` | Unproved | Proved | Proved |
| `ventus_fadd_s2` | No candidate | Proved | Proved |
| `veer_eh1_mul_ctl` | No candidate | Unproved | Unproved |
| `cvw_mul_sec` | No candidate | Unproved | No candidate |

All other final statuses are unchanged. On V4, combinational cases account for
12 proofs, five unproved candidates and four failures. Register-cut cases account
for six proofs, four unproved candidates and nine failures. The six proved SEC
cases are the identical NVDLA pipe inputs, so this is one distinct sequential
source represented as an arbitrary-state combinational cut.

| Metric | Baseline | V2 | V4 |
|---|---:|---:|---:|
| Common proved named cases | 16 | 16 | 16 |
| Median candidate submission time, those cases (s) | 36.20 | 43.87 | 29.27 |
| Median candidate time after source deduplication, 11 groups (s) | 36.19 | 45.63 | 44.44 |
| Median online episode time, all 40 (s) | 113.33 | 112.49 | 113.47 |
| Cumulative input tokens, including cache | 7,383,268 | 3,942,685 | 5,095,224 |
| Rejected tool calls | 22 | 117 | 46 |

Deduplicated time first takes the median within each source hash, then across
source hashes; it never picks the fastest duplicate. Candidate time is elapsed
wall time to submission, not time to proof. Model startup/latency varies, and
pilots overlapped other work. The apparent named-case V4 speedup does not survive
source deduplication. These are single development trials, not causal or
statistically established speedups. Token totals are descriptive, not billing.

| Example unchanged-export cost | Baseline | V2 | V4 | V4 proof status |
|---|---:|---:|---:|---|
| `nvdla_cdp_mul_int_pipe_sec` | 67 | 40 | 40 | Proved register cut |
| `gemmini_macunit_int8_comb` | 14 | 14 | 5 | Unproved |
| `nvdla_cdp_mul_int_full_pipe_sec` | 310 | 292 | 121 | Unproved |
| `ventus_naivemultiplier` | 262 | 479 | 138 | Unproved |
| `picorv32_pcpi_fast_mul_sec` | 909 | 1433 | 719 | Unproved |

The full [per-case CSV](measurements/real-design/20260923.csv) includes all 120
episodes; the [measurement snapshot](measurements/real-design/20260923.json)
contains protocol, source hashes, input diagnostics and aggregate definitions.
These examples do not replace the full comparison or promote unproved RTL.
The V3-only pilot passed four cases but did not establish a latency improvement;
its matrix and invocation are retained separately and never counted as a full run.

## Inputs and proof scope

The inventory contains 42 named cases: 22 LEC and 20 SEC. Forty normalize under
the current two-state contract: 21 combinational and 19 register-cut cases.
They contain 35 distinct source-netlist hashes. Six NVDLA pipe variants have
identical source netlists and normalized graphs; their names do not establish
different implementation difficulty.

Two inputs remain unsupported and are not silently repaired:

| Input | Rejection |
|---|---|
| `rocket_rocc_accum_sec` | An X-valued connection violates the two-state input contract. |
| `ventus_fmul_s1` | Yosys reports nine undriven `u_exp_arith.shift_amt` bits. |

Formal results concern the normalized implementation. SEC means combinational
outputs and next-state functions for arbitrary current state at register cuts;
it does not mean full sequential trace equivalence or reachable-state recovery.
Input preparation checks graph/port preservation and deterministic simulation,
and is not itself a source-level equivalence proof.

## Frozen protocol

- Model: `gpt-6-astra`, reasoning `high`; fresh anonymous MCP-only episodes.
- IR: relation; adaptive policy; structured CEX feedback; four workers.
- Online recovery: 120 seconds including model startup, model latency, tools and
  online checking. Independent final proof: a separate 30 seconds.
- One episode per named case and revision. Four pilot episodes are resumed into
  each full matrix, not replaced by a better trial. V3 has only four pilot cases.
- Simplification is disabled to isolate recovery changes. Reported RTL cost is
  the existing ICCAD operator metric on the unchanged exports, not a claim about
  optimum cost, silicon area, or the official real-design benchmark score.
- Full candidates, sample agreement, formal proof and counterexamples remain
  distinct. No timeout is accepted as a proof; partial-output proofs do not count.

| Run | Revision | Change |
|---|---|---|
| baseline-v1 | `a302fde` | Existing relation/adaptive recovery on the converted inputs. |
| strategy-v2 | `76a46fa` | Compact structural candidates, output plans, bundles and inferred state words. |
| strategy-v3 | `d7120b6` | Small combinational interfaces try interpolation first; pilot only. |
| strategy-v4 | `65c2418` | V3 plus declared anonymous state vectors and direct word-view observation/submission/CEX. |

V1/V2/V3 use `prepared-v1`; V4 uses `prepared-v2`. All 40 implementation hashes,
original input/output ports and register cuts match. The added information is
the ordered node IDs of anonymous vectors already declared in the input netlist.
The gate normalizer and verification backend are unchanged.

## IR changes

`inspect(kind="plan")` exposes structural support/depth and tentative control
suggestions. `derive(method="structural", target="*")` recovers only bounded
wiring/Boolean/mux expressions, and returns a bundle that can be reused and
overridden without copying every output. It does not mark those candidates as
proved. The structural lowering has a 32-operator bound per expression.

State vectors define reversible coordinates. `statewordN` packs original state
bits; `nextwordN` packs the corresponding next-state outputs in exactly the same
order. V4 retains declared vectors before inferring vectors from connectivity.
These names carry no architectural identity or implicit signedness. Observations
and CEX can use this compact interface. Proposals expand to the original bit
interface before hashing, export and checking.

Across the named cases, grouped state bits rise from 495 to 1656 of 1779. For
example, OR1200's input view shrinks from 279 ports to 22, and its output view
from 271 to 14; CV32E40P's input view shrinks from 122 to 23. This measures
representation size, not semantic recovery success.

The follow-up fix `0a8a7b3` makes coordinate selection independent of wall-clock
load by bounding structural work. Its input/output coordinate hashes match V4
on all 40 cases. It has targeted tests; the measured V4 episodes retain their
original frozen revision. The final working tree passed 503 tests with three
skips; the coordinate fix also passed 23 relevant tests.

## Interpretation and next decisions

The compact plan and bundle mechanism improves coverage in the first full
iteration. This alone does not establish a general speedup or compact templates:
V2's newly proved `ventus_fadd_s2` export costs 807, while its normalized graph has
674 gates. Shared success criteria must continue to include latency and template
quality, not proof count alone.

Complex control/data interactions remain a recovery problem. Grouped probing
on CV32E40P, CVA6 and Ibex reports models inconsistent with observations; some
TinyRISCV groups reach the current input limit. More proof time cannot repair a
missing complete candidate. Next IR work should expose guarded word relations
and shared intermediate functions, carry their control/width evidence, and allow
CEX to revise one relation while preserving the others. Changes should again be
tested uniformly across the entire suite, without circuit-name branches.

The current word view also has an API limitation: virtual targets are supported
by grouped derivation and inline proposals, but ordinary `derive` methods still
expect original output names. The logs retain invalid target/control requests;
the next API iteration should make the coordinate choice consistent across tools.
V4 requested word-view observations in 20 episodes and submitted inline virtual
coordinates in six; grouped derivation was used in all 19 register-cut episodes.
These are observed tool-use counts, not an ablation proving that each feature
caused a particular recovery result. In OR1200, the agent still fell back to
many individual cones and submitted no complete RTL despite the smaller view.

The literature follow-up covers DANA, WordRev, control-assisted word discovery,
and HAL. Reading depth is explicit in [the ledger](literature.jsonl): DANA's
publisher abstract, two metadata-only paper records, and HAL documentation plus
one immutable control-grouping source file. That pass groups by control-signal
sets and checks whether groups may merge; it supplies a research direction, not
proof of arithmetic meaning or bit order. The plugin README warns it is outdated.
No DANA installation, reproduction, performance comparison or novelty claim is made.

## Reproduction and artifacts

All large artifacts live under `results/ir/real-design-20260923/`: `inventory.json`,
`protocol.json`, frozen command arrays, `prepared-v1/`, `prepared-v2/`, per-run
matrices, model/MCP logs, candidates, CEX, independent evaluations and worktrees.
The comparison command is the existing experiment entry point:

```bash
python -m exp compare \
  --manifest results/ir/real-design-20260923/prepared-v2/evaluator/manifest.json \
  --runs results/ir/real-design-20260923/baseline-v1 \
         results/ir/real-design-20260923/strategy-v2 \
         results/ir/real-design-20260923/strategy-v4 \
  --output results/ir/real-design-20260923/comparison
```

`comparison/comparison.csv` records every named case and run, including failures,
source identity, time to first open/candidate, online and final-proof time, tool
time, token usage, tool errors, CEX activity, cost, candidate hashes and exported
RTL paths. Activity columns count attempted calls, including rejected requests.
`comparison/rtl/<run>/<case>.v` contains the selected proved candidate, or the
first independently sampled candidate without a recorded counterexample.
Unproved RTL remains explicitly labelled by the index; exports never mix the
best outcomes from different runs. No experimental evidence was deleted.
