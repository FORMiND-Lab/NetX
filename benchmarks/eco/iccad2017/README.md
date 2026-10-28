# ICCAD-2017 CAD Contest Problem A (resource-aware patch generation)

Full 20-unit suite: github.com/ispras/hdl-benchmarks `iccad-2017/`.
Each unit is `F.v` (implementation, with undriven **target** nets `t_*` to
patch), `G.v` (golden spec), `weight.txt` (per-signal resource weight; the
patch cost is the weight sum of the distinct **base** signals a patch reads).
`unit1/` and `unit4/` are vendored here for the tests/PoC; point
`scripts/eco_2017.py` at a local clone for the rest.
