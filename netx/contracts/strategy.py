"""Untrusted combinational proof-strategy schema and validation (`netx.proof_strategy.v1`).

Pure contract layer: validates declarative `cuts`, `split`, and `bridge` hints
without importing the strategy executor or solver stack.
"""
from __future__ import annotations

import re

MAX_BRIDGE_STEPS = 64
MAX_RTL_SOURCE_BYTES = 2_000_000
_SAFE_RTL_FUNCTIONS = {"$signed", "$unsigned", "$clog2", "$bits", "$size", "$left", "$right", "$low", "$high"}

_UNSAFE_PRED_RE = re.compile(
    r"(?:`|\b(?:module|endmodule|function|endfunction|task|endtask|always|initial|reg|wire|assign|include)\b|;)"
)
_SYSTEM_CALL_RE = re.compile(r"\$(?!signed\b|unsigned\b)[A-Za-z_]\w*")


def validate_rtl_text(text, max_bytes: int = MAX_RTL_SOURCE_BYTES, *, allow_processes: bool = True) -> None:
    """Validate closed single-unit combinational RTL text (no macros or unsafe system tasks)."""
    if not isinstance(text, str) or not text or len(text.encode()) > max_bytes:
        raise ValueError(f"RTL text must contain1..{max_bytes} UTF-8 bytes")
    tokens = re.findall(
        r'//[^\n]*|/\*.*?\*/|"(?:\\.|[^"\\])*"|\\[^\s]+|`|\$[A-Za-z_][\w$]*|[^/"\\`$]+|.',
        text,
        re.S,
    )
    code = "".join(" " if token.startswith(("//", "/*", '"', "\\")) else token for token in tokens)
    if "`" in code:
        raise ValueError("preprocessor directives/macros are outside closed RTL text")
    if not allow_processes and re.search(
        r"\b(?:initial|final|always|always_comb|always_ff|always_latch)\b", code
    ):
        raise ValueError("procedural constructs are outside scalar-primitive combinational subset")
    for name in re.findall(r"(?<![\w$])\$[A-Za-z_][\w$]*", code):
        if name not in _SAFE_RTL_FUNCTIONS:
            supported = ", ".join(sorted(_SAFE_RTL_FUNCTIONS))
            raise ValueError(f"unsupported system identifier {name} (supported: {supported})")

