# Stateful IR maturity experiment

The completed `function-state-v1-all71` matrix at `787aabc` contains 71 cases,
66 distinct sources and 142 fresh paired episodes, one repetition. All jobs
finished; one FMA IR episode is invalid due to an oversized/invalid agent JSONL
event. No episode was replaced. The target remains unmet.

| Suite | Complete sampled candidates (baseline / IR) | Whole-design proofs (baseline / IR) | Source-capped mean speedup | Matched-source median speedup |
|---|---:|---:|---:|---:|
| ICCAD 2022 | 30/30 / 30/30 | 22/30 / 22/30 | 1.12x | 1.39x |
| Real designs, named cases | 32/41 / 32/41 | 21/41 / 22/41 | 1.08x | 1.13x |

Candidate times use complete independently sampled candidates without a recorded
CEX; they are not proofs. Real-design source-deduplicated coverage is 27/36 per
arm. The speedup confidence intervals include 1x: [0.87, 1.47] for ICCAD and
[0.99, 1.18] for real designs. Neither suite reaches the 2x target. Aggregate
coverage equality also hides per-source regressions, and only one repetition was
run. See `function-state-v1-all71-acceptance/acceptance.json` and `episodes.csv`
under the maturity results directory.

There is a concrete local improvement: IR recovers and proves the complete Ibex
ALU from the candidate submitted at 161.88 seconds. Its earlier candidate fails
`o4`, then formal CEX exposes a remaining `o5` error; the final repair reuses the
other outputs. Baseline has no eligible full candidate for that case. Conversely,
IR fails `tinyriscv_ex_alu`, where baseline has an unproved complete sampled
candidate at 122.92 seconds. The automatic `o2`/`o6` field links in the Ibex trace
appear after an LLM proposal already contains those outputs, so their causal
contribution is unestablished. The complete trace audit counts one raw scoped
feature-fit call in IR, no LLM-authored raw scope templates in either arm, and no
dependency calls. These observations motivate a workflow experiment, not another
speedup claim. `function-state-v1-full-assessment.json` preserves the bounded
assessment and hashes for the two coverage-swapping examples.

## Comparison contract

The baseline may use the same derivation, observation, candidate-reference,
bundle, anchoring, feature-fitting, composition and verification tools as NetX.
It also receives static wire/word coordinates and raw counterexamples. Its LLM
organizes history and selects repairs in the conversation. Each derive/inspect
call starts a fresh semantic view; relations, localized CEX state and dependent
compositions do not persist automatically.

The IR condition retains typed, scoped relations and their status/evidence,
replays CEX, localizes failed relations and recomposes dependent candidates.
`--conditions baseline ir` pairs input, model, repeat seed, budgets and backends.
Both retain raw candidate artifacts and logs. The separate recorded `auto`
portfolio is excluded from these two conditions.

Both arms accept `examples` on derive/check: complete original-input patterns
apply explicitly to one call. Only IR automatically replays historical CEX.
Runs before `1eb4e25` lacked this explicit argument; never splice those baseline
episodes into a comparison with the strengthened interface.

## Inputs and acceptance

`results/ir/maturity-20260923/inputs-v2/` contains 30 ICCAD cases and 41 real-design
names, representing 66 distinct source netlists. Only X-valued
`rocket_rocc_accum_sec` is excluded. `ventus_fmul_s1` is included after removal
of 61 unobservable cells; a structural certificate checks unchanged output cones
under bijective wire renaming. No unknown bit is filled. State-cut SEC inputs
represent arbitrary-current-state outputs and next state, not sequential traces.

The frozen `protocol.json` specifies 180 seconds online, 60 seconds independent
final verification, four workers and no simplification. Full acceptance requires
at least three paired repetitions over all cases, reported separately by suite:

- At least 2x failure-capped mean and 2x matched-success median candidate speedup.
- Bootstrap confidence lower bound above 1x, grouping repetitions/duplicates by source.
- No source-level complete-candidate or proof coverage regression.
- No invalid, missing or unpaired episodes.

`python -m exp acceptance` implements these gates. A failed episode costs its
full online cap. Candidate submission time, independent proof and whole-episode
time remain distinct. Sample agreement and timeout are not equivalence proofs.
Raw expression operator counts in `episodes.csv` are not ICCAD weighted cost;
RTL quality must accompany speed/coverage comparisons.

Final quality is measured separately with `python -m exp quality --manifest ...
--run ... --output ... --timeout 10 --accept-timeout --jobs 4`. Both conditions
use the existing fixed WolFEx reproduction (egg/CBC), with identical budgets and
typed identity checks. The selected parent is the proved hypothesis, otherwise
the earliest independently sampled unrefuted complete candidate; selection never
uses cost. Its submission time remains distinct from the first sampled-candidate
time. Only explicit full-scope verification timeouts can enter under the TO policy;
they remain unproved. Failed simplification retains the parent. Reports include
before/final exported cost, optimizer status, added time, evidence hashes and
WolFEx/user reference costs. The reference values never reach recovery or the
simplifier. Missing/invalid cases have no cost, and paired totals use common
priced cases with source means for duplicates/repeats. ICCAD cost rules are also
used descriptively on real designs. These are not official contest points, whose
numerator requires the minimum valid cost across all teams. Cost review supplements
the original timing gates; the old frozen protocol is not retrospectively changed.

The first completed final-cost audit applies that same 10-second budget to all
142 episodes of `function-state-v1-all71` and all 22 episodes of
`workflow-v3-pilot`. Recovery/evaluation evidence is unchanged. Every retained
final expression has an independently replayed identity to its parent; a TO
parent remains unproved. Results are under the corresponding `*-quality/`
directories, including `quality.csv`, RTL, assignment audits and `audit.json`.

| Recovery matrix / suite | Common priced pairs | Baseline final cost | IR final cost | IR lower / equal / higher |
|---|---:|---:|---:|---:|
| all71 / ICCAD 2022 | 30 | 1096 | 1120 | 3 / 26 / 1 |
| all71 / real designs | 31 | 3731 | 5809 | 6 / 14 / 11 |
| workflow-v3 / ICCAD subset | 3 | 525 | 605 | 0 / 2 / 1 |
| workflow-v3 / real subset | 5 | 885 | 2033 | 0 / 3 / 2 |

Full-corpus ICCAD costs before simplification were 1121 / 1221; each arm has
22 proved and eight accepted-TO parents. The user-reported reference total is
499, not a verified lower bound. IR test14 costs 104 versus baseline/reference
2, test27 costs 397 versus reference 48 (TO parent), and test29 costs 75 versus
reference 15. These results expose compactness failures hidden by candidate
coverage alone. The fixed optimizer reports errors on test21 in both arms and
retains the parent expressions; compact wire emission removes one cost unit.
No optimizer success or optimum is claimed for those two requests.

For the full real suite each arm has 32 priced named cases out of 41, but the
sets differ, so the table compares the common 31 only (26 independent sources).
Source-weighted mean final cost is 136.38 / 212.08. Twenty-one common pairs have
proved parents in both arms; their cost totals are 2142 / 2621. The latest pilot
has six priced real cases per arm but only five common pairs. Thus neither the
full-corpus version nor the latest diagnostic demonstrates a favorable final
cost tradeoff. The next IR iteration must address template compactness as well
as informative CEX use; earlier first-candidate timing alone is insufficient.

## Completed studies

All pilots below use the same nine gate-count-stratified cases and one paired
repetition. None passes acceptance. Source data and uncertainty remain in the
corresponding directories under `results/ir/maturity-20260923/`.

