# NetX research conventions

These rules apply to every agent and every task, including long-running work, resumed sessions, and delegated subtasks.

## Research direction

Target: a DAC submission on LLM-driven gate-level netlist reverse engineering.

Decided:

- Netlist reverse engineering is treated as spec-to-RTL generation in which the spec is the gate-level netlist: the model must write RTL that is formally equivalent to it. The IR between the netlist and the model is the central research object.
- `netx/` is the PoC tool layer and an engineering baseline, not yet a contribution. That an LLM can recover circuits with it is largely attributable to the strength of the model (GPT-6), so a claim must show what NetX itself adds.
- Build NetX's own system by drawing on LLM software reverse engineering, LLM netlist reverse engineering, and circuit semantic representation work (references below).
- Evaluate several LLMs with and without NetX, measuring recovery success, wall time, and tokens. Demonstrate downstream tasks built on the recovered result, such as verification and ECO.
- Earlier Codex long-horizon studies produced no decisive conclusion. Their retained reports are under `results/`, raw data is outside the repository in `../netx-archive-20261012/`, and code history is on `ir-before-cleanup-20261012`. Learn from them; do not resume them by default.

Working hypotheses (not yet validated; test before building on them):

- An IR is justified by what it changes for the model: what the model no longer has to read, infer, or re-derive. Persisting session state alone was already tried and showed no significant gain (`docs/research/`).
- Lift deterministic structure (word grouping, arithmetic, comparison, multiplexing) into locally checked word-level IR nodes and leave the unexplained residual to the model. Counterexamples and proof state should point at IR nodes, not only at whole outputs, so that checks can compose.
- Attribute gains with an LLM + generic tools (shell, Yosys/ABC, simulator) baseline under the same budget, so improvements are not merely tool access. Guard against memorized open-source designs with anonymized and held-out variants.

Process: state the hypothesis and the smallest experiment that can refute it before implementing; stop or change direction when a pilot does not support it. Do not build recording, accounting, or report infrastructure beyond what the current experiment needs.

References (verify claims against the source before citing; verified netlist-RE metadata is in `docs/research/literature.jsonl`):

- CktFormalizer: Autoformalization of Natural Language into Circuit Representations (Xiong et al., arXiv 2605.07782). CktLean is a typed hardware representation embedded in Lean that compiles to SystemVerilog; a persistent REPL returns type-checking and proof-state feedback to an agent for generation, repair, optimization, and source-level equivalence proofs. Relevant as a typed IR with explicit proof-state feedback.
- REA, Reverse Engineer Anything (open-source tool, `github.com/morluto/rea`; no paper). One MCP server over Ghidra/IDA/Hopper and runtime tools for software reverse engineering whose results carry evidence, limitations, and unknowns. Relevant as an agent-facing reverse-engineering interface. Same-named forks distribute installers; use only the upstream repository.
- Netlist and word-level recovery: WolFEx (ICCAD'23), WordRev (HOST'13), DANA (TCHES'20), ReBERT (DATE'25), Gate-Breaker (IPCCC'25, LLM netlist-to-RTL), Hierarchical Boundary Recovery (DAC'26 author manuscript).

## Working toward a goal

- Before starting a goal, state in the conversation (not in a file) the one metric that defines progress, the stop condition, and the budget (wall time, number of candidates or runs). Report progress only in that metric.
- Do not change success criteria, experimental protocol, budgets, or limits on your own. Propose the change and wait for the user. Do not change a verifier, checker, or judge while runs that depend on it are in flight; rerun the affected cases instead of patching their records.
- Before scaling a screen or experiment, run one positive and one negative control: a case expected to meet the criterion and one expected not to. If the controls do not behave as expected, fix the method before collecting more data.
- Stop and report when the metric has not moved after the pilot or after about two hours of work. Give the evidence and a proposed change of direction; do not keep widening the source pool, adding per-sample fixes, or building infrastructure to keep going.
- Spend at most two targeted repair attempts on any single sample, design, or tool problem, then record a one-line reason and move on. Do not bootstrap toolchains (extracting packaged binaries, building SDKs or simulators from source, installing system libraries) without asking the user.

## Code and design

- Prefer the smallest clear implementation that solves the current problem. Use descriptive names, direct control flow, explicit data flow, and focused functions and modules.
- Follow existing project patterns and reuse existing code before adding abstractions or dependencies. Introduce a shared abstraction only for concrete reuse or a clear simplification.
- Do not add speculative extension points, generic frameworks, unnecessary configuration, or compatibility layers without a current requirement.
- Remove superseded code, unused imports, and dead branches within the changed scope. Do not keep commented-out implementations or alternate copies of the same solution.
- Explain semantic decisions, assumptions, and non-obvious constraints in comments; do not narrate obvious code.
- Keep design-specific adaptations (source lists, parameters, test fixtures) in that design's recipe or fixture file, not as special-case branches in shared code. Change shared code only for behavior used by at least two designs.
- When a sample, design, or approach is abandoned, delete the code that existed only for it.

