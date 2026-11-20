# Shared old-driver and Boolean material hypotheses

`propose_shared_material` is an explicitly invoked candidate operation in the
common application, CLI and stdio MCP registry. It does not change a default
recovery flow or stage a patch. The original G1/R2 inputs are its only problem
inputs. Up to four original old-driver imports and three shared binary gate
roots may feed any of up to512 considered original rectification points.

Each target keeps its original driver or selects a constant, either phase of
a source import, or either phase of a shared gate root. Roots cover all ten
essential two-input functions: five complementary truth classes and an output
phase. Distinct source slots and distinct ordered root descriptors remove
permutation and complement duplicates. Each selector implies a prefix OR of
its preceding slot's smaller choices. The shared prefixes keep the number of
order-constraint literals linear in the number of choices per slot.
All enabled imports and roots must be used. In the flat library, the encoded
cost equals the union of imported signals, material binary gates and one
physical literal. BUF/NOT outputs do not add import cost, and both literal
polarities share one dependency-free constant target.

`cascade=true` also allows a binary gate to read the output of an earlier
patch gate. The four-import and three-gate limits still apply. Gate operands
record earlier gates as `["gate", index]` so their identities survive source-slot
padding. Source-cycle checks follow these references transitively. The
response records both the modeled cost and the realized cost when
materialization folds redundant gates.

Old PI imports always read raw external values, including when that PI is also
rectified. An old gate import reads its retained driver with repaired actual
fanins. It may depend on another rectification. Reachability starts at each
selected old source, follows original fanins, and switches at selected targets
to their source/root dependencies. Self-dependencies and every simple directed
source cycle of length2/3/4 are forbidden. Four sources have20 canonical cycle
clauses. Reach flags admit the least reachable closure, so another constant
cut may legitimately break a path. The emitted patch is still actually applied
and cycle-checked; programmed semantics never admit a raw-source artifact.

`source_bits` and `target_bits` optionally restrict the search to explicit,
unique original G1 net IDs. Get IDs from the session's circuit inspection;
they are hypotheses, not correspondence or function facts. Empty source_bits
is a constant-only search; explicit target_bits must be nonempty. Both lists
are bounded by their respective caps. raw_only rejects internal source hints.
A bounded pool may omit a repair; a wrong scope or native unknown establishes
neither ECO impossibility nor a proof. Every public output remains constrained,
including initially equal outputs and outputs outside the selected target set.

`max_repairs` optionally bounds how many sites in that pool can receive new
drivers. The learner and verifier enforce the same bound. It leaves the patch
cost formula and all-output proof obligations unchanged. Its default of 512
permits every site in the largest supported pool.

In a public ICCAD2021 test02 development check, both searches used only the
original inputs, two old-driver slots, no binary roots and a 60-second search
budget. Allowing every site returned unknown. Setting `max_repairs=4` emitted
a cost-2 patch that passed application and raw G1/R2 equivalence. The bound
was chosen after inspecting the topology of an earlier result. The search
received no reference functions or site names. The result reproduced on
both macOS and a one-vCPU Debian ARM64 guest. On Debian the four-site arm
finished proposal and proof in 25.85 seconds.

Without explicit lists, sources are bounded original PIs followed by public
outputs and reverse-topological gates; targets are public outputs, PIs and
reverse-topological gates. Defaults are120 seconds, source_cap256,
target_cap512, four source and three gate slots, cost<=8,256 learner queries,
50,000 learner and200,000 verifier conflicts per native query,32 original
difference seed queries and2,000,000 clauses per solver. The application owns
the outer hard deadline. At a maximum or incumbent cost bound, native unknown
queries resume the same incremental learner within the budget; learned clauses
survive and unknown never becomes UNSAT. Verification may resume for up to16
bounded calls. Solvers close on every exit.

Returned candidates retain cost, exact artifact SHA, source/root program and
material DAG. They stay candidate, proof_admission=false and
whole_artifact_proved=false. Read the selected `/candidates/i/patch_v` using
inspect_evidence, explicitly propose_patch, then combine for complete graph
and independent raw G1/R2 source proof. No overlay/IR function is admitted.
Traces above32,000 JSON characters use the immutable candidate index.

The search covers a finite old-driver and binary-gate library. Development
was informed by post-hoc public-reference
*dependency shape*. A separate historical fixed-program witness checks whether
the encoding can represent an already known artifact; it is excluded from
all discovery and Agent success counts. Initial automatic test10 searches and
structural-source focus trials remained unknown. Scope hints improve the
small synthetic search, but no Agent token savings or contest speedup follows
from that fact. New controlled Agent and official resource evaluations remain
necessary.

`unary_boundaries=true` derives a smaller pool from the original G1 graph.
It rectifies inverter and buffer outputs and uses their original fanins and
raw primary inputs as candidate imports. With `raw_only=true`, it limits
imports to primary inputs. It starts search at `max_cost` and retains the
same all-output CEGIS, cycle checks, and independent patch proof workflow.
The request supplies either this derived pool or explicit source and target
bit lists. The response records the pool sizes, bounds and truncation.

# Improving a proved patch

`improve_patch(shared_material=true, evidence_id=…, artifact_sha256=…)` ties
the search to the selected proved patch. The target pool starts with the
incumbent cuts and adds immediate original fanins and fanouts. The source pool
starts with incumbent imports and cuts and adds two original fanin levels.
`pool_cap` bounds each pool. If the incumbent cuts alone exceed the cap, this
phase returns unknown.

The solver first searches at the smaller of 8 and one below the audited
incumbent cost. Each proposed patch must pass fresh whole-graph and independent
raw-source equivalence before it can replace the incumbent. This search is
opt-in and keeps the selected incumbent available if no cheaper artifact
proves.
