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

`run` opens the unit with the ordinary `eco-weighted` task and calls `solve`
(strategy `sequential`, the default). It writes the contest `patch.v` and
`out.v`. It then minimizes the patch's gate count over the same support
(`netx.eco.patch_minimize`) and keeps the smaller patch only if a grade
still proves it. `grade` does not use the solver: Yosys lowers
`out.v`+`patch.v` and `G.v`, ABC `cec` matches outputs by name, and cost and
size are recomputed from the files. `compare` inserts NetX into the published
top-three rows and applies the contest ranking. The first, purely evaluative
grade is excluded from the reported runtime. The second grade decides which
patch is submitted, so it counts.

## Method

The solver is `netx.eco.sequential` with `netx.eco.transplant`. Nothing in
it is specific to this contest. Weights are a cost per candidate signal (1
when none are given), and every result is checked by whole-design CEC.

- **One target at a time.** Requiring one shared support that determines all
  targets at once, the previous approach, fails when targets need different
  signals. Targets are instead patched in order. While target t is patched,
  earlier targets already have their patches and later targets are free. An
  input requires t = 1 when no assignment of the later targets fixes it with
  t = 0, and requires t = 0 symmetrically. Any patch inside that interval
  keeps the remaining targets solvable.
- **Universal later targets by refinement.** "No assignment of the later
  targets" is a 2QBF condition. A growing set of later-target vectors
  under-approximates the fixes, so every UNSAT answer is sound. Each SAT
  answer is checked by a second solver that chooses the later targets
  freely, and a spurious answer adds the vector it found. Only the targets'
  fanout cone is copied per vector. On the multi-target units one to a few
  dozen vectors sufficed.
- **Golden-cone transplants.** A golden net (or its complement) inside the
  target's interval is a valid patch function. Candidates come from sampled
  care values and are then checked by SAT. The patch copies that net's
  golden cone down to leaves read from F. Any golden node proved equal or
  complementary to a weighted F signal can be a leaf, and the leaves are a
  minimum-weight vertex cut, found exactly by max-flow. A check that runs out
  of its conflict budget is kept provisionally; the final CEC decides.
- **Weighted SAT supports.** Support search is set cover over the signals
  separating conflicting input pairs. Each pair is first shrunk to one that
  differs on fewer signals. Given a transplant's cost as an upper bound, the
  search either finds a cheaper support or proves the transplant minimal for
  that target. When no transplant exists, an unsat core over the cheapest
  candidates gives the first support.
- **SAT cube enlargement** synthesizes a patch over a support: take an input
  that requires 1, keep only the support literals whose removal would reach
  an input that requires 0, block the cube and repeat. Its cost grows with
  the number of cubes, not with the number of reachable support patterns,
  which is what defeated the previous joint synthesis.
- **Lowering the shared cost.** Signals already read by another target cost
  almost nothing. After the first pass, improvement passes re-patch each
  target with the others fixed. Elimination moves ban one costly signal and
  re-patch every target that reads it. A joint stage picks one support by
  set cover over all targets' conflicts and re-patches the targets over it.
  A search over target orders (as given, reversed, then shuffles) keeps the
  cheapest result. It stops after four orders without improvement.
- **Loop-free fanout reads.** A patch may read signals in the fanout of an
  already patched target. Only the current and later targets' fanout in the
  patched netlist would close a combinational loop, and those are excluded.
  The weight files list such signals and the rules require only equivalence.
  Golden matches use signals outside every target's fanout, because they are
  proved on the unpatched implementation.

The same operations are on the agent surface. `solve` takes
`strategy: sequential | joint | best`, and `rectify_sequential` exposes one
ordered pass with its options.

## Results at `0ae28d8`

All 20 units ran on Linux, each on one pinned logical CPU under the 1,800 s
limit (outer timeout 1,900 s). Every patch is independently proved, reads
only weighted signals, and finished within the limit.
[Per-unit report](iccad2017-a-results-0ae28d8.json)

