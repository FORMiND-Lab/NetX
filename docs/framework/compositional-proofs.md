# Actual hierarchy certificates

Mixed word replacements can be easy to prove locally while an expanded
all-output gate miter times out, even when the words are independent.
`finalize(mode="mixed")` first tries a compositional certificate for every
nonempty set of replacements. This applies both to independent arithmetic
blocks feeding residual gates and to dependent word computations. The full
output checker remains a fallback when a local certificate is unavailable.

Acceptance requires three independent obligations against the exact emitted
artifact hash:

1. Replay every original group and replacement in dependency order. Original
   gate semantics, native widths, signed views and saved proof context are
   rechecked; stored proof labels alone are insufficient.
2. Parse and prove each actual emitted component module against its expression.
   The affine checker uses an independent Yosys word-level frontend and exact
   coefficients over original input bits modulo the output width. Constants,
   signed/unsigned input views, native slices, linear arithmetic and constant
   products are supported. Narrow truncation of arithmetic, nonlinear products,
   state, cycles, floating nets and unknown bits cannot be approximated into a
   proof. Unsupported components may use the existing complete bounded checker.
3. Abstract component outputs as independent inputs on both sides and compare
   the residual original graph with the actual flattened public wrapper.
   **Every actual component input bus is also an observed output of this
   comparison.** Checking only final outputs would miss incorrect input wiring
   hidden behind abstract component outputs. Widths, bit order, public ports,
   component multiplicity, PI/cut overlap and residual logic are checked.

Only all obligations proved yields `proved`. A failed component certificate or
free-cut wiring counterexample is `unknown` at the whole-artifact boundary:
local differences may be unreachable or cancel in the complete design. The
existing full-output route remains a fallback; a local failure alone cannot
refute an otherwise equivalent artifact.

The affine checker interprets the specification directly from the integer AST;
it does not compare emitted text with another copy of the same emitter. Cell
arithmetic is normalized only at a precision that preserves the required low
bits. Coefficient equality is a universal identity, not a sampled fit. A
nonzero difference provides a raw input-bit counterexample when normalization
is supported. Small signedness/width cases are independently cross-checked by
exhaustive simulation of synthesized actual gates.

This proves equivalence to the canonical original bit graph. Benchmark audits
may additionally compare a raw-source Yosys frontend with that graph, as in the
test24 experiment; this extra audit is reported separately. Combinational
certificates do not establish reset-based sequential or four-state equivalence.
Backend limits apply per proof; application workers retain the hard overall
call deadline. Actual source RTL cost remains a separate acceptance criterion.


Before SCA eligibility and backend invocation, a bounded integer-range pass may
remove an explicit cast only when all possible operand values already lie
inside its signed or unsigned range. The pass understands native input domains,
constants, addition, subtraction, multiplication, negation, bounded powers and
nested casts. For example, the sum of two unsigned 11-bit squares fits in 23
bits; an explicit 23-bit cast on that sum is an integer identity. A 22-bit cast
is not and stays explicit. The IR, persisted word definitions and emitted RTL
keep their original casts. Native signed inputs and explicit signed one-bit
casts have distinct semantics. Node/depth/integer-size limits and unsupported
operations retain the original expression or an unknown range. No reachable
cut relationship is assumed. Normalization is reported in proof diagnostics;
it never supplies a proof without a successful bounded backend result.


Public export preserves native output ports throughout the composed hierarchy,
instead of introducing packed-bus selects or concatenations. When every public
output exactly matches an available replacement or input bus, and no unselected
word needs a retained gate cone, the residual module emits whole-bus wiring.
Partial recovery and retained words keep the general gate emitter. The legacy
packed proof boundary remains available through compose's default mode.
Escaped public identifiers, scalar/vector widths and bit order still undergo
the same actual artifact and every-component-input wiring certificate. Source
cost is measured on the resulting RTL; concatenations are not assumed free.

## Reusing actual-source frontend work

A composition attempt owns one source-bound component frontend. It resolves
Verilog hierarchy before processing and optimizing modules, then retains that
Yosys representation for this attempt only. Affine checks still interpret each
actual component independently; nonlinear checks lower the selected actual
module JSON to AIG and run the existing verifier. Parameterized or hierarchical
components retain standalone elaboration. A changed source string cannot use
the cached frontend, and neither the cache nor its module names are proof.

