# NetX certificate checker

This branch adds an independent final check for a closed pair of combinational
Verilog sources. Existing NetX exploration, export and ledger operations keep
their original behavior. Run certification on the exact files being delivered.
Only accept a successful `check` in a trusted environment as independent evidence.

## Build and run on Linux

Use the repository Python environment, Yosys, util-linux `prlimit` and elan.
Lake uses the pinned Lean release and its standard library. For proof generation
the generator looks for CaDiCaL on PATH and then in the pinned elan
toolchain. Both the bundled version and a standalone CaDiCaL 3.0.1 passed
the integration tests. Replay needs no solver.

```sh
uv sync --locked --extra dev
(cd lean && lake build && lake env lean Audit.lean)
uv run --no-sync netx tcb prove original.v recovered.v proof.nxc --timeout 60
uv run --no-sync netx tcb check original.v recovered.v proof.nxc --timeout 60
uv run --no-sync python -m pytest -q tests/test_tcb.py
```

For an installed Python package, set `NETX_LEAN_CHECKER` to the absolute
path of the trusted executable built in `lean/.lake/build/bin/netx-check`.
Use `NETX_CADICAL` and `NETX_YOSYS` to override the tool locations. The tool paths, environment, Python installation
and executable must be controlled by the verifier. Never run code from a
certificate supplier. The process limits below provide resource management,
not a sandbox for hostile programs.

Each command accepts `--top` and `--candidate-top` (both default to `top`).
The verifier supplies both sources and both tops on every replay. The result
is JSON. A proof command exits zero only for `proved`. Generation may return
`refuted` with a concrete input assignment after checking a differing output
on the joint graph. Unknowns include a failed cut without an output mismatch,
malformed evidence, rejected inputs, insufficient resources and tool errors.
Replay never derives a refutation from bad evidence. Generation will not
overwrite an existing file.

## Writing a plan

Use `netx tcb describe original.v recovered.v` to inspect the actual bit
mapping and the joint AND graph. Named bit indices are offsets from the LSB,
including for ascending and nonzero-based declarations. Scalars use the bare
name. Node 0 is false, inputs have IDs 1 through n and the first gate has ID
n+1. Literal 2i is node i and 2i+1 is its negation. Output pairs list the
original literal followed by the candidate literal.

By default, the generator tries bounded polynomial elimination on eligible
single-word designs and groups scalar outputs by small sets of controls.
`--direct` requests a single SAT miter. With `--plan steps.json` an external
program may instead propose the following kind of list, using bit names and
literal IDs from the actual design.

```json
[
  {"cuts": [[10, 18]]},
  {"outputs": ["y[0]", "y[1]"], "split": ["sel"]},
  {"outputs": ["done"]}
]
```

A cut proposes an unconditional equality between existing literals. The graph
stays intact. Only prior proved equalities become assumptions. Lean generates
all valuations of the split inputs, including for cuts with a split. Each
output bit must occur exactly once in an ordinary plan. The root theorem checks
coverage even if a producer skips the Python validator. A Python caller can use
`netx.tcb.run("prove", original, candidate, proof, plan=steps)` with Path
objects. A separate `run("check", original, candidate, proof)` reconstructs
the instance without executing the search heuristics.

An optional last step `{"algebra": [extra, multiples]}` closes the complete
output vector algebraically. Extra ANDs are append-only pairs of literals.
Each multiple is `[reference, [node_ids, integer_coefficient]]`. An even
reference 2i selects the gate equation fanin product minus node i (reference
zero selects minus node zero). An odd reference 2j+1 selects right minus left
of equality j in the preceding steps, starting at zero. A multiple scales
that equation by its coefficient and the product of its Boolean nodes.
Lean adds these terms to the original minus candidate bit vector weighted
by powers of two. It normalizes Boolean monomials and requires every
coefficient to vanish modulo 2 raised to the total number of output bits.
This rule covers the entire interface even when the SAT steps cover only
internal carries. Pure algebraic certificates may have zero LRAT queries.

## What the proof covers

* [Recovery.lean](NetX/Recovery.lean) defines two-state AIG evaluation, the
  mismatch CNF, exhaustive splits and ordered composition. A differing
  evaluation gives a satisfying assignment. Each contradiction uses Lean's
  standard `LRAT.check_sound` against a reconstructed CNF.
* [Algebra.lean](NetX/Algebra.lean) checks the polynomial identity using gate
  equations and established SAT facts. [Extension.lean](NetX/Extension.lean)
  proves that auxiliary gates preserve the original evaluation.
* [Trace.lean](NetX/Trace.lean) supplies transitivity with an identical middle
  function and induction for state machines. The checked one-step specialization
  uses a shared initial state, state/input encoding and next-state/output decoder.
  General relations require initialization, preservation and observation proofs.
  The CLI rejects state. Clocked RTL extraction, reset binding, masks and
  invariant discovery are outside its current scope.

The Lean theorems start at the joint graph. The source claim additionally
trusts NetX's closed RTL checks, primitive normalization on the original,
Yosys elaboration and technology maps, strict AIGER parsing, bit pairing and
serialization, the executable driver, and the native compiler/runtime.
Replay uses fresh lowering without the verification cache. It checks matching
port names, directions, widths, ranges and signedness. Small unsigned products
(up to 32-bit factors and 64-bit result) use a ripple array map in this mode.
This is equivalence under those two-state frontend semantics. It does not
establish correctness of a general Verilog frontend, four-state simulation
or equivalence under external assumptions.

The bundle stores one canonical JSON line with the source and graph binding,
plan and ordered proof sizes and digests, then concatenated LRAT bytes.
No CNF, executable, file paths, cached status or user-selected input domain
is accepted from it. Checksums detect transport errors. Lean determines
validity. Use the matching frontend and checker versions when replaying.

## Operating limits

The standalone CLI caps its address space at 4 GiB. Every subprocess runs in
a separate process group, serially, with a 4 GiB address limit, 256 MiB per
file and a shared deadline. Allow a short grace period for teardown. Budget
the Python host separately when embedding the API. Keep at least 16 GiB of
available RAM and 50 GiB of free space on the worker's filesystems. The
implementation checks these reserves before starting work and between tools.
For a whole-job limit, run in a 4 GiB cgroup and keep jobs serial. Plans allow
up to 256 queries, eight controls per step, a 4 MiB header, 256 MiB of CNF
and 256 MiB of LRAT in total. Memory or time can run out before these limits.
Use smaller obligations or a different plan after an unknown.