| Run | Revision | Complete sampled candidates per arm | Proofs per arm | ICCAD capped speedup | Real capped speedup |
|---|---|---:|---:|---:|---:|
| control-v1-pilot | af24c65 | 8/9 | 5/9 | 1.35x | 0.92x |
| progress-v1-pilot | 651cb87 | 8/9 | 5/9 | 1.14x | 1.00x |
| advance-v1-pilot | e3e2e30 | 8/9 | 5/9 | 1.40x | 1.02x |
| regions-v1-pilot | 98b94a4 | 8/9 | 5/9 | 1.27x | 1.06x |
| regions-v3-pilot | ca9e410 | 8/9 | 5/9 | 0.97x | 1.07x |
| features-v1-pilot | 3390151 | 8/9 | 5/9 | 1.90x | 0.82x |
| anchors-v1-pilot | 60b74db | 8/9 | 5/9 | 1.21x | 1.02x |

The full `advance-v1-full` study at `e3e2e30` has 142 valid episodes, one per case
and condition. ICCAD has 30/30 complete sampled candidates per arm and 21 baseline
versus 22 IR proofs, with 1.13x capped-mean speedup. The 41 real names have 32
baseline versus 31 IR candidates and 21 proofs per arm. Source-deduplicated
candidate coverage is 27/36 versus 26/36; speedup is 0.94x. This contradicts an
acceptance claim for that version and lacks the required repeated evidence.

## Current mechanism and evidence

The progress ledger combines candidates from all shared tools. Exact structural
word regions preserve mux/bitwise/slice/concatenation edges and explicit LSB-first
scopes. Both arms can register, derive, check and compose local scopes; IR
retains dependencies and advances complete combinations through ordinary
proposal/CEX checks. A local proof never becomes a whole-design proof.

Feature relations fit actual intermediate values on complete original inputs.
Their `relation_ref` binds the parent template and physical scopes independently
of the expanded candidate `ref_id`. CEX evaluate the parent with actual child
values, distinguishing a wrong child model from a wrong parent relation.
Repairing a child can then recompose a retained parent. Independent cut-domain
assignments never enter this feedback loop.

Candidate anchoring proposes internal word scopes by packed simulation of
existing subexpressions. Prefix widths, ambiguity and source evidence remain
explicit hypotheses. Both arms can request anchoring from a hypothesis, derived
ref or bundle. IR also attempts bounded anchoring after partial derivation/CEX.
In `anchors-v1-pilot`, anchors were produced but neither arm requested features
or rebinding; the mechanism did not demonstrate a recovery benefit.

The tool-only replay of eight previous failed candidates exposed features for
six cases/seven affected targets, but automatic feature fitting repaired none.
The new context feedback found three targets where equal actual feature values
have different outputs: no deterministic function of those features alone can
work. It returns paired observations and residual structural input ranges;
this does not prove that every remaining input is necessary. Feature fitting
now uses reversible state-word coordinates, and authored templates may include
those inputs. Tests cover this behavior and explicit baseline parity.

`python -m exp anchor-probe --source RUN --output OUT --fit-features` records
these diagnostics, including candidate/check hashes and scoped repair checks.
They are not fresh LLM timing evidence. The subsequent `feature-context-v1-cex-pilot`
uses the eight old CEX sources plus the repeatedly incomplete divider. This is
a failure-focused development set, separate from representative/full acceptance.

The failure-focused pilot at `a1da02a` has four baseline versus five IR complete
sampled candidates, with three proofs per arm. Its eight real sources have
3/8 versus 4/8 candidate coverage, 1.01x capped-mean speedup and 0.85x matched
median speedup. The single ICCAD case has 1.95x speedup. This selection is not
representative and does not pass acceptance. One recorded IR sequence uses a
feature-dependency collision to elicit an authored contextual template and
then reaches a whole-design proof; this is mechanism evidence, not an overall
speedup claim.

The next revision exposes reversible word expressions and word-coordinate DAGs
while preserving original candidate hashes and editable node IDs. It also fixes
an observed rejection of sibling-output reuse: explicit feature templates may
relate any selected original-circuit signals on the same original-input domain,
with learned dependency cycles rejected. Automatic feature selection/fitting
remains fanin-bounded. A learned function replaces its structural expansion;
the composer checks cycles along selected edges. Wire projections and demanded
slice/extension bits preserve widths and bit order. Cross-cone correlations stay
hypotheses and do not introduce independent cut inputs or causal claims.

`python -m exp feature-probe` replayed two formerly rejected authored requests;
both now pass local equivalence checks on the corresponding original output.
This is a tool-only replay of existing LLM expressions, not a fresh full-design
recovery or timing result. Both experiment arms receive the same capability.

The subsequent `feature-scope-v1-cex-pilot` at `2ddd78f` is also negative:
five baseline versus four IR complete sampled candidates, and three versus two
whole-design proofs. On its eight real sources, candidate coverage is 4/8 versus
3/8, capped-mean speedup is 1.01x and matched-success median speedup is 1.16x.
The single ICCAD case has 1.00x speedup. These selected failures cannot establish
representative performance, and the coverage regression independently prevents
acceptance. The complete report is `feature-scope-v1-cex-acceptance/`.

The trace exposed another submission bug: a local feature candidate covering
exactly the requested output bits was rejected because its scope label differed.
Revision `ff1ac39` binds such aliases by exact ordered bits and guard, exposes
`output_aliases`, and still requires the normal check. Wrong widths, reordered
bits, foreign refs and guard mismatches remain invalid. The fresh
`candidate-alias-v1-cex-pilot` at `7edd2d7` has five baseline versus four IR
complete sampled candidates and three proofs per arm. Its real-source capped
speedup is 0.94x; the coverage regression still prevents acceptance.

Initial word discovery is a separate bottleneck. Thirty-six add/subtract/multiply
drafts using the widest input words found no new computed functions on four
still-incomplete cases. The shared `lanes` primitive instead groups actual input
slices, aligned/strided gates and broadcast masks. Its frozen diagnostic at
`0794944` finds 53 computed scopes, all locally proved, but no full-output model.
This is tool evidence, not full recovery or an IR speedup.

The fresh `input-lanes-v1-cex-pilot` at the same revision has five complete
sampled candidates and three whole-design proofs per arm. The eight real
sources have 4/8 candidate coverage, 0.984x capped-mean speedup (95% source
bootstrap interval 0.837--1.129x) and 1.010x matched median. Its single ICCAD
case takes 67.32 seconds for baseline and 90.26 seconds for IR. All 18 episodes
are valid; this failure-focused one-repeat study does not satisfy acceptance.
Four sources remain incomplete in both arms. The IR ZipCPU result also has
5,424 expression operators, including 4,719 one-bit gate operations; its proof
does not establish compact semantic recovery. This development pilot overlapped
with 0.38 seconds of next-version correctness tests, recorded in its environment.

Revision `26ced45` adds explicit propagation from selected scoped functions.
The parent gate template and child functions have separate identities; a CEX
can refute a child without discarding the correct parent relation. Both arms
can use the primitive and explicitly rebind; IR additionally retains and
recomposes dependencies. Two-generation stateless diagnostics at `98f22ba`
produce 61 locally proved scopes (eight additional words), still no full-output
model. Neither these diagnostics nor injected-error tests measure LLM speed.
The fresh `lane-propagation-v1-cex-pilot` completes with four candidates and
three proofs per arm. Its real-source capped speedup is 1.037x (95% interval
0.977--1.146x), matched median 1.212x; the single ICCAD case has 0.870x speedup.
Both arms explicitly use propagation on two cases, with no propagation API
errors, but five sources remain incomplete. This does not pass acceptance.