Original replacement replays, every actual component certificate, all component
input connections, residual gates and public outputs remain required. The final
certificate records the actual source SHA and the shared/standalone frontend
counts. Backend stage timeouts and the outer worker deadline remain unchanged.
This avoids repeatedly parsing the whole candidate for each component; it does
not reuse semantic proof results across sessions or change emitted RTL/cost.

## Integer precision during RTL emission

For expressions containing comparisons, right shifts or other integer-value
consumers, the emitter computes conservative input-domain intervals for every
intermediate. It chooses a signed carrier covering all of those ranges and
explicit port/cast widths. Bitwise operations use finite two's-complement
bounds; no sampled values or reachable-cut assumptions enter the calculation.
The bound can shrink the former 128-bit minimum or grow beyond it when exact
comparisons require larger integers. Pure modular expressions retain their
existing ring-based carrier rule. Native one-bit inputs remain 0/1 even when
listed as signed, matching the verifier; explicit signed one-bit casts remain
-1/0.

The analysis is bounded by 2048 nodes, depth128 and 4096 bits. Unsupported
semantics or exhaustion discard the partial bound and retain the legacy width
choice. That fallback is not an arbitrary-precision guarantee: original and
actual exported circuits must still independently prove equivalent. Emission
cost improvements from replaying saved words are reported separately from new
Agent discovery and never replace frozen model scores.


## Direct checks of actual component bodies

`check_artifact(decomposition_backend="actual", decomposition=...)` is an
explicit alternative to the default `expressions` backend. It reads each
actual specialized module through Yosys, binds its input ports to the proposed
original physical words, and compares the two Boolean output words directly.
Earlier words are independent free cuts; their proposed expression, signed
interpretation, context and saved proof labels are not assumed. Input groups
retain their original ordered physical bits. A changed body or input mapping
therefore changes the checked relation.

For at most 25 independent input bits and 20,000 gates, the verifier can
enumerate the COMPLETE domain in chunks of at most 65,536 assignments. It
compares every bit of both complete output words, using the existing packed
Boolean simulator. This does not evaluate a fitted arithmetic expression.
The counter traverses each raw assignment once; only complete, timely
coverage without a mismatch proves the local relation. Pattern, gate, chunk
and shared-deadline bounds return unknown. An actual local mismatch supplies
its input and observed output values, but a free-cut mismatch does not refute
the complete artifact. Temporary live arrays and Python overhead are not an
OS-enforced memory cap. The current packed runtime requires little endian.
Larger or unproved local relations may use a bounded ordinary CEC probe.

This backend schedules independent component obligations even after an
earlier local unknown. It returns its complete or partial hierarchy report
without additional polynomial/hybrid fallback, so an owned call can retain
that evidence. The default expression backend keeps its existing fallback
policy. Partial component proofs never qualify a complete artifact as proved.

All actual-body relations, the full canonical/raw original bridge, and the
same universal residual check of EVERY component input and EVERY public
output must prove. The shared residual implementation is used by both
backends. Actual mode can certify an artifact despite an unused incorrect
expression proposal; it explicitly does NOT certify those expression claims
or admit any proposed word into the IR. Use the normal replacement verifier
before admitting a functional word definition. All transports call the same
application operation and bind the exact source/candidate and implementation.


## Exhaustive actual-body BDD partitions

`decomposition_backend="actual_partition"` retains every source bridge, physical
binding and universal wiring obligation of `actual`, and adds bounded exact
Boolean BDD checks and complete raw-input partitions after inconclusive local
enumeration/CEC. It does not use the expression proposal as a function.

The BDD kernel uses one fixed PI order, reduced unique nodes and exact Boolean
apply operations. Equality requires identical canonical roots for EVERY bit of
both complete output words. Complemented references share a node with its
negation. Recursive apply splits at the earliest of its two node levels, so
its newly combined children already satisfy the variable ordering invariant.
External node construction still validates edge and order constraints.
Variable order uses structural support only as a
cost heuristic. Alternating output-bit cones and collecting unreachable nodes
between complete gate operations reduce storage; all live roots are remapped,
and caches are cleared before IDs can be reused. A separating input must replay
on the supplied original Boolean graph. Bounds, recursion failure and late
results are unknown. Logical node/cache limits are not OS-enforced RSS limits.

