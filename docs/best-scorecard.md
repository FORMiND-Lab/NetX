# NetX best results vs contest minimum (reproducible)

Recorded in `results/best/<case>.json`, re-verifiable by `python3 scripts/best.py verify`
(re-runs CEC from the stored expression + signed views). Targets = WolFEx Table II
(Orig = ground-truth original expression, Ct Best = contest teams' best, W-d = WolFEx default).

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
| test27 | 48 | — | — | **51** | 48 | +3 | agent: single shared in9-chain + c |
| test28 | 27 | — | — | **27** | 27 | **=min** | shared squared-norm triples (op-hi |
| test29 | 17 | 53 | 69 | **15** | 17 | **<min** | agent: opposite-sign shared select |
| test30 | 18 | 18 | 18 | **18** | 18 | **=min** | pipeline seeds=1 |

**30/30 recorded; 29/30 at-or-below the contest minimum; 4 beat the contest's
own original expression** (test13/21/24/25/29). Only test27 remains above (51 vs 48, from a
brute-force 560 — 11x, both POs fully CEC-verified, exact 25-conditional/5-negation budget;
the residual +3 is the shared carry-wrap M which the contest counts as a free bit-select).

Reproduce: `python3 scripts/best.py verify`.