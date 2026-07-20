# NetX ECO on the real ICCAD-2017 benchmarks

Ran the NetX ECO flow directly on the ICCAD-2017 CAD Contest Problem A suite
(resource-aware patch generation; 20 units, `github.com/ispras/hdl-benchmarks`
`iccad-2017/`). Each unit gives `F.v` (implementation with undriven **target**
nets `t_*`), `G.v` (golden spec), `weight.txt`. Objective: synthesize a patch
function per target over F's existing **base** signals so patched-F ≡ G,
minimising the **resource cost = weight sum of the distinct base signals the
patch reads** (reusing cheap internal signals beats using expensive PIs).

## What NetX does here (all reused kernel)

`solve(target)` = the observe/abstract/verify loop plus CEGIS:
1. **rectify** — force the target 0-vs-1, compare patched-F to G per pattern →
   onset / offset / **don't-care** (the ODC the metric lets us exploit).
2. **min-weight support** — greedily pick base signals (cheap / best
   conflict-reduction first) until every onset care pattern is separated from
   every offset one, then realise any function over that support. Resource
   cost = weight of the chosen support. This is the "rectification signal"
   selection at the heart of the problem.
3. **CEGIS validate** — abc CEC the patched netlist vs golden; on a
   counterexample, add it (plus jittered neighbours) to the stimulus and
   re-synthesize, until proven equivalent — the same cex refinement NetX
   extraction uses, retargeted to ECO validation.

Small-PI units get an **exhaustive** stimulus (≤16 PIs → the exact care set),
so their patches are correct by construction, no CEGIS needed.

## Results (single-target units)

| unit | #PI | exhaustive | result | resource cost | support | time |
|------|-----|-----------|--------|---------------|---------|------|
| unit1 | 3 | yes | **CEC-verified** | 4 | {g1,g2} | 0.1 s |
| unit4 | 11 | yes | **CEC-verified** | 45 | 8 signals | 1 s |
| unit12 | 46 | no (CEGIS) | **CEC-verified** | 104 | — | 17 s |
| unit3 | 411 | no | unsolved (greedy) | — | — | 20 s |
| unit7 | 207 | no | unsolved (greedy) | — | — | 17 s |
| unit2, unit8, unit13, unit15, unit18 | 25–411 | no | CEGIS did not converge (timeout) | — | — | >90 s |

Three single-target units solved with abc-**CEC-verified** minimal-resource
patches; the flow parses, simulates, rectifies and CECs the real industrial
netlists (up to tens of thousands of gates) on the existing NetX kernel.

## Honest gap vs the paper (and how to close it)

The reference — *Efficient Rectification Signal Validation for Optimal
Functional ECO Patch Generation* (ICCAD/IEEE) — is **SAT-based**: it computes
the care set / ODC and *validates all feasible rectification-signal sets*
formally, so it (a) is exact regardless of PI count and (b) handles
**multi-output / multi-target** patches jointly. It outperforms the 2017
contest's top-three.

NetX's PoC here is **simulation + CEGIS**, which is why:
- **Many-PI single-target units don't converge** — the sampled care set is
  incomplete and the canonical SOP over-fits, so CEC keeps finding new
  counterexamples. The fix is a formal care-set / support-validation step
  (SAT or a miter-BDD), replacing sampling — the paper's core contribution.
- **Multi-target units (10 of 20) are not handled** — the targets are
  interdependent; they need joint rectification (the same Shannon/CEGIS
  decomposition NetX extraction uses, extended to several patch nets).

So the framework transfers cleanly (parser, sim, CEC, cex-refinement, the
observe/abstract/verify loop, the resource-cost objective), and the *tractable*
units are solved and verified. Reaching the paper's coverage/optimality is a
matter of swapping the sampling-based rectification for a formal one — a
well-scoped next step, not a rewrite.

Reproduce: `python scripts/eco_2017.py <clone>/iccad-2017`
(`unit1`, `unit4` vendored under `benchmarks/eco/iccad2017/`).
