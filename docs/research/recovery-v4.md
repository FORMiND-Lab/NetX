# Recovery iteration v4 — 2026-09-23

This iteration changes recovery, with the verifier held fixed. The acceptance target remains a fresh, uniform 30-case LLM/MCP run. Tool-only fits and results from selected historical pilots are not a 30-case result.

## Method

- `interpolate` actively probes word coordinates, separating high/sign bits. It fits a quadratic modulo the exact output width, compacts it with word extraction when possible, and retains a typed coordinate expression otherwise. A small, explicit control partition is optional.
- `conditional` fixes data probes while evaluating all control assignments symbolically using a bounded ROBDD. Bit coefficients are grouped into typed word slices. Pair probes discriminate products and bitwise interactions. Boundary probes detect carries that are invisible at `(1,1)`, including an intermediate sum that becomes signed before widening.
- Both return hypotheses, replay retained CEX and new samples, and save data points, observations, control diagrams, candidate expressions, hashes and timings. Full-output fits enter Relation IR as `fitted_word` hypotheses; only scoped equivalence checks promote them.
- `derive(target='*')` batches outputs under a shared budget. Full unguarded submissions also produce candidate RTL, bound to the hypothesis hash. Partial and guarded submissions do not produce a full-design RTL artifact.
- The adaptive worker starts with a batch of fast interpolation actions, keeps successful references, and selects conditional, arithmetic, IR or its own expressions for unresolved outputs. It submits a full candidate early and revises from CEX.

No recovery branch selects on benchmark identity, source names, reference RTL, or known expressions. Data and signs come from the anonymous implementation and interventions.

## Validation and limits

The existing suite passed at the first integration checkpoint: 411 passed, 3 skipped. After adding conditional tests, batch derivation, Relation IR integration and the diagnostic command, all 68 targeted tests passed.

Tests exhaust small signed/unsigned circuits, quadratic alias cases, control partitions, bitwise functions, intermediate carry/sign boundaries and Boolean arithmetic. Rare guarded interactions demonstrate that CEX can reject a previously sample-fitting model. Expression expansion, time and memory remain bounded.

Prototype checks proved test29 and test30 candidates with existing Z3/arithmetic backends. Initial test27 o0 was refuted by Z3 despite random agreement; reduction exposed the missing carry/sign relation. Adding generic boundary probes removed observed errors in both outputs, but 60-second proof attempts remained unknown. These are **not recovered/proven cases** yet.

Diagnostic timings for the integrated conditional action (no LLM or formal check included): test27 outputs approximately 0.38/0.21 s, test29 0.06 s, test30 2.19 s. These are individual exploratory measurements, not benchmark latency claims.

Known limits include shifted products, arbitrary intermediate truncations, higher-degree data interactions, missing control choices, and BDD growth. The method is not complete for arbitrary circuits. It must be assessed together with the LLM's other recovery actions and full-design verification.

## Reproduction

The single experiment entry point now includes `recovery-probe`, a uniform **tool-only diagnostic** with independent sample screening and optional proof. It preserves the distinction between sampled candidate coverage and proof. Fresh LLM runs continue to use `python -m exp run`.

- Frozen previous method: `results/ir/worktrees/recovery-baseline-4cc30c2`.
- Previous-method full run: `results/ir/recovery-v4-baseline`, 300 s online + 300 s final proof, two workers, all 30 IDs.
- Tool diagnostic: `results/ir/recovery-v4-tools`; arguments and versions in its configuration.
- Exploratory traces and retained failures: `results/ir/recovery-v4`.

Do not combine the above into one success count. Compare against the already transcribed WolFEx Table II; do not run WolFEx.

## Targeted literature check

Crossref confirmed the identities of Bahar et al., *Algebraic Decision Diagrams and Their Applications* (ICCAD 1993, 10.1109/ICCAD.1993.580054; journal version 1997, 10.1023/A:1008699807402) and Bryant/Chen, *Verification of arithmetic circuits with binary moment diagrams* (DAC 1995, 10.1145/217474.217583; STTT version 2001, 10.1007/s100090100037). This pass read metadata only: no performance or novelty claims are supported by it.

