# Phase 1 results: WolFEx reproduction vs NetX PoC

Both flows run from the `poc` branch (shared extraction/simplification
rules), on the 14 generated benchmarks + 2 real ICCAD22 Problem-A circuits.
Machine: yosys 0.54 / yosys-abc, single-threaded Python. `true` is the cost
of the RTL the benchmark was synthesized from.

| case | true | wolfex cost | netx cost | wolfex s | netx s | winner |
|---|---|---|---|---|---|---|
| g01_add3 | 2 | 2 | 2 | 0.0 | 0.2 | wolfex |
| g02_mac | 2 | 2 | 2 | 16.9 | 1.5 | netx |
| g03_subcmp | 8 | 7 | 4 | 0.9 | 1.4 | netx |
| g04_sumdiff | 3 | 3 | 3 | 54.3 | 50.0 | tie |
| g05_square | 2 | 2 | 2 | 1.4 | 1.4 | tie |
| g06_shift | 1 | 1 | 1 | 0.1 | 0.1 | tie |
| g07_cmps | 3 | 5 | 4 | 0.6 | 0.5 | netx |
| g08_eqmux | 4 | 4 | 4 | 0.1 | 0.2 | wolfex |
| g09_linear | 7 | 7 | 7 | 5.3 | 2.6 | netx |
| g10_prod3 | 2 | 2 | 2 | 62.6 | 3.1 | netx |
| g11_muxes | 4 | 4 | 4 | 29.7 | 14.3 | netx |
| g12_dot2 | 3 | 3 | 3 | 65.6 | 3.2 | netx |
| g13_multrunc | 1 | 1 | 1 | 61.4 | 1.5 | netx |
| g14_mixed | 4 | 4 | 4 | 2.3 | 2.8 | tie |
| iccad22_test01 | 2 | 2 | 2 | 0.0 | 0.1 | wolfex |
| iccad22a_test17 | 10 | 14 | 8 | 2.9 | 4.3 | netx |

solved: wolfex 16/16, netx 16/16
on the 16 cases both solved: total cost wolfex=63 vs netx=53; total time wolfex=304s vs netx=87s
CEC (abc) invocations: wolfex=30, netx=47


## Reading

- **Both flows solve 16/16**; the reproduction matches the paper's
  qualitative behavior (PR solves arithmetic, SR mux-splits, comparators via
  predicate search; truncation ladder essential).
- **NetX total cost 53 beats WolFEx-repro 63 and the ground-truth RTL 60**:
  the second pass re-expresses 1-bit POs over already-solved PO words
  (test17: `out2 = out1 > 7` for cost 1; total 8 vs contest original 10 and
  our repro 14; the paper's W-d reaches 7 with full e-graph sharing).
- **3.5x faster end-to-end** (87s vs 304s). The reproduction pays for failed
  truncation-ladder attempts with expensive multiplier CEC miters (g10, g12,
  g13: 60s+ each); interpolation proposes the right candidate immediately, so
  the only abc call that matters is the final equivalence proof.
- NetX makes *more* abc calls in total (47 vs 30) because the second pass
  spends cheap 1-bit-miter checks to buy cost reductions - the expensive
  miters are what dominate wall time, not the call count.

## Known gaps / next

- No e-graph + ILP stage: W-d-style sharing (test17 -> 7) still unreached.
- dotproduct.aig (packed 128-bit vectors) needs word *splitting* (bit-select
  discovery) - neither flow handles it; planned as a NetX `locate` op.
- divider.aig needs the input-output equation form (arisca `--spec o[5]*[5]+o[5]`);
  extraction of implicit relations is future work.
- Signed-input cases are handled by view retry + CEC; a principled sign
  inference (paper Sec. V-C full procedure) is only partially implemented.