Partition selection greedily chooses whole input words of at most nine bits,
in increasing width and original word order, with at most fourteen selected
bits. Every raw assignment is visited, including signed words' full bit domains;
all unselected inputs remain independent. Each leaf compares actual Boolean
circuits after exact cofactoring. An identical cofactor graph can reference an
earlier timely proof from the same partition attempt. Positive admission requires the full planned
denominator, complete visited bitmap and timely proof of every leaf. A replayed
free-cut mismatch is only a failed local relation. It cannot by itself refute
the full artifact.

Default limits are 500,000 allocated BDD nodes, 250,000 cache entries and
50 million work units per partition leaf, with a 20-second leaf deadline and a
shared deadline for the whole call. Whole-pair BDD probes use a shorter budget.
Per-component partitions receive at most 3,600 seconds and a fair share of the
remaining call budget. Reports retain completed counts, full planned coverage,
coverage and visited hashes, bounded statistics and the last leaf. A small
caller timeout may leave the report partial. The default `expressions` and
existing `actual` strategies retain their proof selection policies.

## Exact PI-bit refinement after an inconclusive BDD

`decomposition_backend="actual_refined"` retains the complete source bridge,
actual-body relations and universal wiring of the actual-body backends. It
adds at most two independent PI-bit splits inside an inconclusive raw-control
leaf. Each pivot comes from the remaining physical PI set. It maximizes the number
of reachable gate functions whose structural support contains that PI; ties
retain the existing BDD variable order. This is a cost heuristic only. Both Boolean children
must prove. Internal driven bits are never assumed independent.

The cofactor helper temporarily repacks selected physical PI bits as fresh
one-bit words, then applies exact Boolean constant propagation. Remaining
words preserve their ordered physical bits; compressed numeric positions are
used only inside the Boolean proof. Counterexamples restore every original
bit position and replay on the original complete pair, including words wider
than 64 bits. Generated names cannot alias an original word or net name.

A bounded binary tree records each path, pivot, exact fixed PI assignments,
cofactor view digest and BDD result. A parent can prove directly or through
BOTH children. Coverage cells represent the disjoint binary path partition;
partial cells, incomplete children, limits and late results remain unknown.
The PI domain does not depend on a proposed expression, signed interpretation
or saved word-function label. A local free-cut mismatch is not a whole-artifact
refutation and no expression or IR definition is admitted by this strategy.

Each BDD probe retains the 500,000-node, 50-million-work, 250,000-cache limits
and at most20 seconds; a complete outer-control leaf has at most120 seconds.
Every probe, bit cofactor, counterexample replay and inner child shares the
outer leaf and whole-call deadlines. Partial relations are returned without
polynomial/hybrid fallback. Existing `expressions`, `actual` and
`actual_partition` strategies retain their selection policies and budgets.

## Host-owned component proof chunks

`prove_component_chunk` proves one explicit raw-control interval of one actual
component. For example, pass `word="lane_sum"`, `controls=["in16"]`, `start=0`,
`count=32`, plus the complete candidate `verilog` and `decomposition`. Controls
are distinct independent original/free-cut input words, each at most nine bits
and at most fourteen bits together. Raw integer indices cover the full bit
domain, including signed inputs. A chunk may cover up to 16,384 consecutive
indices within that domain. Every other input bit remains universal and both complete output words
must match. BDD/refinement limits are unchanged. Each leaf has at most120
seconds, and the chunk shares a bounded call deadline of at most 1,800 seconds.
The leaf trace has a 24 MiB limit. When that limit is reached, the interval
remains unknown and can be retried in smaller chunks.

Each call reconstructs the source, component hierarchy, actual module body,
physical target and input bindings. Its immutable result binds the original
source SHA, complete candidate SHA, complete proposal digest, actual module AIG
SHA and exact paired graph digest. The host records the call as `observed` even
when the local result is `proved`: no whole-artifact claim, expression semantics
or IR replacement is admitted. Timed-out and partial calls cannot be reused.

