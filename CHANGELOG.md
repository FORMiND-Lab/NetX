# Changelog

All notable changes to **NetX (`netx-eda`)** are documented in this file.

## [1.2.0] - 2026-12-13

### Highlights
- **Word-Level Rewrite Verification & Isolated LCF Proof Scripts**: `check_rtl_rewrite` now runs word-level equivalence checks (polynomial matching, multi-solver BV-SMT, and word-level frontier sweeping) before AIG bit-blasting, and supports isolated Python LCF proof scripts (`proof_script_path`) compiled into static, replayable proof traces in `witnesses.json` for cross-algorithmic rewrites.
- **One-Step Certified Combinational Control Refactoring**: Added `check_rtl_rewrite(..., refactor_control=True)` to lift flat mux chains and shared-guard combinational logic into structured combinational `if`/`else` blocks with full formal equivalence verification.
- **Cost-Audit Guidance & Control-Structure Profiling**: Upgraded `audit_rtl_cost` / `rtl_cost_audit` with targeted optimization hints (wide bitwise operators, unrolled iterative loops, and live-measured control-flow refactoring savings) and added shared-control lane profiling for large multi-output control netlists.
- **Faster Verification & System Resource Protection**: Added content-addressed verification/elaboration caching, SAT-sweeping prechecks, adaptive cut-wave budgeting, and memory/disk guards to keep large-netlist proofs fast and stable.
- **Refined Agent Skill & Updated 300-Run Benchmarks**: Updated the bundled `netx` skill for single-session discipline and diminishing-returns stopping, and refreshed `docs/benchmarks/README.md` and showcase figures with full 300-run fair evaluation results (`94/100` native `certify_proof`, `0` false proofs; `50/50` and `9,284` total RTL cost on `GPT-6.2-Astra`; `44/45` certified/passed on `DeepSeek-V4.1-Flash`).

### Upgrade
```sh
uvx netx-eda@latest setup
```

---

## [1.1.1] - 2026-12-08
- Fixed macOS `darwin-arm64` toolchain release workflow runner (`macos-15`).
- Hardened OSS CAD Suite archive discovery and extraction against partial upstream releases and broken symlinks.

## [1.1.0] - 2026-12-08
- Renamed PyPI distribution to `netx-eda` with one-command `uvx netx-eda setup` and isolated private toolchain management (`~/.netx/toolchain`).
- Bundled agent skills inside the wheel with automatic agent detection (Claude Code, Codex CLI, DeepSeek DSH) and conflict-safe updates.

## [1.0.0] - 2026-12-04
- Initial public release of NetX: combinational gate-level netlist reverse engineering MCP server, CLI, SQLite formal evidence ledger, multi-engine verification portfolio, and interactive `test02` showcase.
