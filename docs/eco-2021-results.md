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

Released cases:

| case | #targets | patch AIG | CEC |
|------|---------:|----------:|-----|
| test01 | 1 | 2 | equiv |
| test02 | 10 | 23 | equiv |
| test03 | — | — | ✗ (wide arithmetic PO) |
| test04 | 1 | 0 | equiv |
| test05 | 3 | 0 | equiv |
| test06 | 19 | 44 | equiv |
| test07 | 24 | 44 | equiv |
| test08 | 7 | 1 | equiv |

Hidden cases:

| case | #targets | patch AIG | CEC |
|------|---------:|----------:|-----|
| test09 | 2 | 11 | equiv |
| test10 | 4 | 26 | equiv |
| test11 | 5 | 7 | equiv |
| test12 | 14 | 30 | equiv |
| test13 | — | — | ✗ (wide arithmetic PO) |
| test14 | — | — | ✗ (wide arithmetic PO) |

**11 / 14 cases produce an abc-CEC-equivalent patch** (released 7/8, hidden 4/6).

## Agent-drivable flow

The orchestration is exposed as atomic ops (`netx.eco.cli21`, mirroring the 2017
`netx.eco.cli`) so the target-selection strategy is agent-composable:
`load → overview` (differing bits + candidate internal targets) `→ rectify` (one
bit/wire, reports support + optimality) `→ combine` (splice, joint-CEC, joint
size, write patch.v) `→ solve` (the default per-bit strategy end to end).

## Honest limitation

The 3 unsolved cases (test03/13/14) share one cause: a **wide arithmetic output
bit** whose value at the PO depends on many inputs, so rebuilding it *at the PO*
needs a large support (beyond exact enumeration) and yields a large patch. The
correct fix is **rectification at an internal wire** near the localized change
(the paper's approach — G1 ≡ R1 and R1→R2 differ by a few lines, so the change
is local), giving a small patch that reuses G1's shared arithmetic logic. NetX
already rectifies single internal wires (`solve_case`); the open piece is
searching a small *set* of internal wires (guided by the R1→R2 diff), which is
the paper's rectification-signal-selection contribution.

Reproduce: `python -m scripts.eco21_run`.
