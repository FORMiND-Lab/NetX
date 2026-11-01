# Internal ECO proposals with shared imports

`propose_care_joint` reads original G1/R2 and proposes actual scalar patches.
It shares the application, CLI and stdio MCP interfaces. There is no incumbent
patch, case-name dispatch, stored solution function or reference-patch lookup
in the runtime. Public development inputs and post-hoc structural diagnosis of
frozen reference patches informed this research; this is not blind evaluation.

The discovery path first asks at most32 original-output difference queries,
round-robin across public words, with at most8 distinct witnesses. Each query
has a native conflict budget (default50,000); each SAT model must replay on the
original graphs before inclusion. Solver objects are closed even if replay
fails. Unknown is not UNSAT. Per-bit UNSAT and finite sampling are not raw-source
or IR admission. `seed_checks=0` is an explicit seed-disabled control.

Directed/random assignments plus distinct replayed witnesses supply packed
simulation. Zero/one interventions propose required values at an internal
signal for a whole output, output word or individual output bit. Constants,
copies and complements matching these partial care conditions are hypotheses.
Strict original descendants are excluded as stable sources for these matches.
An old target driver remains separate from its new value; old PI imports read
the original raw input. Paired interventions simulate all four cut values.
`pair_mode=partial` also tries word/bit scopes; `all` restricts them to all
outputs. Up to four physical alternatives per stable sampled signature and
eight plans per scope are retained. Matches do not prove a complete repair.

Local care is a discovery heuristic, not a safe exclusion rule for all useful
functions. Several modified sites can share few imported wires even when no
individual site repairs an output alone. The default unary fallback therefore
offers copies/complements from immediate/two-level original fanins, original
PIs and16 signals ranked by fanout within sampled failing-output cones. Common
uncomplemented imports receive early finite-library priority. Strict original
descendants are excluded for this fallback too. At most64 distinct fallback
sources per target (or the smaller `support_cap`) are offered; constants are
additional options. `unary_fallback=false` is an explicit library ablation.
Finite priorities can omit a valid or cheaper function and do not prove its
absence. The older cut/NPN/word methods remain separately selectable.

The shared DAG library counts the exact union of imported wires, unique
constants and material gates. The number of modified points is separately
bounded; four copies from two imported wires can cost two. Native bounded
all-output CEGIS coordinates selected functions, checks actual graph cycles and
replays counterexamples on the emitted patch. Unknown/interrupted cost queries
do not establish a sampled lower bound. A finite-library lower bound does not
establish global optimality. Existing structural cut discovery keeps its
original priority order and seed policy when no internal discovery callback is
provided.

Defaults:120 seconds,512 target/source caps,256 initial patterns,16 modified
points, cost16,256 learner iterations and4 returned candidates. Limits inherited
from the shared engine include8192 options,512 library targets,64 old options
per target,32,768 material nodes and2,000,000 CNF clauses. Original graphs are
limited to20,000 gates,4096 PIs and100,000 nets; this discovery method also limits
public outputs to128 bits and stored descendant entries to2,000,000. Pair
discovery stops after50,000 eligible pairs,4096 trace plans or35 percent of the
whole budget, retaining its accumulated library so CEGIS still has time to run.
Cooperative checks and native conflict limits complement the application's
owned process deadline. An early stop can miss an improvement.

```json
{"operation":"propose_care_joint","arguments":{"budget_s":120,"target_cap":512,"support_cap":512,"patterns":256,"max_targets":16,"max_cost":16},"timeout":150}
```

Results remain `candidate`/`unknown`, `proof_admission=false` and
`whole_artifact_proved=false`. The operation does not stage a patch or change
the saved solution. Explicitly select one `/candidates/<index>/patch_v`, stage
its exact bytes using `propose_patch`, then invoke `combine` for complete graph
and independent raw G1/R2 verification. Old proposal evidence stays unchanged
even if later verification succeeds.

Large proposal delivery views expose a bounded candidate index with exact SHA,
cost, unadmitted status and an `inspect_evidence` pointer. Full traces and source
artifacts remain in immutable evidence. The index is not a proof, does not
select a candidate automatically, and does not upgrade parsed-graph facts or
stage any state. Other proof/result shapes keep their existing presentation.
