# Word-coherent ECO candidate proposals

`propose_word_rewire` adds a word-granular discovery method to the existing
explicit ECO2021 portfolio. It reads original G1/R2 only; R1 remains an
available problem input. There is no incumbent patch, prior model answer,
case-name lookup or hardcoded target/support template in the runtime method.
The public development cases informed this research direction, so its results
are not held-out or strictly blind evidence.

A finite portfolio maps complete input words by identity, reversal, rotations,
adjacent-bit/byte swaps and optional complements. It also swaps equal-width
words and tries common transformations on all bounded words together. Every
map is bijective over original PI sources. Source words wider than256 bits are
not permuted; the whole graph remains limited to4096 PIs and20,000 gates.

Under each PI hypothesis, packed simulation evaluates every original gate,
including initially dead logic. Old PI reads retain the original raw inputs;
old gate drivers use the repaired PI values. Directed zero/one, one-hot,
one-cold and paired patterns supplement seeded random assignments. Sampled
signatures propose constant, unary and any essential two-source Boolean
correction at public output points. These corrections can reuse the original
output drivers with repaired fanins through `_in` imports. Every public output,
including initially equal outputs, remains an obligation.

When a PI map leaves several output corrections, the search can share
them through a driver in their common fan-in. It tries an unchanged output
as a control for the override. It can keep a direct unary tap on the old
driver and complement the remaining output phases. Candidates still go
through complete all-fanout application and the same proof operations.
On ICCAD 2021 `test13`, this reduced the fixed patch cost from 39 to 38.
The macOS fixed workflow and stdio MCP emitted identical patch bytes.
Independent raw-source CEC proved the applied patch against R2.

An actual scalar patch is emitted with original physical names and all-fanout
semantics. Full graph application rejects cycles/ambiguous targets, then the
actual composed graph is resimulated over every public output. Actual source
cost orders a bounded beam of retained candidates, with globally shared imports
and material gates. The result stays `candidate`/`unknown`, never changes the
saved solution and never enters the IR. Sampling is not equivalence; even a
candidate with all sampled outputs matched must be explicitly selected, staged
using `propose_patch`, and checked using `combine` with complete graph plus
independent raw G1/R2 verification. The test suite deliberately feeds weak
samples and checks that a false candidate remains unadmitted and is refuted.

Defaults are60 seconds,128 profiles,128 old source signals, beam8,1024 patterns
and8 returned candidates. Maximums are512 profiles,256 source signals, beam16,
4096 patterns and16 candidates. There are at most128 public output bits and
32,768 hash-consed material nodes. A signature retains at most32 source
formulas; each output retains at most8 options. Profile, source and beam
truncation can miss a valid or cheaper repair. Profile matching and lower source
cost are heuristics, not global optimality or impossibility claims. Cooperative
checks bound phases; the application-owned worker provides the hard deadline.

When the whole-word profiles find no candidate, designs with up to 64 input
bits can also try a single raw-PI inversion. The fallback matches output
phases to existing old-driver signals and attempts corrections involving the
old output and one two-input product at up to two residual outputs. These
profiles share the existing profile cap, sample replay and proof boundary.

The same operation is available through application, CLI and stdio MCP:

```json
{"operation":"propose_word_rewire","arguments":{"budget_s":60,"max_profiles":128,"support_cap":128,"beam":8,"patterns":1024,"max_candidates":8},"timeout":90}
```

The caller may read `/candidates/0/patch_v` via `inspect_evidence`, then explicitly
stage that text and invoke `combine`. Original immutable proposal evidence
remains a candidate even if a later artifact check succeeds. This is a finite
word-input/output-gate heuristic, not a complete general word-level ECO solver,
full NPN paper reproduction, contest-hardware measurement or SOTA declaration.

## Observed word order and counterexample refinement

Before the fixed permutation portfolio, the operation can propose an input-word
map from finite impulse/pair experiments on the original G1/R2. For at most8
input words of width3..64 it tries one-active/one-inactive inputs against fixed
backgrounds. Unique single-point response codes and pair responses must yield
a transitive total order within each circuit. Matching ranks proposes a PI
permutation/phase even when the ordering is not a built-in reversal or rotation.
The complete public output vector supplies each observed code, without using
port names as a priority template. These observations are hypotheses, not a
universal priority-operator certificate; independent artifact proof is required.

Defaults also permit2 refinement rounds and50,000 conflicts per parsed-graph
query. At most32 queries and4 new distinct counterexamples per round are used.
Every SAT counterexample is replayed on the actual composed graph and R2 before
it can refine packed signatures. Refuted artifacts are removed, remaining
unqualified artifacts are checked against the new examples, and the same
bounded profile/source/beam search reruns. Additional examples can exceed the
initial pattern count by at most4 per qualification round. Native unknown is
never UNSAT. `max_refinements=0` disables this qualification/refinement for an
explicit sample-only control.

A candidate whose actual parsed all-output graph has no SAT difference is
ranked ahead of unqualified candidates, then by actual cost within each class.
It still has `whole_artifact_proved=false` and `proof_admission=false`: independent
raw-source validation is a separate mandatory step. The graph-check trace
retains selected physical plans, exact artifact SHA, scope, conflict budget and
replayed witnesses. If a deadline interrupts witness filtering, an unqualified
candidate not checked against all recorded witnesses is not returned. Old
proposal evidence is never retroactively upgraded by a later artifact proof.
