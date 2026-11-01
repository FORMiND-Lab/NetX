# NPN cut-guided ECO proposals

`propose_npn` is an explicit ECO2021 candidate operation shared by the application,
CLI and MCP. It reads only the original G1/R2 problem circuits; R1 remains an
authorized problem input. No incumbent patch, case template, prior model output
or stored solution function is used to choose the physical rewires.

The kernel enumerates bounded cuts with at most four independent Boolean
leaves. It computes their exact primitive truth tables, removes inessential
variables, classifies input negation/permutation/output-negation equivalence,
and replays the corresponding mappings. Leaf order is physical bit-ID order,
not source declaration or gate-statement order. Reconvergent leaves are shared,
not duplicated as independent variables. Raw G1/R2 signal matches use shared-PI
SAT checks after simulation proposes them.

A bounded beam pushes these matches from every public output into the original
graphs. It considers originally equal outputs too: a proposed all-fanout change
can invalidate their original equality. Conflicting target assignments are
discarded. Candidate construction can also rewire and reuse another original
gate cone, including initially dead logic, using the same NPN relations. The
`donor_cap` parameter (default8, maximum32) bounds considered donor roots; zero
provides a controlled root-only variant. Original reachability conservatively
excludes donors downstream of the selected root. This restriction can miss a
valid coordinated repair, so it is not an optimality argument.

Old original-driver imports and new patch-output references have distinct
representations. New references must name selected patch outputs. Applying the
actual emitted scalar patch rejects cycles and ambiguous physical names. A
copied R2 cone may stop at a raw-G1 equivalent node only if the selected rewires
cannot change it; original PI old values remain available through the contest's
`_in` rule. Native names, physical bit order, literals and all-fanout application
are retained. Actual source patch cost orders emitted proposals; a cheaper
local plan estimate is only a search heuristic.

The result is always `candidate` or `unknown`, with `proof_admission=false`.
It does not stage a patch or admit any function into the IR. An Agent explicitly
selects one returned `patch_v`, calls `propose_patch`, then `combine`. Full graph
and independent raw-G1/R2 all-output validation remain mandatory. Local NPN or
raw-G1 equivalence alone is never accepted after simultaneous rewiring.

Example arguments to `invoke`:

```json
{"operation":"propose_npn","arguments":{"budget_s":60,"cut_cap":12,"beam":8,"depth":16,"max_candidates":8,"max_pairs":5000,"donor_cap":8},"timeout":90}
```

Graph bounds are20,000 gates,4,096 PI bits and100,000 net IDs. Cut enumeration
has a500,000-work limit per graph, bounded intermediate cuts, and reported
trimming. The plan cache retains at most20,000 entries; phase/expansion caches
are bounded. Pair count, beam width, depth, donor count and wall time bound the
search. An individual SAT anchor query needs the normal owned-worker hard
deadline; cooperative checks alone are not an OS memory/time isolation claim.
Limits or missed beam choices do not establish unrepairability.

This operation implements NPN-guided structural proposals and bounded donor
reuse. It does not reproduce the complete floating-gate pseudo-Boolean match
selection and resynthesis/reiteration flow described in
[Yen-Ju Lee's2024 thesis](https://doi.org/10.6342/NTU202403494). That complete
flow and newer algorithms remain separate comparison requirements. Real case
quality and time must be measured with the same input hashes, complete artifact
proof, actual scoring rules, hardware and whole-case budgets.

## Global coordination of a finite structural library

`propose_npn_joint` collects old-driver copy/complement and constant choices
encountered during the same bounded NPN search. It also offers a revised unary
or binary primitive when all of that primitive's inputs have raw shared-PI
verified original representatives. Constants and repeated supports are reduced
before cost encoding. Missing anchors remain missing; they never become free
inputs. Multi-gate copied functions and new patch-output donor references are
omitted from this first joint library. A new output reference cannot silently
be replaced by its retained old driver.

A CEGIS learner selects at most one option per physical target, under an exact
cost bound for this primitive library. All old gate equations use repaired
fanin values. Patch functions read retained old drivers, whose values can
therefore change when another point is repaired. The verifier shares original
PIs with R2 and checks **every public output**, including initially equal
outputs. It rejects selected combinational cycles before accepting a programmed
SAT result; cycle clauses preserve supersets that could break an original
edge. Every counterexample is replayed on the actual emitted scalar patch
before being added to the learner. A candidate still requires explicit staging
and complete graph plus independent raw-source proof through `combine`.

Defaults are60 seconds,128 selected targets, cost64 and256 learner queries.
Bounds are256 selected targets, cost128,512 queries,512 library targets and8192
library options; truncation is reported. Up to40% of the operation budget
(capped at60 seconds) is allotted to structural discovery. Cost bounds increase
from1. A no-change circuit can yield a redundant valid patch; this operation is
not a zero-cost/no-op optimizer. SAT calls are cooperative, so application owned
workers enforce hard deadlines. Unknown means this finite bounded search did
not return a candidate, not that the ECO problem is impossible.

```json
{"operation":"propose_npn_joint","arguments":{"budget_s":120,"max_targets":128,"max_cost":64,"max_iterations":256},"timeout":150}
```

The unmodified `joint_resubstitution` operation retains its original public
bounds and library. Neither this new operation nor programmed UNSAT changes
proof admission or certifies the complete2024 published flow. Real quality must
be measured with the emitted patch and both full artifact proofs.