STRATEGY_SCHEMA = {
    "type": "object",
    "properties": {
        "schema": {"const": "netx.proof_strategy.v1"},
        "cuts": {
            "type": "array",
            "minItems": 1,
            "maxItems": 512,
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "minLength": 1, "maxLength": 256},
                    "candidate_signal": {"type": "string", "minLength": 1, "maxLength": 256},
                    "original_nets": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 512,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    },
                    "inputs": {
                        "type": "array",
                        "maxItems": 256,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    },
                    "spec": {"type": "string", "minLength": 1, "maxLength": 65536},
                    "invariant": {"type": "string", "minLength": 1, "maxLength": 16384},
                    "signed": {
                        "type": "array",
                        "maxItems": 64,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    },
                    "linear_inputs": {
                        "type": "array",
                        "maxItems": 64,
                        "items": {"type": "string", "minLength": 1, "maxLength": 256},
                    },
                    "split": {
                        "type": "object",
                        "properties": {
                            "controls": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 10,
                                "items": {"type": "string", "minLength": 1, "maxLength": 256},
                            },
                            "max_cases": {"type": "integer", "minimum": 2, "maximum": 1024},
                        },
                        "required": ["controls"],
                        "additionalProperties": False,
                    },
                },
                "required": ["candidate_signal"],
                "additionalProperties": False,
            },
        },
        "split": {
            "type": "object",
            "properties": {
                "controls": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 10,
                    "items": {"type": "string", "minLength": 1, "maxLength": 256},
                },
                "max_cases": {"type": "integer", "minimum": 2, "maximum": 1024},
            },
            "required": ["controls"],
            "additionalProperties": False,
        },
        "bridge": {
            "type": "object",
            "properties": {
                "verilog": {"type": "string", "minLength": 1, "maxLength": 2000000},
                "reverse_deltas_b64": {"type": "string", "minLength": 1, "maxLength": 950000},
                "steps": {"type": "integer", "minimum": 1, "maximum": MAX_BRIDGE_STEPS},
                "strategy": {"type": "object"},
            },
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


def validate_predicate_expr(expr_text: str) -> str:
    """Validate a pure combinational Verilog Boolean predicate expression."""
    if not isinstance(expr_text, str):
        raise ValueError("predicate expression must be a string")
    text = expr_text.strip()
    if not 1 <= len(text) <= 16384:
        raise ValueError("predicate expression length must be 1..16384")
    if _UNSAFE_PRED_RE.search(text) or _SYSTEM_CALL_RE.search(text):
        raise ValueError("predicate expression contains disallowed Verilog syntax")
    return text


def validate_strategy(strategy: dict) -> dict:
    """Validate an untrusted `netx.proof_strategy.v1` object."""
    if not isinstance(strategy, dict) or not strategy:
        raise ValueError("strategy must be a non-empty JSON object")
    unknown = set(strategy) - {"schema", "cuts", "split", "bridge"}
    if unknown:
        raise ValueError(f"unsupported strategy keys: {sorted(unknown)}")
    if "schema" in strategy and strategy["schema"] != "netx.proof_strategy.v1":
        raise ValueError(f"unsupported strategy schema: {strategy['schema']!r}")
    keys = {k for k in ("cuts", "split", "bridge") if k in strategy}
    if keys not in ({"cuts"}, {"split"}, {"bridge"}, {"cuts", "split"}):
        raise ValueError(
            "specify cuts, split, bridge, or cuts+split (nest inside bridge.strategy to compose with bridge)"
        )
    if "cuts" in strategy:
        cuts = strategy["cuts"]
        if not isinstance(cuts, list) or not 1 <= len(cuts) <= 512:
            raise ValueError("strategy.cuts must contain 1..512 cut entries")
        seen_names = set()
        for idx, c in enumerate(cuts):
            if not isinstance(c, dict) or not isinstance(c.get("candidate_signal"), str) or not c["candidate_signal"]:
                raise ValueError(f"cut[{idx}] requires non-empty string candidate_signal")
            if "invariant" in c and c["invariant"] is not None:
                validate_predicate_expr(c["invariant"])
            if "linear_inputs" in c and c["linear_inputs"] is not None:
                li = c["linear_inputs"]
                if not isinstance(li, list) or not all(isinstance(x, str) and x for x in li):
                    raise ValueError(f"cut[{idx}].linear_inputs must be a list of non-empty strings")
            if "split" in c and c["split"] is not None:
                csp = c["split"]
                if not isinstance(csp, dict) or not isinstance(csp.get("controls"), list) or not csp["controls"]:
                    raise ValueError(f"cut[{idx}].split requires non-empty controls list")
            nm = c.get("name") or c["candidate_signal"]
            if nm in seen_names:
                raise ValueError(f"duplicate cut name: {nm}")
            seen_names.add(nm)
    if "split" in strategy:
        sp = strategy["split"]
        if not isinstance(sp, dict) or not isinstance(sp.get("controls"), list) or not sp["controls"]:
            raise ValueError("strategy.split requires non-empty controls list")
    if "bridge" in strategy:
        br = strategy["bridge"]
        if not isinstance(br, dict):
            raise ValueError("strategy.bridge must be a JSON object")
        has_v = isinstance(br.get("verilog"), str) and bool(br["verilog"])
        has_d = isinstance(br.get("reverse_deltas_b64"), str) and bool(br["reverse_deltas_b64"])
        if has_v == has_d:
            raise ValueError("strategy.bridge requires exactly one of 'verilog' or 'reverse_deltas_b64'")
        if has_v:
            validate_rtl_text(br["verilog"])
        else:
            if len(br["reverse_deltas_b64"]) > 950_000:
                raise ValueError("strategy.bridge.reverse_deltas_b64 exceeds 950000 bytes")
            steps = br.get("steps")
            if steps is not None and (type(steps) is not int or not 1 <= steps <= MAX_BRIDGE_STEPS):
                raise ValueError(f"strategy.bridge.steps must be 1..{MAX_BRIDGE_STEPS}")
        if "strategy" in br and br["strategy"] is not None:
            validate_strategy(br["strategy"])
    return strategy
