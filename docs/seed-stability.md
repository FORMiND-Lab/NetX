# Seed stability analysis

Concern: are the cases where the NetX pipeline is costlier than paper W-d
caused by random-seed instability? Measured directly — the pipeline run on
each of the 6 costlier cases across 8 seeds (0–7).

## Finding: only 2 of 6 are actually seed-unstable

| case | paper W-d | seed 0 | full 8-seed costs | classification |
|------|-----------|--------|-------------------|----------------|
| test11 | 2 | 3 | 3,3,3,3,3,3,3,3 | **stable** +1 (deterministic gap, *not* variance) |
| test13 | 17 | 29 | 29,25,17,45,41,37,36,… | **seed-unstable** (17–45, 2.6× spread); min = paper |
| test15 | 9 | 11 | 11,12,11,11,10,11,**9**,10 | **seed-unstable** (9–12); min = paper (seed 6) |
| test16 | 5 | 6 | 6,6,6,6,6,6,6,6 | **stable** +1 (deterministic gap) |
| test19 | 50 | 51 | 51,51,51,51,51,51,51,51 | **stable** +1 (deterministic gap) |
| test23 | 3 | 7 | 7,5,3,3,3,5,5,5 | **seed-unstable** (3–7); min = paper (seed 2) |

Three of the six (test11, test16, test19) are **perfectly stable** across
all 8 seeds — a fixed +1 method-quality gap, not instability. The other
three (test13, test15, test23) are genuinely seed-dependent, and in **all
three the minimum over seeds equals paper W-d** — the search *can* find the
optimal form, it just doesn't from every seed.

So "costlier due to seed variance" holds for 3 of the 6 (test13/15/23); the
other three are deterministic gaps — same answer every run.

## Fix: deterministic best-of-N ensemble

`netx.flow.wolfex.run_ensemble(nl, seeds=(0,1,2))` runs the flow on a
*fixed* seed set and keeps the cheapest fully-solved result (ties → fewer
`presumed` POs, then smallest seed). The output is then a function of the
netlist alone — the search still uses randomness internally, but the
*reported* result no longer depends on which seed you happened to pass.

Exposed as `python -m netx.flow.runner --seeds 3`.

### Measured effect (deterministic; the winning seed shown)

| case | single-seed (0) | best-of-3 (0,1,2) | best-of-8 (0–7) | paper W-d |
|------|-----------------|-------------------|-----------------|-----------|
| test13 | 29 | **17** (seed 2) | 17 | 17 ✓ |
| test23 | 7 | **3** (seed 2) | 3 | 3 ✓ |
| test15 | 11 | 11 | **9** (seed 6) | 9 ✓ |

best-of-3 already collapses the two worst (test13, test23) to paper cost
deterministically. test15's paper-matching seed is #6, so it needs a
larger ensemble — best-of-8 reaches 9. The three stable-gap cases
(test11/16/19) are unchanged by any ensemble (the search never varies
there), and unaffected — they were already deterministic.

## Recommendation

1. **Report with an ensemble** (`--seeds N`, deterministic, strictly ≤ any
   single seed on every case). Two operating points:
   - **`--seeds 3`** (~3× wall time): fixes the two worst instabilities.
     26-case total 350 → **334** (test13 −12, test23 −4).
   - **`--seeds 8`** (~8×): also catches test15 (→9). 26-case total → 332.
   Pick per budget; both are seed-robust and deterministic.
2. The ensemble also protects the *equal/cheaper* cases from any hidden
   seed-downside (best-of-N ≤ any single seed), so adopting it as the
   quality default makes the whole regression seed-robust, not just these.
3. The residual **stable** gaps (test11 +1, test16 +1, test19 +1) are a
   separate, deterministic search-quality issue — not instability, they do
   not vary by seed. Candidates for cost-guided skeleton ordering in SR,
   tracked separately.

## Why the two cases are unstable (root cause)

The flow takes the *first* verified expression from SR's random restarts /
LCF's random sampling. Different seeds surface different valid expressions
of different cost, and "first found" is seed-dependent. test13/15/23 have
many valid word-level forms of widely differing cost, so first-found
scatters; test11/16/19 have essentially one form the search reaches, so
they don't scatter. The ensemble converts "first found" into "cheapest of a
fixed few" — the principled minimal fix short of making SR enumerate
strictly in cost order (the deeper, single-seed-optimal fix, future work).
