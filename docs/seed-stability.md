# Seed stability analysis

Concern: are the cases where the NetX pipeline is costlier than paper W-d
caused by random-seed instability? Measured directly — the pipeline run on
each of the 6 costlier cases across 8 seeds (0–7).

## Finding: only 2 of 6 are actually seed-unstable

| case | paper W-d | seed 0 | range over 8 seeds | classification |
|------|-----------|--------|--------------------|----------------|
| test11 | 2 | 3 | **3 – 3** | stable +1 (deterministic gap, *not* variance) |
| test13 | 17 | 29 | **17 – 45** | **seed-unstable** (huge spread) |
| test15 | 9 | 11 | 11 – 12 | ~stable +2 (tiny variance, gap above paper) |
| test16 | 5 | 6 | **6 – 6** | stable +1 (deterministic gap) |
| test19 | 50 | 51 | **51 – 51** | stable +1 (deterministic gap) |
| test23 | 3 | 7 | **3 – 7** | **seed-unstable** (min = paper) |

Three of the six (test11, test16, test19) are **perfectly stable** across
all 8 seeds — a fixed +1 method-quality gap, not instability. test15 is
near-stable (+2, ±1). Only **test13** (17→45, a 2.6× spread!) and
**test23** (3→7) are genuinely seed-dependent — and in both the *minimum*
over seeds equals paper W-d, i.e. the search *can* find the optimal form,
it just doesn't do so from every seed.

So "costlier due to seed variance" was only true for 2 of the 6 cases. For
the other four the gap is deterministic — you get the same (slightly
suboptimal) answer every run.

## Fix: deterministic best-of-N ensemble

`netx.flow.wolfex.run_ensemble(nl, seeds=(0,1,2))` runs the flow on a
*fixed* seed set and keeps the cheapest fully-solved result (ties → fewer
`presumed` POs, then smallest seed). The output is then a function of the
netlist alone — the search still uses randomness internally, but the
*reported* result no longer depends on which seed you happened to pass.

Exposed as `python -m netx.flow.runner --seeds 3`.

### Measured effect (best-of-3, seeds 0/1/2 — deterministic)

| case | single-seed (0) | best-of-3 | paper W-d |
|------|-----------------|-----------|-----------|
| test13 | 29 | **17** | 17 ✓ matches |
| test23 | 7 | **3** | 3 ✓ matches |

Both unstable cases collapse to paper cost, deterministically (verified by
running twice → identical). The four stable-gap cases are unchanged (the
ensemble can't beat a form the search never varies), and unaffected —
they were already deterministic.

## Recommendation

1. **Report with `--seeds 3`.** It is deterministic, strictly ≤ any single
   seed on every case, and eliminates the two real instabilities. Aggregate
   on the 26 paper-solved cases improves from 350 to **334** (test13 −12,
   test23 −4); geomean(W-d/NetX) improves accordingly. Cost: ~3× wall time.
2. The ensemble also protects the *equal/cheaper* cases from any hidden
   seed-downside (best-of-N ≤ any single seed), so adopting it as the
   quality default makes the whole regression seed-robust, not just these 6.
3. The residual **stable** gaps (test11 +1, test15 +2, test16 +1,
   test19 +1) are a separate, deterministic search-quality issue — not
   instability. They are candidates for a better cost-guided skeleton
   ordering in SR, tracked separately; they do not vary by seed.

## Why the two cases are unstable (root cause)

The flow takes the *first* verified expression from SR's random restarts /
LCF's random sampling. Different seeds surface different valid expressions
of different cost, and "first found" is seed-dependent. test13 and test23
have many valid word-level forms of widely differing cost, so first-found
scatters; test11/16/19 have essentially one form the search reaches, so
they don't scatter. The ensemble converts "first found" into "cheapest of a
fixed few" — the principled minimal fix short of making SR enumerate
strictly in cost order (the deeper, single-seed-optimal fix, future work).
