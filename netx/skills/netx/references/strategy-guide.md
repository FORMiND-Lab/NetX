# NetX Declarative Proof Strategy Guide (`netx.proof_strategy.v1`)

You can supply an untrusted declarative `strategy` object on your **first** `check_rtl(session_id, verilog_path=..., strategy=...)` call whenever you already know your RTL has multi-stage arithmetic boundaries, narrow control dispatch, or large structural distance from the gate netlist—or after an `unknown` result by combining your semantic understanding with `timeout_telemetry`.

NetX independently certifies every proof obligation: an invalid, mismatched, or unproved hint can never produce a false `proved`.

## 0. Choosing a Proof Strategy From Your RTL Structure

| High-Level RTL Structure | Recommended First Route | Why |
| :--- | :--- | :--- |
| Single-stage polynomial/arithmetic, combinational control, `<= 32` total PI bits, small/medium, or structurally close | Direct `check_rtl` (no strategy) | Auto-SCA, partition-pruned multi-threaded exhaustive SIMD (`<= 32b`), `cec`/`dcec`, and auto-frontier close directly |
| Multi-stage nonlinear or deep arithmetic pipeline with clear intermediate words | `strategy.cuts` (with `spec` on polynomial stages + `invariant` if downstream depends on reachable bounds) | Breaks monolithic blowup into independent tractable sub-proofs |
| Narrow control/opcode/mode field (`<= 8..10` bits) gating heavy or heterogeneous datapaths | `strategy.split` | Each fixed-control cofactor collapses to a much simpler circuit |
| Compact refactored RTL that is structurally/algorithmically far from the gate netlist | Anchor aligned baseline via `check_rtl`, explore freely locally (Python/Z3/`audit_rtl_cost`), then certify winning RTL once via `check_rtl_rewrite` (auto word-level SMT/frontier first, or `proof_script_path` / `strategy.proof`) | Transitive `Original ≡ Aligned ≡ Compact` avoids hard cross-architecture CEC; `proof_script_path` certifies arbitrary word-level / inductive rewrites in normal Python without AIG bit-blasting |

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
- `spec` *(optional)*: algebraic PI/upstream-cut polynomial expression (e.g. `"x * x"`, `"a * b + c"`, or `"popcount(word)"`) proved via `&dc2`-normalized SCA + `PolynomialRTL`. Wide `>=64-bit` `spec` cuts automatically receive 3× budget weight; still give sufficient `abc_timeout` (e.g. `180..300`) for very wide multipliers.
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
- Leg 2 (`Bridge ≡ Candidate`) uses `bridge.leg2_strategy` (if provided — including word-level `proof`, `cuts`, or `split`), or automatically runs polynomial-pair + multi-solver word-level SMT (`bitwuzla`/`z3`/`cvc5`) + word-level frontier sweeping + EPS + adaptive CEC.
- Alternatively, first prove the structurally aligned RTL with `check_rtl` and save it, then prove your compact refactored RTL against it via `check_rtl_rewrite(session_id, evidence_id, artifact_sha256, verilog_path=..., strategy=...)`—this reuses Leg 1 without re-proving it on each refinement step.

## 4. Word-Level LCF Proof Kernel (`proof_script_path` & `strategy.proof`)

Best for `check_rtl_rewrite` when replacing one algorithm with another (for example, an unrolled iterative loop rewritten to a compact word-level or faster-converging algorithm using wide `*`/`/`/`%` operators) where automatic word-level SMT/frontier times out and AIG bit-blasting would blow up. **Never bit-blasts `$div`/`$mul` to AIGs.**

NetX owns ALL EDA plumbing and trust boundaries: Yosys Stage-1 2-state combinational elaboration, exact port/bitwidth/signedness bounds, cut-abstraction soundness, non-overflow and nonzero-divisor obligations, and final output equivalence certification (`base.<po> == cand.<po>`).

### 4.1 Isolated Python LCF Proof Script (`proof_script_path`, Recommended)

Write a normal Python script (`proof.py`) and pass `proof_script_path="proof.py"` to `check_rtl_rewrite`. NetX runs your script in an isolated child process connected over a private IPC channel to NetX's trusted kernel, injecting a ready-to-use `k` handle (also available via `from netx_lcf import k, Fact, ProofStepError`). You can use standard Python loops, helpers, and `print()` debugging; every certified fact returns an opaque `Fact` token, and on success NetX compiles a dependency-pruned static JSON `strategy.proof` into `witnesses.json` (independent replay never executes Python).

**Kernel handle API (`k`)**:
- **Introspection (real Yosys Stage-1 RTLIL)**:
  - `k.ports()` → `{"inputs": [...], "outputs": [...], "base_cells": {...}, "cand_cells": {...}}`
  - `k.signals(side="base"|"cand", pattern=None, limit=200)` → matching ports/wires/cell pins (supports globs like `"st[0].*"` or `"@div*"` and plain substrings)
  - `k.width("base.sig")` → exact bitwidth
  - `k.define(alias, expr)` → define a shorthand expression alias; `k.signed("base.sig", ...)` → declare signed wires before first use
