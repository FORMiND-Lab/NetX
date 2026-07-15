# NetX

Programming neuro-symbolic interaction with gate-level netlists.
Phase 1: word-level function extraction from optimized gate-level arithmetic
circuits — a reproduction of WolFEx (ICCAD'23) and a decomposition-first
NetX flow that beats it. See `docs/motivation.md` and `docs/phase1-wolfex.md`.

## Layout

```
netx/circuit   netlist DAG, contest Verilog + AIGER parsers, bit-parallel sim
netx/poly      multilinear pseudo-Boolean polynomials, backward rewriting
               (mod-2^l coefficient correction), EXTRACT-WORD (X^k, 2^X, X==k)
netx/expr      word-level AST: eval, contest cost model, RTL emit, simplify
netx/regress   SR (enumerative, CEGIS), LCF, exact word interpolation
netx/verify    CEC: sim refutation + yosys/abc cec with cex parsing
netx/flow      wolfex.py (reproduction), netxflow.py (PoC), runner.py (CLI)
benchmarks/    generator (AST ground truth -> yosys+abc -> AIG) + real cases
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
