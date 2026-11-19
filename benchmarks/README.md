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
The fixed ECO portfolio can include sparse shared-material search.

```sh
python -m benchmarks.framework --suite eco2021 --profile contest-time \
  --eco-strategy material-portfolio --out results/eco-material
```

Every case tries
frontier copy, sparse shared material, and bitwise synthesis in that order.
The middle stage has at most 100 seconds within the same case deadline. It
searches for up to four rectified sites, two original imports and no binary
roots, with a source cost cap of two. The application stages and checks each
candidate before the runner ranks it. Compare with `--eco-strategy portfolio`
on the same inputs and toolchain.

`--eco-strategy sparse-portfolio` also tries factored raw-PI sharing between
frontier copy and shared material. It can choose constants and the phase of
up to two original input bits at multiple sites, with up to 45 seconds. The
following 75-second stage tries pairs of rectified input bits with up to
three-leaf Boolean functions. A 60-second stage then tries whole-word input
permutations or phase changes with small output corrections. The next stage
enumerates a narrow control word and looks for shared phase changes inside
the original circuit. After the earlier strategies, two bounded searches
try up to four direct old-driver imports or two imports and one binary root.
Each has a source cost cap of four and a stage limit of 100 seconds. The
runner skips either stage once it has a verified patch costing four or less.
When the best proved patch still costs more than seven, a final 30-second
stage searches for up to three edits at original inverters and buffers. It
uses public inputs and the unary gates' original fanins as imports. The
same stage is available for cases with no proved patch yet.
Each proposal uses the same staging, full-output proof and actual cost audit.
