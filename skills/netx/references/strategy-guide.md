# NetX Declarative Proof Strategy Guide (`netx.proof_strategy.v1`)

You can supply an untrusted declarative `strategy` object on your **first** `check_rtl(session_id, verilog_path=..., strategy=...)` call whenever you already know your RTL has multi-stage arithmetic boundaries, narrow control dispatch, or large structural distance from the gate netlist—or after an `unknown` result by combining your semantic understanding with `timeout_telemetry`.

NetX independently certifies every proof obligation: an invalid, mismatched, or unproved hint can never produce a false `proved`.

## 0. Choosing a Proof Strategy From Your RTL Structure

| High-Level RTL Structure | Recommended First Route | Why |
| :--- | :--- | :--- |
| Single-stage polynomial/arithmetic, combinational control, `<= 32` total PI bits, small/medium, or structurally close | Direct `check_rtl` (no strategy) | Auto-SCA, partition-pruned multi-threaded exhaustive SIMD (`<= 32b`), `cec`/`dcec`, and auto-frontier close directly |
| Multi-stage nonlinear or deep arithmetic pipeline with clear intermediate words | `strategy.cuts` (with `spec` on polynomial stages + `invariant` if downstream depends on reachable bounds) | Breaks monolithic blowup into independent tractable sub-proofs |
| Narrow control/opcode/mode field (`<= 8..10` bits) gating heavy or heterogeneous datapaths | `strategy.split` | Each fixed-control cofactor collapses to a much simpler circuit |
| Compact refactored RTL that is structurally/algorithmically far from the gate netlist | Prove structurally aligned baseline via `check_rtl`, then compact RTL via `check_rtl_rewrite` (or `strategy.bridge`) | Transitive `Original ≡ Aligned ≡ Compact` avoids hard cross-architecture CEC |

## 1. Compositional Internal Wire Cuts (`cuts`)

Best for multi-stage datapaths where intermediate word signals separate distinct computational stages (for example, polynomial/multiply stages feeding downstream reduction or iterative logic).

```json
{
  "schema": "netx.proof_strategy.v1",
  "cuts": [
    {
      "name": "stage_a",
      "candidate_signal": "stage_a",
      "spec": "x * x"
    },
    {
      "name": "stage_b",
      "candidate_signal": "stage_b",
      "spec": "y * y"
    },
    {
      "name": "stage_mid",
      "candidate_signal": "stage_mid",
      "inputs": ["stage_a", "stage_b"]
    }
  ]
}
```

Key fields per cut:
- `candidate_signal` *(required)*: internal wire name declared in your candidate Verilog.
- `original_nets` *(optional)*: explicit LSB-first list of original net names (supports `~net` polarity). **Omit `original_nets` first** to let NetX auto-locate matching original nets by multi-density simulation + CEGAR.
- `spec` *(optional)*: algebraic PI/upstream-cut polynomial expression (e.g. `"x * x"`, `"a * b + c"`, or `"popcount(word)"`) proved via `&dc2`-normalized SCA + `PolynomialRTL`. Wide `>=64-bit` `spec` cuts automatically receive 3× budget weight; still give sufficient `abc_timeout` (e.g. `180..300`) for very wide multipliers/squarers.
- `inputs` *(optional)*: subset of earlier cut names to abstract as free cuts for this stage. Declaring explicit `inputs` enables parallel topological wave execution and automatic isomorphic-cut symmetry reuse across repeated lanes.
- `linear_inputs` *(optional)*: input/upstream-cut word names that enter the cut output modularly additively (`f(x, b) ≡ f(x, 0) ± b mod 2^W`). NetX also detects additive bias words automatically on wide (>24-bit) single-output cuts, formally proves linearity via progressive frontier abstraction, and reduces the nonlinear core to lower dimensionality.
- `split` *(optional)*: cut-local exhaustive control split (`{"controls": [...], "max_cases": ...}`) applied only to that cut's local obligation.
- `invariant` *(optional)*: Boolean Verilog Assume-Guarantee predicate over the cut (e.g. `"(stage_mid >= 16'h0001) && (stage_mid <= 16'h7fff)"`). NetX formally proves the invariant on the cut, then uses it to guard downstream stages and the residual against unreachable free-cut counterexamples.
- **Reading Assume-and-Continue results**: if one cut times out, NetX continues proving downstream stages and reports `dependency_graph.priority_queue` (counterfactual `Q_P` gain) so you know which single cut to refine or budget higher.

## 2. Exhaustive Control Cofactor Partition (`split`)

Best when your RTL (or `timeout_telemetry`) identifies a narrow control/mode/opcode/index field (`<= 8..10` bits) such that fixing it makes each cofactor simple.

```json
{
  "schema": "netx.proof_strategy.v1",
  "split": {
    "controls": ["op_mode[2:0]"],
    "max_cases": 256
  }
}
```

- `controls`: list of original PI word names or bit-slices (e.g. `["op", "mode[1:0]"]`).
- `max_cases` *(optional, default 64, max 1024)*: exhaustive case cap. NetX batches cofactors into a single ABC process and lifts any leaf counterexample back to full PI coordinates.
- Can be combined with `cuts` in the same strategy object (`{"cuts": [...], "split": {...}}`) to partition the final residual check.

## 3. Transitive Intermediate RTL Bridge (`bridge`)

Best when your final compact RTL differs substantially in structure from the original gate netlist, while a structurally aligned intermediate RTL (`bridge.verilog`) bridges the gap (`Original ≡ Bridge ≡ Candidate`).

```json
{
  "schema": "netx.proof_strategy.v1",
  "bridge": {
    "verilog": "module top(...); ... endmodule",
    "strategy": {
      "cuts": [
        {"name": "stage_a", "candidate_signal": "stage_a", "spec": "x * x"},
        {"name": "stage_b", "candidate_signal": "stage_b", "spec": "y * y"}
      ]
    }
  }
}
```

- Leg 1 (`Original ≡ Bridge`) uses `bridge.strategy` (if provided) or the unified kernel.
- Leg 2 (`Bridge ≡ Candidate`) runs fast EPS + polynomial-pair + word-level Bitwuzla SMT + adaptive CEC.
- Alternatively, first prove the structurally aligned RTL with `check_rtl` and save it, then prove your compact refactored RTL against it via `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, verilog_path=...)`—this reuses Leg 1 without re-proving it on each refinement step.

## 4. Troubleshooting Cheat Sheet

| Symptom | Meaning | Next Action |
| :--- | :--- | :--- |
| `quality_warning` | Candidate cost > 30% of original gates | Check `top_cost_lines`; replace wide bitwise ops (`&`/`\|`/`^`/`~`) with word ops (`+`/`-`/`*`/`<<`/`>>`/`?:`) |
| `budget_warning` | `abc_timeout` or `arithmetic_timeout` too small for circuit size | Retry with `overview.recommended_timeouts` (or omit timeout args in `check_rtl`) |
| `status="refuted"` | Functional bug found | Inspect `fault_localization` (care-bit CEX + suspect RTL lines) and patch locally |
| `mismatch_under_free_cut` | Free cut allowed unreachable value | Add an Assume-Guarantee `invariant` on the upstream cut, or move the cut boundary |
| Explicit `original_nets` refuted | Bit order or polarity mismatch | Omit `original_nets` to let `auto-locate` find exact polarity & bit order automatically |
| `sim_only=True` returned `candidate` | 0 CEX in simulation only — **NOT a proof** | Run `check_rtl(..., sim_only=False)` to obtain `status="proved"` |
