"""Public verification helper: only the supplied netlist and candidate are read.

Runs the same screen pipeline as the evaluator (engines, falsification lanes,
state mapping), with the netlist as the original instead of hidden RTL.
"""

import argparse
import json
from pathlib import Path

from formal import screen_rtl
from storage import prune_verification
from submit import submit


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("candidate", type=Path, nargs="?", default=Path("candidate.sv"))
    parser.add_argument("directory", type=Path, nargs="?", default=Path("check"))
    parser.add_argument("--timeout", type=float, default=60, help="seconds for the whole check, at most 300")
    parser.add_argument("--state-map", type=Path, help="proposed netlist->candidate named_state_map.json")
    args = parser.parse_args()
    if not 0 < args.timeout <= 300:
        parser.error("--timeout must be in (0, 300]")
    contract = json.loads(Path("contract.json").read_text())
    print(json.dumps({"submission": submit(args.candidate)}), flush=True)
    state_map = json.loads(args.state_map.read_text()) if args.state_map else None
    args.directory.mkdir(parents=True, exist_ok=True)
    # Optimization can leave don't-care aliases. The checker must prove all
    # outputs for every independent choice of those bits; none are zero-filled.
    # The netlist side is the same for every call, so its model is cached.
    result = screen_rtl(Path("netlist.v"), args.candidate, contract=contract, timeout=args.timeout,
                        original_top="original", cells=Path("cells.v"), named_state_map=state_map,
                        original_cache=Path("/tmp/netx-check-cache"), bijection_seconds=args.timeout / 2,
                        counterexample=args.directory / "counterexample",
                        failure_log=args.directory / "verification.log")
    (args.directory / "result.json").write_text(json.dumps(result, indent=2))
    # A user may choose a directory containing their own inputs. Only prune a
    # separate proof directory; the helper must never remove a source file.
    inputs = (args.candidate, Path('netlist.v'), Path('cells.v'), Path('contract.json'))
    if not any(p.resolve().is_relative_to(args.directory.resolve()) for p in inputs):
        prune_verification(args.directory)
    print(json.dumps(result, indent=2))
