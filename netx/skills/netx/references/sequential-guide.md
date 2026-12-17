# NetX Sequential Recovery & LCF Verification Guide

Use this reference whenever `open_target(path=...)` returns `circuit_kind = "sequential"`.

## 1. Sequential Cost Model (`SeqRTLCost`, Route B)

- **Denominator**: `OrigCost = orig_comb_gates + orig_ffs` (reported by `open_target`).
- **Candidate Cost**: `SeqRTLCost = C_ops + C_state` (computed directly on the unoptimized SystemVerilog/Verilog AST via `pyslang` — no synthesis):
  - `C_ops`: ICCAD'22 Appendix A/B operator pricing (bitwise `& | ^ ~^ ~` cost output bit-width; word arithmetic `+ - * / %`, comparisons, shifts, logical/reduction ops, `?:`, `if`, bit/part-selects cost `1`; `case` costs `2` per item; `{e1..ek}` costs `k`; loops/functions/instances expand).
  - `C_state`: each distinct sequential state variable or register array (`reg [31:0] cnt`, `reg [31:0] rf [0:31]`) costs **`1`**, whereas ungrouped scalar 1-bit flip-flops cost `1` each.
- **Quality Target**: `10 * SeqRTLCost <= 3 * OrigCost` (`>= 70.0%` reduction) AND formally equivalent after 1 reset cycle (`status="proved"`).

## 2. Stage-A Artifacts Produced by `recover_rtl(session_id)`

Calling `recover_rtl(session_id)` runs 0-token deterministic structural analysis + word-level pre-lifting and returns `analysis_dir` containing:

| File | Purpose |
| :--- | :--- |
| `dossier.md` | Exact module interface, clock/reset polarity, FF sensitivity, register groups (LSB→MSB), archetypes (`counter`, `shift`, `fsm_scc`, `array`), shared factored control signals, and direct POs |
| `folded_cones.v` | Compact algebraically folded next-state & PO equations |
| `prelift.v` | Bit-exact word-level scaffold (lifted adders, multipliers, 2D register arrays, vector muxes) |
| `prelift_state_map.json` | Exact 1-to-1 register binding between gold FFs and `prelift.v` registers |
| `arch_map.json` | Structured architectural map of detected datapaths, arrays, and register clusters |
| `cones/index.json` & `stage_a/cones/*.v` | Extracted combinational cones per register group / PO for local probing |

When `prelift.v` proves equivalent during `recover_rtl`, NetX returns `status="proved"` with an anchored `evidence_id` and `artifact_sha256` immediately ready for incremental `check_rtl_rewrite`.

## 3. Sequential White-Box Probes (`invoke`)

Call `operations(session_id, summary=True)` to inspect schemas. All 5 sequential probes run through `invoke(session_id, operation, arguments)`:

| Operation | Arguments | Use For |
| :--- | :--- | :--- |
| `seq_cone` | `{"cone_id": "cone_rg0"}` *(or `{}` to list all)* | View exact cone ports and folded equations |
| `seq_table` | `{"cone_id": "cone_rg0", "max_inputs": 8}` *(up to 14)* | Extract exhaustive truth table / hex LUT for FSM next-state & small decoders |
| `seq_check_cone` | `{"cone_id": "cone_rg0", "verilog_path": "..."}` | Instant (~0.1s) local combinational ABC CEC + SAT counterexample on one cone *(local probe only; never a whole-design proof)* |
| `seq_sim_diff` | `{"verilog_path": "...", "cycles": 400, "seed": 1, "history": 16}` | Cycle-by-cycle stimulus & gold-vs-cand trace up to the first co-simulation mismatch |
| `seq_step_diff` | `{"verilog_path": "...", "state_map_path": "..."}` *(state map optional)* | 1-step bijection next-state & PO divergence pinpointing exact mismatched registers and unmatched gold/cand FFs |

## 4. Recommended Workflow for Medium & Large Sequential Designs

1. **Read `dossier.md` + `arch_map.json` + `folded_cones.v`** instead of raw gate text.
2. **Preserve reset & state structure on your first verified pass**:
   - Match the exact `candidate_top` module name, port list, clock edge, and reset polarity (`always @(posedge clk or negedge rst)` vs `posedge rst` vs sync reset).
   - For large designs (`> 1,000` FFs or `> 5,000` gates), **anchor a proved baseline early**: either use the `prelift.v` baseline already proved by `recover_rtl`, or write a clean structurally aligned behavioral RTL preserving register boundaries and verify it via `check_rtl` (optionally passing `strategy={"state_map_path": "<path>"}`).
3. **Iterate via `check_rtl_rewrite` (`SEQ_TRANS`)**:
   - Once you have a proved baseline (`evidence_id`, `artifact_sha256`), refactor incrementally (collapsing bit-blasted datapaths into `+`/`-`/`*`, grouping scalar flops into word registers or 2D arrays, lifting flat mux trees into `always @(*)` `if`/`case` blocks) and certify each step via `check_rtl_rewrite`.
   - `SEQ_TRANS` verifies `base ≡_seq cand` and automatically propagates certified Reset-NI (non-interference) flip-flop sets from the parent certificate — turning multi-minute whole-design proofs on CPU/DMA/FPU cores into fast seconds-long bijection proofs!
   - Also try `check_rtl_rewrite(..., refactor_control=True)` for 0-token certified lifting of flat combinational mux/guard forests inside sequential modules.
4. **Diagnosing `refuted` / `unknown`**:
   - **`refuted`**: inspect `sim_diff_trace` (returned inline) or run `invoke(session_id, "seq_sim_diff", ...)` with `--history` to see the exact diverging cycle and input vector.
   - **`unknown` on bijection**: inspect `detail` (`matched=M/N`, `unmatched_gold`, `unmatched_cand`, `step:refuted[...]`) or run `invoke(session_id, "seq_step_diff", ...)`:
     - If FFs are `unmatched_gold`/`unmatched_cand`: supply a `state_map` JSON mapping `{"cand_reg": "gold_net"}` via `strategy={"state_map_path": "..."}` or align register reset/width boundaries.
     - If `step:refuted[ff]`: that specific register's 1-step next-state cone diverges under arbitrary reachable/unreachable states; either fix the next-state bug or keep its guard/reset condition aligned with the baseline.
   - **Retimed / state-re-encoded circuits** (no 1-to-1 FF bijection): omit `state_map`; NetX automatically falls through to unbounded sequential induction (`rIC3 --ic3-ctp` + ABC `dprove`/`pdr` + word-level `Bitwuzla` k-induction).
5. **Finalize via `export_artifact`**:
   - Always call `export_artifact(session_id, evidence_id, artifact_sha256, path=<target.v>)` as soon as you obtain a passing (`<= 30%` cost) `status="proved"` design, then make at most **3 optimization attempts** via `check_rtl_rewrite`. NetX writes both the verified RTL and its cryptographic `seq_certificate.json` receipt.
