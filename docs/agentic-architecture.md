# NetX agentic architecture

Phase-1 delivered two *fixed pipelines* (`netx/flow/wolfex.py`,
`netx/flow/netxflow.py`): route ordering, signed-view enumeration, Shannon
splitting and CEGIS refinement are all hard-coded Python control flow.  That
reproduces WolFEx, but it is not the NetX programming model.  This document
describes the rearchitecture: **NetX is a library of symbolic primitives and
atomic netlist operations; strategy lives in an agent loop above it.**

```
            ┌──────────────────────────────────────────────┐
            │  Agent loop (strategy)                       │
            │  · Anthropic tool-use loop  netx/agent/loop  │
            │  · any MCP client           netx/mcp_server  │
            │  · shell agent / human      netx/api/cli     │
            └───────────────▲──────────────────────────────┘
                            │ JSON ops, text expressions
            ┌───────────────┴──────────────────────────────┐
            │  netx/api  — Session + atomic op registry    │
            │  inspect   overview, simulate, sim_signature │
            │  symbolic  rewrite, extract, interpolate,    │
            │            fit_linear, fit_comparator,       │
            │            search_predicate, search          │
            │  e-graph   egraph (egglog saturation + ILP), │
            │            simplify_expr                     │
            │  verify    try_expr, check (CEC + cex bank), │
            │            commit / uncommit, status         │
            └───────────────▲──────────────────────────────┘
                            │
            ┌───────────────┴──────────────────────────────┐
            │  netx/{circuit,poly,expr,regress,verify}     │
            │  (unchanged phase-1 machinery)               │
            └──────────────────────────────────────────────┘
```

## Design decisions

**Stateful session, stateless-looking ops.**  A `Session`
(netx/api/session.py) owns the netlist, a persistent *sample bank*, the
truncated-polynomial cache and the pool of committed PO expressions.  Ops
take and return JSON; expressions cross the boundary as text
(netx/api/exprparse.py round-trips `expr.ast.to_string`).

**Counterexamples are ambient, not plumbed.**  `check()` adds every cex
(plus jittered neighbors) to the bank; all later fits and searches sample
from the bank.  The agent's CEGIS loop is therefore literally
"check → re-run the same fit": no cex bookkeeping in the strategy layer.
On test17 this converges `search_predicate` from `out1 > -792460` over
`out1 > 0`, `out1 > 3` to the true `out1 > 7` in three cex rounds.

**Committed POs are first-class variables.**  `commit(po, expr)` verifies
(CEC) and registers the word; later `search_predicate`/`search`/`try_expr`
calls can reference it (`out2 = out1 > 7`, cost 1).  `uncommit` inlines a
dropped definition into its users, keeping the pool sound.

**Decomposition is an agent move, not an engine.**  Every fit/search/extract
accepts `fixed={word: value}` (Shannon cofactor); `sim_signature` provides
cofactor de-duplication.  The fixed pipelines' recursive skeleton becomes:
agent picks a control, compares signatures, solves cofactors, combines with
`c ? E1 : E0`, screens with `try_expr`.

**e-graph as a local op.**  `egraph()` runs egglog equality saturation +
shared-cost ILP extraction either over the committed pool (state-updating)
or over caller-supplied expressions (pure).  `simplify_expr` is the cheap
rule-based sibling.

**One registry, three transports.**  `netx/api/ops.py` holds op schemas;
the CLI (pickled session per directory, `log.jsonl` trajectory), the MCP
server (`claude mcp add netx -- python -m netx.mcp_server`) and the
built-in Anthropic loop (`python -m netx.agent.loop <netlist>`) are thin
adapters over `run_op`.  The strategy prompt lives in
`netx/agent/playbook.py` and is shared verbatim by all drivers.

## Core improvement made along the way

`regress/lcf.py` gained `_solve_mod2k` (bitwise Hensel lifting over GF(2)
eliminations): linear/quadratic fitting now works when samples are only
correct modulo `2^k` — previously both `word_interpolate` and `lcf_fit`
required wrap-free sampling and silently failed on narrow words (e.g. the
4-bit test01), which the pipelines masked by routing those cases through
polynomial rewriting.  The atomic ops surface such gaps immediately: an
agent that calls `fit_linear` on a 4-bit adder deserves an answer.

## Why this can beat the fixed pipelines

* The pipelines enumerate signed views and split variables by fixed
  heuristics with per-PO timeouts; an agent reads `simulate` output and
  *decides* (e.g. `out_signed` hints, constant cofactors), spending budget
  only where structure demands it.
* New tactics need no engine changes: they are prompt-level (playbook)
  or one new atomic op.
* Trajectories (`log.jsonl`, `agent/loop.py` output) are auditable data
  for the ASPLOS story: which op sequences solve which structures.

## Verified so far

* Unit tests: `tests/test_api.py` (parser, registry, ops, error surfaces).
* CLI end-to-end on test01 (rewrite→extract→try→commit, cost 2 = ground
  truth) and test17 predicate CEGIS convergence.
* MCP layer: 18 tools listed and callable (load → fit_linear round-trip).
* Sub-agent-driven full solve: see `docs/agentic-poc-results.md`.
