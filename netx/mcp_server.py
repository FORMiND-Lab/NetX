"""MCP (Model Context Protocol) server exposing the NetX atomic ops.

Run over stdio:  python -m netx.mcp_server
Claude Code registration:
    claude mcp add netx -- python -m netx.mcp_server

One session at a time; `load` (re)initializes it.  Tool semantics are
identical to netx.api.cli — same registry, same JSON payloads.
"""

from __future__ import annotations

import json
from typing import Any

from mcp.server.fastmcp import FastMCP

from .api.ops import op_schemas, run_op
from .api.session import OpError, Session

mcp = FastMCP("netx")
_state: dict[str, Session | None] = {"session": None}


@mcp.tool()
def load(path: str, seed: int = 0) -> str:
    """Load a gate-level netlist (.v structural or .aig with word spec) and
    start a fresh extraction session.  Returns the netlist overview."""
    _state["session"] = Session(path, seed=seed)
    return json.dumps(_state["session"].overview(), indent=1)


def _run(op: str, args: dict[str, Any]) -> str:
    sess = _state["session"]
    if sess is None:
        return json.dumps({"error": "no netlist loaded; call load() first"})
    try:
        args = {k: v for k, v in args.items() if v is not None}
        return json.dumps(run_op(sess, op, args), indent=1, default=str)
    except OpError as e:
        return json.dumps({"error": str(e)})


def _register() -> None:
    """One MCP tool per registry op, schema taken from the registry."""
    for spec in op_schemas():
        name = spec["name"]
        props = spec["input_schema"]["properties"]
        req = spec["input_schema"]["required"]

        def make(op_name: str, arg_names: list[str], required: list[str]):
            def tool_fn(**kwargs):
                return _run(op_name, kwargs)
            # FastMCP derives schemas from signatures: synthesize one
            import inspect
            params = [
                inspect.Parameter(a, inspect.Parameter.KEYWORD_ONLY,
                                  default=inspect.Parameter.empty
                                  if a in required else None)
                for a in arg_names]
            tool_fn.__signature__ = inspect.Signature(params)
            tool_fn.__name__ = op_name
            return tool_fn

        fn = make(name, list(props), req)
        mcp.add_tool(fn, name=name, description=spec["description"])


_register()


if __name__ == "__main__":
    mcp.run()
