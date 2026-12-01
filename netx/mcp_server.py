"""DEPRECATED legacy in-memory MCP server exposing only basic atomic ops.

Prefer the full production NetX MCP server (`netx-mcp` / `python -m netx.server.mcp`),
which provides durable sessions, `audit_rtl_cost`, `check_rtl` (with `sim_only`,
declarative `cuts`/`split`/`bridge` strategies, fault localization, and timeout
telemetry), `check_rtl_rewrite`, `recover_rtl`, `export_artifact`, and ECO tools:

    netx setup-agent --agent claude --install   # or codex / dsh / generic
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
    start a fresh extraction session.  A netlist with cells.v and
    contract.json beside it loads as its arbitrary-state step view.
    Returns the netlist overview."""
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


_PY_TYPES = {"string": str, "integer": int, "number": float, "boolean": bool, "object": dict}


def _annotation(schema: dict):
    if schema["type"] == "array":
        return list[_PY_TYPES[schema["items"]["type"]]]
    return _PY_TYPES[schema["type"]]


def _register() -> None:
    """One MCP tool per registry op, schema taken from the registry."""
    for spec in op_schemas():
        name = spec["name"]
        props = spec["input_schema"]["properties"]
        req = spec["input_schema"]["required"]

        def make(op_name: str, arg_schemas: dict, required: list[str]):
            def tool_fn(**kwargs):
                return _run(op_name, kwargs)
            # FastMCP derives the advertised schema and its argument
            # validation from the signature, so it carries the registry types;
            # untyped parameters let clients send "12" or "a b" for 12 or [a, b].
            import inspect
            params = [
                inspect.Parameter(a, inspect.Parameter.KEYWORD_ONLY,
                                  default=inspect.Parameter.empty if a in required else None,
                                  annotation=_annotation(s) if a in required else _annotation(s) | None)
                for a, s in arg_schemas.items()]
            tool_fn.__signature__ = inspect.Signature(params)
            tool_fn.__name__ = op_name
            return tool_fn

        fn = make(name, props, req)
        mcp.add_tool(fn, name=name, description=spec["description"])


_register()


if __name__ == "__main__":
    mcp.run()