| Unit | Targets | NetX cost at `0f6c9f5` | NetX cost | Best top-3 cost | NetX gates | Gates of the best top-3 entry | NetX s | Rank among NetX + top 3 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| unit1 | 1 | 4 | 4 | 4 | 1 | 1 | 2.5 | 4 |
| unit2 | 1 | 17 | 17 | 17 | **3** | 4 | 10.9 | **1** |
| unit3 | 1 | 80 | 80 | 80 | 3 | 3 | 7.6 | 4 |
| unit4 | 1 | 32 | 32 | 32 | 2 | 1 | 10.8 | 2 |
| unit5 | 2 | — | 47 | 47 | **26** | 30 | 821.8 | **1** |
| unit6 | 2 | — | 142 | 118 | 5 | 5 | 830.3 | 3 |
| unit7 | 1 | 348 | 284 | 284 | 2 | 2 | 15.8 | 4 |
| unit8 | 1 | 306 | 78 | 78 | **3** | 4 | 23.0 | **1** |
| unit9 | 4 | — | 50 | 50 | 29 | 29 | 984.5 | 2 |
| unit10 | 2 | — | 135 | 135 | **238** | 243 | 814.6 | **1** |
| unit11 | 8 | — | 844 | 760 | 38 | 369 | 802.8 | 2 |
| unit12 | 1 | 104 | 104 | 104 | 1 | 1 | 16.1 | 4 |
| unit13 | 1 | 2656 | 2656 | 2656 | **13** | 16 | 27.9 | **1** |
| unit14 | 12 | — | **94** | 95 | 44 | 42 | 981.8 | **1** |
| unit15 | 1 | 191 | 168 | 168 | 3 | 2 | 25.3 | 2 |
| unit16 | 2 | 236 | **204** | 260 | 8 | 13 | 813.9 | **1** |
| unit17 | 8 | — | 434 | 434 | **63** | 79 | 961.2 | **1** |
| unit18 | 1 | 18 | 18 | 18 | 2 | 1 | 17.2 | 3 |
| unit19 | 4 | — | **18662** | 501804 | 10 | 7686 | 814.0 | **1** |
| unit20 | 4 | — | **96** | 120 | 6 | 6 | 1112.5 | **1** |

Bold marks a lower cost than every top-three entry, or a smaller patch at the
best cost.

- **Coverage:** all 20 units have valid patches, up from 11.
- **Cost:** NetX is below every top-three entry on 4 units (14, 16, 19 and
  20). It equals the best cost on 14 units and is more expensive on 2: unit6
  (142 vs 118) and unit11 (844 vs 760, though below cada020's 4142).
- **Rank:** NetX ranks first among NetX and the top three on 11 units.
- **Single-target units:** the new solver reaches the best cost on every one,
  and SAT set cover proves the support minimal. unit7, unit8 and unit15 were
  more expensive before.

| Entry | Points among NetX + published top three |
|---|---:|
| **NetX** | **154** |
| cada020 (1st place) | 137 |
| cada081 (2nd place) | 111 |
| cada047 (3rd place) | 97 |

Cost against each team alone, on the units that team solved:

| Team | Units solved | NetX lower | NetX higher |
|---|---:|---:|---|
| cada020 | 20 | 9 | none |
| cada081 | 19 | 8 | unit6, unit11 |
| cada047 | 16 | 4 | unit6 |

These points apply the contest's per-rank scale (10, 7, 5, 4, …) to these
four entries only. They are not the official 14-team scores, which need the
eleven unpublished teams. Within that scope, NetX scores more than each of
the 2017 winners.

### What this does not show

- **Runtime is measured on different hardware.** It only breaks ties, but it
  does so on unit1, unit3, unit7, unit12 and unit9, where the winners run in
  well under a second and NetX takes 2 to 16 s. It also costs a rank on
  unit4, unit15 and unit18, where another team has a smaller patch at the
  same cost. NetX spends its budget on the order search and SAT bound checks.
  Multi-target units therefore take 800 to 1,100 s even when the final cost
  is found early.
- **The winners' executables were not rerun.** The comparison uses their
  published numbers.
- **One run per unit.** Costs were stable on the units repeated across the
  three suite runs. unit6 stayed at 142 in all of them.
- **Remaining gaps:** cost on unit6 and unit11, and patch size on unit4,
  unit15 and unit18.

## History

At `0f6c9f5` the joint solver produced 11 valid patches and failed nine of
the ten multi-target units. Within the same four-entry comparison it scored
63 points against 159, 127 and 108.
[Report at `0f6c9f5`](iccad2017-a-results-0f6c9f5.json)

Two rule errors were found and fixed during that evaluation:
- The solver had treated nets missing from `weight.txt` as weight 1. Now
  only listed nets are candidates, and the grader rejects unlisted base
  nodes. An earlier unit2 patch that read seven unlisted nets is therefore
  invalid, not a cost-3 result.
- Patch minimization had silently failed on the Linux host. That Yosys build
  splits `-p` command text at commas, so the minimizer now writes Yosys
  script files.

Two more were fixed for `0ae28d8`. Constant and pass-through patch outputs
are buffers counted in patch size, not `assign` statements. Golden constants
copied by a transplant are kept when the patched netlist is exported.
