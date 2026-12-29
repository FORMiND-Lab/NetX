# Formal Verification & Trust Model

NetX separates **untrusted agent exploration** from a **trusted local verification boundary**: your coding agent proposes behavioral RTL, proof strategies, or subcircuit hypotheses, and NetX checks every claim directly against the untouched gate-level netlist.

---

## Verification Outcomes (`proved`, `refuted`, `unknown`)

Every formal check returns one of three explicit outcomes — simulation or heuristic observations are never upgraded into proofs:

| Outcome | Meaning | What NetX Returns |
| :--- | :--- | :--- |
| **`proved`** | Formal equivalence discharged against the untouched target netlist | Hash-bound receipt in SQLite (`original_source_sha256` ↔ `artifact_sha256`), operator-cost audit (`pyslang`), and replayable certificate (`witnesses.json` or `seq_certificate.json` on `export_artifact`) |
| **`refuted`** | Concrete functional mismatch found | Minimal care-bit counterexample + UNSAT-core line localization (combinational), or cycle-by-cycle `sim_diff` / `step_diff` trace (sequential) |
| **`unknown`** | Solver budget exhausted without proof or counterexample | Structured solver telemetry (`proved outputs`, `cut frontier`, `bit cliff`, or sequential bijection `matched/unmatched FFs`) to guide the next tactic |

---

## LCF-Style Trusted Proof Kernel

LLMs excel at recognizing datapath idioms and proposing proof decompositions, but free-form LLM-authored scripts cannot be trusted on their own.

- **Untrusted tactics, trusted kernel**: Agents can propose proof decompositions (`cuts`, `split`, `bridge`, `state_map`) or write custom Python proof scripts (`proof_script_path`) executed in an isolated process, while every primitive equivalence obligation must pass through NetX's small trusted kernel over elaborated RTLIL and local formal solvers (`Yosys`, `ABC`, `Arisca`, `Bitwuzla`, `Z3`, `rIC3`, `Icarus Verilog`).
- **Static, replayable certificates**: Accepted proofs compile into static witness artifacts (`witnesses.json` for combinational, `seq_certificate.json` for sequential) bound to exact SHA-256 hashes in the local SQLite evidence ledger, allowing independent verification without executing any LLM-authored code.
- **Transitive rewrites & Reset-NI**: Refactoring an already-proved baseline via `check_rtl_rewrite` (including automatic control-flow lifting via `refactor_control=True`) chains formal certificates back to the original netlist — propagating certified Reset-NI flip-flops across sequential rewrites (`SEQ_TRANS`).

---

## Epistemic Boundaries: What Each Check Does — and Does Not — Prove

NetX distinguishes carefully between five levels of evidence across RTL recovery and Hardware Trojan auditing:

1. **Structural heuristics (`audit_netlist`, register grouping)**: Deterministic, 0-token graph analysis that flags rare comparators, autonomous LFSRs, counters, combinational feedback loops, or dead-sink clusters. Useful for focusing attention — **never a formal proof of Trojan presence or absence**.
2. **Simulation & controlled local stimulus (`sim_only`, interactive walkthroughs)**: Fast debugging and behavioral illustration. Passing simulation does **not** prove equivalence, and firing a trigger under forced internal values does **not** prove full-circuit sequential reachability from reset.
3. **Subcircuit cone equivalence (`audit_equiv`, `audit_batch`)**: Formally proves that a specific extracted cone matches a candidate behavioral expression or reference Trojan specialization under its cut inputs (`ABC CEC`, `Arisca` SCA, or `SAT`). It proves **what that cone computes**, not malicious intent by itself.
4. **Bounded sequential witnesses (`audit_trigger_witness`, `audit_verify_invariant`)**: Checks bounded multi-cycle trigger reachability or property monitors via BMC/simulation replay. A bounded witness confirms reachability within $k$ cycles; failing to find one within $k$ cycles does not prove unbounded unreachability.
5. **Whole-artifact equivalence (`check_rtl`, `check_rtl_rewrite` → `status = "proved"`)**: Proves functional equivalence between the complete original gate-level netlist and the exported behavioral RTL (combinational CEC/SMT/SCA or unbounded 1-reset-cycle sequential SEC).

For Hardware Trojan auditing, NetX grounds every finding in **explicit, inspectable artifacts** — proved benign Host equations, confirmed trigger/payload cone equations, bounded reachability witnesses where applicable, and deterministic `shared_fanout` boundary checks on the exported gate list — without claiming a universal formal proof of arbitrary circuit security.

---

## Further Reading

- Combinational proof strategies (`cuts`, `split`, `bridge`, `proof_script_path`): [`skills/netx/references/strategy-guide.md`](../../skills/netx/references/strategy-guide.md)
- Sequential recovery & SEC (`state_map`, `SEQ_TRANS`, Reset-NI): [`skills/netx/references/sequential-guide.md`](../../skills/netx/references/sequential-guide.md)
- Hardware Trojan & open-set auditing workflow: [`skills/netx/references/trojan-audit-guide.md`](../../skills/netx/references/trojan-audit-guide.md)