Pass successful immutable evidence IDs as `check_artifact.component_proofs`
with an explicit `actual`, `actual_partition` or `actual_refined` backend and
the same candidate/proposal. Only the application host selects these records;
raw caller proof JSON is not accepted. Session, target, provider, implementation
and toolchain must match. Freshly reconstructed component identities and every
saved leaf's exact cofactor scope are checked again. All chunks for one component
must use the same ordered control schema and cover its complete raw domain
exactly once. Holes stay unknown; duplicate/overlapping ranges, changed source,
artifact, definitions, bindings, module or graph cannot supply a proof. Missing
ranges do not trigger a hidden solve. Components without selected chunks retain
their normal bounded checking policy.

Repeated residual graphs within one chunk reference a preceding directly
proved leaf by index. Reuse checks the exact graph digest and that the referenced
proof occurred earlier in the same chunk. The audit retains a record for every
raw assignment. Compact responses retain interval bounds, local completion and
counts of solver calls and reused leaves.

Component chunks send the already constant-folded raw-control view directly
to the first BDD probe. Deeper Shannon branches still form exact bit
cofactors for their additional assignments. The saved chunk and its reuse
continue to bind the same exact paired graph and each raw-control index.

At `1eac76f`, a serial paired diagnostic used the exact archived plain-Agent
`test26` RTL, original netlist and physical cut bindings. Both arms proved
all 336 selected raw contexts and produced identical per-context view
digests. The existing chunk consumer checked the scope and covered count for
each interval. These timings include chunk preparation and trace generation.

| Component | Contexts | Previously (s) | Direct root (s) |
|---|---:|---:|---:|
| `base` | 256 | 18.093 | 16.308 |
| `lane0` | 64 | 5.940 | 5.218 |
| `weights` | 16 | 14.807 | 14.974 |
| Total | 336 | 38.840 | 36.500 |

On 256 deterministic generated paired graphs, both paths agreed with
exhaustive Boolean enumeration on all 1,024 cofactors. The cases included
342 proofs and 682 refutations across the remaining independent inputs.

At `f839964`, Shannon refinement folds the validated raw PI assignments
directly into the paired graph. It preserves the physical IDs and order of
every remaining input bit, the output bindings and the cofactor digest. On
256 paired `test26` cofactor builds across `base`, `lane0`, `weights` and
`correction_path`, the old and new graphs were identical and total cofactor
construction time fell from 2.59 to 1.76 seconds. All 640 generated test
cofactor graphs also matched the former implementation exactly. This
measurement covers cofactor construction on the shared Darwin host.

A source-locked one-vCPU Debian run compared garbage collection thresholds
of 50%, 70%, and 85% with the same 500,000-node limit. Every arm proved all
48 selected `test26` contexts. The 24 `weights` checks took 106.54, 96.57,
and 94.87 seconds, respectively. Their peak node counts were 355,842,
426,194, and 478,175. The higher thresholds traded peak nodes for less
collection work. The guest logged zero kernel OOM kills.

The first BDD check of an already folded context uses the 70% threshold.
If a gate fills the store, the verifier can collect dead nodes from the
committed roots and then recompute that entire gate once. A retry after
collection runs only when collection reclaimed nodes. The original node,
work, and deadline bounds still apply. Independent complete truth tables
checked the positive and negative results of 1,152 bounded calls on 192
generated paired graphs.

The final call still rechecks the full canonical/raw original bridge and
universal wiring of EVERY component input and EVERY public output. Local body
facts cannot hide a wrong component connection, even when all body relations
prove. Worker or host restart does not lose immutable chunks, while the old
session/implementation/toolchain boundaries remain mandatory. The atomic
evaluation policy exposes neither this operation nor its reuse argument.
Existing frozen evaluation sources are not updated by this capability.

### Complete known-artifact recheck on ICCAD 2022-A test26

NetX `33889fd` rechecked the same cost-46 artifact previously proved with
192 component chunks. The new run covered all 16,896 raw assignments in
five chunks. It invoked the BDD proof on 511 distinct residual graphs for the
first component and reused those proofs for 15,873 assignments. The second
component had 512 distinct residual graphs.

