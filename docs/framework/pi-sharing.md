# Globally shared raw PI ECO hypotheses

`propose_pi_sharing` is a fresh original-G1/R2-only candidate operation shared
by the application, CLI and stdio MCP. It selects at most two independent raw
PI sources globally. Each considered original PI, internal gate or output may
retain its driver or choose a constant, a copy or the complement of a selected
source. No incumbent patch, internal correspondence or case-specific formula
is required. Several hundred sites may share the same two imports: the ICCAD
primitive source cost does not charge each BUF/NOT output as a new import.
Both constant values share a single physical literal and complementary root.

Default limits are 120 seconds, 512 target sites, 128 raw PI sources, cost2,
256 learner iterations, 50,000 learner conflicts, 200,000 verifier conflicts,
32 bounded original-difference seed queries and 2,000,000 clauses per solver.
Source ranking uses total public-input fanout across G1 and R2, then original
PI order. Target order is original POs, PIs, then reverse topological gates;
all public outputs remain proof obligations even when initially equal or when
their driver is omitted from the bounded target pool. Every truncation is
reported. The application owns the hard outer deadline; native SAT budgets
and cooperative checks also bound internal work. Both solvers close on every
exit. Unknown native queries do not establish an UNSAT lower bound.

Factored global source slots avoid constructing each source/target pair as a
separate Boolean template. A cost1 query precedes cost2; the cost counts unique
imports and the shared literal. Raw PI reads always use independent original
input values, even when that PI is also changed. Retained old gate drivers
receive the actual repaired fanins. These programs preserve original DAG order,
but the actual emitted patch is still applied and cycle-checked. Each verifier
counterexample must differ on the actual applied patch before entering the
learner, which constrains every public output on that input.

`complements=false` disables copying a complemented raw PI; both constant
values and their physical sharing remain available. It is a controlled smaller
function family, not a change to correctness checking or budgets.

A programmed no-difference result stays `candidate`, `proof_admission=false`
and `whole_artifact_proved=false`. Read `/candidates/0/patch_v` through
`inspect_evidence`, explicitly stage it using `propose_patch`, and call
`combine` for full graph and independent raw-source proof. Search itself does
not stage a patch, modify the mixed IR or admit any semantics. Large traces
use the existing immutable candidate index above32,000 JSON characters.

This family cannot express a general binary gate, arbitrary internal donor,
conditional word transform or cost above2. Finite library exhaustion is not
global ECO impossibility; a sampled lower bound applies only to this pool and
function family. Development was informed by earlier post-hoc reference
*topology* (multiple sites, two raw PI imports, unary phases), not runtime
reference-patch functions. Public-case results are development evidence, not
strict blind generalization, official hardware rankings or SOTA certification.
