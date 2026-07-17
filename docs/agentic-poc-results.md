# Agentic PoC results

Claude agents (no access to netlist sources or the fixed pipelines) drove
the atomic-op CLI (`netx.api.cli`) end-to-end.  Trajectories are the
`log.jsonl` files the CLI writes; every `commit` ran a full CEC inside the
op (or required a verdict this session's own `check` recorded), so agent
claims are machine-checked, not self-reported.

**Headline: the agent loop solved ALL FOUR cases (test24, test26,
test27, test28) that neither the WolFEx paper (W-d and W-t) nor our fixed
pipelines solve — total coverage 30/30 vs the paper's 26/30 — and matched
the pipeline's best cost on test17 (7, vs paper W-d 10).**

## test17 — parity check against the fixed pipeline

Setup: 938 gates, `in1:31 in2:32 in3:32`, six POs (two 33-bit words + four
1-bit compares).  Baseline `WolfexFlow` (this repo): solved, shared cost
**7**, 11.1 s, 10 CEC calls.  Paper W-d cost: 10.

Agent-loop result: **solved, shared cost 7 — parity with the pipeline,
beats paper W-d (10)**.  28 CLI calls, 11 CEC; all six POs `verified`
(abc proof, not presumed).

| PO | expression | cost | how the agent got there |
|----|------------|------|-------------------------|
| out1 | `in2 - (2 + in1)` | 2 | interpolate, first try |
| out4 | `in3 - (2 + in1)` | 2 | interpolate (symmetry twin) |
| out2 | `out1 > 7` | 1 | search_predicate cex-crept (−792460 → 0 → 1 → 6), agent escalated to fit_comparator (`in1 < in2 − 9`), then re-expressed over the committed out1 |
| out3 | `out1 < -4` | 1 | fit_comparator → re-expression |
| out5 | `out4 > 7` | 1 | proposed directly from in2↔in3 symmetry, try_expr → commit |
| out6 | `out4 < -4` | 1 | same |

egraph() shared the `(2 + in1)` subterm (shared cost 8 → 7).  Two
strategy behaviors no fixed pipeline has: *escalating* from a creeping
CEGIS loop to the exact boundary search after three counterexamples, and
*transferring* solutions across the in2↔in3 symmetry without any search.

## test28 — beyond the pipelines

test28 is unsolved by the WolFEx paper (W-d **and** W-t) and by both fixed
pipelines in this repo: 8 538 gates, twelve 11-bit inputs, six 1-bit POs,
each supported by two disjoint input triples.  Truncated rewriting does not
apply (1-bit POs), the linear comparator boundary search and the
enumerative predicate search both fail — the underlying triple function is
nonlinear.

Agent-loop result: **solved — all six POs, shared cost 29** (40 op calls
total).  Neither the paper nor the pipelines solve this case.

The discovery, entirely through ops: hypothesis screening with `try_expr`
(linear sums, `a*b+c`, products — all rejected) led to sum-of-squares,
which fit 600, then 5 000 samples with zero mismatches:

| PO | expression | note |
|----|------------|------|
| out1 | `in2² + in3² + in4²  <  in5² + in6² + in7²` | found by hypothesis screening |
| out2 | `in1² + in2² + in3²  <  in6² + in7² + in8²` | instantiated by triple mapping |
| out3 | `in6² + in7² + in8²  >  in9² + in10² + in11²` | reversed direction (screen showed ~100% mismatch on `<`) |
| out4 | `in2² + in3² + in4²  <  in10² + in11² + in12²` | |
| out5 | `in5² + in6² + in7²  >  in10² + in11² + in12²` | reversed |
| out6 | `in1² + in2² + in3²  <  in9² + in10² + in11²` | |

Each PO compares squared Euclidean norms of two 3-vectors of 11-bit
words — a structure categorically outside the pipelines' search space
(nonlinear in every word; no truncated-rewrite route for 1-bit POs; the
comparator boundary search assumes linear forms).  Strictness of each
inequality was pinned with Pythagorean-triple boundary probes
(`{3,4,0}` vs `{5,0,0}` and `{6,8,0}` vs `{10,0,1}` — an agent move no
enumerative search would make).  Verification: every PO passed ~21 000
simulation patterns (random + corner) with zero mismatches inside
`check`; abc times out proving multiplier equivalence, so all six are
`presumed` — the same bounded-CEC policy WolFEx and the contest use.

Division of labor: a Claude sub-agent did the hard discovery (form,
directions, strictness, 20 ops) and stalled before committing; the outer
agent resumed from the session's recorded state (`log.jsonl` +
recorded check verdicts) and finished mechanically — direction mapping,
boundary confirmation, five check+commit rounds, egraph.  The pickled
session made the handoff free: *the workspace, not the agent, holds the
knowledge.*

