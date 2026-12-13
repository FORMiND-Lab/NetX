"""Untrusted combinational proof-strategy schema and validation (`netx.proof_strategy.v1`).

Pure contract layer: validates declarative `cuts`, `split`, and `bridge` hints
without importing the strategy executor or solver stack.
"""
from __future__ import annotations

import re

MAX_BRIDGE_STEPS = 64
MAX_RTL_SOURCE_BYTES = 16_000_000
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
                "verilog": {"type": "string", "minLength": 1, "maxLength": MAX_RTL_SOURCE_BYTES},
                "reverse_deltas_b64": {"type": "string", "minLength": 1, "maxLength": 950000},
                "steps": {"type": "integer", "minimum": 1, "maximum": MAX_BRIDGE_STEPS},
                "strategy": {"type": "object"},
                "leg2_strategy": {"type": "object"},
            },
            "additionalProperties": False,
        },
        "contract": {
            "type": "object",
            "properties": {
                "shared_cuts": {
                    "type": "array",
                    "maxItems": 64,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "minLength": 1, "maxLength": 256},
                            "baseline_signal": {"type": "string", "minLength": 1, "maxLength": 256},
                            "candidate_signal": {"type": "string", "minLength": 1, "maxLength": 256},
                        },
                        "required": ["baseline_signal", "candidate_signal"],
                        "additionalProperties": False,
                    },
                },
                "signed": {
                    "type": "array",
                    "maxItems": 64,
                    "items": {"type": "string", "minLength": 1, "maxLength": 256},
                },
                "postcondition": {"type": "string", "minLength": 1, "maxLength": 16384},
                "baseline_proof": {"type": "object"},
                "candidate_proof": {"type": "object"},
            },
            "required": ["postcondition"],
            "additionalProperties": False,
        },
        "proof": {
            "type": "object",
            "properties": {
                "defs": {
                    "type": "object",
                    "maxProperties": 128,
                    "additionalProperties": {"type": "string", "minLength": 1, "maxLength": 4096},
                },
                "signed": {
                    "type": "array",
                    "maxItems": 64,
                    "items": {"type": "string", "minLength": 1, "maxLength": 256},
                },
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 4096,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "minLength": 1, "maxLength": 256},
                            "kind": {"enum": ["bv", "eval", "math"]},
                            "side": {"enum": ["baseline", "base", "candidate", "cand", "both"]},
                            "for": {"type": "object", "minProperties": 1, "maxProperties": 8},
                            "cuts": {
                                "type": "array",
                                "maxItems": 64,
                                "items": {"type": "string", "minLength": 1, "maxLength": 256},
                            },
                            "assume": {
                                "anyOf": [
                                    {"type": "string", "minLength": 1, "maxLength": 16384},
                                    {
                                        "type": "array",
                                        "maxItems": 64,
                                        "items": {"type": "string", "minLength": 1, "maxLength": 16384},
                                    },
                                ]
                            },
                            "using": {
                                "type": "array",
                                "maxItems": 256,
                                "items": {"type": "string", "minLength": 1, "maxLength": 256},
                            },
                            "signal": {"type": "string", "minLength": 1, "maxLength": 256},
                            "range": {
                                "type": "array",
                                "minItems": 2,
                                "maxItems": 2,
                                "items": {"type": "integer"},
                            },
                            "expr": {"type": "string", "minLength": 1, "maxLength": 16384},
                        },
                        "required": ["kind", "expr"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["steps"],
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


def _validate_contract_side(side: object, label: str, depth: int = 0) -> None:
    if side is None:
        return
    if not isinstance(side, dict) or depth > 4:
        raise ValueError(f"strategy.contract.{label} must be a JSON object")
    mode = side.get("mode", "bv_smt")
    if mode not in ("bv_smt", "exhaustive_eval", "staged_invariant", "cases"):
        raise ValueError(f"strategy.contract.{label}.mode unsupported: {mode!r}")
    if mode == "cases":
        cases = side.get("cases")
        if not isinstance(cases, list) or not 1 <= len(cases) <= 64:
            raise ValueError(f"strategy.contract.{label}.cases must contain 1..64 case objects")
        for idx, c in enumerate(cases):
            if not isinstance(c, dict) or not isinstance(c.get("cond"), str) or not c["cond"].strip():
                raise ValueError(f"strategy.contract.{label}.cases[{idx}] requires non-empty cond")
            _validate_contract_side(c, f"{label}.cases[{idx}]", depth + 1)
    elif mode == "exhaustive_eval":
        lo = side.get("lo", 0)
        hi = side.get("hi", -1)
        if type(lo) is not int or type(hi) is not int or hi < lo or (hi - lo + 1) > 4096:
            raise ValueError(f"strategy.contract.{label}: invalid exhaustive_eval bounds [{lo}, {hi}]")
    elif mode == "staged_invariant":
        if "stages" not in side and "stage_range" not in side:
            raise ValueError(f"strategy.contract.{label}: staged_invariant requires stages or stage_range")
        if "invariant" not in side and "invariants" not in side:
            raise ValueError(f"strategy.contract.{label}: staged_invariant requires invariant or invariants")


def validate_strategy(strategy: dict) -> dict:
    """Validate an untrusted `netx.proof_strategy.v1` object."""
    if not isinstance(strategy, dict) or not strategy:
        raise ValueError("strategy must be a non-empty JSON object")
    unknown = set(strategy) - {"schema", "cuts", "split", "bridge", "contract", "proof"}
    if unknown:
        raise ValueError(f"unsupported strategy keys: {sorted(unknown)}")
    if "schema" in strategy and strategy["schema"] != "netx.proof_strategy.v1":
        raise ValueError(f"unsupported strategy schema: {strategy['schema']!r}")
    keys = {k for k in ("cuts", "split", "bridge", "contract", "proof") if k in strategy}
    if keys not in ({"cuts"}, {"split"}, {"bridge"}, {"cuts", "split"}, {"contract"}, {"proof"}):
        raise ValueError(
            "specify cuts, split, bridge, cuts+split, proof, or contract (nest inside bridge.strategy/leg2_strategy to compose with bridge)"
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
        if "leg2_strategy" in br and br["leg2_strategy"] is not None:
            validate_strategy(br["leg2_strategy"])
    if "contract" in strategy:
        ct = strategy["contract"]
        if not isinstance(ct, dict):
            raise ValueError("strategy.contract must be a JSON object")
        unknown_ct = set(ct) - {"shared_cuts", "signed", "postcondition", "baseline_proof", "candidate_proof"}
        if unknown_ct:
            raise ValueError(f"unsupported strategy.contract keys: {sorted(unknown_ct)}")
        post = ct.get("postcondition")
        if not isinstance(post, str) or not 1 <= len(post.strip()) <= 16384:
            raise ValueError("strategy.contract.postcondition must be a non-empty string (<=16384 chars)")
        if "shared_cuts" in ct and ct["shared_cuts"] is not None:
            scs = ct["shared_cuts"]
            if not isinstance(scs, list) or len(scs) > 64:
                raise ValueError("strategy.contract.shared_cuts must be a list of at most 64 cuts")
            for idx, sc in enumerate(scs):
                if (
                    not isinstance(sc, dict)
                    or not isinstance(sc.get("baseline_signal"), str) or not sc["baseline_signal"]
                    or not isinstance(sc.get("candidate_signal"), str) or not sc["candidate_signal"]
                ):
                    raise ValueError(f"strategy.contract.shared_cuts[{idx}] requires baseline_signal and candidate_signal")
        if "signed" in ct and ct["signed"] is not None:
            sg = ct["signed"]
            if not isinstance(sg, list) or not all(isinstance(x, str) and x for x in sg):
                raise ValueError("strategy.contract.signed must be a list of non-empty strings")
        _validate_contract_side(ct.get("baseline_proof"), "baseline_proof")
        _validate_contract_side(ct.get("candidate_proof"), "candidate_proof")
    if "proof" in strategy:
        pr = strategy["proof"]
        if not isinstance(pr, dict):
            raise ValueError("strategy.proof must be a JSON object")
        unknown_pr = set(pr) - {"defs", "signed", "steps"}
        if unknown_pr:
            raise ValueError(f"unsupported strategy.proof keys: {sorted(unknown_pr)}")
        steps = pr.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 4096:
            raise ValueError("strategy.proof.steps must contain 1..4096 step objects")
        allowed_step_keys = {"name", "kind", "side", "for", "cuts", "assume", "using", "signal", "range", "expr"}
        for idx, st in enumerate(steps):
            if not isinstance(st, dict):
                raise ValueError(f"strategy.proof.steps[{idx}] must be an object")
            unk_st = set(st) - allowed_step_keys
            if unk_st:
                raise ValueError(f"strategy.proof.steps[{idx}] unsupported keys: {sorted(unk_st)}")
            kind = st.get("kind")
            if kind not in ("bv", "eval", "math"):
                raise ValueError(f"strategy.proof.steps[{idx}].kind must be 'bv', 'eval', or 'math'")
            expr = st.get("expr")
            if not isinstance(expr, str) or not 1 <= len(expr.strip()) <= 16384:
                raise ValueError(f"strategy.proof.steps[{idx}].expr must be a non-empty string")
            if kind == "eval":
                sig = st.get("signal")
                rng = st.get("range")
                if not isinstance(sig, str) or not sig.strip():
                    raise ValueError(f"strategy.proof.steps[{idx}] (eval) requires non-empty signal")
                if (
                    not isinstance(rng, list)
                    or len(rng) != 2
                    or type(rng[0]) is not int
                    or type(rng[1]) is not int
                    or rng[1] < rng[0]
                    or (rng[1] - rng[0] + 1) > 4096
                ):
                    raise ValueError(f"strategy.proof.steps[{idx}] (eval) requires range [lo, hi] with 1..4096 values")
    return strategy
