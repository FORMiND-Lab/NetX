# Agentic PoC results

Claude sub-agents (no access to netlist sources or the fixed pipelines)
drove the atomic-op CLI (`netx.api.cli`) end-to-end.  Trajectories are the
`log.jsonl` files the CLI writes; every `commit` ran a full CEC inside the
op, so agent claims are machine-checked, not self-reported.

## test17 — parity check against the fixed pipeline

Setup: 938 gates, `in1:31 in2:32 in3:32`, six POs (two 33-bit words + four
1-bit compares).  Baseline `WolfexFlow` (this repo): solved, shared cost
**7**, 11.1 s, 10 CEC calls.  Paper W-d cost: 10.

Agent-loop result: **solved, shared cost 7 — parity with the pipeline,
beats paper W-d (10)**.  28 CLI calls, 11 CEC; all six POs `verified`
(abc proof, not presumed).

| PO | expression | cost | how the agent got there |
|----|------------|------|-------------------------|
| out1 | `in2 - (2 + in1)` | 2 | interpolate, first try |
| out4 | `in3 - (2 + in1)` | 2 | interpolate (symmetry twin) |
| out2 | `out1 > 7` | 1 | search_predicate cex-crept (−792460 → 0 → 1 → 6), agent escalated to fit_comparator (`in1 < in2 − 9`), then re-expressed over the committed out1 |
| out3 | `out1 < -4` | 1 | fit_comparator → re-expression |
| out5 | `out4 > 7` | 1 | proposed directly from in2↔in3 symmetry, try_expr → commit |
| out6 | `out4 < -4` | 1 | same |

egraph() shared the `(2 + in1)` subterm (shared cost 8 → 7).  Two
strategy behaviors no fixed pipeline has: *escalating* from a creeping
CEGIS loop to the exact boundary search after three counterexamples, and
*transferring* solutions across the in2↔in3 symmetry without any search.

## test28 — beyond the pipelines

test28 is unsolved by the WolFEx paper (W-d **and** W-t) and by both fixed
pipelines in this repo: 8 538 gates, twelve 11-bit inputs, six 1-bit POs,
each supported by two disjoint input triples.  Truncated rewriting does not
apply (1-bit POs), the linear comparator boundary search and the
enumerative predicate search both fail — the underlying triple function is
nonlinear.

Agent-loop result: *pending.*

## Mechanisms exercised

- cex-ambient CEGIS: `check` feeds counterexamples into the shared sample
  bank; the agent's refinement loop is "check, then re-run the same fit".
  Observed convergence on test17/out2: `out1 > -792460` → `out1 > 0` →
  `out1 > 3` → `out1 > 7` (equiv) in three cex rounds.
- committed-PO reuse: 1-bit POs re-expressed over solved word POs at cost 1.
- narrow-word fitting via `_solve_mod2k` (new): `fit_linear` solves 4-bit
  test01 directly; both fixed flows previously masked this gap via the PR
  route.
