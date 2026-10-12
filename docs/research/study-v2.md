# Second protocol study

This is a development study, preregistered after the first smoke batch and before
the following episodes. It tests candidate references, the shared verification
portfolio, and a fairer polynomial component baseline. Results from the original
`9132ca9` protocol remain separate. Neither version establishes a ranking over
all recovery methods or a minutes-versus-hours advantage.

## Frozen conditions

- Every recovery episode: 300 seconds online, including startup, parsing, IR,
  LLM and tools; independent final proof budget: 300 seconds.
- Fresh model context per episode, current configured model/reasoning recorded
  in every fingerprint, no source labels or evaluator feedback available.
- At most two recovery workers concurrently. All IRs share low-level tools,
  references, symbolic actions and the Z3/ABC verifier.
- Final proof candidates share the remaining budget equally in submission
  order. Both the LLM and symbolic paths use the same scheduler.
- A timeout or sample match is not proof. Functional equivalence and expression
  size are separate measurements. Missing token counters are unknown.

## Execution order

1. One reference/verification integration pilot, `s03/word`, excluded from
   comparisons.
2. Repeat the simple-circuit comparison: `s01`, `s03`, `s06` × raw/word/relation/
   egraph × three fresh repetitions = 36 episodes; structured feedback, fixed
   policy. These cover arithmetic, control and arbitrary-state register cuts.
   The first smoke study already exposed their different representation costs;
   this is replication on development data, not held-out selection.
3. CEX challenges `c01`–`c03`: relation representation, adaptive policy,
   none/plain/structured feedback. First run one repetition of each combination
   (9 episodes) to establish whether CEX is exercised. Repeat this matrix twice
   only if the protocol is valid and CEX is actually exercised; otherwise report
   the inadequate contrast and revise the development experiment separately.
4. Real-data development probes: the anonymous CVE2, CVDP GF and Gemmini
   implementations, raw/fixed versus relation/adaptive, one fresh episode per
   condition (6 episodes). They span wider arithmetic, GF arithmetic, and
   control-dependent arithmetic. This comparison changes representation and
   scheduling together and cannot attribute differences to either alone.
5. Run the polynomial-prefix component baseline on the same selected smoke,
   CEX and real cases with the same 300-second recovery/proof budgets.

Keep results in separate subdirectories per matrix, feedback mode and version.
Failures stay in denominators. Do not silently repeat a failed episode; repeat
indices and new fingerprints identify every new attempt.

## Measures and next decision

Record first independently screened and first proved candidate submission time,
online/proof time, tool time, reported tokens, proposal/CEX counts, expanded BV
operator count, distinct subexpressions and operator/gate ratio. Report per-case
values before pooled medians. Three repetitions only characterize initial
variability; they do not support population-level significance claims.

Use CEX logs to distinguish a corrected width/sign/control hypothesis from
mere resubmission. Use real-case failure traces to choose the next IR extension.
The current relation graph only has input/output word vertices; the word DAG's
structural groups are not revised by CEX. Scoped intermediate relations and
proof composition therefore remain explicit research gaps.

A 24-hour symbolic run is permitted for at most two frozen cases only after a
bounded run demonstrates an actual time bottleneck in recovery. A missing
grammar rule, term cap, memory limit or proof timeout is not such evidence.
