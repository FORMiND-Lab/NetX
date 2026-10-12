# ICCAD'22 Problem A: WolFEx reproduction vs paper — full report

All 30 real contest netlists (20 public + 10 hidden), one clean
regression with the final code. Environment: single-threaded
Python 3.13, yosys 0.54 + yosys-abc, egglog + scipy/HiGHS; 20-min
per-case cap. Paper numbers from Ho et al., ICCAD'23, Table II
(W-f = fast setting, W-d = default/best-quality setting).

| case | paper W-f | paper W-d | ours | vs W-d | methods | CEC | time (s) |
|---|---|---|---|---|---|---|---|
| test01 | 2 | 2 | **2** | = | PR | proved | 0 |
| test02 | 2 | 2 | **2** | = | PR | proved | 0 |
| test03 | 3 | 3 | **3** | = | PR | proved | 2 |
| test04 | 6 | 6 | **6** | = | LCF,PR | bounded | 50 |
| test05 | 6 | 6 | **6** | = | PR | bounded | 33 |
| test06 | 3 | 3 | **3** | = | PR | bounded | 32 |
| test07 | 10 | 8 | **8** | = | SR | bounded | 38 |
| test08 | 4 | 4 | **4** | = | PR | proved | 3 |
| test09 | 3 | 3 | **3** | = | SR | bounded | 37 |
| test10 | 4 | 4 | **4** | = | SR | bounded | 69 |
| test11 | 2 | 2 | **3** | +1 | PR | proved | 20 |
| test12 | 23 | 23 | **23** | = | LCF+sign | bounded | 68 |
| test13 | 17 | 17 | **29** | +12 | SR | proved | 79 |
| test14 | 2 | 2 | **2** | = | SR | proved | 1 |
| test15 | 9 | 9 | **11** | +2 | PR,SR | bounded | 104 |
| test16 | 5 | 5 | **6** | +1 | SR | proved | 10 |
| test17 | 9 | 7 | **7** | = | PR,SR+reuse | proved | 12 |
| test18 | 8 | 7 | **6** | **-1** | PR,SR | proved | 10 |
| test19 | 50 | 50 | **51** | +1 | PR | proved | 2 |
| test20 | 18 | 18 | **18** | = | LCF | bounded | 73 |
| test21 | 49 | 49 | **41** | **-8** | LCF | bounded | 115 |
| test22 | 25 | 25 | **25** | = | LCF+sign | bounded | 140 |
| test23 | 3 | 3 | **7** | +4 | PR,SR | proved | 10 |
| test24 | - | - | unsolved (-) | - | - | - | - |
| test25 | 20 | 20 | **19** | **-1** | PR,SR,SR+reuse | proved | 42 |
| test26 | - | - | unsolved (0/2 POs) | - | - | - | 412 |
| test27 | - | - | unsolved (0/2 POs) | - | - | - | 413 |
| test28 | - | - | unsolved (0/6 POs) | - | - | - | 18 |
| test29 | 115 | 69 | **43** | **-26** | SR | proved | 371 |
| test30 | 19 | 18 | **18** | = | LCF | bounded | 114 |

## Summary

- **solved: 26/30** vs paper W-d 26/30 — every case the paper solves, we solve
- unsolved by both: test24, test26, test27, test28
- on the 26 cases both solved: total cost **350** vs paper W-d **365**; geometric-mean cost ratio (W-d/ours) = **0.950** (>1 means we are cheaper)
  - cheaper than W-d (4): test18 (6 vs 7), test21 (41 vs 49), test25 (19 vs 20), test29 (43 vs 69)
  - equal to W-d (16): test01, test02, test03, test04, test05, test06, test07, test08, test09, test10, test12, test14, test17, test20, test22, test30
  - costlier than W-d (6): test11 (3 vs 2), test13 (29 vs 17), test15 (11 vs 9), test16 (6 vs 5), test19 (51 vs 50), test23 (7 vs 3)
- full-regression wall time: 38 min; every case the paper reports under 10 min is under 10 min here too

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
- seed sensitivity: SR expression *shape* (not solvability) varies with the
  per-PO restart seed; under other seeds test13 reached 17 (= W-d), test23
  reached 3 (= W-d) and test15 reached 9 (= W-d). Quality-driven multi-seed
  selection (keep the cheapest verified expression across restarts) is the
  obvious next step and would make those matches deterministic.
