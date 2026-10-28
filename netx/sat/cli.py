"""Agent-callable interface to the SAT symbolic infrastructure.

These are task-neutral symbolic queries over gate-level netlists — the same
primitives the ECO and extraction layers compose, exposed directly so an agent
(or a human) can drive them:

    python -m netx.sat.cli equivalent   <a.v> <b.v>
    python -m netx.sat.cli diff-outputs <a.v> <b.v>
    python -m netx.sat.cli diff-bits    <a.v> <b.v>

JSON out.  Higher-level, task-specific flows (functional ECO, resynthesis over
a chosen support) live in netx.eco.cli.
"""

from __future__ import annotations

import argparse
import json
import sys

from ..circuit.verilog import parse_verilog_file
from . import equiv


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="netx.sat.cli")
    ap.add_argument("op", choices=["equivalent", "diff-outputs", "diff-bits"])
    ap.add_argument("a")
    ap.add_argument("b")
    ns = ap.parse_args(argv)
    a, b = parse_verilog_file(ns.a), parse_verilog_file(ns.b)
    if ns.op == "equivalent":
        out = {"equivalent": equiv.equivalent(a, b)}
    elif ns.op == "diff-outputs":
        out = {"differing_outputs": equiv.differing_outputs(a, b)}
    else:
        out = {"differing_bits": [{"word": nm, "bit": i}
                                  for (nm, i, _ba, _bb) in equiv.differing_bits(a, b)]}
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
