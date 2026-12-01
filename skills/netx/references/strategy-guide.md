# NetX Declarative Proof Strategy Guide (`netx.proof_strategy.v1`)

When monolithic `check_rtl` returns `status="unknown"`, inspect `timeout_telemetry` and supply an untrusted `strategy` object to `check_rtl(session_id, verilog_path=..., strategy=...)`. NetX independently certifies every obligation — an invalid or unproved hint can never produce a false `proved`.

## 1. Compositional Internal Wire Cuts (`cuts`)

Best for multi-stage arithmetic datapaths (e.g., `sqrt`, `hyp = floor(sqrt(a^2 + b^2))`, Horner polynomials, staged multiply-add pipelines).

```json
{
  "schema": "netx.proof_strategy.v1",
  "cuts": [
    {
      "name": "square_a",
      "candidate_signal": "square_a",
      "spec": "a * a"
    },
    {
      "name": "square_b",
      "candidate_signal": "square_b",
      "spec": "b * b"
    },
    {
      "name": "stage_mid",
      "candidate_signal": "stage_mid",
      "inputs": ["square_a", "square_b"]
    }
  ]
}
```

Key fields per cut:
- `candidate_signal` *(required)*: internal wire name declared in your candidate Verilog.
- `original_nets` *(optional)*: explicit LSB-first list of original net names (supports `~net` polarity). **Omit `original_nets` first** to let NetX auto-locate matching original nets by multi-density simulation + CEGAR.
- `spec` *(optional)*: algebraic PI/upstream-cut polynomial expression (e.g. `"a * a"`, `"a * b + c"`, or `"popcount(word)"`) proved via `&dc2`-normalized Arisca SCA + `PolynomialRTL`. Wide `>=64-bit` `spec` cuts automatically receive 3× budget weight; still give `abc_timeout >= 180..300` for 128-bit multipliers/squarers.
- `inputs` *(optional)*: subset of earlier cut names to abstract as free cuts for this stage.
- `invariant` *(optional)*: Boolean Verilog Assume-Guarantee predicate (e.g. `"(r2 <= {q2, 1'b0})"` or `"(second >= 40'h8000000000) && (second <= 40'hffffffffff)"`). NetX formally proves the invariant on the cut, then uses it to guard downstream stages/residual against unreachable free-cut counterexamples.
- **Reading Assume-and-Continue results**: if one cut times out, NetX continues proving downstream stages and reports `dependency_graph.priority_queue` (counterfactual `Q_P` gain) so you know which single cut to refine or budget higher.

## 2. Exhaustive Control Cofactor Partition (`split`)

Best when `timeout_telemetry` reports high-impact control/opcode/LUT-address inputs (`<= 8..10` control bits, up to 256 cases) where each cofactor simplifies into easy arithmetic or combinational logic.

```json
{
  "schema": "netx.proof_strategy.v1",
  "split": {
    "controls": ["a[30:23]"],
    "max_cases": 256
  }
}
```

- `controls`: list of original PI word names or bit-slices (e.g. `["op", "mode[1:0]"]`).
- `max_cases` *(optional, default 64, max 1024)*: exhaustive case cap. NetX batches cofactors into a single ABC process and lifts any leaf counterexample back to full PI coordinates.
- Can also be combined with `cuts` in the same strategy object (`{"cuts": [...], "split": {...}}`) to partition the final residual check!

## 3. Transitive Intermediate RTL Bridge (`bridge`)

Best when your final candidate is very compact/abstract (e.g., a 21-line `generate` loop or simplified arithmetic expression) that differs structurally from the original netlist, while an intermediate structural/staged RTL (`bridge.verilog`) bridges the gap cleanly (`Original ≡ Bridge ≡ Candidate`).

```json
{
  "schema": "netx.proof_strategy.v1",
  "bridge": {
    "verilog": "module top(...); ... endmodule",
    "strategy": {
      "cuts": [
        {"name": "square_a", "candidate_signal": "square_a", "spec": "a * a"},
        {"name": "square_b", "candidate_signal": "square_b", "spec": "b * b"}
      ]
    }
  }
}
```

- Leg 1 (`Original ≡ Bridge`) uses `bridge.strategy` (if provided) or the unified kernel.
- Leg 2 (`Bridge ≡ Candidate`) runs fast EPS + polynomial-pair + word-level Bitwuzla SMT + adaptive CEC.
- Alternatively, first prove the intermediate RTL with `check_rtl`, then prove your simplified final RTL directly against it via `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, verilog_path=...)` — this avoids re-proving Leg 1 on every simplification step!

## 4. Fast Troubleshooting Cheat Sheet

| Symptom | Meaning | Next Action |
| :--- | :--- | :--- |
| `quality_warning` | Candidate cost > 30% of original gates | Check `top_cost_lines`; replace wide bitwise ops (`&`/`\|`/`^`/`~`) with word ops (`+`/`-`/`*`/`<<`/`>>`/`?:`) |
| `budget_warning` | `abc_timeout` or `arithmetic_timeout` too small for circuit size | Retry with `overview.recommended_timeouts` (or omit timeout args in `check_rtl`) |
| `status="refuted"` | Functional bug found | Inspect `fault_localization` (care-bit CEX + suspect RTL lines) and patch locally |
| `mismatch_under_free_cut` | Free cut allowed unreachable value | Add an Assume-Guarantee `invariant` on the upstream cut, or move the cut boundary |
| Explicit `original_nets` refuted | Bit order or polarity mismatch | Omit `original_nets` to let `auto-locate` find exact polarity & bit order automatically |
| `sim_only=True` returned `candidate` | 0 CEX in simulation only — **NOT a proof** | Run `check_rtl(..., sim_only=False)` to obtain `status="proved"` |