## test24 — second unsolved-by-everyone case cracked

15 245 gates, 61×16-bit inputs + 1-bit `in62`; out1 29-bit, out2 17-bit.
Unsolved by the paper (timeout) and by the pipelines (SR refuses >10
multi-bit words; quadratic LCF would need a ~2000² exact solve; PR blows
up).  Solved at shared cost **90** (209 ops):

- **out1** = a 61-tap symmetric FIR filter: the sub-agent read all 61
  coefficients with directed one-hot probes (`vectors` mode), noticed the
  symmetric pairing, and committed
  `6(in1+in2) + 9(in3+in4) + … + 373(in53+in54) + 378·in55 − 16(in56+in57)
  + 16(in58+in59) + 16(in60+in61)` (signed views on all 61 words).
- **out2** = `(mod2k(out1, 29) >> 12) + in62` (cost 2 via PO reuse): the
  outer agent resumed after the sub-agent hit a session limit, and pinned
  the relation empirically — shared input vectors fed to both POs showed
  out2 ≡ (out1's 29-bit circuit value >> 12) + in62 on 64/64 probes, after
  scale probes had revealed the >>12 (378·256≫12 = 23) and wrap diagnosis
  ruled out every accumulator-width model.  5 120-sample screen: zero
  mismatches; bounded CEC `presumed`.

A DSP block, in other words: FIR accumulate at full precision, then a
truncating 12-bit downshift with a rounding bit.  Neither PO is reachable
by any fixed-pipeline route.

## test26 — third unsolved-by-everyone case cracked

16 098 gates, 33 mixed-width words.  Solved at shared cost **64** (230 ops
across two sub-agent rounds; the second round resumed the same session).

- **out1** = `in4 + ((in3*(in1-in2)) >> 7)` (signed, cost 4) — a
  fixed-point MAC.
- **out2** = `out1 + in5 · Σ_lanes (inA · wrap16(inB + ((inC−inD)·in9 >> 7))) >> 8`
  over the five (9,13,5,5)-bit lanes — a five-channel gated MAC array with
  16-bit intermediate wraps (`x − 65536·(x>>16)`), reusing out1 and the
  shared `in9` scale.  Zero mismatches on 3 750-sample screens; bounded
  CEC `presumed`.  The sub-agent even uncommitted its first working form
  to swap in a cheaper factoring (113 → 83 expression cost, 64 shared).

## test27 — fourth and final unsolved case cracked (30/30)

3 160 gates, 42 words, ~24 one-bit controls driving a deep mux nest over a
13-bit datapath — the exact structure that defeats enumerative search.
Solved at shared cost **560** after egraph (849 before; 2 247 ops).

Method — *probe-table decompilation*, a new tactic invented mid-campaign:
1. control-relevance scan (signature diffs) split 12 relevant controls for
   out2 / 14 for out1 from don't-cares;
2. per-control-assignment directed probes (offset + one-hot + top-bit sign
   probes + carry stress probes + joint-carry probes), 57 k vectors for
   out2 and staged sweeps for out1, read every cofactor's exact linear
   form, per-word signedness, and 9-bit-pair carry corrections;
3. a recursive builder compressed the assignment→form table into a nested
   `?:` tree (36 leaf forms for out2, 75+ for out1), splitting on the
   control that minimizes child diversity;
4. a lazy leaf-patch CEGIS loop re-probed any leaf a counterexample fell
   into (catching a modifier×carry interaction and — memorably — a
   double-negative bug in the emitter caught by dissecting one cex).
out2 = base sum `in1+in39+in13+in24` with per-control term swaps (a
priority chain in5>in6>in7>in8>in10>in11), arithmetic modifiers
(in9 override `in39-2`, in37/in38 doubling), and 9-bit carry wraps.
Screens: 0/5120 both POs; bounded CEC `presumed`.

## Mechanisms exercised

- cex-ambient CEGIS: `check` feeds counterexamples into the shared sample
  bank; the agent's refinement loop is "check, then re-run the same fit".
  Observed convergence on test17/out2: `out1 > -792460` → `out1 > 0` →
  `out1 > 3` → `out1 > 7` (equiv) in three cex rounds.
- committed-PO reuse: 1-bit POs re-expressed over solved word POs at cost 1.
- narrow-word fitting via `_solve_mod2k` (new): `fit_linear` solves 4-bit
  test01 directly; both fixed flows previously masked this gap via the PR
  route.
