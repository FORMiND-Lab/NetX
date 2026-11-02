# Paired input function proposals

`propose_pi_functions` is an explicit application/CLI/stdio MCP candidate
operation. It reads original G1/R2 and can rectify up to two original PI bits.
It does not stage state, import prior answers or admit an IR/whole-artifact proof.
This development direction was informed by public examples and earlier post-hoc
reference-patch topology diagnosis; results are not blind/held-out evidence.

Directed/random patterns are augmented with up to8 distinct original-difference
models from at most32 round-robin public-output queries. Queries have native
conflict budgets and every model is independently replayed. For each bounded
PI pair, all four forced values are simulated against **every** public output.
If no configuration can match a pattern the pair is skipped for this finite
search. Otherwise the four allowed masks define necessary individual value
conditions and a coupled compatibility condition. These finite conditions are
not an impossibility or equivalence certificate.

Candidate functions use at most three old signals: the old target PI, a raw
PI selector and a stable donor. Small input words (width<=4) supply early
selectors, with a bounded PI fallback if no such word exists. Literal functions
and bounded subsets are included. Gate donors exclude strict original
descendants of either modified input; all old PI reads retain independent raw
values even if both PIs are selected. Dead original logic can supply donors.
This is a finite source/template family and can miss a valid repair.

Input signature classes induce required truth-table entries. A class containing
both required zero and one rejects that variable set. Unconstrained entries
receive a bounded portfolio of exact Boolean completions, ranked by material
template cost; nonessential variables are removed. `max_leaves=1` limits discovery
to constants/copies/complements as an explicit same-source control; defaults
allow up to3 leaves. The function reservoir keeps at most128 candidates per
target by exact standalone template rank. Paired candidates are checked against
the four original configuration masks and ranked by the actual union of shared
imports, constants and material gates. At most eight times the returned-candidate
limit are retained for physical emission per pair. Every emitted patch is
actually applied and all public outputs resimulated.

Each round allocates35 percent of its remaining wall budget to discovery, then
qualifies the bounded portfolio with parsed all-output SAT. Up to4 distinct,
independently replayed counterexamples per round refine sampling. Refuted
artifacts are removed and other candidates are checked against all new models.
An interrupted candidate not checked against every recorded witness is not
returned. A parsed no-difference candidate at cost1 ends exploration early;
this is still not raw-source admission or a general optimality certificate.
Unknown stays unknown. Defaults permit4 refinements; the range is0..16.

Other defaults:120 seconds,64 PI bits,512 PI pairs,256 donor signals,16 selectors,
128 functions per target,16 completions per variable set,8 returned candidates,
256 initial patterns and50,000 conflicts per query. Maximums include128 PIs,
4096 pairs,512 donors,32 selectors,512 functions,256 completions,16 returned
candidates and4096 initial patterns. Each pair has a separate material library
limited to32,768 nodes. The original graphs remain bounded to20,000 gates,
4096 PIs,100,000 nets and128 public output bits, with2,000,000 stored descendant
entries. Native limits/cooperative checks complement the application-owned hard
deadline; function, completion, source and pair truncation remain explicit.

```json
{"operation":"propose_pi_functions","arguments":{"budget_s":120,"max_leaves":3,"max_refinements":4},"timeout":150}
```

Select an exact `/candidates/<index>/patch_v`, stage it with `propose_patch`, then
invoke `combine` for complete graph and independent raw G1/R2 verification.
Proposal records always remain `candidate`/`unknown`, `proof_admission=false` and
`whole_artifact_proved=false`, even if later artifact proof succeeds. Each
candidate and graph-check trace carries its own material nodes and original
variable/truth-table bindings. Per-round assignments, seeds, local equations,
counterexamples, finite portfolios and discarded artifact hashes are retained.

To keep this trace-heavy new operation usable by an Agent, results above32,000
JSON characters use the existing unadmitted candidate-index view: exact cost,
artifact SHA, index and evidence pointer remain inline. Complete immutable
records can be read field by field. Other operations retain their existing
128,000-character threshold. This is a delivery policy, not evidence of model
token savings, causal speedup or SOTA.