The whole-artifact check proved all 13 component relations, validated the
original source bridge and checked every component input and public output
connection. Total
time on the shared Darwin development host was 2,679.6 seconds, compared
with 7,269.0 seconds for the earlier proof of the same bytes. This experiment
used an archived NetX artifact and its existing component map. It measures
proof replay for a known artifact, separately from fresh recovery.

A follow-up changed cofactor reconstruction to preserve validated pair output
names and avoid rebuilding the graph solely to hash it. The original and new
reconstruction paths matched all 2,048 sampled graph digests from the base
certificate. Construction and hashing took 11.19 and 6.78 seconds respectively
in alternating order on the development host.

### Exact control-only transfer classes

For large raw control domains, the chunk prover and verifier evaluate the
control-only subgraph across every assignment using packed bit vectors.
Assignments with identical values at its boundary induce the same remaining
gate graph. The boundary includes any control-only output bits and the values
entering gates with independent inputs. One graph digest can therefore serve
multiple assignments. The final verifier rebuilds the classes from its own
source and artifact pair. Every raw index still needs an authenticated,
in-budget receipt and the final source bridge and wiring proofs still apply.

On the cost-46 `test26` artifact, an alternating-order development-host
recheck compared all 22,016 ordered residual graph digests across seven
components. The digests matched at every index. Graph reconstruction and
hashing took 114.04 seconds when performed at every index and 10.39 seconds
with transfer classes. The latter reconstructed 2,018 graphs. The test used
the verified artifact and component map, so these times measure graph
preparation for proof generation or replay.

In a fresh stdio MCP session, `propose_shifted_hierarchy` regenerated the
same RTL from the original netlist. `prove_component_chunk` then proved the
largest component's entire 16,384-assignment domain in 67.52 seconds. The
receipt bound the 511 distinct residual graph proofs and all 16,384 indexes
to the original netlist SHA-256 and the exact candidate. This receipt covers
the selected component.

The single-vCPU Debian `recover_portfolio` runs at `4506a95` and `4719ebd`
both regenerated and proved the same cost-46 `test26` RTL. The newer run
finished in 508.855 seconds, down from 712.801 seconds. The 22 partition
operations took 374.421 and 471.997 seconds respectively. The final
whole-artifact proof took 32.056 and 139.297 seconds respectively. Both runs
proved all 22,016 raw indexes and used the same original source and final
RTL bytes, contest budget, and EDA binaries.

### Typed rewrite checks on test26

The original-source proof for the released RTL can serve as a transitive
baseline for checking a structurally different export. For the exact
1,879-byte Agent rewrite, the prior `check_rewrite` proved `out1` and
reached the 120-second ABC limit on `out2`. At `616872e`, the typed verifier
proved both outputs against the released RTL on one Debian vCPU in
3.514 seconds including baseline lowering. A 1,955-byte variant uses
sized assignments for two zero extensions and reduces the rewrite's
typed source cost from 50 to 46, matching the 9,467-byte release. It
preserves the original positional interface and passed the same comparison
in 4.227 seconds including baseline lowering.

A fresh macOS stdio MCP session regenerated the cost-46 baseline from
the original contest netlist. Its exact source proof served as the
same-session evidence for both `check_rewrite` calls. The Agent's rewrite
proved in 3.238 seconds, and the cost-46 compact variant proved in 3.388
seconds.

These post-trial checks use the exact RTL independently proved from the
original netlist as the baseline. The Agent's final submission has its
own score. [Artifact bytes, hashes and output proofs](agent-reverse-positional-pilot-079cd78.json)

The two frozen final submissions also pass the same typed comparison at
`37e9cd9`. The pure Agent's variant sign-extends operands explicitly,
slices wider products and uses their sums as multiply operands. The
verifier evaluates the modular results at their physical widths, proves
signed bounds on contiguous arithmetic slices, and shares provably
repeated sign bits. Both actual outputs matched the same exact baseline
with a cost of 882 for the pure artifact and 46 for the NetX artifact.
In a fresh stdio MCP session, `recover_portfolio` proved the exact
baseline from the original netlist, then `check_rewrite` independently
linked the pure Agent's final file to that receipt in 3.497 seconds.
[Exact paired replay](agent-reverse-positional-pilot-079cd78.json)
