# IR exploration

> Historical IR experiments: the active implementation was replaced with PoC on
> 2026-09-29. See [the migration record](../poc-migration.md). The original
> code remains on `codex/ir-before-poc-20260929`; results below retain their
> original versions and are not measurements of the replacement.

The `ir` branch studies counterexample-guided semantic recovery with independent
word-dataflow, relation-graph, and e-graph representations. The initial scope is
two-valued combinational circuits and register cuts with arbitrary current state.

## Evaluation contract

- Primary online budget: 300 seconds, including parsing, IR construction, model
  calls, observations, and online checks.
- Anonymous implementation only; reference RTL and identifying metadata stay
  with the evaluator. Each model episode starts with fresh context.
- Independently screened candidates and formally proved candidates are reported
  separately. Final proof has a separate 300-second budget.
- First protocol trial: six circuit categories, raw-netlist baseline plus three
  IRs, 24 episodes. This is a smoke study, not a statistical ranking.
- Follow with three independent repetitions and CEX/feedback ablations.
- At most two frozen representative cases receive a 24-hour symbolic-recovery
  budget. Verification time is never used as a proxy for recovery time.

## Milestones

1. [x] Exact semantics, strict verification, normalized inputs, dataset inventory.
2. [x] MCP protocol, isolated recovery worker, replayable baseline.
3. [x] Independent word DAG, relation graph, and e-graph implementations.
4. [x] Protocol trial, repeated runs, CEX ablations, bounded adaptive action selection.
5. [ ] Hard-case evidence, limits, and the next research decision.

The low-level observation and checking contract is shared for fairness. Word
grouping, intermediate relations, rewrites, and candidate ranking remain owned
by each IR. Guessed equalities must not poison permanent e-graph classes.

## Literature

`literature.jsonl` records verified bibliographic identity, evidence depth,
applicability, and limitations. Update it when a failure or new circuit family
changes the research question. Retrieval convenience is not a ranking criterion.

Direct neighbors now include Gate-Breaker (LLM netlist-to-RTL), ReBERT (BERT
bit-to-word grouping), and the 2026 survey of netlist reasoning. LLM/SMT CEX
loops and typed property IRs for RTL repair also have prior examples. Neither
LLM recovery nor an IR+CEX loop alone is a novelty claim. The hypothesis to test
is whether precise netlist relations, localized CEX revision and adaptive
recovery/proof choices improve time and coverage under the same evidence
contract. Abstract-only records do not establish comparable proof criteria.

## Reproducibility and housekeeping

The [real-design study](real-design-20260923.md) evaluates 40 supported inputs
from the converted 42-case suite. It records fixed-budget relation-IR iterations,
anonymous state-word coordinates, candidate/proof distinctions, template costs,
duplicate inputs and unsupported netlists. Full timing and candidate evidence
remain under `results/ir/real-design-20260923/`.

The earlier [ICCAD 2022 measurement](iccad2022-results.md) covers all 30 circuits with
one frozen relation/adaptive episode per circuit. It records 14 full proofs,
15 sample-agreeing but unproved cases, and one refuted case. Its per-case
timings are compared with WolFEx's published Table II; WolFEx was not rerun.
This evaluation is separate from the earlier smoke and repeated development
fixtures. The report retains candidate time, actual total time, proof scope,
expression size, and the different success criteria of the two methods.

The [frozen recovery comparison](measurements/iccad2022/recovery-comparison.md)
includes `recovery-v5-llm`, with 24 proved and 6 unproved full candidates.
Its [ICCAD 2022 RTL costs](measurements/iccad2022/recovery-v5-cost.md) total
1204 across the unchanged 30 exports. Every export meets the 70% cost-reduction
threshold; that threshold does not establish equivalence. The cost report uses
the May 12, 2022 rules and the original input's primitive-instance count.

[Post-recovery semantic simplification](semantic-simplification.md) now uses the
fixed local independent WolFEx reproduction (Rust egg/CBC) after acceptance.
This is not author source. Research focuses on LLM template quality, recovery
latency and CEX refinement with a fixed optimizer.
Timeout acceptance is explicit and never upgrades an unproved parent.
The earlier [frozen NetX simplification measurement](measurements/iccad2022/simplification-v1.md)
reduces total cost from 1204 to 1035 across the same 30 candidates; 19 improve.
All selected parent identities are rechecked. The corresponding rewrite-only
ablation totals 1051; neither result establishes globally minimum RTL cost.
These historical results do not measure the new default adapter.

MCP integration belongs in `netx/agent/`; reusable simplification, cost and the
native optimizer belong in `netx/simplify/`. Experiments, reports and diagnostics
belong in `exp/`; inventory and preparation belong in `benchmarks/`.
The experiment entry point is `python -m exp` (or `netx-experiment`). Historical
measurement snapshots retain the commands and hashes of their original revisions.

Commit code, small fixtures, manifests, dependency locks, and concise reports.
Keep large generated files and per-run observations under ignored `results/`.
Retain candidate expressions, replayed CEX, configuration, versions, hashes,
timings, and solver outcomes. Delete only reproducible scratch artifacts; never
delete raw benchmark data or the evidence needed to audit a reported result.