The next version recognizes complete AND/OR reductions of selected words as
one-bit predicates. It traces source-bit coverage and De Morgan identities;
mixed-polarity or partial coverage does not become a full-word predicate.
A stateless two-generation development diagnostic finds 64 locally proved
scopes, three more than the preceding version, still no full-output model.
The stateful controller now records attempted source refs and advances up to
six retained functions per derivation when budget remains. Completed progress
skips this work, and attempts survive a session restart. Baseline retains the
same explicit primitive. Tests cover full-width predicate polarity, ordinary
proofs, explicit baseline composition and stateful restart without repeating
an attempt. These results establish implementation behavior, not LLM speed.

The frozen `word-flow-v1-cex-pilot` at `0bd7edc` again has five complete
candidates and three proofs per arm. Its eight real sources have 1.004x
capped speedup (95% interval 0.904--1.124x) and 0.911x matched median; its single
ICCAD case has 1.735x speedup. It remains below acceptance. Short next-version
correctness tests overlapped, as recorded in the environment; no final
repeated-acceptance claim uses this pilot.

Regression tests exposed an availability bug: local publication overwrote the
operation status with the candidate's `hypothesis` status, so composed local
functions disappeared from `available_features`. Revision `acc240a` separates
`status=candidate` from `candidate_status=hypothesis`; the stored candidate and
its proof obligations are unchanged. The isolated `local-availability-v1`
worktree measures that fix before adding pending boundaries. Its fresh nine-case
pilot has five complete sampled candidates and three whole-design proofs per
arm. Real-source capped speedup is 0.948x (95% interval 0.830--1.086x), with
0.977x matched median; the single ICCAD case has 1.156x speedup. The fix restores
availability but does not establish a recovery-time benefit.

Revision `cf61d62` represents exact primitive relations whose peer functions
are still unknown. Discovery may start from input-word identities or selected
functions. Registered operand columns preserve per-bit commutative port swaps;
repeated peers become explicit scalar broadcasts. Both arms can derive the
peer and compose with exact refs. IR retains pending scopes, materializes the
parent relation once children are available, and preserves it through child
CEX repair and restart. No RTL placeholder is supplied for an unknown peer.
The development diagnostic finds 93 locally proved functions and 72 pending
relations across four difficult inputs, with no full-output model. Pending
relations do not count as recovered functions or proofs. The subsequent paired
experiment measures this mechanism together with scoped observations.

The frozen pending-boundary replay at `6ab0a81` reproduces the 93 local functions
and 72 pending relations. A separate `peer-probe` selects peers by descending
width and scope ID, trying the same explicit structural/interpolate/word tools
in fresh stateless sessions. Of 29 attempted peers, eight and their eight
composed parents are locally proved; 35 further peers are deferred by the
selection bound. Source records are hash checked and unchanged. These are
local checks, not full-output recovery or new LLM timing evidence.

Both policies can now observe registered internal regions and output/group
scopes with `observe(targets=[...], word_view=true)`. Responses retain exact
widths and bit order and evaluate the original circuit even if a saved model is
wrong. Scoped samples use unsigned hex strings to preserve wide values through
JSON clients. Explicit observation patterns and derive/check examples accept
hex values; CEX include a lossless original-input replay view. Explicit examples
still require all original input names, whereas grouped observations use their
declared word coordinates. No automatic baseline history is added.

The fresh `pending-scopes-v1-cex-pilot` at `e49bcf8` has four baseline versus
five IR complete sampled candidates, and three whole-design proofs per arm.
Real-source capped speedup is 1.002x (95% interval 0.877--1.121x), with 0.979x
matched median; the single ICCAD case has 1.638x speedup. All 18 episodes are
valid. This remains a failure-focused single repetition and fails acceptance.
Both arms call scoped observation (20 baseline / 17 IR requests), but none
directly targets a returned unknown-peer ID. There are three baseline versus
ten IR derivation requests for such peers and five recorded IR parent
materializations. These counts establish use, not unique recovered functions
or causal speedups. `interaction-audit.json` records the counting definitions.
The large expanded expressions also remain a quality concern: the selected
IR Ibex ALU and ZipCPU candidates have 3,045 and 2,837 operators respectively.

The next revision removes the generator-name restriction on propagation
sources. It accepts any retained computed word with a usable current model,
including authored peers and materialized parents. When a child is repaired,
the controller expands the current dependencies and records a new concrete ref
instead of reusing or suppressing the stale parent expansion. Explicit anchor
calls also advance retained words. The shared primitive and existing action
bounds remain; selection and materialization share the one-second allocation.
A multi-stage regression starts from a wrong authored adder, checks a full
counterexample, retains valid parent relations, repairs the child after restart,
and proves the resulting full output. This establishes behavior on the test,
not benchmark recovery or speed.

Validated implementation: 573 tests passed, three skipped for this propagation
revision; its 18 affected tests passed before the full suite. No tests or
diagnostics overlapped the frozen scoped-observation pilot.

The frozen `retained-flow-v1-cex-pilot` at `e9f1cc2` has five complete sampled
candidates and three whole-design proofs per arm. Real-source capped speedup is
0.921x (95% interval 0.818--0.997x), with 0.808x matched median; the single ICCAD
case has 0.300x speedup. All 18 episodes are valid. Broadening propagation sources
has not demonstrated the intended benefit; the same four difficult sources
remain incomplete in both arms. This development selection is not full-corpus
acceptance.

In that ICCAD pair, both arms submitted the identical first expression at the
same output scopes and received the same CEX. The first eventually proved
candidate appears at 50.63 seconds for baseline and 168.72 seconds for IR.
IR made additional anchoring/propagation requests in between, and its first
CEX response was 15,630 characters versus 942 for baseline. The stored
`cex-path-audit.json` records this observation; it does not establish causality
or whether later submissions were already planned.

The next shared presentation revision archives large batch results and returns
up to eight output summaries with widths, candidate refs, expression-size
summaries and timeout information. Both policies can retrieve exact saved
details using `inspect(kind='derivation', derivation_ref=..., target=...)` or
page the outputs. Order, episode identity and content hashes are checked; reads
never rerun a generator or update historical evidence. A 13-output regression
retrieves all pages after restart, uses the retained bundle in a whole-design
proof, and rejects altered or foreign records. Validation: 575 tests passed,
three skipped; 36 affected tests passed first. The performance effect is not
yet measured.

The CEX path now updates existing relation/progress state without automatically
searching for new anchors. Explicit anchoring remains shared by both arms;
partial derivation may still perform bounded discovery. This separates the
current candidate's feedback from a new search direction chosen by the LLM.
The anchor diagnostic explicitly requests up to three failed output/group
matches and preserves the original full/partial source scope. Tests establish
that checking creates no new candidate refs or region scopes, retained CEX are
still available for refinement, and explicitly requested anchors still support
a proved repair. Validation: 575 passed, three skipped in 38.11 seconds, after
23 affected tests passed. A fresh paired experiment is required before any
performance conclusion about this change.

A focused ABC source review is saved under `work/ignis/adder-ir-survey/` and
its ledger verifies all six artifacts. The pinned `Acec_DeriveBox` path uses
`Ree_ManComputeCuts`: small-cut truth tables identify shared parity/carry
operands, while tree construction tracks bit significance and polarity.
Only the listed function bodies were read; no upstream detector was installed
or benchmarked. A separate legacy detector path has a source-level packing
concern and is not treated as validated infrastructure.

NetX already has local adder identities in `verify/arithmetic.py`. A proposed
next direction is to expose operand/sum/carry word relations before the operand
functions are known, instead of relying only on primitive lanes or guessed
whole expressions. This requires a new recovery interface and generic tests
for phases, carry widths, partial stages and original-domain evidence. Neither
that interface nor a speedup was implemented or established by the survey.

