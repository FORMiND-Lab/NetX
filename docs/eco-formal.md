# Formal + simulation complementary ECO (SAT rectification validation)

Following the reference paper's technique (*Efficient Rectification Signal
Validation for Optimal Functional ECO Patch Generation*), NetX's ECO flow now
pairs its fast-but-incomplete **simulation** with an exact **formal (SAT/z3)**
rectification-signal validation, so the two complement each other.

## The complementary loop (`EcoSession.solve_formal`)

For one target net `t`:

1. **feasibility (SAT)** — `∃x: (F|t=0 != G)(x) ∧ (F|t=1 != G)(x)` ⇒ a
   single-target patch cannot fix input `x` (needs a multi-net patch). UNSAT
   ⇒ single-target feasible.
2. **support search** — maintain a candidate support `S`:
   - **SAT validates** `S`: UNSAT of `S(x1)=S(x2) ∧ onset(x1) ∧ offset(x2)`
     ⇒ `S` is a *provably valid* rectification support (the target is a
     function of `S` over the whole care set, not just the samples).
   - on SAT, the model `(x1,x2)` is a **distinguishing counterexample** — a
     care conflict the sampling missed. It is fed into the simulation bank,
     and **simulation ranks** which candidate to add next (best sampled
     conflict-reduction per unit weight, among signals that separate the
     pair). SAT guarantees progress; simulation keeps it cheap and
     weight-aware. This is `netx/eco/formal.py`.
3. **support minimization** — drop the highest-weight signals whose removal
   keeps `S` SAT-valid (toward minimum resource cost).
4. **function + CEC** — realise a function over the validated `S` from the
   sample care set; abc-CEC the patched netlist vs golden; refine on any cex.

The division of labour: **simulation** proposes/ranks (fast, global,
weight-aware), **SAT** validates exactly and supplies the exact care
counterexamples sampling misses, **CEC** signs off the final function. This is
the "formal ↔ simulation" complement the paper's method embodies (SAT is the
`z3` engine here; NetX's SCA/poly-rewrite and SR are the analogous formal
complements on the *arithmetic* extraction side).

## Result on the real ICCAD-2017 benchmarks

Single-target units, `solve_formal` vs the pure-simulation `solve`:

| unit | #PI | pure-sim | **formal+SAT** |
|------|-----|----------|----------------|
| unit1 | 3 | cost 4 | **cost 4** |
| unit3 | 411 | ✗ (greedy plateau) | **cost 120 ✓** |
| unit4 | 11 | cost 45 | **cost 42** |
| unit8 | 179 | ✗ (timeout) | **cost 80 ✓** |
| unit13 | 25 | ✗ (max_iters) | **cost 3411 ✓** |
| unit2, unit7, unit15, unit18 | 157–411 | ✗ | ✗ (support > 48) |

**Coverage improved: 5 / 9 single-target units verified, up from 3** — the SAT
validation is what unlocks unit3 / unit8 / unit13, which the sampling greedy
could not separate. All solved patches are abc-CEC `equiv`.

## Honest status vs SOTA (we did **not** beat it yet)

The added formal machinery genuinely extends coverage and (with support
minimization) tightens some costs (unit4 42), but it does **not** beat the
paper's SOTA:

- **Costs are verified-correct but not optimal** — the support greedy is not
  minimum-weight (unit13's 3411 is a poor, high-weight support), and there is
  run-to-run variance. The paper *validates all feasible rectification sets*
  and picks the optimum; a greedy single set does not.
- **Large-PI single-target units don't converge** (unit2/7/15/18 need
  supports beyond the search bound) — needs the paper's candidate-quality
  heuristic and a smarter (non-greedy) set search.
- **Multi-target units (10 of 20) are unhandled** — need *joint* multi-output
  rectification (the paper's multi-output patch functions).
- **Large circuits** (unit12/20, ~14k–31k gates) make the 6-copy SAT encoding
  slow — needs incremental/AIG-level encoding instead of a fresh z3 build.

So: the framework and the formal↔simulation complement are in place and
measurably widen coverage; reaching the paper's optimality/coverage is the
next block of work (exact set validation, multi-output, incremental SAT),
now well-scoped on top of `netx/eco/formal.py`.

Reproduce: `EcoSession(F, G).solve_formal(target)`; survey over an
`iccad-2017/` clone.
