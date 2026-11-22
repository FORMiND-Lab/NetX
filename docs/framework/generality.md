# Generality beyond the contests

NetX is meant to be a general Agent+MCP framework for gate-level netlists and
RTL, not a solver for two contest formats. The ICCAD 2021 and 2022 problems
are the measured targets, so their shapes leak into a framework unless the
interfaces are kept problem-generic. This note records the design rule, what
was contest-shaped, what changed, and a held-out check on a corpus NetX was
not developed against.

## Design rule

- The MCP and CLI surfaces name *problems*, not contests: `reverse`
  (recover word-level RTL for a netlist), `eco` (functional ECO with an
  implementation and old/new specifications), `eco-weighted`
  (resource-aware rectification).
- Every recovery strategy is a hypothesis generator. Only an independent
  whole-artifact check against the original source admits a result. A new
  strategy therefore cannot weaken soundness, whatever corpus inspired it.
- Front ends accept common netlist forms and convert between them only with a
  recorded equivalence proof.
- Contest rules such as cost formulas, the 70% reduction threshold, port and
  file conventions, and deadlines live in `benchmarks/` adapters and
  graders, not in the core operations.

## What was contest-shaped, and what changed

| Area | Before | Now |
|---|---|---|
| Task names | `eco2021`, `eco2017` (contest years) | `eco`, `eco-weighted`; old names accepted as aliases, stored sessions normalized |
| ECO engine module | `netx.eco.iccad21` | `netx.eco.functional` (old name aliases it) |
| Recovery portfolio | Arithmetic polynomial and hierarchy strategies only (the ICCAD 2022 shape) | Adds a final `recover_idioms` stage, also callable directly |
| Structural Verilog reader | Verilog primitives only | Also Yosys internal gate cells (`$_AND_`, `$_MUX_`, `$_ANDNOT_` …) and `wire x = y;` declaration assignments |
| AIGER sources | Arithmetic certification, direct recovery and hierarchy proposals required `.v` | `open(..., structural_view=true)` analyzes a primitive-gate Verilog view proved equivalent to the AIGER bytes |
| Agent harness | ICCAD suites only | Adds the held-out EPFL suite with the same matched protocol |

### General RTL idioms

`recover_idioms` matches each output word against standard RTL constructs
over its support input words:
- variable shifts and rotations;
- decoders;
- priority and leading-zero encoders;
- population counts and popcount thresholds;
- reductions;
- N-way signed/unsigned min/max with the selected index;
- multiplexers;
- fixed-priority and round-robin grants;
- exhaustive lookup tables for outputs with at most 12 support bits.

Outputs may also be any fixed slice or the complement of an idiom. Matching
uses simulation on random and structured vectors. Outputs with no match keep
their original gate cones, so the emitted module is always complete with the
original ports. The result is accepted only through the same check as
`check_artifact`, and `abstraction` reports whether any residual logic remains.

The emitted RTL is two-state and loop-free: priority chains, ROM shifts and
ternary multiplexers rather than functions or `always` blocks. The closed-RTL
checker rejects the undefined values Yosys leaves for loop variables, and it
rejects process forms on some lowering paths.

### Proved structural views

For an AIGER target, `structural_view=true` emits primitive-gate Verilog from
NetX's own parse. It then requires:
1. the named interface of the Yosys-lowered view equals the source's;
2. ABC `cec` proves the view equivalent to the original AIGER, matching
   inputs and outputs by symbol name.

ASCII AIGER is first converted by Yosys's independent reader. The target
stores the view as `netlist.v`, the original as `source.aig`, and a
`structural_view.json` receipt with both hashes and the verdict.

ABC's `cec -n` switches name matching to *order* matching. The first bridge
used it, and it failed closed on EPFL `priority`, whose output order differs
after Yosys lowering. The bridge now relies on the default name matching. A
test with deliberately reordered outputs guards this.

## Held-out check: EPFL combinational benchmarks

The EPFL suite (`lsils/benchmarks` at
`82d8cc6910419298e713a46644ed59fd3df53038`, MIT license) has 10 arithmetic
and 10 random/control netlists. NetX was not developed against it.
`python -m benchmarks.epfl prepare --source CHECKOUT` regenerates the
fixtures: it checks every AIGER against a pinned SHA-256 and writes the
proved structural view as each case's `top_primitive.v`.

### Fixed policy

`recover_portfolio` ran each case once on Linux x86-64, one pinned logical
CPU per case, with an 1,800-second operation budget. Arisca was configured as
the arithmetic backend.

| Revision | Input | Proved | No residual gates | Arithmetic | Random/control |
|---|---|---:|---:|---:|---:|
| `4317e67` (before this work) | AIGER | 1/20 | 1 | 1 | 0 |
| `1018a4b` | AIGER | **9/20** | 8 | 3 | 6 |
| `1018a4b` | proved structural view | **9/20** | 8 | 3 | 6 |