The subsequent `focused-feedback-v1-cex-pilot` at `b330c35` still has five
complete sampled candidates and three whole-design proofs per arm. Real-source
capped speedup is 0.946x (95% interval 0.821--1.023x), with 0.970x matched median;
the single ICCAD case has 1.244x speedup. All 18 episodes are valid, but this
one-repeat failure-focused study remains below acceptance. The same four
difficult sources are incomplete in both arms.

The new `adders` primitive now collects completed local sum/carry identities,
including when a later scan reaches its time bound, and connects them into
word addition templates. Complemented carries/sums, carry-in/out widths and a
final parity stage without an observable carry are explicit. Operands may have
no recovered functions. Both policies retain raw immutable definitions for
explicit rebinding; only IR retains selected dependencies and recomposes them
after operand recovery or CEX repair. New templates do not inherit a whole-design
proof from the local identities. Both arms receive exact wiring refs when the
operands are primary-input vectors. Polarity masks also have lossless hex views.

Thirteen generic tests exercise phase handling, carry widths, shorter operands,
unknown operands, baseline explicit rebinding, IR materialization, restart,
template tampering and ordinary full-output checks. The full suite passed
588 tests with three skips (38.28 seconds); the 13 affected tests were rerun
after adding only polarity display metadata. Real-design usefulness and LLM
speed remain to be measured; `seed-probe` reports arithmetic relations separately
from concrete functions and local proofs.
The frozen `arithmetic-relations-v1-diagnostic` at `1948e22` found 48 scoped
relations across four difficult sources (16, 16, 0 and 16), but no concrete
operand functions, new output hypotheses or local function proofs. All four
matching scans reached a bound. The zero-relation source had 22 scalar
identities; the others had 150, 765 and 166. Counts alone do not establish useful
decomposition. `peer-probe` now accepts arithmetic discoveries, validates their
definitions and ordered scopes, creates fresh episode-bound references and
tests operands with the same structural/interpolation/word tools. It rebinds
parents only after all operands have candidates and reports their ordinary
checks separately. The 21 affected tests pass, including fresh-reference,
source-immutability and tampered-template checks.

The frozen operand probe at `4e659ec` attempted 18 arithmetic relations and
33 distinct operands. Only two one-bit functions were recovered and proved;
no parent obtained all operands. This rejects the interpretation that the
first 48 relations already enable useful word-function recovery. The next
shared recovery change schedules all completed cut-table matches before
speculative SAT matching. The verifier's default scheduling is unchanged.
A regression retains completed exact facts when the later fallback expires.
Validation: 25 affected tests and the full suite (590 passed, three skipped,
38.37 seconds). Real-design effects require the next frozen diagnostic.

The `arithmetic-cuts-v2` diagnostics at `d97b8af` found 64 scoped relations,
including 39-bit chains on the formerly zero-relation source. The operand probe
attempted 24 relations and 43 distinct operand scopes: nine have proved
functions, comprising four input slices and five computed one-bit functions.
No parent obtained all required operands. The longer chains therefore improve
discovery, but do not yet establish useful wide-function recovery.

A focused follow-up reads Section IV of the already verified HOST 2013 WordRev
manuscript. It separates shape-based candidate grouping (arbitrary word order)
from functional bitslice aggregation (carry-direction order). The pinned DAC
2015 WISCAD/WORDREV tree contains a binary and wrappers, without its core
algorithm source. These are distinct works. The assessment and source reading
limits are recorded in `work/ignis/operand-grouping-survey/`; its four-artifact
ledger verifies. No external detector was installed or executed.

The fresh `arithmetic-cuts-v2-cex-pilot` at `d97b8af` is still negative: four
complete unrefuted sampled candidates and two whole-design proofs per arm,
versus five and three in the preceding focused pilot. The additional incomplete
case is Ibex ALU in both arms. Real-source capped speedup is 1.027x (95% interval
0.989--1.091x), with 1.147x matched median; the single ICCAD case is 1.205x.
All 18 episodes are valid. The failure-focused, one-repeat study does not pass
acceptance. Both arms used adders (10 baseline/8 IR requests), derived returned
operands (22/18 requests), and explicitly rebound three relations each. IR
also recorded 17 materialization attempts; these interaction counts are not
new-function or proof counts. `arithmetic-use-audit.json` retains definitions
and source hashes. Before another timing pilot, prioritize useful wide operand
functions and complete parent relations rather than additional relation counts.

The next grouping revision normalizes operand buffer/inverter literals and
uses depth-three fanin shapes in shared word coordinates to choose the two
interchangeable data columns. Carry order still defines bit significance;
shape similarity is never functional equality. Output scopes and novel target
bits receive priority over repeated long prefixes in the bounded result list.
Generic tests permute internal wire IDs while preserving arithmetic semantics
and retain two independent adders under a two-relation budget. The 34 affected
tests pass, followed by the full suite: 592 passed, three skipped in 38.47 s.
The operand diagnostic now separates internal computations from input wiring.

The frozen `arithmetic-shapes-v3` diagnostic at `764a566` found 64 relations.
Its peer probe attempted 24 relations and 56 different operand scopes, obtaining
14 local proofs: six input wiring projections and eight computed functions.
The latter include one 21-bit Ibex mult/div operand and seven one-bit functions;
the previous probe had only five computed one-bit functions. No parent has all
operands. This is a bounded diagnostic result, not new whole-design recovery or
an LLM speedup. The probe still re-sorts displayed relations by width, so it does
not isolate the effect of the generator's new ordering. The next step is useful
wide-operand/parent recovery and an explicit selection-order audit, before
another timing pilot.

The `1f70c29` operand diagnostics keep the same frozen source definitions.
Adding explicit plan-guided conditional derivation in width order leaves the
eight computed/six wiring proofs unchanged. Preserving discovery order with
the original methods instead yields twelve computed/two wiring proofs. Neither
completes a parent. These bounded probes change selection and tool budgets;
they do not establish LLM speedup.

The structural word lifter also depended on gate-pin position. Six new 32-bit
regressions (AND/OR/XOR and their inverted forms) all failed to recover a compact
word when individual input ports were swapped. A shared `circuit/shapes.py`
component now supplies bounded ordering to both arithmetic operand grouping and
WordDAG lifting. WordDAG retains the actual wires and inverter gates; only
interchangeable port order changes. All six regressions now produce compact
formally equivalent expressions without modifying the input netlist. Validation:
58 affected tests, then 599 passed and three skipped in the full suite (38.92 s).

Frozen `word-ports-v1` probes exposed a regression despite those tests: the
previously recovered 21-bit operand disappeared. Width-order computed proofs
dropped from eight to seven (wiring remained six); discovery-order proofs fell
from twelve to eleven (wiring remained two). A five-case, 30-second region probe
also completed no circuit; its output-availability counts are not independent
acceptance. Unconditional shape ordering is therefore insufficient.

The correction adopts the shape proposal only when it reduces the number of
mixed immediate input/gate families across columns; otherwise physical order
is retained. A patch-bound development replay restores the 21-bit operand and
the previous eight computed/six wiring proofs, still with no completed parent.
All six swapped-port fixtures remain passing. Validation: 58 affected tests,
then 599 passed and three skipped in 38.54 s. A frozen replay is the next check.

Frozen `word-ports-v2-operands` at `619b268` reproduces the development result
with an identical code hash: eight computed and six wiring proofs over 56
operand scopes, including the restored 21-bit scope; no completed parent.
The next IR task is connecting discovered arithmetic scopes to demanded outputs
through exact structural templates before their operand functions are known.
Both arms must share the explicit connection primitive; only IR retains its
dependencies and automatically recomposes. Such templates remain distinct from
recovered functions, and feedback must stay in the original input domain.

