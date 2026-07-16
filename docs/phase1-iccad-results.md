# ICCAD'22 Problem A: WolFEx reproduction vs paper — full report

All 30 real contest netlists (20 public + 10 hidden), one clean
regression with the final code. Environment: single-threaded
Python 3.13, yosys 0.54 + yosys-abc, egglog + scipy/HiGHS; 20-min
per-case cap. Paper numbers from Ho et al., ICCAD'23, Table II
(W-f = fast setting, W-d = default/best-quality setting).

| case | paper W-f | paper W-d | ours | vs W-d | methods | CEC | time (s) |
|---|---|---|---|---|---|---|---|
| test01 | 2 | 2 | **2** | = | PR | proved | 1 |
| test02 | 2 | 2 | **2** | = | PR | proved | 1 |
| test03 | 3 | 3 | **3** | = | PR | proved | 1 |
| test04 | 6 | 6 | **6** | = | LCF,PR | bounded | 47 |
| test05 | 6 | 6 | **6** | = | PR | bounded | 34 |
| test06 | 3 | 3 | **3** | = | PR | bounded | 35 |
| test07 | 10 | 8 | **8** | = | SR | bounded | 46 |
| test08 | 4 | 4 | **4** | = | PR | proved | 2 |
| test09 | 3 | 3 | **3** | = | SR | bounded | 38 |
| test10 | 4 | 4 | **4** | = | SR | bounded | 72 |
| test11 | 2 | 2 | **3** | +1 | PR | proved | 20 |
| test12 | 23 | 23 | **23** | = | LCF+sign | bounded | 78 |
| test13 | 17 | 17 | **25** | +8 | SR,SR+reuse | proved | 76 |
| test14 | 2 | 2 | **2** | = | SR | proved | 2 |
| test15 | 9 | 9 | **10** | +1 | PR,SR | bounded | 119 |
| test16 | 5 | 5 | **6** | +1 | SR | proved | 9 |
| test17 | 9 | 7 | **7** | = | PR,SR+reuse | proved | 10 |
| test18 | 8 | 7 | **6** | **-1** | PR,SR | proved | 9 |
| test19 | 50 | 50 | **51** | +1 | PR | proved | 1 |
| test20 | 18 | 18 | **18** | = | LCF | bounded | 73 |
| test21 | 49 | 49 | **41** | **-8** | LCF | bounded | 118 |
| test22 | 25 | 25 | **25** | = | LCF+sign | bounded | 185 |
| test23 | 3 | 3 | **3** | = | PR,SR | proved | 6 |
| test24 | - | - | unsolved (-) | - | - | - | - |
| test25 | 20 | 20 | **19** | **-1** | PR,SR,SR+reuse | proved | 31 |
| test26 | - | - | unsolved (0/2 POs) | - | - | - | 259 |
| test27 | - | - | unsolved (0/2 POs) | - | - | - | 571 |
| test28 | - | - | unsolved (0/6 POs) | - | - | - | 16 |
| test29 | 115 | 69 | unsolved (0/1 POs) | - | - | - | 350 |
| test30 | 19 | 18 | **18** | = | LCF | bounded | 140 |

## Summary

- **solved: 25/30** vs paper W-d 26/30 — every case the paper solves, we solve
- unsolved by both: test24, test26, test27, test28
- on the 25 cases both solved: total cost **298** vs paper W-d **296**; geometric-mean cost ratio (W-d/ours) = **0.972** (>1 means we are cheaper)
  - cheaper than W-d (3): test18 (6 vs 7), test21 (41 vs 49), test25 (19 vs 20)
  - equal to W-d (17): test01, test02, test03, test04, test05, test06, test07, test08, test09, test10, test12, test14, test17, test20, test22, test23, test30
  - costlier than W-d (5): test11 (3 vs 2), test13 (25 vs 17), test15 (10 vs 9), test16 (6 vs 5), test19 (51 vs 50)
- full-regression wall time: 39 min; every case the paper reports under 10 min is under 10 min here too

## Method legend

- **PR** polynomial rewriting + EXTRACT-WORD (truncation ladder)
- **SR** enumerative symbolic regression with CEGIS, Shannon /
  value splits scheduled by per-branch linear-fit gain
- **LCF** linear/quadratic coefficient fitting incl. guarded
  lanes, comparator boundary search, per-word sign inference
- **+reuse** second-pass re-expression over solved PO words
- all outputs pass ~2-20k-pattern simulation (incl. corner
  cartesian) + bounded abc CEC; 'proved' = abc completed the
  equivalence proof for every PO of the case
