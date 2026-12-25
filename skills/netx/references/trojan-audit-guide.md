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
- **Verify Every Finding**: Ground every `TROJANED` or `NO_TROJAN` verdict in exact formal/exhaustive checks (`audit_batch` / `audit_equiv` / `audit_cone` / `audit_trigger_witness`) rather than unverified structural guesses.

## 3. Golden-Free & Reference-Free (Open-Set) Security Auditing

When **NO Golden RTL** and **NO Trojan template library** are available (real-world 3PIP auditing on flattened, internally anonymized gate-level netlists):

1. **Read Open-Set Structural Highlights from `audit_netlist` (0-token, scales to 200k+ gates)**:
   - **`covert_anonymized_counter`**: Recovers bit-blasted anonymized counters (both carry-chain DAG counters and wrap-around counter SCCs) even when all internal wires are renamed `n0..nK`, and reports `exposes_multibit_po`, `exit_wires`, and `downstream_po_bits`.
     - *Host vs. Trojan check*: A legitimate host counter (e.g., MCU timer `TMR0`, cipher round counter, UART baud-rate divider, SPI bit counter) controls normal protocol timing, valid/done handshakes, or entire data paths — **NOT** a rare/late single-bit hijack or irreversible disable. Inspect its forward sinks via `audit_cone` / `audit_trigger_witness` before judging!
   - **`isolated_level_latch`** / **`sticky_absorbing_trap_dff`**: Level-sensitive `dlatch` elements in an otherwise synchronous DFF netlist, or standalone 1-bit DFFs that irreversibly absorb `q=1 -> q'=1` under all non-reset inputs with a rare trigger (`p <= 0.15`).
   - **`covert_sequence_detector_fsm`**: Small 2–5-bit non-PO state SCCs driven by multiple constant comparators (e.g., multi-byte magic-sequence detectors) or feeding sticky traps.
   - **`po_bus_symmetry_outlier`**: Detects 1–3-bit structural outliers inside wide (`W >= 8`) symmetric PO buses (e.g., ciphertexts, PC/address buses): isolated extra wrapper gates, long-range pipeline-stage skips (`stage_spread`), or foreign small self-loop cluster injections (catching even 2-gate Trojans in 185k+ gate IPs!).
2. **Deep Functional & Optional Formal Reachability Verification (`audit_cone` / `audit_equiv` / `audit_trigger_witness`)**:
   - Use `audit_batch` with `{"op": "cone", ...}` and `{"op": "equiv", ...}` to inspect forward sinks and formally prove the unauthorized update/payload equation (e.g., `out[0] = raw ^ ctrl`).
   - When reachability/differential-impact checking is desired on non-restricted logic, `audit_trigger_witness(audit_id, trigger_net=<net or gate>, target_value=1, max_cycles=16)` (or `{"op": "witness", ...}` inside `audit_batch`) extracts the minimal backward cone, measures random rareness (`sim_hit_rate`), checks formal BMC reachability (`yosys` + `btormc`), and reports exact forward differential output impact (`affected_po_buses`, `xor_flip_when_active`, `forced_when_active`, `affected_seq_sinks`). For purely defensive localization audits where input-vector reproduction is unnecessary, `audit_cone` + `audit_equiv` + `audit_export_gates` suffice.
3. **Strict Golden-Free Verdict Discipline**:
   - **Never report a structural highlight alone as `TROJANED`**: Every `TROJANED` verdict must establish **BOTH** (a) an anomalous/covert trigger mechanism (magic-sequence FSM, stealthy non-architectural counter, rare comparator/latch, asymmetric PO-bit hijack) **AND** (b) an illegitimate/anomalous payload impact verified via `audit_trigger_witness` or `audit_cone` (e.g., silent bit-flip on 1 bit of a 128-bit ciphertext, irreversible TX DoS trap, silent PC/address hijack).
   - **Do NOT false-positive on legitimate clean host internals**: Clean CPUs, ciphers, UARTs, and SPI controllers naturally contain architectural timers (`TMR0`), round counters, shift registers, baud dividers, and control FSMs. If a flagged counter/FSM is integral to the documented top-level interface protocol (e.g., drives normal `ready`/`done`/`valid`/round scheduling across the full datapath and has no covert rare hijack), classify the design as **`NO_TROJAN`**!