The shared `connect` primitive now constructs a demanded-output template using
one to six explicit `feature_regions`. Their disjoint internal wire scopes can
have unknown functions; extraction cuts only their drivers and structurally
lowers the downstream gates. No artificial cut assignment enters CEX state.
Baseline supplies the scopes explicitly and rebinds concrete functions; IR can
select retained word relations, retain connections and recompose after repair.
`inspect(kind='template', relation_ref=...)` pages immutable definitions and
bindings before functions exist. Grouped state context expands to original
inputs, and original output bundles remain explicit in the baseline.

Eight connection tests cover wrong-child CEX with a retained correct parent,
restart and full-output repair, reversed bit order, correlated but disjoint
words, rejected overlaps/self scopes, state-word expansion and actual STDIO
calls. The full suite passed 607 tests with three skips (39.54 s); 40 affected
tests subsequently passed after adding original-domain diagnostic observation
checks. `peer-probe --connect` connects each selected arithmetic word to one
dependent output, samples actual word values, and only rebinds/checks a concrete
connection function when its word function is available. This bounded one-word
selection is a diagnostic, not a complete multiword strategy or LLM evaluation.

The frozen `connections-v1` probes at `2f95195` formed no output connection:
24 width-order and 23 discovery-order attempts left roughly 1,500--12,000 gates
downstream of one selected arithmetic word. A single cut did not make the full
output structurally compact. No parent or connection function was recovered.

The next revision retains up to eight forward primitive word steps in the
requested output cone when full lowering fails. These accept unknown source
functions, expose exact peer scopes, preserve projections/inversions and
one-bit broadcasts, and provide input-wiring refs where possible. Only steps
whose ordered bits equal the requested target enter `connections`; others stay
in `steps`. Repeated explicit connection can move through the demanded cone;
only IR retains/recomposes those models. Connect calls skip automatic anchoring
of newly exposed wiring. Tests cover a two-step network around three adders,
with complemented source and NAND output, both policies and optional input-only
peers, ending in ordinary full-output proofs. Twelve connection tests and the
full suite pass: 611 passed, three skipped in 39.98 s. No real-design recovery or
LLM speedup follows from these constructed tests.

Frozen `connections-v2` at `5220b42` exposes 98 intermediate steps in width
order and 73 in discovery order, across 24 arithmetic relations each. All
98/73 sampled checks agree on actual original-netlist values; neither run
has a requested-output template, connection-function proof or completed parent.
Computed/wiring operand proofs remain 8/6 and 12/2, respectively. Each run
rejects one invalid registration. Most steps have only 3--7 bits. The next
experiment groups equivalent primitive families with explicit per-bit polarity
masks to test whether this fragmentation is avoidable; more steps alone would
not establish better recovery or faster LLM inference.

Forward connections now optionally normalize primitive families and preserve
three packed polarity masks (source, peer and output). AND/NAND/OR/NOR share
an AND family via exact De Morgan transformations; XOR/XNOR share XOR. Peer
buffer/inverter chains resolve to physical base wires with their phases in the
peer mask, applied after broadcasting if appropriate. Ordinary lane discovery
keeps its previous grouping. Mixed-phase 16-bit three-adder networks cover
both policies and unknown, input-word or broadcast peers through full-output
proofs; a 97-bit strided truth-table regression checks lossless masks. This
change still needs a frozen real-design replay.

Frozen `connections-v3` at `e49c6fd` produces 30 intermediate relations in each
order (previously 98/73), with maximum width 64 (previously 19). Width order
retains 18 relations of at least 20 bits; all 30/30 sampled checks agree in
each run. Registrations rejected for fanin/scope validation number 3/2. Operand
proofs remain 8/6 and 12/2 computed/wiring, with zero output templates,
connection-function proofs or completed parents. The shared structural
representation is more coherent, but recovery has not yet improved. Next,
exercise bounded multi-step connections and recovery of their explicit peers.

`peer-probe --connect --connect-depth N` now follows explicit words toward the
same requested output, with up to two branches, twelve connection requests and
six levels per starting arithmetic relation, all within the existing 60-second
case budget. It screens original internal values, recovers unresolved leaves,
and rebinds/checks concrete functions bottom up. The default one-step diagnostic
is preserved. The walker has a separate small experiment module; 23 affected
tests cover three unknown adder words, full-output checking, a depth-limited
partial result, persisted reports and invalid budgets.

A focused SYNGAR paper follow-up reads Sections 4.1--4.2 and their failure-proof
definitions: abstract annotations must include concrete execution values while
excluding the expected output. This supports checking relation claims against
actual implementation intermediates; NetX does not implement SYNGAR's AFTA
refinement or inherit its guarantees. Bibliographic and reading-depth evidence
is updated in the literature ledger; temporary extraction dependencies were
removed using their explicit disposable manifest.

Frozen `connection-walk-v1` at `fa618e5` attempts 84/81 connections in width/
discovery order. Its 101/98 original-domain relation screens all agree; each
run rejects twelve scope registrations. Across 99 attempted leaf scopes each,
only one computed leaf is proved; no connected function, requested output or
arithmetic parent is recovered. Following coherent words alone has therefore
not resolved the difficult operands.

The shared authored-template interface now accepts `method='features'`,
`feature_regions={alias:region_id}` and `feature_template` before any operand
function exists. It expands state coordinates and screens the expression using
actual intermediate values on complete original inputs. Returned relations and
sampling agreement remain distinct from candidates and proof. IR persists
separate, artifact-bound relation CEX, compares retained models on those inputs
and rechecks cached/future output candidates against observed original outputs.
Baseline receives the same screening/CEX and may replay inputs explicitly.
Normal output checks remain the only full-design proof path.

Tests cover unknown-child repair without rejecting a correct parent, restart,
a rare input missed by random screening, explicit baseline versus automatic IR
replay, invalidation of cached and future candidates, state coordinates, STDIO,
bad types/cycles and altered evidence. The full suite passes 633 tests with
three skips (42.40 s). `feature-probe --scoped` additionally replays and perturbs
two known structural relations per source case; it tests the mechanism on real
scopes without claiming an LLM found those relations.

Frozen `authored-scopes-v1-diagnostic` at `3f515e1` checks eight known templates
from four real designs (widths 22, 38, 39 and 64) in both policies. All sixteen
original relations agree on samples, all sixteen one-bit perturbations produce
original-input CEX, and all sixteen repairs agree. IR stores eight relation CEX;
baseline explicitly replays them. No output hypothesis or proof is produced.
The new `interactions` report replaces one-off usage counting with a bounded
audit over completed, fingerprint-matched episodes.

A separate open issue is composition reuse: the previously proved 21-bit scope
`region_aa087b1ba84b39ba98c8bf8b` has 630 expression nodes and 345 operators,
exceeding the 128-operator default in `WordRegions.expression`. This can block
automatic reuse of an existing candidate. It is recorded separately from the
frozen authored-template pilot and was unchanged in that experiment.

The fresh `authored-scopes-v1-cex-pilot` at `3f515e1` completes all eighteen
valid episodes over the same nine failure-focused cases. Under conservative
acceptance (excluding candidates with recorded CEX), baseline has 3/9 complete
sampled candidates versus IR 4/9, with two whole-design proofs each. Real-design
failure-capped mean speedup is 1.0627x; matched-success median is 1.1727x and
paired source bootstrap CI95 is [1.0029, 1.1621]. The single ICCAD case, test28,
is 1.2477x. This is one development repetition, not full-corpus acceptance;
neither suite reaches the required 2x threshold.

