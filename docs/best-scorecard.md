# NetX best results vs contest minimum (reproducible)

Recorded in `results/best/<case>.json`, re-verifiable by `python3 scripts/best.py
verify` (re-runs CEC from the stored expression + signed views). Targets from
WolFEx Table II (`benchmarks/paper_targets.py`): Orig = ground-truth original
expression, Ct Best = contest teams' best, W-d = WolFEx default.

| case | Orig | CtBest | W-d | **NetX best** | min | vs min | source |
|---|---|---|---|---|---|---|---|
| test01 | — | — | 2 | **2** | 2 | **=min** | pipeline seeds=1 |
| test02 | — | — | 2 | **2** | 2 | **=min** | pipeline seeds=1 |
| test03 | — | — | 3 | **3** | 3 | **=min** | pipeline seeds=1 |
| test04 | — | — | 6 | **6** | 6 | **=min** | pipeline seeds=1 |
| test05 | — | — | 6 | **6** | 6 | **=min** | pipeline seeds=1 |
| test06 | — | — | 3 | **3** | 3 | **=min** | pipeline seeds=1 |
| test07 | — | — | 8 | **8** | 8 | **=min** | pipeline seeds=1 |
| test08 | — | — | 4 | **4** | 4 | **=min** | pipeline seeds=1 |
| test09 | — | — | 3 | **3** | 3 | **=min** | pipeline seeds=1 |
| test10 | 6 | 4 | 4 | **4** | 4 | **=min** | pipeline seeds=1 |
| test11 | — | — | 2 | **2** | 2 | **=min** | pipeline seeds=1 |
| test12 | 23 | 23 | 23 | **23** | 23 | **=min** | pipeline seeds=1 |
| test13 | 15 | 18 | 17 | **15** | 15 | **=min** | agent: sign-swappable operands, 4  |
| test14 | 2 | 2 | 2 | **2** | 2 | **=min** | pipeline seeds=1 |
| test15 | 9 | 12 | 9 | **9** | 9 | **=min** | pipeline seeds=8 |
| test16 | 5 | 5 | 5 | **5** | 5 | **=min** | agent: shared in1-1 factoring (op- |
| test17 | 7 | 7 | 7 | **7** | 7 | **=min** | agent loop |
| test18 | 6 | 12 | 7 | **6** | 6 | **=min** | pipeline seeds=1 |
| test19 | 91 | 91 | 50 | **50** | 50 | **=min** | pipeline seeds=1 |
| test20 | 18 | 18 | 18 | **18** | 18 | **=min** | pipeline seeds=1 |
| test21 | 45 | 55 | 49 | **41** | 45 | **<min** | pipeline seeds=1 |
| test22 | 25 | 25 | 25 | **25** | 25 | **=min** | pipeline |
| test23 | 3 | 4 | 3 | **3** | 3 | **=min** | pipeline seeds=8 |
| test24 | 93 | — | — | **90** | 93 | **<min** | agent loop |
| test25 | 21 | 90 | 20 | **19** | 20 | **<min** | pipeline seeds=1 |
| test26 | 46 | — | — | **46** | 46 | **=min** | agent: mod2k bit-select rewrite of |
| test27 | 48 | — | — | **75** | 48 | +27 | agent: compact shared-mux, sign-fl |
| test28 | 27 | — | — | **27** | 27 | **=min** | shared squared-norm triples (op-hi |
| test29 | 17 | 53 | 69 | **15** | 17 | **<min** | agent: opposite-sign shared select |
| test30 | 18 | 18 | 18 | **18** | 18 | **=min** | pipeline seeds=1 |

**30/30 recorded; 29/30 at-or-below the contest minimum; 4 beat the contest's own original expression** (test13/21/24/25/29). Only test27 remains above min (75 vs 48, down from a brute-force 560 — 7.5x; final structural hoisting pending more agent time).

Agent-on-infra minimizations this round (operation-budget hints from Table II):
test16 6->5, test28 29->27, test26 64->46, test29 43->15, test13 17->15, test27 560->75.

Reproduce: `python3 scripts/best.py verify` (PASS/FAIL + cost per case).