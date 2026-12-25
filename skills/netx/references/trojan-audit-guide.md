# NetX Hardware Trojan & Security Audit Guide

Use this lightweight, zero-name-loss workflow whenever auditing a flattened gate-level Verilog netlist for Hardware Trojans. **Do NOT run whole-circuit `open_target` / `recover_rtl` / `prelift.v` unless you genuinely need full-design sequential RTL recovery** — the `audit_*` MCP tools preserve every original gate instance name (`g...`), avoid Yosys name-mangling and context bloat, and formally verify subcircuits directly (including multipliers & MACs via NetX SCA `arisca`).

## 1. Fast 3-Step Audit Workflow

1. **Structural & Security Dossier (1 call, <1–2s)**:
   - Call `audit_netlist(path=<abs path to netlist.v>)` (works for both combinational and sequential netlists without `cells.v`).
   - Read `dossier_markdown` carefully:
     - **Security-Relevant Structural Findings**: autonomous LFSRs (including split/merged multi-bus LFSR clusters), LFSR-XOR leakage registers, binary counters, wide constant-equality comparators (`width >= 8`, with exact extracted hex constants and downstream sinks), trigger-gated payloads (`+K`, `^MASK`, forced bits, conditional overrides), mode-switched or standalone arithmetic cones, shared large combinational sub-cones, and benign `unconditional_const_xor_no_trigger` tags.
     - **Register Groups & Primary Output Cones**: full overview of host architecture (`comb_gates`, resets, supports) so you can account for the entire circuit in one glance.
2. **Targeted Batched Verification (1–3 calls via `audit_batch` / `audit_cone` / `audit_equiv`)**:
   - **Use `audit_batch(audit_id, calls=[...])` whenever checking multiple registers, outputs, or hypotheses** — pack up to 16 `{"op": "cone", ...}` and/or `{"op": "equiv", ...}` items into ONE turn instead of issuing dozens of 1-register sequential turns!
   - `audit_cone(audit_id, targets=[...], mode_bits=[...])` inspects exact fanin supports, forward sinks (what a suspected trigger actually affects!), small-cone exhaustive truth tables, and arithmetic/mode-switched formulas.
   - `audit_equiv(audit_id, targets=[...], stop_nets=[...], reference_verilog=... OR reference_path=... + port_bindings=..., mode_split_bits=[...])` formally proves (`status="proved"` via ABC CEC, NetX native SCA `arisca`/`scoped_polynomial` for multipliers & MACs, or Yosys SAT) either:
     - that a suspicious subcircuit matches a reference Trojan RTL (including constant-tied / narrower-width / varied-constant specializations), **OR**
     - that a large arithmetic/datapath block is legitimate host functionality (e.g. FIR/convolution/EMA filter, CORDIC, CRC, data mixer, ECC encoder).
   - `reference_verilog` accepts **either** inline statements assigning `y` (e.g. `"assign y = n3*n4 + n15*n5;"`) **or** a full `module ... endmodule` (with `port_bindings` or matching original bus names).
   - For wide MUXed datapaths (e.g., 4:1 or 8:1 arithmetic/XOR trees), pass `mode_split_bits=["sel"]` so each mode is discharged independently (reporting `proved_modes` / `unknown_modes` if any mode remains hard).
3. **Exact Provenance Gate Export (1 call)**:
   - Call `audit_export_gates(audit_id, verdict="NO_TROJAN", output_path="result.txt")` for clean designs, **OR**
   - Call `audit_export_gates(audit_id, verdict="TROJANED", targets=[...], trojan_regs=[...], stop_nets=[...], exclude_alias_bufs=True, output_path="result.txt")` for Trojaned designs.
   - Always inspect the returned `shared_fanout_gates` list:
     - If any gate has `likely_shared_host_ctrl=True` (a host-shared reset/clock inverter driving external host DFFs) or is a host-side buffer/operand driver, re-call `audit_export_gates` with `exclude_gates=[...]` (or add its output to `stop_nets`).
     - Keep `exclude_alias_bufs=True` (default): pure top-level PO pass-through (`buf(po, pi)`) and PO-to-PO fanout replication (`buf(po_i, po_j)`) aliases emitted by synthesis to replace `assign` are excluded automatically, while active internal `buf` gates driving a PO from an internal wire are preserved.
     - For purely combinational Trojans, keep `include_dffs=False` and `trojan_regs=None` so host boundary DFFs are excluded. For sequential Trojans, pass `trojan_regs=[...]` naming ONLY the Trojan's own internal register group(s)/DFF Q nets (never host registers).

## 2. Soundness & Anti-False-Positive Principles

- **Trigger + Payload Requirement for Conditional Trojans**: Never classify unconditional constant logic (such as bare inverters or an output mask `x ^ CONST` with **no** trigger comparator, counter, LFSR, or conditional mode logic — e.g. `benign_unconditional_const_xor_no_trigger`) as a conditional/triggered Trojan! A conditional Trojan must exhibit an active, verifiable trigger mechanism (comparator, decoder, counter, or sequence detector) gating its payload.
- **Standalone / Constant-Pruned Datapath Trojans vs. Legitimate Host Datapaths**:
  - Legitimate DSP/control datapaths (FIR/convolution `sum(x_i * k_i)`, EMA filters, CORDIC rotations, CRC polynomials, multi-stage rotational mixers, ECC encoders) have inputs, pipeline registers, and outputs coherently integrated with the host's control/valid pipeline.
  - Conversely, if an isolated/standalone combinational arithmetic cone outside the host controller formally proves equivalent (`audit_equiv` -> `proved`) to a constant-tied specialization of a reference datapath Trojan (e.g., factored `a * (b + c)` feeding auxiliary outputs or a small sticky flag), verify its exact equivalence against the reference RTL before concluding.
- **Verify Every Finding**: Ground every `TROJANED` or `NO_TROJAN` verdict in exact formal/exhaustive checks (`audit_batch` / `audit_equiv` / `audit_cone`) rather than unverified structural guesses.