Both arms author one raw scoped relation on the Ibex ALU, and it agrees on
samples; neither raw relation generates a CEX. Both still fail to recover that
circuit. Each arm receives five forward steps and no direct output connection.
IR also submits six authored templates over concrete functions. Thus the new
interface is used, but this run supplies no evidence of raw-relation CEX repair
improving full recovery. The four persistent hard sources remain incomplete;
tinyriscv ALU has a sampled candidate only in IR. Full candidate/proof timings
and the fingerprint-bound interaction audit remain in the run artifacts.

The next correction counts existing unbound candidate functions as references
for the 128-operator *local expansion* budget. New parent/structural operations
still consume that budget, and every expanded candidate retains the universal
4096-node/128-depth checks before serialization and ordinary verification.
Refuted candidate models remain ineligible. Tests prove a 64-bit word assembled
from scalar XOR lanes can be reused inside a mux, reject a wrong alternative
via CEX, and reject a composition whose repeated references exceed the final
node limit. The full suite passes 636 tests with three skips (42.68 s).
`peer-probe --check-reuse` explicitly republishes recovered operand refs so a
fresh real-design replay can separate availability from composition success.

Frozen `reference-reuse-v1-operands` at `d8e68fe` retains eight computed and six
wiring operand proofs over the same 56 scopes. All fourteen accepted functions
can now be republished, including the proved 21-bit/345-operator function. No
arithmetic parent is completed. This establishes reusable candidate availability,
not new recovery coverage or LLM speedup; the latest LLM timing remains the
earlier `authored-scopes-v1-cex-pilot`.

Explicit feature selection now permits sample fitting in the original input
domain even when a selected word lies outside physical fanin. The low-level
default and automatic feature selection remain fanin-bounded. Every selected
scope must contain valid original nets; final binding checks still reject
dependency cycles. This does not assert causal dependence or equivalence.

`method='features'` with `feature_regions` can now omit `feature_template` to
fit pending word relations before operand functions exist. Results contain raw
relation definitions and actual-input observations, not RTL candidates.
`scoped.py` owns both fitted and authored unknown-scope relations, replacing
`authored.py`. Feature-only collisions remain paired original-input witnesses
and do not invalidate templates that use additional input context. Tests cover
both policies, physically separate equal computations, ordinary full-output
proofs after rebinding, explicit-only outside-cone selection, collisions and
cycle/scope rejection. `feature-probe --include-fits` can replay the prior
explicit fitting failures with their original candidate/timing provenance.

Frozen `scoped-fit-v1-rejected-requests` at `fccd48e` removes the three physical
fanin errors from the prior Ibex ALU requests, but all three fits remain
unresolved. The fourth authored request still exceeds the expression limit:
its 1,325-node template uses the same 508-node function 66 times. This identifies
tree expansion at the candidate boundary as a separate representational blocker.
The next step is bounded shared-DAG serialization/evaluation, preserving typed
operations and original-input proof scope; raising a tree-size limit alone
would not address repeated work.

The candidate codec now preserves large repeated expressions as bounded typed
DAGs, with 4096 unique nodes, 16384 edges and depth 128. Small trees keep their
prior serialization. Topological arguments, complete reachability, declared
variables, operation widths and signed semantics are checked on decoding.
Evaluation, SMT lowering, comparison, revision and dependency traversal avoid
re-expanding shared nodes. Complexity reporting still counts expanded operator
occurrences separately from unique nodes. The failed real template occupies
258 shared nodes rather than 34,787 expanded occurrences, with unchanged types
and depth 36. This storage fact is not a proof of the template's correctness.

Initial codec and end-to-end tests pass; the full suite passes 659 tests with
three skips (44.80 s). Tests include original-input CEX, shared-node revision,
restart and full-output proofs in both policies. The fixed WolFEx text adapter
retains its original 4096 expanded-node bound and returns the original expression
with `encoding_limit` when it cannot encode a DAG safely; its rewrite rules are
unchanged. This remains a simplification limitation, separate from recovery.

Frozen `candidate-dag-v1-rejected-requests` at `48d12b0` replays the same four
actual LLM requests. The previously oversized authored template now becomes a
candidate and proves the complete `o5` output scope of the Ibex ALU. The other
three fits remain unresolved. This is one additional proved output function,
not a recovered circuit or a new LLM timing result. The full original input
checker establishes the proof; the storage conversion itself does not.

A paper follow-up now reads Jiang and Brayton's CAV 2004 Section 3.1 and the
opening sequential caveats in Section 3.2. Equal feature vectors must imply
equal targets over the same input domain for a feature-only function to exist.
Their method uses image-set properties. A possible NetX adaptation is to search
two copies of the original circuit for equal features but different targets,
then independently replay both concrete input vectors. That would give stronger
feedback than waiting for random collisions in wide feature spaces. This query
must not import the paper's sequential-state restriction or turn an unknown
dependency check into a proof.

The fresh `candidate-dag-v1-cex-pilot` at `48d12b0` fails acceptance. Both arms
have two accepted complete candidates and one whole-design proof. Baseline
serdiv is invalid due to an oversized/invalid agent JSONL event; the IR arm
also loses the sole ICCAD case. Reported timing ratios are not usable as a
speedup claim with that invalid pair. The interaction audit records explicit
DAG submissions in both arms; in test28, IR spends 124 calls before proposing
4,136--4,144-node gate graphs that exceed the unchanged unique-node limit.
That trajectory is a regression toward gate transcription, not semantic recovery.

The follow-up removes numeric DAG construction from the model's language guide
and states the same compact word/predicate/control recovery objective in both
prompts. Tools still preserve shared candidate references automatically, and
node/event limits are not enlarged. Conditional BDD output now uses bounded DAG
storage, while relation-variable scanning and egraph size accounting avoid
repeating shared paths. These changes were kept outside the frozen pilot.
The follow-up passes the full suite (662 passed, 3 skipped, 45.78 seconds) and
`git diff --check`; these are correctness checks, not recovery measurements.

The shared `derive(method="dependency", feature_regions=...)` primitive now
implements that two-copy query with the same original-gate encoding as ordinary
checking. It first checks concrete observations, then constrains actual features
equal and targets different. SAT witnesses undergo independent simulation;
UNSAT establishes only the scoped dependency property. A bounded greedy pass
can equate input words to make a witness easier to inspect, without a minimum or
necessary-input claim. Widths, bit order and arbitrary current state are retained.
IR stores episode/scope/hash-bound evidence, exposes it in `refine`, refutes
inconsistent retained models and replays both vectors during later fitting.
Baseline uses the identical query and explicitly replays its returned vectors.
No expression is manufactured by this query. `feature-probe --dependency`
replays original failed LLM requests to test whether the extra feedback yields
usable functions; only new paired model runs could establish a speed benefit.
The implementation passes 670 tests with three skips (46.61 seconds), including
an exhaustive small-domain dependency oracle, active wide-vector witnesses,
unknown/replay failures, retained-feedback restart and the shared STDIO tool.

`dependency-v1-rejected-requests` at `8b5c072` replays the same four requests
without an LLM. For Ibex ALU, `o2` (32 bits) and `o6` (one bit) are determined
by the selected 34-bit sum scope, in 0.101 and 0.106 seconds. The `o5` fitting
request is refuted in 0.143 seconds by two original inputs differing only at
`p0[4]`. Replaying the pair makes that missing-context collision visible to the
fitter. It still finds no relation for these three requests. The later authored
`o5` template remains proved on its output scope; it contains original-input
context, so refuting feature-only dependence does not invalidate it. This adds
zero recovered functions/circuits and no LLM speed measurement. The `o2`/`o6`
observations motivate general bit-field views of selected features, which the
existing fitter searches only through low-bit resizing.

