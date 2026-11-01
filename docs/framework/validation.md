# Historical initial validation snapshot — 2026-10-28

For subsequent real GPT runs, public corpus audits, proof/export fixes and updated
validation, see [gpt-validation.md](gpt-validation.md). The table below is frozen
at the initial implementation and is not a result for the updated branch.

Branch: `codex/rea-framework`, based on `ir@f47f730` with ECO/SAT from
`eco@34922ec`. The run's exact implementation hash, dependency versions,
per-case identities, statuses and failure categories are in [baseline.json](baseline.json).

## Executed checks

- `uv sync --all-extras --locked`: successful install from the updated lockfile.
- `python -m pytest -q --disable-warnings --maxfail=3`: **82 passed, 1 skipped**.
  The skip is the unavailable full ICCAD-2017 multi-target benchmark.
- Actual MCP stdio client/server roundtrip, durable session restart, signed-proof
  cache regression, invalid overlay rejection, timeout rollback, ledger conflict
  and integrity checks, eight-way database initialization, hybrid RTL CEC,
  emitted recovery RTL CEC, ECO patch roundtrip and a fake-client agent loop
  are included in that suite.
- Contest fixtures retain their imported bytes, including original whitespace.
  They are excluded from authored-source whitespace checks.

The fake-client agent test verifies integration, not model quality. No hosted
model benchmark was run; `ANTHROPIC_API_KEY` was absent in this environment.

## Short-budget engineering baseline

```sh
.venv/bin/python -m benchmarks.framework --suite both --flows netx,wolfex \
  --timeout 60 --jobs 4 --out results/framework-matrix-v3
```

| Task / fixed policy | All-output or whole-patch proof | Unknown | Infrastructure errors |
|---|---:|---:|---:|
| ICCAD22 local testcase / NetX | 4 / 30 | 26 | 0 |
| ICCAD22 local testcase / local WolFEx reproduction | 11 / 30 | 19 | 0 |
| ICCAD21 local cases / symbolic ECO | 11 / 14 | 3 | 0 |

All 74 runs remain in the denominator. Each case has 60 seconds including opening
and analysis, with four concurrent cases. The fixed recovery policies ran with
e-graph optimization disabled and a seed of zero. This is a short-budget
engineering baseline on a shared host, not a controlled runtime comparison with
published results. Interactive diagnostics also ran on that host. Optional
Arisca/AMulet binaries were absent; the installed SBY command failed its version
probe. The evaluated tasks used combinational checking, not sequential proofs.

NetX unknowns comprise 3 wall timeouts, 7 partial-output proofs and 16 with no
proved output. WolFEx unknowns comprise 9 wall timeouts, 2 partial-output proofs
and 8 with no proved output. A timed-out process does not return a complete
per-output row, so partial coverage denominators must not be silently reduced.
ECO timeouts were test03, test13 and test14. Patch AIG sizes and the independent
source-RTL audit are diagnostic costs, not an official contest score.

The first matrix attempt hit a SQLite initialization race. It produced 43 evidence
bundles but no complete summary; its partial results are not used in the table.
Initialization now retries the WAL transition, connections close explicitly, and
the runner initializes its database before submitting parallel work. A second
attempt failed at dependency metadata collection before running cases; missing
package metadata now has an explicit manifest value. The table is the complete
third attempt after these fixes.

## Illustrative interactive investigation

For `test14`, the fixed NetX policy returned unknown. An interactive agent used
only the operation interface: overview, failed comparator fitting, bounded cone
inspection and directed input probes. A first overlarge probe was rejected and
then split into supported pages; this error is retained in the evidence.

The observations suggested `in3 < (in1 - in2)`, interpreting only `in3` as signed.
`check` and `replace` established the expression; `replace` reports exhaustive
proof over the 16 input bits. `verify_ir` then proved the emitted hybrid Verilog
with Yosys/ABC, across the whole output. The 66 original gates remain available
in the source snapshot; the active overlay needs no residual gates.

Final artifact evidence:
`afa784face3b34fdd886eac36e8783a1c35c3b1c7a62af022c3455f3ff8a3a04`.
This is a selected illustration, not a blind model benchmark and not an additional
success in the fixed-policy table. The local WolFEx policy also solved this case.

## What remains before a SOTA claim

This list and its case counts describe the original validation checkpoint.
Later immutable experiment reports retain their own source versions, complete
or prefix denominators, and independently checked artifacts. Do not splice
those versions into this historical table. The newer
[boundary-recovery audit](evaluation.md#boundary-recovery-comparison-audit-2026-11-01)
adds another relevant method and its proof limitations; it does not close the
same-task comparison or held-out evaluation requirements below.


1. Agree on contest versions, exact input distributions, official scorer and
   end-to-end resource budgets. Audit local fixtures against official archives.
2. Establish contemporary same-task comparison implementations. WolFEx alone
   is insufficient: DATE 2024 also reports a structural/black-box approach on
   ICCAD22. The official DAC 2025 program lists newer work on ECO signal
   validation. These have not been reproduced here.
3. Evaluate Agent + atomic operations against Agent + mixed overlay and the fixed
   policies, with held-out inputs, repeated model runs, usage/cost accounting,
   and no reference expressions or benchmark-specific answer templates.
4. Improve candidate generation and arithmetic proof coverage, then ECO internal
   rectification-point selection and joint patch size. The present ECO solve
   path establishes feasibility on 11 cases; it does not establish optimality.
5. Report official quality scores only for accepted exported artifacts. Keep
   strict proofs separate from any contest timeout-acceptance convention.

Sources: [DATE 2024 paper](https://past.date-conference.com/proceedings-archive/2024/DATA/782_pdf_upload.pdf),
[DAC 2025 official program](https://archive.dac.com/portals/0/62dac/program/62dacprogram.860185f3fd.pdf),
[WolFEx original paper](https://wwfug.github.io/files/ICCAD23_WolFex.pdf).
