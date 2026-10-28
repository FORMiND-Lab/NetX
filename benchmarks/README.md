# Benchmark data

- `cases.py`, `gen.py`: the original PoC's small circuit definitions and generator.
- `paper_ref.py`, `paper_targets.py`: evaluator-side paper comparison metadata.
- `dataset/`: the existing reproducible RTL/reference implementation dataset builder.

Run `.venv/bin/python -m benchmarks.dataset --help` for dataset preparation.
PoC recovery accepts supported structural Verilog and combinational AIGER files.
The previously prepared anonymous real-design inputs remain under
`results/poc-real-20260924/inputs/`; reference RTL and labels remain evaluator-only.

IR-specific normalization and fixture preparation are retained in the backup
branch `codex/ir-before-poc-20260929`. Generated runs belong under `results/`.

## Investigation framework fixtures

This branch imports `eco@34922ec3838e28597444eab2401c90a47ec0996e` fixtures:

- `iccad22/testcase/test01..test30`: 30 structural circuit inputs. Only
  `top_primitive.v` is given to recovery, never an evaluator reference expression.
- `iccad21/test01..test14`: public/hidden contest inputs as retained in NetX,
  including G1, R1 and R2. See their original README for problem provenance.
- `eco/iccad2017/unit1` and `unit4`: two test fixtures, not the complete 20-unit suite.
- Other `eco/` folders: small synthetic regression fixtures.

Run `python -m benchmarks.framework --help` for the bounded investigation runner.
It does not count release/testcase duplicates twice. Historical paper metadata
is evaluator-only and is not supplied to the application or the agent.
The import commit is the immediate data provenance; a contest submission should
also check these files against the official distribution and scorer version.