- **3 universal proof primitives** (each returns a certified `Fact`, or raises `ProofStepError` with exact counterexample; `try_bv` / `try_eval` / `try_math` return `{"ok": bool, "fact"|"error", "counterexample"}` instead of raising):
  1. `k.bv(expr, *, side=None, cuts=None, assume=None, name=None)` — Verify a circuit property on real Yosys RTLIL in Z3 `QF_BV` (with optional `cuts` abstracting upstream signals and automatic EUF congruence on wide `*`/`/`). Automatically lifts to exact integer arithmetic (`QF_NRA`) with explicit non-overflow and nonzero-divisor guards.
  2. `k.eval(expr, *, signal, range, side=None, name=None)` — Exhaustively evaluate real RTLIL over a concrete integer interval `range=(lo, hi)` (`<= 4096` values) on `signal` (closed cone + nonzero divisors); records `(lo <= signal <= hi) => expr`.
  3. `k.math(expr, *, using=None, assume=None, name=None)` — Deduce an algebraic/inductive identity or inequality in Z3 `QF_NRA` strictly from previously certified `Fact` handles (or fact names / globs like `"inv_*"`), optional `assume`, and exact RTL bitwidth bounds.

**Signal & expression syntax**:
- Prefix baseline/candidate signals with `base.<sig>` / `cand.<sig>` (or pass `side="baseline"|"candidate"` to use bare names); shared primary inputs use bare port names.
- Selectors support named wires, generate scopes (`st[0].acc`), bit-slices (`a[15:8]`), and topologically ordered cell pins (`@div[k].B`, `@mul[k].Y`, `@add[k].Y`).
- Expressions support `+ - * / // % ** << >> & | ^ ~ == != < <= > >= && || ! and or not`, ternary `c ? t : f`, `ite(c, t, f)`, `max`, `min`, `abs`, and Verilog/hex/binary literals.

```python
# proof.py — passed to check_rtl_rewrite(..., proof_script_path="proof.py")
info = k.ports()
print("base cells:", info["base_cells"], "cand cells:", info["cand_cells"])

# Example: prove an unrolled 16-stage iterative block equals a compact word expression
f_d0 = k.math(
    "base.q == cand.q",
    assume="d == 0",
    using=[k.bv("base.q == 65535", assume="d == 0"), k.bv("cand.q == 65535", assume="d == 0")],
)

inv = k.math(
    "base.st[0].acc * d + base.st[0].rem == 0 and base.st[0].rem < d",
    assume="d >= 1",
    using=[k.bv("base.st[0].acc == 0"), k.bv("base.st[0].rem == 0")],
)
for i in range(16):
    r_in, q_in = f"base.st[{i}].rem", f"base.st[{i}].acc"
    r_out, q_out = f"base.st[{i}].rem_next", f"base.st[{i}].acc_next"
    bit, pref = f"a[{15 - i}:{15 - i}]", f"a[15:{15 - i}]"
    sh = f"(2 * {r_in} + {bit})"
    s_r = k.bv(f"{r_out} == ite({sh} >= d, {sh} - d, {sh})", assume=["d >= 1", f"{r_in} < d"], cuts=[r_in])
    s_q = k.bv(f"{q_out} == 2 * {q_in} + ite({sh} >= d, 1, 0)", assume=["d >= 1", f"{r_in} < d", f"{q_in} < {1 << i}"], cuts=[r_in, q_in])
    b_rel = k.bv(f"{pref} == {bit}" if i == 0 else f"{pref} == 2 * a[15:{16 - i}] + {bit}")
    deps = [inv, s_r, s_q, b_rel]
    if i > 0:
        deps += [
            k.bv(f"{r_in} == base.st[{i - 1}].rem_next", cuts=[f"base.st[{i - 1}].rem_next"]),
            k.bv(f"{q_in} == base.st[{i - 1}].acc_next", cuts=[f"base.st[{i - 1}].acc_next"]),
        ]
    inv = k.math(f"{q_out} * d + {r_out} == {pref} and {r_out} < d and {q_out} < {1 << (i + 1)}", assume="d >= 1", using=deps)

f_pos = k.math(
    "base.q == cand.q",
    assume="d >= 1",
    using=[inv, k.bv("a[15:0] == a"), k.bv("base.q == base.st[15].acc_next", assume="d >= 1", cuts=["base.st[15].acc_next"]), k.bv("cand.q == a / d", assume="d >= 1")],
)
k.math("base.q == cand.q", using=[f_d0, f_pos], name="qed")
```

### 4.2 Declarative JSON Alternative (`strategy.proof`)

The same 3 primitives (`"kind": "bv" | "eval" | "math"`) can also be supplied directly as static JSON (`strategy={"schema": "netx.proof_strategy.v1", "proof": {"defs": {...}, "steps": [...]}}`), supporting `"for": {"i": [lo, hi]}` loop expansion with `{expr}` substitution and `"using"` globs (`"step_*"`). Prefer `proof_script_path` whenever you want Python control flow, dynamic signal inspection (`k.signals()`), or interactive `print()` diagnostics.

## 5. Troubleshooting Cheat Sheet

| Symptom | Meaning | Next Action |
| :--- | :--- | :--- |
| `quality_warning` | Candidate cost > 30% of original gates | Check `top_cost_lines`; replace wide bitwise ops (`&`/`\|`/`^`/`~`) with word ops (`+`/`-`/`*`/`<<`/`>>`/`?:`) |
| `budget_warning` | `abc_timeout` or `arithmetic_timeout` too small for circuit size | Retry with `overview.recommended_timeouts` (or omit timeout args in `check_rtl`) |
| `status="refuted"` | Functional bug found | Inspect `fault_localization` (care-bit CEX + suspect RTL lines) and patch locally |
| `mismatch_under_free_cut` | Free cut allowed unreachable value | Add an Assume-Guarantee `invariant` on the upstream cut, or move the cut boundary |
| Explicit `original_nets` refuted | Bit order or polarity mismatch | Omit `original_nets` to let `auto-locate` find exact polarity & bit order automatically |
| `sim_only=True` returned `candidate` | 0 CEX in simulation only — **NOT a proof** | Run `check_rtl(..., sim_only=False)` to obtain `status="proved"` |
