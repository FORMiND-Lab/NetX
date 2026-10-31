# Evaluation path isolation correction

The previous NetX GPT runner used `<trial-output>/agent-cwd` and
`<trial-output>/workspace`. Output directories carried labels such as
`reverse-test09-mixed-r1`. The client working-directory context and normal
`overview`/proof diagnostics could expose that identifier. Disabling shell,
project documents and other services did not hide these result paths.

A fixed retained-response audit scanned completed trajectories from ce277 ECO,
abda reverse, be0 reverse, b187 ECO, focused-view and batch-view experiments.
It found the exact full trial-directory label in MCP text in respectively
39/42, 42/42, 37/37, 19/19, 8/8 and 3/3 completed trials at that cutoff.
The same scan found 0/41 Agent-only hits. Zero hits do not establish complete
anonymity: the scan does not reconstruct every client-context field or exclude
recognition of a public circuit. The three ce277 no-hit rows include missing
artifact/infrastructure outcomes, not successful blinded trials.

These observations invalidate the *strictly anonymous* description of exposed
model runs, not their independently checked functional artifacts. Preserve all
original trajectories, failures, costs and usage; label the identity asymmetry
as a comparison confound. Do not overwrite old manifests or retrofit the fix
into running frozen experiments. The exact audit, input hashes and event-line
references are delivered in the versioned `history-audit.json` evidence.

New `gpt_agent` runs create an independent random temporary runtime root. Both
the client's working directory and the target-bound MCP workspace live there,
outside the labeled report directory. After client termination the unchanged
SQLite ledger/state is archived to the report's `workspace/`; evidence paths
and hashes are not rewritten. On an exceptional path, a live client is stopped
before cleanup. If archiving fails, the original runtime remains available.
The manifest records the runtime layout and paths. This removes this explicit
path-label channel, not all possible recognition of public benchmarks.

Tests execute a fake client through the actual harness, check that labeled
ancestor paths do not reach its cwd or retained target evidence, verify the
archived content-addressed records, and exercise client/archival failures.
Model performance must be re-evaluated under the corrected layout before
claiming a blinded comparison. Neither the path fix nor passing tests proves
SOTA or token/runtime superiority.
