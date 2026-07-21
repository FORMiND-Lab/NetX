# SAT as NetX symbolic infrastructure (and the ECO interface on top)

SAT is a symbolic decision procedure over a Boolean encoding of a netlist. It is
now a **first-class NetX symbolic-reasoning engine — a peer of the others, not a
subroutine of ECO**:

```
                         ┌───────────────────────────────┐
   agent / MCP / CLI     │  netx.agent · netx.mcp_server │   drives either layer
                         └───────────────┬───────────────┘
                                         │
        task interfaces      ┌───────────┴───────────┐
        (compose primitives) │  netx.eco   netx.flow │   ECO · word extraction
                             └───────────┬───────────┘
                                         │
   symbolic infrastructure  ┌────────────┴────────────────────────────────┐
   (task-neutral, peers)    │ netx.sat   netx.regress  netx.poly  netx.expr│
                            │ (SAT/CNF)  (sym-regr)   (poly)     (e-graph) │
                            └─────────────────────────────────────────────┘
```

## `netx.sat` — the infrastructure (nothing ECO-specific)

- **`engine`** — `Cnf`, `Tseitin` (netlist→CNF), `SatSolver` (incremental
  CaDiCaL via python-sat, z3 fallback). The circuit is encoded once; queries
  differ only in assumption literals.
- **`equiv`** — `equivalent(a, b)`, `differing_outputs`, `differing_bits`: exact
  combinational equivalence / diff localisation via a shared-input miter (what
  simulation can't do when differences are rare).
- **`learn`** — `Resynthesizer`: *"is target T a function of a support S, and
  which function?"* — support **validation** (UNSAT of
  `onset(x1) ∧ offset(x2) ∧ ⋀ s(x1)=s(x2)`), **minimum-weight** support (CEGIS +
  weighted set-cover MILP → provably optimal), a **greedy** valid support, and
  the **exact truth table** over a validated support. All task-neutral; a
  `CareModel` supplies the only task-specific bit: how to encode the target's
  onset/offset over the input space.
  `JointResynthesizer` generalises this to **several simultaneous,
  interdependent targets over one shared support** — *"are T1..Tk jointly a
  function of S, and which functions?"* Marginalising each target over the
  others does not converge (the marginal function is far more complex than any
  joint one); instead a support is valid iff every conflicting input pair has
  *some* joint target-vector v correct at both:
  `S(x1)=S(x2) ∧ ⋀_v (¬work(v,x1) ∨ ¬work(v,x2))` must be UNSAT, reusing the
  same CEGIS + set-cover search. `work(v)` generalises onset/offset (k=1
  reduces to exactly `Resynthesizer`'s definition); a `JointCareModel` supplies
  it. **Encoding cost**: the naive form needs 2^k circuit copies (still the
  fallback for a `JointCareModel` that can't cheaply simulate). The hot path
  (`validate`/`feasible`) instead uses O(1) copies — targets driven by *free*
  variables via `Tseitin.encode`'s literal-forcing (a generalisation: `forced`
  now accepts an existing literal, not just a constant, so a net can be wired
  to a shared/free variable — a task-neutral engine capability, not
  ECO-specific) — and grows an excluded-vector set `known_v` on demand: a
  candidate pair is checked by cheap simulation (`care.simulate_work`, no SAT)
  across all 2^k vectors; a vector that fixes both but isn't yet excluded is
  the missing piece. That growth is **truly incremental at the SAT-encoding
  level**, not just at the algorithm level: `SatSolver` now implements the same
  gate-building interface as `Cnf` (`set_const`/`eq`/`gate_and`/`gate_or`/
  `gate_xor2`, via a shared `_GateBuilder` mixin, `.add()` = `.add_clause()`),
  and `Tseitin(sink=a_live_solver)` pushes new gates DIRECTLY into that running
  solver instead of into a throwaway `Cnf` that gets bootstrapped fresh. So
  `_add_known_v` encodes only the NEW vectors each time — total encoding cost
  across a whole search is O(|known_v|), not O(|known_v|²) from re-encoding
  every previously-known vector on each growth step. This — a live-incremental
  circuit encoder, task-neutral, usable by any query needing to grow a SAT
  instance without starting over — is exactly the kind of NetX-infrastructure
  capability this was pushed toward, independent of any one reference paper.
  **Wide supports**: `exact_function`/`synthesize` no longer enumerate all
  2^|support| assignments (impractical past ~20 bits) — they use **AllSAT /
  projected enumeration** instead: repeatedly ask for any still-unvisited
  support pattern, determine its value, add a blocking clause, repeat until
  UNSAT. Cost is O(distinct *reachable* support patterns), not O(2^|support|)
  — for real circuits, support bits are rarely independent, so this is
  typically far smaller and removes the width cap entirely (bounded now only
  by a `max_patterns` safety cap, not bit-count). Verified behaviour-preserving
  (CEC-equiv) on several ICCAD-2017 multi-target units; results can differ from
  the naive design (different SAT search trajectory → different, sometimes
  *better*, local optimum) while staying correct. Honest remaining limit:
  proving *feasibility* (∃x∀v, the negated direction) doesn't benefit as much
  as `validate` from either technique — some circuits genuinely need all 2^k
  vectors excluded before the UNSAT proof closes, so `feasible()` can still be
  the dominant cost on large circuits even with incremental encoding (the
  underlying SAT instance is just hard); `JointRectify` treats a feasibility
  timeout as "proceed anyway" rather than blocking (the
  support search fails on its own if the problem is truly infeasible).

Agent-callable directly: `python -m netx.sat.cli {equivalent|diff-outputs|diff-bits} a.v b.v`.

## `netx.eco` — the interface layer (composes the infra)

ECO is now a thin consumer of `netx.sat`:

- **`formal_inc.RectifyCare`** — the ECO `CareModel`: force a target net to
  1 vs 0, compare the forced implementation to golden ⇒ onset/offset/don't-care.
  That is the *only* ECO-specific SAT logic; `RectifyIncremental` is a
  compatibility facade over `Resynthesizer`.
- **`optimal`** — `optimal_support` / `greedy_support` are ~10-line adapters
  that build the care model and call `Resynthesizer.min_support` /
  `greedy_support`, translating signal names ↔ net ids.
- **`joint.JointRectifyCare`** — the ECO `JointCareModel`: force *all* undriven
  targets to a vector v, compare to golden ⇒ work(v). Again the only ECO-
  specific SAT logic; `JointRectify` is ECO-domain glue (build `Patch`s from
  the synthesized truth tables, splice, abc-CEC) over `JointResynthesizer`.
- **`iccad21`** — the 2021 contest interface: diff via `sat.equiv`, per-bit
  function via `Resynthesizer.exact_function`, plus the contest patch I/O.
- **`session`, `patchgen`** — ECO semantics (targets, patches, costs, CEC).

Agent-callable: `python -m netx.eco.cli <op> …` (2017), `scripts/eco21_run.py`
and `netx.eco.iccad21.multi_solve_case` (2021).

## Why this shape

The same three symbolic queries — *are these two functions equal*, *is T a
function of S*, *what is that function* — recur across functional ECO,
resubstitution, Boolean matching, and word-level extraction. Keeping them in
`netx.sat` (peer of symbolic regression, polynomial rewriting, and the e-graph)
means every task layer, and the agent, reuses one exact, incremental
implementation instead of re-deriving miters and support searches per problem.
