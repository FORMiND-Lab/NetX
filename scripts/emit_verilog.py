"""Emit contest-deliverable word-level Verilog for solved cases.

Two sources:
  --session DIR ...   agentic Session pickles (state.pkl) -> one top.v each
  --results DIR       runner per-case JSON (pipeline flows have no recorded
                      input signed views, so JSON alone is NOT sufficient;
                      pipeline cases should be emitted by the runner's
                      --emit-verilog flag instead)

    python scripts/emit_verilog.py --session /path/agent24 --out artifacts/verilog/test24.v
"""

from __future__ import annotations

import argparse
import os
import pickle
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from netx.expr.ast import expr_to_verilog, to_string  # noqa: E402
from netx.flow.wolfex import _substitute_po_vars  # noqa: E402


def emit_session(pkl_dir: str, out_path: str) -> None:
    with open(os.path.join(pkl_dir, "state.pkl"), "rb") as f:
        sess = pickle.load(f)
    assert sess.solved, f"nothing solved in {pkl_dir}"
    po_w = {w.name: w.width for w in sess.nl.out_words}
    missing = set(po_w) - set(sess.solved)
    assert not missing, f"unsolved POs {missing} in {pkl_dir}"
    solved_map = {po: d["expr"] for po, d in sess.solved.items()}
    out_exprs = {}
    signed_inputs: set[str] = set()
    for po, d in sess.solved.items():
        # PO-reuse references must be inlined down to input words: the
        # emitter only declares $x vectors for inputs (same substitution
        # check_expr verified against)
        e_pi = _substitute_po_vars(d["expr"], solved_map)
        out_exprs[po] = (e_pi, po_w[po], d["signed_out"])
        signed_inputs |= set(d["signed"])
    v = expr_to_verilog("top", sess.nl.in_words, out_exprs, signed_inputs)
    hdr = [f"// case: {sess.path}",
           f"// shared_cost: {sess._shared_cost()}"]
    for po, d in sess.solved.items():
        hdr.append(f"// {po} [{d['status']}] = {to_string(d['expr'])[:200]}")
    with open(out_path, "w") as f:
        f.write("\n".join(hdr) + "\n" + v + "\n")
    print(f"wrote {out_path} ({len(out_exprs)} POs, "
          f"signed inputs: {len(signed_inputs)})")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--session", required=True)
    ap.add_argument("--out", required=True)
    ns = ap.parse_args()
    emit_session(ns.session, ns.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
