# Evaluation contract

The target is strong performance on ICCAD netlist reverse engineering and functional ECO. SOTA is an experimental claim, not an implementation property. Individual run reports keep `sota_claim: false`, because one run cannot establish it. The established claim and its scope are stated in the next section and checked by `benchmarks.sota_summary`.

## State of the art against every published per-case result

This section states the claim and its scope. "State of the art" here means
that, on the original contest inputs, NetX's independently proved results are
at or below the cost of every published per-case result we could obtain, on
every case each source publishes. NetX is lower on many cases.

Each pair is scored in the contests' relative form: each arm earns
min(cost)/own cost per shared case, so 1 means best of the pair.

| Contest | Published reference | Cases | NetX cost | Reference cost | NetX lower | NetX higher | NetX score | Reference score |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| ICCAD 2022 A | RTLREX outputs (2026), re-audited | 30 | 492 | 498 | 3 | 0 | 30.00 | 29.69 |
| ICCAD 2022 A | Reported contest best (WolFEx Table II) | 16 | 248 | 437 | 8 | 0 | 16.00 | 12.41 |
| ICCAD 2022 A | WolFEx default (ICCAD 2023) | 26 | 285 | 365 | 7 | 0 | 26.00 | 24.26 |
| ICCAD 2022 A | Hybrid-DATE (DATE 2024, via RTLREX Table V) | 23 | 238 | 368 | 8 | 0 | 23.00 | 19.83 |
| ICCAD 2022 A | Organizer's original expression (WolFEx Table II) | 20 | 455 | 525 | 6 | 0 | 20.00 | 18.55 |
| ICCAD 2021 A | Contest per-case best (2nd-place team's thesis, Table 5.1) | 14 | 152 | 595 | 11 | 0 | 14.00 | 6.55 |
| ICCAD 2021 A | 2nd-place team's later results (2024 thesis) | 14 | 152 | 641 | 12 | 0 | 14.00 | 5.94 |
| ICCAD 2021 A | Organizer Beta rank-one entries (2021-09-01) | 5 | 18 | 213 | 4 | 0 | 5.00 | 1.81 |
| ICCAD 2021 A | FunctionalECO outputs, re-proved | 14 | 152 | 431 | 10 | 0 | 14.00 | 8.38 |

NetX costs are those of the proved published artifacts. The installed
reverse command's later release totals 491. In the pinned single-CPU
matched cohort below, the Agent with NetX also reaches 491 with no case
above any reference. The thesis numbers its cases 1 to 14 but its case
identities are not independently confirmed. `benchmarks.eco_alignment`
minimizes NetX's margin over every possible case pairing, and NetX still
scores 10.06 vs 8.15 against the per-case contest best. It scores 9.56 vs
8.23 when each case takes the better of the contest best and the thesis
results. Rebuild the table with
`python -m benchmarks.sota_summary --out REPORT.json`.
[Report](published-comparison-summary.json)

How these references relate to the contest winners
([official placements](literature/iccad-contest-placements.json)):

- **ICCAD 2021 A.** The organizer lists placements (first place team
  cada0019, which includes ABC's author) but no per-case table. The
  second-place team's thesis reports, per case, the best patch cost across
  all teams. That entry is at or below the first-place team's patch on every
  case. NetX is at or below it on all 14 cases and lower on 11, so it is at
  or below the winner case by case. The margin also holds under the
  worst-case alignment above.
- **ICCAD 2022 A.** The organizer lists placements (first place team
  cada0016) but no per-case table. RTLREX's corresponding author, Wuqian
  Tang, is a member of that first-place team. The paper reports 30/30
  recoveries and states that it surpasses the prior state of the art,
  WolFEx. NetX is at or below RTLREX on all 30 cases and lower on three. It
  is also at or below the contest-best costs WolFEx reports for 16 cases.

For the 14 ICCAD 2022 cases without a published contest-best cost:
- On the ten small cases (`test01`–`test09` and `test11`, cost 2 to 6),
  NetX equals the minimum over RTLREX, WolFEx and Hybrid-DATE.
- On `test24`, `test26`, `test27` and `test28`, NetX is at or below the
  organizer's own reference expression (86 vs 93, 46, 48 and 27).

`benchmarks.sota_summary` checks all of this. Its `claim.holds` field is
true only if no reference is cheaper on any case.

Limits of the claim:
- Neither organizer publishes a final per-case table. For ICCAD 2022, the
  first-place submission's own per-case costs are known only through the
  16 contest-best entries in WolFEx and through its team member's later
  RTLREX results.
- Contest-winning binaries were not rerun, so runtime is compared only
  where an executable exists: FunctionalECO, the installed NetX commands
  and the matched Agent cohorts.
- Scores here are pairwise, not the official multi-team normalization.
  Being at or below the best entry on every published case keeps NetX at the
  per-case maximum under that normalization too.
- Later unpublished work could do better.

The optional [`propose_npn` operation](npn-eco.md) proposes physical rewires from
bounded four-leaf NPN matches, with an explicit donor-root cap. It does not use
incumbent or reference-answer artifacts. Compare `donor_cap=0` and8 under the
same frozen source, inputs and budget to measure this search capability. A
candidate has no semantic admission until complete graph and raw-source proof.
Do not splice new deterministic proposals into historical Agent scores or call
this bounded beam the full2024 published algorithm.

## Author ABC runeco control at selected ECO2021 cuts

`benchmarks.author_runeco` calls the installed author ABC `runeco` engine,
whose help identifies Dao et al., *Efficient computation of ECO patch
functions*, DAC2018. It adapts one selected incumbent's physical cut locations
to the engine's undriven-target format. It preserves all-fanout changes,
primary-input rectification and old drivers whose fanins receive other new
target values. Actual incumbent functions are not supplied to ABC. Native
scalar names are restored explicitly; unexpected/nonphysical divisors and
missing targets are rejected. Both the incumbent and each resulting patch
must pass graph-level and independent raw-G1/R2 whole-artifact checks before
an improvement is reported.

```sh
python -m benchmarks.author_runeco --case benchmarks/iccad21/test01 \
  --incumbent /path/to/selected-patch.v --out results/runeco-cut-control \
  --abc-timeout 60 --proof-timeout 20
```

The directory must be new. Input snapshots, module/tool hashes, normalized
F/G/weight files, mappings, raw ABC outputs and proof diagnostics are retained.
Each proof stage and the ABC stage have separate caps; total time is measured
separately. Match whole-case budgets and hardware in a controlled experiment.
ABC's unit signal-support weights are a different objective from the measured
ICCAD2021 primitive patch cost, so a correct new patch can be more expensive.
Unknown or worse results do not replace the incumbent.

This is a given-cuts optimizer control, not blind rectification-point discovery,
the complete 2024 NPN-matching flow, or the DAC2025 signal-validation algorithm.
The [author's resubstitution overview](https://github.com/alanminko/resub)
explains the engine's support-selection role. Source inspection of current
ABC does not identify the installed binary's exact compilation commit; record
the binary SHA separately. Published cost tables still require corpus/scoring
alignment and must not be substituted for reproduced results.

A subsequent control tested all 14 original G1/R1/R2 triples. ABC used the
same physical target sets as the independently proved NetX patches, with a
120-second backend cap per case. The fixed NetX run selected patches with
total cost 154. ABC's raw output yielded 1,177. Applying the same
30-second scalar export optimizer to both sets yielded totals of 154 and
1,026, with ten lower NetX costs and four ties. All 28 final artifacts
passed both graph and independent raw-source all-output CEC. This controls
for the final patch optimizer and measures synthesis at supplied targets.
ABC selected support using unit signal weights and final costs were
measured with the ICCAD 2021 formula.

Repeating that supplied-cut control on the exact released `a7169a7` patches
gave costs of 152 for NetX and 1,026 for ABC after the same export optimizer.
NetX cost less on nine cases and tied on five. Both sets passed independent
raw-source verification on all 14 cases. The [current control audit](eco-runeco-fixed-cuts-a7169a7.json)
records the exact inputs, patch hashes and executable fingerprints.

## Suites

- ICCAD 2022 Problem A: 30 testcase circuits for learning arithmetic operations from gate-level circuits. Reverse agents receive only the implementation and declared input/output interface. Release/testcase duplicates are not counted twice.
- ICCAD 2021 Problem A: 14 local public/hidden ECO cases, with implementation G1, old specification R1 and new specification R2 as authorized problem inputs.
- ICCAD 2017 ECO: the two committed units are integration fixtures. The complete 20-unit evaluation against the organizer's top-three table is in [iccad2017.md](iccad2017.md). At `0ae28d8` every unit has a proved patch, and NetX scores 154 points against the winners' 137, 111 and 97 under the contest's rank scoring among those four entries. The matched Agent cohort at `6b287fe` (also in [iccad2017.md](iccad2017.md)) accepted 19/20 units with NetX and 20/20 without. NetX cut joint time by 13% and tokens by 19%, but the pure Agent had lower cost on two units and smaller patches.

## Required comparisons

Report fixed WolFEx reproduction, fixed NetX recovery, agent+atomic operations, and agent+mixed-word overlay under equal end-to-end budgets and tool versions. Label the local WolFEx reproduction as a reproduction, not author-provided code. Repeat paid model runs with recorded seeds, model identity, tool calls, input/output tokens, candidate/proof time and costs. No task-specific expression templates or reference-derived choices are allowed.

Every case remains in the denominator: proof, refutation, unknown, timeout, unsupported or infrastructure error. A timeout is never accepted as equivalent. Report per-output proofs separately from full-design proofs. Partial recovery coverage must include residual bit gates. No candidate cost is included in a strict proved-only quality aggregate.

ICCAD 2022 expression shared cost and ECO AIG-node count are diagnostic proxies. Official comparisons require the contest's actual scoring rules and equivalent exported RTL/patches. The existing `exp.rtl_cost` is an independent typed source-level audit and must be labeled as such. Do not conflate it with an official checker binary. Preserve raw exports and scoring diagnostics.

## Reproduction

```sh
python -m benchmarks.framework --suite both --flows netx,wolfex \
  --timeout 600 --jobs 2 --out results/my-frozen-matrix
```

The output directory must be new. The runner records implementation identity, platform, case budgets, per-case target/evidence identities, exported evidence and a complete summary. Cases use disposable source snapshots. Parsing/opening and analysis share the stated case budget. A fresh session is used for every case and policy. `--cases test01,test02` is a diagnostic subset, not a whole-corpus evaluation.

The initial development matrix uses a 60-second case budget and no model calls. It establishes an executable baseline, not SOTA. Do not compare its wall times directly with paper tables measured on other machines or budgets.

Official task sources: [2022 problems](https://www.iccad-contest.org/2022/Problems.html), [2021 problems](https://www.iccad-contest.org/2021/Problems.html). Literature baseline: [WolFEx, ICCAD 2023](https://doi.org/10.1109/ICCAD57390.2023.10323906). Published tables and older repository scorecards are historical context, not results for this branch.

The first completed framework matrix and validation boundaries are documented in
[validation.md](validation.md); [baseline.json](baseline.json) retains every row.
A selected interactive recovery example is reported separately from blind scores.
The next literature comparison must also consider the
[DATE 2024 hybrid approach](https://past.date-conference.com/proceedings-archive/2024/DATA/782_pdf_upload.pdf)
and ECO signal-validation work listed in the
[DAC 2025 official program](https://archive.dac.com/portals/0/62dac/program/62dacprogram.860185f3fd.pdf).
These are comparison candidates, not reproduced results of this branch.

## RTLREX comparison on ICCAD 2022 Problem A

RTLREX reports 30/30 high-level recoveries on PA-30. Its public snapshot
`1f167a5b57e0d6c111f31ea0dfa5d0ebe40729ce` includes the final source RTL and
historical proof receipts for all 30 cases. All 30 input hashes match NetX's
published-case inputs byte for byte. The NetX typed source-cost audit reproduces
all 30 of the paper's Table V costs on those exact RTL files.
[Preprint](https://arxiv.org/html/2611.10798v1) · [RTLREX artifacts](https://github.com/wuqian-tang/RTLREX/tree/1f167a5b57e0d6c111f31ea0dfa5d0ebe40729ce/experiments/pa30-arithmetic)

For the frozen Agent evaluation at NetX `b0616a39`, the comparison includes
NetX finals with an independent whole-artifact proof and at least 70% reduction
against primitive gate count. Across those 29 cases, syntax costs sum to 449
for NetX and 452 for RTLREX. NetX is lower on tests 13, 27 and 29, equal on 24
cases, and higher on tests 19 and 21. The pure-Agent arm qualifies on a
different set of 26 cases, with total cost 459 versus RTLREX's 337 on that set.
The original NetX Agent trial for test26 remains inconclusive. A later
tester-directed component proof established equivalence for a separate
test26 artifact and has separate provenance.

This comparison re-scores frozen artifacts and checks RTLREX receipt
identities. A matched generation experiment still needs consistent rules for
resource use and independent review of word-level representation. The
published receipts omit some artifacts from the original proof routes.

An offline rewrite of the archived NetX test21 artifact reduces its source
cost from 33 to 31. Equality-saturation folds arithmetic interpolation with
a Boolean selector into a conditional. ABC proves equivalence between the
rewritten RTL and the exact previously certified RTL, which links the new
artifact to the original netlist. The direct original-to-rewritten check is
inconclusive within its 120-second ABC budget. The rewrite is a separate proof
diagnostic after the frozen Agent evaluation.

A separate offline rewrite of the archived NetX test19 artifact reduces its
typed source cost from 50 to 49. When both `c*x` and `(2*c)*x` occur,
equality-saturation can express the larger product as two copies of the smaller
and extract a shared sum across outputs. The raw checker proves all 43 outputs
of the revised RTL against the exact original netlist. This replay uses the
archived candidate and leaves the frozen Agent cost table intact.

The offline per-case collection combines 27 frozen Agent finals with the
test19 and test21 rewrites and the separately rechecked test26 artifact.
All 30 NetX artifacts have a whole-output proof, pass the 70% gate-count
reduction threshold, and contain no Verilog primitive gate instances. Their
typed source costs sum to 492 across the same 30 inputs for which RTLREX's
published artifacts sum to 498. NetX has lower cost on three cases and ties on
27. The collection measures known-artifact quality across multiple snapshots
and verification routes. Frozen Agent coverage and runtime retain the original
candidate-selection rules.

We also checked equivalence of all 30 exact final RTL pairs. ABC verified 24
pairs, sparse typed word-polynomial equality verified five, and an SMT miter
verified test26. Each verified NetX endpoint already had a complete proof
against its original, so these pair checks link all 30 RTLREX outputs to the
corresponding original netlists independently of the published proof receipts.

A later standalone run used the public [arith-rtl-recovery open core](https://github.com/JerryFlyTiger/arith-rtl-recovery/tree/e2ba10875b4a373ce0690bb0a5180816b8891375)
on the same 30 input digests. It emitted all 30 outputs in a serial macOS
run with the 28,800-second case deadline. Nineteen met the 70% gate-count
reduction threshold under the shared typed cost audit, and the exact 19
files were verified by whole-output comparison to their independently
proved NetX endpoints. The standalone solver's syntax costs sum to 427 on
those cases. The corresponding NetX and RTLREX artifact costs each sum to
232. The public implementation exposes four extraction families. This
comparison measures those generated artifacts against the archived
references under a common proof and cost policy.
Direct and linked proofs establish whole-output equivalence for 29 of the
30 generated files.
The remaining file fell below the contest reduction threshold and its
equivalence check was inconclusive.

The fixed `netx-portfolio` flow reserves up to 95 seconds for the
source-certified weighted arithmetic provider. It runs the normal NetX word
flow first and uses the weighted provider when that attempt lacks a proof
or uses modular quadratic recovery. Both attempts use only the original
gate-level netlist. When both artifacts prove, the lower measured source
cost wins, with ties going to the first result. The benchmark retains both
evidence IDs.

The first complete fixed `netx` cold run used the exact 30 original PA-30
inputs and one Debian ARM64 vCPU. Its application proved 15 submissions
and recorded 15 unknowns in 902.90 workflow seconds. Independent
whole-file checks linked all 15 submitted artifacts to the original inputs.
The checks used closed-source CEC, exact typed polynomial equivalence and
exhaustive control cofactors with a proved word relation on both sides.
Across these 15 matching inputs, source costs sum to 310 for the fixed
NetX outputs and 152 for the published RTLREX outputs. The `test19`
fixed result passed equivalence at source cost 173, compared with 49 for
the published reference.

The first complete fixed weighted fallback run used the same 30 original
inputs on one Debian ARM64 vCPU at `1d2a6ab`. It produced 20 independently
proved artifacts in 1,476.08 workflow seconds. Weighted recovery added
`test04`, `test20`, `test23`, `test29` and `test30` to the earlier 15.
Independent rereads established equivalence through closed-source CEC,
exact original and candidate byte identity, or whole-source typed
polynomial equivalence to a proved endpoint. On these same 20 inputs,
NetX's aggregate source cost was 493 and RTLREX's published cost was 214.
The proof count and costs describe this frozen fixed policy.

The fast modular portfolio at `ee14701` completed the same native cohort
in 1,184.43 workflow seconds. Independent rereads validated all 20 proved
outputs, including the new cost-49 `test19` artifact. The source costs of
the exact submitted RTL sum to 369, with published RTLREX cost 214 on the
same 20 inputs. Windows for per-backend proof attempts were unchanged.

A macOS `test04` CLI replay of the weighted fallback finished in 55.96
seconds. The initial word flow was inconclusive. The weighted provider
emitted a cost-6 artifact from the original netlist, and a separate
candidate-to-RTLREX check linked the same bytes to the original.
An original-input `test19` diagnostic used modular mixed differences
to propose degree-two expressions for all 43 outputs. After shared
equality-saturation extraction, the emitted artifact cost 49 and passed
a direct all-output original-source CEC. The `test19` diagnostic has a
separate scope from the fixed cohort.

At `922a0ae`, the regular NetX recovery operation probes degree-two
multilinear coefficients directly modulo each output width. This retains
Boolean arithmetic operands and avoids a signed-centered lift before
taking mixed differences. Bounded full-width simulation selects candidates.
Equivalent gated products can share mux branches and a common scale
across outputs. Every selected expression must pass the existing checker
before the emitted RTL is verified. An unproved modular hypothesis falls
back to the existing word flow. This path has no egraph dependency.

On the original `test19`, the standard fixed CLI and stdio MCP `recover`
produced byte-identical RTL with egraph disabled. The CLI workflow took
219.48 seconds and the MCP workflow took 213.20 seconds on the shared
macOS host. Both reported source cost 49. A separate direct closed-source
CEC checked all 43 original output words against those exact bytes.

The closed-source CEC can also serve as the admission check for a modular
candidate inside `recover`. Both complete named interfaces must agree
with the original scope. An inconclusive direct attempt leaves the
existing per-output verification and word-flow fallback available. In a
separate macOS run, `test19` produced the same bytes and completed the
fixed portfolio in 3.62 seconds. The `test23` portfolio compared two proved
artifacts and selected the weighted cost-6 result over the modular cost-11
result. These elapsed times describe separate shared-host runs.

The weighted provider can lower products guarded by original one-bit
inputs to conditionals. Complementary products can share one conditional.
The original candidate remains available while the provider checks the
new file's typed source cost, closed interface and actual RTL polynomials.
The selected artifact must have strictly lower measured cost. In a macOS
portfolio replay at `492a83c`, `test20` and `test23` selected weighted
artifacts of cost 18 and 3, matching the published RTLREX costs. The previous
fixed weighted artifacts cost 24 and 6. Fresh checks from the original
netlists proved both exact final files.

The weighted provider also explores bounded exact Boolean cofactors of
larger recovered polynomials. It factors contributions with identical or
opposite coefficients across each split. Selection still requires a lower
typed source cost and equality of all re-lowered output polynomials to the
certified original ones. At `fb82244`, the original `test29` produced the
same cost-17 RTL through the fixed CLI and the stdio MCP arithmetic
operation, and a fresh original-source check proved those exact bytes.
The previous fixed weighted artifact cost 123 and the published RTLREX
artifact costs 17. The CLI took 21.52 seconds and the MCP operation took
8.85 seconds end to end in separate macOS runs.

Small raw input domains also support recovery of scalar thresholds of a
shared affine output word. At `b4f95e8`, the exact original `test25` produced
byte-identical cost-19 RTL through the fixed CLI and the stdio MCP `recover`
operation. Both used closed-source CEC to check all 21 outputs. A separate
exhaustive check elaborated both files and confirmed all 4,096 raw-input
assignments. The CLI took 0.69 seconds and the MCP workflow took 1.09 seconds
on macOS. The published RTLREX artifact also has source cost 19.

Wide comparison recovery considers signed and unsigned views of each
operand independently. A bounded SAT query per sign region supplies
rare equality examples, and boundary probes locate ordered predicates.
Moving constants across comparisons exposes shared offsets and can share
an already recovered datapath. At `e877124`, the original `test16` and
`test17` took 1.26 and 1.45 seconds through the fixed macOS CLI and emitted
costs 5 and 7. Both costs match RTLREX. The exact files independently
passed an all-output CNF miter against their original sources. The stdio
MCP smoke runs produced those same RTL bytes.

The shifted-polynomial path fits bounded right-shifted expressions from
original input probes. It admits a candidate only after strict source checks
prove both the original and actual RTL against the same witness. At `19df4da`,
`test09` produced byte-identical cost-3 RTL in the fixed CLI and stdio MCP
workflows, matching the published RTLREX cost. With a 150-second per-backend
cap, these macOS workflows took 131.90 and 119.50 seconds. The CLI replay with
a 60-second per-backend cap finished in 220.59 seconds with unknown status.
These runs used the same contest workflow deadline.

The comparator path also reconstructs finite Boolean control cofactors over
word operands. On `test13`, `58ed491` found the original signed comparisons,
shared the normalized affine thresholds and proved all five outputs. The
fixed CLI and stdio MCP emitted byte-identical cost-17 RTL in 8.13 and 8.41
seconds on macOS. A separate check of those bytes against the original source
proved every output. The typed cost matches the RTLREX artifact.

The fixed recovery path also infers physical word cuts for sums of squares
from original-net bit signatures and cone support. It accepts the generated
hierarchy only after the original source bridge, original word-cut replays,
actual component bodies and universal residual wiring have all proved.
At `9068b35`, `test28` generated a cost-27 artifact in 26.67 seconds through
the fixed CLI and the same bytes in 26.83 seconds through stdio MCP on macOS.
A separate replay proved nine original word cuts, nine actual component
bodies, 18 component input bindings and all six public outputs. The typed
cost matches the RTLREX artifact. Direct whole-file CEC timed out at 120
seconds on a separate flat candidate, before the hierarchical proof.

Weighted recovery groups additive terms that use the same literal factor,
including terms left after folding complementary Boolean products into
muxes. The fixed portfolio gives candidates with an audited cost of at
least 32 up to 95 seconds for weighted recovery and selects a replacement
only when the emitted RTL proves equivalent and has lower typed cost.
On `test21`, the CLI selected a cost-31 artifact over its cost-57 first
result in 9.63 seconds. A direct stdio MCP weighted invocation produced
the same bytes in 2.54 seconds, and a fresh original-source check proved
them in 1.87 seconds. The typed cost matches the published RTLREX cost.

The fixed recovery path also moves common additive terms outside muxes
and reuses sums across outputs. It checks the new RTL against the already
proved output expressions before selecting the lower-cost artifact.
On `test15`, this lowers the typed cost from 14 to 9, matching RTLREX.
The fixed CLI and stdio MCP took 15.29 and 15.88 seconds on macOS and
emitted identical RTL. A separate original-source check proved all three
outputs of those same bytes.

The mux optimizer also factors two-bit selections of products into one
product of selected operands. On `test07`, the typed cost falls from 9
to 6 and matches RTLREX. The CLI and stdio MCP emitted identical RTL in
58.65 and 62.00 seconds on macOS. A separate check of those exact bytes
against the original source established equivalence for all four controls.

The emitter now evaluates a slice operand at its full arithmetic width,
then uses a narrow unsigned wire assignment when the slice starts at bit
zero. A focused macOS run of the contest entry point generated cost-5 RTL
for `test07` in 61.619 seconds and kept the original ordered port contract.
The recovered RTL passed the original-source check using the same untrusted
four-control expression witness. The earlier 30-case record retains the
cost-6 artifact and timings.
[Focused result and proof](reverse-low-slice-test07.json)

The fixed portfolio now schedules eligible shifted-polynomial checks with
a separately recorded backend allowance of up to 300 seconds when the
default cap is lower and the remaining contest time permits. At `e50a84a`,
the one-vCPU Debian focused run proved cost-3 `test09` in 154.58 seconds
with the general backend cap still at 60 seconds. The macOS CLI and MCP
emitted byte-identical RTL in 114.61 and 131.55 seconds. A separate native
diagnostic measured 167.54 seconds for the original graph's shifted proof
and 4.83 seconds for the emitted graph in the same 300-second setting.

```sh
python -m benchmarks.framework --suite reverse --flows netx-portfolio \
  --profile contest-time --jobs 1 --proof-timeout 60 --out results/reverse-portfolio
```

The one-vCPU Debian `fb82244` run completed all 30 fixed trials in 1,216.69
seconds. Independent checks, including typed polynomial equality to certified
RTLREX references for two difficult cases, proved all 20 generated artifacts.
On those same 20 inputs, the source-cost sum was 248 for NetX and 214 for
RTLREX. Ten trials remained unknown.

The one-vCPU Debian `9068b35` run completed 30 fixed trials in 1,238.77
workflow seconds. Independent original-source and exact-byte-linked checks
proved all 25 generated artifacts. On those same inputs, typed source
costs sum to 323 for NetX and 289 for RTLREX. This run predates the
cost reductions on `test07`, `test15` and `test21` and the separate
shifted-proof allowance.

The subsequent one-vCPU Debian run at `e50a84a` completed the full cohort
in 1,172.77 workflow seconds. Independent checks proved all 26 emitted
artifacts, whose total typed cost equals RTLREX's 292 on the same inputs.
The four unknown trials were `test22`, `test24`, `test26` and `test27`.

The weighted path now traverses additions iteratively and collects dead
graph nodes as the store grows. The fixed portfolio reserves up to 360
seconds for the weighted attempt on sources at least 8 MiB, within the
same contest case deadline. Its macOS run on `test22` emitted cost-25 RTL
in 207.07 seconds, matching RTLREX. A stdio MCP weighted invocation and
an independent original-source check confirmed these exact bytes.
The initial 3 GiB Debian replay exhausted memory while re-elaborating
the already lowered original graph through Verilog. At `cc4bb63`, the
same single-vCPU, 3 GiB setup completed `test22` in 204.12 seconds and
emitted byte-identical cost-25 RTL. The bridge now aligns original port
names and bit order before importing the two equivalent AIGER graphs
directly for all-output CEC.

The full ordered-AIGER run at `cc4bb63` completed 30 trials in 1,190.53
workflow seconds. Independent checks proved 27 artifacts and their total
typed RTL cost equals RTLREX's 317 on those 27 inputs.

The weighted accumulator path infers input coefficients and signed views
from the original source, binds paired sums to physical cuts and shares
opposite coefficients across a subtraction. For `test24`, the macOS
fixed CLI proved cost-86 RTL in 108.91 seconds including the weighted
refinement attempt. Stdio MCP produced the same bytes in 18.31 seconds.
An independent replay of those bytes proved the original source bridge,
28 original and actual component relations, 88 component input
connections and both public outputs. The typed cost matches RTLREX.

`propose_shifted_hierarchy` derives shifted multiply-add components from
the original bit graph. It matches component word signatures, then
probes the remaining graph with the discovered words as independent inputs
to infer scaling, accumulation and the control paths. The application
returns a sampled RTL proposal, a physical decomposition and a schedule
bound to the artifact SHA. The fixed portfolio can call the same chunk
and whole-artifact operations available through MCP after its first two
strategies return unknown. Every local range, component input connection
and public output must prove before the portfolio selects the artifact.

The CLI and stdio MCP proposed identical cost-46 RTL for `test26`. The
artifact has 14 components and 44 component input connections. The
complete replay proved every component, the original-source bridge and
both public outputs. It resumed the same authenticated investigation and
reused seven validated chunks, so its wall time does not measure a fresh
fixed run. A separate single-vCPU Debian fixed run started from the
original netlist and independently produced the same cost-46 artifact
in 2,902.43 seconds.

Large component cofactors can now use a bounded native ABC/CUDD check.
The checker builds one miter across every output bit, with every remaining
independent input in the exact cofactor. It accepts when the collapsed
AIG contains a single literal-zero output and no latches or ANDs. The
Python Shannon checker remains the fallback. Authenticated chunks still
require complete domain coverage, an original-source bridge, and a check
of every component input connection and public output.

On `test26`, all 512 cofactors of the scaled accumulator proved through the
native path, with no fallback calls. The sum of the 16 application chunk
times was 226.67 seconds. The previous chunk run of the same source and
candidate took 1,733.03 seconds for that component. Both component timings
were measured on macOS in separate runs on the same host.

The shifted hierarchy also schedules a complete interpolation domain in one
chunk when it fits the existing protocol bound. This lets repeated exact
cofactor digests share a proof across the domain. The scaled accumulator
used smaller chunks in that run. A long call can return a proved prefix when it
reaches its time or trace limit, and the same scheduler covers the remainder.
For the wide `test26` interpolation, one call proved all 16,384
assignments in 154.45 seconds using 511 BDD calls and 15,873 identical
cofactor reuses.

The priority-affine recovery path enumerates the single-bit controls of
each output and estimates word coefficients in each cofactor. It can
discover an internal sum from the bit graph and use it as an independent
word during fitting, including signed and unsigned views. Mixed finite
differences identify independent control groups. The emitter recovers
priority mux chains and shares arithmetic across outputs. The application
admits the actual RTL after whole-output equivalence against the original
source, using the existing `recover` operation through CLI and MCP.

For `test27`, both transports recovered byte-identical cost-48 RTL from
the original netlist. The macOS application operation took 6.30 seconds
through CLI and 6.14 seconds through stdio MCP. A separate raw-source CEC
proved both 13-bit outputs in 2.30 seconds. The independent published-formula
cost audit measured 48 for NetX and 49 for the published RTLREX artifact.
These timings are from a focused macOS replay.

## GPT and contest-time profiles

The user selected a reasoning-capable GPT model, left MCP selection to this
implementation and authorized unrestricted model spending. The exercised client
uses `gpt-6-astra` / `high`. See [gpt-validation.md](gpt-validation.md) for real
trajectories, official archive hashes, full artifact finalization and limitations.

`benchmarks.framework --profile contest-time --jobs 1` sets reverse to 28,800
seconds and ECO2021 to 3,600 seconds. `benchmarks.gpt_agent` uses those defaults
per case; an explicit `--budget` is labeled diagnostic. Cloud inference is not
the original contest's CPU-only resource profile. No SOTA claim follows from
matching the wall-clock deadline. Arisca's default single-worker configuration
is recorded with the tool fingerprint; explicit portfolio mode is excluded from
the fixed contest-time profile.


Proof-backend limits are separate from whole-case deadlines. Fixed recovery now
accepts the same maximum `abc_timeout` (1800 seconds) as agent check, replacement
and finalization operations. The default fixed-flow request remains 10 seconds.
Use `--proof-timeout 1800` for an equal-maximum-cap control, and report the
requested value together with each row's effective limit, which remains
`min(requested, remaining case time / 4)`. The outer operation deadline is the
remaining case time. This does not equalize backend schedules: the agent can
adapt its individual requests and the fixed flow cannot.

`abc_timeout` is a per-backend/stage parameter, not a total proof wall-clock
limit. Arithmetic, cofactors and Boolean fallback can be sequential;
preprocessing has separate limits. The worker's outer deadline bounds the
operation. Matching maximum caps alone is not a matched amount of proof work.
Runs at 120 seconds remain useful sensitivity controls but must not be described
as matching the current agent maximum. Frozen historical manifests and results
retain their original budgets. Do not attribute gains from additional proof
time to planning or mixed IR.

Full GPT corpus run (cloud inference extension):

```sh
python -m benchmarks.gpt_matrix --client /path/to/codex --model gpt-6-astra \
  --reasoning high --arisca /path/to/arisca --suite both \
  --policies atomic,mixed --repeats 1 --out results/gpt-corpus-v1
```

Use a frozen source checkout/snapshot for the entire matrix. One trial is an
initial comparison; repeated trials are still required for a model-level claim.

The fixed ECO runner now accepts `--eco-strategy bitwise|frontier|portfolio`
(default `portfolio`). The portfolio evaluates a bounded frontier-copy tactic
first, then bitwise resynthesis under the remaining case deadline. Each call
commits its own evidence. The selected export is the lowest audited cost among
actual-artifact proofs; a later timeout cannot erase an earlier proved repair.
Report both trials and the strategy parameter. This fixed portfolio is a
baseline, not evidence of an Agent advantage. Frozen older matrices retain
their original strategy and are not silently relabeled.

## Contemporary comparison audit (2026-10-28)

The comparison set also includes [Formalization of Rectification Learning for
Economic Design Updates, ASP-DAC 2026](https://research.ibm.com/publications/formalization-of-rectification-learning-for-economic-design-updates).
The authors describe quantified rectification learning and report smaller gate
counts. Its full evaluation data/code have not been reproduced here; gate count
must not be compared directly with ICCAD2021's published patch-cost formula.

[ReVEAL, TACAS 2026](https://danielakaufmann.at/wp-content/uploads/2026/03/TACAS26.pdf)
and its [author repository](https://github.com/chestercc1997/Re_VEAL) are relevant
to optimized-multiplier proof performance. Its task is architecture-assisted
multiplier verification, so its runtime/classification results do not establish
an ICCAD2022 expression-recovery ranking. Treat it as a proof-backend comparison
candidate, with a separate corpus and leakage audit if learned models are used.
The [DAC2025 official presentation](https://62dac.conference-program.com/presentation/?id=RESEARCH1943&sess=sess129)
remains the primary source for the rectification-set validation comparison.
None of these references has been counted as a reproduced baseline result.

The ICCAD 2021 [official finalist recordings](https://www.iccad-contest.org/2021/Winners.html)
describe FRAIG and cut matching for second place and SAT sweeping,
structural target selection, target removal and ABC resynthesis for third.
The recordings publish no per-case patch files or exact solver settings.
An independent structural-sweeping reconstruction used all 14 original
G1/R2 pairs, then graded every emitted patch against the raw inputs. Its
total cost was 741 and the frozen NetX matrix cost 154. This measures a
presentation-derived reconstruction on the same files. The published
contest submissions and newer ECO systems still require their own
artifact-backed comparison.

The fixed NetX flow now enumerates small control words under a total four-bit
control budget, instead of accepting only one-bit controls. Each complete
candidate still requires whole-output equivalence. The comparable 7639e11
control showed local WolFEx recovering test07 at exported cost 12 while NetX
returned unknown before candidate verification; this motivates a stronger fixed
baseline and must not be counted as an Agent-only proof improvement. Signed
controls use their interpreted values in branch comparisons.

Client retry/error events in JSONL trajectories are diagnostic observations.
Only actual non-authorized capabilities (such as command execution or another
MCP server) invalidate the tool policy. Older reports that classified a generic
`item.completed/error` as a violation require uniform trajectory re-audit;
retain raw reports, hash the report/events/evidence inputs, and publish corrected
counts separately. A successful retry does not discard an existing artifact
proof, while an unfinished client failure cannot establish one.

RTL emission uses native Verilog conditional truth testing. An explicit
`condition != 0` is redundant for the framework's two-state semantics and adds
one chargeable comparison per conditional occurrence. Removing it is an export
optimization; compare actual artifact audits, and retain earlier exports and
scores under their original source versions.

Actual RTL emission shares structurally identical subexpressions within and
across outputs using explicit intermediate wires. Width and signed casts are
part of structural identity. Shared intermediates retain the emission width;
reusing a truncated output as though it were an exact intermediate is not
permitted. Exported artifact proofs and independent source audits remain the
acceptance criteria; expression DAG cost alone cannot establish a score.

Emission also canonicalizes commutative sums/products and rewrites a subtraction
chain `(x-y)-z` as `x-(y+z)` to expose reusable sums. The rewrite stays inside
explicit truncation boundaries. It is a generic algebraic export transformation;
original recovery expressions and actual emitted RTL remain separately checked.

Yen-Ju Lee, a member of second-place team `cada0031`, reports a 14-case ECO
comparison in his 2024 NTU thesis. Chapter 5 attributes the data to ICCAD 2021
Problem A and defines each rank in Table 5.1 per case. The reference therefore
uses the best recorded patch cost for each case across teams. The transcription
records the PDF hash, numerical cases, and the two later `runeco` improvements.
[Official team placements](https://www.iccad-contest.org/2021/Winners.html) ·
[Thesis, pp. 34–36](https://doi.org/10.6342/NTU202403494) ·
[Transcribed costs and provenance](literature/ntu2024-eco.json)

The catalog for Li-Ying Chen's 2022 ECO thesis names a comparison with the
ICCAD 2021 beta results. It lists August 4, 2027 for public full-text release.
The Internet Archive preserved the organizer's Beta table and its news
announcement. The thesis table and the cited repository's patch files remain
unavailable for replay.
[Thesis catalog and repository checks](literature/cycu2022-eco.json) · [Organizer table and source hashes](literature/iccad2021-a-beta.json)

Constant powers retain native Verilog `**` in the submitted artifact instead
of expanding into repeated source multiplications. Exponents zero and one
simplify to a width-qualified one or the base. Verification lowers constant
nonnegative powers by binary exponentiation modulo the result width, extending
the base with its Yosys signedness. This explicit techmap is needed because
the installed Yosys default power map refuses general `$pow` cells. Dynamic
and negative exponents remain unsupported by this proof path. Exhaustive small
signed/unsigned examples compare the synthesized artifact against AST semantics;
source cost is audited before verification lowering.
Automatic recovery can emit a single exact-width unsigned multiplication for
the square of an unsigned input when an independent typed polynomial
certificate proves the emitted bytes.

The GPT experiment harness monitors explicit transport-error JSONL events.
After at least three known network/routing errors spanning five minutes, with
one in the last 90 seconds and no intervening model/tool activity, it stops the
client process tree and reports infrastructure failure. Silence, long reasoning,
slow symbolic calls and generic tool errors do not trigger this guard. A proof
already admitted to the ledger remains a proved artifact. Raw events, the abort
reason and the planned case denominator are retained. The corpus runner's
three-consecutive-infrastructure-failure stop then prevents a failed connection
from consuming an entire matrix. Retry attempts need separate retained records;
never overwrite the original failed trial or retrospectively change its budget.

## ICCAD2022 reduction denominator correction

Section 4 of the official problem defines the reduction rate as
`1 - candidate_RTL_cost / gate_count_in_input_netlist`. The denominator is **not**
the Appendix A/B source-RTL cost of the input. In particular, bit/part selections
used to connect primitive pins add source operations but do not add gates.

All current recovery artifact annotations, the fixed-flow harness, Agent-only
external grading, GPT report scoring, and the optional preflight acceptance gate
use `exp.rtl_cost.gate_reduction`. It counts original primitive instances before
optimization and applies `10 * candidate_cost <= 3 * input_gate_count`, including
exactly 70%. `original_cost` remains the separate input source-RTL cost for
historical readability; `original_gate_count` and `reduction_denominator` identify
the actual threshold denominator. Candidate source cost is unchanged.

The supported denominator requires a flat primitive source netlist. Behavioral
RTL, hierarchies and zero-gate inputs do not receive an invented contest score:
the artifact proof and independently measured source costs remain available,
while contest reduction/quality is unavailable. No synthesized gate count is
substituted. Unknown scoring cannot trigger preflight early acceptance.

Earlier frozen runs used the input source-RTL cost as denominator. Their raw
reports, trajectories, artifacts and runtime must be retained. Corrections are
separate posthoc scoring records bound to the original artifact/input hashes;
they do not claim a new model run or silently replace its trajectory. Those runs
also exposed the old ratio to Agent and preflight, so a posthoc correction cannot
establish how a model or early-exit policy would behave with the corrected gate.
Only fresh runs using the corrected source can test that behavior.

Both Agent-only and NetX Agent task prompts state the same explicit inequality: candidate Appendix A/B source-operator cost must be at most 30 percent of the original primitive-gate count. Prompt revisions are experimental changes: frozen older runs retain their original wording and are not silently relabeled as runs of the new prompt.

Negative literal multiplication is emitted as a positive constant product followed by negation, within the original cast/shift boundaries. The integer identity also preserves modular arithmetic. This is an RTL representation change, so artifacts and solver performance must be versioned; historical timed-out checks are retained and current-code replays reported separately. A backend counterexample is not evidence against the original circuit unless its input assignment reproduces a mismatch on the original pair.

Finite control partitioning is a universal proof stage behind existing check/replace/commit operations, not a recovery oracle. It selects referenced input words of at most 5 bits when their combined width is 5–10 bits, covers every raw assignment, and checks all remaining data inputs with ABC. A scheduling threshold of 0.25 seconds per planned case avoids launching large partitions under tiny budgets; it is not a completion-time estimate or guarantee. The stage uses the requested proof budget across specialization, frontend conversion, CEC and cleanup, and rejects late success. Per-leaf frontend/CEC calls are capped at 30 seconds; the outer worker/case deadline remains authoritative. Byte-identical original/candidate AIG pairs may reuse a prior successful leaf, with a bounded 16 MiB cache; candidates, incomplete partitions and unknown leaves cannot justify admission. Diagnostics record full coverage, actual CEC/cache counts and a hash chain over every checked assignment, while keeping the trace bounded. Historical experiment sources remain frozen.

Before an eligible finite partition, a complete-input direct CEC probe may avoid enumeration of an easy emitted component. Its total budget is min(2 seconds, 10 percent of the partition stage budget), including frontend and cleanup, and is charged to that same stage deadline. Only timely equivalence admits a proof; error, unknown, a raw-input counterexample, or late success falls through without becoming a proof or a legal-domain counterexample. Diagnostics distinguish this probe from actual partition coverage. Frozen earlier experiments retain their original ordering and timings.

Bound word checks may now certify positive/complement aliases on the exact original graph, then exhaust a normalized free-input region of at most 2^24 assignments. Sampling proposes aliases only; every used alias is independently proved over all raw original inputs before rewriting. The certificate binds the graph, target, expression, signed views, ordered original word bits and all alias mappings. The normalized view has distinct complete inputs and is checked for cycles/drivers; a free-region counterexample is not a real-input refutation. Discovery, alias preprocessing/CEC, complete enumeration and cleanup share one deadline; late success is rejected. Exhaustive checks can stop at batch boundaries when called with that deadline.

`replace` first tests all referenced current words as independent cuts. If that does not prove and earlier words are referenced, it may prove their actual original-node bindings, recording `bound_context` separately from the older expanded-expression `context`. Dependencies must refer to earlier entries and are rechecked on restore, retraction and export. Export re-proves parent definitions, every binding/alias certificate, actual emitted modules, all component input connections, residual logic and public outputs; old proof labels are not admission evidence. Input groups remain exact bit projections. An unused original internal word is still included in binding simulation's roots, and marked bound inputs use their native signed interpretation.

The public `alias_candidates(word, offset=0, limit=32)` operation proposes
positive/inverted aliases in the original native-output cones for an earlier
replacement of at most 24 bits. It returns candidate evidence and a bounded
`replace_arguments` batch, without changing words or proving a relation. The
caller supplies a fresh replacement name and proves the batch with `replace`.
Admitted nets disappear from subsequent discovery; restart pagination at zero
after each admission. Candidate batches may contain false sampled matches;
refuted or unknown batches remain unadmitted. `finalize(mode="mixed")` checks
the actual emitted artifact and its source cost. This operation is available
through the common CLI/Agent/MCP registry; frozen evaluations retain their
original operation set and source identity.


### Large MCP results in automated clients

An operation envelope may keep only `result.omitted`, byte count and field
names, including in full presentation mode. That envelope can correctly say
`proved` while its cost/RTL fields remain in the immutable ledger. Absence from
a transport summary is neither a measured zero cost nor a failed proof.
`benchmarks.mcp_results.materialize_eco_result` retrieves only required exact
result fields with bounded pagination, checks evidence identity/range progress,
and rechecks actual patch SHA and cost. It marks the returned projection;
canonical bundle validation remains separate. Support-validity records are not
interpreted as whole-artifact proofs. Include these reads in the case budget.
Keep a frozen run that missed these fields intact; distinguish subsequent
full-ledger reconciliation from a fresh corrected evaluation.


## Same programming lab with optional NetX

`benchmarks.agent_only` retains its default lab-only/raw-grader behavior. An
explicit `--netx-policy atomic|mixed` adds the target-bound NetX MCP server to
the same generic file/program lab. Both arms receive identical anonymous input
bytes, sandbox rules, standard programs, model settings and contest deadlines.
Opening the NetX target is charged to that arm's case budget. The lab cannot
import NetX or read the private evidence workspace in either arm. The symbolic
server can only operate on its bound snapshot; it has no file/program tool.

For a fresh controlled cohort, set `--grader hybrid` in BOTH arms. This optional
external grader uses the same closed-text/full-output checker on the final
`work/candidate.v`. Both agents may provide `work/witnesses.json` containing
`artifact_sha256` and an `outputs` dictionary of PI-only expression proposals.
Hints are SHA-bound to the final bytes and independently checked on both sides.
Malformed hints are ignored; they never certify a file or change its semantics.
An earlier NetX proof for a different artifact cannot rescue the last file.
ECO uses the common raw-source patch checker in either mode.

Post-run grading time is reported separately from the model/tool case clock.
`within_case_deadline` must also hold for an end-to-end timely-success claim;
a correct late artifact is not a contest-time success. Trial manifests retain
the policy, grader, exact capabilities, evaluator identity and file-selection
rule. This optional cohort changes the prompt/capabilities/grader from old
frozen trials; never relabel or splice those old results into it.

Example additive arm (omit `--netx-policy` for its lab-only counterpart):

```sh
python -m benchmarks.agent_only --client /path/to/codex --model gpt-6-astra \
  --reasoning high --arisca /path/to/arisca --suite reverse --case test01 \
  --netx-policy mixed --grader hybrid --out results/new-lab-plus-netx
```

Cloud reasoning/macOS sandbox trials match case wall deadlines only. Shared-host
load, model variability and the lab's ability to launch tools indirectly remain
resource-control limitations, rather than original contest CPU compliance.


The optional common hybrid grader now also accepts a `decomposition` object in
`work/witnesses.json`, alongside the exact `artifact_sha256` and optional
`outputs` PI-expression dictionary. The schema is
`netx/contracts/decomposition.py`; no evidence IDs or saved proof labels are
accepted. Both arms receive the same format and full rechecking path. Native
mixed finalization may supply the data through `verification_hints`, while a
lab-only agent may construct the same JSON from its own analysis.

Selecting a valid hierarchy is part of the algorithm. The checker does not
select a better prior artifact, copy another arm's cuts into a model context or
assume that the given definitions hold. An offline diagnostic that extracts old
native definitions must remain labeled posthoc, with original scores and
model-time accounting untouched. Backend/outer grading times are separate.


The bound NetX `atomic` tool policy excludes the `check_artifact.decomposition`
argument, in addition to persistent overlay operations. Single and batch calls
validate the policy-specific argument schema before any operation is executed.
The `mixed` policy exposes this proof path. The independent post-run final-file
grader still accepts the same untrusted hint format in both programming arms;
this does not give a lab-only model a NetX tool or feedback during its run.


The equal-programming NetX arm additionally exposes explicit
`export_artifact(evidence_id, artifact_sha256)` into its anonymous `work/`. This
removes the need to retrieve and retype large retained RTL through model tokens;
it adds no recovery algorithm, proof or automatic best-of selection. The same
shared application action serves CLI and production MCP. A bound transport
checks the case deadline before export and again before file installation. Only
the current session's target/provider records are accepted; the chosen evidence
revision and actual file hashes appear in the small receipt. Atomic policy
exports allowed PI hints only; mixed may export untrusted decomposition hints.
The lab-only arm retains its generic write/program tools, unchanged. Prompts
explain explicit selection and final-file grading. Every NetX export call counts
in the model trajectory and deadline. No evaluator chooses an earlier proof,
imports old benchmark answers, substitutes artifacts or gives grader feedback.

This is an additional delivery capability, so new comparisons must pin their
source/prompt/config and label the policy change. It is not retrospectively
applied to old model runs or their token totals. Existing post-lab-tool snapshots
remain observations at their original collection points, not inferred creation
times. An export receipt reports completion and exact selected-source hashes;
final validity still requires the separate actual-file check.


Future-source ECO comparisons may expose explicit `improve_patch` after a whole
original-source artifact proof. Both programming arms receive the same generic
instruction to save a correct candidate before exploring lower actual cost with
remaining time. The NetX arm additionally learns the tool's evidence/SHA selector
and explicit result-selection semantics. This is a new tool/prompt version, not
a retroactive change to an existing cohort. In particular the already frozen
52bd0f5 paired88 cohort remains unchanged and never receives this operation or
its new guidance.

An unchanged proved incumbent after unsuccessful improvement is not a new solve
or an improvement. Report strict reductions, baseline/selected costs, candidate
failures, phase timeouts and total wall time separately. Offline optimization of
previous model artifacts must be labeled posthoc and cannot replace that model's
original final file, token count, score or completion time. Fresh deterministic
fixed flows must generate and authenticate their own incumbents. A synthetic
example moving cost5 to3 demonstrates a mechanism, not contest SOTA.


A frozen52bd0f5 lab-only ECO artifact used ANSI scalar declarations. Its original
grader returned unknown when the independent cost parser rejected the header;
that score is retained. Updated syntax handling can prove and measure the exact
file under the same checker for BOTH arms. Any such check is a separately
versioned posthoc compatibility analysis, with original artifact SHA, native
status, usage and model time preserved. It must neither supply feedback to the
ongoing paired88 models nor overwrite their frozen native reports. All completed
ECO artifacts in a chosen snapshot, including ordinary declarations and failures,
must receive the same recheck rather than selecting only the rejected case.

The official problem specifies flattened Verilog primitive patches and presents
body input/output declarations. Its Q&A5/6 emphasizes the Verilog standard for
declarations/formatting; ANSI support follows that standard rather than a
case-specific conversion. This does not claim reproduction of the organizer's
checker executable. New prompts explicitly request body declarations to avoid
ambiguity, and this prompt change never reaches an already frozen cohort.
Sources: [official problem](https://drive.google.com/file/d/1TnLgtNXpMiZfAbxwWvJv3TIiP-d6PZho/view),
[official Q&A](https://drive.google.com/file/d/1kKSM1W27Drz0hc-OT7ONHTfOpzNf4m-4/view).


The initial00b586d posthoc diagnostic on all14 native ECO incumbents completed
with baseline/selected cost158/158. It imports only old patch bytes, proves them
afresh under that diagnostic source, and leaves the original model result/time
unchanged. This negative result motivates incumbent-preserving local
resubstitution: the expensive incumbents have more than8 targets, whereas the
original joint library rebuilds at most8. New local experiments must retain the
first diagnostic separately. A synthetic12-target example reduces14 to12 while
keeping all12 repaired outputs, beyond the from-scratch target cap; that is
mechanism evidence, not a claim about full-corpus performance. The optional
`local_resubstitution=false` switch preserves the joint-only phase policy for
explicit comparisons in fresh source experiments.

The independent raw-source ECO checker validates closed RTL text before invoking the HDL frontend. It excludes procedural constructs, macros and external system tasks, and rejects initialization attributes before composition; comments and attribute strings do not trigger these checks. Structural ANSI ports use the same cost formula as body-declared ports.

Incumbent-local improvement also probes a repaired signal’s original driver, including drivers outside the current public-output cones. Exact SAT equality may propose dropping one redundant target and rename its existing `_in` imports to the original signal. Recomposition rejects feedback or changed physical bindings, and fresh graph plus raw-source equivalence is still mandatory. The last target is retained because the supported patch format requires a nonempty output set. This is a bounded proposal mechanism, not a minimum-target or global cost certificate.

`improve_patch(component_resynthesis=true)` opts into full-output component CEGIS before the existing stages. It preserves the complete incumbent target set and replaces at most eight roots in one group. An Agent can supply `component_targets` as1..8 existing incumbent output names; otherwise groups are selected by bounded structural ranking. This selects subproblems within the component stage and cannot import another target, path or proof. Subsequent enabled improvement stages retain their own broader search scope. A private typed bit-level program distinguishes old original drivers, new target values, and private patch nodes; retained `_in` imports remain old even when original G1 fanouts use new values. Old internal drivers still recompute from repaired fanins. This transient search representation does not admit new mixed-IR facts or saved proofs.

For this finite constant/unary/binary library, the SAT cost bound includes the retained fixed logic, shared imports/constants and binary primitive cost of the entire emitted patch. Inversion helpers have zero net contribution under the published wire/primitive formula. Concrete cyclic programs are rejected, and every SAT counterexample is replayed against the actual full composed patch. A programmed UNSAT remains a candidate until both independent graph CEC and raw-source G1/R2 CEC pass with exact hashes. Groups/pools/query counts and owned worker deadlines bound the search; neither exhaustion nor a selected library minimum is a global optimality certificate. The feature defaults to false pending full experimental evidence; CLI and MCP share the same explicit option. Frozen evaluations are unaffected.

Automatic component selection includes a coordinated group for small incumbent cut sets even when their internal target names share no original port word. Support pools prioritize existing incumbent imports before structural neighbors; these are untrusted candidate signals, checked through the full-output miter and final raw-source proof. This avoids treating three mutually dependent constant-to-signal substitutions as independent single-root problems.

The optional `improve_patch(observability_dont_cares=true)` mode
uses the public output cone of each local replacement root. It holds
candidate inputs independent of changes to that root, then asks SAT for
an input assignment where the replacement differs and flipping the root
changes a public output. Packed simulation signatures only propose a replacement.
The exact SAT queries check all public outputs. A refuting assignment
is reused to filter later replacements of the same root. The shared
application admits a cheaper artifact after fresh graph and raw-source
proofs. The option requires the local resubstitution phase.

Both local modes finished the 14 published incumbent replays at total
cost 152, with every incumbent freshly checked against its original
G1/R2. The observability search ran 111 SAT queries and filtered
71,239 sample-matching proposals with exact witnesses. On `test13`,
58 SAT queries supplied witnesses that filtered 65,731 proposals.
The macOS replay matched the Linux source and artifact hashes, costs,
and per-case search counts.

Packing the sampled signatures reduced total audit time from 32.199
to 27.059 seconds on Linux CPU 164, and from 31.720 to 27.476 seconds
on CPU 166. Each pair used a different arm order. All source and
artifact hashes, selected costs, and search counts matched within each
pair. The timed audit includes fresh incumbent proofs.

A separate posthoc replay covered all 28 sealed ECO Agent artifacts.
Both local modes reduced the pure Agent `test05` patch from cost three
to one, producing the same byte-identical raw-source-proved patch.
Each mode selected a total cost of 306 across the 28 inputs to this replay.
[Native pairs and sealed-artifact readback](eco-local-observability-results.json)

~~~sh
python -m benchmarks.eco_local_observability --out eco-local-observability-readback.json
~~~

The component learner now projects the retained dependency graph onto its
selected roots and constrains their order in SAT. This captures paths through
old original drivers and retained patch nodes. In a focused macOS comparison
with a 192-query cap, the previous learner rejected 187 cyclic selections on
`test14` and 179 on `test12`. The constrained learner exhausted both bounded
requests in 24 and 80 queries, respectively, with no cyclic selections.
`test10` and `test11` used the same query counts in both arms. Neither arm
found a cheaper verified patch in these four requests.
[Per-case requests and results](eco-component-cycle-pilot.json)


## Boundary recovery comparison audit (2026-11-01)

[Hierarchical Boundary Recovery, DAC2026](https://people.eecs.berkeley.edu/~alanmi/publications/2026/dac26_hie.pdf)
uses a specification, SAT-swept correspondences and an extended boundary to
recover components whose direct boundary signals disappeared. Its speculative
reduction enhancement leaves a separate proof obligation; the paper reports
unresolved speculative miters. It is relevant to mixed bit/word reconstruction,
but its task and inputs do not establish an ICCAD22 expression-recovery ranking.
This is a source inspection, not a reproduced baseline. Citation and limitations
are recorded in [the comparison registry](literature/dac2026-boundary.json).

The November 2026 LOCA preprint tests grouped register cones on single-clock,
resettable sequential designs from ITC’99, IWLS and generated examples. It
reports success on 17 of 21 model–design pairs. Success requires a formal
proof after reset and a reduction of more than 60% in Boolean operators.
Its experiments use a different corpus and metric from PA-30. The authors
plan to release their generated, modified and unpublished designs upon
acceptance. [LOCA preprint, §§ IV–V](https://arxiv.org/html/2611.25324v1#S4)

The separate local arithmetic experiments reinforce the need to distinguish
three claims: an internal relation over the original independent inputs, a
before/after normalization bridge, and a complete actual-artifact proof. A
captured-cone polynomial, successful word grouping, or agreeing replay of one
input establishes none of the missing claims. A raw external arithmetic verdict
must be qualified by the command's transformation contract and exact interface;
it cannot be upgraded by a model summary. Keep rejected strategies, resource
bounds and original result clocks. Research replays never change native model
scores or provide hints to an already frozen cohort.


## Actual-body proof backend and newer comparison registry

`decomposition_backend="actual"` is an explicit verification strategy, not a
new recovery answer or a retroactive change to frozen model results. Record
the exact selector, source/candidate hashes, local domains, complete input
coverage, full original bridge, all-component-input/public-output wiring,
and the owned operation time. Component-level successes cannot upgrade a
whole-case unknown. An expression proposal bypassed by actual-body proof is
not itself certified and cannot be admitted into the word overlay. A kernel
comparison on a completed native artifact is separate from Agent discovery,
Agent token usage, first-valid latency and original model grading.

The literature registry also records [ReVEAL, TACAS2026](literature/reveal2026.json)
and [rectification-signal validation, DAC2025](literature/dac2025-rectification.json).
ReVEAL has a public implementation, but its predicted multiplier-template
verification task is not blind ICCAD2022 expression recovery. The DAC2025
ECO method is a relevant newer signal-selection comparison; only its official
abstract and author metadata have currently been inspected, not its full
algorithm or matching-corpus results. Neither has been reproduced here or
counted as a NetX win. Published results, available code and verified
same-input/same-budget reproduction remain separate evidence categories.


`actual_partition` adds an optional implementation-specific proof strategy. Log
the exact implementation and selector, full planned raw-control denominator,
completed/proved counts, and both leaf/shared deadlines. Partial domains are
unknown even when all visited leaves pass. Research on a completed artifact is
not a rerun of Agent discovery and does not change frozen native grades, tokens
or first-valid latency. Concurrent same-host timings do not establish a speedup.

For `actual_refined`, distinguish an individual BDD probe, a complete inner
Shannon tree, an entire outer raw-control partition and the full artifact.
Their denominators differ. Both children of every chosen independent PI split
are required; the global source bridge and all component-input/output wiring
remain mandatory. Source/implementation identity changes with this strategy;
new proof research never replaces frozen native model status or its token/time
records. A complete proof of one fixed outer control does not prove the whole
control domain. Shared-host research timings are not an official contest run.

The explicit `propose_npn_joint` candidate operation coordinates an NPN-derived
finite primitive library with all-output CEGIS, including repaired-fanin values
of retained old drivers. Its bounded library and its programmed verification
are discovery diagnostics, not accepted artifact grades. Keep its actual
patch, independent graph/raw proof, token-free search time and exact source
identity separate from frozen Agent cohorts and native scores; see
[npn-eco.md](npn-eco.md).

`propose_cut_joint` adds exact-cost shared multilevel cut templates to the
candidate portfolio. Its graph/raw-source artifact checks remain external to
the candidate operation. Freeze the complete template compiler, bounded
cardinality encoding, root-allocation policy and SAT-conflict budgets when
comparing it to the primitive-only or conditional-rank experiments. Keep
unknown queries and interrupted operations as unknown, not exhausted bounds.

The `propose_word_rewire` study uses original input-word bijections and sampled
small output corrections, followed by actual all-output resimulation. Whole
artifact proof remains a separate fixed checker. Freeze the directed/random
pattern policy and digest, profile/source caps, beam and full source identity.
Treat public-case-driven design as development evidence, not held-out evidence.
Word profiles do not authorize copying prior model patches or backfilling old
Agent grades. See [word-eco.md](word-eco.md).

`propose_care_joint` is an explicit candidate-only internal observability/shared-import method; see [care-eco.md](care-eco.md). Its per-output sampled cares, finite fallback library and parsed CEGIS results are not full artifact admission. Compare seed/pair/fallback settings under the same frozen implementation and retain all unknown/timeout results. Post-hoc inspection of public development incumbents must be disclosed and cannot be presented as blind discovery.

`propose_pi_functions` adds a bounded paired-PI truth-completion method; see [pi-functions.md](pi-functions.md). Keep max_leaves=1/3 controls under the same frozen code and resource policy. Parsed qualifications remain candidates and every accepted result needs complete graph/raw-source proof.

## Shared raw PI phase family

`propose_pi_sharing` provides a fresh-input-only global cost1/2 search with
many cut sites and shared raw PI phases; see [pi-sharing](pi-sharing.md).
Compare `complements=false/true` on the same frozen source, original inputs,
budgets and full graph/raw checker. Keep unknowns, native conflict limits,
source/target truncations and actual counterexample replays. Its candidate
status never replaces complete artifact proof or a new Agent workflow run.

## Shared old sources and material roots

`propose_shared_material` adds an explicit, read-only common CLI/MCP candidate
operation; see [shared-material](shared-material.md). Source/target IDs may be
Agent-supplied hypotheses, with every original output still constrained. Keep
such scoped experiments separate from the no-hint automatic search. Raw-only
versus original-internal-source controls must use the same frozen code,
budgets, inputs and independent graph/raw checker. A historical fixed-program
representability witness is verification-only and must never count as a new
discovery or be supplied to a cold Agent. The current kernel is bounded by four
imports, three binary roots and cost8; broader ECO and SOTA claims require
separate evidence.


## Complete fixed single-vCPU ICCAD2022 recovery

At `012165d`, the fixed portfolio recovered all 30 original casefiles in
1,770.417 summed workflow seconds on a single-vCPU Debian guest, with the
28,800-second limit per case. All recovered Verilog passed the 70% reduction
threshold. Its typed source cost totaled 497 against 498 for the published
RTLREX artifact set at `1f167a5`. The change was test27, at cost 48 against 49.
The other 29 tied. Test26 produced cost 46 in 769.066 seconds, compared with
2,836.530 seconds for the exact same RTL at `c3664cb`. Workflow times cover
original input open, synthesis of the candidate and in-flow verification.
All 30 final files passed the separate exact-artifact audit using original-source
CEC, certificate readback or exact typed-polynomial comparison to a proved
reference. The check binds the original source and submitted RTL by SHA-256.

[Published RTLREX comparison artifacts](https://github.com/wuqian-tang/RTLREX/tree/1f167a5b57e0d6c111f31ea0dfa5d0ebe40729ce/experiments/pa30-arithmetic)

## Public reverse portfolio

`recover_portfolio` uses the fixed recovery strategy on the original target
snapshot through CLI and MCP. The operation returns one selected artifact,
its proof, and bounded tactic diagnostics. It leaves the current analysis
view intact. The external grader rechecks the final bytes, including any
exported hierarchy and partition schedule.

A single-vCPU Debian run of the public API at `4f3d55d` recovered all 30
cases in 1,813.519 summed workflow seconds. Each raw input and generated
RTL matched its independently proved counterpart byte for byte. Typed
source cost totaled 497 compared with 498 for the published RTLREX set.

On the local macOS transport check, CLI recovered `test27` at cost 48 in
79.327 seconds. Stdio MCP recovered `test26` at cost 46 in 740.055 seconds.
It completed 22 scheduled chunks and composed their proofs. Each exported
RTL and original source matched the SHA-256 of the independently proved
single-vCPU Debian artifact.

```sh
python -m benchmarks.framework --suite reverse --profile contest-time \
  --flows netx-portfolio-api --proof-timeout 60 --out results/public-reverse
```

The `reverse-portfolio` Agent policy is an explicit addition to the earlier
arithmetic policy. Pure and earlier NetX policies keep their original
capabilities. The new arm's final file uses the same independent partition
grader as its paired pure Agent.

The first frozen portfolio Agent on `test12` exported the cost-23 RTL with
the same SHA-256 as the independently proved artifact. The grader's direct
output miter timed out and returned unknown. A separate replay retained those
RTL bytes and added the recovered PI expressions with explicit signed widths.
The grader proved that submission in 23.207 seconds. At `403c3df`, the production
MCP flow generated and exported the signed witnesses itself. A fresh independent
grading run proved the exported cost-23 artifact in 23.565 seconds. The original
paired Agent trial keeps its recorded unknown status. The same production MCP
flow exported a witness for `test09`. The partitioned grader proved the cost-3
artifact in 117.457 seconds against the original source.

A frozen `bf8a2c4` Agent pilot ran the same GPT-6 Astra high-reasoning model
with the pure tool lab and the lab plus the reverse portfolio on `test12`
and `test09`. The partitioned grader used a 120-second backend limit.

| Case | Arm | Frozen grade | Audited RTL cost | Workflow seconds | Tokens |
| --- | --- | --- | ---: | ---: | ---: |
| `test12` | Pure | Proved | 23 | 160.014 | 378,919 |
| `test12` | NetX | Unknown | 23 | 396.975 | 846,666 |
| `test09` | Pure | Unknown | 3 | 1,510.564 | 4,221,152 |
| `test09` | NetX | Unknown | 3 | 641.111 | 938,093 |

A separate macOS regrade at `38cc361` used each arm's exact `test09` RTL
bytes and recorded witness with a 180-second backend limit. The checker
proved each submitted file against the original netlist in 120.674 seconds
for the pure arm and 114.934 seconds for NetX. Direct closed-source CEC also
proved the two exported files equivalent. Frozen grades and Agent workflow
metrics come from the original Linux trials.

The follow-up `2ae070d` `test12` pair ran the same GPT-6 Astra high-reasoning
model. NetX used 411.622 seconds and 906,610 tokens and passed its independent
grade. Pure used 295.940 seconds and 1,147,064 tokens and returned unknown at
the same grader cap. Both submitted RTL files had cost 23. An exact typed
polynomial comparison of the two submitted files linked the pure artifact to
the certified source through the independently verified NetX artifact.

With `f5fb8c4`, the partitioned grader rechecked both exact files against the
original netlist in a single-vCPU Debian guest, with the same 120-second
backend limit. The pure and NetX files proved in 17.754 and 18.072 seconds
respectively. The source-side Arisca proof used each original witness. The
emitted side was proved by exact polynomial comparison of the actual typed
RTL against that witness. The previous checker returned unknown after 396.787
seconds on the exact same pure submission in the same guest and backend
profile. These regrades preserve the historical trial grades.

## Verified control-sensitive RTL reductions

At `ec3a3e7`, the public recover portfolio can share affine operand
differences across independently sign-controlled comparisons. It extracts
candidates from the recovered strict comparison table and retains a smaller
typed artifact only after direct CEC against the original source. In a cold
CLI run, `test13` fell from 17 to 15. A separate raw-source grader proved all
five outputs of the exported RTL.

The weighted arithmetic path also folds common priority-mux addends and
combines opposite-signed routes. Typed RTL is re-lowered and is selected only
if its cost decreases and its actual output polynomial equals the certified
source polynomial. A cold stdio MCP run on `test29` fell from 17 to 14. A
fresh grader proved its exported RTL against the original source, and a
separate typed-polynomial comparison linked the same bytes to the previously
proved artifact. The compact output witness uses typed 0/1 selectors and
carries the exact artifact SHA-256.

## Source-verified public contest results

The `ec3a3e7` single-vCPU Debian run of `recover_portfolio` recovered all 30
ICCAD2022 A inputs in 1,801.811 summed workflow seconds with 28,800 seconds
per case. All outputs passed the independent complete-equivalence and 70%
gate-count reduction checks. Total typed RTL cost was 492 versus 498 for the
published RTLREX artifacts. NetX was lower on `test13`, `test27` and `test29`
and tied on the other 27. The fresh `test13` and `test29` proofs and the 28
reused independent proofs each matched both the original and emitted file
SHA-256 from this run.

The `4506a95` single-vCPU rerun proved all 30 cases in 1,720.651 summed
workflow seconds. All 30 original files and generated RTL artifacts matched
the earlier independently certified hashes, preserving the cost of 492.

At `4719ebd`, the same single-vCPU runner and EDA binaries proved all 30
cases in 1,442.538 summed workflow seconds under the same case budgets.
The 30 original netlist hashes and all 30 generated RTL hashes matched
the independently certified artifacts. The total cost stayed at 492.
`test26` accounted for 203.946 seconds of the observed reduction.
The [component proof report](compositional-proofs.md#exact-control-only-transfer-classes)
records the controlled comparison and its exact coverage.

The hierarchy-first policy at `578ba55` reran all six cases where direct
recovery had failed in the `4719ebd` run. All six kept the independently
certified RTL and the same score. On the same single-vCPU Debian environment
and contest deadline, their total workflow time was 850.894 seconds, down
from 905.120 seconds. `test26` proved at cost 46 in 436.243 seconds, compared
with 508.855 seconds in the previous run. Four cases with no hierarchy
proposal still proved by weighted arithmetic. The large-source weighted
route also proved `test22`.

The full rerun at `2123a8d` combines hierarchy-first recovery with exact-width
unsigned square emission. On the same single-vCPU Debian toolchain it proved
all 30 cases in 1,397.396 summed workflow seconds. `test26` took 427.434
seconds. The raw-input digests and 28 emitted RTL digests match the earlier
independent certificates. Fresh independent original-source proofs verify
the two new artifacts for `test06` and `test28`. Total typed source cost
is 492 versus 498 for the published RTLREX artifacts.

The `a7169a7` single-vCPU ECO run proved all 14 ICCAD2021 A patches at total
cost 152, versus 431 for FunctionalECO. The published
[PA-30 RTL](artifacts/iccad2022-a) and [ECO patches](artifacts/iccad2021-a)
are the exact NetX outputs in the [per-case results](public-contest-results.json).
The [matched Agent cohort](#complete-matched-agent-cohort-at-b317f01) records
model workflow times and tokens. The artifact comparisons use the published
cost formulas and independently checked outputs. The
[paired ECO experiment](#same-environment-eco-runtime) records both solver
times under the same conditions.

Run the release audit from the repository checkout after installing the
scoring and solver dependencies. It checks the published input and artifact
hashes, applies the typed source or scalar patch scorer, and replays the
equivalence proof for the actual file. For PA-30 it also checks the 70%
gate-count reduction rule. The optional expression and decomposition files
alongside the recovered RTL are untrusted verifier inputs bound to that
artifact's SHA-256. A partition plan schedules fresh component proofs and
whole-design composition. These files stay on the evaluator side.

~~~sh
python -m benchmarks.public_artifacts --out public-artifacts-audit.json
python -m benchmarks.public_artifacts --score-only
python -m benchmarks.public_artifacts --suite reverse --case test26
~~~

Use Yosys, ABC and the arisca executable from the recovery setup for full
proof replay. Audit durations are separate from contest solver runtimes.
Any missing, refuted or inconclusive proof causes the full audit to exit
with a nonzero status.

The release replay re-scored all 44 exact files and proved the 30 recovered
designs and 14 applied patches against their original sources. The
`test26` replay started with an empty proof ledger and issued 23 fresh
partition and composition calls. Its recovered RTL had syntax cost 46.

An archive replay matched every published input SHA-256 to its individual
member in the organizers' releases. This covers the 30 primitive netlists
in the 2022 hidden-case tarball and all 42 G1/R1/R2 files in the eight 2021
case ZIPs and the six-case hidden ZIP. The `test09` and `test10` G1 and R1
members share bytes, and the provenance manifest now names each case's own
members. [2022 coverage](../../benchmarks/iccad22/public_provenance.json) ·
[2021 coverage](../../benchmarks/iccad21/public_provenance.json)

With the weighted residual proof at `776f6a3`, the new single-vCPU fixed run
finished `test09` in 21.005 seconds. The prior run took 150.680 seconds.
The raw input, cost-3 RTL, tool binaries and case budgets matched, and the
case ran at a different position in the new schedule.
[Per-run hashes](agent-reverse-positional-pilot-079cd78.json)

A separate reference audit matched the released hashes and re-scored the
exact RTLREX and FunctionalECO artifacts. For PA-30, it checked both complete
named interfaces and every output, using typed polynomial equality, closed
CEC, or a checked link through the same original design. For `test26` the
RTLREX link reused a previously verified strict SMT proof and independently
matched the original source hash to the fresh NetX proof. All 14 FunctionalECO
patches also passed fresh application and CEC against the raw G1/R2 files.

The original `2123a8d` release preserved the named interfaces and
reordered the formal port lists of 14 cases. A fresh single-vCPU Debian run
at `0a4e8e4` generated all 30 positional artifacts in 1,412.450 summed workflow
seconds. Fourteen files changed only in the top-level port list, and 16
retained identical bytes. Independent replay proved every exact artifact
against the original raw netlist and checked the order, names, directions,
widths, signedness and ranges with a typed frontend. Total typed RTL cost
was 492 versus RTLREX's 498. The release audit now also checks the
positional port contract.

The weighted residual rerun at `776f6a3` recovered all 30 cases in
1,309.917 summed workflow seconds on one Debian vCPU. The inputs, EDA
binaries, case deadlines and per-case scores matched the preceding run.
Every new RTL file matched the exact bytes of the independently proved
release, so the original-source and positional port checks apply to the
newly generated files. The order differed between trials.
[Per-case results](public-contest-results.json)

~~~sh
python -m benchmarks.framework --suite reverse --profile contest-time \
  --flows netx-portfolio-api --proof-timeout 60 --out results/public-reverse
python -m benchmarks.framework --suite eco2021 --profile contest-time \
  --eco-strategy guided --out results/public-eco
~~~

## Paired standard-cell mapping of recovered PA-30 RTL

The exact pre-certified RTL from `4719ebd` and the published RTLREX artifacts
both completed mapping and static timing on all 30 cases in the same
single-vCPU Debian environment. Mean cell area was 5,165.906 µm² for NetX and
4,968.898 µm² for RTLREX. The mean of per-design maximum path delays was
1.521593 ns and 1.516914 ns, respectively.
[Published RTLREX artifacts](https://github.com/wuqian-tang/RTLREX/tree/1f167a5b57e0d6c111f31ea0dfa5d0ebe40729ce/experiments/pa30-arithmetic/rtl)

Both arms regenerated Yosys word cells with `hierarchy -check -top top`,
`proc`, `flatten -noscopeinfo`, and the NetX constant-power map.
Both ran `opt_expr` and `opt_clean` before and after the map. The published
RTLREX procedure then applied generic arithmetic lowering, `synth -noabc -booth` and ABC
with the pinned Nangate45 liberty, a 2 ns mapping target, the same input
driver and a 10 fF output load. OpenSTA measured paths with ideal
interconnect. Each arm had 600 seconds for mapping and 60 seconds for STA.
The per-case results bind the recovered and mapped RTL digests and tool
fingerprints. These measurements start from source-certified RTL and rely
on the synthesis tool for mapped semantics.
[NetX constant-power map](../../netx/verify/power.py) · [RTLREX mapping procedure](https://github.com/wuqian-tang/RTLREX/tree/1f167a5b57e0d6c111f31ea0dfa5d0ebe40729ce/experiments/pa30-arithmetic) · [Per-case measurements](pa30-mapped-results.json)

The recovery code at `2123a8d` emits exact-width unsigned squares in
`test06` and `test28`. Both regenerated artifacts proved against the raw
originals in a separate investigation and in direct checks against their
previously certified counterparts. They retained source costs 3 and 27.
A real stdio MCP session regenerated the exact same artifacts through
`recover_portfolio` in 2.097 and 24.178 seconds on macOS.
The same mapping flow then remeasured the two new NetX artifacts and
reproduced the exact RTLREX mapped hashes for those cases.

| Case | NetX area before (µm²) | NetX area after (µm²) | NetX delay before (ns) | NetX delay after (ns) |
| --- | ---: | ---: | ---: | ---: |
| test06 | 5,570.572 | 4,132.842 | 2.384289 | 2.127815 |
| test28 | 8,910.202 | 5,784.170 | 1.800130 | 1.540022 |

Using the two new measurements and the other 28 frozen measurements gives
mean area 5,013.781 µm² and mean maximum delay 1.504373 ns for NetX.
That is 0.90% higher area and 0.83% lower delay relative to RTLREX.
`test13` retains the measured area tradeoff of 461.244 versus 229.558 µm²
alongside its lower typed source cost of 15 versus 17.
Every selected mapping input also matches the 30 exact RTL hashes from the
fresh `2123a8d` recovery run.

## Source-verified guided ECO

`solve(strategy="guided")` uses the same application entry point in CLI and
stdio MCP. It searches bounded paired-input, word rewiring, control phase,
frontier and shared-material tactics. It admits a patch only if the graph and
raw-source checks both prove all outputs and their receipts bind the exact
original G1/R2 and patch bytes. The result contains the selected tactic and
time to the first verified patch. A later timeout leaves any earlier proved
patch eligible. If a broad frontier patch is still best after a shared-material
timeout, unused budget can fund a longer attempt in that same finite library.

After accepting a cost-two patch, the guided solve can run a bounded
unit-cost search over the original G1/R2 sources. The search models every
named site, a single imported old driver or constant, and every signed
fanout. It uses fresh counterexamples to constrain the model. An
unsatisfiable query bounds the incumbent from below and ends the portfolio
early. The result records the original source hashes and assignments under
`optimality`. If the audit reaches its deadline, the portfolio continues
with its remaining budget.

On macOS with three independent diagnostic workers and a 160-second per-case
cap, the 14 original ECO2021 cases all proved, with total source cost 153.
Measured per-case times summed to 493.488 seconds. The slowest case took
86.562 seconds. In the initial diagnostic without the larger retry, test02
returned a cost-39 frontier patch. With the retry it returned cost 2. The older
single-vCPU Debian sparse portfolio also proved 14 patches of total cost 153
at `b14f4b3`, in 1,525.472 summed workflow seconds with the contest budget.
At `a7afd49`, guided ECO also proved all 14 cases on a single-vCPU Debian
guest in 894.072 summed workflow seconds. The total cost remained 153.
The sparse and guided Debian runs used the same original files, EDA binaries
and 3,600-second case limit. Guided solve uses an internal cap of 1,800 seconds.
The runs took place at different times. The earlier native cost of 154 decreased
by one because test13 moved from 39 to 38.

For `test14`, an additional bounded source-only SAT probe allowed a repair
site to keep, invert, or force its old value in each control context.
The 24 emitted alternatives passed whole-source equivalence and scored
between 52 and 58. The best proved patch still costs 51. A separate SAT
enumeration found that the incumbent's fixed phase functions over its four
active raw control inputs require at least six binary nodes with free
inversions. This bound applies to the given phase functions and input
basis. Other physical targets or original-signal imports can change the
search space.

## FunctionalECO executable comparison on ICCAD2021 A

The current `main` of the public [FunctionalECO repository](https://github.com/JerryFlyTiger/FunctionalECO/tree/0210fde0bf277e7a9aba882704d5f5be9a89803a)
was pinned at `0210fde`. The reference engine ran its default serial
portfolio with a 3,600-second case cap. Its G1/R2 inputs matched the original
NetX corpus byte for byte except for case-insensitive spelling of a Verilog
primitive in one file. The reference engine consumes G1/R2 and NetX receives
the contest G1/R1/R2 triple.

Fresh all-output checks against the original G1/R2 proved all 42 artifacts
from three 14-case runs. The reference engine's patch cost totaled 431.
The NetX single-vCPU guided portfolio at `a7afd49` and the macOS guided
diagnostic each totaled 153. NetX cost was lower on ten cases and equal on four.
The score using the best observed cost across these arms as each case's
numerator is 14.00 for each NetX arm and 8.39 for FunctionalECO.
The runs used separately measured environments, so the comparison covers
verified patch quality.

The `ec3a3e7` single-vCPU Debian rerun independently proved all 14 exported
patches against the original G1/R2 in 887.580 summed workflow seconds. Source
and patch hashes were checked against the artifact and proof receipts.
The total remained 153. Against the same FunctionalECO artifacts, ten cases
were lower and four tied.

The guided portfolio now probes the cost-1 primary-input library for up to
eight seconds before the broader stages. A patch still needs both complete
equivalence checks before the portfolio returns it. In the `e9f3e08` Debian
run, all 14 final patches passed independent raw-source checks at the same
per-case costs as `ec3a3e7`. Summed workflow time was 837.831 seconds, compared
with 887.580 seconds in the earlier single-vCPU run. With the same source and
EDA executable hashes, `test04` went from 15.767 to 2.052 seconds and `test05`
went from 61.646 to 2.020 seconds. These two cases each proved a cost-1 patch.

Word rewiring can refine an almost-correct priority remapping by reusing
already imported primary inputs. The bounded SAT search keeps the input
permutation and sampled output phases fixed. It offers copies and complements
of those raw inputs and immediate gate fanins, including unary branches that
need to keep reading an old driver. Every completion is applied to the
original graph, and counterexamples constrain the next completion. Graph and
independent raw-source equivalence are still required for patch admission.

The verified Agent `test13` result motivated this search. The production
search receives only G1/R1/R2. At `5cff725`, the guided application and stdio
MCP produced the same cost-37 patch, with a different hash from the earlier
Agent submission. The MCP proposal, staging and combine took 6.520 seconds,
followed by independent raw-source verification of the exported bytes.

The single-vCPU Debian run at `5cff725` proved all 14 patches in 828.081
summed workflow seconds. Its total cost was 152, with `test13` reduced from
38 to 37 and the other per-case costs preserved. Fresh independent checks
verified the actual exported bytes against original G1/R2. The public
FunctionalECO comparison remains 431 on those inputs. The current per-case
manifest records the reverse and ECO solver revisions separately.

The follow-up at `a7169a7` limits shared-material search to costs below a
proved incumbent, skips unused source and gate slots, and reduces stage
slices as the limit tightens. On the same input bytes, single vCPU, toolchain
and case limit, the full run completed in 817.107 summed workflow seconds.
All 14 patch hashes matched `5cff725`, and independent verification reran on
all 14. Cumulative tactic time through the first proof at the final cost
fell from 232.254 to 165.245 seconds for `test09` and from 161.399 to
107.446 seconds for `test10`. End-to-end times were 232.919 to 218.954 and
162.055 to 163.703 seconds, respectively. A separate stdio MCP trial on
`test02` proved the same cost-two artifact. Its three subsequent
shared-material attempts each searched only cost-one patches.

Under the case-number alignment described above, these NetX costs are lower
in 11 cases and tie in three against the lower of the thesis results with
`runeco` and the published per-case contest best. The table-based comparison
uses the stated competition corpus and numeric order. Artifact-based ranking
against those finalists requires their original submissions and input hashes.

The normalization can also be checked independently of numeric case order.
Assuming the reported table covers the same 14 cases and patch-cost
definition, set each pair's numerator to its smaller cost and use exact
rational dynamic programming to minimize the NetX score minus the reference
score over all one-to-one alignments. At `5cff725` the minimum margin is
**1.907488** points over the reported per-case contest virtual best.
It remains **1.329616** points over a stricter reference that takes the lower
of each contest virtual-best cost and the thesis result with its published
`runeco` improvements. The calculation uses published table values and
NetX's independently verified costs. It leaves the exact finalist artifacts
and corpus identity as separate evidence requirements.

If one row on each side is left unmatched, the lower bounds over all partial
one-to-one alignments remain positive: **0.912982** points over the contest
virtual best and **0.335430** over the combined reference. The minimum can
be negative with two omitted rows. This measures sensitivity to a single
unresolved case while retaining the shared-corpus and scoring assumptions
for the matched cases.

~~~sh
python -m benchmarks.eco_alignment
~~~

### Recovered organizer Beta results

The primary Beta PDF published on September 1, 2021 lists per-case patch sizes
and runtimes for ten cases. The August 5 and October 27 contest-page snapshots
list the same ZIP names and July 14 update date for cases 1 through 5. The first
page lists five public cases. The later page gives September 3 as the last
update for cases 6 through 8 and September 22 for the hidden archive.
The comparison uses the five documented public case numbers. The archive
index did not expose historical ZIP snapshots for comparing the Beta
evaluator input bytes directly. The separate Top X announcement lists seven
qualifying teams for Problem A and provides no per-case costs.
[Primary archives, dates and ZIP crosswalk](literature/iccad2021-a-beta.json)

The replay checks that the five current organizer ZIPs contain the exact
G1/R1/R2 files in the proof manifest. It freshly checks each published NetX
patch against raw G1/R2 and applies the organizer's patch-cost formula.
NetX has lower cost on four cases and ties on one, with total cost **18
versus 213** for the Beta per-case rank-one entries. Pairwise normalization
gives **5 versus 70937/39120** on the five rows. Scoring assumes that the
historical evaluator used the public versions documented by the two pages
and the published cost formula. The table reports anonymous per-case entries.
The official winners page gives the final placements.
[Comparison and independent proof hashes](eco-beta-results.json) · [Official winners](https://www.iccad-contest.org/2021/Winners.html)

~~~sh
python -m benchmarks.eco_beta_scores --out eco-beta-readback.json
~~~

The organizer also links separate videos for the three 2021 A finalists.
A review of 140 periodic and scene-change frames recovered the second-place
team's input and output cut-matching approach and the third-place team's
two SAT sweeps, structural targets and patch minimization. The reviewed
frames provided no final per-case score table, input hashes or submission
artifacts. The historical comparison still rests on the published tables
and the organizer's documented case versions.
[Finalist video audit](literature/iccad2021-a-finalist-videos.json) ·
[Organizer's videos and placements](https://www.iccad-contest.org/2021/Winners.html)

## Installed ICCAD command verification

The initial installed-wheel run on single-vCPU Debian verified 14 ECO
outputs and 29 reverse outputs. Those 43 outputs matched the separately
verified contest artifacts. On reverse `test22`, the arithmetic
fallback rejected a truncated Yosys JSON file.

The frontend now validates each temporary JSON file independently, drops
source coordinates before writing it, releases the first JSON before the
second lowering step, and re-elaborates the same closed input in place of
retaining an RTLIL copy. The fixed wheel reproduced the published cost-25
`test22` RTL in 199.289 seconds on the original single-vCPU guest
configuration. [Installed-wheel repair and proof binding](contest-entry-test22-repair.json)

The corrected wheel at `f4813db` reproduced all 30
published reverse artifacts on one Debian ARM64 vCPU in
1,402.157 cumulative command seconds. The outputs keep the original
ordered port contracts, satisfy the contest reduction threshold, and total
cost 492. All 14 ECO outputs independently passed the raw G1/R2 check,
matched the published patch bytes and totaled cost 152 in 813.742 command
seconds.
The receipt records source and artifact hashes, per-case wall times and the
wheel and toolchain fingerprints. Command time excludes the guest's separate
proof and scoring steps.
[Installed command results](installed-iccad-results.json),
[guest runner](../../benchmarks/reproduction/installed_iccad_guest.py)

The successor wheel at `830c451` passed all 30 PA-30 cases on the same
single-vCPU Debian platform and toolchain in 1,372.803 cumulative command
seconds. Twenty-nine files matched the preceding verified wheel. The
remaining output, `test07`, matched the independently proved cost-five RTL.
The total typed source cost was **491**, compared with **498** for the
released RTLREX artifacts. NetX had lower cost on four cases and tied on
26. Every output retained the original ordered, typed port contract and
passed the contest reduction threshold.
[PA-30 installed-command readback](installed-pa30-low-slice-results.json)

Section 4 awards 100 times the minimum qualifying cost divided by the
entry's cost on each case. With NetX and RTLREX as the two entries,
the verified 30-case replay yields **3000** for NetX and **2951.880752**
for RTLREX. The auditor preserves the exact rational scores. NetX matched
or improved the RTLREX cost on every case, so any common positive
per-case minimum preserves their ordering.
[ICCAD 2022 Problem A, §4](https://drive.google.com/file/d/1ekiGoxdkFOyd_NDKRZKdj99foT7Q7aUt/view)

The same replay can be compared with earlier published cost tables on
their available cases. The audit aligns these tables by the published case
labels and scores each row with the two-entry minimum for that row.

| Published comparison | Available cases | NetX lower-cost cases | NetX points | Reference points |
| --- | ---: | ---: | ---: | ---: |
| Hybrid-DATE | 23 | 8 | 2300 | 1971.692510 |
| WolFEx default | 26 | 7 | 2600 | 2413.004741 |
| Reported best contest costs | 16 | 8 | 1600 | 1241.069329 |

All other available costs tied. The original tables report the Hybrid-DATE
costs, WolFEx default costs and the available best contest costs.
[RTLREX Table V](https://arxiv.org/html/2611.10798v1#S4.T5) · [WolFEx Table II](https://wwfug.github.io/files/ICCAD23_WolFex.pdf#page=8)

~~~sh
python -m benchmarks.pa30_published_scores installed-readback.json
~~~

The same `830c451` wheel passed all 14 ICCAD2021 A cases in 797.037
cumulative command seconds. Every emitted patch passed a fresh independent
equivalence check against original G1/R2. Four patch hashes changed from
the preceding release, on `test02`, `test08`, `test09`, and `test10`.
All per-case costs matched the preceding release. NetX totaled **152**
against **431** for the published FunctionalECO outputs, with 10 lower-cost
cases and four ties. [ECO installed-command readback](installed-eco-cone-pruning-results.json)

Run either installed command against the archived cases from the repository
checkout. The auditor stages only the original inputs, checks the emitted
Verilog and records command time before verification. It checks ECO patches
against raw G1 and R2. It binds byte-identical reverse RTL to the published
proof and can freshly reprove it with `--reprove`.

~~~sh
python -m benchmarks.installed_contest --suite reverse \
  --executable .venv/bin/netx-iccad22 --case test01 --reprove
python -m benchmarks.installed_contest --suite eco2021 \
  --executable .venv/bin/eco --case test04
~~~

Omit `--case` to run the complete selected track.

The installed-wheel guest emits an ordered preflight, case events and terminal
summary. The host grader checks the log against its frozen plan and reports a
track comparison after every case in that track passes. It checks the input
hashes and case order, binds byte-identical reverse outputs to their published
proofs, checks changed RTL independently, and replays raw-source equivalence
for every ECO patch. A full report requires the successful guest terminator.
The `830c451` freeze includes the exact compressed transcript and plan
needed to replay both complete tracks.
[Guest log](artifacts/installed-830c451/guest.log.gz) · [Plan](artifacts/installed-830c451/plan.json)

~~~sh
python -m benchmarks.installed_contest_audit \
  --log docs/framework/artifacts/installed-830c451/guest.log.gz \
  --plan docs/framework/artifacts/installed-830c451/plan.json \
  --out installed-readback.json
~~~

## ECO lower bounds on original inputs

The published NetX costs are optimal on seven cases under the ICCAD2021 A cost
and cut semantics. The minimum is one on `test04` and `test05`, two on
`test02`, `test06` and `test07`, three on `test01`, and four on `test08`.
Each upper bound comes from a published patch independently proved equivalent
after application to raw G1. [Published patches and proof receipts](public-contest-results.json)

In a flat, acyclic, single-driver patch, a primitive with `k` inputs and
its driven wire together cost `k - 1`.
An imported wire or a distinct literal contributes one. A patch that changes
a wire needs at least one such leaf. At cost zero the model evaluates G1
unchanged. At cost one each replacement is a shared leaf or its complement.
At cost two there can be two leaves and unary gates, or one leaf and a single
binary gate. Any Boolean function of one leaf is a constant or a signed copy,
so two old or constant roots cover both possibilities. At cost three, the
model also admits three unary roots or two donors feeding a shared binary
function. The binary function ranges over all 16 truth tables. These
templates cover the legal patches at the tested cost caps.
[ICCAD 2021 problem statement](https://drive.google.com/file/d/1TnLgtNXpMiZfAbxwWvJv3TIiP-d6PZho/view)

At cost four, the audit allows four signed leaves, three leaves with one
essential binary root, or two leaves with up to two essential roots.
The last family can represent any two Boolean functions of those two
leaves, including functions originally built by cascading gates. The
encoding also permits a third imported old driver to depend on a repair
fed by the first two leaves, subject to acyclicity.

The audit builds the circuits with the Yosys raw-source frontend and preserves
directed aliases as separate cut points. Every original named bit is
available. An old donor reads repaired fanins and can depend on earlier roots
in a topological order. The SAT query requires every public output to match
R2 on fixed original-input samples. Any correct patch must pass those samples.
CaDiCaL and Glucose independently found the queries unsatisfiable.
The unrestricted lower bound on `test09` is three. Its cost-two query used
88 input assignments and allowed rectification at all 251 original named
bits. The archived unrestricted bounds are five on `test11` and `test12`, four on
`test13` and `test14`, three on `test03`, and two on `test10`. The `test03`
query covers every `clk`, `oe`, and `op` combination. The `test14` query
covers all 32 shift amounts across its 43 original-input assignments.
[Input samples, solver results and CNF hashes](eco-unit-cost-lower-bounds.json)

~~~sh
python -m benchmarks.eco_unit_lower_bound --out eco-lower-bound-readback.json
~~~

### Complete five-unit bounds for test11 and test12

The wider raw-source audit partitions programs by the number of old
drivers imported. The first partition admits zero or one import. Unary
operations have zero net cost, and any function of one old value reduces
to a literal or a signed copy. For two imports, each distinct essential
two-input function can be implemented directly using one gate and either
output polarity. Partitions with more imports allow cascaded binary
gates within the shared cost cap. Constants, original imports, shared
gates and dependencies through repaired original drivers all contribute
to the same model.

At cost five, all five import partitions excluded solutions on each of
test11 and test12. Every partition admits all 130 original named bits
as repair sites, with no additional cut-count limit. Kissat and CaDiCaL
independently returned UNSAT using 25 inputs for test11 and 30 for
test12. The ten DIMACS hashes matched between Linux and macOS, where
both solvers replayed all ten checks. Fresh raw G1/R2 CEC proved the
released patches at costs 11 and 16. The resulting unrestricted lower
bound is **6** on each case.

Two additional test10 probes with at most three cuts excluded the exact
six-unit families with six old drivers and no binary root, or two old
drivers and four binary roots. Both use the 248 verified inputs and all
251 original sites. These two verdicts cover their stated material and
cut scopes.

[Original-source hashes, complete import partitions and solver receipts](eco-material-bound-results.json)

~~~sh
for case in test11 test12; do
  for imports in 1 2 3 4 5; do
    timeout 3600 python -m benchmarks.eco_material_bound --case "$case" \
      --cost 5 --imports "$imports" --out "results/$case-i$imports"
  done
done
~~~

### Material-cost proofs through CLI and MCP

`prove_eco_bound` uses the same query builder as the offline audit. It
binds the exact G1 and R2 snapshots to the evidence record, retains the
ordered input bank, and reports the SAT dimensions and DIMACS fingerprint
of each partition. A satisfiable sample query can add an input from the
whole-output symbolic miter. A lower bound requires UNSAT for every import
partition. The operation leaves the staged ECO state intact.

On macOS, the CLI replayed all five `test11` partitions in 97.271 seconds
and stdio MCP replayed all five `test12` partitions in 17.981 seconds. Every
query matched the published DIMACS fingerprint and established a lower
bound of 6 after all five partitions completed.

The fixed-bank mode uses a budgeted native solver for each DIMACS query.
On Linux, the CLI replayed the five `test12` cost-five partitions with
Kissat 4.0.4 in 42.464 seconds and stdio MCP replayed them with CaDiCaL 3
in 39.841 seconds. Both matched all five published DIMACS fingerprints and
established a lower bound of 6. A satisfiable fixed-bank query is reported
as `unknown`.

For `test14`, Linux Kissat excluded all four cost-four import partitions
with 60 original input assignments, all 494 named sites and unrestricted
cut count. Linux CaDiCaL 3 and the macOS CLI independently solved all four
matching DIMACS queries. The CLI took 701.727 seconds. The verified interval
on the original G1/R2 is 5 to 51.

The next audit raised the whole-design lower bound on `test12` to 7.
Linux Kissat and CaDiCaL 3 each excluded all six import partitions through
cost six using the same 30 inputs and all 130 original named sites without a
cut-count cap. Their six SAT times summed to 3,110.311 and 2,921.972 seconds,
respectively. macOS rebuilt all six exact DIMACS queries and rechecked the
cost-16 incumbent against raw G1/R2.
The complete CLI replay with CaDiCaL 1.9.5 rebuilt the six exact queries,
excluded five partitions and reached its SAT refinement limit on the
six-import partition after 1,978.572 seconds overall. Its recorded result
is `unknown`. The fixed-bank CLI replay using CaDiCaL 3 subsequently
excluded all six partitions in 2,898.948 seconds within the 3,600-second
case cap. All six DIMACS fingerprints match both standalone solver audits,
and the CLI evidence establishes the complete lower bound of 7.
[Input banks, source hashes and replay results](eco-material-bound-entrypoint-results.json)

~~~sh
jq '.entrypoint_replays[] | select(.case == "test12") | .samples' \
  docs/framework/eco-material-bound-entrypoint-results.json > test12-inputs.json
for imports in 1 2 3 4 5 6; do
  timeout 3600 python -m benchmarks.eco_material_bound --case test12 \
    --cost 6 --imports "$imports" --sample-bank test12-inputs.json \
    --out "results/test12-c6-i$imports"
done
~~~

### Fixed two-cut minimum on test03

The original G1/R2 determine both repair values uniquely on 32 inputs
that enumerate `clk`, `b[1:0]` and `b[7:6]` while holding the other inputs
fixed. Projecting every named G1 driver onto those inputs gives seven
nonconstant signed donor classes in each acyclic cut order. Exhaustive
donor-subset checks require five imports, and each output requires a
different gate result. The cost-ten search therefore covers two through
five binary gates for each of the two cut orders. The SAT queries admit
shared gates and relax the early-output restrictions after the donor
subset checks.

macOS CaDiCaL and Linux Kissat excluded all eight cost-ten queries and
matched every DIMACS fingerprint. Both independently verified the released
cost-11 patch and a new six-gate witness against the original G1/R2.
The minimum is 11 for repairs confined to `b[0]` and `b[1]`.
[Source hashes, donor tables and solver receipts](eco-fixed-mux-bound-test03.json)

~~~sh
python -m benchmarks.eco_fixed_mux_bound --solver Cadical300 --out test03-cadical.json
python -m benchmarks.eco_fixed_mux_bound --solver Kissat404 --out test03-kissat.json
~~~

### Fixed control and sign functions on test14

A separate synthesis audit preserved the released repair sites and the
truth functions at five control and sign roots. It used all 32 assignments
of four shift-control bits and the input sign bit. The basis has 15
distinct original donor functions up to polarity, with stable old
fanins and the retained `shiftCnt[1]` import charged. CaDiCaL excluded
all material budgets through 12 for these functions. A 13-unit cone
reproduced a cost-51 whole patch that passed both graph and independent raw
G1/R2 equivalence. This lower bound concerns the selected functions and
donor basis. Other repair sites or root functions remain separate search spaces.
[Fixed-cone SAT queries and proof receipt](eco-control-basis-bound-test14.json)

~~~sh
for slots in 5 6 7 8 9 10 11; do
  python -m benchmarks.eco_control_basis_bound --cost 12 --slots "$slots" \
    --out "results/test14-control-$slots"
done
python -m benchmarks.eco_control_basis_bound --cost 13 --slots 8 \
  --out results/test14-control-witness
~~~

### Input-phase alternative on test14

The alternative complements all 32 data inputs and retains four
old-driver XOR repairs. The control cone depends on the same five-bit
basis. Its original donor signatures are evaluated after the retained
sign inversion, and donor drivers with incoming paths from the variable
cuts are excluded. The all-output raw-source check verifies the fixed
input-frontier truth tables.

The model charges 39 material units outside the control cone, counting
the shared sign input once. macOS CaDiCaL and Linux Kissat reproduced all
six DIMACS queries and excluded a 12-unit cone for every binary-slot
count from five through ten. A 13-unit cone produced a cost-52 patch and
its exact RTL passed raw G1/R2 verification on both hosts. The minimum
cost of 52 applies to this fixed input frontier and its chosen control
functions. The released output-frontier patch costs 51.
[Input-frontier queries and source-bound patch proof](eco-control-basis-bound-test14.json)

~~~sh
for slots in 5 6 7 8 9 10; do
  timeout 1200 python -m benchmarks.eco_control_basis_bound \
    --frontier inputs --solver Kissat404 --cost 12 --slots "$slots" \
    --out "results/test14-inputs-$slots"
done
python -m benchmarks.eco_control_basis_bound --frontier inputs --cost 13 \
  --slots 8 --out results/test14-inputs-witness
~~~

For the unrestricted cost-five search, Kissat and the CaDiCaL CLI replay
excluded the partitions with zero or one import and with two imports.
Both use all 494 original named sites, the archived 60 assignments and
unrestricted cut count. A complete cost-five bound requires the three
remaining import partitions.
[Unrestricted partition receipts](eco-material-bound-entrypoint-results.json)

### Removing repair points from the released ECO patches

Across all 14 original ICCAD2021 A cases, no nonempty subset of the released
repair points yielded a cheaper equivalent patch when the retained cuts kept
their existing patch functions. The audit keeps old source drivers distinct
from rewritten fanouts, including at primary inputs and directed aliases.
It drops unused patch logic and charges the surviving imports, constants and
gate fanins according to the published patch cost formula. All 14 full
projections first passed fresh raw-source equivalence at their original cost.

CaDiCaL left 64 cheaper subsets after simulation constraints on 1,736
case-input assignments. Raw G1/R2 composition and ABC CEC refuted all 64
subsets, with 56 on `test08`, two on `test09`, and six on `test10`. Kissat
independently confirmed that the blocked queries have no further models.
The source, artifact, CNF, and candidate fingerprints matched on macOS and
Linux. This bound covers concurrent changes to any number of existing cuts.
Changing a retained cut's logic or introducing another original cut point
opens a different search. [Original-source receipt](eco-cut-projection-results.json)

~~~sh
python -m benchmarks.eco_cut_projection --check-published --out eco-projection-readback
~~~

An opt-in `improve_patch` tactic now tries one replacement site after
dropping incumbent cuts. In its stdio MCP regression it moved a seven-cost
output rewrite three gates upstream and exported the one-cost patch. The
unchanged second public output prevented moving the cut onto the primary
input. Both the graph proof and the independent raw G1/R2 proof matched the
exported bytes.

A bounded original-case pilot on `test03` and `test08` through `test14`
kept the incumbent costs. It scanned up to 128 sites per removed subset with
256 SAT queries and 20 seconds per case. The `test09` runs consumed the SAT
query cap on both hosts. The Linux `test14` run reached its time limit.
All remaining runs exhausted their configured subsets and sites.

### Single-event resynthesis on test11 and test12

Exhaustive simulation of all 524,288 original input assignments found the
same five residual output bits in both cases. They differ only at
`sel_prim = 0` on `test11` and `sel_prim = 262144` on `test12`.
The `test12` baseline retains the input inversion and the existing
`prim_out[29]` correction at cost 6.

The replay allows any remaining named cut site to take a constant, a
signed original driver, or one binary Boolean function of two signed
original drivers. It keeps candidates whose local value matches the
baseline for every other input. The query models all public outputs at
the exceptional input and counts shared imports and gates once. The
solver blocks structural dependency cycles before considering a model
for verification.

CaDiCaL and Kissat excluded cost through 10 on `test11` and through 15
on `test12` within this family. Both upper-bound controls passed a fresh
all-output proof on the original G1 and R2. This establishes costs 11 and
16 for the enumerated family. Patches that change local values outside
the exceptional input or use deeper per-cut functions remain outside this
bound.
[Source hashes and solver receipts](eco-single-event-bounds.json)

~~~sh
python -m benchmarks.eco_event_guard_bound --case test11
python -m benchmarks.eco_event_guard_bound --case test12
~~~

### Cost-three search for test09

Five additional scalar signed-copy repairs of cost three used five, six,
seven, eight or nine cut sites. Each failed a fresh equivalence check on
the original G1/R2 bytes. Raw-source simulation independently checked 56
new distinct original-input counterexamples, extending the bank from 152 to
208. The stronger bank leaves the unrestricted cost-three question open.
[Five exact candidates and their witnesses](eco-test09-witnesses-208.json)

~~~sh
python -m benchmarks.eco_counterexample_replay --receipt docs/framework/eco-test09-witnesses-208.json
~~~

Six later cost-three programs used 11 to 30 cuts. Both the constant-root and
signal-root partitions contributed three programs. Fresh equivalence checks
refuted all six on original G1/R2. Seventy additional distinct original-input
assignments reproduce the mismatches and extend the bank to 278. The same
replay independently proved the cost-four incumbent. The unrestricted
cost-three lower-bound search remains open.
[Six exact candidates and their witnesses](eco-test09-witnesses-278.json)

~~~sh
python -m benchmarks.eco_counterexample_replay --receipt docs/framework/eco-test09-witnesses-278.json
~~~

The 278 assignments also exclude all signed-copy patches with at most
three material roots drawn only from the 28 original primary-input bits
or literals. The two encodings use the raw G1/R2 files and permit every
cut count across the 251 named repair sites. CaDiCaL and Glucose proved
both queries unsatisfiable. A cost-three signed-copy repair, if one
exists, therefore requires an original internal donor.
[Source hashes, DIMACS hashes and solver results](eco-test09-pi-donor-results.json)

~~~sh
python -m benchmarks.eco_pi_donor_bound --encoding direct
python -m benchmarks.eco_pi_donor_bound --encoding general
~~~

A CaDiCaL query over the same 278 assignments excluded the signed-copy
family using one original internal donor, one primary-input bit, and one
literal. It allowed all 251 named sites with five or more cuts and no upper
cap. PI and literal roots have no repair dependencies, so they precede the
single internal root. An unreachable cut can be removed from an acyclic
solution. The solver used the compact circuit after a SAT miter proved
preservation of all 251 named old drivers with independent cut values.
The compact query finished in 2,076.627 seconds. On the uncompressed
original G1/R2 graph, Kissat and CaDiCaL both returned UNSAT on the same
DIMACS query with 278 assignments and unrestricted cut count. Their
solve times were 1,094.732 and 1,889.506 seconds, respectively.
[Compact and independent raw-source receipts](eco-test09-internal-literal-results.json)

~~~sh
timeout 3600 python -m benchmarks.eco_internal_literal_bound --solver Kissat404
timeout 3600 python -m benchmarks.eco_internal_literal_bound --solver Cadical300
~~~

For the signed-copy family with one internal old driver and two distinct
PI donors, the 378 unordered pairs are divided into six groups of 63.
All six compact queries returned UNSAT, covering all 378 pairs with 278
verified assignments, 251 named sites, at least five cuts and no upper
cut cap. The new replay rebuilt all six DIMACS streams byte for byte
from the organizer netlists and the checked-in witness bank. It checks
that compaction preserves each named driver when all named fanouts
take independent values. The checked-in command also solved the group 3
query afresh in 1,225.253 seconds.

Kissat returned UNSAT on all six uncompressed original G1/R2 queries.
CaDiCaL independently solved the identical group 3 query. A source
readback regenerated all six archived DIMACS digests and verified that
the partitions cover each of the 378 pairs exactly once.
[Source hashes, partition coverage, and solver receipts](eco-test09-pi-pair-group3-results.json)

~~~sh
timeout 3600 python -m benchmarks.eco_compact_pi_pair_bound --group 3
for group in 0 1 2 3 4 5; do
  timeout 3600 python -m benchmarks.eco_internal_literal_bound \
    --pi-pair-group "$group" --solver Kissat404
done
~~~

The exact-five audit uses the uncompressed original G1/R2 graph and
the same 278 assignments. It checks patches with five named repair sites,
three distinct and used signed-copy roots, and at least one internal
donor. The five sites use their roots with multiplicities of either
two, two and one, or three, one and one. Splitting each by whether it
uses a literal yields four disjoint queries. The previous all-cut PI
bound excludes solutions whose roots are all PI bits or literals.
The command records the sampled DIMACS hash. A satisfiable query
requires a fresh raw-source artifact proof before any patch can be
admitted.

~~~sh
for roots in constant signals; do
  for distribution in balanced triple; do
    timeout 3600 python -m benchmarks.eco_exact_five_bound \
      --roots "$roots" --distribution "$distribution" --solver Kissat404
  done
done
~~~

For ICCAD2021 A `test09`, cost four is minimal among patches that rectify
at most three sites. The audit considers all 251 original named bits as
possible targets and donors. Both cost-three families are unsatisfiable at
two cuts. At three cuts, the essential binary family is also unsatisfiable
in CaDiCaL and Kissat. The published cost-four patch rectifies two sites and
passed a fresh original G1/R2 equivalence check.
[Assignments, source hashes and both solver results](eco-cut-cap-test09.json)

The signed-copy and constant family at exactly three cuts is excluded by
enumeration. The replay packs all eight cut-value tuples for each of 66
original-input assignments and evaluates 2,604,125 triples. For a triple
to pass, each original-input assignment must have a cut-value tuple that
matches every R2 output. 947,875 triples pass when their cut values are
unconstrained. For each passing triple, the replay tests signed outputs of
every original named driver and a signed zero. It joins the three donors'
per-assignment masks and checks the dependencies they acquire through
repaired fanins. No triple has a consistent acyclic combination of donors.
An independent Python check of the 947,875 surviving topologies found
the same exclusion. The first 48 assignments still admit 251 topologies
with signed donors, which serves as a positive control for the replay.
Any cost-three repair therefore requires at least four cuts.
[Samples, raw-source hashes and enumeration counts](eco-signed-three-cut-test09.json)

~~~sh
python -m benchmarks.eco_cut_cap --out eco-cut-cap-readback.json
python -m benchmarks.eco_cut_cap --max-cuts 3 --out eco-binary-three-cut-readback.json
python -m benchmarks.eco_signed_cut_bound --out eco-signed-three-cut-readback.json
~~~

The four-site audit extends the signed-family exclusion to all **161,455,750**
four-site combinations. For each topology it evaluates all 16 forced
cut-value tuples on the same 66 original input assignments. Four cuts using
only three signed imports must share a driver at two or more cuts. The replay
intersects the matching tuples for such a pair and the remaining cuts, then
checks old-driver dependencies for cycles. The positive control admits six
topologies using 48 assignments and both incumbent sites. With all 66
assignments, the unfused original graph agrees with the compact replay on
that partition. A separate SAT miter compares every named old driver with
all named fanouts allowed to vary independently. The audit also checks
that both graphs have the same named fanins at each of those drivers.

Separate SAT queries exclude the essential binary family at four cuts if
the patch retains at least one of `n_1769` and `n_1716`, the two sites used
by the verified cost-four patch. A positive copy of its site's own old
driver is a removable tap, so a four-site cost-three repair cannot contain
one given the three-site lower bound. In the region that moves both
incumbent sites, CaDiCaL also excludes the XOR/XNOR root. The remaining
four signed two-input AND truth tables were checked on 94 distinct original
input assignments. CaDiCaL excluded each table on the compact circuit.
Kissat independently excluded each one on the uncompacted original circuit.
The four raw queries each contain 160,538 variables and 789,818 clauses.
With both cost-three families excluded, the verified cost-four patch is
optimal among repairs using at most four cuts.
[Counts, query hashes and bounded scope](eco-four-cut-test09.json) ·
[Refinement assignments](eco-four-cut-test09-refinement-samples.json)

~~~sh
python -m benchmarks.eco_four_cut_bound --jobs 6 --out eco-four-cut-readback.json
~~~

The same 94 assignments also exclude the essential binary cost-three
family over every remaining cut topology. This query admits five or more
cuts at the 251 original named bits and has no upper cut cap. It omits
positive copies of their own old drivers because those taps can be removed.
Kissat returned UNSAT on the raw original circuit. Together with the
original-source donor exclusions, any remaining cost-three repair must
use at least five cuts and copy at least two distinct original internal
old drivers, each in either polarity. The verified cost-four incumbent
and unrestricted lower bound of three leave those donor configurations
to resolve.
[Unbounded binary query receipt](eco-test09-remaining-cuts.json)

~~~sh
python -m benchmarks.eco_remaining_cuts --out eco-remaining-cut-readback.json
~~~

The remaining signed-copy search partitions by the first internal donor.
A literal or PI root can precede the internal roots because it has no
repair dependencies. Adjacent internal roots with no repaired-graph
dependency can swap places. Ordering those roots by original bit ID
removes duplicate programs while retaining an acyclic order for each
patch. The query allows all 251 named cut sites and uses the 278 verified
assignments. Its compaction miter proves each named driver under
independent values at the original named fanouts.

The earlier CaDiCaL search excluded groups 0 and 1 of the literal
family, covering 55 possible first internal donors. Its other six
literal groups and eight three-internal groups hit the 3,600-second
limit. With the canonical order, Kissat also excluded 14 individual
first donors in the three-internal family and one in the literal family.
These exclusions leave other donor partitions open. All six prior
PI-pair queries reproduced the archived DIMACS digests after sharing
the query builder.

[Partition scope, original-source hashes and exact query digests](eco-test09-internal-donor-results.json)

~~~sh
timeout 3600 python -m benchmarks.eco_compact_internal_bound \
  --family internal --group 0 --groups 223 --solver Kissat404
~~~

The unary search now also tests a repaired-output-cone constraint. A
minimum-cut acyclic solution has every selected live signal in a public
output cone. An unreachable live cut can be removed because the reachable
part of the repaired circuit has no edge to it. The check separates an
original driver from its live replacement. A donor can read earlier
repairs through its original gate inputs. The SAT reachability equations
matched explicit graph traversal on 604 small acyclic root and cut
configurations. Of those, 128 had every selected cut in the output cone.

The resulting search produced four cost-three candidates with five, five,
eleven and eight cuts. Independent raw G1/R2 equivalence checking refuted
all four. A further 39 distinct original inputs were extracted with the
initial 113 assignments blocked. The replay checks the four Verilog hashes,
reproves each mismatch, and resimulates the named mismatching output bit
on the original composition for all 39 new inputs. The same replay verifies
the cost-four incumbent. The unrestricted unary family remains open.
[Candidate Verilog and original-input witnesses](eco-test09-observable-counterexamples.json)

~~~sh
python -m benchmarks.eco_counterexample_replay --out eco-counterexample-readback.json
~~~

## Same-environment ECO runtime

NetX at `400a373` and [FunctionalECO at `0210fde`](https://github.com/JerryFlyTiger/FunctionalECO/tree/0210fde0bf277e7a9aba882704d5f5be9a89803a)
ran on one Debian ARM64 vCPU with a 3,600-second per-case limit and the same
ABC binary. The harness alternated solver order by case. NetX used its public
guided solver with G1, R1 and R2. FunctionalECO used its built-in serial mode
with G1 and R2. All 28 reference-input hashes match the contest copies after
normalizing uppercase primitive keywords in the two `test01` files.

The recorded wall time includes process startup, solver-native verification
and final output. For NetX it also includes the application evidence export.
Outside that timed interval, each emitted patch was checked
against original G1 and R2 by the raw-source verifier and checked with the
unchanged FunctionalECO evaluator. The evaluator's cost was independently
recomputed from the patch bytes. The
[per-case receipt](eco-paired-native-results.json) includes those bytes,
input and toolchain hashes, both check results, and solver wall times.

| Solver | Verified cases | Total patch cost | Solver wall time |
| --- | ---: | ---: | ---: |
| NetX | 14/14 | 152 | 850.403 s |
| FunctionalECO | 14/14 | 431 | 41.732 s |

NetX reduced total patch cost by 64.7%, with 10 lower-cost cases and four
ties. FunctionalECO finished sooner in every case and used 4.9% of NetX's
summed solver time. NetX reproduced all 14 published patch hashes.
FunctionalECO reproduced all 14 earlier costs and emitted different patch
bytes for `test06` and `test13`. Both new patches passed the same checks.

~~~sh
python -m benchmarks.paired_eco --score-only
python -m benchmarks.paired_eco
~~~

The first command checks all 42 original sources against the nine organizer
archives and rechecks patch costs and receipt consistency.
The second also repeats every whole-netlist proof against the original
sources. Use the same Yosys and ABC versions for identical toolchain coverage.

The [measured driver](../../benchmarks/reproduction/paired_eco_guest.py)
has the SHA-256 recorded in the receipt. It runs in the disposable guest
with the NetX solver checkout and dependencies on `PYTHONPATH`, NetX at
`/netx-checkout`, and the pinned FunctionalECO tree at `/check/functionaleco`.
In that tree, configure `tools/cadical` with `CC=gcc-14 CXX=g++-14`, build
with `make -j1`, then build `eco` with `make -j1 CXX=g++-14`. Place the
receipt's `plan` object in `/check/paired-eco-identity.json` and the exact
driver at `/check/paired-eco-linux-runner.py`. Invoke the driver as an
unprivileged user with a fresh writable `/case-tests`, with `NETX_YOSYS`
and `NETX_ABC` set to the two recorded guest executables and with numeric
libraries limited to one thread.

### ECO cone-pruning experiment readback

The paired [guest driver](../../benchmarks/reproduction/eco_cut_cones_guest.py)
checks both frozen implementations and all original input hashes before
calling the guided workflow. The audit requires every case in both arms at
the contest deadline, checks the alternating order and emitted patch bytes,
and independently replays original-source equivalence after the guest
finishes. During the run the command reports the validated prefix.

On a one-vCPU Debian arm64 guest with the 3,600-second case limit, both frozen
arms solved 14 of 14 original ICCAD2021 A cases at total patch cost 152. Costs
matched on every case. The output-cone pruning revision reduced cumulative
workflow time from 861.293 to 826.956 seconds (4.0%) in this run. The largest
case-level slowdown was 11.251 seconds on `test09`. The
[reviewed receipt](eco-cone-pruning-results.json) records both revisions, the
environment, the 28 patches, and fresh original-source proof replays for all
28. The exact pruning revision `7bb3bd7` is retained in branch history.

~~~sh
python -m benchmarks.eco_cone_comparison --log guest.log --plan paired-plan.json \
  --out eco-cone-comparison.json
~~~

## Complete matched Agent cohort at b317f01

For ICCAD2022 A, the pure Agent and Agent with NetX each passed 28 of 30, with
27 jointly accepted. On the joint cases, audited RTL source costs summed to
1,294 and 442 respectively. Whole workflow totals across all 30 were
9,687.505 and 10,553.087 seconds. Input plus output token counts, including
cached input, were 30,849,683 and 40,687,994. Both arms were unresolved on
test09. The pure arm alone passed test12 and the NetX arm alone passed test22.

An independent post-run audit resolved those four original submissions by
checking their exact RTL and source hashes. Both `test09` artifacts passed
original-source checks, with costs 3 for pure and 11 for NetX. The NetX
`test12` and pure `test22` artifacts passed through equality of their actual
typed RTL polynomials with independently source-proved references. The
`test22` artifact uses a 67-bit signed intermediate sum and a 69-bit public
output. The verifier proves the sum fits its physical width before using the
exact sign extension. The partitioned grader also proved this exact `test22`
artifact directly from the original netlist in 68.465 seconds. Readback
verified all 30 final artifacts per arm, with costs 1,345 and 501. The frozen
28/30 acceptance and model workflow measurements apply to the original
graded trials.

For ICCAD2021 A, both arms passed all 14 with patch cost 154 in each arm.
Independent raw-source rechecks verified all 28 submitted patches. Whole
workflow totals were 12,130.569 and 18,204.270 seconds. The 13 cases with
complete token records in both arms used 25,530,489 and 52,194,194 tokens.
The NetX arm's token receipt for test09 was incomplete. Both benchmarks used
the contest wall-clock budgets, a single-vCPU Linux tool environment and the
same model per pair. Workflow duration includes cloud inference. These Agent
results use the frozen atomic-operation policy at `b317f01`.

A separate `guided-eco` policy adds only `solve(strategy="guided")` to the
functional ECO tool catalog. It uses the same target-bound MCP service and
independent final-file grader. The matched `3609de4` cohort runs GPT-6 Astra
at high reasoning on single-vCPU Debian with the 3,600-second case limit.

The first three independently verified pairs, `test03`, `test02` and
`test10`, each matched in patch cost and totaled 20 per arm. Pure used
5,436.391 workflow seconds and 16,273,776 tokens. Guided used 1,267.006
seconds and 4,539,915 tokens. The largest observed difference was `test10`.
Pure used 3,471.279 seconds and 12,146,632 tokens. Guided used 585.848
seconds and 2,159,344 tokens. Both exported proved cost-7 patches. These
are interim measurements from three of the 14 planned pairs.

The guided `test13` arm has also passed independent raw-source verification at
cost 37. The initial guided solve in that trial cost 38. After additional MCP
analysis, the Agent constructed a different patch and used `propose_patch`
and `combine` to prove and export it. The workflow took 3,381.359 seconds and
14,855,749 tokens. The matched pure arm proved at cost 39 in 1,655.163 seconds
with 4,012,872 tokens. Across the first four matched cases, both arms passed
every independent recheck. Pure used 7,091.554 seconds and 20,286,648 tokens
at total cost 59. Guided used 4,648.365 seconds and 19,395,664 tokens at
total cost 57.

Both `test14` patches cost 51 and passed independent equivalence against
the same original G1/R2 files. Pure took 1,681.187 seconds and 3,318,677
tokens. Guided took 1,264.206 seconds and 2,756,829 tokens. Across the first
five matched cases, the pure arm used 8,772.741 seconds and 23,605,325 tokens
at total cost 110. The guided arm used 5,912.571 seconds and 22,152,493 tokens
at total cost 108. All ten patches passed. Nine pairs remained in the
planned 14-case cohort at this checkpoint.

At eight matched cases all 16 patches passed raw-source verification.
Pure used 9,188.249 seconds and 24,012,971 tokens at total cost 117. Guided
used 6,185.463 seconds and 22,641,237 tokens at total cost 113.
The `test05` pair accounted for the new cost difference. Pure exported
cost 3 in 130.287 seconds using 120,494 tokens. Guided exported cost 1
in 108.839 seconds using 203,821 tokens.

The ninth pair, `test06`, proved at cost 2 for both arms. Pure used 587.456
seconds and 882,156 tokens. Guided used 135.976 seconds and 345,528 tokens.
At nine pairs the pure arm totaled 9,775.705 seconds, 24,895,127 tokens
and cost 119. The guided arm totaled 6,321.438 seconds, 22,986,765 tokens
and cost 115.

The `test07` pair proved at cost 2 in both arms. Pure took 661.040 seconds
and 610,329 tokens. Guided took 209.205 seconds and 504,982 tokens.
At ten matched cases, pure totaled 10,436.745 seconds, 25,505,456 tokens
and cost 121. Guided totaled 6,530.643 seconds, 23,491,747 tokens and cost
117. All 20 patches passed the independent raw-source check.

The `test08` pair then proved cost 4 in both arms. Pure used 261.356 seconds
and 360,461 tokens. Guided used 109.291 seconds and 345,325 tokens.
At eleven matched cases, pure totaled 10,698.101 seconds, 25,865,917 tokens
and cost 125. Guided totaled 6,639.934 seconds, 23,837,072 tokens and
cost 121.

The twelfth pair, `test09`, passed independent raw-source verification
at cost 4 in each arm. Pure used 464.099 seconds and 949,010 tokens.
Guided used 601.065 seconds and 1,595,576 tokens. Across the 12 verified
pairs, pure totaled 11,162.200 workflow seconds, 26,814,927 tokens and
patch cost 129. Guided totaled 7,241.000 seconds, 25,432,648 tokens and
patch cost 125.

The `test11` pair also passed independent raw-source verification at the
same cost of 11. Pure took 1,218.003 seconds and 2,903,626 tokens, while
guided took 359.211 seconds and 811,215 tokens. Across the 13 verified
pairs, pure totaled 12,380.203 seconds, 29,718,553 tokens and cost 140.
Guided totaled 7,600.210 seconds, 26,243,863 tokens and cost 136.

The final `test12` pair passed independent raw-source verification at
cost 16 in both arms. Pure used 1,266.716 seconds and 2,896,587 tokens.
Guided used 823.170 seconds and 1,614,954 tokens.

All 14 pairs are complete. Pure totaled **13,646.919** workflow seconds,
**32,615,140** input-plus-output tokens and patch cost **156**. Guided
totaled **8,423.380** seconds, **27,858,817** input-plus-output tokens and
patch cost **152**. All 28 final patches passed verification against the
original G1/R2 bytes and stayed within the 3,600-second workflow cap.
Tokens include cached input. Uncached input plus output totaled **1,013,604**
for pure and **1,127,297** for guided. The workflow timings include cloud
inference. The [per-case receipt summary](agent-eco-guided-3609de4.json)
records source and patch digests, model usage, and tool-call counts.

## Complete matched reverse Agent cohorts with the portfolio policy (2026-11-22)

The earlier atomic-operation cohort at `b317f01` lowered RTL cost but used
more time and tokens than the pure Agent. The 3-pair `reverse-portfolio`
pilot at `079cd78` suggested the opposite. Two complete 30-pair replicates
now measure that policy on all of PA-30. Each pair runs the same anonymous
input, model (`gpt-6-astra`, high reasoning), Codex CLI 0.165.0, 28,800-second
workflow limit and independent partitioned final grader. The only difference
is the bound NetX MCP server. Arm order alternates by case number. Every
planned trial stays in the denominator. A case is accepted only when the
grader proves the final file against the original netlist within the deadline
and the file meets the 70% reduction rule.

| Replicate | Arm | Accepted | Cost (accepted) | Workflow s | Tokens incl. cached | Uncached tokens |
|---|---|---:|---:|---:|---:|---:|
| macOS, frozen `f370f82` | Agent + NetX | **30/30** | **492** | **4,411.5** | **14,720,856** | **1,096,920** |
| | Pure Agent | 28/30 | 1,119 | 8,597.5 | 31,756,943 | 1,633,423 |
| Linux, one pinned CPU, `4317e67` | Agent + NetX | **30/30** | **491** | **5,813.6** | **16,912,638** | **1,053,182** |
| | Pure Agent | 25/30 | 601 | 10,826.2 | 24,588,421 | 1,554,437 |

With NetX, workflow time fell by 49% and 46% and uncached tokens by 33%
and 32%. The NetX arm was faster in 24 and 27 of the 30 pairs. On
jointly accepted cases its cost sums were 441 vs 1,119 (28 cases) and
325 vs 601 (25 cases). It was lower on 15 joint cases in each replicate,
and the pure Agent was never lower. The pure Agent alone accepted no case.
The NetX arm alone accepted `test07` and `test26` on macOS, and `test07`,
`test12`, `test18`, `test24` and `test26` on Linux. Pure `test18` on Linux
proved but missed the reduction threshold.

Against the published RTLREX outputs (total 498), the NetX Agent totals
were 492 and 491. On Linux it was at or below RTLREX on all 30 cases and
lower on `test07`, `test13`, `test27` and `test29`. On macOS it was lower on
the same four cases and higher only on `test11`, at 3 vs 2. The pure Agent
was at or below RTLREX on 12 and 10 of its accepted cases and never lower.

The macOS replicate ran three shards concurrently without CPU pinning. The
Linux replicate pinned each shard, including Codex, the MCP servers, NetX,
the lab and the grader, to its own logical CPU with `taskset`. It ran ten
shards concurrently on a 512-CPU host. That host's Bubblewrap 0.6.1 lacks
`--disable-userns`, so the lab used Bubblewrap 0.11.0 built in user space.
`4317e67` changes only those lab mounts. Workflow time includes cloud
inference. Token totals add input and output, with cached input counted in
input. Per-case rows, statuses and artifact digests are in
[the macOS report](agent-reverse-cohort-macos-f370f82.json) and
[the Linux report](agent-reverse-cohort-linux-4317e67.json). Run
`python -m benchmarks.agent_reverse_cohort SHARD_DIRS --out REPORT.json` to
rebuild a report from the runner output.

Combined with the complete guided-ECO cohort above (8,423 vs 13,647
workflow seconds, cost 152 vs 156, 14/14 each), the matched Agent studies
now cover both contest tasks with complete denominators.

### ECO word-rewire signature index pilot

A same-host macOS run measured the original ICCAD 2021 A word-rewire stage
with a 31.2-second proposal budget per arm. The index filters binary
donor pairs by sampled signatures and checks required output matches before
collecting optional alternatives. The proof checks run after proposal timing.

| Case | Control seconds / evaluated profiles | Index seconds / evaluated profiles | Lowest proved cost, control / index |
| --- | ---: | ---: | ---: |
| test09 | 31.202 / 181 | 31.200 / 243 | — / — |
| test10 | 31.202 / 181 | 25.830 / 558 | — / — |
| test13 | 4.947 / 15 | 4.623 / 15 | 37 / 37 |
| test14 | 1.713 / 63 | 0.338 / 63 | — / — |

In five separate bounded windows, both versions reported the same profile
diagnostics, refinement counterexamples, and candidate-cost multisets.
Candidate Verilog hashes differed on test09 and test13 in those windows.
Promotion requires a full portfolio regression and deadline checks.

A second pilot reused shared-material counterexamples across successive
search stages on test03 and test10. Both cold and seeded searches hit
their deadlines, and verified zero new patches or cost bounds.
The [per-arm receipt](eco-word-signature-index-pilot.json) records the
parameters, input hashes, candidate proof outcomes, and measured runtimes.

### Paired full ECO regression for the word-rewire index

The two guided ECO portfolios ran in alternating order on the same Debian
ARM64 guest with one vCPU and the 3,600-second contest case cap. All 28 final
patches passed fresh raw-source equivalence against their original G1/R2
inputs. Each case had the same proved cost in both runs. The patches for
test12 and test13 changed bytes and passed fresh proofs at costs 16 and 37.

| Metric | Control | With index |
| --- | ---: | ---: |
| Proved cases | 14 | 14 |
| Total patch cost | 152 | 152 |
| Summed word-rewire time, including candidate verification | 130.753 s | 113.387 s |
| Summed full workflow time | 788.645 s | 769.574 s |

The word-rewire stage took 13.3% less time across the 14 pairs in this run.
On test09 it returned three candidates that failed verification, and the
full workflow took 4.681 seconds longer. The full test10 workflow took
11.299 seconds less time. These are single-run timings. The
[per-case proof and timing receipt](eco-word-rewire-paired-results.json)
records the complete trace summary.

The [replay files](artifacts/eco-word-rewire-paired) include the frozen
plan, exact guest runner, compressed transcript and source diff. To
replay the transcript and independently verify all 28 final patches,
use the following command from the repository root.

```sh
python -m benchmarks.eco_cone_comparison \
  --log docs/framework/artifacts/eco-word-rewire-paired/guest.log.gz \
  --plan docs/framework/artifacts/eco-word-rewire-paired/plan.json \
  --runner docs/framework/artifacts/eco-word-rewire-paired/runner.py \
  --out eco-word-rewire-paired-readback.json
```

### Binary AIGER in the test26 proof workflow

The native ABC/CUDD checker now serializes the ordered miter directly as
binary AIGER, with reachable AND gates emitted in output-rooted,
fanin-first order. An earlier serialization in construction order proved
493 of 512 raw contexts. ABC reported a BDD collapse failure on the
remaining 19. The output-rooted ordering closed all 512 contexts under
the same per-context proof limit.

| Scope | Control | Direct binary AIGER |
| --- | ---: | ---: |
| Proved native BDD contexts of cut10 | 512 | 512 |
| Summed native BDD time on macOS | 198.021 s | 182.176 s |
| Installed test26 command time on one-vCPU Debian ARM64 | 477.212 s | 455.267 s |
| Proved emitted RTL cost | 46 | 46 |

The installed command emitted the same bytes in both arms. Independent
readback checked the original port order and reduction threshold and bound
the exact bytes to the existing original-source equivalence proof. The
native times measure the complete nine-bit in16 partition for cut10.
The installed times are one matched comparison on test26.

The [frozen transcript and cofactor trace](artifacts/reverse-test26-binary-aiger)
can be audited from the repository root.

```sh
PYTHONPATH=. python docs/framework/artifacts/reverse-test26-binary-aiger/audit.py \
  --out reverse-test26-binary-aiger-readback.json
```


### Latest complete installed-wheel readback at d0418da

The installed commands passed all 44 original cases on the same single-vCPU
Debian ARM64 guest. All reverse outputs kept the original ordered, typed
interfaces and met the reduction threshold. Every ECO patch passed a fresh
independent check against the original G1 and R2.

| Track | Verified cases | NetX cost | Reference cost | NetX points | Reference points | Summed command time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| PA-30 vs RTLREX | 30 | 491 | 498 | 3000.000000 | 2951.880752 | 1374.456 s |
| Functional ECO vs FunctionalECO | 14 | 152 | 431 | 14.000000 | 8.377761 | 768.372 s |

Each entry's points use the smaller verified cost as the numerator and its
own cost as the denominator. The separate published-table comparisons retain
the available case counts and input-alignment assumptions. Stdio MCP also produced a
verified cost-5 reverse result on test07 and a verified cost-51 ECO patch on
test14 through the same application service.

[Per-case results](installed-d0418da-results.json) · [Guest transcript](artifacts/installed-d0418da/guest.log.gz) · [Frozen plan](artifacts/installed-d0418da/plan.json)

### Paired installed ECO regression for the certified unit-cost bound

The installed `eco` wheels at `5f1dd1c` and `f7fff9d` ran on Linux x86-64.
Each pair ran on the same logical CPU, with four pairs in flight on
distinct physical cores and alternating before/after order by case.
The runner checked every input against the organizer archives, applied the
3,600-second case cap, and independently proved every emitted patch
against the raw original G1 and R2. All 14 pairs emitted byte-identical
patches and both arms scored a total cost of 152.

| Measurement | Before | With the certified bound |
| --- | ---: | ---: |
| Cases independently proved | 14 | 14 |
| Total verified patch cost | 152 | 152 |
| Summed command time | 791.130 s | 784.498 s |
| test06 median command time over three additional pairs | 17.504 s | 5.683 s |
| test07 median command time over three additional pairs | 17.048 s | 5.175 s |

All six additional pairs emitted the same proved cost-two patches.
In the full run test02 took 7.302 seconds longer and test09 took 6.325
seconds less. The full-run times come from one observation per case on a
shared machine. The repeated result covers test06 and test07.

The [paired receipt](artifacts/installed-f7fff9d-linux/eco-paired.json) binds
the wheel identities, inputs, and patches. The
[repeat receipt](artifacts/installed-f7fff9d-linux/eco-repeats.json) records
all twelve additional runs. The exact
[paired driver](artifacts/installed-f7fff9d-linux/paired.py) and
[repeat driver](artifacts/installed-f7fff9d-linux/repeat_floor.py) expect
the two pinned wheels installed under `before` and `after` inside the
benchmark directory, with the recorded
[dependencies](artifacts/installed-f7fff9d-linux/dependencies.txt) under
`deps`. Run the drivers with the checkout on `PYTHONPATH` and with the
recorded Yosys and ABC binaries configured.

### Installed reverse regression on Linux x86-64 at f7fff9d

The installed `netx-iccad22` wheel passed all 30 original PA-30 netlists,
with total cost 491 and a summed command time of 2,136.912 seconds.
Each case used one logical CPU and the 28,800-second contest cap. Four cases
could run concurrently on distinct physical cores. All outputs kept their
original ordered, typed ports and passed the contest reduction threshold.
Every input and emitted RTL hash matched the earlier proved pair, which
binds the equivalence result to the exact installed output.

The same revision passed 1,598 project tests with three skips in the
isolated Linux environment. The
[reverse receipt](artifacts/installed-f7fff9d-linux/reverse.json) records
the toolchain, exact source and RTL hashes, and per-case results. The
[driver](artifacts/installed-f7fff9d-linux/reverse_check.py) uses the same
installed wheel and dependency layout as the paired ECO run. The
[test transcript](artifacts/installed-f7fff9d-linux/full-tests.log)
records the suite result.

### Shifted arithmetic proof on PA-30 test09

The verifier checks the shifted witness on the native gate graph, which
preserves XOR structure, then proves all original outputs equivalent to
the raw Yosys graph. On the emitted side it uses the actual selected
output bits and the polynomial of their driving word cell. For output
width `w` and shift `k`, equality modulo `2**(w+k)` establishes equality
through the observed slice, including signed arithmetic.

In one matched Linux x86-64 trial on the same logical CPU, the installed
`netx-iccad22` command went from 216.617 to 19.824 seconds. Both wheels
emitted the same proved cost-three RTL with the original typed port order.
The new installed stdio MCP server also proved that exact source and RTL
pair in 19.141 seconds, including client initialization. Its evidence
contains the weighted residual, the complete raw-source bridge and the
typed emitted-word certificate. The wall-time comparison covers test09.

[Wheel identities and per-stage receipt](reverse-shifted-proof-test09.json) ·
[Measured drivers](artifacts/reverse-shifted-test09)

### Complete installed-wheel replay at 351fb6d

The Linux x86-64 wheel built from the exact published revision passed both
original suites with one logical CPU per case and the contest time limits.
All 30 reverse outputs matched their previously proved source and RTL
hashes and passed fresh typed cost, port-order and reduction checks. All 14
ECO patches matched the earlier proved bytes and passed fresh independent
equivalence against the organizer's original sources.

| Track | Verified cases | NetX cost | Reference cost | NetX points | Reference points | Summed command time |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| PA-30 vs RTLREX | 30 | 491 | 498 | 3000.000000 | 2951.880752 | 1844.553 s |
| Functional ECO vs FunctionalECO | 14 | 152 | 431 | 14.000000 | 8.377761 | 787.369 s |

The record binds each case to its inputs and output artifact, and uses
the smaller verified per-case cost as the pairwise scoring numerator.
[Full release receipt](installed-351fb6d-results.json) ·
[Measured drivers and dependency versions](artifacts/installed-351fb6d)

### Exact component proof sharing on PA-30 test26

The application groups repeated component pairs when both Boolean graphs
match under a bijection of equal-width input words. The checker reconstructs
the original cut and actual RTL body for every component and validates the
bijection against a complete authenticated local proof. The original-source
bridge and universal component wiring remain separate proof obligations.

On test26, the proof of `tap0` covered `tap1`, `tap2`, and `tap3` under their
individual input mappings. The new schedule and 128-context chunks reduced
22 local proof calls to seven. The application proved all 14 components,
44 input connections and both original outputs in 563.700 seconds. The
installed CLI independently regenerated the same proved cost-46 RTL in
575.612 seconds. Those are single Linux x86-64 runs.

In a matched component-only trial on the same 128 cofactor views, four
32-context calls took 87.997 seconds and one 128-context call took 79.616
seconds. The full installed CLI comparison on the same CPU reduced test26
from 828.060 to 761.451 seconds. The wheel audit found a single changed
runtime file, `netx/regress/shifted_hierarchy.py`, and both outputs matched
the proved cost-46 RTL byte for byte. This single pair measures the chunk-size
change in isolation.

The installed MCP stdio test also verified shared component
evidence on a two-component fixture. The complete Linux suite passed 1,603
tests with three skips.
[Source, artifact and proof receipts](reverse-test26-shared-proof-results.json) ·
[Matched installed CLI receipt](artifacts/reverse-test26-shared-component-proof/installed-pair.json) ·
[Measured drivers and test log](artifacts/reverse-test26-shared-component-proof)

### Complete installed-wheel replay at 9f7f70c

The Linux x86-64 wheel built directly from `9f7f70c` matched 164 archived
runtime payload files and used the same replay drivers and dependencies as
`351fb6d`. All 44 case input and output hashes agreed with the earlier
release. The verifier freshly checked each ECO patch against original G1/R2.
The reverse replay checked ordered typed ports and gate reduction and bound
each generated RTL to its previously proved bytes.

| Track | Verified cases | Total cost | Summed command time |
| --- | ---: | ---: | ---: |
| PA-30 | 30/30 | 491 | 1735.187 s |
| Functional ECO | 14/14 | 152 | 788.303 s |

The release run completed PA-30 test26 in 563.921 seconds at cost 46.
The per-case contest scores against RTLREX and FunctionalECO are identical
to the earlier release because all outputs matched byte for byte.
[Runtime identities, exact input and output hashes and per-case receipts](installed-9f7f70c-results.json)

### Exact three-leaf cut enumeration

When a union already contains three leaves, the other cut must be a subset
of it. The adder enumerator checks those subsets directly and joins the
remaining short cuts. It retains the existing ordering and cut cap and
evaluates the same independent cut truth tables before proving relations.

In a paired Linux x86-64 replay on one CPU, enumeration time fell from
6.317 to 3.321 seconds on test22 and from 1.310 to 0.651 seconds on test24.
The arms produced the same ordered cuts and truth tables across 379,141
and 75,466 records respectively. The selected local adder relations also
matched exactly. These measurements cover cut enumeration.
[Paired timings and exact cut receipt](artifacts/weighted-adder-cuts/paired.json) ·
[Replay driver](artifacts/weighted-adder-cuts/paired_adder_cuts.py)

### Weighted moment DAG proof costs

The coefficient normalization and exact cancellation changes reuse the
leading unit edge and cancel opposite factors of the same normalized node.
Together with the three-leaf cut change, the installed CLI emitted byte-identical
proved RTL on both paired cases. Each pair ran on one CPU from the original
inputs at the contest deadline.

| Case | Cost | Baseline CLI | Candidate CLI |
| --- | ---: | ---: | ---: |
| test22 | 25 | 331.648 s | 323.634 s |
| test24 | 86 | 121.344 s | 123.223 s |

The installed MCP server recovered, proved and exported the same test22 RTL.
Its weighted invocation took 261.160 seconds and the complete MCP client run
took 263.513 seconds. The runtime-paired Linux suite passed 1,605 tests with
three skips.

A second test22 pair varied collection of dead DAG nodes and the associated
arithmetic caches. Keeping the caches longer reduced weighted expansion from
113.856 to 106.009 seconds and collections from 781 to 361. Peak stored nodes
increased from 65,013 to 96,537 within the existing 500,000-node bound. Both
arms selected identical certified adder relations and recovered the identical
13,248-term source polynomial. The MCP proof used that same polynomial.
[Installed CLI, MCP and weighted expansion receipts](reverse-weighted-backend-results.json) ·
[Replay drivers and test log](artifacts/weighted-backend)

### Complete installed-wheel replay at 4c422a0

The combined weighted runtime passed all 44 original cases. Each input and
generated artifact matched the earlier verified bytes. The replay freshly
proved each ECO patch against original G1/R2 and rechecked the typed interface
and reduction threshold of each reverse artifact. All 244 packaged source
files were checked against the exact Git revision.

| Track | Verified cases | Total cost | Summed command time |
| --- | ---: | ---: | ---: |
| PA-30 | 30/30 | 491 | 1699.044 s |
| Functional ECO | 14/14 | 152 | 783.820 s |

The final-policy installed MCP server independently proved and exported the
same cost-25 test22 RTL from the original netlist. It produced the same
weighted polynomial and canonical proof digest. The exact runtime's Linux
suite passed 1,611 tests with three skips. Verified per-case costs against
RTLREX and FunctionalECO remain those of the previous replay.
[Release wheel, input and output identities](installed-4c422a0-results.json) ·
[Linux test log](artifacts/weighted-backend/full-release-tests.log)

### Early weighted proof for mixed-width arithmetic

The reverse portfolio tries a short exact weighted proof when wide data
inputs feed both narrow and wide outputs, and modular probes fit every
output with at least one cross-word product. The weighted provider checks
the original-source bridge and the actual emitted RTL. Its result must pass
the typed cost threshold and bind every output to the exported bytes.
The other recovery tactics handle inconclusive trials.

The exact installed `1137f8b` wheel reproduced the original PA-30 test04
cost-six RTL. Two repetitions per arm ran on one Linux CPU with identical
tool and input hashes and the 28,800-second contest limit. Median command
time fell from 142.548 to 10.203 seconds, a 13.97-fold speedup. All four
output files matched the published proof byte for byte. The stdio MCP
invocation took 11.195 seconds and exported the same file. A separate
invocation verified the exported bytes against the original source and
matched all three exact polynomial digests.
[Paired wheel, source and proof receipts](reverse-early-weighted-results.json)

The full installed `1137f8b` replay matched the already proved output
bytes on all 44 original cases. The 30 reverse cases passed the typed
interface and reduction checks at total cost 491. Each of the 14 ECO
outputs passed fresh raw G1/R2 equivalence at total cost 152. The sums
of per-case command times were 1,514.232 and 773.438 seconds, respectively.
[Full installed replay](installed-1137f8b-results.json)

### Shared primitive addition in exact weighted proofs

Weighted edges with the same primitive node add their coefficients in the
output ring before projecting the shared node to the resulting precision.
Projection uses an explicit stack and preserves canonical coefficients when a
high edge disappears. The regression exercises 1,600 variables, nonzero
even factors, and terms that vanish at the lower precision.

The installed `8619fc9` wheel repeated all 44 original cases. All output bytes
matched the previous release. The 30 PA-30 results passed the typed positional
interface and reduction checks at total cost 491. All 14 ECO patches passed
fresh raw G1/R2 equivalence at total cost 152. Summed command times were
1,573.653 and 773.839 seconds in this release replay. The Linux suite passed
1,615 tests with three skips.

| PA-30 case | Logical CPU | Control | Shared primitive |
| --- | ---: | ---: | ---: |
| test04, two runs per arm | 80 | 12.956 s | 12.324 s |
| test22, control first | 76 | 298.551 s | 294.504 s |
| test22, candidate first | 77 | 292.190 s | 300.323 s |
| test24, candidate first | 83 | 123.185 s | 123.824 s |

The test04 row reports medians of the four interleaved runs. Every timing arm
produced the exact proved RTL for its original input. The two test22 pairs
moved in opposite directions. Separate source-polynomial runs matched every
term, polynomial digest, certified relation digest and query count for test04
and test22. The installed MCP server proved and exported both cases from the
original netlists. A fresh invocation on the exported test04 RTL matched all
three exact output polynomial digests.
[Installed replay, paired timings and proof receipts](installed-8619fc9-results.json)

### Reusing the validated Yosys elaboration

The original and candidate RTL frontend now elaborates the closed input once.
It validates the initial JSON and reloads the same design for mapping with
parameter widths intact. The mapped check reuses the JSON scratch file. Both
validation stages still run before the caller receives the AIG.

The exact installed wheel reproduced all 44 proved outputs byte for byte.
The 30 PA-30 results passed the typed interface and reduction checks at total
cost 491. All 14 ECO patches passed fresh raw G1/R2 equivalence at total cost
152. The sums of command times for this replay were 1,537.347 and 781.165
seconds, respectively. Linux tests passed 1,615 with three skips.

| PA-30 measurement | Logical CPU | Control | Reused elaboration |
| --- | ---: | ---: | ---: |
| test22 raw lowering, control first | 92 | 37.476 s | 31.461 s |
| test22 raw lowering, candidate first | 93 | 37.508 s | 31.150 s |
| test22 installed CLI, control first | 76 | 294.384 s | 285.763 s |
| test22 installed CLI, candidate first | 77 | 293.158 s | 282.546 s |
| test04 installed CLI, median of two per arm | 80 | 12.450 s | 12.115 s |
| test24 installed CLI, control first | 83 | 123.658 s | 121.527 s |

Both test22 source-lowering pairs independently proved the complete
original-source bridge with byte-identical emitted AIGs. The installed MCP
server proved and exported the same test04 and test22 RTL from the original
netlists. A fresh proof of the test04 export matched all three exact
polynomial digests.
[Release wheel, original inputs, timing pairs and proof receipts](installed-4f9a7ff-results.json)

### Closed word-level certificates for arithmetic RTL

The arithmetic provider can evaluate the actual candidate directly from
Yosys word cells. It checks the complete elaboration for closed two-state
combinational logic and admits the direct path only for total operations
supported by the exact interpreter. The bit-mapped check remains available
for powers and other forms that need lowering. The independent original
bit-graph bridge and the original-versus-actual output polynomial comparison
still run.

| PA-30 measurement | Logical CPU | Control | Direct word check |
| --- | ---: | ---: | ---: |
| test22 candidate validation, control first | 90 | 26.389 s | 0.039 s |
| test22 candidate validation, candidate first | 91 | 26.432 s | 0.037 s |
| test22 installed CLI, candidate first | 76 | 277.654 s | 260.242 s |
| test22 installed CLI, control first | 77 | 281.425 s | 258.449 s |
| test04 installed CLI, median of two per arm | 80 | 11.658 s | 10.984 s |
| test24 installed CLI, candidate first | 83 | 117.295 s | 121.269 s |

Both candidate-validation pairs have identical source, RTL and polynomial
digests. Separate exhaustive checks of 123 small signed and unsigned RTL
instances matched the independently bit-blasted result on every input.
Nine forms fell outside both word checkers' exact interpretation scope.
The installed MCP server proved and exported test04 and test22 from the
original files. The test22 MCP invocation took 197.580 seconds.

The installed wheel reproduced all 44 proved files byte for byte. The 30
PA-30 artifacts passed the typed interface and reduction threshold at total
cost 491. All 14 ECO patches passed fresh G1/R2 equivalence at total cost 152.
Summed command times were 1,677.064 and 807.644 seconds. The full-run test26
took 685.464 seconds after 536.802 seconds in the previous release replay.
Both runs produced the same proved cost-46 RTL. These are individual
full-replay timings at different times. Two subsequent opposite-order
comparisons on fixed cores took 586.704 and 572.535 seconds on CPU 118,
and 575.449 and 585.364 seconds on CPU 119, from control to candidate.
The Linux test suite passed 1,618 tests and skipped three.
[Installed release, paired measurements and original-source proof receipts](installed-2950bf9-results.json)

### Faster component proof setup and original-source bridging

Component chunks use the same closed word frontend to check a candidate's
ordinary named public ports. Each selected component still lowers to an
actual bit graph. The final hierarchy proof independently checks the
complete candidate and composes the original, component and wiring proofs.
Its original-source bridge encodes both graphs in ordered AIGER.

| PA-30 test26 measurement | Logical CPU | Control | Candidate |
| --- | ---: | ---: | ---: |
| cut10 setup, control first | 130 | 3.691 s | 0.423 s |
| cut10 setup, candidate first | 131 | 3.223 s | 0.450 s |
| original-source bridge, control first | 128 | 6.644 s | 1.262 s |
| original-source bridge, candidate first | 129 | 7.096 s | 1.266 s |

The setup rows report medians of two runs per arm. All eight cut10 setups
produced the same actual AIG and original free-cut graph identities. Both
source-bridge arms proved the complete original interface on each core.

A separate fixed-core experiment checked every cut10 cofactor with the
existing BDD variable order and an alternative order derived from sampled
output dependence. Both exact checkers proved all 512 cofactors. Summed
native-check times were 337.706 and 347.865 seconds, respectively. The
release uses the existing order.

The installed stdio MCP run started from the original test26 netlist.
It proved and exported the same cost-46 RTL in 597.220 seconds, covering
14 components, 44 component input connections and both public outputs.
The installed 44-case replay matched every previously proved file byte
for byte. All 30 PA-30 artifacts passed the typed interface and reduction
checks at total cost 491. All 14 ECO patches passed fresh G1/R2 equivalence
at total cost 152. Summed command times were 1,676.855 and 807.270 seconds.
The Linux suite passed 1,619 tests and skipped three.

The installed end-to-end workflow was also paired on two fixed logical
CPUs with reversed arm order. Both arms used the 28,800-second case limit.
All four runs matched the previously proved cost-46 RTL byte for byte.

| Logical CPU | Run order | Control | Component check |
| --- | --- | ---: | ---: |
| 132 | Control first | 616.707 s | 533.273 s |
| 133 | Component check first | 554.604 s | 591.690 s |

The end-to-end runtime decreased on CPU 132 and increased on CPU 133.
[Release, paired timings and source-bound test26 proof receipts](installed-7965217-results.json)

### Native BDD scheduling for dense interpolation cofactors

The component checker now also tries the bounded native BDD path when
a residual has more than 25 independent input bits and at least 512
gates. A complete one-output, literal-zero miter proves the actual
residual. The exact Shannon checker handles cases where the native
attempt is inconclusive.

In the first matched test26 pilot, native and Python BDDs both proved
all 32 selected cofactors for each of three interpolation components.
The complete installed-wheel component pairs then covered all 18,432
raw control assignments on three fixed Linux logical CPUs. Each pair
proved exactly the same local views with identical ordered view
digests. The times measure the complete component calls.

| Component | Logical CPU | Control first | Assignments | Control | Native scheduling |
| --- | ---: | --- | ---: | ---: | ---: |
| tap0 | 208 | Yes | 1,024 | 37.729 s | 11.964 s |
| tap4 | 209 | No | 1,024 | 36.658 s | 13.491 s |
| tap5 | 210 | Yes | 16,384 | 161.136 s | 34.577 s |

The two smaller components proved 199 distinct BDD views each through
the native backend. The wider interpolation proved 509 views through
the native backend and two through Python. Final artifact admission
requires the complete original-source bridge, all component proofs
and universal connection checks.
[Source-bound pairs and exact installed wheel identities](reverse-native-interpolation-results.json) ·
[Measured component driver](artifacts/pa30-native-interpolation/component.py)

The exact installed wheel completed all 44 original cases under the
contest deadlines. Every output matched its previously proved bytes.
All 30 reverse outputs passed the typed interface and reduction checks
at total cost 491. All 14 ECO patches received fresh raw G1/R2 proofs
at total cost 152. Summed command times were 1,358.684 and 778.782
seconds, respectively.

The test26 command took 389.430 seconds in this full replay. The
installed stdio MCP server separately proved the original source,
all 14 components, 44 component input connections and both public
outputs. It exported the same cost-46 RTL in 441.397 invocation seconds.
These timings are individual full runs. The Linux test suite passed
1,625 tests and skipped three.
[Original-case, installed MCP and Linux-test receipts](installed-native-interpolation-results.json)

Two installed CLI pairs used opposite run orders on fixed logical CPUs.
All four commands reproduced byte-identical cost-46 RTL on the same
original test26 input, with the original-source proof bound to those bytes.

| Logical CPU | First run | Control | Native scheduling |
| ---: | --- | ---: | ---: |
| 211 | Control | 579.167 s | 376.948 s |
| 212 | Native scheduling | 541.250 s | 447.391 s |

[Source, artifact and installed CLI pair receipts](reverse-native-interpolation-cli-pairs.json)

### Complete local proof reuse and packed assignments

The actual-hierarchy verifier can now reuse a complete local proof made in
the current verification. The two ordered outputs must have identical
Boolean DAGs under a bijection between whole input words that preserves
each bit position. The original-source bridge and universal connection
checks still run for every component.

The four test26 pairs cut6 through cut9 each have 25 independent input
bits. The structural matcher linked cut7, cut8 and cut9 to cut6 in both
fixed-CPU probes. For every pair, the old and new counter implementations
each enumerated all 33,554,432 assignments with identical coverage digests.
The packed counter took 16.518 and 15.308 seconds across the four pairs,
compared with 16.773 and 16.794 seconds on the same respective CPUs.

Direct CEC and a single native BDD miter were inconclusive on these four
unpartitioned views. A separate cut10 pilot tried three exact output
partitions and reverse output order on 24 control assignments per method.
The deployed order proved all 24 in each comparison. The alternatives
proved seven or eight and took longer under their respective bounds.

The exact candidate wheel completed all 44 original contest cases within
their respective deadlines. All 30 reverse artifacts matched the approved
bytes at total RTL cost 491. All 14 ECO patches matched the approved bytes
and passed fresh G1/R2 checks at total patch cost 152. The test26 run in
this replay took 377.179 seconds and emitted the same cost-46 RTL.

The installed stdio MCP replay took 398.799 seconds and exported the same
proved RTL. Its original-source bridge, 14 local component proofs, 44 input
connections and both public outputs all passed. The proof records cut6 as
the live reference for cut7, cut8 and cut9. The Linux suite passed 1,630 tests
with three skips.

The two installed test26 command pairs used opposite run orders on fixed
Linux CPUs. All four runs emitted the same proved cost-46 RTL.

| Logical CPU | First run | Control | Live proof reuse |
| ---: | --- | ---: | ---: |
| 247 | Control | 411.153 s | 309.173 s |
| 248 | Live proof reuse | 334.392 s | 364.813 s |

End-to-end time decreased on CPU 247 and increased on CPU 248.

[Source-bound proof and timing receipts](reverse-live-pair-reuse-results.json)

### Cascaded shared material in ECO proposals

The shared-material operation now accepts `cascade=true` for binary gates
that feed later patch gates. The installed MCP server exposed the Boolean
option and proved and exported a cost-five patch on the three-input XOR
fixture. The flat library returned no candidate for the same explicit
source and target scope. The proof covered the complete revised interface,
including the unchanged second output.

On original ICCAD2021 A test10, both flat-library solvers excluded costs
up to six at the incumbent's three existing repair sites. The wider
tests looked through unnamed frontend aliases to reach other named sites.
The cascaded library also excluded costs up to six with all 251 original
named donors and at most three edits selected from 26 nearby named sites.
That query used 97 assignments, four old-source slots and three binary-gate
slots. The raw-source proof independently confirmed the cost-seven
incumbent before each bounded search.

An eight-case installed application pilot ran both proposal libraries over
the original files with the same 55-second search budget and a cost cap
below each proved incumbent. Neither library produced an improvement.
Both exhausted the bounded test08 library at cost three. The other seven
paired searches reached their respective search deadlines.

CaDiCaL and Kissat independently excluded the identical 97-assignment
DIMACS queries for the fixed three-site flat and cascaded libraries and
for the cascaded library with 26 possible sites.

The wider test10 experiments generated 13 distinct proposals at costs
three, four and six. The original-source checker refuted every patch.
Independent simulation of the actual patch bytes on G1/R2 reproduced
151 distinct new counterexamples. Together with the original 97 inputs,
they form a 248-input witness bank. The original-source equivalence
check also proved the cost-seven incumbent. The wider cost-six
feasibility question remains open.

[Candidate patch bytes, counterexample inputs and witness bank digest](eco-test10-witnesses-248.json)

~~~sh
python -m benchmarks.eco_counterexample_replay \
  --receipt docs/framework/eco-test10-witnesses-248.json
~~~

The release's installed contest commands passed all 44 original cases
within their respective time limits. All emitted artifacts matched the
previously proved bytes, at total costs of 491 for reverse recovery and
152 for functional ECO. The 14 ECO patches received fresh G1/R2 proofs.
The Linux suite passed 1,632 tests with three skips.

[Installed MCP and source-bound test10 receipts](eco-cascaded-material-results.json)

### Original-source proof views

Hierarchy and component-chunk proofs now open a fresh combinational
view of the organizer source. This view skips existing word annotations
and has separate proof links. The regression test verifies a hierarchy
with an invalid on-disk fold annotation and checks that the original
session and file retain their contents.

The installed wheel reproduced the proved bytes and costs for all 30
PA-30 cases and all 14 functional ECO cases. The totals were 491 and
152. All ECO patches received fresh original-source equivalence checks.
The stdio MCP replay of PA-30 test26 independently verified 14
components, 44 input connections and both outputs. It exported the
same cost-46 RTL. The Linux suite passed 1,633 tests with three skips.

A separate PA-30 test27 pilot evaluated six priority-sharing strategies
including the current implementation. Each strategy produced a
source-proved candidate at cost 48, which matched the incumbent.

[Installed results and test27 pilot receipts](original-proof-view-results.json)

### Weighted refinement after specialized recovery

When the weighted-accumulator or priority-affine provider has already
proved the emitted RTL, the portfolio gives its optional weighted
refinement 20 seconds. The selected artifact can still be replaced by
a cheaper result with a complete proof. The existing longer fallback
applies when the first recovery is inconclusive.

| PA-30 case | Logical CPU | First run | Control | Bounded refinement |
| --- | ---: | --- | ---: | ---: |
| test24 | 270 | Control | 118.878 s | 46.255 s |
| test24 | 271 | Bounded refinement | 117.365 s | 47.803 s |
| test27 | 272 | Control | 99.783 s | 28.439 s |
| test27 | 273 | Bounded refinement | 99.361 s | 28.966 s |

Each installed command regenerated the same proved RTL at costs 86 and
48, respectively. The installed stdio MCP server proved and exported
the same bytes for both cases. The 44-case installed replay reproduced
all artifact hashes at total costs 491 for PA-30 and 152 for ECO. All
14 ECO outputs received fresh G1/R2 checks. The Linux suite passed
1,638 tests with three skips.

[Exact wheel hashes, fixed-core pairs, MCP receipts and all 44 results](reverse-specialized-refinement-results.json)

### Packed weighted-accumulator experiment

An offline PA-30 test24 rewrite combines selected nonnegative weighted
terms into one unsigned product. The chosen radix bounds every product
digit before carry propagation. Reversing the packed coefficient order
puts the desired dot product in the retained digit.

The replay proves the exact cost-86 reference against the original
netlist. It independently elaborates each revised component, checks the
multiply operands and digit extraction, and reconstructs the exact
reference by substituting the direct sum. Every candidate preserves the
original positional interface and passes the contest reduction threshold.

| test24 artifact | Source cost | Lowered AIG AND nodes on Linux |
| --- | ---: | ---: |
| Reference | 86 | 32,803 |
| Four packed terms | 85 | 38,281 |
| Six packed terms | 83 | 45,673 |
| Eight packed terms | 81 | 57,852 |
| Nine packed terms | 80 | 66,135 |
| Ten packed terms | 79 | 78,105 |

Replacing test24 with the proved ten-term artifact gives an offline
30-case collection at source cost 484. The installed commands retain the
cost-86 accumulator for its smaller lowered circuit. Linux with the pinned
ARISCA binary proved the raw-source reference and all five rewrites.
macOS rechecked the nine- and ten-term digit identities and generated
identical RTL bytes. The standalone reference replay without ARISCA was
inconclusive. The initial direct ABC comparison for the four-term variant
was also inconclusive.

[Source hashes, proof scope and measured AIG counts](reverse-packed-accumulator-results.json)

~~~sh
NETX_ARISCA=/path/to/arisca python -m benchmarks.pa30_packed_accumulator \
  --out results/pa30-packed-accumulator
~~~

An alternative layout orders the same input and coefficient pairs by
decreasing coefficient popcount divided by input width. The retained
convolution includes only products on or below its diagonal. Exchanging
adjacent terms changes the number of active partial products by the
difference between their crossed width and popcount products. The search
checks the original order and all minimum-partial-product orders for
each contiguous term window. Each layout receives the same independent
digit proof and exact positional interface check before measuring its AIG.

| Packed terms | Source cost | Input-order AIG ANDs | Selected AIG ANDs | Layouts checked |
| ---: | ---: | ---: | ---: | ---: |
| 4 | 85 | 38,281 | 35,218 | 19 |
| 6 | 83 | 45,673 | 40,116 | 27 |
| 8 | 81 | 57,852 | 51,765 | 47 |
| 9 | 80 | 66,135 | 56,889 | 50 |
| 10 | 79 | 78,105 | 62,201 | 25 |

The selected ten-term candidate reduces the active partial products from
4,533 to 3,525. Linux AIG AND count falls by 20.4% and AND depth falls from
134 to 128. The five Linux runs each re-proved the exact reference on the
original netlist. macOS reproduced the five selected RTL hashes and the
ten-term AND depth. [Packing orders and source-bound receipts](reverse-packed-accumulator-results.json)

~~~sh
NETX_ARISCA=/path/to/arisca python -m benchmarks.pa30_packed_accumulator \
  --optimize-order --out results/pa30-packed-ordered
~~~

### Proof-bound packing through CLI and MCP

`pack_weighted_sum` uses an existing complete original-source proof in
the same session. It selects a typed run of constant products in a
parameter-free module. The verifier re-elaborates the retained expression
and checks that its type and the retained operands agree. Yosys
independently checks the unsigned ports, zero-extended aliases, exact
product operands and retained digit. The universal local identity composes
with the baseline proof for all original outputs, including every use of
the rewritten module.

On the original PA-30 `test24` netlist, stdio MCP recovered the exact
cost-86 reference in 46.031 seconds. A second MCP call measured 24 lane
orders in 289.690 seconds and proved a cost-79 artifact with 62,201 AIG AND
nodes. Its exported RTL matched the evidence SHA-256. The CLI used the same
ledger, chose one layout in 1.075 seconds and proved a cost-79 artifact.
Both proofs cover both original outputs.
[Original-source, transport and export receipts](reverse-packed-accumulator-results.json)

### Grouped products across an accumulator

`pack_weighted_sum` also accepts `group_sizes` for non-contiguous positive
products. In `test24` it finds 14 eligible terms, including two products
of unsigned pre-additions. It retains the other four terms and checks their
elaborated widths, signs, and expression structure. The rewrite moves the
eligible terms within a single fixed-width modular addition chain. For each
group the proof bounds the retained and lower convolution digits, checks the actual
pre-adders, and independently checks the packed product and output slice.
The same original-source proof covers both outputs.

| Group sizes | Entry point | Source cost | Linux AIG ANDs | Packing time |
| --- | --- | ---: | ---: | ---: |
| 6, 4, 4 | CLI | 81 | 42,394 | 22.164 s |
| 7, 7 | stdio MCP | 78 | 48,527 | 29.461 s |
| 14 | CLI | 75 | 77,081 | 39.130 s |

The Linux replay recovered the cost-86 reference from the same original
primitive netlist in 42.993 seconds. The cost-78 result uses 22.0% fewer AIG
AND nodes than the previous cost-79 packed artifact. The cost-75 result
gives an offline PA-30 source-cost total of 480 when substituted into the
same 30-case collection. Each exported RTL file matches the SHA-256 in
its source-bound proof and preserves the original positional interface.
macOS independently replayed the three grouped identities and selected
the same exact RTL bytes for all three layouts.
[Grouped packing proofs and exact export receipts](reverse-packed-accumulator-results.json)

### Automatic packing in the installed contest command

`netx-iccad22` now considers automatic packing after it proves the
recovered RTL. It uses up to 25 seconds of remaining contest time and keeps
only a strictly cheaper result with a verified positional interface and
the required gate-count reduction. The command takes the same two paths.

An offline-built Linux wheel ran against the 30 original PA-30 inputs and
all 14 original ECO triples. Each command was pinned to one logical CPU.
The PA-30 output for `test24` changed from cost 86 to cost 75 and the other
29 outputs matched their previously proved bytes. All 14 ECO patches
matched the earlier release and passed fresh whole-output raw-source
verification.

| Track | Verified cases | NetX cost | Matched reference cost | Summed command time |
| --- | ---: | ---: | ---: | ---: |
| ICCAD 2022 A | 30/30 | 480 | 498, RTLREX | 1,280.349 s |
| ICCAD 2021 A | 14/14 | 152 | 431, FunctionalECO | 807.580 s |

For `test24`, the installed command took 54.178 seconds. A separate
installed stdio MCP session rediscovered the accumulator with only the
baseline evidence ID and artifact hash. It proved both original outputs,
spent 1.139 seconds on packing after recovery, and exported the same RTL
bytes as the contest command. The standalone grader also regenerated the
same rewrite and freshly re-proved the reference against the original
netlist in 23.703 seconds, including both checks.
[Wheel identity, all case receipts, and the source-bound MCP readback](installed-contest-autopack-results.json)
