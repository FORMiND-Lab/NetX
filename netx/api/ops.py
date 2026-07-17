"""Atomic-operation registry: one JSON schema per Session method.

The registry is the single source of truth consumed by the CLI
(netx.api.cli), the MCP server (netx.mcp_server) and the built-in
Anthropic tool-use loop (netx.agent.loop).
"""

from __future__ import annotations

import inspect

from .session import OpError, Session

_S = {"str": {"type": "string"}, "int": {"type": "integer"},
      "num": {"type": "number"}, "bool": {"type": "boolean"},
      "dict": {"type": "object"},
      "strs": {"type": "array", "items": {"type": "string"}},
      "dicts": {"type": "array", "items": {"type": "object"}}}

# op name -> (method name, {arg: schema-key}, required args)
_DEFS: dict[str, tuple[str, dict[str, str], list[str]]] = {
    "overview": ("overview", {}, []),
    "status": ("status", {}, []),
    "simulate": ("simulate", {"po": "str", "n": "int", "fixed": "dict",
                              "small_bits": "int", "seed": "int",
                              "signed": "strs", "vectors": "dicts"}, ["po"]),
    "sim_signature": ("sim_signature", {"po": "str", "fixed": "dict",
                                        "n": "int"}, ["po"]),
    "rewrite": ("rewrite", {"po": "str", "k": "int", "budget": "int"},
                ["po"]),
    "extract": ("extract", {"po": "str", "k": "int", "fixed": "dict",
                            "names": "strs"}, ["po", "k"]),
    "interpolate": ("interpolate", {"po": "str", "names": "strs",
                                    "fixed": "dict", "signed": "strs"},
                    ["po"]),
    "fit_linear": ("fit_linear", {"po": "str", "fixed": "dict",
                                  "signed": "strs", "ctrl_deg": "int"},
                   ["po"]),
    "fit_comparator": ("fit_comparator", {"po": "str", "fixed": "dict",
                                          "signed": "strs"}, ["po"]),
    "search_predicate": ("search_predicate",
                         {"po": "str", "fixed": "dict", "signed": "strs",
                          "timeout": "num", "use_solved": "bool"}, ["po"]),
    "search": ("search", {"po": "str", "fixed": "dict", "signed": "strs",
                          "timeout": "num", "use_solved": "bool"}, ["po"]),
    "try_expr": ("try_expr", {"po": "str", "expr": "str", "n": "int",
                              "signed": "strs", "fixed": "dict"},
                 ["po", "expr"]),
    "check": ("check", {"po": "str", "expr": "str", "signed": "strs",
                        "abc_timeout": "num"}, ["po", "expr"]),
    "commit": ("commit", {"po": "str", "expr": "str", "signed": "strs",
                          "status": "str", "abc_timeout": "num"},
               ["po", "expr"]),
    "uncommit": ("uncommit", {"po": "str"}, ["po"]),
    "simplify_expr": ("simplify_expr", {"expr": "str"}, ["expr"]),
    "egraph": ("egraph", {"exprs": "dict"}, []),
}


def _doc(method: str) -> str:
    d = inspect.getdoc(getattr(Session, method)) or ""
    return " ".join(d.split())


def op_schemas() -> list[dict]:
    """Anthropic/MCP-style tool descriptors for every operation."""
    out = []
    for name, (method, args, req) in _DEFS.items():
        props = {a: dict(_S[k]) for a, k in args.items()}
        out.append({"name": name, "description": _doc(method),
                    "input_schema": {"type": "object", "properties": props,
                                     "required": req}})
    return out


OPS = {name: method for name, (method, _a, _r) in _DEFS.items()}


def run_op(session: Session, op: str, args: dict) -> dict:
    if op not in _DEFS:
        raise OpError(f"unknown op {op!r}; ops: {sorted(_DEFS)}")
    method, arg_schema, req = _DEFS[op]
    bad = set(args) - set(arg_schema)
    if bad:
        raise OpError(f"{op}: unknown args {sorted(bad)}; "
                      f"accepted: {sorted(arg_schema)}")
    missing = [a for a in req if a not in args]
    if missing:
        raise OpError(f"{op}: missing required args {missing}")
    return getattr(session, method)(**args)
