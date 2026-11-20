# NetX investigation framework

This branch builds on `ir@f47f73031c287eb4e4ce91ab0cc00f44e45252f3` and imports the symbolic SAT/ECO engines and benchmark fixtures from `eco@34922ec3838e28597444eab2401c90a47ec0996e`. The original checkout remains unchanged.

## REA correspondence

Reference inspected: `morluto/rea@40b9c03f996270e944ff07cafb63be15ce903708`.

The upstream `b74b314f` architecture assigns shared CLI/MCP workflows to
the application and retains separate provider bindings and investigation
records. NetX maps those responsibilities to `Investigation`, the reverse/ECO
providers, and the SQLite evidence and question ledger. REA now advertises a
compact catalog and validates calls against canonical schemas. NetX advertises
the small transport schemas and retrieves task-specific symbolic schemas with
`operations(summary=true)` followed by `operations(operation=...)`. The same
application registry validates symbolic requests from CLI and MCP. See the
[REA architecture](https://github.com/morluto/rea/blob/b74b314fbddffadb731d7cff43ea214f7808133d/docs/architecture/architecture.mermaid)
and [MCP contracts](https://github.com/morluto/rea/blob/b74b314fbddffadb731d7cff43ea214f7808133d/docs/reference/mcp-contracts.md#schema-advertisement).

REA 6.10.1 also checks import direction between declared layers and tracks
existing outward dependencies. NetX applies the same check to its Python
modules through `tests/test_framework_layers.py`. The expression parser lives
with the word AST, so symbolic recovery and proof code can use it without
loading the legacy session package. Three existing proof modules still use the
session constructor to create fresh proof views. The check lists those imports
individually and rejects additional outward imports.
[REA 6.10.1 architecture](https://github.com/morluto/rea/blob/8bb01b514ac766c0c3ecc8f362bd38186eaec9c2/docs/architecture/architecture.mermaid)

| REA source / responsibility | NetX implementation |
|---|---|
| `docs/architecture.mermaid`: separate entry points, application, providers, contracts, pure domain | `netx/cli.py`, `server/`, `application/`, `providers/`, `contracts/`, `domain/` |
| Shared CLI/MCP workflows; transports translate requests | Both adapters call `application.service.Investigation`; no independent MCP algorithms |
| Session-owned immutable target/provider binding | Source files copied into a content-addressed target snapshot; explicit reverse / ECO2017 / ECO2021 provider; source-version binding |
| `application/investigation/EvidenceLedger.ts`: immutable records, conflict rejection | SQLite transactions; content-addressed evidence; snapshot digests; optimistic revision conflict rejection |
| `InvestigationRecordPort.ts`: separate evidence reads and writes | Ledger reads, bounded evidence pages and explicit bundle export; the application alone admits worker results |
| `UnknownEvidence.ts`, `residualUnknown.ts`: analyst intent is not proof, revisioned questions and evidence links | Distinct result statuses; immutable question revision chains, scoped evidence qualification, acyclic dependencies; registry mutations remain observed |
| Owned process foundation: deadlines, bounded output, cleanup | One isolated worker group per call, wall-clock timeout, bounded logs/results, discarded failed snapshots |
| Provider evidence and limitations | Every envelope records target digest, provider source identity, observed tool versions, scope, input revision, budget, result and limitations |

This is an architectural adaptation, not a fork of REA and not an assertion of feature parity with its many binary/runtime providers. NetX now retains both historical unknown observations and a separate revisioned analyst-question graph. Its scoped proof qualification is adapted to circuit evidence; REA's binary/runtime authority and environment taxonomy is not reproduced. The database is a local integrity/audit mechanism, not a cryptographic attestation against a malicious machine owner.

## External RTL candidates

`check_artifact` accepts one bounded RTL text unit, with no filesystem path or
state map. It independently lowers the original source through Yosys, then
checks every original public output of the actual candidate. Optional PI-only
expressions are proposals: the hybrid checker proves each on both graphs or
falls back to a direct output miter. Restored words and solved-expression labels
are ignored. Results bind the candidate SHA, original source SHA, complete output
coverage, proof methods, legal domain and actual source-cost audit. Inspection
never stages a word or replacement. State, undefined/four-state values, undriven
logic, external file tasks, preprocessor directives and black boxes remain
outside this closed, two-state combinational endpoint. The application owns the
hard total deadline; `abc_timeout` is a backend limit.

After proving a supplied witness on the original graph, the checker can prove
the emitted side by comparing exact sparse polynomials of the witness and the
actual Yosys-lowered word cells. Both polynomials range over independent named
primary-input bits. Unsupported RTL, a coefficient difference, or a frontend
timeout falls through to the existing emitted-graph proof. A contiguous low-bit
mask normalizes to an unsigned truncation of the same width.

## Mixed bit/word representation

The immutable bit graph remains the canonical semantics. A word is an ordered list of bit-net identities, least-significant bit first. Grouping is an explicit hypothesis about organization, not a functional proof. A replacement adds a word expression with modulo-width semantics, signed operand views, dependencies and any proof context. Only a proved replacement enters the active overlay.

Structural Verilog retains the source module's formal port order alongside
its analysis words. Full-interface recovery and finalization use that order
when emitting the public header. The existing artifact check certifies the
exact emitted bytes. Focused views and internal helper modules use their own
interfaces.

Unrecovered logic remains in the residual gate graph. `inspect_ir` exposes both the words and residual gates; `export_ir` lowers word definitions and residual gates into one Verilog hierarchy. `export_ir` packs outputs into a collision-free internal port in original output-bit order for analysis. `finalize(mode="mixed")` instead emits the original public port names and widths, lowers proved word replacements together with residual gates, and independently checks the actual resulting module against all original output bits. Automatic finalization uses this path when partial recovery cannot produce complete input-only output expressions. A semantic proof alone does not establish the competition cost-reduction threshold. Lowering a sequential step view yields a combinational transition relation, not recovered clocked RTL. Retraction removes dependent abstractions without deleting the original netlist.

Local cut proofs quantify over all values at the cut. A refutation there can be unreachable in the complete design. `replace` can widen through earlier proved definitions and records the context used. A step-view proof is never promoted to reset-based sequential equivalence.

## Proof boundary

- Legacy `presumed` is never admitted by framework `commit` or `replace`.
- Proof reuse includes target output bits, signedness, widths, focus, legal assumptions, prior replacements and solved definitions. A new view clears cached verdicts.
- Optimization returns candidates; updating a committed pool without a new check is disabled in the framework.
- Recovery independently rechecks expanded output expressions, so an unproved child cannot promote its parent.
- Fixed recovery separates signed primary-input interpretations from signed recovered-output views. After output substitution, only input names reach the checker and RTL emitter; a signed output used for sharing is not an input port. Original-output and emitted-artifact proofs still run independently.
- ECO support validity, optimal support weight, and final patch equivalence are different claims. Only whole-patch `cec=equiv` certifies the patched design.
- SAT interface mismatch and solver unknown fail closed.
- Operations commit atomically at one expected session revision. Timed-out work contributes an unknown record but no new analysis state.

## State and reproducibility

Persistent state uses JSON, not executable pickle. A worker restores a session from the original snapshot plus JSON analysis state. Mutable polynomial caches are recomputed on demand. The application stores state and evidence in one SQLite transaction. Source changes require a fresh session; old evidence remains inspectable. Read/call interfaces never overwrite input files. Explicit bundle export creates a new file and refuses to overwrite an existing one.

Sources: [REA architecture](https://github.com/morluto/rea/blob/40b9c03f996270e944ff07cafb63be15ce903708/docs/architecture.mermaid), [REA evidence ledger](https://github.com/morluto/rea/blob/40b9c03f996270e944ff07cafb63be15ce903708/src/application/investigation/EvidenceLedger.ts), [REA investigation ports](https://github.com/morluto/rea/blob/40b9c03f996270e944ff07cafb63be15ce903708/src/application/investigation/InvestigationRecordPort.ts), [REA unknown evidence](https://github.com/morluto/rea/blob/40b9c03f996270e944ff07cafb63be15ce903708/src/application/investigation/UnknownEvidence.ts).

## End-to-end acceptance and entry points

```mermaid
flowchart TD
  CLI[JSON CLI] --> APP[Investigation application]
  MCP[MCP stdio] --> APP
  AGENT[Budgeted Agent] --> APP
  APP --> LEDGER[Atomic state and immutable evidence]
  APP --> WORKER[Disposable worker with deadline]
  WORKER --> REVERSE[Reverse and mixed overlay provider]
  WORKER --> ECO[ECO provider]
  REVERSE --> SYMBOLIC[Simulation, polynomial methods, fitting, SAT and CEC]
  ECO --> SYMBOLIC
  SYMBOLIC --> CLAIM[Scoped result or unresolved question]
  CLAIM --> APP
```

Mixed word identities are pure domain values. Inspecting/lowering a live session
and invoking CEC belong to the provider layer. Each admitted word carries a
session/revision reference to its proof; the ledger supplies that revision's
immutable evidence. `verify_ir` independently checks the emitted full hybrid
design. Fixed `recover` checks the final exported RTL in addition to its
individual expressions, including their expansion through other outputs.

External executable paths and hashes are bound to the session, including the
optional arithmetic proof backends. Changes fail closed at the next call. This
is not a hermetic OS image: shared libraries and Python installation changes
still require a controlled environment; the benchmark manifest records Python
package versions and the checked-in lockfile supplies the reproducible install.

The built-in agent uses the same application, discovers the same schemas, and
persists its trajectory separately from proof evidence. Its final summary cannot
promote a result. Its token budget is checked after reported usage and its request
timeout is delegated to the SDK; it is not a hard monetary limit.


## Hybrid output certificates

Public mixed exports are synthesized from the actual artifact. Each output
whose exact bit vector matches a recovered word gets a candidate PI-expression
witness with explicit word widths and signed views. The checker independently
proves the original output and the emitted output against that same witness.
Outputs without such a witness use direct per-output gate miters. A wrong
witness cannot prove or refute artifact equivalence by itself: when neither
side proves the witness, checking falls back to the direct miter. Interface
names and widths must match before any result is accepted.

This preserves the proof boundary while avoiding a monolithic SAT obligation
for a recovered arithmetic cone that SCA can already decide. Residual logic is
still checked. Full regression at this checkpoint: 117 passed, one optional
fixture skip.

### Exhaustive control partitions for arithmetic proofs

A non-polynomial expression may become polynomial after fixing a small control
word. The verifier can enumerate at most four total input bits (16 assignments),
substitute signed controls using their declared two-state widths, and cofactor
the original Boolean DAG with exact constant propagation. Every assignment
must be covered. Each arithmetic leaf needs a successful SCA proof against its
cofactored circuit; a constant leaf needs structural identity or an ABC proof.
A timed-out, unsupported, or refuted leaf prevents this method from succeeding.
This is a whole-output proof over all remaining inputs, not a sampled control
split. The bounded whole-expression ABC fallback remains available. `check`
records the deciding method so downstream evidence can distinguish this path.

The arithmetic bridge normalizes redundant low-bit casts before deciding which
polynomial shapes it supports. An outer cast to the same or fewer bits absorbs
an inner cast regardless of the inner signed interpretation; the outer width
and signedness remain authoritative. This rule does not erase widening of a
signed narrow value. Finalization may add explicit input casts to already typed
expressions, so recognizing these identities is necessary to preserve proof
coverage across repeated export/verification steps.

The sparse actual-RTL polynomial interpreter checks the physical widths of
Yosys `$mux` cells and uses `A + S*(B-A)` modulo the output width for a raw
primary-input or constant selector bit. This handles nested conditional
arithmetic even when the branches contain products. Computed selectors remain
outside this path unless they reduce to a constant. A polynomial reduced
modulo two cannot generally be lifted to an integer selector.

The same interpreter can widen a complete add, subtract or product word when
conservative operand intervals prove that the integer result fits its physical
width. It derives intervals through earlier complete arithmetic words and
accounts for repeated sign bits in raw operands. The actual high bits must
match the corresponding sign or zero extension. Wrapping intermediate
arithmetic and arbitrary slices remain outside this proof rule.

The SCA bridge recognizes input low-bit masks and constant right shifts as
exact bit-vector views. A shifted signed input uses the remaining unsigned
slice minus its sign-bit weight, so negative values retain arithmetic-shift
semantics. This extends the existing explicit slice/cast bridge without
assuming that an arbitrary shifted or truncated arithmetic expression is a
polynomial. Out-of-range shifts, noncontiguous masks and unknown input widths
remain outside this proof path.

A root constant right shift of a polynomial can be certified by output
augmentation. For output width w and shift k, synthesize a candidate k-bit low
part over the same original inputs, adjoin the actual output as the high w bits,
and prove the resulting w+k-bit output equals the unshifted polynomial modulo
2^(w+k). Any k-bit low part makes this implication sound; a faulty synthesized
low part can only prevent the augmented proof. Signed negative values follow
the same integer quotient/remainder identity. Every small-control branch must
pass its own augmented proof. Shifts above 64, nonpolynomial inner expressions,
exhausted budgets and unknown backend results remain unsupported/unknown.

Word interpolation builds monomials by bounded total degree and tries smaller
families first. It stops basis construction at the configured term cap, rather
than traversing the Cartesian product of all per-input degrees before checking
size. Thus many-input linear functions remain discoverable even when their
quadratic basis exceeds the cap. Rational coefficient solving and full-domain
sample confirmation still produce only hypotheses; the normal whole-output
proof and actual emitted-artifact checks remain required.

ECO final admission now also checks the actual patch against original G1/R2
Verilog using Yosys's frontend, independently of NetX's Verilog parser and patch
graph. Before alias canonicalization, each original directed RTLIL connection
is materialized as a buffer. Yosys `insbuf -chain` cannot serve this purpose:
it can choose a different chain among equivalent wires, preserving the original
function while changing the meaning of individual rectification points.
The independent composer rewires all original input pins, retains old drivers
for `_in` ports, checks both complete interfaces and rejects loops, floating
signals and four-state values. Published uppercase primitive examples receive
explicit case-insensitive primitive semantics, recorded in the proof report.
Only agreement of the parsed-graph and raw-source checks admits a final ECO
artifact. Unknown or refuted independent checks cannot be promoted.

If a dense quadratic interpolation family exceeds the term cap, a bounded
mixed-difference probe can propose sparse quadratic cross terms. Two contexts
share one baseline and all one-input probes; each input pair is then perturbed
together. Pure-square terms follow the sampled per-word degree bounds. At most
4096 pairs are explored and the resulting family must still fit the original
term cap. These probes select a hypothesis family only: they do not prove that
higher interactions vanish. Exact fitting, sample confirmation and final whole
circuit/artifact proofs remain mandatory.

A failed word-linear fit can receive bounded bit-affine refinement. At most
4096 one-hot input probes propose corrections to individual input-bit weights;
ordinary signed/unsigned MSB corrections become explicit native-width casts.
Other corrections remain polynomial terms over original input bits. This avoids
enumerating every signedness subset in large mixed-view data paths. A balanced
sum keeps large candidates round-trippable through the public expression DSL.
Boundary probes select hypotheses only; full sample confirmation, all-output
proof and actual artifact verification remain necessary.

## Bounded word-pair carry hypotheses

Small-domain polynomial interpolation can miss native-width wraps even when
all isolated input words have linear bit weights. After a word-linear fit and
its bit-weight refinement fail confirmation, the interpolator now probes pair
interactions using `h_k(a,b) = ((a+b)>>k) - (a>>k) - (b>>k)` on raw unsigned
input views. Directed `(2^k-1, 1)` inputs activate exactly the carry features
through position k. Subtracting isolated-word outputs and taking successive
differences proposes their coefficients without a dense regression solve.
Unequal input widths are handled by orienting the wider word first.

The family is capped at 32,768 pair probes before querying the oracle, batched
at 2,048 vectors, and shares the 140-term hypothesis limit. Probe success is
not evidence of equivalence: a separate random confirmation still gates
candidate return, and the existing complete proof and actual RTL validation
remain required for acceptance. Other interactions, including three-word
carries, can remain unresolved. Additive expressions stay balanced through
simplification so large candidates round-trip the public expression parser.

The word locator selects the earliest same-polarity source along exact
BUF/NOT chains for its complete `direct` / `complement` candidates. Selecting
a high-fanout downstream copy can leave sibling copies dependent on the old
inputs, defeating a free-word cut. This selection never crosses a primary
input or existing word boundary. Display limits apply to the match listing,
not to the complete candidates. All located candidates still require proof.

Persistent snapshots store `entry_order` as an explicit list. Canonical JSON
sorts object keys, so the `entries` mapping alone cannot preserve the ordered
proof dependencies. Restore validates the order and rejects forward references;
older snapshots recover a deterministic dependency order including proof
contexts. This keeps multi-call MCP restoration consistent with in-memory
word lowering and witness expansion.

For modular arithmetic without comparisons or right shifts, signed native
casts no longer force every emitted operation to 128 bits. The emission width
covers all input, output and nested cast widths plus one bit, preserving each
cast's sign bit before explicit sign extension. Nested signed/unsigned casts
and underflow are checked exhaustively on actual synthesized RTL. Exact-value
operations retain the existing wider emission path.

Dependent mixed replacements can now retain their proof boundaries during
actual-artifact validation. See [compositional proofs](compositional-proofs.md)
for the exact original/component/wiring obligations, affine arithmetic scope,
and fail-closed fallback rules.

### Actual RTL cost feedback

`finalize` and `recover` annotate emitted artifacts with `rtl_cost_audit` when
the optional `scoring` extra is installed. The audit prices the actual reachable
RTL hierarchy and the original source, including bit widths and per-instance
operators. `quality_accepted` requires both a proved actual artifact and at least
70% source-cost reduction under the published ICCAD 2022 formula. This is an
independent formula implementation, not the official scoring executable.

A semantic `status: proved` does not imply acceptance. `shared_cost`, expression
cost and residual gate count are optimization heuristics, not substitutes for
this audit. Missing dependencies, unsupported source formats/hierarchies or a
zero original cost leave quality unavailable (`null`) for a proved artifact;
unknown/refuted artifacts never pass quality. Scoring failure preserves the
semantic proof. The audit binds candidate and original source hashes and exposes
compact operator totals rather than a long diagnostic stream to the Agent.

Low contiguous masks `x & (2**k-1)` are emitted as explicit unsigned low-bit
conversions, valid also for negative integer operands. This prevents an unrelated
comparison from widening a cheap native mask into a 128-bit cost operation.
Noncontiguous and negative masks retain their original semantics.

### Reuse of checked expressions

A reverse `check` that returns `equiv` binds a semantic key to its immutable
evidence. `commit` may reuse that evidence across worker/host restarts after
the host validates the content hash, session, target, provider and tool identity.
The worker independently recomputes the key from the exact output bits, parsed
expression, signed inputs, widths, focus, legal domain, ordered-word definitions
and solved-output bindings. Changes to any of these require a fresh check.
The current key conservatively includes all solved bindings, even unrelated ones.

A SQLite index stores at most one latest reference per semantic key; a lookup
examines the 64 most recently proved keys. The index is a hint, never proof
authority: every hit is checked against the immutable ledger record. Unknown,
presumed and caller-supplied statuses cannot create reusable proofs. Reuse is
reported by `commit.result.proof_reuse.evidence_id` and does not erase the
original measured proof duration. Random simulation banks and counters do not
change a universally proved function. Missing/older keys simply cause rechecking.

This optimization removes repeated `check`/`commit` work within one investigation.
It does not reuse results across sessions or skip final actual-artifact validation.
Previously running frozen experiments retain their original implementation.

### Agent response views

MCP and the built-in Agent use `netx.audit-view.v1` for operation responses.
Only echoed request arguments and repeated `provider.tools` metadata are omitted.
Every operation result, status, reason, scope, revision, snapshot/target digest,
limitations and timing remains unchanged. The view retains the provider identity,
a digest of its tool metadata, and the full ledger evidence ID. This evidence ID
is the hash of the original document, not the hash of the presentation view.

`inspect_evidence` (or evaluation `read_evidence`) with no field restores omitted
metadata. The existing 128,000-character result compaction still applies; use
result-field pagination when the result is marked omitted. Session isolation is
unchanged. The exported ledger retains complete records. The CLI and application
API retain their existing metadata and result-compaction behavior.
The GPT runner/matrix expose `--response-view full|compact`, recorded in manifests,
for controlled presentation comparisons on the same frozen source and tool policy.
Reducing response bytes is not by itself evidence of reduced model tokens or time;
those require actual usage and wall-clock measurements with failures retained.

### ECO patch input merging under whole-design care

After scalar rewriting and stable-signal resubstitution, the ECO provider may
merge one patch input into another already-used input. These are candidate
substitutions: the two signals need not be globally equivalent. Removing a
redundant patch port can reduce the published patch cost even when gate-level
simplification alone cannot improve it.

The search prunes dead patch logic, audits actual emitted scalar cost, and uses
256 fixed random patterns only to reject candidates. Each accepted change must
strictly reduce cost and pass both the parsed-graph application CEC and the
independent raw-source G1-plus-patch versus R2 CEC. Original-driver `_in` names,
all-fanout replacement semantics, cycles and port identities remain governed by
the existing application validators. Unknown proofs never justify adoption.

The search has a 10-second cooperative deadline and a global 256-candidate cap;
the worker retains its hard call deadline. It keeps the last proved artifact if
a later search or proof expires. Reports include attempted source/target merges,
artifact hashes, both proofs, rejected simulations, budget exhaustion and time.
This is a bounded local optimization, not a minimum-cost certificate. Historical
model runs remain unchanged; applying it to an old patch is a separate diagnostic.

### Interactive reverse proof budgets

Interactive `check`, `commit`, `replace`, `verify_ir` and `finalize` expose a
maximum `abc_timeout` of 1,800 seconds. The previous 120-second limit on mixed
replacement/finalization could reject a budget that an atomic output check
could use for the same arithmetic function. Existing defaults are unchanged.
The fixed `recover` baseline keeps its separately declared 120-second ceiling.

`abc_timeout` is a per-backend budget, not an overall wall-clock grant. Sequential
SCA/CEC attempts and multi-output verification may require more time in total.
The application worker's explicit call timeout remains authoritative, and the
bound evaluation MCP server clips each call to the remaining case deadline and
its 1,800-second call ceiling. A larger backend budget cannot bypass either
limit; an interrupted worker commits no replacement state and returns unknown.
Agents must allocate an enclosing call timeout appropriate to the work rather
than assuming that setting `abc_timeout` extends the call. Invalid, nonpositive,
nonfinite and boolean budgets are rejected by kernel operation dispatch.

### Transparent output casts and shifted certificates

Mixed output witnesses retain explicit native-width casts. A root `mod2k` cast
or a zero-based slice retaining every output bit is transparent modulo that
output width, including signed casts. The shifted-polynomial proof route strips
only these root wrappers before checking its supported right-shift shape. This
keeps a typed mixed-IR witness on the same exact augmented high/low-bit proof
path as its unwrapped expression. Narrow casts, slices starting above bit zero,
and truncations inside the arithmetic polynomial remain semantic operations;
they are not stripped or silently accepted. The augmented circuit still requires
an actual arithmetic proof, and the original and emitted artifacts are checked
independently against the witness.

### Whole-word wiring in mixed exports

When an output word is exactly an input word's ordered bit list, structural
emission uses a whole-vector assignment. It does not unpack and repack every
bit. Scalar input aliases are still emitted when residual logic reads them;
permuted bit lists are never treated as identical words. A public output that
covers the entire packed output bus also uses a direct vector assignment.
This removes artificial source-level selection cost while preserving component
modules, interfaces, bit order, and the independent artifact proof obligations.

### Optional retained-field delivery

`NETX_RESPONSE_VIEW=focused` opts the public MCP server into a retained-field
view; the default stays `compact`. The GPT runner/matrix accept the same choice
with `--response-view focused`, binding it into the experiment manifest and
resume checks. Tool permissions, provider requests, proofs and canonical evidence
are identical across delivery modes. This is an explicit adaptation of REA's
[retained analysis views](https://github.com/morluto/rea/blob/40b9c03f996270e944ff07cafb63be15ce903708/docs/mcp-contracts.md):
NetX marks a delivery projection with its parent evidence ID rather than creating
a new canonical proof record for the summary.

Only artifacts (`candidate_verilog`, `patch_v`, `patched_verilog`,
`patch_before_optimization`) and the `input_optimization.attempts` trace exceeding
4096 characters are replaced by references. Final status, scope, legal domain,
counterexamples, cost, quality, optimization status and budget exhaustion remain
inline. Trace references retain item counts and nested status counts, explicitly
scoped to optimization attempts, not final-artifact proof. Arbitrary simulation
rows and provider data are not silently summarized. This is not a universal bound
on context size; the existing 128,000-character application result cap still
applies after projection.

References include an exact reader call, a SHA-256 of UTF-8 pagination text,
character count and serialization. The evidence reader accepts either an existing
exact result key or an RFC 6901 pointer such as `/input_optimization/attempts`.
Exact keys take precedence for compatibility; pointers address result data only.
Pagination offsets count Unicode characters. A consumer must resolve the complete
parent evidence before treating a delivery projection as a canonical proof.
Stored records, evidence IDs and exported bundles are unchanged by projection.
Older records capped by the application are authenticated from the ledger before
projection; the bound evaluation reader still rejects other sessions.

This mode requires a controlled model comparison before any claim about reduced
token use, faster completion or better solutions. Smaller serialized responses
alone do not establish those outcomes.

### Repeated physical bits in polynomial words

The polynomial word constructor sums every position's weight when a physical
bit appears more than once, including signed interpretation and modular
truncation. This matters for sign extension and repeated wiring: `{x,x}` has
unsigned value `3*x`, and signed value `-x`, not the last bit's weight alone.
The correction applies to polynomial candidate extraction and backward rewriting;
final proof requirements remain unchanged. Gate simulation truth tables cover
repeated output nets in addition to the word-level integer interpretation.


### Bounded explicit call sequences

`Investigation.batch` is an application workflow shared by the CLI `batch`
command and MCP `invoke_batch`. It accepts 1–8 fully specified operations; it
has no scripting, branching, result interpolation or implicit solver strategy.
This is a NetX scheduling extension following REA's shared CLI/MCP application
and application-owned evidence boundaries, not a claim that REA has this exact
batch tool.

All operation schemas are checked before the first mutation. Each operation
then uses the ordinary isolated worker, proof admission, immutable evidence
record and optimistic revision guard. Unknown, refuted, unsupported and error
results stop the sequence. Concurrent edits stop it rather than silently
rebasing the next operation. Successfully committed prefixes remain durable;
the sequence is not an all-or-nothing transaction. `execution_status` only
reports scheduling, never equivalence. Every proof still names its own record
and scope; the batch wrapper is not proof evidence.

The shared monotonic deadline bounds the remaining worker allowance for each
step. Preflight, worker startup/cleanup and ledger bookkeeping may add overhead;
the evaluation client's outer case deadline still owns hard trial termination.
The normal bounded result presentation applies separately to each record.
Bound evaluation keeps this tool disabled by default; `--batch-calls` enables a
separate transport experiment, records it in the manifest/resume contract and
applies the same operation allowlist to every item before executing any of them.
Existing frozen experiments are unchanged. Fewer network turns or tokens are a
hypothesis to test with same-version model runs, not a consequence of unit tests.


### Shifted quadratic hypotheses and structural input connections

`probe_shifted_quadratic` fits a bounded family of integer quadratics followed
by a constant right shift, modulo the output width. Directed probes at multiples
of each candidate divisor isolate linear, square and cross coefficients. Full
word validation samples constrain the remaining constant residue by interval
intersection, without enumerating all possible residues. Explicit signed input
views and fixed cofactors remain part of the candidate scope. Small centered
coefficients, at most 32 words and 32768 oracle probes restrict the search; up
to eight candidates are returned. No fit, even one matching every sample, is
admitted as proof. Independent check/commit and actual exported-artifact proofs
remain necessary. The fitter is a general derived operation, not a benchmark
answer template or a complete mixed-IR algebraic minimizer.

The structural Verilog frontend resolves descending vector declarations before
connections. Plain vector assignments, fixed part-selects, unsigned truncation/
zero extension and explicit constants lower to bit buffers. Literal brackets
in escaped scalar names remain literal. Unsupported expressions, vector gate
ports, out-of-range selections, duplicate drivers, cycles and undriven outputs
fail closed instead of inventing disconnected scalar nets. ECO's implementation
parser alone explicitly permits undriven repair holes; its golden circuit and
ordinary reverse inputs still require closed combinational graphs. This is a
structural subset, not general RTL elaboration. New connection fixtures are
checked against their original Verilog with Yosys/ABC, independently of the
parser's simulation.


### Proof-attempt feedback

`check` and `replace` retain bounded `proof_diagnostics` in the application-owned
immutable evidence and the ordinary CLI/MCP result. These are observations, not
admission certificates. Arithmetic backend reports that previously vanished
before the ABC fallback now retain status, reason, allocated budget and elapsed
time. Simulation, exhaustive enumeration, arithmetic/cofactor phases and the
ABC miter are distinguished. A backend `different` report without a replayed
counterexample does not by itself change the enclosing check verdict.

The context-local trace keeps at most 64 entries and reports an omitted count.
Nested durations overlap; never sum them as whole-call time. Per-backend limits
are not a total proof budget: preprocessing can have separate limits, while the
outer worker/case deadline remains authoritative. A forcibly killed worker may
not return a completed trace. `replace` reports the selected final bound view;
intermediate widening and context-minimization checks are not included in that
trace. Concurrent and nested checks have independent collectors, and no trace
is used as input to proof admission or cache keys.

This follows REA's shared application/evidence boundary; the circuit proof
attempt vocabulary is a NetX extension. Tests cover real subprocess failure and
timeout, actual ABC fallback, non-admission of an un-replayed backend difference,
context isolation, bounded retention, and target-bound MCP delivery with the
same immutable evidence digest. More diagnostics do not establish lower model
cost or better benchmark scores; those require fixed model experiments.


### Boolean-controlled arithmetic proofs

SCA accepts polynomial branches selected by a provably zero-or-one input bit,
a one-bit unsigned input view, or equality/inequality of such a bit with 0/1.
It emits the exact polynomial `g*t + (1-g)*f` only into the prover specification.
The IR, candidate text, export and cost remain the original conditional form.
Each branch occurs once in the specification, avoiding exponential growth for
nested conditionals. This can handle multiple independent controls without
enumerating all control assignments.

Wide nonzero tests, signed one-bit casts (whose value may be -1), general
comparisons and narrower arithmetic truncation are not silently interpreted as
Boolean bits or polynomial branches. Existing independent fallback proofs may
still handle them. Arithmetic success must still be proved on the actual
original and emitted outputs; normalization alone is never a certificate.


## Revisioned unresolved questions

The immutable operation log and the analyst question registry have different
roles. `list_unknowns` still reports historical candidate, error and unknown
observations. `record_unknown`, `update_unknown` and `list_unknown_registry`
manage durable questions through the same application used by CLI and MCP.
CLI equivalents are `record-unknown`, `update-unknown`, and `unknown-registry`.

Question identity includes the session, original target digest, normalized
question/domain and optional immutable anchor evidence. Each full-state update
requires the previous question revision; optional session revision guards also
protect concurrent analysis. Status, severity, supporting/contradicting evidence,
recommended probes and relationships have immutable revision digests and a
predecessor chain. A mutation and its evidence commit together in one SQLite
transaction, advancing the session revision without modifying analysis state.
Missing/cross-session evidence, self-links, dependency cycles and stale revisions
are rejected. Reads authenticate complete history and mutation evidence.

A resolved question has a `verified`, `withdrawn` or `out-of-scope` disposition.
`verified` requires a supporting **proved** observation that matches the anchor's
provider, operation and claim. `check` claims may match by their complete semantic
proof key; other claims require identical arguments and input-state digest.
Contradicting evidence must be explicitly reconciled before verified resolution.
A proof of another output, a changed focus or a different provider cannot close
an anchored claim. Generic unanchored questions can be withdrawn, but cannot be
marked formally verified. Matching is deliberately conservative when a failed
operation did not record a semantic key.

Registry evidence always has status `observed` and `proof_admission: false`.
Neither a disposition nor its free-text rationale admits a word replacement,
certifies an ECO patch, changes historical scores, or proves arbitrary prose.
Existing provider checks remain the only admission path. Reopening a question
adds history instead of deleting its previous resolution.

The registry accepts at most 10,000 revisions per session, with bounded text,
links and probes; list responses are paged. Export captures operation evidence,
historical failures and all question revisions in one SQLite read snapshot,
including during concurrent writes. Existing databases gain an empty registry;
old observations are not automatically reclassified. This follows the inspected
[REA question model](https://github.com/morluto/rea/blob/40b9c03f996270e944ff07cafb63be15ce903708/src/domain/residualUnknown.ts)
and [ledger](https://github.com/morluto/rea/blob/40b9c03f996270e944ff07cafb63be15ce903708/src/application/investigation/EvidenceLedger.ts).
Evidence bundle import and binary/runtime provider parity remain outside this
implementation; benchmark gains require separate experiments.

### Primary-input ECO ranking

`rank_targets(include_inputs=True)` includes primary-input bits before internal
outputs in the bounded trial pool. Implementation stimuli are overridden while
reference stimuli retain their original values. An input's original value can
be proposed through its `target_in` patch port, including an inverted reuse.
The default remains gate-output ranking. These results are sampled candidates;
`propose_patch` and `combine` must validate the actual all-fanout patch against
all reference outputs, including the independent original-source checker.
`rectify_target` and joint cut selection accept original gate outputs and primary-input bits. Selected native input ports remain available as old values; all original uses of a cut input go through its independent repair wire.

`rank_targets(symbolic_seeds=True)` supplements directed/random stimuli with
up to 32 distinct SAT difference witnesses, checking at most 64 original output
bits. Each witness is independently simulated before being added. The original
input words are shared by the implementation and reference miter; forcing a
repair target later only changes the implementation. Results report truncated
or unknown checks, and remain candidates even when no witness is found. SAT
calls share the enclosing application's hard worker deadline. This is a search
improvement, not a patch-feasibility or equivalence certificate.

Joint primary-input cuts preserve native port names and widths for the old-value domain. `emit_full` routes every selected input fanout and direct output projection through an undriven canonical repair wire. Staged patch combination uses this same cut graph before injecting synthesized drivers. Exported patch ports use the existing `target_in` convention; support validity alone still does not certify the actual patch.

Native unchanged output projections can be eligible shared support. Joint ECO maps them back to original G1 names and deduplicates aliases in the solver candidate pool before support search. Wire-only synthesized patches receive an explicit buffer in internal verification, then pass through the same actual exported-patch and original-source verification as other patch forms.

### Bounded small-logic ECO hypotheses

`rank_targets(logic_pool=1..32)` can propose one two-input Boolean gate with
optional input inversions over a bounded stable-signal pool. Immediate and
second-level G1 fanins precede primary inputs and other stable nets. A selected
primary input can read its old value through `target_in`; target descendants
are excluded. The default `logic_pool=0` keeps this search disabled. Candidate
rows contain up to eight sampled hypotheses, scalar `top_eco` source, an
independent source-cost estimate, and explicit pool/result truncation fields.

The hypotheses satisfy only sampled counterfactual onset/offset care sets.
Even directed samples and SAT difference seeds can miss another input region.
Use `propose_patch` then `combine` to prove the actual artifact on every R2
output, including the independent original-source check. The regression suite
contains a rare condition for which the proposed OR passes 512 samples but
the exported patch is refuted by complete equivalence checking. A bounded
pool without a successful proposal proves neither infeasibility nor optimality.

### Joint constant-cut proposals

`constant_repair` searches up to eight simultaneous constant overrides in a
bounded differing-output cone (up to 512 original G1 nets). Incremental SAT
shares selection/value variables across concrete input traces. A separate
all-output miter finds raw-input counterexamples; each one must independently
replay against the actual parsed patch application before refining the learner.
Primary-input fanouts and direct output projections use the repaired values.
The programmed cut graph preserves original gate drivers and routes original
fanins through the selected overrides, including ancestor/descendant cut sets.

`mode=zero`, `one` or `any` restricts the constant family. A failed/bounded
search proves no global infeasibility or optimality. A successful programmed
miter check stages only a candidate via `propose_patch`; `combine` still checks
the actual exported artifact and the independent original-source semantics.
Tests deliberately corrupt the lowering after the programmed SAT result: the
candidate remains unproved and actual artifact verification rejects it.
The cooperative search budget is checked between phases and SAT calls; the
application worker is the hard deadline. Failed searches retain prior staged
state without claiming it as a new result.

### Joint Boolean resubstitution proposals

`search_patch` searches subsets of the points supplied through `select_targets`,
or uses a bounded automatic point pool. The unary family includes constants,
copies and complements; binary adds all ten genuinely two-variable Boolean
functions. It shares library-choice variables across input traces and tries
source-cost bounds from1 through `max_cost`, reusing counterexamples between
bounds. Cost counts distinct imported support ports and constants plus the
binary-gate contribution, and is checked against the emitted scalar artifact.
This is a finite raw-source library search, not proof of a globally minimal ECO
patch; subsequent artifact/context optimization may reduce the cost further.

The programmed CNF allocates every signal before adding constraints, because
an all-options graph can contain conditional cycles. Each selected candidate
must be a structurally valid acyclic application before its all-output miter
is queried. Cycle constraints include both the selected choices to change and
unselected original fanin edges that could be cut to break the cycle. They do
not discard valid supersets. A patch read of a selected signal uses its old
driver via `target_in`; another selected ancestor still changes that driver's
fanins. Native `_in` names are checked against the actual parser/application
mapping, not assumed to denote the intended signal.

Only actual-patch counterexamples that independently replay are learned.
Programmed SAT success stages a candidate through `propose_patch`; `combine`
retains the independent original-source proof. Tests cover each Boolean
function against independently applied gates, coupled old-driver semantics,
cycle breaking by an additional cut, naming collisions, shared-constant cost,
unknown outcomes, zero-PI designs, and deliberately wrong lowering. Search
budgets are cooperative between SAT calls; the application worker enforces the
hard deadline. Failed searches leave previous staged state without claiming it
as a new result.


## Untrusted external decomposition witnesses

`check_artifact(decomposition=...)` accepts the public
`netx.decomposition.v1` contract: ordered one-bit PI groups and gate-driven word
cuts, with expressions and explicit bindings to actual candidate instance paths.
Every selected instance has one result bus and exactly the expression's input
ports. Paths must be distinct and nonoverlapping; repeated uses of a source
module are independently specialized after actual parameter elaboration.

The checker creates a fresh source session, without importing the caller's words
or solved/proof labels. A whole-output CEC first bridges the named canonical bit
graph to an independently lowered original source. Each proposed original word
is then reproved in dependency order. Actual instance bodies are checked on free
input bits. Finally, all selected component outputs are universally abstracted
and every component input connection, residual gate and original output is
checked together. A failed local proposal remains unknown, rather than refuting
the full artifact; the independent PI/direct-output checker remains a fallback.

The native mixed finalizer exports `verification_hints` in the same optional
final-file format. These are untrusted definitions tied to the exact artifact
SHA, not a portable proof label. The common final-file grader accepts this
format in either programming arm. Existing IR and historical results are never
mutated by rechecking an external decomposition. Backend limits remain per
stage; the application owns the hard total operation deadline.


### Explicit RTL materialization

`Investigation.export_artifact` is a shared application action used by the CLI
`export-artifact SESSION EVIDENCE SHA DIRECTORY` and the optional MCP
`export_artifact` tool. The caller selects an exact immutable evidence record
and the UTF-8 SHA256 of its task artifact. The action authenticates the session,
target snapshot, provider, source implementation and configured toolchain, then
copies the full retained `candidate_verilog` or `patch_v` bytes. It never ranks
records or grants a proof. A candidate/refuted source remains explicitly
candidate/refuted in the receipt; export itself has status observed. Export does
not change session state or revisions. Retain the receipt alongside the selected
source evidence when auditing an external write.

The host supplies one existing destination directory (`NETX_ARTIFACT_DIRECTORY`
for MCP); models cannot choose a path through the tool. Production MCP omits the
tool unless that directory is configured. CLI callers explicitly supply it.
Task filenames are fixed: `candidate.v` plus optional `witnesses.json`, or
`patch.v`. Existing regular slots are replaced by temporary-file renames, never
truncated in place; directory traversal rejects symlinks and special files.
Artifact and hint limits match final grading (2MB and 1MB). Hints are untrusted,
SHA-bound proposals from the selected record, never imported proof labels. New
hints are installed before RTL; interrupted pairs fail the SHA binding rather
than certifying mismatching bytes. Exporting reverse RTL without hints removes
the old witness slot. ECO export touches only its patch slot. Concurrent edits
by a caller after export can change the final file; receipts do not authenticate
that later file. The independent grader always reads and proves its actual bytes.


### Explicit incumbent patch improvement

ECO2021 `improve_patch` accepts only a selected evidence ID, exact artifact SHA
and bounded search/proof settings. Artifact selection shares the export action's
read-only target/provider/implementation/toolchain authentication. The host
additionally requires a proved record containing the complete graph plus raw
G1/R2 certificate for these exact bytes and original source hashes. Selected
bytes and this authenticated certificate enter the worker through a separate
host-owned field; callers cannot submit certificate labels, patch text, paths or
a cost bound through this operation. A new session is required after source or
tool changes. Whole-original-source proof reuse is independent of mutable patch
staging, and the result identifies the exact incumbent evidence/revision.

The provider recomputes published source cost and tries strictly cheaper unary
or binary-library proposals at the incumbent points and then an automatic
pool. Each child search owns a separate time slice, inherits the outer worker's
process group and is stopped directly on timeout. The application composition
root injects that runner; the provider does not own detached process lifecycles.
The full call deadline includes request preparation and is passed to the worker
as a monotonic deadline. Local phase limits reserve time for candidate checking;
the outer worker still provides the hard whole-operation limit.

Programmed SAT results are proposals. A cheaper selection must pass the shared
actual-application graph proof and independent raw-G1/R2 all-output CEC, with
matching artifact/source hashes, before its phase budget expires. Any candidate
failure, timeout, higher actual cost or mismatching proof retains the incumbent
(or the already independently proved improvement from an earlier phase). The
returned selected artifact remains proved; `improvement.improved` and both costs
separately report whether anything improved. Library bounds (at most8 targets,
32 cost and configured target/support pools) establish no global optimum. The
operation never changes patch staging; explicitly export the desired result, or
stage it through existing APIs if further composition is needed. If the outer
worker itself times out, no state is applied and the original immutable evidence
remains available.

Focused presentation pages large `improvement.attempts` lists by exact immutable
result pointer and text hash, retaining selected proof scope, baseline reference
and both actual costs inline. Candidate source hashes must agree with the
authenticated incumbent certificate, even if another input path changes.


### Standard port declarations and independent score reporting

The structural frontend accepts ANSI input/output headers with inherited
direction/range, optional wire net types and escaped identifiers, in addition to
body declarations. Scalar ECO cost parsing independently recognizes ANSI
headers, counts signal names once and records declaration style. This changes
syntax coverage, not the primitive/constant/wire formula or all-fanout patch
semantics. Patch ports remain scalar in this adapter; vector front-netlist ports
remain supported in the structural reverse frontend. Signed/behavioral or mixed
unsupported declarations still fail explicitly. Complete raw-source CEC binds
the actual original bytes, not a rewritten replacement file.

A final ECO grader records its completed raw-source proof before attempting the
independent cost audit. An unavailable metric cannot erase that proof. Quality
still requires a measured cost; proof, score availability and declaration-style
metadata are distinct. Production and experiment prompts request the published
non-ANSI presentation for new patch outputs, while parsers also understand the
standard ANSI presentation.


### Incumbent-preserving local resubstitution

The first optional improvement phase keeps the entire incumbent target set and
all unaffected patch gates. It can optimize incumbents with more than8 targets;
the8-target/32-cost bounds apply to the later from-scratch joint-library phases.
For a bounded set of patch cones it tests constants, copies/complements and
two-input Boolean functions over existing patch imports and nearby stable G1
signals. Shared-import use and pruning are scored with the actual emitted RTL
formula. Packed simulation proposes matches; incremental SAT checks node
equality within the parsed incumbent composition before emitting up to8
proposals. These node checks are not new-artifact proofs. Cycles and ambiguous
old-value import mappings are rejected. Every candidate still receives the same
parent-owned graph and raw-source all-output checks, with the incumbent's exact
source binding, before strict cost improvement can be selected. Malformed,
refuted or unproved proposals do not hide later valid proposals or erase the
retained proved incumbent. This remains a finite heuristic, not global synthesis
completeness or optimality.

## Certified arithmetic recovery and candidate checking

`recover_arithmetic` is an explicit reverse-provider operation, shared by the
JSON CLI and stdio MCP. It derives exact Boolean polynomials from the immutable
original bit graph using local adder truth tables, optional SAT-certified carry
relations, and early buffer/inverter normalization. Simulation only proposes
relations. Every admitted relation is freshly proved in the same independent
input-bit view. No saved word, solved-expression label, or caller proof status
is used, and this operation does not modify the IR overlay.

With no supplied outputs it extracts source expressions. Optional `outputs`
requires a specification for **every** original output, for example
`{"y":{"expr":"a*b+c","signed":["a","b"]}}`. These are requested
specifications that must match the freshly recovered source polynomial, not
witnesses that can be silently ignored. Signed input views are per output.
Optional `verilog` is the actual complete `top` artifact to check instead of
emitting one. A coefficient mismatch or unsupported shape remains unknown;
it is not converted into a semantic counterexample without replay.

The actual artifact must be closed, acyclic, two-state combinational RTL with
the original public interface. An independent Yosys word-cell interpreter
checks every actual output polynomial. A separate all-output CEC bridges the
canonical bit graph to the original source parsed independently by Yosys.
An explicit source port wrapper preserves original bit order and distinguishes
escaped scalar names containing brackets from buses. Successful evidence binds
source/artifact SHA, current-view digest, relation digest, all output widths,
frontend bridge, query outcomes and actual source cost. Artifact proof does
not admit arbitrary word facts. State and focused views are rejected by this
public artifact operation; the internal symbolic helper scopes its facts to
the exact supplied independent-input graph.

For example, after `netx open`, invoke:

```sh
netx call SESSION_ID recover_arithmetic --args '{"budget_s":150}' --timeout 180
```

Then inspect immutable evidence and explicitly export the selected candidate
with `netx export-artifact`. `budget_s` covers this method's phases; the outer
call deadline also covers restoration, frontend work and scoring and remains
the hard process-group limit. Default limits are 200000 polynomial terms,
16384 SAT queries, 24 cuts per node and 1000 conflicts per query. Unsupported
narrow arithmetic followed by widening, exhausted bounds and unknown solver
answers never establish equivalence. Without the optional `python-sat`
backend the SAT supplement is skipped, `bounded_sat_available` is false, and
only independently checked local relations are used.

This is a bounded arithmetic method, not a universal decompiler or a claim of
SOTA. Full production and public-corpus validation are recorded separately
from the earlier source-derived test22 research prototype and from frozen
Agent cohorts. New releases never overwrite their historical native results.

The evaluation-only bound `atomic` and `mixed` policies exclude this complete
recovery tactic just as they exclude `recover`. The production CLI/MCP still
exposes it. A prospective experiment that includes the new tactic must declare
that capability explicitly; historical policy names and frozen cohorts do not
silently gain a new whole-source recovery operation. Constant nonnegative powers
retain their native source `**` and use the existing exact verification techmap.

### Cycle-safe macro scheduling and small dynamic shifts

Certified original-view adder identities may form a cycle after sum/carry
substitution and BUF/NOT aliasing, even though the source circuit is acyclic.
The arithmetic backend now removes a lowest-priority relation on each detected
rewrite cycle and restores **both** original endpoint drivers. Other relations
keep their independent original-view proofs. This is a bounded optimization
fallback; actual source cycles are still rejected. Evidence records the removed
relation digest, count and up to eight cycle examples. Removing these cycles
alone does not guarantee that the later polynomial term bound is met.

Dynamic left shifts are normalized exactly by enumerating every assignment of
at most eight independent control input bits and applying an integer Möbius
transform modulo the output width. This is complete-domain interpolation, not
sampled fitting. The AST and actual Yosys `$shl` cell are interpreted separately;
the actual artifact retains its shift operator for source-cost accounting.
Extracted expressions use the existing cost-monotone simplifier, including
`(1 << b) * a -> a << b`, before being independently rechecked against the source
polynomial and the actual emitted artifact.
Verilog shift counts are unsigned bit vectors, while only A's signedness affects
extension. Repeated/routed control bits and constant padding are preserved.
Actual computed controls remain unsupported. AST controls are restricted to bit
views of input words whose total declared width is at most eight; negative shift
counts, arithmetic truncation followed by widening, and exhausted work/term
bounds remain unknown. This changes only the explicit arithmetic operation;
existing frozen Agent comparison policies and results are unchanged.


### Scoped word proofs and actual word-cell bit views

The ordinary expression checker now tries a bounded exact polynomial certificate
before external SCA backends, after its simulation and small-domain exhaustive
checks. This fast path is limited to 1024 gates and at most ten seconds (or the
requested shorter backend timeout). It derives all adder facts again from the
current view, including independent free word cuts. Certificates bind the view,
relation and polynomial digests and expose bounded query/rewrite observations.
Unknown, unsupported syntax, coefficient mismatch and exhausted bounds fall
through to the existing arithmetic, control partition and ABC methods. No
coefficient mismatch is presented as a semantic counterexample. Legal-input
restrictions are not used to weaken this certificate: it proves all inputs.
Existing right-shift augmentation can reuse the same kernel on its freshly
constructed larger output. This helper admits no IR fact by itself; normal
replace/commit and replay rules still apply.

The AST normalizer supports constant right shifts and bit masks of independent
input words, including signed extension and the native one-bit 0/1 convention.
It does not read arbitrary bits of a truncated arithmetic intermediate. Actual
component verification now tries an independent Yosys word-cell polynomial
interpreter after the existing affine check and before lowering the component
to an AIG. It supports routed input bits, constant right-shift cells and bitwise
AND of primary bits/proved constants, alongside its existing arithmetic cells.
A computed bit is usable as a constant only after its complete word polynomial
has been proved constant; variable bits of arithmetic remain unsupported. The
logical `$shr` and arithmetic `$sshr` rules retain the actual cell output width
when only a low prefix is demanded. Actual dynamic right shifts remain
unsupported. Each component's public interface, actual source hash and complete
normalized polynomial are checked independently of its proposed expression.
Whole source replay, all component connections, residual logic and all design
outputs must still pass the compositional verifier.

Two exploratory test26 variants retained their complete negative evidence:
a broadly applied ten-second bit-polynomial attempt added overhead on large
actual AIGs. The accepted design limits that fast path and checks actual word
cells before AIG fallback. These diagnostics are posthoc checks of an untrusted
existing candidate/decomposition, not native Agent recovery, a new contest
score, or SOTA evidence. Existing frozen Agent runs and capability policies do
not change when the implementation is updated.


### Verification-only full-source arithmetic in check_artifact

`check_artifact` now shares the existing source-certified arithmetic kernel when
checking caller-provided structural-Verilog artifacts. This mode never extracts,
emits or chooses an answer: the exact supplied text must pass independent closed
RTL validation, actual word-cell polynomial normalization, equality at every
original output, and the raw-source/canonical bridge. Source and candidate hashes
are bound, source changes before completion leave the result unknown, and no
word/solved assertion is imported or admitted. Optional witnesses remain proposals,
not required specifications. A successful whole-output proof does not certify
unused word definitions. Explicit decomposition still tries its source/component/
wiring replay first; a failed attempt remains visible if a separate whole-output
method succeeds.

Without a decomposition, arithmetic verification is attempted before expensive
legacy miters. With a supplied candidate, the arithmetic kernel first verifies
that the actual artifact is closed and interpretable before spending the source
polynomial budget. This local preflight cache is bound to the immutable text and
all original ports; it carries no equivalence assertion and is not reused across
calls. Generated-answer mode in recover_arithmetic retains its separate checks.
Unsupported arithmetic shapes, mismatches or exhausted bounds fall through to
the established hybrid checker. A universal arithmetic proof covers any narrower
legal-input domain; legal-only equivalence can still use the existing fallback.

`arithmetic_timeout` defaults to `abc_timeout`, is at most1800 seconds, and zero
skips this backend. The application passes its own private monotonic deadline;
this parameter is not exposed in the operation schema. Every frontend/proof stage
remains inside the owned process-group deadline. CLI, stdio MCP, direct and batch
invocations share this implementation. Existing frozen experiments keep their
original source, prompts, native status, usage and times. A symmetric later check
of old final files is reported only as a posthoc verification result, never a
replacement native Agent score or a new recovery result. The verification-only
backend does not silently expose full-answer recovery through evaluation policies.

### Finite input views in arithmetic witness specifications

The external arithmetic backend accepts concatenations of finite primary-input
views. Each part is truncated to its declared packing width; slices, constants,
zero extension, native signed-input extension and explicit signed casts retain
their exact integer semantics. Native one-bit inputs keep NetX's 0/1 convention,
while an explicit signed one-bit cast can represent -1. Translation uses bounded
input bit ranges and integer addition/multiplication, with no sampled values or
recovered source expressions. Arithmetic computed inside a packed part remains
unsupported. Admissibility is only a backend eligibility check: the original and
actual artifact still require their separate complete proofs. This change does
not alter frozen experiment sources or retroactively change their scores.

### Explicit arithmetic capability in the programming-agent evaluation

The programming-lab harness has an opt-in `--netx-policy arithmetic` arm. It adds
exactly `recover_arithmetic` to the existing mixed-policy operation surface;
legacy canned recovery/solve flows remain excluded. `atomic` and `mixed` keep
their existing exclusions, and the original frozen model experiments retain
those original sources and prompts. This is a separately declared capability
study, not a relabeling of an older arm.

The generic programming lab, target binding, deadline, evidence ledger, optional
untrusted witnesses and independent final-file grader are shared across arms.
Arithmetic recovery is optional, bounded and read-only with respect to the IR.
A candidate is not automatically submitted: the agent must explicitly export
selected evidence and its exact artifact hash, or write its chosen final file.
Only that final file is graded. The evaluator records the bound MCP policy
implementation hash as well as the generic harness and NetX implementation.
ECO gets the existing mixed surface under this policy; no new ECO solver is
silently enabled. The older MCP-only benchmark CLI keeps its existing policies.

The capability-arm stdio test also exposed a structural frontend formatting bug:
legal body declarations such as `output[1:0]y` were rejected. Declaration keywords
now use a token boundary followed by optional whitespace, preserving identifier
boundaries. Eight whitespace combinations for input/output/wire ranges are
checked against the same canonical bit graph and independent Yosys simulation;
a keyword prefix inside an identifier still fails. This broadens accepted source
formatting without assigning new meaning to previously accepted syntax.


### ECO shared-source specialization

The optional `improve_patch(source_sharing=true)` phase separates globally shared
old-driver source choices from all-fanout target choices. Its cost1/2 unary
program can use up to512 considered targets together; the existing eight-point
joint-library cap does not apply to this explicitly enabled phase. Programmed
SAT results remain candidates, with independent actual graph/raw-source proof,
exact cost/hash binding and explicit export required by the same application.
See [shared-source semantics and limits](source-sharing.md).


## Arithmetic normalization evidence

A normalizer is an untrusted graph transformation until an independent check
proves the complete before/after graph under an explicit PI/PO binding. Command
success, an arithmetic-tree match, or a positive check of selected roots cannot
replace this bridge. A negative verdict on a transformed or abstract problem
is not a raw-design refutation unless its input replays as a mismatch on the
original and actual candidate. Unknown bridges and nonreplaying counterexamples
remain unknown. These requirements also apply to any future word-boundary
grafting provider. Experimental normalization strategies must not silently
change the canonical source graph or enter an active overlay.


## Actual typed module verification

The optional actual-body decomposition backend preserves the candidate's
declared intermediate widths through the independent RTL frontend. An
eight-bit difference feeding a 24-bit product remains that typed circuit; a
new wide integer expression is not substituted as its implementation. The
canonical original bit graph still supplies the semantics. Direct comparison
uses exact original/free-cut bit bindings and complete local output words,
followed by the full original-source bridge and universal component-input
and public-output wiring check. This supports mixed bit/word investigation
without making the proposed word expression an authority.

Actual-mode partial results are scoped component evidence, not artifact
proofs or admitted word definitions. Its explicit selector returns those
obligations without hidden fallback; the default expression replay policy
remains available. See [component proof semantics](compositional-proofs.md).
