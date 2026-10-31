"""Atomic-operation registry: the single source of truth consumed by the CLI
(netx.api.cli), the MCP server (netx.mcp_server) and the built-in Anthropic
tool-use loop (netx.agent.loop).

Two layers (the hourglass):
  * kernel ops — the ~10 semantic primitives that touch the engine
    (observe / restrict / abstract / verify / rewrite / bind);
  * derived ops — reusable tactics composed *only* from kernel ops
    (netx.api.macros).  They add capability, not semantics.
Every op is tagged `kind` so the boundary is explicit.
"""

from __future__ import annotations

import inspect

from . import macros
from .session import OpError, Session, MAX_PROOF_TIMEOUT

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
    "state": ("state", {"offset": "int", "limit": "int"}, []),
    "define": ("define", {"name": "str", "bits": "strs"}, ["name", "bits"]),
    "cone": ("cone", {"word": "str", "depth": "int", "max_terms": "int"}, ["word"]),
    "focus": ("focus", {"targets": "strs", "cuts": "strs"}, []),
    "state_map": ("state_map", {"assign": "dict", "path": "str"}, ["assign"]),
    "check_candidate": ("check_candidate", {"candidate": "str", "timeout": "num", "state_map": "str"}, []),
    "group": ("group", {"name": "str", "words": "strs"}, ["name", "words"]),
    "replace": ("replace", {"name": "str", "bits": "strs", "expr": "str", "signed": "strs",
                            "abc_timeout": "num"}, ["name", "bits", "expr"]),
    "alias_candidates": ("alias_candidates", {"word": "str", "offset": "int", "limit": "int"}, ["word"]),
    "frontier": ("frontier", {"limit": "int", "max_gates": "int"}, []),
    "locate": ("locate", {"expr": "str", "width": "int", "signed": "strs", "patterns": "int", "limit": "int"},
               ["expr", "width"]),
    "retract": ("retract", {"names": "strs"}, ["names"]),
}

# semantic role of each kernel op (for the paper's taxonomy)
_ROLE = {
    "overview": "inspect", "status": "inspect",
    "simulate": "observe", "sim_signature": "observe",
    "rewrite": "abstract", "extract": "abstract", "interpolate": "abstract",
    "fit_linear": "abstract", "fit_comparator": "abstract",
    "search_predicate": "abstract", "search": "abstract",
    "try_expr": "verify", "check": "verify",
    "commit": "bind", "uncommit": "bind",
    "simplify_expr": "rewrite", "egraph": "rewrite",
    "state": "inspect", "cone": "inspect", "define": "bind", "focus": "restrict",
    "state_map": "bind", "check_candidate": "verify",
    "group": "bind", "replace": "bind", "frontier": "inspect", "locate": "inspect", "alias_candidates": "inspect", "retract": "bind",
}

# derived ops: name -> (macro function, {arg: schema-key}, required args)
_MACROS: dict[str, tuple] = {
    "probe_shifted_quadratic": (macros.probe_shifted_quadratic,
                              {"po":"str","names":"strs","fixed":"dict","signed":"strs",
                               "max_shift":"int","coefficient_bound":"int","n_check":"int","max_probes":"int"},["po"]),
    "probe_affine": (macros.probe_affine,
                     {"po": "str", "fixed": "dict", "words": "strs",
                      "signed": "bool", "carry": "bool", "n_check": "int"},
                     ["po"]),
    "relevant_controls": (macros.relevant_controls,
                          {"po": "str", "fixed": "dict"}, ["po"]),
    "decompile": (macros.decompile,
                  {"po": "str", "ctrls": "strs", "words": "strs",
                   "signed": "bool", "carry": "bool", "max_ctrls": "int",
                   "n_screen": "int"}, ["po"]),
    "residual": (macros.residual,
                 {"po": "str", "expr": "str", "n": "int", "signed": "strs"},
                 ["po", "expr"]),
}


def _doc_method(method: str) -> str:
    d = inspect.getdoc(getattr(Session, method)) or ""
    return " ".join(d.split())


def _doc_fn(fn) -> str:
    d = inspect.getdoc(fn) or ""
    return " ".join(d.split())


def op_schemas() -> list[dict]:
    """Anthropic/MCP-style tool descriptors for every op, kernel + derived."""
    out = []
    for name, (method, args, req) in _DEFS.items():
        props = {a: dict(_S[k]) for a, k in args.items()}
        if "abc_timeout" in props:
            props["abc_timeout"].update(exclusiveMinimum=0, maximum=MAX_PROOF_TIMEOUT,
                description="Per-backend proof seconds; the enclosing call and case deadlines still apply.")
        out.append({"name": name, "kind": "kernel", "role": _ROLE[name],
                    "description": _doc_method(method),
                    "input_schema": {"type": "object", "properties": props,
                                     "required": req}})
    for name, (fn, args, req) in _MACROS.items():
        props = {a: dict(_S[k]) for a, k in args.items()}
        if "abc_timeout" in props:
            props["abc_timeout"].update(exclusiveMinimum=0, maximum=MAX_PROOF_TIMEOUT,
                description="Per-backend proof seconds; the enclosing call and case deadlines still apply.")
        out.append({"name": name, "kind": "derived", "role": "compose",
                    "description": _doc_fn(fn),
                    "input_schema": {"type": "object", "properties": props,
                                     "required": req}})
    return out


OPS = {name: method for name, (method, _a, _r) in _DEFS.items()}
OPS.update({name: name for name in _MACROS})


def run_op(session: Session, op: str, args: dict) -> dict:
    if op in _DEFS:
        method, arg_schema, req = _DEFS[op]
        _validate(op, args, arg_schema, req)
        return getattr(session, method)(**args)
    if op in _MACROS:
        fn, arg_schema, req = _MACROS[op]
        _validate(op, args, arg_schema, req)
        return fn(session, **args)
    raise OpError(f"unknown op {op!r}; ops: "
                  f"{sorted(list(_DEFS) + list(_MACROS))}")


def _validate(op: str, args: dict, arg_schema: dict, req: list) -> None:
    if "abc_timeout" in args:
        value = args["abc_timeout"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= MAX_PROOF_TIMEOUT:
            raise OpError(f"abc_timeout must be in (0, {MAX_PROOF_TIMEOUT:g}]")
    bad = set(args) - set(arg_schema)
    if bad:
        raise OpError(f"{op}: unknown args {sorted(bad)}; "
                      f"accepted: {sorted(arg_schema)}")
    missing = [a for a in req if a not in args]
    if missing:
        raise OpError(f"{op}: missing required args {missing}")
