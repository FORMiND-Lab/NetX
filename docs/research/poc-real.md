# PoC MCP real-design evaluation

The PoC snapshot described here became the active `netx/` package on 2026-09-29.
See [the migration record](../poc-migration.md). The measurements below remain
the original recorded runs.

`refer/poc/` is an independent source snapshot of the remote `poc` branch at
`d6eca65f7b1910184e9d77e2d6a5d6ac303f4758`. The remote SSH ref was checked against
the existing local object before export. No clone, fetch, synchronization, Git
metadata or nested worktree is present in that directory. `SOURCE.json` binds
the exported files. The snapshot is ignored by the coordinating `ir` branch.

The PoC uses MCP v1. Its isolated runtime and installed-package inventory live
under `results/poc-real-20260924/runtime/`; the main MCP v2 environment is unchanged.
The wrapper imports `netx.mcp_server` from the snapshot, uses its own operation
registry and playbook, and adds input binding, records and the requested
300-second ABC timeout. It does not route recovery through the current IR.
The source MCP registration drops argument annotations. The adapter restores
the types declared by the source operation registry, so integers, booleans,
objects and arrays reach the unchanged operations with their declared types.

Inputs contain the same 41 non-X real-design cases (36 distinct sources).
Preparation uses the existing normalized implementations and reversible
current/next-state word coordinates; it checks graph identity after primitive
Verilog emission and again after PoC parsing. SEC therefore means an
arbitrary-current-state combinational next-state function, not a sequential
trace claim. Original names, reference RTL and evaluation labels stay outside
the recovery input and prompt.

Each independent Codex worker receives a 900-second online wall budget, including
its PoC calls and in-loop CEC. The model is `gpt-6-astra` with high reasoning;
four workers run concurrently. A final complete candidate gets a separate
whole-output RTL CEC. Only an actual ABC timeout at 300 seconds is accepted by
the user's policy; normalization errors, incomplete outputs and counterexamples
are failures. `accepted_timeout` is never called a proof. The longer budget
differs from the earlier 180-second IR experiments and is reported explicitly.

The original PoC `shared_cost` is preserved. Final `cost` counts explicit
shared-wire emission of the same committed expressions, with per-output input
signedness, sufficient intermediate widths and narrow `Mod2k` wires. The emitter
performs no additional optimization search. The PoC's native RTL emission is
also saved. Constant powers remain `**` in the priced RTL and are compiled to
same-width multiplication chains for Yosys verification only; both files and
hashes are retained. All final costs belong to complete accepted candidates.
Final CEC checks the typed shared-wire export. The native PoC export is retained
for comparison and is not independently certified by that result.

Use the common experiment entry point:

```bash
.venv/bin/python -m exp poc-prepare --manifest INPUT_MANIFEST --output PREPARED
.venv/bin/python -m exp poc-run --manifest PREPARED/evaluator/manifest.json \
  --reference refer/poc --python POC_RUNTIME/bin/python --output RUN \
  --budget 900 --solver-timeout 300 --jobs 4
.venv/bin/python -m exp poc-report RUN
```

Each case retains MCP events, native state/sample bank, complete candidate
versions, RTL/cost audits, per-call solver records and final validation logs.
Reports retain failed cases with empty final-cost fields rather than zero costs.

The primary matrix is retained under `results/poc-real-20260924/all41/`.
After that matrix finished, episodes invalidated by runtime or tool-call audit
under the original policy received one fresh attempt under `retry-invalid/`,
with the same inputs, model, tools and budgets. The retry policy was recorded
before selecting its outcomes. At the user's request, extra MCP calls now remain
recorded but no longer invalidate an episode. The reassessment preserves primary
episode selection and keeps those historical retries separate; it does not
replace a primary failure with a faster retry.
These are single-run measurements, not a best-of search or a repeated-run speed
estimate.

The FP32 FMA worker twice constructed a 15–17 MB expression. The PoC rejected
its variable right shift and echoed the entire expression in the error. This
exceeded the default 8 MiB capture frame limit. A separate recording-capacity
check uses `--event-limit-mib 64`; the original parser, operation results, prompt
and recovery/solver budgets remain unchanged. This diagnostic is identified
separately from the original protocol and never replaces a valid failed episode.
The evaluated capacity check uses the neutral `capacity64/` directory. An earlier
setup with a circuit-type label in its working-directory name was stopped and
excluded; its evidence remains under `fp32-capacity64/` with an exclusion record.

## Results (2026-09-24)

The consolidated table contains 30 accepted cases out of 41: 17 formally proved
and 13 accepted by the 300-second ABC-timeout policy. Eleven cases did not complete
within the online budget; none are invalid in the selected table. Accepted
RTL cost totals 2934, versus 2927 for native PoC shared cost. Median recovery time
among accepted cases is 353.95 seconds (52.42–814.31 seconds).

