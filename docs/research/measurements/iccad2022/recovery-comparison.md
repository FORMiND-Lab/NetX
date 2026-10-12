# ICCAD 2022 — frozen run comparison

Candidate time includes LLM latency and recovery tool calls. Only equivalent rows have a proof; unproved rows have sample agreement only. Final proof time is separate. WolFEx times are the published fast setting, with an 8-hour timeout; this is not a hardware-normalized speedup measurement.

| Run | Equivalent | Unproved | Refuted | No candidate | Invalid | Pending |
|---|---:|---:|---:|---:|---:|---:|
| recovery-v4-baseline | 24 | 5 | 0 | 0 | 1 | 0 |
| recovery-v4-llm | 24 | 6 | 0 | 0 | 0 | 0 |
| recovery-v5-llm | 24 | 6 | 0 | 0 | 0 | 0 |

Cells show candidate submission seconds / confirmed total seconds / status. Confirmed total includes the entire online episode and independent final verification; only proved cases receive a value. Online and final-proof costs are also separate columns in the CSV. The exported candidate is the proved hypothesis, or the first sample-passing hypothesis without a recorded counterexample.

| Case | WolFEx (s) | recovery-v4-baseline | recovery-v4-llm | recovery-v5-llm |
|---|---:|---|---|---|
| test01 | 1.52 | 11.53 / 14.54 / equivalent | 11.41 / 20.09 / equivalent | 12.78 / 16.84 / equivalent |
| test02 | 1.85 | 13.41 / 23.63 / equivalent | 8.33 / 22.41 / equivalent | 33.14 / 37.10 / equivalent |
| test03 | 3.28 | 13.12 / 18.81 / equivalent | 12.36 / 21.59 / equivalent | 14.97 / 23.15 / equivalent |
| test04 | 48.28 | 34.75 / — / unproved | 20.28 / — / unproved | 18.89 / — / unproved |
| test05 | 45.47 | 9.79 / 19.85 / equivalent | 13.09 / 23.35 / equivalent | 16.64 / 27.83 / equivalent |
| test06 | 46.78 | 15.84 / 38.70 / equivalent | 16.30 / 31.45 / equivalent | 11.49 / 22.02 / equivalent |
| test07 | 47.20 | 46.86 / 313.20 / equivalent | 189.19 / 465.06 / equivalent | 207.67 / 492.78 / equivalent |
| test08 | 68.77 | 11.84 / 30.35 / equivalent | 11.86 / 48.37 / equivalent | 16.59 / 28.89 / equivalent |
| test09 | 152.95 | 44.44 / — / unproved | 33.12 / — / unproved | 16.80 / — / unproved |
| test10 | 39.89 | 35.39 / — / unproved | 34.10 / — / unproved | 15.15 / — / unproved |
| test11 | 22.07 | 24.05 / 91.88 / equivalent | 11.43 / 77.03 / equivalent | 31.25 / 95.60 / equivalent |
| test12 | 385.16 | 12.86 / 30.10 / equivalent | 11.55 / 28.78 / equivalent | 49.09 / 65.83 / equivalent |
| test13 | 423.41 | 80.60 / 93.09 / equivalent | 133.61 / 142.68 / equivalent | 78.85 / 133.10 / equivalent |
| test14 | 27.83 | 34.44 / 40.96 / equivalent | 66.63 / 71.42 / equivalent | 54.81 / 60.94 / equivalent |
| test15 | 471.63 | 75.79 / 363.95 / equivalent | 18.12 / 349.12 / equivalent | 48.53 / 325.66 / equivalent |
| test16 | 62.36 | 43.00 / 50.48 / equivalent | 46.99 / 58.15 / equivalent | 44.71 / 53.73 / equivalent |
| test17 | 62.60 | 59.85 / 67.58 / equivalent | 40.12 / 51.38 / equivalent | 38.85 / 46.99 / equivalent |
| test18 | 4.66 | 26.26 / 31.32 / equivalent | 23.32 / 31.00 / equivalent | 23.28 / 29.36 / equivalent |
| test19 | 8.18 | 146.91 / 159.80 / equivalent | 50.21 / 63.34 / equivalent | 42.22 / 81.81 / equivalent |
| test20 | 162.80 | 13.47 / 30.56 / equivalent | 26.76 / 45.60 / equivalent | 15.32 / 34.46 / equivalent |
| test21 | 42.97 | 13.02 / 25.98 / equivalent | 10.68 / 23.29 / equivalent | 9.20 / 22.31 / equivalent |
| test22 | 2442.03 | 60.10 / — / unproved | 12.36 / — / unproved | 13.59 / — / unproved |
| test23 | 22.73 | 17.14 / 22.70 / equivalent | 13.46 / 20.80 / equivalent | 11.54 / 22.91 / equivalent |
| test24 | TO ≥28800 | 58.60 / 328.10 / equivalent | 41.48 / 274.70 / equivalent | 44.46 / 275.77 / equivalent |
| test25 | 15.81 | 73.74 / 78.50 / equivalent | 66.15 / 72.18 / equivalent | 47.58 / 53.11 / equivalent |
| test26 | TO ≥28800 | 180.39 / — / unproved | 139.90 / — / unproved | 112.42 / — / unproved |
| test27 | TO ≥28800 | — / — / invalid | 20.27 / — / unproved | 15.94 / — / unproved |
| test28 | TO ≥28800 | 113.20 / 130.19 / equivalent | 93.98 / 110.55 / equivalent | 133.82 / 149.48 / equivalent |
| test29 | 1004.93 | 75.06 / 80.55 / equivalent | 13.02 / 26.21 / equivalent | 15.11 / 23.50 / equivalent |
| test30 | 445.20 | 15.47 / 48.27 / equivalent | 16.82 / 37.23 / equivalent | 19.58 / 39.67 / equivalent |

Candidate RTL exports and their hypothesis hashes/statuses are indexed in comparison.json. Invalid and pending episodes remain in the denominator.