The pinned `tulip-control/dd` README was read as a software reference for Boolean substitution/cofactors, Python/CUDD/Sylvan interfaces, serialization and variable reordering. It is a possible future implementation option, not an installed dependency or measured baseline. Source revision and hash are retained with the diagnostic survey.

Web retrieval returned no usable results and Ignis Books returned a client error; the pass is a bounded supplemental check, not a comprehensive survey. Existing literature evidence remains in `literature.jsonl`.

## Second recovery increment

`shifted` adds scaled probes, bounded sign choices, and constraints on discarded constant residues. It tries quadratic and bilinear probe scales so that narrow inputs do not silently hide coefficients. A failed whole-word model can split high bits from low words; this preserves unusual high-bit weights instead of forcing an unsigned/signed interpretation. Exact buffer/constant simplification identifies repeated output sign bits before fitting. All seven dedicated tests pass, including exhaustive finite-width cases and retained CEX. The full suite after integration passed: **427 passed, 3 skipped**.

This increment is separate from the frozen `da06aba` LLM run. Local shifted probes found candidate relations for test09 and test26 o0; they are not new end-to-end successes. Conditional region/feature composition remains an unintegrated diagnostic because the full test26 o1 model still fails validation. Additional BDD and 60-second Z3 proof diagnostics for test27 also remained unknown; no new verifier is integrated.

The completed frozen `4cc30c2` baseline has **24/30 proved**, **29/30 independent sample-passing candidates**, and **29/30 valid episodes**. Unknown proofs: test04, test09, test10, test22 and test26. Test27 is invalid due to a malformed/oversized captured event and remains in the denominator. The new method must be assessed against this complete baseline, not against a union of historical pilots.

## Inspectable revisions after the frozen runs

Large derived references now expose a root-first, paged typed DAG through `inspect(kind='candidate')`. In structured feedback mode, a retained CEX supplies candidate-node values and a separately observed target value. Internal values are predictions, not established gate correspondences.

`propose(refs=..., replacements={output: {node_id: typed_expression}})` creates a new immutable derived reference with its parent and exact replacements retained. Widths and target scope cannot change implicitly. Shared nodes change at every occurrence; overlapping ancestor/descendant edits and expanded trees beyond the exchange budget are rejected. A synthetic CEX-guided subtraction-to-addition revision is independently proved in tests, while the original reference remains unchanged.

All **431 tests passed, 3 skipped** after this interface change. The `da06aba` and `8c24be2` frozen 30-case runs do not contain this later interface change; no performance gain is claimed for it yet.

The evaluator-only `python -m exp compare` command emits a per-case CSV/JSON/Markdown table and candidate RTL files tied to their evaluated hypothesis hashes. It retains every case, separates candidate submission time from final proof time, and never assigns a proved time to an unknown result. Generated comparison snapshots are under `results/ir/recovery-comparison`.

## Predicate robustness and explicit IR choice

Predicate outputs now try full-width equality/inequality and comparisons in both operand orders before truncated arithmetic templates. Bounded binary-grid and cancellation probes challenge rare predicates that random wide-word data can miss. Probe observations are retained as hypotheses, and the existing structural-node bound remains unchanged. MCP callers can explicitly select the word, relation, egraph or raw view for derivation without stepping through the adaptive fallback sequence.

A broader MAC-comparison grammar was explored in the uniform 30-case tool diagnostic `results/ir/recovery-v6-tools` (23 sample-passing complete candidates, not proofs). It did not resolve test28 there. That grammar was removed from the production change; its patch/tests and run evidence remain under `results/ir/recovery-v4`. The retained predicate changes passed the full suite: **437 passed, 3 skipped**. They are later than both frozen LLM runs and have no claimed end-to-end speedup yet.

The first completed new-method run (`da06aba`, `recovery-v4-llm`) has **30/30 independent sample-passing complete candidates**, **30/30 valid episodes**, and **24/30 full equivalence proofs**. The six unproved cases are test04, test09, test10, test22, test26 and test27. Candidate submission times range from 8.33 to 139.90 seconds; median 19.19 seconds. These times exclude the later independent proof phase and do not establish correctness for the unproved candidates.

The baseline and new runs partly overlapped, and hosted LLM service load was not controlled. Per-case wall times are exploratory observations, not a causal or hardware-normalized speedup estimate. No historical pilot successes are added to these denominators.
