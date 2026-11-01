# Shared old-driver ECO proposals

`improve_patch` can explicitly enable `source_sharing: true` (default false).
For an authenticated incumbent of source cost2 or3, it searches the strict
cost1 or2 unary specialization. The other improvement modes remain available.
It uses the same application, owned worker, immutable ledger and CLI/MCP
transport as the existing REA-inspired investigation framework.

A patch with only scalar buffers and inverters has cost equal to its distinct
imported old-driver wires plus distinct constant nodes: each output wire's
unit cost is canceled by its unary primitive's minus-one contribution. Both
constant polarities share one literal source: the opposite polarity reads the
new constant target through an inverter. This specialization charges one source
for any nonempty set of constant repairs, and audits the actual emitted text. Thus
many rectification points can share a small source cost. An eight-point cap
can exclude useful patches even at cost1. This specialization considers up to
`sharing_pool_cap` original points together (default512, maximum512), without
the separate `max_targets` limit used by the selected/automatic joint library.
This cap also bounds each considered global support pool. Truncated pools and
all attempted stages remain visible; exhaustion is not global infeasibility.

The proposal program keeps three namespaces separate: original driver values,
new all-fanout target values, and shared source-selector values. Reading a
rectified signal uses its original driver, whose own fanins still receive all
rectifications. Selected constants stop a path. Selected copies/complements
introduce dependencies on at most two shared old sources. Because original G1
is a DAG, any new cycle traverses these sources. Reachability constraints rule
out self dependencies and a two-source cycle while permitting another selected
cut to break a path. Actual patch materialization independently rejects cycles
and ambiguous `_in` namespaces.

The deterministic schedule first uses the selected incumbent's actual imported
signals, then their two original fanin levels, then a bounded global signal
pool. Each stage runs CEGIS over all original public outputs, shares its source
cost across targets, and replays counterexamples on the materialized graph.
The budget is checked between phases and SAT queries; the owned application
worker enforces the hard phase deadline. Large or inconclusive searches retain
the authenticated incumbent.

A programmed UNSAT result only proposes RTL. The parent provider measures its
actual source cost and independently proves both the parsed applied graph and
the raw original G1/R2 composition. Artifact SHA and source hashes must match,
and the proof must finish within the operation budget before selection. No
patch staging changes; the caller must explicitly export the selected evidence
ID and exact SHA. A timeout, wrong candidate or mismatched proof cannot replace
the original proved artifact.

For example, use `improve_patch` with the selected `evidence_id`, its
`artifact_sha256`, `source_sharing: true`, `sharing_pool_cap: 512`,
`budget_s: 600`, and `abc_timeout: 30`, under an outer timeout of900 seconds.
The source-sharing result may contain more than eight outputs even if
`max_targets` is smaller; the independent phase is explicitly enabled and its
own bound is `sharing_pool_cap`.

The semantic regression tests cover a task that needs16 independent repairs
at shared constant cost1, exhaustive finite programs versus independently
materialized patch DAGs and complete input simulation, direct application/CLI/
real stdio MCP, exact export/state/evidence bindings, absent PIs and empty
support, and wrong/unknown/forged-proof fallback. These checks do not establish
public-task optimality, a model performance improvement or SOTA.
