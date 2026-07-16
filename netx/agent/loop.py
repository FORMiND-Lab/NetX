"""Built-in agent loop: an Anthropic tool-use loop over the NetX ops.

    python -m netx.agent.loop <netlist> [--model claude-sonnet-5]
                              [--max-turns 60] [--out result.json]

Needs ANTHROPIC_API_KEY.  The same solving loop can instead be driven by
any MCP client (netx.mcp_server) or a shell agent (netx.api.cli); this
module is the self-contained option.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

from ..api.ops import op_schemas, run_op
from ..api.session import OpError, Session
from .playbook import PLAYBOOK

DONE_TOOL = {
    "name": "finish",
    "description": "Call when every PO is committed (or provably stuck). "
                   "Summarize what was solved and any POs left unsolved.",
    "input_schema": {"type": "object", "properties": {
        "summary": {"type": "string"}}, "required": ["summary"]},
}


def solve(path: str, model: str = "claude-sonnet-5", max_turns: int = 60,
          seed: int = 0, verbose: bool = True) -> dict:
    import anthropic
    client = anthropic.Anthropic()
    sess = Session(path, seed=seed)
    tools = op_schemas() + [DONE_TOOL]
    messages: list[dict] = [{
        "role": "user",
        "content": (f"Netlist loaded. Overview:\n"
                    f"{json.dumps(sess.overview(), indent=1)}\n\n"
                    f"Solve every PO, commit results, then egraph() and "
                    f"finish().")}]
    t0 = time.time()
    trajectory: list[dict] = []
    done = None
    for turn in range(max_turns):
        resp = client.messages.create(
            model=model, max_tokens=4096, system=PLAYBOOK,
            tools=tools, messages=messages)
        messages.append({"role": "assistant", "content": resp.content})
        calls = [b for b in resp.content if b.type == "tool_use"]
        if not calls:
            messages.append({"role": "user", "content":
                             "Continue: call ops, or finish()."})
            continue
        results = []
        for c in calls:
            if c.name == "finish":
                done = c.input.get("summary", "")
                results.append({"type": "tool_result", "tool_use_id": c.id,
                                "content": "ok"})
                continue
            try:
                out = run_op(sess, c.name, dict(c.input))
            except OpError as e:
                out = {"error": str(e)}
            trajectory.append({"turn": turn, "op": c.name,
                               "args": dict(c.input),
                               "ok": "error" not in out})
            if verbose:
                print(f"[{turn}] {c.name}({json.dumps(c.input)}) -> "
                      f"{json.dumps(out, default=str)[:200]}", flush=True)
            results.append({"type": "tool_result", "tool_use_id": c.id,
                            "content": json.dumps(out, default=str)})
        messages.append({"role": "user", "content": results})
        if done is not None:
            break
    final = sess.status()
    return {"case": final["case"], "status": final, "summary": done,
            "n_ops": len(trajectory), "trajectory": trajectory,
            "seconds": round(time.time() - t0, 1)}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("netlist")
    ap.add_argument("--model", default="claude-sonnet-5")
    ap.add_argument("--max-turns", type=int, default=60)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", default=None)
    ns = ap.parse_args()
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY not set; use netx.api.cli or "
              "netx.mcp_server with an external agent instead",
              file=sys.stderr)
        return 2
    res = solve(ns.netlist, model=ns.model, max_turns=ns.max_turns,
                seed=ns.seed)
    if ns.out:
        with open(ns.out, "w") as f:
            json.dump(res, f, indent=1, default=str)
    st = res["status"]
    print(f"{st['case']}: all_solved={st['all_solved']} "
          f"shared_cost={st['shared_cost']} ops={res['n_ops']} "
          f"{res['seconds']}s")
    return 0 if st["all_solved"] else 1


if __name__ == "__main__":
    sys.exit(main())
