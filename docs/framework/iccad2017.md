# ICCAD 2017 Problem A: resource-aware patch generation

Problem A of the 2017 contest is functional ECO with a resource cost. Given
an implementation `F.v` with undriven targets `t_*`, a golden `G.v` and
`weight.txt`, a patch must drive every target so that the patched F equals G.
The resource cost is the weight sum of the distinct F signals the patch reads.
Nets missing from `weight.txt` have infinite weight and cannot be read. Teams
are ranked per unit by cost, then patch gate count, then runtime, with 1,800
seconds per unit on one process. The organizer's slides publish the per-unit
cost, patch size and runtime of the top three teams on all 20 units
(including the six hidden ones).
[Transcribed table](literature/iccad2017-a-final.json)

| Place | Team | Members | Points (14 teams) |
|---|---|---|---:|
| 1 | cada020 | Ai-Quoc Dao; advisors Mark Po-Hung Lin, Alan Mishchenko | 123 |
| 2 | cada081 | He-Teng Zhang; advisor Jie-Hong Roland Jiang | 98 |
| 3 | cada047 | University of Tokyo (advisors Masahiro Fujita, Amir Masoud Gharehbaghi) | 94 |

## Running it

```sh
python -m benchmarks.iccad2017 run hdl-benchmarks/iccad-2017/unit2 --out runs/unit2
python -m benchmarks.iccad2017 compare runs --out compare.json
```

`run` opens the unit with the ordinary `eco-weighted` task and calls
`solve`, which performs a weight-minimal joint support search (greedy when
that fails) and then patch synthesis with CEC. It writes the contest `patch.v`
and `out.v`. It then minimizes the patch's gate count over the same support
(`netx.eco.patch_minimize`) and keeps the smaller patch only if the
independent grade still proves it. `grade` does not use the solver: Yosys
lowers `out.v`+`patch.v` and `G.v`, ABC `cec` matches outputs by name, and
cost and size are recomputed from the files. `compare` inserts NetX into the
published top-three rows and applies the contest ranking.

## Results at `0f6c9f5`

All 20 units ran on Linux, each on one pinned logical CPU under the
1,800-second limit. [Per-unit report](iccad2017-a-results-0f6c9f5.json)

| Unit | Targets | NetX cost | Best top-3 cost | NetX gates | Best top-3 gates at that cost | NetX s | Rank among NetX + top 3 |
|---|---:|---:|---:|---:|---:|---:|---:|
| unit1 | 1 | 4 | 4 | 1 | 1 | 23.0 | 4 |
| unit2 | 1 | 17 | 17 | **3** | 4 | 246.2 | **1** |
| unit3 | 1 | 80 | 80 | 3 | 3 | 211.7 | 4 |
| unit4 | 1 | 32 | 32 | 2 | 1 | 23.1 | 2 |
| unit5 | 2 | — | 47 | — | 30 | 1513.9 | — |
| unit6 | 2 | — | 118 | — | 5 | 1740.2 | — |
| unit7 | 1 | 348 | 284 | 4 | 2 | 610.7 | 4 |
| unit8 | 1 | 306 | 78 | 8883 | 4 | 884.8 | 4 |
| unit9 | 4 | — | 50 | — | 29 | 1350.8 | — |
| unit10 | 2 | — | 135 | — | 243 | 1553.5 | — |
| unit11 | 8 | — | 760 | — | 369 | 1218.5 | — |
| unit12 | 1 | 104 | 104 | 1 | 1 | 101.3 | 4 |
| unit13 | 1 | 2656 | 2656 | 18 | 16 | 83.8 | 2 |
| unit14 | 12 | — | 95 | — | 42 | 1731.9 | — |
| unit15 | 1 | 191 | 168 | 13 | 2 | 612.9 | 4 |
| unit16 | 2 | **236** | 260 | 25 | 13 | 674.4 | **1** |
| unit17 | 8 | — | 434 | — | 79 | 1740.2 | — |
| unit18 | 1 | 18 | 18 | 1 | 1 | 131.4 | 3 |
| unit19 | 4 | — | 501804 | — | 7686 | 1333.4 | — |
| unit20 | 4 | — | 120 | — | 6 | 1303.0 | — |

NetX produced 11 valid patches, each independently proved. It ranked first
on two units: unit2, at equal cost with a smaller patch, and unit16, at
lower cost than every top-three entry. It tied the best cost on seven units
and was more expensive on unit7, unit8 and unit15. It produced no valid patch
for nine of the ten multi-target units. Within NetX plus the published top
three, NetX scores 63 points against 159, 127 and 108. These points use the
contest's per-rank scale among four entries only; they are not the official
14-team scores.

So NetX is **not** state of the art on ICCAD 2017 today. Single-target ECO
is competitive on cost: it matches or beats the best cost on 8 of 11 units.
Patch size is often larger, and runtime, the final tie-break, is far longer
than the winners' sub-second times on easy units. The decisive gap is joint
multi-target rectification. There the weight-minimal support search, or
truth-table synthesis over the chosen support, does not finish within the
limit.

Two rule errors were found and fixed during this evaluation:
- The solver had treated nets missing from `weight.txt` as weight 1. Now
  only listed nets are candidates, and the grader rejects unlisted base
  nodes. An earlier unit2 patch that read seven unlisted nets is therefore
  invalid, not a cost-3 result.
- Patch minimization had silently failed on the Linux host. That Yosys build
  splits `-p` command text at commas, so the minimizer now writes Yosys
  script files.

## Next steps

- Multi-target rectification within the limit, for example interpolation- or
  SAT-based patch functions over a fixed support instead of reachable-pattern
  enumeration.
- Cheaper supports on unit7, unit8 and unit15.
- Faster single-target paths, since runtime breaks ties.