The FP32 capacity run reached the 900-second deadline with 8/10 outputs committed
and no capture stream errors. It is the first valid episode for that case and
replaces its invalid primary episode in the selected table. HWPE and OpenTitan
were reassessed from their saved records after removing blanket rejection of
extra MCP calls. Both primary runs reached 900 seconds without a complete
candidate, so both now count as `recovery_timeout`; their final RTL costs remain
empty. This classification change did not rerun LLM recovery or equivalence checks.

| Case | Selected online time (s) | Status | Committed outputs | Accepted RTL cost |
|---|---:|---|---:|---:|
| hwpe_mac_update | 900.02 | recovery_timeout | 0/1 | — |
| opentitan_otbn_vec_adder_comb | 900.07 | recovery_timeout | 0/2 | — |

The historical HWPE retry also timed out at 900.02 seconds. The OpenTitan retry
ended normally at 496.15 seconds with no complete candidate; its revised status
is `no_complete_candidate`. Neither retry replaces the selected primary run.
Calls, original evaluations, trace hashes and revised evaluations are retained
under `results/poc-real-20260924/reassessed/`. Current and future PoC evaluations
record additional MCP calls without failing a run solely for making them.

[Per-case CSV](measurements/poc-real/20260924.csv) and
[versioned measurement JSON](measurements/poc-real/20260924.json) retain the results.
The current local artifact bundle is `results/poc-real-20260924/reassessed/`:
`README.md` summarizes the changed cases and retries, `report.md` contains all 41
cases, and `reassessment.json` binds the classification change to source records.
The earlier `final/` bundle and all raw runs remain intact; its `rtl-index.md`
still links the unchanged accepted RTL and partial states.

Coverage and compactness differ: Ara SIMD, BlackParrot and Vortex passed CEC but
have RTL costs of 650, 511 and 732. No global-minimum claim follows from the PoC
e-graph stage, and these budgets differ from prior 180-second IR experiments.

## Reference RTL cost comparison (2026-09-24)

The [cost comparison CSV](measurements/poc-real/20260924-rtl-cost.csv) and
[JSON](measurements/poc-real/20260924-rtl-cost.json) add the actual reference
`data/benchmarks/real_design/{LEC,SEC}/CASE/rtl.v` cost beside the best accepted
PoC RTL cost. These references are the dataset's converted RTL, not upstream
source code. The earlier `cost` and `poc_shared_cost` columns both described
recovered candidates.

All 41 reference hierarchies parsed successfully with pinned `pyslang==11.0.0`.
The evaluator counts source operations before synthesis or optimization using
ICCAD 2022 Appendix A/B. Concatenation elements, left- and right-hand selects,
typed bitwise widths, if/case branches, each function call and each submodule
instance are included. Declarations and signedness casts are free. Unused
assignments and constant operations remain charged. Unsupported syntax fails
closed; these references need neither replication nor procedural loop support.

The original contest covers combinational circuits. SEC therefore extends its
structural cost rule: storage and clock events cost zero, while source reset and
enable branches are charged. The recovered SEC RTL represents outputs and
next-state functions over arbitrary current state. Its representation differs
from the reference sequential RTL, so these numbers are not area measurements
or sequential-equivalence results.

On the same 30 accepted cases, reference cost totals **5679** and PoC cost totals
**2934**, a **48.34%** reduction under this metric. PoC costs less in 28 cases and
more in two: BlackParrot **460 → 511**, Vortex AMO **397 → 732**. All 41 reference
costs total **25351**; the 11 incomplete recoveries retain empty PoC costs.
The accepted subset remains 17 proofs and 13 user-accepted 300-second ABC
timeouts. Timeout acceptance is not a proof.

Recounting every saved complete candidate within the selected episodes confirmed
that all 30 accepted exports are already their episode's minimum. Their typed
source costs match the previous exporter audits exactly. No recovery, e-graph
optimization or circuit equivalence run was repeated for this comparison.
“Best” denotes this saved, accepted candidate set, not a global optimum.

Reproduce through `python -m exp poc-cost` as documented in `exp/README.md`.
The current local bundle is `results/poc-real-20260924/reassessed/rtl-cost-comparison/`: its
`README.md` contains the full table, and `audits/` records each operation's source
position, hierarchy, width, signedness and cost, plus source/candidate hashes and
the accepted evaluation binding. Its artifact manifest records 44 report/audit
files; the earlier frozen reports remain intact. The targeted reassessment,
source-cost, export-cost, PoC and capture-diagnostic tests passed: **52 passed**.