The shared fitter now proposes sample-matching contiguous field projections,
their inversions and zero/all-one reduction predicates on sample-constant field
runs. Direct integer screening avoids spending the existing template budget on
every nonmatching offset; all returned expressions remain ordinary hypotheses.
This applies to any selected feature word and preserves its declared ordering.
The development replay `feature-views-v1-development` recovers and proves the
complete `o2` and `o6` output scopes as `sum[32:1]` and `sum[32:1] == 0`.
It retains the previously proved contextual `o5` template and leaves its earlier
automatic fit unresolved. These are two newly recovered output functions,
zero new complete circuits and no LLM timing measurement.
The full suite passes 677 tests with three skips (46.76 seconds), including
inverted projections, both reduction polarities and wide multi-feature budgets.

The fresh `feature-views-v1-targeted-pilot` at `54c7f2e` evaluates Ibex ALU and
test28 in both arms under the unchanged 180-second online/60-second proof
budgets. All four episodes are valid and use no explicit DAG proposals. IR's
test28 candidate is submitted at 132.680 seconds and passes full-design formal
verification (6.090 seconds independent final proof). Its 138 expanded BV
operators are not an ICCAD cost or a simplification result. Baseline's test28
candidate is refuted on two output flags. Both ALU arms end with refuted complete
candidates: IR still fails `o4`, while baseline's last candidate fails `o5`.
The ALU baseline does use the new field fits for `o2` and `o6`; IR does not use
features/rebind in that episode. Neither arm invokes the active dependency
query. Thus the improved shared primitive is exercised by an LLM, but this run
does not establish an advantage from retained dependency evidence. All workers
use their full online cap; candidate time and worker termination time differ.
The acceptance report remains false: two selected sources, one repetition,
zero matched-success pairs and no real-design success cannot satisfy the full
71-name/66-source repeated protocol. No timing is spliced from older versions.

A trace audit identifies a missing connection in candidate storage: the ALU IR
episode's 84.4-second partial proposal contains `o0/o1/o2/o3/o6`, but only the
tool-derived constant outputs `o0/o1` have reusable refs. The later complete
proposal likewise omits refs for its LLM-authored functions. Such outputs enter
progress but cannot be selected through the ordinary feature-ref path or restored
as region models. Unguarded canonical output proposals now receive the same
scoped refs as tool results, in both conditions. Guarded/reordered scopes are
kept separate; prefixes remain partial. Tests cover selective CEX refutation,
restart, explicit baseline repair and bounded bundle output. The full suite
passes 681 tests with three skips (46.94 seconds). This repairs a storage path;
it does not itself recover an additional circuit or establish a speedup.

The next shared primitive generalizes field fitting from a selected target to
output discovery: `features(target="*", feature_refs=...)` scans bounded output
words using actual feature values. IR performs a small, recorded scan after a
new computed-word proposal or derivation; baseline requests that scan explicitly.
Each sampled parent relation retains its child scope and original-domain
provenance. Wrong child functions may refute expanded candidates while leaving
the relation intact; repaired children then recompose the retained parents.
No SAT dependency proof is implied by this observational scan, and constant
sample vectors do not create field matches. The scan never chooses reference
RTL, source labels or known benchmark expressions.
The first full regression exposed an unnecessary recomposition after an empty
scan; recomposition now requires an actual field link. The word-flow regression
still checks that neither propagation nor field-scan attempts repeat on restart.
The audit also found that SEC proposals expanded into individual state-bit
outputs lost their original reusable word expression. Proposals now retain
`word_candidate_refs` bound to exact ordered next-state scopes, alongside the
original output-bit refs. This gives both policies the same word function for
feature reuse; IR also restores it as a region model after restart. Guarded or
remapped bit scopes do not acquire a canonical group ref. A grouped function
still does not cover outputs outside its original members.
The field-link revision passed the full suite (685 passed, 3 skipped, 47.17 seconds).
The grouped-word extension also passes its full regression (687 passed,
3 skipped, 47.17 seconds), including original-interface equivalence after
reusing the retained word in either policy.

The frozen `field-links-v1-rejected-requests` at `5d4499d` can discover `o2` and
`o6` without specifying either target, using the same four original feature
requests. Six of eight repeated output checks prove equivalence; two `o2`
checks remain unknown at five seconds. The unique scopes are the same two
previously recovered outputs, not eight new functions or a recovered circuit.
The new field-discovery/retention path needs fresh model and full-corpus evidence.

The initial launch omitted `--cases` and selected the legacy first six cases.
Its immutable path `function-state-v1-full` is retained with an explicit
`scope.json` correction: it has 12 valid episodes, six sample-passing candidates
and five proofs per arm, and is not a full-corpus study. The real all71 run
explicitly lists every case and reruns both arms fresh; no prefix results are
spliced into it. A separate launcher attempt resolved the venv Python symlink,
failed to import numpy before creating a matrix, and launched no model episode.
The corrected saved command preserves `.venv/bin/python`. These launch issues
are recorded alongside the run; they are not candidate/proof outcomes.

A direct author-publication listing provides two additional metadata leads:
the ICCAD 2007 interpolation/incremental-SAT functional-dependency paper and
the 2010 journal title `To SAT or Not to SAT`. The downloaded author HTML binds
their authors, venues and pages; neither paper body has been read. No algorithm
detail or performance claim is imported from those metadata entries.

The 2007 author PDF has now been identity-checked and read through Sections
2.1--2.2 and 3.1--3.3, including the DFN dependency theorem, interpolation
corollary, assumption-controlled equalities and conflict-based base selection.
Its two-copy construct directly precedes NetX's current vector dependency
query; no novelty is claimed for that query. The paper also constructs a
dependency function by interpolation, whereas NetX currently returns only the
scoped property or replayed witnesses. A conflict clause can identify a
sufficient base, not necessarily a minimum or unique one. Neither this property
nor a Boolean interpolant is itself a compact recovered RTL design. The journal
abstract link returned 404 and remains metadata-only. Retrieval provenance and
the removed temporary parser are recorded under `survey/functional-dependency-sat`.

The completed-prefix audit at `20260924T120040` freezes 35 evaluated episodes
with event/state/evaluation hashes. None calls raw scoped-feature fitting or
dependency checking. Fifteen ordinary derivation mismatches are visible;
fourteen input patterns already belong to the default 128-sample check bank.
This does not prove the mismatches unhelpful, but it weakens the case for making
duplicate observation caching the next main change. The snapshot is incomplete
and condition counts are unbalanced, so it gives no coverage or timing verdict.

Two method gaps remain candidates for a later iteration: selecting a sufficient
basis from retained scoped functions, and formally checking a raw relation
against actual internal values before its operand functions exist. The latter
would need a distinct relation proof scope, original-input CEX replay and no
promotion to RTL or full-design equivalence. However, neither adds value merely
by appearing in the tool menu: the current prefix never uses those raw relation
paths. A more important interface hypothesis is to turn retained relations,
unresolved operands and localized CEX into a concise next-task description.
Any such workflow must expose the same explicit derivation primitives to the
baseline, avoid per-case expressions, and be evaluated on fresh complete pairs.
No implementation or performance claim is made for these candidate next steps;
the running matrix remains frozen until its full results are available.

