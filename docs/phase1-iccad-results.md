# ICCAD'22 Problem A: full-benchmark results (WolFEx reproduction flow)

All 30 real contest netlists (20 public + 10 hidden), final code, one clean batch,
20-min per-case cap, single-threaded Python + yosys/abc + egglog/HiGHS.

| case | paper W-f | paper W-d | ours | methods | CEC | time (s) |
|---|---|---|---|---|---|---|
| test01 | 2 | 2 | 2 | PR | proved | 0 |
| test02 | 2 | 2 | 2 | PR | proved | 0 |
| test03 | 3 | 3 | 3 | PR | proved | 1 |
| test04 | 6 | 6 | 6 | LCF,PR | bounded | 38 |
| test05 | 6 | 6 | 6 | PR | bounded | 33 |
| test06 | 3 | 3 | 3 | PR | bounded | 35 |
| test07 | 10 | 8 | 8 | SR | bounded | 40 |
| test08 | 4 | 4 | 4 | PR | proved | 2 |
| test09 | 3 | 3 | 3 | SR | bounded | 36 |
| test10 | 4 | 4 | 4 | SR | bounded | 68 |
| test11 | 2 | 2 | 3 | PR | proved | 20 |
| test12 | 23 | 23 | 23 | LCF+sign | bounded | 64 |
| test13 | 17 | 17 | 17 | SR | proved | 18 |
| test14 | 2 | 2 | 2 | SR | proved | 1 |
| test15 | 9 | 9 | 9 | PR,SR | bounded | 103 |
| test16 | 5 | 5 | 7 | SR | proved | 7 |
| test17 | 9 | 7 | 11 | PR,SR | proved | 8 |
| test18 | 8 | 7 | 6 | PR,SR | proved | 10 |
| test19 | 50 | 50 | 51 | PR | proved | 1 |
| test20 | 18 | 18 | 29 | LCF | bounded | 64 |
| test21 | 49 | 49 | 42 | LCF | bounded | 106 |
| test22 | 25 | 25 | 25 | LCF+sign | bounded | 153 |
| test23 | 3 | 3 | 3 | PR,SR | proved | 4 |
| test24 | - | - | unsolved (-) | - | - | - |
| test25 | 20 | 20 | 29 | PR,SR | proved | 24 |
| test26 | - | - | unsolved (0/2) | - | - | 339 |
| test27 | - | - | unsolved (0/2) | - | - | 594 |
| test28 | - | - | unsolved (0/6) | - | - | 11 |
| test29 | 115 | 69 | unsolved (0/1) | - | - | 370 |
| test30 | 19 | 18 | 29 | LCF | bounded | 127 |

## Summary

- solved: **25/30** (paper W-d: 26/30; the only paper-solved case we miss is test29)
- unsolved by both: test24, test26, test27, test28 (paper: also test24/26/27/28 unsolved; we additionally solved none they missed)
- on the 25 cases both solved: total cost ours **327** vs paper W-d **296**
  - better than W-d: test18 (6<7), test21 (42<49)
  - equal to W-d: 16 cases
  - worse than W-d: test11 (3>2), test16 (7>5), test17 (11>7), test19 (51>50), test20 (29>18), test25 (29>20), test30 (29>18)
- wall time for the full 30-case regression: 38 min (2278s)

## Notes

- CEC column: "proved" = abc proved every PO equivalence; "bounded" = at least one
  PO passed ~20k-pattern simulation (incl. corner cartesian) + 30s abc without a
  counterexample (the paper uses the same bounded-CEC policy).
- test29 (deep symmetric mux nest over 8 controls) is the known gap; the paper
  W-f spent 1005s there and reported its own worst quality (115 vs W-d 69).
- Remaining quality gaps vs W-d concentrate in mux-heavy cases (test17/20/25/30):
  their egg rule set exposes more sharing than ours (e.g. complement-lane merges).
