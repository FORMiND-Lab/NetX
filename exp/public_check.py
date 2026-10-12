"""Public verification helper: only the supplied netlist and candidate are read."""

import json
from pathlib import Path
import sys

from formal import check_rtl
from storage import prune_verification
from submit import submit


if __name__ == "__main__":
    candidate = Path(sys.argv[1] if len(sys.argv) > 1 else "candidate.sv")
    directory = Path(sys.argv[2] if len(sys.argv) > 2 else "check")
    contract = json.loads(Path("contract.json").read_text())
    print(json.dumps({"submission": submit(candidate)}), flush=True)
    # Optimization can leave don't-care aliases. The checker must prove all
    # outputs for every independent choice of those bits; none are zero-filled.
    result = check_rtl(Path("netlist.v"), candidate, directory,
                       original_top="original", cells=Path("cells.v"),
                       timeout=60, reset_hint=contract["reset"], input_constraints=contract.get("input_constraints"),
                       allow_undef=True)
    # A user may choose a directory containing their own inputs. Only prune a
    # separate proof directory; the helper must never remove a source file.
    inputs = (candidate, Path('netlist.v'), Path('cells.v'), Path('contract.json'))
    if not any(p.resolve().is_relative_to(directory.resolve()) for p in inputs):
        prune_verification(directory)
    print(json.dumps(result, indent=2))
