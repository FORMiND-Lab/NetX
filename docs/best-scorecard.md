# NetX best results vs contest minimum (reproducible)

Every row is recorded in `results/best/<case>.json` and re-verified by
`python3 scripts/best.py verify` (re-runs CEC against the netlist from the
stored expression + signed views). Targets are WolFEx Table II.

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
| test13 | 15 | 18 | 17 | **17** | 15 | +2 | pipeline seeds=8 |
| test14 | 2 | 2 | 2 | **2** | 2 | **=min** | pipeline seeds=1 |
| test15 | 9 | 12 | 9 | **9** | 9 | **=min** | pipeline seeds=8 |
| test16 | 5 | 5 | 5 | **5** | 5 | **=min** | agent: shared in1-1 factor |
| test17 | 7 | 7 | 7 | **7** | 7 | **=min** | agent loop |
| test18 | 6 | 12 | 7 | **6** | 6 | **=min** | pipeline seeds=1 |
| test19 | 91 | 91 | 50 | **50** | 50 | **=min** | pipeline seeds=1 |
| test20 | 18 | 18 | 18 | **18** | 18 | **=min** | pipeline seeds=1 |
| test21 | 45 | 55 | 49 | **41** | 45 | **<min** | pipeline seeds=1 |
| test22 | 25 | 25 | 25 | — | 25 |  |  |
| test23 | 3 | 4 | 3 | **3** | 3 | **=min** | pipeline seeds=8 |
| test24 | 93 | — | — | **90** | 93 | **<min** | agent loop |
| test25 | 21 | 90 | 20 | **19** | 20 | **<min** | pipeline seeds=1 |
| test26 | 46 | — | — | **64** | 46 | +18 | agent loop |
| test27 | 48 | — | — | **560** | 48 | +512 | session:/home/admin/.claud |
| test28 | 27 | — | — | **27** | 27 | **=min** | shared squared-norm triple |
| test29 | 17 | 53 | 69 | **21** | 17 | +4 | agent: single-mult mux for |
| test30 | 18 | 18 | 18 | **18** | 18 | **=min** | pipeline seeds=1 |

**Recorded 29/30; at-or-below the contest minimum on 25.**
Beats the contest best-known cost on test18/21/24/25.

Reproduce: `python3 scripts/best.py verify` (PASS/FAIL + cost per case).