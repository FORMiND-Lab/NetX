# Phase 1: Word-Level Function Extraction (WolFEx reproduction + NetX PoC)

Goal: build the extraction substrate NetX's `derive` operations stand on, by
(1) reproducing WolFEx (Ho et al., ICCAD'23) and (2) beating it with a
decomposition-first flow.

## What WolFEx does (paper summary)

Per PO word, three racing techniques, then e-graph cost minimization:

1. **Polynomial rewriting (PR)** — backward-rewrite the PO word polynomial
   `Σ 2^i y_i` through the gate algebra (`¬a→1−a`, `ab`, `a+b−ab`, `a+b−2ab`)
   into a multilinear PI polynomial; then `EXTRACT-WORD` factors out `X^k`,
   `k^X`, `(X==k)` divisors recursively (Alg. 1). Truncation handled by
   mod-2^ℓ coefficient correction; aggressive truncation to the low ≤10 bits
   used as an abstraction (Sec. V-A), refined via CEC.
2. **Symbolic regression + SAT refinement (SR)** — PySR over word-valued
   samples; loss-0 expressions verified by CEC; counterexamples appended
   (CEGIS, Alg. 2).
3. **Linear coefficient fitting (LCF)** — solve linear systems for
   linear/multiplicative/exponential/polynomial coefficient templates;
   comparators via boundary binary search + fitting the boundary function.

Results in paper: solves 26/30 contest cases, total score 15.74 vs 11.17 for
the contest winner; most cases within 10 minutes.

## Our reproduction (branch `wolfex-repro`)

Same architecture, self-contained implementations:

| Paper component | Ours |
|---|---|
| PR + EXTRACT-WORD | `netx/poly/rewrite.py`, `netx/poly/extract.py` (indexed substitution, mod-2^ℓ centered residues, X^k / 2^X / X==k) |
| PySR engine | `netx/regress/sr.py`: deterministic enumerative search (skeletons + exact integer constant fitting) with nested Shannon splits on 1-bit vars; same CEGIS wrapper |
| LCF | `netx/regress/lcf.py`: exact rational solving (linear + degree-2), comparator boundary search |
| CEC | `netx/verify/cec.py`: word-level sim refutation + yosys/abc `cec`, bounded-effort "presumed" policy as in the paper |
| egg + ILP minimization | `netx/expr/simplify.py`: local cost-monotone rewrites only (gap: no cross-PO e-graph sharing yet) |

Known deviations:
- SR engine is enumerative instead of GP/PySR (no Julia dependency; still
  plays the "loss-0 search" role of Alg. 2).
- Control-input case enumeration (Sec. V-D) lives inside SR as recursive
  Shannon splits rather than as a separate outer loop.
- No e-graph/ILP stage; costs on distributed forms can be 1-2 above optimum
  (e.g. `a*c+b*c+…` vs `(a+b)*c`).
- Contest benchmark suite is not public; `benchmarks/gen.py` synthesizes 14
  lookalike cases (AST ground truth → yosys+abc → AIG), plus the two real
  contest circuits shipped with the reference repos (test01, test17).

## PoC direction (branch `poc`)

Replace the "three racing monolithic fitters" with a decomposition-first
pipeline of reusable semantic operations (NetX ops):

1. **Control skeleton discovery** (locate/derive): find 1-bit inputs and
   small words acting as select lines by simulation sensitivity; build the
   Ite skeleton by recursive cofactoring *before* any arithmetic fitting,
   de-duplicating cofactors by simulation signature so shared subexpressions
   are found by construction (not by post-hoc e-graphs).
2. **Exact word interpolation** (derive): on each control-free cofactor, fit
   a sparse integer polynomial over the support words by degree probing +
   exact linear solving mod 2^ℓ (subsumes LCF and the arithmetic part of SR,
   deterministic, no timeout knob).
3. **Truncated PR as oracle** (assess): the mod-2^k polynomial from the
   cheap truncated rewrite of *any* net, not just POs — used to seed
   interpolation bases and to rank candidate word groupings.
4. **CEGIS everywhere**: all candidates verified by the shared CEC object;
   counterexamples are added to the *persistent* sample store shared across
   POs (WolFEx re-samples per PO).

Expected wins: fewer CEC iterations, no SR search timeouts, natural sharing
across POs, and graceful degradation to per-cofactor gate fallback.
