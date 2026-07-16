# NetX

Programming neuro-symbolic interaction with gate-level netlists.

NetX is a library of **symbolic primitives and atomic netlist operations**
(simulation, truncated polynomial rewriting, interpolation, linear /
comparator fitting, predicate search, e-graph minimization, CEC) exposed as
JSON ops on a session; **strategy lives in an agent loop above it** — the
built-in Anthropic tool-use loop, any MCP client, or a shell-driven agent.
See `docs/agentic-architecture.md`.

Phase 1 (word-level function extraction, WolFEx ICCAD'23 reproduction and
head-to-head) is retained under `netx/flow` as fixed reference pipelines.
See `docs/motivation.md` and `docs/phase1-wolfex.md`.

## Layout

```
netx/api       Session + atomic op registry, expression text syntax, CLI
netx/mcp_server.py  MCP wrapper over the op registry (stdio)
netx/agent     strategy playbook + Anthropic tool-use loop
netx/circuit   netlist DAG, contest Verilog + AIGER parsers, bit-parallel sim
netx/poly      multilinear pseudo-Boolean polynomials, backward rewriting
               (mod-2^l coefficient correction), EXTRACT-WORD (X^k, 2^X, X==k)
netx/expr      word-level AST: eval, contest cost model, RTL emit, simplify,
               egglog equality saturation + shared-cost ILP extraction
netx/regress   SR (enumerative, CEGIS), LCF (incl. mod-2^k solve), exact
               word interpolation
netx/verify    CEC: sim refutation + yosys/abc cec with cex parsing
netx/flow      wolfex.py (reproduction), netxflow.py (PoC), runner.py (CLI)
benchmarks/    generator (AST ground truth -> yosys+abc -> AIG) + real cases
```

## Agentic quickstart

```bash
# 1. shell / sub-agent driving (stateful session in a directory)
python -m netx.api.cli -s /tmp/s ops                     # list atomic ops
python -m netx.api.cli -s /tmp/s load <netlist.v|.aig>
python -m netx.api.cli -s /tmp/s rewrite '{"po":"out1","k":8}'
python -m netx.api.cli -s /tmp/s extract '{"po":"out1","k":8}'
python -m netx.api.cli -s /tmp/s commit  '{"po":"out1","expr":"(in2 - 2) - in1"}'
python -m netx.api.cli -s /tmp/s status

# 2. MCP server (for Claude Code / any MCP client)
claude mcp add netx -- python -m netx.mcp_server

# 3. built-in agent loop (needs ANTHROPIC_API_KEY)
python -m netx.agent.loop benchmarks/iccad22/testcase/test17/top_primitive.v
```

Branches: `main` = shared infra, `wolfex-repro` = paper reproduction,
`poc` = NetX flow + head-to-head comparison.

## Quickstart

Requires yosys (+ yosys-abc) and Python 3.10+ with numpy.

```bash
python -m benchmarks.gen                 # synthesize benchmark AIGs
bash benchmarks/fetch_real.sh            # real ICCAD'22 example circuits
python -m netx.flow.runner --flow wolfex # run the reproduction flow
python -m netx.flow.runner --flow netx   # run the NetX PoC flow
python scripts/compare.py results/wolfex_*.json results/netx_*.json
python -m pytest tests/ -q
```
