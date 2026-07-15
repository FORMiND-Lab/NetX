"""Generate optimized gate-level benchmarks from the case specs.

RTL (from netx AST) -> yosys synth + abc optimization -> AIGER with symbols.
Run:  python -m benchmarks.gen [outdir]
"""

from __future__ import annotations

import os
import subprocess
import sys

from netx.expr.ast import expr_to_verilog

from .cases import CASES, Case

YOSYS = os.environ.get("NETX_YOSYS", "yosys")


class _W:
    def __init__(self, name: str, width: int):
        self.name, self.width = name, width


def generate(case: Case, outdir: str) -> str:
    os.makedirs(outdir, exist_ok=True)
    vpath = os.path.join(outdir, case.name + "_rtl.v")
    apath = os.path.join(outdir, case.name + ".aig")
    words = [_W(n, w) for n, w in case.inputs]
    with open(vpath, "w") as f:
        f.write(expr_to_verilog("top", words, case.outputs, case.signed_inputs))
    script = (f"read_verilog {vpath}; hierarchy -top top; proc; flatten; "
              f"opt; techmap; opt; abc; opt_clean; aigmap; opt_clean; "
              f"write_aiger -symbols {apath}")
    subprocess.run([YOSYS, "-q", "-p", script], check=True, capture_output=True,
                   text=True, timeout=600)
    return apath


def main() -> None:
    outdir = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(__file__), "gen")
    for c in CASES:
        path = generate(c, outdir)
        from netx.circuit.aiger import parse_aiger
        nl = parse_aiger(path)
        print(f"{c.name}: true_cost={c.true_cost} -> {nl.stats()}")


if __name__ == "__main__":
    main()