| Case | `4317e67` | `1018a4b` | Recovered as |
|---|---|---|---|
| adder | proved, cost 2 | proved, cost 2 | `a + b` (arithmetic flow) |
| bar | unknown | proved, cost 6 | variable rotate |
| max | unknown | proved, cost 26 | 4-way signed max and its index |
| cavlc | unknown | proved, cost 14 | lookup tables (10-bit support) |
| ctrl | unknown | proved, cost 77 | lookup tables and opcode decodes |
| dec | unknown | proved, cost 4 | 256-way decoder over two outputs |
| int2float | unknown | proved, cost 10 | lookup tables (11-bit support) |
| priority | unknown | proved, cost 259 | highest-set-index encoder and valid flag |
| i2c | unknown | proved, partial | 97 output words as idioms, 45 kept as gates |

Arithmetic stopped at its stated bounds on `div`, `hyp`, `log2`,
`multiplier`, `sin`, `sqrt` and `square`; they stay unknown. The
structural view gives Verilog-only backends access to AIGER, but these
cases are 64–128-bit operators beyond the polynomial limits.
`arbiter`, `router`, `voter` and `mem_ctrl` also stay unknown. `voter`'s
1001-input majority matched in simulation, but ABC did not close the proof.
Per-case rows, strategies and artifact digests are in
[the fixed-policy report](epfl-fixed-policy-results.json). Rebuild it with
`python -m benchmarks.epfl summarize RUN_DIRS --out REPORT.json`.

The `1018a4b` native run reran every case: an earlier `af7b949` run of `i2c`
and `mem_ctrl` correctly refused to continue after the checkout changed
underneath it (implementation-hash guard).

### Matched Agent cohort

The Agent protocol from the ICCAD cohorts ran on all 20 EPFL cases at
`1018a4b`. Each pair is the Agent with the bound NetX `reverse-portfolio`
policy vs the same Agent without NetX. Both use `gpt-6-astra` (high
reasoning) and Codex CLI 0.165.0, with a 3,600-second case limit and one
pinned logical CPU per pair. The final grader is the raw Yosys/ABC
whole-output check against the proved structural view, with the same
source-cost audit and 70% reduction rule. A case is accepted only when the
final file is proved within the deadline and meets the reduction rule.

| | Agent + NetX | Pure Agent |
|---|---:|---:|
| Accepted | **15/20** | 10/20 |
| Cost on the 10 jointly accepted cases | **653** | 2,800 |
| Accepted by only this arm | `cavlc`, `i2c`, `multiplier`, `square`, `voter` | none |
| Lower cost on joint cases | 9 (tied on `dec`) | 0 |
| Workflow s, jointly accepted cases | **4,453** | 5,012 |
| Uncached tokens, jointly accepted cases | **477,974** | 573,355 |
| Workflow s, other 10 cases | 24,754 | 8,589 |
| Uncached tokens, other 10 cases | 1,090,233 | 695,391 |

Effectiveness improves on this held-out corpus, as on PA-30. The pure Agent
never beat the NetX arm's cost and accepted no case alone. On jointly solved
cases, the NetX arm was 11% faster, used 17% fewer uncached tokens, and was
faster in 7 of 10 pairs. Total effort is not lower, though. On the hard
arithmetic and control cases, the NetX arm kept working and accepted five
results the pure Agent did not reach, at about three times the workflow
time. Both arms timed out or failed on `hyp` and `arbiter`. Two NetX files
were proved but not accepted: `log2` passed the reduction rule but finished
after the deadline, and `mem_ctrl` reached a 68.9% reduction. The pure
Agent's `sin`, `i2c` and `mem_ctrl` files were proved but failed the
reduction rule. Token totals are incomplete for the two NetX trials that hit
the deadline. Per-case rows are in [the cohort report](agent-epfl-cohort-1018a4b.json).

So on a corpus NetX was not developed against, the framework improved the
quality and coverage the Agent reached and made easy cases cheaper. It did
not reduce total effort when the Agent pursued cases that are otherwise out
of reach.

## Remaining limits

- Wide arithmetic beyond the polynomial method bounds stays unknown:
  64-bit multiplication, 128-bit squaring, division, square root, sine,
  log2 and hypotenuse.
- A complete proof covers every input. `arbiter` is a round-robin grant
  for one-hot pointers, but the netlist's behavior on other pointer values is
  implementation-specific. Recovering the intended function needs a declared
  input domain (`contract.json` `input_constraints`).
- The idiom library is a fixed set of templates, not a synthesis search.
  Unmatched outputs are kept as gates rather than guessed.
- Sequential recovery, multiple clocks and four-state semantics remain
  outside the certified scope, as described in the main README.
