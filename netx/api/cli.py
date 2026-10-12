"""Shell interface to the atomic-op registry, with a pickled session.

    python -m netx.api.cli ops                       # list ops + schemas
    python -m netx.api.cli -s DIR load <netlist>     # start a session
    python -m netx.api.cli -s DIR <op> ['<json-args>']

Every invocation loads DIR/state.pkl, applies one op, saves it back and
prints the JSON result — so any process that can run a shell (an LLM agent,
a Makefile, a human) can drive a full extraction interactively.
"""

from __future__ import annotations

import argparse
import json
import os
import pickle
import sys

from .ops import op_schemas, run_op
from .session import OpError, Session


def _state_path(d: str) -> str:
    return os.path.join(d, "state.pkl")


def _log(d: str, entry: dict) -> None:
    import time
    entry["t"] = round(time.time(), 2)
    with open(os.path.join(d, "log.jsonl"), "a") as f:
        f.write(json.dumps(entry) + "\n")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="netx.api.cli")
    ap.add_argument("-s", "--session", default=".netx-session",
                    help="session directory (default .netx-session)")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("op", help="'ops', 'load', or an operation name")
    ap.add_argument("args", nargs="?", default="{}",
                    help="netlist path for 'load'; else a JSON object")
    ns = ap.parse_args(argv)

    if ns.op == "ops":
        print(json.dumps(op_schemas(), indent=1))
        return 0

    sp = _state_path(ns.session)
    if ns.op == "load":
        os.makedirs(ns.session, exist_ok=True)
        sess = Session(ns.args, seed=ns.seed)
        with open(sp, "wb") as f:
            pickle.dump(sess, f)
        print(json.dumps(sess.overview(), indent=1))
        return 0

    if not os.path.exists(sp):
        print(json.dumps({"error": f"no session at {ns.session}; "
                                   f"run 'load <netlist>' first"}))
        return 1
    with open(sp, "rb") as f:
        sess = pickle.load(f)
    try:
        args = json.loads(ns.args)
        if not isinstance(args, dict):
            raise ValueError("args must be a JSON object")
    except ValueError as e:
        print(json.dumps({"error": f"bad JSON args: {e}"}))
        return 1
    try:
        res = run_op(sess, ns.op, args)
    except OpError as e:
        _log(ns.session, {"op": ns.op, "args": args, "error": str(e)})
        print(json.dumps({"error": str(e)}))
        return 1
    with open(sp, "wb") as f:
        pickle.dump(sess, f)
    _log(ns.session, {"op": ns.op, "args": args,
                      "ok": res.get("ok", "error" not in res)
                      if isinstance(res, dict) else True})
    print(json.dumps(res, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
