"""Strategy playbook injected into whichever agent drives the NetX ops.

Kept as data (not code): the playbook is advice, the ops are ground truth.
The same text serves the built-in Anthropic loop, MCP clients, and
shell-driven sub-agents.
"""

PLAYBOOK = """\
# NetX word-level function extraction — agent playbook

Goal: for every output word (PO) of the loaded gate-level netlist, find the
CHEAPEST word-level expression over the input words (and other committed
POs) that matches the circuit, then verify and commit it.  An expression E
matches a PO of width l iff E mod 2^l equals the PO bits for all inputs
(truncation semantics).  Cost: every operator (+ - * << >> compare == != ?:)
costs 1; variables and constants are free; the final score is the *shared*
cost over all POs (common subexpressions count once) — reusing a committed
PO as a variable is free at the point of use.

## Operating rules
- Screen candidates with try_expr (fast simulation) before check (full CEC).
- check() on failure returns a counterexample AND adds it to the sample
  bank: every later fit/search automatically learns from it.  So after a
  cex, simply re-run the fit — do not hand-patch expressions.
- Commit solved POs immediately: later POs may be expressible over them
  (e.g. out2 = out1 > 7 for cost 1), and search_predicate/search use them.
- Solve POs in increasing cone size (overview lists cone_gates).
- After all POs are committed, run egraph() once to jointly minimize the
  shared cost.

## Route selection per PO
Multi-bit PO — in order:
1. rewrite(po, k) + extract(po, k): truncated polynomial rewriting.  Use
   k = min(width, 12) first; on blowup retry k=8..10; if extract fails at
   several k, the PO is not a pure polynomial (mux/compare inside).
   extract with k = full width is exact-by-construction; still check() once
   cheaply (it will pass) before commit.
2. interpolate(po): exact sparse interpolation; works when the PO is a
   polynomial of moderate degree.  Try signed views on failure.
3. fit_linear(po, signed=[...], ctrl_deg=1 or 2): linear/quadratic with
   optional 1-bit guards — handles `sel ? a*b : a+b` shapes.
4. search(po): full symbolic regression incl. nested mux splits.
5. Manual decomposition (the agent's edge): pick a 1-bit or tiny word c
   from the support, compare sim_signature(po, fixed={c:0}) vs {c:1}; if
   the cofactors differ, solve each cofactor with fixed={...} (any route
   above accepts `fixed`) and combine as `c ? E1 : E0`.  Recurse if needed;
   identical signatures mean identical cofactors (share E).

1-bit PO — in order:
1. search_predicate(po): comparisons/equalities over support and committed
   POs; cheapest when a committed PO already carries the value.
2. fit_comparator(po): exact threshold boundary search.
3. search(po): mux-split fallback.

## Signed values
Circuits may interpret words as two's-complement.  If unsigned fits fail,
retry with signed=["w1","w2"] (try all-signed, then subsets; simulate's
out_signed column hints when outputs live near 2^width).  commit records
the signed view for reporting.

## When stuck
- simulate(po, small_bits=4) exposes structure on small values.
- sim_signature under different fixed assignments locates the controls.
- A cex-rich bank changes fit results: after any check cex, re-run fits.
- uncommit(po) + retry if a later reuse would be cheaper.
"""
