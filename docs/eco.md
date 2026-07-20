# NetX for functional ECO (ICCAD 2021 Problem A)

A second problem on the same infrastructure, to show NetX generalises beyond
word-level function extraction. ICCAD 2021 CAD Contest **Problem A —
"Functional ECO with Behavioral Change Guidance"** (Cadence): given an
implementation netlist and a golden (spec) netlist that differ by a small
functional change, produce a minimal **patch** — added logic spliced at a
target net — so the patched implementation is equivalent to golden. Objective:
minimise patch size (added gates); reusing an existing signal is free.

## The one observation that makes it a "small tuning"

NetX's kernel loop is *observe → abstract → verify*: read a target's I/O
behaviour, synthesise the smallest expression over a signal pool that matches
it, CEC the result. **Functional ECO is the same loop with a different
target definition:**

| function extraction | functional ECO |
|---|---|
| target = a PO of one netlist | target = a net in the implementation |
| function to match = the PO's truth table | function to match = the net's **rectification function** (what value makes the *whole patched circuit* match golden) |
| signal pool = the input words | signal pool = the implementation's **existing internal signals** |
| verify = candidate ≡ PO (CEC) | verify = patched impl ≡ golden (CEC) |

So the reused machinery is: bit-parallel simulation (`netx.circuit.sim`, one
new `forced=` argument to hold a net at a candidate value), the netlist
model, and the yosys/abc CEC (`netx.verify.cec`). The only new module is
`netx/eco/` (~1 file).

## The atomic ECO operations (`netx.eco.EcoSession`)

Mirroring the extraction ops — an agent composes these exactly as it composes
`decompile`/`search`/`commit`:

- **`diff_outputs()`** — which POs differ on the shared stimulus (localise).
- **`rectify(net)`** — force `net` to 0 vs 1, compare the patched impl to
  golden per pattern, and return the target's **onset / offset / don't-care**.
  A net is single-patch-feasible iff no pattern is left unfixable. The
  don't-care set is the ECO tool's freedom to minimise.
- **`candidate_nets(net)`** — every existing impl signal not in `net`'s fanout
  (loop-free reuse pool).
- **`synthesize(net)`** — smallest patch realising the care set, tiered so the
  *cost is the ECO objective*: constant (0 gates) → wire / inverter (reuse an
  existing signal) → one 2-input gate → small SOP over the candidate pool.
- **`verify(patch)`** — splice the patch and CEC the patched netlist against
  golden.

## PoC results (`scripts/eco_run.py`, `benchmarks/eco/`)

Four cases, each an impl/golden pair differing by a small change; every patch
abc-CEC-verified `equiv`:

| case | change | patch found | gates | reuse |
|------|--------|-------------|-------|-------|
| wire_reuse | out should be an already-computed XOR | `f = w` | **0** | pure signal reuse |
| stuck_const | an output is masked to 0 | `g = 0` | **0** | constant tie |
| mux_and | else-branch gains `& d` | `f = w2 or d` | **1** | reuses internal `w2` |
| sop_add | output gains a product term | `f = (c&d) | w1` | **2** | reuses internal `w1` |

The wire/const patches (0 gates) are exactly what an ECO tool aims for —
recognising the fix is already a signal in the circuit. Picking the cheapest
verified patch point is the agent's job (as PO-ordering was in extraction).

## What is deliberately left as hooks

- **Behavioral (RTL) guidance** — the contest ships RTL for both versions; it
  is the natural signal for *choosing* the target net and prioritising
  candidates. The PoC localises from the netlists; wiring RTL diffs into
  `diff_outputs`/`candidate_nets` is the next step.
- **Multi-net patches** — when `rectify` reports infeasible patterns, one net
  can't carry the fix; the agent would split across several patch nets
  (the same Shannon-style decomposition the extraction flow already uses).
- **Contest netlists** — run on `benchmarks/eco/`; the real Problem-A suite
  drops into the same flow (structural Verilog in, patch out).
