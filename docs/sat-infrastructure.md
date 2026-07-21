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
