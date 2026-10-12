# PoC replacement of the IR branch — 2026-09-29

The user requested replacing every NetX component, including the agent, with the
PoC code and rewriting the first commit of `ir`.

The complete 35-file `netx/` tree is copied byte-for-byte from the previously
verified PoC snapshot at `d6eca65f7b1910184e9d77e2d6a5d6ac303f4758`.
`docs/provenance/poc.json` binds those files. No nested Git metadata is copied.
The native MCP server, operation registry, session, expression optimizer,
verification code, fixed flows, playbook and agent loop all come from PoC.
The replacement does not fix or reinterpret known PoC semantic limitations.

The active experiment entry point now delegates to these components. Generic
recording and evaluator code stays under `exp/`, including the additional-tool
policy, typed cost export and original-versus-recovered cost reporting.
MCP v1 and the PoC e-graph dependencies are recorded in `pyproject.toml`/`uv.lock`.
The dataset builder and all existing data/research artifacts are retained.
IR-only controllers, diagnostic scripts, preparation code and tests are removed
from the active tree; they remain recoverable through the backup branch.

The original branch was created from `af4dcae`, with first IR commit `f5a5eb9`.
Its previous head `c04c3e2` is retained as `codex/ir-before-poc-20260929`.
The replacement is committed as one new child of `af4dcae`, replacing the IR-only
history in the local `ir` reference. Existing research worktrees and remote refs
are not rewritten. No force-push is part of this operation.

Migration inventories and validation outputs are kept in
`results/poc-migration-20260929/`. Historical measurements retain their original
source hashes and do not become new measurements of the replacement.

Validation: 89 tests passed; one offline OR1200 integration test was skipped
because `OR1200_ROOT` was not set. The native MCP server completed load,
simulation and commit; the original agent loop was exercised with a mocked
provider. No paid LLM recovery run was launched. All 35 NetX files match the PoC
snapshot, and replaying the existing cost report still gives 2934 across the
30 accepted real-design cases. Historical artifact hashes are unchanged.
