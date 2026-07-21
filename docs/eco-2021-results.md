# NetX on ICCAD-2021 CAD Contest Problem A (Functional ECO)

Problem A ("Functional ECO with Behavioral Change Guidance", Cadence): given the
old spec `R1.v`, the new spec `R2.v`, and an implementation `G1.v` (synthesized
+optimized from R1, so G1 ≡ R1), emit a `top_eco` patch rectifying wires of G1
so patched-G1 ≡ R2, minimising **patch size** (the 2021 cost axis).

## NetX approach (reuses the ECO kernel)

`netx/eco/iccad21.py`. A rectification target is an existing G1 wire whose
driver is removed (`emit_full` / `emit_single_output` leave it undriven), so the
whole undriven-target pipeline applies. For a case where no single wire fixes
every differing output, **multi-output rectification** (`multi_solve_case`):

1. **exact differing bits** — a per-PO-bit SAT miter of G1 vs R2 (simulation
   misses rare-input diffs).
2. **per-bit rectification** — each differing PO bit is rebuilt as a clean
   single-output problem (`emit_single_output` restricts the module to that
   bit). Support is a SAT-validated set of existing G1 signals — min-cardinality
   via the MILP when it proves quickly, else a fast greedy valid one.
   **Forbid**: every rectified net (and its fanout) is excluded from all support
   pools — a bit must not reuse a signal that itself changes once patched.
3. **exact function** — each bit's function is built by a **truth-table SAT
   enumeration** over its validated support (`_exact_patch`), not by sampling —
   a rare onset (test08 `state2[2]` was 1 on ≈0 of 4096 samples) otherwise makes
   the SOP a wrong constant.
4. **splice + joint CEC** — all bit patches are spliced into G1 and abc-CEC'd
   against R2; patch size = optimized AIG nodes.

## Results (patch size = the whole top_eco optimized jointly; all abc-CEC `equiv`)

Patch size is the AIG-node count of the **entire** `top_eco` patch optimized
together (ABC), which shares logic across output bits — smaller than summing
per-bit patches (e.g. test02 33→23, test06 56→44, test07 62→44). The emitted
`patch.v` is valid Verilog (G1 bit-select wires as escaped identifiers).

| case | strategy | patch AIG | CEC |
|------|----------|----------:|-----|
| test01 | per-bit | 2 | equiv |
| test02 | per-bit | 23 | equiv |
| test03 | **frontier-copy** | 185 | equiv |
| test04 | per-bit | 0 | equiv |
| test05 | per-bit | 0 | equiv |
| test06 | per-bit | 44 | equiv |
| test07 | per-bit | 44 | equiv |
| test08 | per-bit | 1 | equiv |
| test09 | per-bit | 11 | equiv |
| test10 | per-bit | 26 | equiv |
| test11 | per-bit | 7 | equiv |
| test12 | per-bit | 30 | equiv |
| test13 | **frontier-copy** | 75 | equiv |
| test14 | per-bit | 246 | equiv |

**All 14 / 14 cases (released + hidden) produce an abc-CEC-equivalent patch.**

## Agent-drivable flow

The orchestration is exposed as atomic ops (`netx.eco.cli21`, mirroring the 2017
`netx.eco.cli`) so the target-selection strategy is agent-composable:
`load → overview` (differing bits + candidate internal targets) `→ rectify` (one
bit/wire, reports support + optimality) `→ combine` (splice, joint-CEC, joint
size, write patch.v) `→ solve` (the default per-bit strategy end to end).

## Frontier-copy (structural rectification for wide/arithmetic changes)

A differing PO bit of a changed ALU (test03/13/14) depends on many inputs, so
rebuilding it *at the PO* needs a large support and a large patch. Instead,
`frontier_copy_solve` exploits that **G1 ≡ R1 and R2 = R1 + a local change**:

1. **verified matching** — simulate G1 and R2, propose G1↔R2 wire matches by
   signature, then **SAT-verify** each on a shared-input miter. Only provably
   equal (or complementary) wires survive — no false simulation match.
2. **frontier copy** — for each differing output, traverse R2's fanin and stop
   at wires matched to a G1 wire (or a PI/const); copy the R2 sub-circuit above
   that frontier, wiring the matched leaves to their G1 equivalents. Another
   rectified output read inside a cone resolves to its *patched* wire.
3. **joint CEC** — abc-CEC the whole patched G1 against R2 (correct by
   construction, but confirmed).

`multi_solve_case` runs per-bit resynthesis first (smaller patches on shallow
changes) and falls back to frontier-copy when a bit's support is too wide to
rebuild at the PO.

Reproduce: `python -m scripts.eco21_run`.
