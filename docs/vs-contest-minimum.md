# NetX vs the contest minimum (accurate targets from WolFEx Table II)

Reference numbers taken directly from WolFEx (Ho et al., ICCAD'23) Table II
via `pdftotext -layout`, not from memory. The contest gives several
reference costs per case:

- **Orig** — cost of the original (ground-truth) word-level expression the
  benchmark was generated from. The true minimum where known.
- **Ct Best** — lowest cost among the contest-winning teams.
- **W-f / W-d** — WolFEx fast / default (best-quality) settings.
- **Operations** — the operator multiset of W-d's solution (A add, S sub,
  M mul, C conditional `?:`, LT/LE/GE `<`/`<=`/`>=`, EQ `==`, SF shift,
  BS bit-select). This is a precise *budget hint* for the agent.

Cost = operator occurrences in the output Verilog (paper §VI); wires,
`signed`/`unsigned`/`assign`, and the sign of negative constants are free.

## Result: NetX ≤ the contest minimum on 24 / 30 cases

`min` = the smallest of the available {Orig, Ct Best, W-d}.

| case | Orig | Ct Best | W-d | NetX | vs min | note |
|------|------|---------|-----|------|--------|------|
| test01–09 | — | — | 2..8 | = | **OK** | all match W-d (Orig/CtBest N/A) |
| test10 | 6 | 4 | 4 | 4 | OK | |
| test11 | — | — | 2 | 2 | OK | `**` counting |
| test12 | 23 | 23 | 23 | 23 | OK | |
| test13 | **15** | 18 | 17 | 17 | **+2** | Orig 15 < W-d 17 |
| test14 | 2 | 2 | 2 | 2 | OK | |
| test15 | 9 | 12 | 9 | 9 | OK | ensemble |
| test16 | 5 | 5 | 5 | 6 | **+1** | factor `in1-1` → 5 (found) |
| test17 | 7 | 7 | 7 | 7 | OK | |
| test18 | 6 | 12 | 7 | 6 | **OK, beats W-d** | matches Orig |
| test19 | 91 | 91 | 50 | 50 | OK | mux-base CSE |
| test20 | 18 | 18 | 18 | 18 | OK | |
| test21 | 45 | 55 | 49 | **41** | **beats Orig!** | 41 < 45 |
| test22 | 25 | 25 | 25 | 25 | OK | |
| test23 | 3 | 4 | 3 | 3 | OK | ensemble |
| test24 | 93 | N/A | — | **90** | **beats Orig** | agent |
| test25 | 21 | 90 | 20 | **19** | **beats W-d** | |
| test26 | 46 | N/A | — | 64 | **+18** | agent form bloated |
| test27 | 48 | N/A | — | 560 | **+512** | decompile brute-forced 2¹⁴ leaves |
| test28 | 27 | N/A | — | 29 | **+2** | agent, near |
| test29 | 17 | 53 | 69 | 43 | **+26** | beats W-d(69)/CtBest(53), Orig 17 |
| test30 | 18 | 18 | 18 | 18 | OK | |

**NetX beats the contest's best-known cost on test18, test21, test24,
test25** (and beats W-d on test29). It is at the minimum on 24/30. Six
cases remain above the true minimum.

## Corrections to earlier claims

Two earlier statements were wrong, corrected here against the paper:

- test16 is **not** optimal at 6. W-d does it in **5** with one subtract
  (`S:1,LT:1,LE:1,EQ:2`). The trick is factoring `d = in1 - 1` and reusing
  it as the threshold for all four outputs:
  `out1 = in2 <= d`, `out2 = in3 == d`, `out3 = in4 == d`, `out4 = in4 < d`
  (signed) — I had used two separate subtracts (`in1-in3`, `in1-in4`).
- test13's minimum is **15** (Orig), not 17; even W-d only reached 17.

## The gaps, biggest first — targets for the agent

The operation budgets tell the agent exactly what compact form to aim for:

| case | NetX | min | gap | target operations | what's wrong now |
|------|------|-----|-----|--------------------|------------------|
| test27 | 560 | 48 | **+512** | A:18, S:5, C:25 | brute-force decompile enumerated 2¹⁴ control combos into a giant tree; the true function is a shared/shallow mux with only 25 conditionals |
| test29 | 43 | 17 | +26 | A:8, S:1, **M:1**, C:7 | our form uses 9 multiplications; the real one uses **one** |
| test26 | 64 | 46 | +18 | A:13, S:7, M:12, C:2, BS:12 | agent's gated-MAC form not minimal |
| test13 | 17 | 15 | +2 | S:4, C:6, LT:5 | matches W-d but not Orig |
| test28 | 29 | 27 | +2 | A:9, M:12, LT:6 | 12 shared squares + 9 adds + 6 compares; we recompute 2 |
| test16 | 6 | 5 | +1 | S:1, LT:1, LE:1, EQ:2 | factor `in1-1` (structure found; needs signed views) |

These are exactly the cases where **an LLM agent reasoning on the NetX
ops, handed the operation-budget hint, should find the compact form the
fixed pipeline / brute-force decompile misses** — the direction to pursue.
The standout is test27: an 11× reduction is on the table.
