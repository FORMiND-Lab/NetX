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
