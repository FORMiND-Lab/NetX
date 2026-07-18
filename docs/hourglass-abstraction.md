# The operation layer: a semantic ISA for netlist reasoning

This is the design that lets NetX cover a wide range of gate-level reasoning
without a bloated API, and hand structured evidence up to an agent for
higher-level functional reasoning. It is the core contribution to sell.

## The problem the sweep exposed

Solving the four cases neither WolFEx nor the fixed pipelines solve took the
agent ~3000 op calls. The distribution is the finding:

| what | where it ran | cost |
|------|--------------|------|
| behavioural observation (simulate/try_expr) | kernel ops | the bulk, well-served |
| **probe-table decompilation** (test27) | **ad-hoc Python, outside the API** | **~2000 hand-driven calls, hours** |
| residual structure analysis | ad-hoc Python | repeated, by hand |
| structural ops (cut enumeration, pattern match) | — | **never used** |

Two lessons: (1) black-box *behavioural* ops carried all the reasoning —
structural ops were dead weight; (2) a whole class of tactic (decompiling a
mux nest by batched probing) had no home in the API, so it leaked into
throwaway scripts. The API was missing a layer, not missing more ops.

## The hourglass

```
           Agent strategy  (playbook + LLM: recognise structure, pick tactic)
     ───────────────────────────────────────────────────────────
           DERIVED ops  (netx/api/macros.py): probe_affine,
           relevant_controls, decompile, residual …
           reusable tactics, composed only from kernel ops
     ─────────────────── narrow waist ───────────────────
           KERNEL ops  (~10, one semantic role each):
           observe · restrict · abstract · verify · rewrite · bind
     ───────────────────────────────────────────────────────────
           Engines: bit-parallel sim, poly rewrite, egglog, abc
```

The waist stays small and frozen. Capability grows in the derived layer —
and because derived ops add **no new semantics** (they are compositions of
kernel ops, with the same engine access, verified by construction), the
layer can grow without bloating the conceptual surface. "Wide coverage" and
"not bloated" stop being in tension.

### Kernel: six semantic roles (17 ops today, tagged in ops.py)

| role | meaning | ops |
|------|---------|-----|
| observe | query the black box | simulate (random/directed/small/corner), sim_signature |
| restrict | carve a sub-problem | `fixed=` on every op (the Shannon knife), bit-slice |
| abstract | behaviour → candidate symbolic form | rewrite, extract, interpolate, fit_linear, fit_comparator, search_predicate, search |
| verify | equivalence or refutation | try_expr (screen), check (CEC; cex always enters the bank) |
| rewrite | expression-space transform | simplify_expr, egraph |
| bind | name a result, grow the vocabulary | commit / uncommit (solved POs become variables) |

Admission rule (what keeps it small): **no strategy inside an op** (no route
ordering, no internal retry; budgets are explicit args), and a new kernel op
is admitted only if composing it from existing ops would cost >10× the
calls or destroy evidence structure. `simulate(vectors=…)` passed (62
one-hot probes in one call vs 62 calls); "solve_case" fails (pure strategy).

### Derived: tactics as first-class, reusable ops

Each returns structured *evidence*, not just an answer:

- **probe_affine** — the exact affine form a PO computes under one control
  assignment (offset, integer word coefficients, per-word signedness,
  `d·((a+b)>>k)` carries) + a residual fraction saying whether the leaf is
  truly affine. Replaces a hand-written batch of one-hot/sign/carry probes.
- **relevant_controls** — paired-toggle dependency test; catches *modifier*
  controls that only bite in a deep cofactor and that single-baseline
  signature scans miss.
- **decompile** — reconstructs a 1-bit-control mux nest over an affine
  datapath as a nested `?:` of affine leaves, by enumerating the relevant
  controls, reading every cofactor with batched directed probes, and
  compressing the table into a min-diversity tree. *This is the tactic that
  had been leaking into scripts.*
- **residual** — structured diagnosis of `circuit − candidate`: the diff
  distribution and which input-word thresholds each recurring diff
  correlates with. It *names* the missing carry/branch (e.g. "diff −1024
  correlates with in24 ≥ 453") instead of leaving the agent to eyeball
  samples.

## The ablation (the table to put in the paper)

test27 — a datapath under a nest of 24 one-bit controls, unsolved by WolFEx
and by the fixed pipelines (enumerative search gives up):

| | agent-visible op calls | wall time | verified |
|---|---|---|---|
| by-hand tactic (naive agent, decompilation in throwaway Python) | **2247** | hours | yes |
| via derived ops (`decompile`→`commit` ×2, `egraph`) | **6** | 272 s | yes (abc) |

Same engine work underneath (~1000 batched simulations, amortised inside
`decompile`); same bounded-CEC verification. The 375× collapse in
agent-visible calls *is* the abstraction win: the agent now reasons at the
level of "this PO is a mux nest → decompile it", not "probe leaf 3172".

## Division of labour (what the agent still does)

The derived layer executes tactics; the agent still supplies the judgement:

- **structure recognition** — which family a PO belongs to. decompile is a
  *structure-matched* tool, not a hammer. Of the four hard cases only test27
  is a mux-nest-over-affine case. test24's FIR uses a wider-accumulator
  sign-extension view (`w + 2^b·(w≫b−1)` read unsigned, on truncated pair
  sums); test26 is products with gated lanes; test28 is squared-norm
  compares. Each maps to a different tactic (probe_affine gives test24 its
  61 tap coefficients in one call, then the agent supplies the accumulator
  view; test26 → fit_linear ctrl_deg; test28 → hypothesis screening). The
  agent's intelligence is in the mapping.
- **cross-PO insight** — e.g. test24 out2 = `(mod2k(out1,29)>>12)+in62`,
  reusing a committed PO. No macro discovers that; the agent does, then
  `try_expr`/`commit` confirm it.
- **the workspace holds knowledge, not the agent** — sample bank (cex-
  enriched), solved pool (vocabulary), recorded verdicts. Sub-agents died to
  session limits mid-campaign; each resumed from the pickled session +
  log.jsonl with zero loss. This is what makes long autonomous reasoning
  robust, and it is a property of the *workspace* design, not the model.

## Why this generalises (the pitch)

New capability is a new *family* or *backend*, never a new kernel semantic:
sequential circuits = an unrolling family of `observe`; word-discovery on
spec-less netlists = a structural family of `observe`; a new datapath shape =
one more form family in `probe_affine`/`decompile`. The waist — the six
roles and the ~10 ops — does not move. That invariance is the claim: a small,
frozen semantic core, an open-ended derived layer, and strategy (including
inventing new tactics) left to the agent.
