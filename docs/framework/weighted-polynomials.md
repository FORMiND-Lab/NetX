# Exact weighted polynomial backend

The existing investigation operations accept an explicit selector:

    recover_arithmetic(..., polynomial_backend="weighted")
    check_artifact(..., polynomial_backend="weighted")

The default remains "sparse". The application registry publishes the same
selector through CLI and real stdio MCP; there is no separate proof path.
For recovery, max_terms bounds the final materialized PI polynomials when
using the weighted backend. Intermediate implicit term counts are reported
separately. The store is bounded by500000 nodes,500000000 total work,
10000000 per elimination stage,250000 entries per operation/projection cache,
and the existing shared deadline. Collection can temporarily retain both old
and new stores. A bound, unsupported shape or deadline is unknown.

A node means lo + x*hi over Boolean variables and integers modulo2**width.
An edge carries a coefficient and an effective precision. Common powers of two
are divided only while lowering precision; only odd units are inverted.
This avoids treating a zero divisor as an invertible field element. Primitive
nodes normalize their first minimum-valuation coefficient to1. Projection,
canonical interning and cache invalidation preserve this finite-ring meaning.
Addition visits cofactors with an explicit worklist in low-then-high order.
It keeps the same work charges, canonical edges and cache eviction order
for paths longer than the Python recursion limit. Dead nodes are reclaimed
after the allocated store crosses a threshold based on the last compacted
size. On allocation exhaustion, an uncommitted substitution can reclaim
dead nodes from its previous root and try once more within the same stage
budget. The node and total-work limits still apply.
The implementation uses the moment/weighted-edge idea described by
[Bryant and Chen, DAC1995](https://www.cs.cmu.edu/~bryant/pubdir/dac95a.pdf);
the precision-aware modular normalization here is independently implemented.

Fresh exact cut tables and bounded SAT admit the same full-adder identities
as the sparse backend, on the current immutable input view. The elimination
dependency DAG and cycle pruning are shared. After elimination the graph is
decoded to a bounded polynomial containing only that view's independent PIs.
The provider still independently interprets the actual closed RTL, compares
every original output, proves the raw-source/canonical-graph bridge, binds the
source/artifact SHA and checks the remaining operation budget.

The operation does not admit words or solved state. Export still requires an
explicit evidence ID and exact SHA; a receipt is an observation, not proof
admission. Stored overlay assertions do not supply arithmetic facts.

This backend improves representation capacity, not global optimality. Dense
graphs and poor elimination orders can still exhaust its bounds. In the
captured reverse26 base-cone study, it remains unknown; no whole-artifact or
SOTA result follows from small tests or an internal cone certificate.

For a bounded right-shifted polynomial the proof engine can also use the
weighted backend to eliminate the actual gate cone for `2**k * y`. It
subtracts that Boolean polynomial from the unshifted specification modulo
`2**(w+k)`. If the difference depends on at most 15 input bits, a complete
subset zeta transform checks its value on every assignment to those bits.
A difference always below `2**k` certifies the claimed high `w` bits, since
`2**k * y` has zero low bits. The method uses only exact local adder
identities from the supplied bit graph. On an inconclusive range check, the
shift verifier can still synthesize the low bits and check augmented equality.