## Version control and working files

- Commit to `ir` only code that a kept result depends on or that the user asked for, one commit per verified milestone, with the full test suite passing. Do exploratory and per-attempt work on a separate branch or worktree and squash it when it succeeds; when it fails, discard it instead of merging it.
- Do not commit fixes for individual experiment attempts, probes, protocol variants that were not adopted, or result files.
- Use Git branches, commits, and worktrees to maintain alternative implementations and recover earlier versions. Do not create version-suffixed source files, backup copies, or source snapshots inside experiment outputs.
- Do not create custom manifests, task ledgers, progress snapshots, or code-version registries as routine workflow artifacts. Keep intermediate data in memory or temporary storage when possible.
- Add a persistent intermediate file only when a concrete tool, expensive computation recovery, or experiment reproducibility requires it. Keep it minimal and avoid duplicating information already available in Git or existing outputs. Standard build and dependency files required by the project are allowed.
- Keep one authoritative copy of each result or report; reference it instead of copying it into multiple directories. Do not add summary files that merely restate other artifacts.
- Parallel agents may own disjoint modules. Only the coordinating agent commits shared work. Delegation does not justify separate bookkeeping files or duplicate artifacts per agent.

## Directory and task hygiene

- Keep `netx/` for MCP composition and reusable components; put experiment/report code in `exp/` and dataset preparation in `benchmarks/`.
- Use the existing `tests/`, `results/`, and `exp/` directories. Do not introduce parallel `test/`, `result/`, or ad hoc experiment trees for the same purpose.
- Keep `tests/` for maintained behavioral tests and necessary fixtures. Extend existing tests where appropriate; do not accumulate scratch probes, tests that merely mirror the implementation, or a new test file for every development attempt.
- Keep `exp/` (create it when an experiment needs maintained code) for experiment and report code behind a single CLI entry point. Keep run outputs, logs, temporary scripts, and alternate code versions out of this directory.
- Put generated runs under `results/`, grouped by experiment or run. Retain only the inputs or input references, outputs, and evidence needed to interpret, reproduce, or continue the work. Avoid redundant exports and repeated reports.
- Inline or scratch scripts (heredocs, files in `/tmp` or the scratchpad) may only read and inspect. Everything written under `results/`, and every reported number, must come from the maintained `exp/` or `benchmarks/` CLI at a committed revision. Never hand-edit or patch result records such as episode, build, or evaluation JSON; fix the code and regenerate them.
- Keep each run directory under 2 GB. When a case is decided, keep only its input reference, candidates, verdict, counterexamples, timings, and the log of the deciding failure (truncated to 1 MB); delete solver work directories, intermediate graphs, and logs of passing checks.
- Add a test only for maintained behavior that can regress. Do not add tests for one-off experiment fixes, single samples, or abandoned approaches.
- Use temporary storage for disposable probes and intermediates. Remove files created by the task once they are no longer needed and are known to be disposable; no cleanup manifest is required. Preserve user files, unrelated runs, and evidence still needed for reproduction or evaluation. If ownership or necessity is unclear, leave the file in place.
- Check code and directory hygiene at each stable milestone and before handing off or finishing. For long-running or resumed tasks, reuse existing artifacts and prune disposable files incrementally; do not defer all cleanup to the end or create new bookkeeping layers because the task is long.

## Scientific correctness and reproducibility

- Keep recovery inputs separate from reference RTL, labels, provenance, and evaluation data.
- `unknown`, timeouts, and simulation agreement are not equivalence proofs.
- When time is measured, do not tell the model the cutoff; models pace their work to a stated deadline.
- Decide acceptance (equivalence, abstraction) with criteria frozen before the run and applied by the maintained checker. The agent running an experiment must not write acceptance evidence for its own runs by hand; cases the checker cannot decide go to the user.
- Preserve explicit widths, signed operations, scope, and evidence for every semantic claim.
- Keep experiment inputs, candidate outputs, counterexamples, and timings reproducible with the minimum necessary evidence. Record the relevant Git revision, tool versions, invocation, parameters, and seeds in an existing run output or report when needed; avoid separate version histories or exhaustive environment dumps. Use a commit for code that must be reproducible, since a revision alone does not identify uncommitted changes.
- Simplicity and cleanup must not erase scientific evidence or weaken semantic checks. Retain required provenance and evaluation data while avoiding redundant records.
