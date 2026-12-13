"""Minimal LCF-style trusted lemma proof kernel (`strategy.proof`) for word-level RTL equivalence.

Provides a 100% general, 100% sound (TCB) formal proof checker for combinational RTL-to-RTL
equivalence WITHOUT bit-blasting wide `$div`/`$mul` cells to gate-level AIGs.

Design principle (LCF trusted kernel):
  - NetX owns ALL EDA plumbing and trust boundaries: Yosys Stage-1 2-state combinational
    elaboration, exact port/bitwidth/signedness extraction, RTLIL-to-Z3 translation,
    cut-abstraction soundness, non-overflow / nonzero-divisor obligations, and final
    output equivalence certification (`base.<po> == cand.<po>`).
  - The caller supplies ONLY a flat list of standard Verilog/arithmetic proof steps using
    3 universal primitives:
      1. `bv`   : Check a circuit property directly on real Yosys RTLIL in Z3 `QF_BV`
                  (with optional cut abstraction and sound EUF congruence on wide `*`/`/`).
                  Automatically lifts cleanly to exact integer arithmetic with explicit
                  non-truncation and nonzero-divisor guards.
      2. `eval` : Exhaustively evaluate real Yosys RTLIL over a small concrete integer
                  interval `[lo, hi]` (<= 4096 values), enforcing complete cone closure
                  and nonzero divisors.
      3. `math` : Deduce an algebraic/inductive inequality or identity in Z3 `QF_NRA`
                  strictly from previously certified facts + exact RTL bitwidth bounds.
  - Every failed step returns immediate per-step diagnostics (`proved_steps`, `failed_step`,
    exact Z3 `counterexample`).
  - Final `status="proved"` is issued ONLY when EVERY primary output port is certified
    `base.<po> == cand.<po>` unconditionally for ALL inputs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import difflib
import fnmatch
import re
import time
from typing import Any

from .resource_guard import apply_z3_memory_limit, check_memory_guard
from .word_frontier_smt import _z3_bv_pair_equiv
from .word_smt import (
    EBin,
    ECmp,
    EConst,
    EIte,
    ESlice,
    EUnary,
    EVar,
    RtlilToZ3,
    WordSmtUnsupported,
    _concrete_eval_rtlil,
    _eval_const_int,
    _int_negate_z3,
    _to_z3_bv,
    _topological_cells_of_type,
    _z3_bv_equiv_with_euf,
    _z3_nra_prove_all,
    elaborate_closed_word_json,
    module_port_interface,
    module_words,
    resolve_rtlil_signal_bits,
)


MAX_PROOF_STEP_TEMPLATES = 256
MAX_PROOF_EXPANDED_STEPS = 4096
MAX_EVAL_RANGE = 4096


# ---------------------------------------------------------------------------
# 1. Extended hierarchical expression parser (`base.sig`, `cand.@div[0].B`, `x[7:0]`)
# ---------------------------------------------------------------------------

_LEMMA_TOK_RE = re.compile(
    r"\s*(?:"
    r"(?P<vlit>\d+'[bBdDhH][0-9a-fA-F_]+)"
    r"|(?P<hex>0[xX][0-9a-fA-F_]+)"
    r"|(?P<bin>0[bB][01_]+)"
    r"|(?P<num>\d+)"
    r"|(?P<op>\*\*|<<|>>|//|<=|>=|==|!=|&&|\|\||[+\-*/%&|^~!<>=?:(),\[\].])"
    r"|(?P<ident>@?[A-Za-z_][A-Za-z0-9_$]*)"
    r")"
)


def _tokenize_lemma_expr(text: str) -> list[tuple[str, str]]:
    pos = 0
    n = len(text)
    toks: list[tuple[str, str]] = []
    while pos < n:
        if text[pos].isspace():
            pos += 1
            continue
        m = _LEMMA_TOK_RE.match(text, pos)
        if not m or m.end() == pos:
            raise WordSmtUnsupported(f"invalid token near {text[pos:pos + 24]!r}")
        pos = m.end()
        kind = m.lastgroup
        raw = m.group(kind)
        if kind == "ident":
            if raw == "and":
                toks.append(("op", "&&"))
            elif raw == "or":
                toks.append(("op", "||"))
            elif raw == "not":
                toks.append(("op", "!"))
            elif raw == "True":
                toks.append(("num", "1"))
            elif raw == "False":
                toks.append(("num", "0"))
            else:
                toks.append(("ident", raw))
        elif kind == "vlit":
            _, body = raw.split("'", 1)
            base = {"b": 2, "d": 10, "h": 16}[body[0].lower()]
            toks.append(("num", str(int(body[1:].replace("_", ""), base))))
        elif kind == "hex":
            toks.append(("num", str(int(raw.replace("_", ""), 16))))
        elif kind == "bin":
            toks.append(("num", str(int(raw.replace("_", ""), 2))))
        else:
            toks.append((kind, raw))
    return toks


class _LemmaExprParser:
    def __init__(self, text: str):
        self.toks = _tokenize_lemma_expr(text)
        self.pos = 0

    def peek(self, offset: int = 0) -> tuple[str, str] | None:
        idx = self.pos + offset
        return self.toks[idx] if 0 <= idx < len(self.toks) else None

    def eat(self, kind: str | None = None, val: str | None = None) -> tuple[str, str]:
        t = self.peek()
        if t is None:
            raise WordSmtUnsupported("unexpected end of expression")
        if kind is not None and t[0] != kind:
            raise WordSmtUnsupported(f"expected {kind}, got {t}")
        if val is not None and t[1] != val:
            raise WordSmtUnsupported(f"expected {val!r}, got {t[1]!r}")
        self.pos += 1
        return t

    def parse(self) -> Any:
        node = self.parse_ternary()
        if self.pos != len(self.toks):
            raise WordSmtUnsupported(f"unexpected trailing token {self.toks[self.pos]}")
        return node

    def parse_ternary(self) -> Any:
        node = self.parse_or()
        if self.peek() == ("op", "?"):
            self.eat("op", "?")
            t = self.parse_ternary()
            self.eat("op", ":")
            f = self.parse_ternary()
            return EIte(node, t, f)
        return node

    def parse_or(self) -> Any:
        node = self.parse_and()
        while self.peek() == ("op", "||"):
            self.eat("op", "||")
            node = EBin("||", node, self.parse_and())
        return node

    def parse_and(self) -> Any:
        node = self.parse_cmp()
        while self.peek() == ("op", "&&"):
            self.eat("op", "&&")
            node = EBin("&&", node, self.parse_cmp())
        return node

    def parse_cmp(self) -> Any:
        first = self.parse_bitor()
        ops: list[str] = []
        vals: list[Any] = [first]
        while self.peek() and self.peek()[0] == "op" and self.peek()[1] in ("==", "!=", "<", "<=", ">", ">="):
            ops.append(self.eat("op")[1])
            vals.append(self.parse_bitor())
        if not ops:
            return first
        return ECmp(tuple(ops), tuple(vals))

    def parse_bitor(self) -> Any:
        node = self.parse_bitxor()
        while self.peek() == ("op", "|"):
            self.eat("op", "|")
            node = EBin("|", node, self.parse_bitxor())
        return node

    def parse_bitxor(self) -> Any:
        node = self.parse_bitand()
        while self.peek() == ("op", "^"):
            self.eat("op", "^")
            node = EBin("^", node, self.parse_bitand())
        return node

    def parse_bitand(self) -> Any:
        node = self.parse_shift()
        while self.peek() == ("op", "&"):
            self.eat("op", "&")
            node = EBin("&", node, self.parse_shift())
        return node

    def parse_shift(self) -> Any:
        node = self.parse_add()
        while self.peek() and self.peek()[0] == "op" and self.peek()[1] in ("<<", ">>"):
            op = self.eat("op")[1]
            node = EBin(op, node, self.parse_add())
        return node

    def parse_add(self) -> Any:
        node = self.parse_mul()
        while self.peek() and self.peek()[0] == "op" and self.peek()[1] in ("+", "-"):
            op = self.eat("op")[1]
            node = EBin(op, node, self.parse_mul())
        return node

    def parse_mul(self) -> Any:
        node = self.parse_unary()
        while self.peek() and self.peek()[0] == "op" and self.peek()[1] in ("*", "/", "//", "%"):
            op = self.eat("op")[1]
            node = EBin(op, node, self.parse_unary())
        return node

    def parse_unary(self) -> Any:
        if self.peek() and self.peek()[0] == "op" and self.peek()[1] in ("-", "+", "!", "~"):
            op = self.eat("op")[1]
            return EUnary(op, self.parse_unary())
        return self.parse_pow()

    def parse_pow(self) -> Any:
        node = self.parse_postfix()
        if self.peek() == ("op", "**"):
            self.eat("op", "**")
            return EBin("**", node, self.parse_unary())
        return node

    def parse_postfix(self) -> Any:
        node = self.parse_atom()
        while True:
            t = self.peek()
            if t == ("op", ".") and isinstance(node, EVar):
                self.eat("op", ".")
                field_nm = self.eat("ident")[1]
                node = EVar(f"{node.name}.{field_nm}")
                continue
            if t == ("op", "["):
                self.eat("op", "[")
                hi_e = self.parse_add()
                hi = _eval_const_int(hi_e)
                is_range = False
                if self.peek() == ("op", ":"):
                    self.eat("op", ":")
                    lo = _eval_const_int(self.parse_add())
                    is_range = True
                else:
                    lo = hi
                self.eat("op", "]")
                if hi < lo or lo < 0:
                    raise WordSmtUnsupported(f"invalid index/slice [{hi}:{lo}]")
                # Hierarchical generate/cell scope `digit[0].rem` or `@div[0].B`: followed by `.`
                if not is_range and isinstance(node, EVar) and self.peek() == ("op", "."):
                    node = EVar(f"{node.name}[{hi}]")
                else:
                    node = ESlice(node, hi, lo)
                continue
            break
        return node

    def parse_atom(self) -> Any:
        t = self.peek()
        if t is None:
            raise WordSmtUnsupported("unexpected end of expression")
        if t[0] == "num":
            self.eat("num")
            return EConst(int(t[1]))
        if t[0] == "ident":
            nm = self.eat("ident")[1]
            if self.peek() == ("op", "("):
                self.eat("op", "(")
                args: list[Any] = []
                if self.peek() != ("op", ")"):
                    args.append(self.parse_ternary())
                    while self.peek() == ("op", ","):
                        self.eat("op", ",")
                        args.append(self.parse_ternary())
                self.eat("op", ")")
                if nm in ("ite", "If") and len(args) == 3:
                    return EIte(args[0], args[1], args[2])
                if nm == "max" and len(args) == 2:
                    return EIte(ECmp((">=",), (args[0], args[1])), args[0], args[1])
                if nm == "min" and len(args) == 2:
                    return EIte(ECmp(("<=",), (args[0], args[1])), args[0], args[1])
                if nm == "abs" and len(args) == 1:
                    return EIte(ECmp((">=",), (args[0], EConst(0))), args[0], EUnary("-", args[0]))
                raise WordSmtUnsupported(f"unsupported function call {nm!r}({len(args)} args)")
            return EVar(nm)
        if t == ("op", "("):
            self.eat("op", "(")
            node = self.parse_ternary()
            self.eat("op", ")")
            return node
        raise WordSmtUnsupported(f"unexpected token {t}")


def parse_lemma_expr(text: str) -> Any:
    if not isinstance(text, str) or not text.strip():
        raise WordSmtUnsupported("empty expression")
    return _LemmaExprParser(text).parse()


# ---------------------------------------------------------------------------
# 2. Loop expansion & expression template substitution
# ---------------------------------------------------------------------------

_TEMPLATE_BRACE_RE = re.compile(r"\{([^{},]+)\}")


def _subst_template(text: str, env: dict[str, int]) -> str:
    if not env or "{" not in text:
        return text

    def _repl(m: re.Match[str]) -> str:
        inner = m.group(1).strip()
        try:
            ast = parse_lemma_expr(inner)
            val = _eval_const_int(ast, env)
            return str(val)
        except WordSmtUnsupported:
            return m.group(0)

    return _TEMPLATE_BRACE_RE.sub(_repl, text)


def _expand_for_spec(for_spec: dict[str, Any] | None) -> list[dict[str, int]]:
    if not for_spec:
        return [{}]
    if not isinstance(for_spec, dict) or not for_spec:
        raise WordSmtUnsupported("step.for must be a non-empty object")
    var_lists: list[tuple[str, list[int]]] = []
    for var_nm, spec in for_spec.items():
        if not isinstance(var_nm, str) or not re.fullmatch(r"[A-Za-z_]\w*", var_nm):
            raise WordSmtUnsupported(f"invalid loop variable name {var_nm!r}")
        if isinstance(spec, list):
            if len(spec) == 2 and all(type(x) is int for x in spec) and spec[0] <= spec[1]:
                vals = list(range(spec[0], spec[1] + 1))
            elif spec and all(type(x) is int for x in spec):
                vals = list(spec)
            else:
                raise WordSmtUnsupported(f"invalid loop range for {var_nm!r}: {spec!r}")
        elif isinstance(spec, dict):
            if "values" in spec:
                raw = spec["values"]
                if not isinstance(raw, list) or not raw or not all(type(x) is int for x in raw):
                    raise WordSmtUnsupported(f"invalid loop values for {var_nm!r}")
                vals = list(raw)
            elif "start" in spec and "end" in spec:
                st, en, step = spec["start"], spec["end"], spec.get("step", 1)
                if type(st) is not int or type(en) is not int or type(step) is not int or step == 0:
                    raise WordSmtUnsupported(f"invalid start/end/step for {var_nm!r}")
                vals = list(range(st, en + (1 if step > 0 else -1), step))
            else:
                raise WordSmtUnsupported(f"invalid loop object for {var_nm!r}")
        else:
            raise WordSmtUnsupported(f"invalid loop spec for {var_nm!r}")
        if not vals or len(vals) > MAX_PROOF_EXPANDED_STEPS:
            raise WordSmtUnsupported(f"loop {var_nm!r} size {len(vals)} out of bounds (1..{MAX_PROOF_EXPANDED_STEPS})")
        var_lists.append((var_nm, vals))

    # Multiple loop variables zip together (equal lengths)
    n = len(var_lists[0][1])
    for nm, vals in var_lists[1:]:
        if len(vals) != n:
            raise WordSmtUnsupported(f"multi-var loop lengths differ: {var_lists[0][0]}({n}) vs {nm}({len(vals)})")
    return [{nm: vals[i] for nm, vals in var_lists} for i in range(n)]


# ---------------------------------------------------------------------------
# 3. Signal registry, macro expansion, concrete eval, and BV/NRA translation
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class _SigRef:
    """Resolved canonical RTLIL signal reference."""
    side: str               # "pi" | "base" | "cand"
    bits: tuple[Any, ...]   # canonical LSB-first RTLIL bits (or ("pi", name) bits)
    width: int
    signed: bool
    label: str              # human-readable name for diagnostics

    @property
    def key(self) -> tuple[Any, ...]:
        if self.side == "pi":
            return ("pi", self.bits)
        return (self.side, self.bits)

    @property
    def const_val(self) -> int | None:
        if all(b in ("0", "1") for b in self.bits):
            v = 0
            for i, b in enumerate(self.bits):
                if b == "1":
                    v |= 1 << i
            if self.signed and self.width > 0 and ((v >> (self.width - 1)) & 1):
                v -= 1 << self.width
            return v
        return None


@dataclass
class _ProvedFact:
    name: str
    kind: str
    math_formulas: list[Any] = field(default_factory=list)
    sig_keys: set[tuple[Any, ...]] = field(default_factory=set)
    math_liftable: bool = True
    unconditional_eq: tuple[tuple[Any, ...], tuple[Any, ...]] | None = None


class _LemmaEnv:
    """Trusted signal & fact environment for one `(baseline, candidate)` pair."""

    def __init__(
        self,
        mod_base: dict,
        mod_cand: dict,
        defs: dict[str, str],
        signed_names: set[str],
        legal: dict[str, list[int]] | None,
    ):
        try:
            import z3
        except ImportError as exc:
            raise RuntimeError("z3-solver Python package unavailable") from exc

        self.z3 = z3
        self.mod_base = mod_base
        self.mod_cand = mod_cand
        self.signed_names = set(signed_names)
        self.legal = legal or {}
        self.in_words, self.out_words = module_words(mod_base)
        self.pi_names = {w.name for w in self.in_words}
        self.signal_defs: dict[str, _SigRef] = {}
        self.expr_defs: dict[str, Any] = {}
        self.real_vars: dict[tuple[Any, ...], Any] = {}
        self.sig_meta: dict[tuple[Any, ...], _SigRef] = {}
        self.facts: dict[str, _ProvedFact] = {}
        self.fact_order: list[str] = []
        self.aux_counter = 0

        # Resolve `defs` in declaration order (each def is either a signal alias or a math macro)
        for nm, raw in defs.items():
            if not isinstance(nm, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", nm):
                raise WordSmtUnsupported(f"invalid def identifier {nm!r}")
            if not isinstance(raw, str) or not raw.strip():
                raise WordSmtUnsupported(f"def {nm!r} must be a non-empty string")
            sig = self._try_resolve_signal(raw.strip(), default_side=None, alias_name=nm)
            if sig is not None:
                self.signal_defs[nm] = sig
            else:
                ast = parse_lemma_expr(raw.strip())
                self.expr_defs[nm] = self.expand_macros(ast)

    def _is_signed(self, *names: str) -> bool:
        return any(n in self.signed_names for n in names if n)

    def _try_resolve_signal(
        self,
        selector: str,
        default_side: str | None,
        *,
        alias_name: str | None = None,
    ) -> _SigRef | None:
        s = selector.strip()
        if s in self.signal_defs:
            return self.signal_defs[s]
        if s in self.pi_names:
            bits = tuple(self.mod_base["ports"][s]["bits"])
            ref = _SigRef("pi", bits, len(bits), self._is_signed(s, alias_name), s)
            self.sig_meta.setdefault(ref.key, ref)
            return ref

        side: str | None = None
        inner = s
        if s.startswith("base."):
            side = "base"
            inner = s[5:]
        elif s.startswith("baseline."):
            side = "base"
            inner = s[9:]
        elif s.startswith("cand."):
            side = "cand"
            inner = s[5:]
        elif s.startswith("candidate."):
            side = "cand"
            inner = s[10:]
        elif default_side in ("base", "baseline"):
            side = "base"
            inner = s
        elif default_side in ("cand", "candidate"):
            side = "cand"
            inner = s
        else:
            return None

        if inner in self.pi_names:
            bits = tuple(self.mod_base["ports"][inner]["bits"])
            ref = _SigRef("pi", bits, len(bits), self._is_signed(inner, s, alias_name), inner)
            self.sig_meta.setdefault(ref.key, ref)
            return ref

        mod = self.mod_base if side == "base" else self.mod_cand
        try:
            bits = tuple(resolve_rtlil_signal_bits(mod, inner))
        except WordSmtUnsupported:
            return None
        sg = self._is_signed(s, inner, f"{side}.{inner}", alias_name)
        ref = _SigRef(side, bits, len(bits), sg, f"{side}.{inner}")
        self.sig_meta.setdefault(ref.key, ref)
        return ref

    def add_def(self, nm: str, raw: str) -> None:
        if not isinstance(nm, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", nm):
            raise WordSmtUnsupported(f"invalid def identifier {nm!r}")
        if nm in self.signal_defs or nm in self.expr_defs or nm in self.pi_names:
            raise WordSmtUnsupported(f"def {nm!r} already defined or shadows a primary input")
        if not isinstance(raw, str) or not raw.strip():
            raise WordSmtUnsupported(f"def {nm!r} must be a non-empty string")
        sig = self._try_resolve_signal(raw.strip(), default_side=None, alias_name=nm)
        if sig is not None:
            self.signal_defs[nm] = sig
        else:
            ast = parse_lemma_expr(raw.strip())
            self.expr_defs[nm] = self.expand_macros(ast)

    def add_signed(self, names: list[str]) -> None:
        for nm in names:
            if not isinstance(nm, str) or not nm.strip():
                raise WordSmtUnsupported(f"invalid signed signal name {nm!r}")
            s = nm.strip()
            # Soundness: never retroactively flip signedness of a signal already bound in a proved fact!
            for ref in self.sig_meta.values():
                bare = ref.label.split(".", 1)[1] if "." in ref.label else ref.label
                if s in (ref.label, bare) and not ref.signed:
                    raise WordSmtUnsupported(
                        f"cannot mark {s!r} signed after it was already used unsigned in a proved fact"
                    )
            self.signed_names.add(s)

    def _suggest_signals(self, selector: str, default_side: str | None) -> list[str]:
        s = selector.strip()
        side = default_side
        inner = s
        for pfx, sd in (("base.", "base"), ("baseline.", "base"), ("cand.", "cand"), ("candidate.", "cand")):
            if s.startswith(pfx):
                side = sd
                inner = s[len(pfx):]
                break
        pool: list[str] = []
        if side in ("base", None):
            for nm in list(self.mod_base.get("ports", {})) + list(self.mod_base.get("netnames", {})):
                clean = nm.lstrip("\\")
                if not clean.startswith("$"):
                    pool.append(f"base.{clean}")
        if side in ("cand", None):
            for nm in list(self.mod_cand.get("ports", {})) + list(self.mod_cand.get("netnames", {})):
                clean = nm.lstrip("\\")
                if not clean.startswith("$"):
                    pool.append(f"cand.{clean}")
        q = f"{side}.{inner}" if side in ("base", "cand") else inner
        return difflib.get_close_matches(q, pool, n=5, cutoff=0.45)

    def resolve_signal(self, selector: str, default_side: str | None) -> _SigRef:
        ref = self._try_resolve_signal(selector, default_side)
        if ref is None:
            close = self._suggest_signals(selector, default_side)
            hint = f"; closest signals: {close}" if close else ""
            raise WordSmtUnsupported(
                f"unknown signal {selector!r} (prefix with 'base.' or 'cand.', or set side){hint}"
            )
        return ref

    def expand_macros(self, node: Any, _depth: int = 0) -> Any:
        if _depth > 16:
            raise WordSmtUnsupported("cyclic def expansion")
        if isinstance(node, EVar):
            if node.name in self.expr_defs:
                return self.expand_macros(self.expr_defs[node.name], _depth + 1)
            return node
        if isinstance(node, EUnary):
            return EUnary(node.op, self.expand_macros(node.a, _depth))
        if isinstance(node, EBin):
            return EBin(node.op, self.expand_macros(node.a, _depth), self.expand_macros(node.b, _depth))
        if isinstance(node, ECmp):
            return ECmp(node.ops, tuple(self.expand_macros(v, _depth) for v in node.vals))
        if isinstance(node, EIte):
            return EIte(
                self.expand_macros(node.cond, _depth),
                self.expand_macros(node.t, _depth),
                self.expand_macros(node.f, _depth),
            )
        if isinstance(node, ESlice):
            # If base is a signal alias (not expression), keep `ESlice` intact so we resolve sliced bits!
            if isinstance(node.base, EVar) and node.base.name not in self.expr_defs:
                return node
            return ESlice(self.expand_macros(node.base, _depth), node.hi, node.lo)
        return node

    def resolve_ast_signal(self, node: Any, default_side: str | None) -> _SigRef | None:
        """If `node` denotes a direct RTLIL signal or constant bit-slice of one, return its `_SigRef`."""
        if isinstance(node, EVar):
            return self._try_resolve_signal(node.name, default_side)
        if isinstance(node, ESlice) and isinstance(node.base, EVar):
            base_ref = self._try_resolve_signal(node.base.name, default_side)
            if base_ref is not None:
                if node.hi >= base_ref.width:
                    raise WordSmtUnsupported(
                        f"slice [{node.hi}:{node.lo}] out of bounds for {base_ref.label} (width {base_ref.width})"
                    )
                sl_bits = base_ref.bits[node.lo : node.hi + 1]
                lbl = f"{base_ref.label}[{node.hi}:{node.lo}]" if node.hi != node.lo else f"{base_ref.label}[{node.hi}]"
                ref = _SigRef(base_ref.side, sl_bits, len(sl_bits), False, lbl)
                self.sig_meta.setdefault(ref.key, ref)
                return ref
        return None

    def get_real_var(self, ref: _SigRef, used_keys: set[tuple[Any, ...]]) -> Any:
        z3 = self.z3
        cv = ref.const_val
        if cv is not None:
            return z3.RealVal(cv)
        key = ref.key
        used_keys.add(key)
        self.sig_meta.setdefault(key, ref)
        rv = self.real_vars.get(key)
        if rv is None:
            idx = len(self.real_vars)
            safe_lbl = re.sub(r"[^A-Za-z0-9_]", "_", ref.label)[:40]
            rv = z3.Real(f"s{idx}_{safe_lbl}")
            self.real_vars[key] = rv
        return rv

    def domain_bounds_for(self, keys: set[tuple[Any, ...]]) -> list[Any]:
        z3 = self.z3
        bounds: list[Any] = []
        for k in sorted(keys, key=str):
            ref = self.sig_meta.get(k)
            rv = self.real_vars.get(k)
            if ref is None or rv is None:
                continue
            if ref.side == "pi" and ref.label in self.legal and self.legal[ref.label]:
                bounds.append(z3.Or(*[rv == z3.RealVal(int(v)) for v in self.legal[ref.label]]))
            if ref.signed:
                lo = -(1 << (ref.width - 1))
                hi = (1 << (ref.width - 1)) - 1
            else:
                lo = 0
                hi = (1 << ref.width) - 1
            bounds.append(rv >= z3.RealVal(lo))
            bounds.append(rv <= z3.RealVal(hi))
        return bounds

    def ast_to_real(
        self,
        node: Any,
        default_side: str | None,
        aux_constraints: list[Any],
        div_obligs: list[Any],
        used_keys: set[tuple[Any, ...]],
        *,
        allow_bool: bool = False,
        tag: str = "a",
    ) -> Any:
        """Translate a lemma AST into exact Z3 `QF_NRA` integer-lifted expressions."""
        z3 = self.z3

        if isinstance(node, EConst):
            return z3.RealVal(node.val)

        # Direct signal or RTLIL bit-slice of a non-PI signal
        sig = self.resolve_ast_signal(node, default_side)
        if sig is not None:
            return self.get_real_var(sig, used_keys)

        if isinstance(node, ESlice):
            # Bit-slice `(base)[hi:lo]` on PI or arithmetic expression over unsigned integers
            base_r = self.ast_to_real(node.base, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
            div_obligs.append(base_r >= z3.RealVal(0))
            width = node.hi - node.lo + 1
            if node.lo > 0:
                scale = 1 << node.lo
                self.aux_counter += 1
                sh = z3.Real(f"__{tag}_slsh_{self.aux_counter}")
                aux_constraints.append(sh >= z3.RealVal(0))
                aux_constraints.append(z3.RealVal(scale) * sh <= base_r)
                aux_constraints.append(base_r <= z3.RealVal(scale) * sh + z3.RealVal(scale - 1))
                shifted = sh
            else:
                shifted = base_r
            # Check if top of slice already covers full PI width (no mod needed)
            if isinstance(node.base, EVar):
                bref = self._try_resolve_signal(node.base.name, default_side)
                if bref is not None and not bref.signed and node.hi == bref.width - 1:
                    return shifted
            mod_v = 1 << width
            self.aux_counter += 1
            q = z3.Real(f"__{tag}_slq_{self.aux_counter}")
            r = z3.Real(f"__{tag}_slr_{self.aux_counter}")
            aux_constraints.append(q >= z3.RealVal(0))
            aux_constraints.append(r >= z3.RealVal(0))
            aux_constraints.append(r <= z3.RealVal(mod_v - 1))
            aux_constraints.append(shifted == z3.RealVal(mod_v) * q + r)
            return r

        if isinstance(node, EVar):
            raise WordSmtUnsupported(f"unknown variable/signal {node.name!r} in math expression")

        if isinstance(node, EUnary):
            if node.op == "!":
                if not allow_bool:
                    raise WordSmtUnsupported("boolean negation in arithmetic position")
                return _int_negate_z3(
                    self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, allow_bool=True, tag=tag)
                )
            v = self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
            if node.op == "-":
                return -v
            if node.op == "+":
                return v
            raise WordSmtUnsupported(f"bitwise unary op {node.op!r} cannot be lifted to integer math")

        if isinstance(node, EBin):
            if node.op in ("&&", "||"):
                if not allow_bool:
                    raise WordSmtUnsupported(f"boolean {node.op} in arithmetic position")
                la = self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, allow_bool=True, tag=tag)
                lb = self.ast_to_real(node.b, default_side, aux_constraints, div_obligs, used_keys, allow_bool=True, tag=tag)
                return z3.And(la, lb) if node.op == "&&" else z3.Or(la, lb)
            if node.op == "<<":
                sh = _eval_const_int(node.b)
                if not 0 <= sh <= 1024:
                    raise WordSmtUnsupported(f"shift amount {sh} out of bounds")
                return self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, tag=tag) * z3.RealVal(1 << sh)
            if node.op == ">>":
                sh = _eval_const_int(node.b)
                if not 0 <= sh <= 1024:
                    raise WordSmtUnsupported(f"shift amount {sh} out of bounds")
                a = self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
                scale = 1 << sh
                self.aux_counter += 1
                y = z3.Real(f"__{tag}_shr_{self.aux_counter}")
                aux_constraints.append(z3.RealVal(scale) * y <= a)
                aux_constraints.append(a <= z3.RealVal(scale) * y + z3.RealVal(scale - 1))
                return y
            if node.op in ("/", "//"):
                a = self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
                b = self.ast_to_real(node.b, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
                div_obligs.append(b >= z3.RealVal(1))
                div_obligs.append(a >= z3.RealVal(0))
                self.aux_counter += 1
                q = z3.Real(f"__{tag}_div_{self.aux_counter}")
                aux_constraints.append(q >= z3.RealVal(0))
                aux_constraints.append(q * b <= a)
                aux_constraints.append(a <= (q + z3.RealVal(1)) * b - z3.RealVal(1))
                return q
            if node.op == "%":
                a = self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
                b = self.ast_to_real(node.b, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
                div_obligs.append(b >= z3.RealVal(1))
                div_obligs.append(a >= z3.RealVal(0))
                self.aux_counter += 1
                q = z3.Real(f"__{tag}_modq_{self.aux_counter}")
                r = z3.Real(f"__{tag}_modr_{self.aux_counter}")
                aux_constraints.append(q >= z3.RealVal(0))
                aux_constraints.append(r >= z3.RealVal(0))
                aux_constraints.append(r <= b - z3.RealVal(1))
                aux_constraints.append(a == q * b + r)
                return r
            if node.op == "**":
                exp_i = _eval_const_int(node.b)
                if not 0 <= exp_i <= 16:
                    return z3.RealVal(_eval_const_int(node))
                a = self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
                acc = z3.RealVal(1)
                for _ in range(exp_i):
                    acc = acc * a
                return acc
            a = self.ast_to_real(node.a, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
            b = self.ast_to_real(node.b, default_side, aux_constraints, div_obligs, used_keys, tag=tag)
            if node.op == "+":
                return a + b
            if node.op == "-":
                return a - b
            if node.op == "*":
                return a * b
            raise WordSmtUnsupported(f"bitwise op {node.op!r} cannot be lifted to integer math")

        if isinstance(node, ECmp):
            if not allow_bool:
                # 1/0 boolean value in arithmetic position (e.g. `(q << 1) + (rem >= trial)`)
                cond = self.ast_to_real(node, default_side, aux_constraints, div_obligs, used_keys, allow_bool=True, tag=tag)
                return z3.If(cond, z3.RealVal(1), z3.RealVal(0))
            rvals = [self.ast_to_real(v, default_side, aux_constraints, div_obligs, used_keys, tag=tag) for v in node.vals]
            parts = []
            for idx, op in enumerate(node.ops):
                a, b = rvals[idx], rvals[idx + 1]
                if op == "==":
                    parts.append(a == b)
                elif op == "!=":
                    parts.append(z3.Or(a <= b - z3.RealVal(1), a >= b + z3.RealVal(1)))
                elif op == "<":
                    parts.append(a <= b - z3.RealVal(1))
                elif op == "<=":
                    parts.append(a <= b)
                elif op == ">":
                    parts.append(a >= b + z3.RealVal(1))
                elif op == ">=":
                    parts.append(a >= b)
            return parts[0] if len(parts) == 1 else z3.And(*parts)

        if isinstance(node, EIte):
            c = self.ast_to_real(node.cond, default_side, aux_constraints, div_obligs, used_keys, allow_bool=True, tag=tag)
            t = self.ast_to_real(node.t, default_side, aux_constraints, div_obligs, used_keys, allow_bool=allow_bool, tag=tag)
            f = self.ast_to_real(node.f, default_side, aux_constraints, div_obligs, used_keys, allow_bool=allow_bool, tag=tag)
            return z3.If(c, t, f)

        raise WordSmtUnsupported(f"unsupported math AST node {node!r}")


def _collect_ast_signals(node: Any, env: _LemmaEnv, default_side: str | None, out: list[_SigRef]) -> None:
    sig = env.resolve_ast_signal(node, default_side)
    if sig is not None:
        out.append(sig)
        return
    if isinstance(node, EUnary):
        _collect_ast_signals(node.a, env, default_side, out)
    elif isinstance(node, EBin):
        _collect_ast_signals(node.a, env, default_side, out)
        _collect_ast_signals(node.b, env, default_side, out)
    elif isinstance(node, ECmp):
        for v in node.vals:
            _collect_ast_signals(v, env, default_side, out)
    elif isinstance(node, EIte):
        _collect_ast_signals(node.cond, env, default_side, out)
        _collect_ast_signals(node.t, env, default_side, out)
        _collect_ast_signals(node.f, env, default_side, out)
    elif isinstance(node, ESlice):
        _collect_ast_signals(node.base, env, default_side, out)


def _eval_concrete_ast(node: Any, env: _LemmaEnv, default_side: str | None, sig_vals: dict[tuple[Any, ...], int]) -> int:
    """Exact arbitrary-precision Python evaluation of a lemma AST for `eval` steps."""
    if isinstance(node, EConst):
        return node.val
    sig = env.resolve_ast_signal(node, default_side)
    if sig is not None:
        cv = sig.const_val
        if cv is not None:
            return cv
        if sig.key not in sig_vals:
            raise WordSmtUnsupported(f"signal {sig.label!r} unavailable in eval step")
        return sig_vals[sig.key]
    if isinstance(node, ESlice):
        v = _eval_concrete_ast(node.base, env, default_side, sig_vals)
        w = node.hi - node.lo + 1
        return (v >> node.lo) & ((1 << w) - 1)
    if isinstance(node, EUnary):
        v = _eval_concrete_ast(node.a, env, default_side, sig_vals)
        if node.op == "-":
            return -v
        if node.op == "+":
            return v
        if node.op == "!":
            return int(v == 0)
        if node.op == "~":
            return ~v
    if isinstance(node, EBin):
        if node.op == "&&":
            return int(bool(_eval_concrete_ast(node.a, env, default_side, sig_vals)) and bool(_eval_concrete_ast(node.b, env, default_side, sig_vals)))
        if node.op == "||":
            return int(bool(_eval_concrete_ast(node.a, env, default_side, sig_vals)) or bool(_eval_concrete_ast(node.b, env, default_side, sig_vals)))
        a = _eval_concrete_ast(node.a, env, default_side, sig_vals)
        b = _eval_concrete_ast(node.b, env, default_side, sig_vals)
        if node.op == "+":
            return a + b
        if node.op == "-":
            return a - b
        if node.op == "*":
            return a * b
        if node.op in ("/", "//"):
            if b <= 0 or a < 0:
                raise WordSmtUnsupported("invalid concrete division operand")
            return a // b
        if node.op == "%":
            if b <= 0 or a < 0:
                raise WordSmtUnsupported("invalid concrete modulo operand")
            return a % b
        if node.op == "<<":
            return a << b
        if node.op == ">>":
            return a >> b
        if node.op == "**":
            return a ** b
        if node.op == "&":
            return a & b
        if node.op == "|":
            return a | b
        if node.op == "^":
            return a ^ b
    if isinstance(node, ECmp):
        vals = [_eval_concrete_ast(v, env, default_side, sig_vals) for v in node.vals]
        for idx, op in enumerate(node.ops):
            a, b = vals[idx], vals[idx + 1]
            ok = (
                (a == b) if op == "==" else
                (a != b) if op == "!=" else
                (a < b) if op == "<" else
                (a <= b) if op == "<=" else
                (a > b) if op == ">" else
                (a >= b)
            )
            if not ok:
                return 0
        return 1
    if isinstance(node, EIte):
        c = _eval_concrete_ast(node.cond, env, default_side, sig_vals)
        return _eval_concrete_ast(node.t if c else node.f, env, default_side, sig_vals)
    raise WordSmtUnsupported(f"cannot concretely evaluate {node!r}")


def _bind_rtl_cut_safe(rtl: RtlilToZ3, bits: tuple[Any, ...], tag: str) -> Any:
    """Bind `bits` in `rtl` to fresh symbolic BV bits while reusing already-bound bits & keeping constants."""
    import z3

    chunks: list[Any] = []
    i = 0
    n = len(bits)
    while i < n:
        b = bits[i]
        if b in ("0", "1"):
            val = 0
            j = i
            while j < n and bits[j] in ("0", "1"):
                if bits[j] == "1":
                    val |= 1 << (j - i)
                j += 1
            chunks.append(z3.BitVecVal(val, j - i))
            i = j
            continue
        if b in rtl.bound_bit_src:
            parent_bv, start_pos = rtl.bound_bit_src[b]
            j = i + 1
            while j < n and type(bits[j]) is int:
                nxt_src = rtl.bound_bit_src.get(bits[j])
                if nxt_src is None or nxt_src[0] is not parent_bv or nxt_src[1] != start_pos + (j - i):
                    break
                j += 1
            run_len = j - i
            if start_pos == 0 and run_len == parent_bv.size():
                chunks.append(parent_bv)
            else:
                chunks.append(z3.Extract(start_pos + run_len - 1, start_pos, parent_bv))
            i = j
            continue
        # Maximal contiguous run of unbound distinct integer bits
        j = i
        seen_run: set[int] = set()
        while j < n and type(bits[j]) is int and bits[j] not in rtl.bound_bits and bits[j] not in seen_run:
            seen_run.add(bits[j])
            j += 1
        run_len = j - i
        sym = z3.BitVec(f"{tag}_{i}", run_len)
        for offset in range(run_len):
            bit_id = bits[i + offset]
            rtl.bound_bits[bit_id] = z3.Extract(offset, offset, sym)
            rtl.bound_bit_src[bit_id] = (sym, offset)
        chunks.append(sym)
        i = j

    full = chunks[0] if len(chunks) == 1 else z3.Concat(*reversed(chunks))
    if all(type(b) is int for b in bits):
        rtl.bound_words[bits] = full
    rtl.cell_cache.clear()
    return full


def _guarded_implication(z3_mod: Any, guards: list[Any], conclusion: Any) -> Any:
    if not guards:
        return conclusion
    g = guards[0] if len(guards) == 1 else z3_mod.And(*guards)
    return z3_mod.Or(_int_negate_z3(g), conclusion)


def _format_z3_model(model: Any, named_terms: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for nm, term in list(named_terms.items())[:16]:
        try:
            v = model.eval(term, model_completion=True)
            out[nm] = str(v)
        except Exception:
            pass
    return out


# ---------------------------------------------------------------------------
# 4. Step executors (`bv`, `eval`, `math`) and top-level kernel
# ---------------------------------------------------------------------------

def _execute_bv_step(
    env: _LemmaEnv,
    step_name: str,
    expr_ast: Any,
    assume_asts: list[Any],
    cuts_raw: list[str],
    default_side: str | None,
    timeout_ms: int,
) -> tuple[_ProvedFact | None, str | None, dict[str, str] | None]:
    """Verify a circuit BV step on real Yosys RTLIL and soundly lift it to `QF_NRA`."""
    z3 = env.z3
    rtl_base = RtlilToZ3(env.mod_base)
    rtl_cand = RtlilToZ3(env.mod_cand)

    # Bind shared PIs on both sides (+ legal constraints)
    legal_assumes: list[Any] = []
    pi_bvs: dict[str, Any] = {}
    for w in env.in_words:
        bv = z3.BitVec(f"pi_{w.name}", w.width)
        pi_bvs[w.name] = bv
        rtl_base.bind_bits(env.mod_base["ports"][w.name]["bits"], bv)
        rtl_cand.bind_bits(env.mod_cand["ports"][w.name]["bits"], bv)
        if w.name in env.legal and env.legal[w.name]:
            legal_assumes.append(z3.Or(*[bv == z3.BitVecVal(int(v), w.width) for v in env.legal[w.name]]))

    # Bind declared cuts independently per side (never conflating base and cand cuts!)
    cut_bvs: dict[tuple[Any, ...], Any] = {}
    for idx, c_sel in enumerate(cuts_raw):
        cref = env.resolve_signal(c_sel, default_side)
        if cref.side == "pi":
            continue
        rtl = rtl_base if cref.side == "base" else rtl_cand
        cut_bvs[cref.key] = _bind_rtl_cut_safe(rtl, cref.bits, f"cut_{cref.side}_{idx}")

    def _sig_bv(ref: _SigRef) -> Any:
        if ref.side == "pi":
            return rtl_base.expr_bits(list(ref.bits))
        rtl = rtl_base if ref.side == "base" else rtl_cand
        return rtl.expr_bits(list(ref.bits))

    def _ast_to_bvars(node: Any) -> tuple[Any, dict[str, tuple[Any, bool]], dict[str, Any]]:
        """Replace every direct RTLIL signal reference in `node` by a fresh name in `bvars`."""
        bvars: dict[str, tuple[Any, bool]] = {}
        diag_terms: dict[str, Any] = {}
        key_to_vname: dict[tuple[Any, ...], str] = {}

        def _rewrite(n: Any) -> Any:
            sref = env.resolve_ast_signal(n, default_side)
            if sref is not None:
                vn = key_to_vname.get(sref.key)
                if vn is None:
                    vn = f"__s{len(key_to_vname)}"
                    key_to_vname[sref.key] = vn
                    bv = _sig_bv(sref)
                    bvars[vn] = (bv, sref.signed)
                    diag_terms[sref.label] = bv
                return EVar(vn)
            if isinstance(n, EUnary):
                return EUnary(n.op, _rewrite(n.a))
            if isinstance(n, EBin):
                return EBin(n.op, _rewrite(n.a), _rewrite(n.b))
            if isinstance(n, ECmp):
                return ECmp(n.ops, tuple(_rewrite(v) for v in n.vals))
            if isinstance(n, EIte):
                return EIte(_rewrite(n.cond), _rewrite(n.t), _rewrite(n.f))
            if isinstance(n, ESlice):
                return ESlice(_rewrite(n.base), n.hi, n.lo)
            return n

        return _rewrite(node), bvars, diag_terms

    # Detect structural form of `expr_ast` for optimal EUF matching:
    #   Form 1: `sig_a == sig_b` (two direct signals — e.g. shared cut or output equivalence)
    #   Form 2: `lhs_sig == rhs_expr` (one side's RTLIL signal equal to a word-level spec expr)
    #   Form 3: general BV predicate
    is_eq = isinstance(expr_ast, ECmp) and expr_ast.ops == ("==",)
    lhs_sig = env.resolve_ast_signal(expr_ast.vals[0], default_side) if is_eq else None
    rhs_sig = env.resolve_ast_signal(expr_ast.vals[1], default_side) if is_eq else None
    # Allow `rhs_expr == lhs_sig` orientation too
    if is_eq and lhs_sig is None and rhs_sig is not None:
        lhs_sig, rhs_sig = rhs_sig, None
        rhs_ast = expr_ast.vals[0]
    elif is_eq:
        rhs_ast = expr_ast.vals[1]
    else:
        rhs_ast = None

    proved_bv = False
    cex_model: dict[str, str] | None = None
    fail_reason = "QF_BV check failed"
    used_trunc_lhs: _SigRef | None = None
    used_trunc_rhs_ast: Any = None

    for abstract_wide in (True, False):
        rtl_base.abstract_wide_ops = abstract_wide
        rtl_cand.abstract_wide_ops = abstract_wide
        rtl_base.cell_cache.clear()
        rtl_cand.cell_cache.clear()
        rtl_base.abstract_divs.clear()
        rtl_cand.abstract_divs.clear()
        rtl_base.abstract_muls.clear()
        rtl_cand.abstract_muls.clear()

        # Build `assume` constraints in BV
        assumes_bv: list[Any] = list(legal_assumes)
        diag_map: dict[str, Any] = {}
        try:
            for a_ast in assume_asts:
                rw_a, bvars_a, d_a = _ast_to_bvars(a_ast)
                diag_map.update(d_a)
                assumes_bv.append(_to_z3_bv(rw_a, bvars_a, allow_bool=True))

            # Form 1: Direct signal-to-signal equality `sig_a == sig_b` (symmetric EUF!)
            if lhs_sig is not None and rhs_sig is not None and lhs_sig.width == rhs_sig.width and lhs_sig.signed == rhs_sig.signed:
                ea = _sig_bv(lhs_sig)
                eb = _sig_bv(rhs_sig)
                diag_map[lhs_sig.label] = ea
                diag_map[rhs_sig.label] = eb
                if lhs_sig.side == "base" and rhs_sig.side == "cand":
                    ok, meth = _z3_bv_pair_equiv(ea, eb, rtl_base, rtl_cand, assumes_bv, timeout_ms)
                elif lhs_sig.side == "cand" and rhs_sig.side == "base":
                    ok, meth = _z3_bv_pair_equiv(eb, ea, rtl_base, rtl_cand, assumes_bv, timeout_ms)
                else:
                    s = z3.SolverFor("QF_BV")
                    s.set(timeout=max(50, int(timeout_ms)))
                    s.add(*assumes_bv, ea != eb)
                    r = s.check()
                    ok, meth = (r == z3.unsat), str(r)
                    if r == z3.sat:
                        cex_model = _format_z3_model(s.model(), diag_map)
                if ok:
                    proved_bv = True
                    break
                fail_reason = f"QF_BV signal equality failed ({meth})"
                if abstract_wide and not (rtl_base.abstract_divs or rtl_cand.abstract_divs or rtl_base.abstract_muls or rtl_cand.abstract_muls):
                    break
                continue

            # Form 2: `lhs_sig == rhs_expr` where `lhs_sig` is a single non-PI RTL signal
            # and `rhs_expr` uses cut/other signals — matches wide `$div`/`$mul` via EUF!
            if lhs_sig is not None and lhs_sig.side in ("base", "cand") and rhs_sig is None:
                rtl_lhs = rtl_base if lhs_sig.side == "base" else rtl_cand
                lhs_bv = _sig_bv(lhs_sig)
                diag_map[lhs_sig.label] = lhs_bv
                rw_rhs, bvars_r, d_r = _ast_to_bvars(rhs_ast)
                diag_map.update(d_r)
                spec_divs: list[tuple[Any, Any, int, bool]] = []
                spec_muls: list[tuple[Any, Any, int, bool]] = []
                # Evaluate `rhs_expr` at exact non-overflowing natural width, then truncate/extend to `lhs_sig.width`!
                raw_rhs_bv = _to_z3_bv(
                    rw_rhs, bvars_r, target_width=None, allow_bool=False,
                    div_collector=spec_divs if abstract_wide else None,
                    mul_collector=spec_muls if abstract_wide else None,
                )
                if raw_rhs_bv.size() > lhs_sig.width:
                    exp_bv = z3.Extract(lhs_sig.width - 1, 0, raw_rhs_bv)
                elif raw_rhs_bv.size() < lhs_sig.width:
                    exp_bv = z3.SignExt(lhs_sig.width - raw_rhs_bv.size(), raw_rhs_bv) if lhs_sig.signed else z3.ZeroExt(lhs_sig.width - raw_rhs_bv.size(), raw_rhs_bv)
                else:
                    exp_bv = raw_rhs_bv

                ok, notes = _z3_bv_equiv_with_euf(lhs_bv, exp_bv, rtl_lhs, spec_divs, spec_muls, assumes_bv, timeout_ms)
                if ok:
                    proved_bv = True
                    used_trunc_lhs = lhs_sig
                    used_trunc_rhs_ast = rhs_ast
                    break
                fail_reason = f"QF_BV equality failed ({'; '.join(notes)})"
                # If concrete mode failed, collect CEX
                if not abstract_wide or not (rtl_lhs.abstract_divs or rtl_lhs.abstract_muls or spec_divs or spec_muls):
                    if not (rtl_lhs.abstract_divs or rtl_lhs.abstract_muls or spec_divs or spec_muls):
                        s = z3.SolverFor("QF_BV")
                        s.set(timeout=min(1000, max(100, int(timeout_ms))))
                        s.add(*assumes_bv, lhs_bv != exp_bv)
                        if s.check() == z3.sat:
                            cex_model = _format_z3_model(s.model(), diag_map)
                    break
                continue

            # Form 3: General BV predicate
            if abstract_wide:
                # General predicates evaluate concretely unless matched by Form 1/2
                continue
            rw_e, bvars_e, d_e = _ast_to_bvars(expr_ast)
            diag_map.update(d_e)
            goal_bv = _to_z3_bv(rw_e, bvars_e, allow_bool=True)
            s = z3.SolverFor("QF_BV")
            s.set(timeout=max(50, int(timeout_ms)))
            s.add(*assumes_bv, z3.Not(goal_bv))
            r = s.check()
            if r == z3.unsat:
                proved_bv = True
                break
            fail_reason = f"QF_BV predicate returned {r}"
            if r == z3.sat:
                cex_model = _format_z3_model(s.model(), diag_map)
            break
        except WordSmtUnsupported as exc:
            if abstract_wide:
                continue
            return None, f"unsupported BV expression: {exc}", None

    if not proved_bv:
        return None, fail_reason, cex_model

    # Soundly lift proved BV fact into `QF_NRA` integer arithmetic!
    fact = _ProvedFact(name=step_name, kind="bv")
    if not assume_asts and lhs_sig is not None and rhs_sig is not None and lhs_sig.width == rhs_sig.width and lhs_sig.signed == rhs_sig.signed:
        fact.unconditional_eq = (lhs_sig.key, rhs_sig.key)

    try:
        used_keys: set[tuple[Any, ...]] = set()
        assume_aux: list[Any] = []
        assume_div_obligs: list[Any] = []
        assume_reals: list[Any] = []
        for idx, a_ast in enumerate(assume_asts):
            assume_reals.append(
                env.ast_to_real(a_ast, default_side, assume_aux, assume_div_obligs, used_keys, allow_bool=True, tag=f"ba{idx}")
            )

        goal_aux: list[Any] = []
        goal_div_obligs: list[Any] = []
        trunc_obligs: list[Any] = []
        if used_trunc_lhs is not None and used_trunc_rhs_ast is not None:
            lhs_r = env.get_real_var(used_trunc_lhs, used_keys)
            rhs_r = env.ast_to_real(used_trunc_rhs_ast, default_side, goal_aux, goal_div_obligs, used_keys, allow_bool=False, tag="bg")
            if used_trunc_lhs.signed:
                lo_t = -(1 << (used_trunc_lhs.width - 1))
                hi_t = (1 << (used_trunc_lhs.width - 1)) - 1
            else:
                lo_t = 0
                hi_t = (1 << used_trunc_lhs.width) - 1
            trunc_obligs.append(rhs_r >= z3.RealVal(lo_t))
            trunc_obligs.append(rhs_r <= z3.RealVal(hi_t))
            goal_r = lhs_r == rhs_r
        else:
            goal_r = env.ast_to_real(expr_ast, default_side, goal_aux, goal_div_obligs, used_keys, allow_bool=True, tag="bg")

        # Guard auxiliary floor-div/mod constraints by `assume_div_obligs + assume_reals + goal_div_obligs`
        # so they are unconditionally satisfiable for EVERY real circuit input/output tuple!
        formulas: list[Any] = []
        if assume_aux:
            formulas.append(_guarded_implication(z3, assume_div_obligs, z3.And(*assume_aux)))
        aux_guards = list(assume_div_obligs) + list(assume_reals) + list(goal_div_obligs)
        if goal_aux:
            formulas.append(_guarded_implication(z3, aux_guards, z3.And(*goal_aux)))
        full_guards = aux_guards + trunc_obligs
        formulas.append(_guarded_implication(z3, full_guards, goal_r))

        fact.math_formulas = formulas
        fact.sig_keys = used_keys
        fact.math_liftable = True
    except WordSmtUnsupported:
        fact.math_liftable = False

    return fact, None, None


def _execute_eval_step(
    env: _LemmaEnv,
    step_name: str,
    sig_sel: str,
    lo: int,
    hi: int,
    expr_ast: Any,
    default_side: str | None,
    deadline: float,
) -> tuple[_ProvedFact | None, str | None, dict[str, str] | None]:
    """Exhaustively verify `expr` over concrete integer interval `[lo, hi]` on real RTLIL."""
    z3 = env.z3
    if type(lo) is not int or type(hi) is not int or hi < lo or (hi - lo + 1) > MAX_EVAL_RANGE:
        return None, f"eval range [{lo}, {hi}] invalid or exceeds {MAX_EVAL_RANGE}", None
    sref = env.resolve_signal(sig_sel, default_side)
    if sref.signed:
        min_v, max_v = -(1 << (sref.width - 1)), (1 << (sref.width - 1)) - 1
    else:
        min_v, max_v = 0, (1 << sref.width) - 1
    if lo < min_v or hi > max_v:
        return None, f"eval range [{lo}, {hi}] outside {sref.label} domain [{min_v}, {max_v}]", None

    # Collect all signals referenced in `expr_ast`
    refs: list[_SigRef] = []
    _collect_ast_signals(expr_ast, env, default_side, refs)
    base_targets: dict[tuple[Any, ...], _SigRef] = {}
    cand_targets: dict[tuple[Any, ...], _SigRef] = {}
    for r in refs:
        if r.key == sref.key or r.const_val is not None:
            continue
        if r.side == "pi":
            return None, f"eval step over {sref.label} cannot depend on unbound primary input {r.label}", None
        if r.side == "base":
            if sref.side == "cand":
                return None, f"eval step on candidate signal {sref.label} cannot evaluate baseline signal {r.label}", None
            base_targets[r.key] = r
        elif r.side == "cand":
            if sref.side == "base":
                return None, f"eval step on baseline signal {sref.label} cannot evaluate candidate signal {r.label}", None
            cand_targets[r.key] = r

    def _sxt_val(raw: int, w: int, signed: bool) -> int:
        if signed and w > 0 and ((raw >> (w - 1)) & 1):
            return raw - (1 << w)
        return raw

    b_out_map = {str(i): list(r.bits) for i, r in enumerate(base_targets.values())}
    b_keys = list(base_targets.keys())
    b_refs = list(base_targets.values())
    c_out_map = {str(i): list(r.bits) for i, r in enumerate(cand_targets.values())}
    c_keys = list(cand_targets.keys())
    c_refs = list(cand_targets.values())
    base_bind_bits = tuple(env.mod_base["ports"][sref.label]["bits"]) if sref.side == "pi" else sref.bits
    cand_bind_bits = tuple(env.mod_cand["ports"][sref.label]["bits"]) if sref.side == "pi" else sref.bits

    for v in range(lo, hi + 1):
        if time.monotonic() >= deadline:
            return None, "deadline during eval step", None
        raw_v = v & ((1 << sref.width) - 1)
        sig_vals: dict[tuple[Any, ...], int] = {sref.key: v}
        try:
            if b_out_map:
                res_b = _concrete_eval_rtlil(env.mod_base, {base_bind_bits: raw_v}, b_out_map)
                for idx, (k, r) in enumerate(zip(b_keys, b_refs)):
                    sig_vals[k] = _sxt_val(res_b[str(idx)], r.width, r.signed)
            if c_out_map:
                res_c = _concrete_eval_rtlil(env.mod_cand, {cand_bind_bits: raw_v}, c_out_map)
                for idx, (k, r) in enumerate(zip(c_keys, c_refs)):
                    sig_vals[k] = _sxt_val(res_c[str(idx)], r.width, r.signed)
            ok = bool(_eval_concrete_ast(expr_ast, env, default_side, sig_vals))
        except WordSmtUnsupported as exc:
            return None, f"eval failed at {sref.label}={v}: {exc}", {sref.label: str(v)}
        if not ok:
            cex = {sref.label: str(v)}
            for k, r in list(base_targets.items()) + list(cand_targets.items()):
                if k in sig_vals:
                    cex[r.label] = str(sig_vals[k])
            return None, f"eval counterexample at {sref.label}={v}", cex

    # Lift proved interval fact `(lo <= sref <= hi) => expr` to `QF_NRA`
    fact = _ProvedFact(name=step_name, kind="eval")
    try:
        used_keys: set[tuple[Any, ...]] = set()
        sig_r = env.get_real_var(sref, used_keys)
        goal_aux: list[Any] = []
        goal_div_obligs: list[Any] = []
        goal_r = env.ast_to_real(expr_ast, default_side, goal_aux, goal_div_obligs, used_keys, allow_bool=True, tag="ev")
        interval_guard = [sig_r >= z3.RealVal(lo), sig_r <= z3.RealVal(hi)]
        formulas: list[Any] = []
        if goal_aux:
            formulas.append(_guarded_implication(z3, interval_guard + goal_div_obligs, z3.And(*goal_aux)))
        formulas.append(_guarded_implication(z3, interval_guard + goal_div_obligs, goal_r))
        fact.math_formulas = formulas
        fact.sig_keys = used_keys
        fact.math_liftable = True
    except WordSmtUnsupported as exc:
        return None, f"eval expression cannot lift to math: {exc}", None
    return fact, None, None


def _select_using_facts(env: _LemmaEnv, using_patterns: list[str] | None) -> list[_ProvedFact]:
    if using_patterns is None:
        # Default: all previously proved math-liftable facts (clean for concise proofs)
        return [env.facts[nm] for nm in env.fact_order if env.facts[nm].math_liftable]
    selected: list[_ProvedFact] = []
    seen: set[str] = set()
    for pat in using_patterns:
        matched_any = False
        if any(ch in pat for ch in "*?["):
            for nm in env.fact_order:
                if fnmatch.fnmatchcase(nm, pat):
                    matched_any = True
                    if nm not in seen:
                        f = env.facts[nm]
                        if not f.math_liftable:
                            raise WordSmtUnsupported(f"fact {nm!r} uses bitwise ops and cannot be used in math")
                        seen.add(nm)
                        selected.append(f)
        else:
            if pat not in env.facts:
                raise WordSmtUnsupported(f"unknown fact {pat!r} in using")
            matched_any = True
            if pat not in seen:
                f = env.facts[pat]
                if not f.math_liftable:
                    raise WordSmtUnsupported(f"fact {pat!r} uses bitwise ops and cannot be used in math")
                seen.add(pat)
                selected.append(f)
        if not matched_any:
            raise WordSmtUnsupported(f"using pattern {pat!r} matched no proved facts")
    return selected


class _NonIntegerReal(Exception):
    """Raised when a Z3 Real AST contains non-integer constants or ops incompatible with QF_NIA."""


def _int_strengthen_z3(z3: Any, expr: Any) -> Any:
    """Soundly tighten positive-polarity strict integer inequalities for `QF_NRA`."""
    kind = expr.decl().kind()
    if kind == z3.Z3_OP_AND:
        return z3.And(*[_int_strengthen_z3(z3, ch) for ch in expr.children()])
    if kind == z3.Z3_OP_LT:
        a, b = expr.children()
        if z3.is_real(a) or z3.is_int(a):
            return a + 1 <= b
    if kind == z3.Z3_OP_GT:
        a, b = expr.children()
        if z3.is_real(a) or z3.is_int(a):
            return a >= b + 1
    if kind == z3.Z3_OP_NOT:
        inner = expr.children()[0]
        if inner.decl().kind() == z3.Z3_OP_EQ:
            a, b = inner.children()
            if z3.is_real(a) or z3.is_int(a):
                return z3.Or(a + 1 <= b, b + 1 <= a)
    if kind == z3.Z3_OP_DISTINCT and len(expr.children()) == 2:
        a, b = expr.children()
        if z3.is_real(a) or z3.is_int(a):
            return z3.Or(a + 1 <= b, b + 1 <= a)
    return expr


def _real_expr_to_int(z3: Any, expr: Any, memo: dict[int, Any]) -> Any:
    """Translate a pure-integer Z3 `Real`/`Bool` formula into exact `QF_NIA` `Int`/`Bool`."""
    eid = expr.get_id()
    cached = memo.get(eid)
    if cached is not None:
        return cached
    if z3.is_true(expr) or z3.is_false(expr) or z3.is_int_value(expr):
        memo[eid] = expr
        return expr
    if z3.is_rational_value(expr):
        if expr.denominator_as_long() != 1:
            raise _NonIntegerReal("non-integer rational literal")
        val = z3.IntVal(expr.numerator_as_long())
        memo[eid] = val
        return val
    kind = expr.decl().kind()
    if z3.is_const(expr) and kind == z3.Z3_OP_UNINTERPRETED:
        if z3.is_real(expr):
            val = z3.Int(expr.decl().name())
        elif z3.is_bool(expr) or z3.is_int(expr):
            val = expr
        else:
            raise _NonIntegerReal(f"unsupported const sort {expr.sort()}")
        memo[eid] = val
        return val
    ch = [_real_expr_to_int(z3, c, memo) for c in expr.children()]
    if kind == z3.Z3_OP_ADD:
        res = ch[0]
        for c in ch[1:]:
            res = res + c
    elif kind == z3.Z3_OP_SUB:
        res = ch[0] - ch[1]
    elif kind == z3.Z3_OP_UMINUS:
        res = -ch[0]
    elif kind == z3.Z3_OP_MUL:
        res = ch[0]
        for c in ch[1:]:
            res = res * c
    elif kind == z3.Z3_OP_LE:
        res = ch[0] <= ch[1]
    elif kind == z3.Z3_OP_LT:
        res = ch[0] < ch[1]
    elif kind == z3.Z3_OP_GE:
        res = ch[0] >= ch[1]
    elif kind == z3.Z3_OP_GT:
        res = ch[0] > ch[1]
    elif kind == z3.Z3_OP_EQ:
        res = ch[0] == ch[1]
    elif kind == z3.Z3_OP_DISTINCT:
        res = z3.Distinct(*ch)
    elif kind == z3.Z3_OP_AND:
        res = z3.And(*ch)
    elif kind == z3.Z3_OP_OR:
        res = z3.Or(*ch)
    elif kind == z3.Z3_OP_NOT:
        res = z3.Not(ch[0])
    elif kind == z3.Z3_OP_IMPLIES:
        res = z3.Implies(ch[0], ch[1])
    elif kind == z3.Z3_OP_ITE:
        res = z3.If(ch[0], ch[1], ch[2])
    else:
        raise _NonIntegerReal(f"unsupported op kind {kind}")
    memo[eid] = res
    return res


def _z3_prove_integer_step(
    z3: Any,
    assumptions: list[Any],
    goal_r: Any,
    timeout_ms: int,
) -> tuple[Any, Any, bool]:
    """Prove `assumptions => goal_r` over integers via fast `QF_NRA` + exact `QF_NIA` fallback.

    Returns `(z3_status, model_or_none, used_int_model)`.
    Soundness: every signal and div/mod auxiliary variable in `lemma_kernel` is an exact integer;
    both positive-polarity `<` tightening and exact `QF_NIA` discharge preserve 100% soundness over Z.
    """
    strong_assumps = [_int_strengthen_z3(z3, a) for a in assumptions]
    s = z3.SolverFor("QF_NRA")
    s.set(timeout=max(50, int(timeout_ms)))
    s.add(*strong_assumps)
    s.add(_int_negate_z3(goal_r))
    res = s.check()
    if res == z3.unsat:
        return z3.unsat, None, False
    nra_model = s.model() if res == z3.sat else None
    if res == z3.sat:
        # Spurious fractional/continuous counterexample (e.g. `2^62 + 1/4`): verify over exact integers `QF_NIA`.
        try:
            memo: dict[int, Any] = {}
            int_assumps = [_real_expr_to_int(z3, a, memo) for a in assumptions]
            int_goal = _real_expr_to_int(z3, goal_r, memo)
            si = z3.SolverFor("QF_NIA")
            si.set(timeout=max(50, min(int(timeout_ms), 2500)))
            si.add(*int_assumps)
            si.add(z3.Not(int_goal))
            res_i = si.check()
            if res_i == z3.unsat:
                return z3.unsat, None, False
            if res_i == z3.sat:
                return z3.sat, si.model(), True
        except _NonIntegerReal:
            pass
    return res, nra_model, False


def _execute_math_step(
    env: _LemmaEnv,
    step_name: str,
    expr_ast: Any,
    assume_asts: list[Any],
    using_patterns: list[str] | None,
    default_side: str | None,
    timeout_ms: int,
) -> tuple[_ProvedFact | None, str | None, dict[str, str] | None]:
    """Certify a pure integer/real deduction step in Z3 `QF_NRA` strictly from proved facts."""
    z3 = env.z3
    try:
        used_facts = _select_using_facts(env, using_patterns)
        used_keys: set[tuple[Any, ...]] = set()
        for f in used_facts:
            used_keys |= f.sig_keys

        # Track keys directly referenced in THIS step's `assume` and `expr` separately
        # so downstream steps don't inherit hundreds of dead intermediate variables!
        own_keys: set[tuple[Any, ...]] = set()
        assume_aux: list[Any] = []
        assume_div_obligs: list[Any] = []
        assume_reals: list[Any] = []
        for idx, a_ast in enumerate(assume_asts):
            assume_reals.append(
                env.ast_to_real(a_ast, default_side, assume_aux, assume_div_obligs, own_keys, allow_bool=True, tag=f"ma{idx}")
            )

        goal_aux: list[Any] = []
        goal_div_obligs: list[Any] = []
        goal_r = env.ast_to_real(expr_ast, default_side, goal_aux, goal_div_obligs, own_keys, allow_bool=True, tag="mg")
        used_keys |= own_keys
    except WordSmtUnsupported as exc:
        return None, str(exc), None

    assumptions: list[Any] = env.domain_bounds_for(used_keys)
    for f in used_facts:
        assumptions.extend(f.math_formulas)

    # Check any division obligations in `assume` BEFORE assuming `assume_aux`
    if assume_div_obligs:
        fail_idx = _z3_nra_prove_all(assumptions, assume_div_obligs, timeout_ms)
        if fail_idx is not None:
            return None, f"unproved divisor/sign obligation in assume (#{fail_idx})", None

    assumptions.extend(assume_aux)
    assumptions.extend(assume_reals)

    # Check any division obligations in `expr` BEFORE using `goal_aux`
    if goal_div_obligs:
        fail_idx = _z3_nra_prove_all(assumptions, goal_div_obligs, timeout_ms)
        if fail_idx is not None:
            return None, f"unproved divisor/sign obligation in goal (#{fail_idx})", None

    assumptions.extend(goal_aux)

    res, model, used_int_model = _z3_prove_integer_step(z3, assumptions, goal_r, timeout_ms)
    if res != z3.unsat:
        cex = None
        if res == z3.sat and model is not None:
            if used_int_model:
                diag_terms = {
                    env.sig_meta[k].label: z3.Int(env.real_vars[k].decl().name())
                    for k in own_keys if k in env.real_vars and k in env.sig_meta
                }
            else:
                diag_terms = {
                    env.sig_meta[k].label: env.real_vars[k]
                    for k in own_keys if k in env.real_vars and k in env.sig_meta
                }
            cex = _format_z3_model(model, diag_terms)
        return None, f"QF_NRA returned {res}", cex

    # Record certified guarded math fact (only carrying `own_keys`!)
    fact = _ProvedFact(name=step_name, kind="math")
    stored: list[Any] = []
    if assume_aux:
        stored.append(_guarded_implication(z3, assume_div_obligs, z3.And(*assume_aux)))
    if goal_aux:
        stored.append(_guarded_implication(z3, list(assume_reals) + list(goal_div_obligs), z3.And(*goal_aux)))
    stored.append(_guarded_implication(z3, assume_reals, goal_r))
    fact.math_formulas = stored
    fact.sig_keys = own_keys
    fact.math_liftable = True
    return fact, None, None


def execute_lemma_proof(
    baseline_verilog: str,
    candidate_verilog: str,
    proof_spec: dict,
    timeout: float,
    *,
    top: str = "top",
    legal: dict[str, list[int]] | None = None,
) -> dict:
    """Independently certify an untrusted `strategy.proof` lemma list against real Yosys RTLIL."""
    started = time.monotonic()
    try:
        import z3
    except ImportError:
        return {
            "status": "unknown",
            "method": "lcf-lemma-kernel",
            "reason": "z3-solver Python package unavailable",
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }

    deadline = started + timeout
    apply_z3_memory_limit(z3)

    mem_err = check_memory_guard()
    if mem_err:
        return {
            "status": "unknown",
            "method": "lcf-lemma-kernel",
            "reason": mem_err,
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }

    try:
        mod_base = elaborate_closed_word_json(
            baseline_verilog, min(max(0.0, deadline - time.monotonic()) * 0.45, 60.0), top=top
        )
        mod_cand = elaborate_closed_word_json(
            candidate_verilog, min(max(0.0, deadline - time.monotonic()) * 0.50, 60.0), top=top
        )
    except (OSError, ValueError, TimeoutError, WordSmtUnsupported) as exc:
        return {
            "status": "unknown",
            "method": "lcf-lemma-kernel",
            "reason": f"word elaboration failed: {exc}"[:400],
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }

    if module_port_interface(mod_base) != module_port_interface(mod_cand):
        return {
            "status": "refuted",
            "method": "lcf-lemma-kernel-interface",
            "reason": "port interface mismatch between baseline and candidate",
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }

    _in_w, out_words = module_words(mod_base)
    out_unknown = [{"po": w.name, "width": w.width, "status": "unknown"} for w in out_words]

    defs = proof_spec.get("defs") or {}
    signed = set(proof_spec.get("signed") or [])
    steps = proof_spec.get("steps") or []

    try:
        env = _LemmaEnv(mod_base, mod_cand, defs, signed, legal)
    except WordSmtUnsupported as exc:
        return {
            "status": "unknown",
            "method": "lcf-lemma-kernel",
            "reason": f"invalid proof defs: {exc}"[:400],
            "outputs": out_unknown,
            "seconds": round(time.monotonic() - started, 4),
        }

    proved_summary: list[str] = []
    expanded_total = 0

    for s_idx, step in enumerate(steps):
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            return {
                "status": "unknown",
                "method": "lcf-lemma-kernel",
                "proved_steps": proved_summary,
                "failed_step": step.get("name", f"step_{s_idx}"),
                "reason": "deadline reached",
                "outputs": out_unknown,
                "seconds": round(time.monotonic() - started, 4),
            }
        if (s_idx & 7) == 0:
            mem_err = check_memory_guard()
            if mem_err:
                return {
                    "status": "unknown",
                    "method": "lcf-lemma-kernel",
                    "proved_steps": proved_summary,
                    "failed_step": step.get("name", f"step_{s_idx}"),
                    "reason": mem_err,
                    "outputs": out_unknown,
                    "seconds": round(time.monotonic() - started, 4),
                }

        kind = step.get("kind")
        base_name = step.get("name") or f"step_{s_idx}"
        default_side = step.get("side")
        if default_side in ("baseline", "base"):
            default_side = "base"
        elif default_side in ("candidate", "cand"):
            default_side = "cand"
        else:
            default_side = None

        try:
            loop_envs = _expand_for_spec(step.get("for"))
        except WordSmtUnsupported as exc:
            return {
                "status": "unknown",
                "method": "lcf-lemma-kernel",
                "proved_steps": proved_summary,
                "failed_step": base_name,
                "reason": str(exc)[:400],
                "outputs": out_unknown,
                "seconds": round(time.monotonic() - started, 4),
            }

        expanded_total += len(loop_envs)
        if expanded_total > MAX_PROOF_EXPANDED_STEPS:
            return {
                "status": "unknown",
                "method": "lcf-lemma-kernel",
                "proved_steps": proved_summary,
                "failed_step": base_name,
                "reason": f"expanded proof steps exceed limit ({MAX_PROOF_EXPANDED_STEPS})",
                "outputs": out_unknown,
                "seconds": round(time.monotonic() - started, 4),
            }

        is_loop = len(loop_envs) > 1 or bool(step.get("for"))
        loop_ok = 0

        for iter_idx, lenv in enumerate(loop_envs):
            rem = deadline - time.monotonic()
            if rem <= 0.2:
                return {
                    "status": "unknown",
                    "method": "lcf-lemma-kernel",
                    "proved_steps": proved_summary,
                    "failed_step": f"{base_name}[{iter_idx}]",
                    "reason": "deadline reached inside loop",
                    "outputs": out_unknown,
                    "seconds": round(time.monotonic() - started, 4),
                }

            inst_name = _subst_template(base_name, lenv)
            if is_loop and inst_name == base_name:
                suffix = "_".join(str(v) for v in lenv.values())
                inst_name = f"{base_name}_{suffix}"
            if inst_name in env.facts:
                return {
                    "status": "unknown",
                    "method": "lcf-lemma-kernel",
                    "proved_steps": proved_summary,
                    "failed_step": inst_name,
                    "reason": f"duplicate fact name {inst_name!r}",
                    "outputs": out_unknown,
                    "seconds": round(time.monotonic() - started, 4),
                }

            raw_assume = step.get("assume")
            if isinstance(raw_assume, str):
                assume_strs = [_subst_template(raw_assume, lenv)]
            elif isinstance(raw_assume, list):
                assume_strs = [_subst_template(a, lenv) for a in raw_assume]
            else:
                assume_strs = []

            expr_str = _subst_template(step["expr"], lenv)
            try:
                expr_ast = env.expand_macros(parse_lemma_expr(expr_str))
                assume_asts = [env.expand_macros(parse_lemma_expr(a)) for a in assume_strs]
            except WordSmtUnsupported as exc:
                return {
                    "status": "unknown",
                    "method": "lcf-lemma-kernel",
                    "proved_steps": proved_summary,
                    "failed_step": inst_name,
                    "reason": f"expression parse error: {exc}"[:400],
                    "outputs": out_unknown,
                    "seconds": round(time.monotonic() - started, 4),
                }

            per_step_ms = int(min(15_000.0, max(500.0, rem * 800.0)))
            if kind == "bv":
                cuts_raw = [_subst_template(c, lenv) for c in (step.get("cuts") or [])]
                fact, err, cex = _execute_bv_step(
                    env, inst_name, expr_ast, assume_asts, cuts_raw, default_side, per_step_ms
                )
            elif kind == "eval":
                sig_sel = _subst_template(step["signal"], lenv)
                rng = step["range"]
                fact, err, cex = _execute_eval_step(
                    env, inst_name, sig_sel, rng[0], rng[1], expr_ast, default_side, deadline
                )
            elif kind == "math":
                using_raw = step.get("using")
                using_pats = [_subst_template(u, lenv) for u in using_raw] if using_raw is not None else None
                fact, err, cex = _execute_math_step(
                    env, inst_name, expr_ast, assume_asts, using_pats, default_side, per_step_ms
                )
            else:
                fact, err, cex = None, f"unsupported step kind {kind!r}", None

            if fact is None:
                resp: dict[str, Any] = {
                    "status": "unknown",
                    "method": "lcf-lemma-kernel",
                    "proved_steps": proved_summary + ([f"{base_name} ({loop_ok}/{len(loop_envs)})"] if loop_ok else []),
                    "failed_step": inst_name,
                    "reason": (err or "step verification failed")[:500],
                    "outputs": out_unknown,
                    "seconds": round(time.monotonic() - started, 4),
                }
                if cex:
                    resp["counterexample"] = cex
                return resp

            env.facts[inst_name] = fact
            env.fact_order.append(inst_name)
            loop_ok += 1

        proved_summary.append(f"{base_name} ({loop_ok}/{len(loop_envs)})" if is_loop else base_name)

    # Final TCB gate: certify `base.<po> == cand.<po>` unconditionally for EVERY primary output!
    out_reports: list[dict[str, Any]] = []
    all_proved = True
    all_math_facts = [env.facts[nm] for nm in env.fact_order if env.facts[nm].math_liftable]
    uncond_bv_eqs = {f.unconditional_eq for f in env.facts.values() if f.unconditional_eq is not None}

    for w in out_words:
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            all_proved = False
            out_reports.append({"po": w.name, "width": w.width, "status": "unknown", "reason": "deadline"})
            continue

        b_ref = env.resolve_signal(f"base.{w.name}", None)
        c_ref = env.resolve_signal(f"cand.{w.name}", None)

        # Fast path 1: directly proved by an unconditional `bv` equality fact!
        if (b_ref.key, c_ref.key) in uncond_bv_eqs or (c_ref.key, b_ref.key) in uncond_bv_eqs:
            out_reports.append({"po": w.name, "width": w.width, "status": "proved", "method": "lcf-bv-direct"})
            continue

        # Fast path 2: prove `base.<po> == cand.<po>` in `QF_NRA` from certified facts!
        used_keys: set[tuple[Any, ...]] = set()
        for f in all_math_facts:
            used_keys |= f.sig_keys
        b_rv = env.get_real_var(b_ref, used_keys)
        c_rv = env.get_real_var(c_ref, used_keys)

        # Try the last proved fact alone first (usually the concluding step `base.out0 == cand.out0`!),
        # then fall back to all proved math facts so the user doesn't even need a redundant final step.
        proved_po = False
        candidate_sets = ([all_math_facts[-1:]] if all_math_facts else []) + [all_math_facts]
        for fset in candidate_sets:
            fkeys: set[tuple[Any, ...]] = set()
            for f in fset:
                fkeys |= f.sig_keys
            fkeys.add(b_ref.key)
            fkeys.add(c_ref.key)
            assumps = env.domain_bounds_for(fkeys)
            for f in fset:
                assumps.extend(f.math_formulas)
            po_res, _, _ = _z3_prove_integer_step(
                z3, assumps, b_rv == c_rv, int(min(10_000.0, max(500.0, rem * 800.0)))
            )
            if po_res == z3.unsat:
                proved_po = True
                break
        if proved_po:
            out_reports.append({"po": w.name, "width": w.width, "status": "proved", "method": "lcf-lemma-kernel"})
        else:
            all_proved = False
            out_reports.append({
                "po": w.name,
                "width": w.width,
                "status": "unknown",
                "reason": f"proved facts do not entail base.{w.name} == cand.{w.name}",
            })

    if all_proved and time.monotonic() < deadline:
        return {
            "status": "proved",
            "method": "lcf-lemma-kernel",
            "proved_steps": proved_summary,
            "facts_certified": len(env.fact_order),
            "outputs": out_reports,
            "seconds": round(time.monotonic() - started, 4),
        }
    return {
        "status": "unknown",
        "method": "lcf-lemma-kernel",
        "proved_steps": proved_summary,
        "facts_certified": len(env.fact_order),
        "reason": "proved steps did not entail equivalence of all primary outputs",
        "outputs": out_reports,
        "seconds": round(time.monotonic() - started, 4),
    }


# ---------------------------------------------------------------------------
# 5. Stateful Trusted LCF Kernel Session (shared by RPC runner & static trace export)
# ---------------------------------------------------------------------------

def _normalize_side(side: str | None) -> str | None:
    if side in ("baseline", "base"):
        return "base"
    if side in ("candidate", "cand"):
        return "cand"
    return None


def _escape_glob_brackets(pat: str) -> str:
    out: list[str] = []
    for ch in pat:
        if ch == "[":
            out.append("[[]")
        elif ch == "]":
            out.append("[]]")
        else:
            out.append(ch)
    return "".join(out)


def _match_signal_pattern(clean: str, full: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    if fnmatch.fnmatchcase(clean, pattern) or fnmatch.fnmatchcase(full, pattern):
        return True
    if "[" in pattern or "]" in pattern:
        esc = _escape_glob_brackets(pattern)
        if fnmatch.fnmatchcase(clean, esc) or fnmatch.fnmatchcase(full, esc):
            return True
    if "*" not in pattern and "?" not in pattern:
        return pattern in clean or pattern in full
    return False


def _list_module_signals(
    mod: dict,
    side_prefix: str,
    *,
    pattern: str | None = None,
    limit: int = 200,
    include_internal: bool = False,
) -> list[dict[str, Any]]:
    """Read-only enumeration of real Yosys Stage-1 ports, nets, and optional `@cell[i].PIN`."""
    entries: list[dict[str, Any]] = []
    ports = mod.get("ports", {})
    netnames = mod.get("netnames", {})
    seen: set[str] = set()

    for pname, pinfo in sorted(ports.items()):
        clean = pname.lstrip("\\")
        full = f"{side_prefix}.{clean}"
        if not _match_signal_pattern(clean, full, pattern):
            continue
        seen.add(clean)
        entries.append({
            "name": full,
            "local_name": clean,
            "width": len(pinfo.get("bits", [])),
            "kind": f"port:{pinfo.get('direction', '')}",
        })

    if pattern and pattern.lstrip().startswith("@"):
        for cell_kind in ("div", "mul", "add", "sub", "mux"):
            ordered = _topological_cells_of_type(mod, "$" + cell_kind)
            for idx, (_cname, cell) in enumerate(ordered):
                for pin in ("A", "B", "S", "Y"):
                    bits = cell.get("connections", {}).get(pin)
                    if bits is None:
                        continue
                    sel = f"@{cell_kind}[{idx}].{pin}"
                    full = f"{side_prefix}.{sel}"
                    if not _match_signal_pattern(sel, full, pattern):
                        continue
                    entries.append({
                        "name": full,
                        "local_name": sel,
                        "width": len(bits),
                        "kind": f"cell:${cell_kind}",
                    })
                    if len(entries) >= limit:
                        return entries[:limit]
        return entries[:limit]

    for nname, ninfo in sorted(netnames.items()):
        clean = nname.lstrip("\\")
        if clean in seen:
            continue
        if not include_internal and clean.startswith("$"):
            continue
        full = f"{side_prefix}.{clean}"
        if not _match_signal_pattern(clean, full, pattern):
            continue
        entries.append({
            "name": full,
            "local_name": clean,
            "width": len(ninfo.get("bits", [])),
            "kind": "net",
        })
        if len(entries) >= limit:
            break
    return entries[:limit]


def _cells_summary(mod: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for cell_kind in ("div", "mul", "add", "sub", "mux"):
        n = len(_topological_cells_of_type(mod, "$" + cell_kind))
        if n:
            out[f"@{cell_kind}"] = n
    return out


class LemmaKernelSession:
    """Stateful LCF trusted kernel for interactive / RPC proof elaboration + static trace export.

    Soundness invariant:
      - Only `prove_bv`, `prove_eval`, and `prove_math` can insert entries into `self.env.facts`.
      - Every accepted step is recorded as a flat declarative `strategy.proof` step dict so
        `finalize()` emits a self-contained static JSON proof term (`recorded_proof_strategy`)
        that independent `certify_proof` replay checks WITHOUT executing any user Python.
      - Final `status="proved"` is issued ONLY when EVERY primary output port is certified
        `base.<po> == cand.<po>` unconditionally within deadline.
    """

    def __init__(
        self,
        baseline_verilog: str,
        candidate_verilog: str,
        timeout: float,
        *,
        top: str = "top",
        legal: dict[str, list[int]] | None = None,
        max_steps: int = MAX_PROOF_EXPANDED_STEPS,
    ) -> None:
        try:
            import z3
        except ImportError as exc:
            raise RuntimeError("z3-solver Python package unavailable") from exc

        self.started = time.monotonic()
        self.deadline = self.started + timeout
        self.max_steps = min(MAX_PROOF_EXPANDED_STEPS, max(1, int(max_steps)))
        self.legal = legal or {}
        apply_z3_memory_limit(z3)

        mem_err = check_memory_guard()
        if mem_err:
            raise RuntimeError(mem_err)

        self.mod_base = elaborate_closed_word_json(
            baseline_verilog, min(max(0.0, self.remaining()) * 0.45, 60.0), top=top
        )
        self.mod_cand = elaborate_closed_word_json(
            candidate_verilog, min(max(0.0, self.remaining()) * 0.50, 60.0), top=top
        )
        self.interface_match = module_port_interface(self.mod_base) == module_port_interface(self.mod_cand)
        self.in_words, self.out_words = module_words(self.mod_base)
        self.env = _LemmaEnv(self.mod_base, self.mod_cand, {}, set(), legal)

        self.recorded_defs: dict[str, str] = {}
        self.recorded_signed: list[str] = []
        self.recorded_steps: list[dict[str, Any]] = []
        self.step_by_name: dict[str, dict[str, Any]] = {}
        self.step_deps: dict[str, list[str] | None] = {}
        self._auto_counter = 0

    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def _next_name(self, name: str | None, kind: str) -> str:
        if name is not None:
            if not isinstance(name, str) or not 1 <= len(name) <= 256:
                raise WordSmtUnsupported("fact name must be a non-empty string (<=256 chars)")
            if name in self.env.facts:
                raise WordSmtUnsupported(f"duplicate fact name {name!r}")
            return name
        while True:
            self._auto_counter += 1
            cand = f"{kind}_{self._auto_counter}"
            if cand not in self.env.facts:
                return cand

    def _preflight_step(self) -> int:
        rem = self.remaining()
        if rem <= 0.2:
            raise TimeoutError("LCF kernel deadline reached")
        if len(self.recorded_steps) >= self.max_steps:
            raise WordSmtUnsupported(f"proof steps exceed kernel limit ({self.max_steps})")
        if (len(self.recorded_steps) & 7) == 0:
            mem_err = check_memory_guard()
            if mem_err:
                raise MemoryError(mem_err)
        return int(min(15_000.0, max(500.0, rem * 800.0)))

    # -- Read-only introspection (never mutates trusted fact table) --

    def ports_info(self) -> dict[str, Any]:
        return {
            "inputs": [{"name": w.name, "width": w.width} for w in self.in_words],
            "outputs": [{"name": w.name, "width": w.width} for w in self.out_words],
            "base_cells": _cells_summary(self.mod_base),
            "cand_cells": _cells_summary(self.mod_cand),
        }

    def list_signals(
        self,
        side: str,
        *,
        pattern: str | None = None,
        limit: int = 200,
        include_internal: bool = False,
    ) -> list[dict[str, Any]]:
        sd = _normalize_side(side)
        if sd not in ("base", "cand"):
            raise WordSmtUnsupported(f"side must be 'base' or 'cand', got {side!r}")
        mod = self.mod_base if sd == "base" else self.mod_cand
        eff_lim = max(1, min(1000, int(limit)))
        return _list_module_signals(mod, sd, pattern=pattern, limit=eff_lim, include_internal=include_internal)

    def signal_width(self, selector: str, *, side: str | None = None) -> int:
        ref = self.env.resolve_signal(selector, _normalize_side(side))
        return ref.width

    # -- Definitions / Signed annotations --

    def define(self, name: str, expr: str) -> None:
        self.env.add_def(name, expr)
        self.recorded_defs[name] = expr.strip()

    def mark_signed(self, signals: list[str]) -> None:
        self.env.add_signed(signals)
        for s in signals:
            st = s.strip()
            if st not in self.recorded_signed:
                self.recorded_signed.append(st)

    # -- Three Trusted Inference Primitives --

    def prove_bv(
        self,
        expr: str,
        *,
        assume: list[str] | None = None,
        cuts: list[str] | None = None,
        side: str | None = None,
        name: str | None = None,
    ) -> tuple[str | None, str | None, dict[str, str] | None]:
        per_step_ms = self._preflight_step()
        inst_name = self._next_name(name, "bv")
        default_side = _normalize_side(side)
        assume_list = [a for a in (assume or []) if isinstance(a, str) and a.strip()]
        cuts_list = [c for c in (cuts or []) if isinstance(c, str) and c.strip()]
        expr_ast = self.env.expand_macros(parse_lemma_expr(expr))
        assume_asts = [self.env.expand_macros(parse_lemma_expr(a)) for a in assume_list]
        fact, err, cex = _execute_bv_step(
            self.env, inst_name, expr_ast, assume_asts, cuts_list, default_side, per_step_ms
        )
        if fact is None:
            return None, err or "QF_BV step failed", cex
        self.env.facts[inst_name] = fact
        self.env.fact_order.append(inst_name)
        rec: dict[str, Any] = {"name": inst_name, "kind": "bv", "expr": expr}
        if default_side is not None:
            rec["side"] = default_side
        if cuts_list:
            rec["cuts"] = cuts_list
        if assume_list:
            rec["assume"] = assume_list
        self.recorded_steps.append(rec)
        self.step_by_name[inst_name] = rec
        self.step_deps[inst_name] = []
        return inst_name, None, None

    def prove_eval(
        self,
        signal: str,
        lo: int,
        hi: int,
        expr: str,
        *,
        side: str | None = None,
        name: str | None = None,
    ) -> tuple[str | None, str | None, dict[str, str] | None]:
        self._preflight_step()
        inst_name = self._next_name(name, "eval")
        default_side = _normalize_side(side)
        expr_ast = self.env.expand_macros(parse_lemma_expr(expr))
        fact, err, cex = _execute_eval_step(
            self.env, inst_name, signal, int(lo), int(hi), expr_ast, default_side, self.deadline
        )
        if fact is None:
            return None, err or "eval step failed", cex
        self.env.facts[inst_name] = fact
        self.env.fact_order.append(inst_name)
        rec: dict[str, Any] = {
            "name": inst_name,
            "kind": "eval",
            "signal": signal,
            "range": [int(lo), int(hi)],
            "expr": expr,
        }
        if default_side is not None:
            rec["side"] = default_side
        self.recorded_steps.append(rec)
        self.step_by_name[inst_name] = rec
        self.step_deps[inst_name] = []
        return inst_name, None, None

    def prove_math(
        self,
        expr: str,
        *,
        using: list[str] | None = None,
        assume: list[str] | None = None,
        side: str | None = None,
        name: str | None = None,
    ) -> tuple[str | None, str | None, dict[str, str] | None]:
        per_step_ms = self._preflight_step()
        inst_name = self._next_name(name, "math")
        default_side = _normalize_side(side)
        assume_list = [a for a in (assume or []) if isinstance(a, str) and a.strip()]
        using_list = list(using) if using is not None else None
        expr_ast = self.env.expand_macros(parse_lemma_expr(expr))
        assume_asts = [self.env.expand_macros(parse_lemma_expr(a)) for a in assume_list]
        fact, err, cex = _execute_math_step(
            self.env, inst_name, expr_ast, assume_asts, using_list, default_side, per_step_ms
        )
        if fact is None:
            return None, err or "QF_NRA step failed", cex
        # Resolve exact dependency names for lossless trace pruning
        resolved_deps = [f.name for f in _select_using_facts(self.env, using_list)]
        self.env.facts[inst_name] = fact
        self.env.fact_order.append(inst_name)
        rec: dict[str, Any] = {"name": inst_name, "kind": "math", "expr": expr, "using": resolved_deps}
        if default_side is not None:
            rec["side"] = default_side
        if assume_list:
            rec["assume"] = assume_list
        self.recorded_steps.append(rec)
        self.step_by_name[inst_name] = rec
        self.step_deps[inst_name] = resolved_deps
        return inst_name, None, None

    def _build_pruned_strategy(self, root_fact_names: list[str]) -> dict[str, Any] | None:
        """Export a minimal, self-contained declarative `strategy.proof` from certified roots."""
        keep: set[str] = set()
        stack = [nm for nm in root_fact_names if nm in self.step_by_name]
        while stack:
            cur = stack.pop()
            if cur in keep:
                continue
            keep.add(cur)
            deps = self.step_deps.get(cur)
            if deps is None:
                # Conservative fallback if any step had implicit dependencies
                keep = set(self.step_by_name.keys())
                break
            for d in deps:
                if d not in keep and d in self.step_by_name:
                    stack.append(d)
        pruned_steps = [st for st in self.recorded_steps if st["name"] in keep]
        if not pruned_steps:
            return None
        proof_obj: dict[str, Any] = {"steps": pruned_steps}
        if self.recorded_defs:
            proof_obj["defs"] = dict(self.recorded_defs)
        if self.recorded_signed:
            proof_obj["signed"] = list(self.recorded_signed)
        return {"schema": "netx.proof_strategy.v1", "proof": proof_obj}

    def finalize(self) -> dict[str, Any]:
        """Final TCB gate: certify `base.<po> == cand.<po>` unconditionally for EVERY primary output."""
        if not self.interface_match:
            return {
                "status": "refuted",
                "method": "lcf-python-kernel-interface",
                "reason": "port interface mismatch between baseline and candidate",
                "outputs": [],
                "seconds": round(time.monotonic() - self.started, 4),
            }

        z3 = self.env.z3
        out_reports: list[dict[str, Any]] = []
        all_proved = True
        root_facts: list[str] = []
        all_math_facts = [self.env.facts[nm] for nm in self.env.fact_order if self.env.facts[nm].math_liftable]
        uncond_bv_map: dict[tuple[tuple[Any, ...], tuple[Any, ...]], str] = {}
        for nm in self.env.fact_order:
            f = self.env.facts[nm]
            if f.unconditional_eq is not None:
                uncond_bv_map[f.unconditional_eq] = nm
                uncond_bv_map[(f.unconditional_eq[1], f.unconditional_eq[0])] = nm

        for w in self.out_words:
            rem = self.remaining()
            if rem <= 0.2:
                all_proved = False
                out_reports.append({"po": w.name, "width": w.width, "status": "unknown", "reason": "deadline"})
                continue

            b_ref = self.env.resolve_signal(f"base.{w.name}", None)
            c_ref = self.env.resolve_signal(f"cand.{w.name}", None)

            direct_nm = uncond_bv_map.get((b_ref.key, c_ref.key))
            if direct_nm is not None:
                root_facts.append(direct_nm)
                out_reports.append({"po": w.name, "width": w.width, "status": "proved", "method": "lcf-bv-direct"})
                continue

            proved_po = False
            candidate_sets: list[list[_ProvedFact]] = []
            if all_math_facts:
                candidate_sets.append(all_math_facts[-1:])
                if len(all_math_facts) > 1:
                    # Also try last 4 facts before falling back to all math facts
                    candidate_sets.append(all_math_facts[-4:])
                candidate_sets.append(all_math_facts)

            for fset in candidate_sets:
                fkeys: set[tuple[Any, ...]] = set()
                for f in fset:
                    fkeys |= f.sig_keys
                b_rv = self.env.get_real_var(b_ref, fkeys)
                c_rv = self.env.get_real_var(c_ref, fkeys)
                assumps = self.env.domain_bounds_for(fkeys)
                for f in fset:
                    assumps.extend(f.math_formulas)
                po_res, _, _ = _z3_prove_integer_step(
                    z3, assumps, b_rv == c_rv, int(min(10_000.0, max(500.0, rem * 800.0)))
                )
                if po_res == z3.unsat:
                    proved_po = True
                    root_facts.extend(f.name for f in fset)
                    break

            if proved_po:
                out_reports.append({"po": w.name, "width": w.width, "status": "proved", "method": "lcf-python-kernel"})
            else:
                all_proved = False
                out_reports.append({
                    "po": w.name,
                    "width": w.width,
                    "status": "unknown",
                    "reason": f"proved facts do not entail base.{w.name} == cand.{w.name}",
                })

        if all_proved and time.monotonic() < self.deadline:
            res: dict[str, Any] = {
                "status": "proved",
                "method": "lcf-python-kernel",
                "facts_certified": len(self.env.fact_order),
                "outputs": out_reports,
                "seconds": round(time.monotonic() - self.started, 4),
            }
            recorded = self._build_pruned_strategy(root_facts)
            if recorded is not None:
                res["recorded_proof_strategy"] = recorded
                res["recorded_steps_count"] = len(recorded["proof"]["steps"])
            return res

        return {
            "status": "unknown",
            "method": "lcf-python-kernel",
            "facts_certified": len(self.env.fact_order),
            "reason": "proved facts did not entail equivalence of all primary outputs",
            "outputs": out_reports,
            "seconds": round(time.monotonic() - self.started, 4),
        }