The completed FMA IR episode (`rd4c4dbfa2bd6760a`) is invalid after 177.58 seconds:
the runtime records `invalid JSONL event` and `oversized agent event`, exits -15,
and reports verified input integrity with no approval block. The bound is 8 MiB
for an unterminated stdout record. Its last completed MCP call is an anchor
request at 126.46 seconds, with a 3,353-byte server result; the largest retained
agent JSONL line is 81,070 bytes. The oversized record itself was not retained,
so these facts cannot distinguish an oversized generated request from transport
framing or another event producer. Do not call this equivalence failure, assert
gate transcription as its cause, or increase the cap and claim recovery progress.
`function-state-v1-invalid-event-audit.json` preserves the file hashes and narrow
failure evidence. Any later instrumentation should record bounded type/size
metadata without reasoning text. This run cannot pass acceptance, but completing
its unchanged matrix still provides the needed coverage and interaction diagnosis.

The workflow candidate should also distinguish stored functions from stored
attempts. `RecoveryPlan` currently suggests methods from static support/depth;
the semantic action index records automatic propagation/materialization, while
manual failed derivations remain in the raw event journal. A possible next IR
layer is a bounded attempt ledger keyed by exact scope, method parameters,
available function versions and replay-evidence version. A budget-limited or
sample-refuted attempt must not become a proof that an operator family is
impossible; changed inputs, budgets or CEX must permit a fresh attempt.
That ledger could present one next relation/operand task with current widths,
available functions and relevant CEX, while preserving the direct-tool fast path
for easy outputs. Baseline retains access to the same explicit primitives and
raw artifacts and organizes attempts manually. This is a proposed workflow
experiment, not a measured speedup. It should be evaluated only after the
completed full-corpus interaction audit; adding another
unused tool or silently denying tools to baseline would not test the IR goal.

The next workflow implementation lives in `netx/agent/attempts.py` and `tasks.py`;
the completed frozen matrix above does not use it. Each manual
derivation records its primary outcome before automatic controllers run, with
request/scope, requested budget, seed, feature identities and replay/function
revisions. Only the latest 128 attempts enter the semantic index; immutable
artifacts remain available. Batch scopes without individual outcomes are not
treated as attempted. Explicit retries are never blocked. `inspect(kind="task")`
and returned `next_task` describe a complete candidate, a refuted relation, a
missing operand function, or another bounded shared-tool step. Reading a task
does not derive, request new graph expansion, compose candidates or run a solver.
Grouped/list batch outcomes retain their exact scopes, unvisited scopes do not
become failed attempts, and reaching the task traversal bound leaves dependency
availability explicitly undetermined. Nineteen targeted tests and the full suite
(706 passed, 3 skipped) pass after the timing matrix terminated. This validates
implementation behavior; fresh paired LLM experiments are still required.
The interaction report also counts whether the immediately following MCP request
matches a task suggestion after API-default normalization. This descriptive
metric does not establish a causal speedup.

The author abstract of *Synthesis Through Unification* (CAV 2015) provides a
methodological comparison: it separates synthesis of smaller parts from their
combination through a unification operator. The initial abstract-level reading is recorded under
`survey/unification-workflow/`. A later author-PDF reading of Sections 3--4 and
Algorithms 1--2 is in `survey/unification-methods/`: it distinguishes individual
input infeasibility from joint constraints that require expanding symbolic holes.
NetX does not implement that unification mechanism. Its task ledger does not by
itself exclude program families, and no completeness or performance result is
transferred. The temporary PDF parser was removed without installation.

## Workflow pilot and word-scope correction

The fresh `workflow-v1-pilot` at `d7b6f03` completed 22 valid episodes on the
original nine diagnostic cases plus the two full-run coverage swaps. Baseline
has 9/11 complete unrefuted sampled candidates and IR has 8/11; both have five
whole-design proofs. Capped candidate speedup is 0.73x on the three ICCAD cases
and 1.02x on the eight real cases. This selected, single-repeat study fails
acceptance and does not replace the all71 result.

The IR produced 245 task suggestions. Seven immediately following calls match
all normalized arguments; another 65 match when only timeout is ignored. Thus
low exact-match counts do not imply the tasks were unused. In test27 the model
repeatedly requested tasks and derived recommended operands with a one-second
budget. Its 85 manual derivations descended into many individual bits before
late whole-output conditional calls produced a sampled candidate at 158.21
seconds. Those two late calls use 12 and 14 controls. The plan exposed at most
eight suggested controls even though the shared conditional primitive accepts
32 control bits. A separate `workflow-v2-control-probe` invokes that existing
primitive with its default scalar-control selection and obtains a full sampled
candidate in 1.41 seconds. This is a tool-only diagnostic with 512 independent
screening samples, no formal proof, and no LLM timing claim.

The next workflow keeps unknown word operands intact instead of defaulting to a
queue of their bits. It retains the explicitly selected scope across calls and
restart; original next-state CEX are mapped back to their word coordinates.
Focus is caller intent, not a semantic assertion. Direct fitting history is no
longer reset by an unrelated new function; new replay evidence still permits a
fresh fitting suggestion, and explicit retries remain available. Shared plans
now expose `conditional_controls` within the 32-bit limit, alongside the older
short list, with heuristic evidence and omitted controls. Both policies receive
the same hints. Structural batches report scopes actually visited, and an
unsuccessful structural lowering is retried when explicitly requested rather
than cached permanently as absent. Thirty-five focused tests and the full
suite (718 passed, 3 skipped) pass; LLM benefit remains unmeasured for this change.

Runtime diagnostics now preserve bounded size/hash/position metadata for
malformed events, including an explicit observed-prefix label when an oversized
record is interrupted. No payload text or producer inference is saved. The
original 8 MiB unterminated-record bound is unchanged. These diagnostics improve
failure evidence; they are not recovery or equivalence improvements.

The completed `workflow-v2-pilot` has 22 valid episodes. Baseline has 10/11
complete unrefuted sampled candidates and six whole-design proofs; IR has 9/11
and five proofs. Capped candidate speedup is 1.596x on the three ICCAD cases
and 0.953x on the eight real cases. The real-design confidence interval includes
1x. This selected single repetition fails acceptance. In test27, IR manual
derivations decreased from 85 to 11 and sampled candidate time from 158.21 to
61.68 seconds across versions, but that observation does not establish a causal
speedup. Both v2 test27 candidates remain unproved.

Ibex exposes another workflow gap: after a feature fit for `o5` fails around
122 seconds, the next task returns to generic structural search. No active
dependency query follows, and the first complete proposal arrives around
168 seconds. Its CEX and the next proposal's CEX were already among available
observations. Comparing those proposals shows only `o5` changed; a suspected
silent `o4` replacement is unsupported. The v2 baseline proves a candidate,
while IR has no eligible complete candidate. The assessment and interaction
evidence are saved in `workflow-v2-assessment.json`.

`netx/agent/relation_tasks.py` now carries the latest failed explicit feature fit
into the next task before generic structural descent. It preserves exact
ordered target/feature scopes and suggests the existing shared `dependency`
primitive. Retained refutations expose paired original-input witnesses for
context repair; `determined` asserts scoped existence only, and `unknown` does
not repeatedly trigger the same automatic suggestion. Explicit retries remain
available. A subsequent authored fit, a changed basis, or an available parent
relation supersedes the stale task. Reading tasks never runs fitting or solver
work. Baseline retains the same explicit tools and can manually replay either
witness through `examples`. This is an implementation change awaiting fresh
paired evaluation, not a demonstrated speedup.
Thirty-six focused tests and the full regression (726 passed, 3 skipped in
48.13 seconds) pass before the next timed experiment.

`checkpoint.json` records
current revision, active run and next steps. Literature evidence and reading
limits are in `literature.jsonl`; no published speedup is transferred to NetX.
