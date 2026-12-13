"""Sound word-level RTLIL -> SMT & declarative relational contract verification.

Provides three formally sound word-level verification capabilities WITHOUT bit-blasting
wide arithmetic operators (`$div`, `$mod`, `$mul`) to gate-level AIGs:

  1. `elaborate_closed_word_json`: Yosys Stage-1 word-level RTLIL elaboration with the
     exact same 2-state combinational closure checks as `rtl_text.lower_text` (`_binary`,
     `_check_connectivity`, and conservative bit-level DAG acyclicity).
  2. `smt_rtl_equiv_multi`: Multi-solver word-level SMT-LIB2 BV equivalence racing
     installed solvers (`bitwuzla`, `boolector`, `z3`, `cvc5`) with optional `legal`
     domain constraints and strict Stage-1 closure checks.
  3. `execute_contract_strategy`: Declarative unique relational contract & staged
     word-level induction verifier (`strategy.contract`) combining:
       - shared-cut equivalence (`PolynomialRTL` / multi-solver SMT / CEC),
       - exact mathematical uniqueness of `postcondition` over Z via Z3 `QF_NRA`
         (using sound integer-gap negation `int_not`),
       - per-side RTLIL certification (`bv_smt`, bounded `exhaustive_eval`,
         `staged_invariant` with EUF/congruence-abstracted `QF_BV` step checks +
         automatic cell-width overflow/nonzero-divisor obligations + `QF_NRA` induction,
         and exhaustive `cases` partitions).

Soundness invariant: NO untrusted hint, unproved case split, missing overflow/div0 check,
non-unique postcondition, or solver timeout ever promotes to `proved`.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait as cf_wait
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time
from typing import Any

from netx.circuit.netlist import Word
from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES, validate_rtl_text
from .cache import load_cached_word_json, store_cached_word_json
from .cec import YOSYS
from .elaborate import COMB_PROC, run_cancellable_cmd, run_yosys_verilog_with_fallback
from .rtl_text import (
    _COMB_PROC,
    _COMBINATIONAL,
    _PRIMITIVES,
    _binary,
    _check_connectivity,
    _read_verilog_with_v2005_fallback,
)


class WordSmtUnsupported(ValueError):
    """Raised when a circuit or expression falls outside the supported sound fragment."""


# ---------------------------------------------------------------------------
# 1. Stage-1 closed 2-state combinational word-level RTLIL elaboration
# ---------------------------------------------------------------------------

_BITWISE_CELLS = frozenset({
    "$not", "$and", "$or", "$xor", "$xnor", "$pos", "$mux", "$pmux", "$bwmux",
    "$slice", "$concat",
    "$_AND_", "$_OR_", "$_XOR_", "$_XNOR_", "$_NAND_", "$_NOR_",
    "$_NOT_", "$_BUF_", "$_ANDNOT_", "$_ORNOT_", "$_MUX_", "$_NMUX_",
})

_LOWER_TRIANGULAR_CELLS = frozenset({"$add", "$sub", "$neg", "$mul"})


def _check_word_bit_acyclicity(module: dict) -> None:
    """Conservative bit-level combinational acyclicity check on word-level Yosys JSON.

    Every genuine combinational loop in hardware is guaranteed to appear as a cycle
    in this dependency graph, while bit-sliced feedback (e.g. `a[i] = f(a[i-1])`)
    stays acyclic.
    """
    cells = module.get("cells", {})
    # Map each driven bit -> (cell_name, out_pos)
    bit_driver: dict[int, tuple[str, int]] = {}
    cell_in_bits: dict[str, list[int]] = {}
    cell_select_bits: dict[str, list[int]] = {}
    cell_data_in_lists: dict[str, list[list[Any]]] = {}

    for cname, cell in cells.items():
        pdirs = cell.get("port_directions", {})
        conns = cell.get("connections", {})
        all_ins: list[int] = []
        sel_ins: list[int] = []
        data_lists: list[list[Any]] = []
        for pin, bits in conns.items():
            pdir = pdirs.get(pin)
            if pdir == "output":
                for pos, b in enumerate(bits):
                    if type(b) is int:
                        bit_driver[b] = (cname, pos)
            elif pdir == "input":
                int_bits = [b for b in bits if type(b) is int]
                all_ins.extend(int_bits)
                if pin == "S":
                    sel_ins.extend(int_bits)
                else:
                    data_lists.append(bits)
        cell_in_bits[cname] = all_ins
        cell_select_bits[cname] = sel_ins
        cell_data_in_lists[cname] = data_lists

    def deps_of(bit: int) -> list[int]:
        entry = bit_driver.get(bit)
        if entry is None:
            return []
        cname, pos = entry
        ctype = cells[cname]["type"]
        if ctype in _BITWISE_CELLS:
            out: list[int] = list(cell_select_bits[cname])
            if ctype == "$pmux":
                width = len(cells[cname]["connections"]["Y"])
                a_bits = cells[cname]["connections"].get("A", ())
                if pos < len(a_bits) and type(a_bits[pos]) is int:
                    out.append(a_bits[pos])
                b_bits = cells[cname]["connections"].get("B", ())
                for k in range(pos, len(b_bits), width):
                    if type(b_bits[k]) is int:
                        out.append(b_bits[k])
                return out
            for dlist in cell_data_in_lists[cname]:
                if pos < len(dlist) and type(dlist[pos]) is int:
                    out.append(dlist[pos])
                elif dlist and len(dlist) < pos + 1:
                    # Sign/zero extension from MSB of narrower operand
                    msb = dlist[-1]
                    if type(msb) is int:
                        out.append(msb)
            return out
        if ctype in _LOWER_TRIANGULAR_CELLS:
            out = []
            for dlist in cell_data_in_lists[cname]:
                limit = min(len(dlist), pos + 1)
                for b in dlist[:limit]:
                    if type(b) is int:
                        out.append(b)
            return out
        return cell_in_bits[cname]

    state: dict[int, int] = {}  # 0 unvisited, 1 on stack, 2 done
    for root in bit_driver:
        if state.get(root, 0) != 0:
            continue
        stack: list[tuple[int, int, list[int]]] = [(root, 0, deps_of(root))]
        state[root] = 1
        while stack:
            node, idx, nbrs = stack[-1]
            if idx < len(nbrs):
                stack[-1] = (node, idx + 1, nbrs)
                nxt = nbrs[idx]
                st = state.get(nxt, 0)
                if st == 1:
                    raise ValueError(f"combinational loop detected in elaborated RTL at bit {nxt}")
                if st == 0 and nxt in bit_driver:
                    state[nxt] = 1
                    stack.append((nxt, 0, deps_of(nxt)))
            else:
                state[node] = 2
                stack.pop()


def elaborate_closed_word_json(
    text: str,
    timeout: float,
    *,
    top: str = "top",
    max_source_bytes: int = MAX_RTL_SOURCE_BYTES,
) -> dict:
    """Elaborate closed 2-state combinational Verilog to word-level Yosys JSON (NO techmap/aigmap)."""
    validate_rtl_text(text, max_source_bytes)
    if not re.fullmatch(r"[A-Za-z_$][\w$]*", top):
        raise ValueError("unsupported top module identifier")
    deadline = time.monotonic() + timeout
    rtl_sha = hashlib.sha256(text.encode()).hexdigest()
    cached_mod = load_cached_word_json(rtl_sha, top)
    if cached_mod is not None:
        if time.monotonic() >= deadline:
            raise TimeoutError("word RTL frontend deadline")
        return cached_mod

    def execute(script: str, cwd: Path) -> None:
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("word RTL frontend deadline")
        try:
            subprocess.run(
                [YOSYS, "-Q", "-q", "-p", script],
                cwd=cwd,
                check=True,
                capture_output=True,
                timeout=left,
            )
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError("word RTL frontend deadline") from exc
        except subprocess.CalledProcessError as exc:
            raise ValueError("RTL frontend: " + exc.stderr.decode(errors="replace")[-2000:]) from exc

    tail = (
        f"hierarchy -check -top {top}; {_COMB_PROC}; flatten -noscopeinfo; "
        "setattr -unset src; write_json design.json"
    )
    with tempfile.TemporaryDirectory(prefix="netx-word-json-") as td:
        root = Path(td)
        design_path = root / "design.json"
        (root / "candidate.v").write_text(text)
        _read_verilog_with_v2005_fallback(
            execute,
            "read_verilog -sv -icells candidate.v; " + tail,
            "read_verilog -icells candidate.v; " + tail,
            root,
        )
        parsed = json.loads(design_path.read_bytes())
        _binary(
            parsed,
            _COMBINATIONAL | _PRIMITIVES,
            stage="elaborated",
            check_netnames=True,
            sanitize_dead_pmux_a=True,
        )
        _check_connectivity(parsed, stage="elaborated")
        # Safe post-flatten constant propagation (NO techmap / NO aigmap) after strict
        # pre-optimization driver/undriven closure checks — folds cross-generate zero bits!
        execute(
            "read_json design.json; opt_expr -keepdc; setattr -unset src; write_json design.json",
            root,
        )
        parsed = json.loads(design_path.read_bytes())
        _binary(
            parsed,
            _COMBINATIONAL | _PRIMITIVES,
            stage="elaborated",
            check_netnames=True,
            sanitize_dead_pmux_a=True,
        )
        if top not in parsed.get("modules", {}):
            raise ValueError(f"top module {top!r} missing after elaboration")
        mod = parsed["modules"][top]
        _check_word_bit_acyclicity(mod)
        store_cached_word_json(rtl_sha, top, mod)
    if time.monotonic() >= deadline:
        raise TimeoutError("word RTL frontend deadline")
    return mod


def module_port_interface(mod: dict) -> set[tuple[str, int, bool]]:
    """Return `{(name, width, is_input)}` matching `_port_interface(Netlist)`."""
    out: set[tuple[str, int, bool]] = set()
    for pname, pinfo in mod.get("ports", {}).items():
        pdir = pinfo.get("direction")
        if pdir not in ("input", "output"):
            raise ValueError(f"unsupported port direction {pdir!r} on {pname!r}")
        out.add((pname, len(pinfo.get("bits", ())), pdir == "input"))
    return out


def module_words(mod: dict) -> tuple[list[Word], list[Word]]:
    """Build synthetic `Word` lists `(in_words, out_words)` for interface/SMT helpers."""
    in_w: list[Word] = []
    out_w: list[Word] = []
    for pname, pinfo in mod.get("ports", {}).items():
        bits = [int(b) if isinstance(b, int) else -1 for b in pinfo.get("bits", ())]
        if pinfo.get("direction") == "input":
            in_w.append(Word(pname, bits, True))
        elif pinfo.get("direction") == "output":
            out_w.append(Word(pname, bits, False))
    return in_w, out_w


# ---------------------------------------------------------------------------
# 2. Multi-solver word-level SMT-LIB2 equivalence (`bitwuzla`, `boolector`, `z3`, `cvc5`)
# ---------------------------------------------------------------------------

def discover_bv_smt_solvers() -> list[tuple[str, str]]:
    """Return available BV SMT-LIB2 solver binaries in priority order."""
    from netx.application.toolchain import ensure_tool_path, toolchain_dir

    ensure_tool_path()
    candidates = (
        ("bitwuzla", "NETX_BITWUZLA"),
        ("z3", "NETX_Z3"),
        ("cvc5", "NETX_CVC5"),
    )
    extra_dirs = (
        toolchain_dir() / "bin",
        Path.home() / ".local" / "bin",
        Path.home() / ".local" / "opt" / "oss-cad-suite" / "bin",
        Path("/opt/oss-cad-suite/bin"),
        Path("/usr/local/bin"),
    )
    found: list[tuple[str, str]] = []
    for name, env_key in candidates:
        path = os.environ.get(env_key) or shutil.which(name)
        if not path:
            for d in extra_dirs:
                cand = d / name
                if cand.is_file() and os.access(cand, os.X_OK):
                    path = str(cand)
                    break
        if path:
            found.append((name, path))
    return found


def _smt_bv_literal(val: int, width: int) -> str:
    mask = (1 << width) - 1
    return f"(_ bv{int(val) & mask} {width})"


def _solver_argv(name: str, binary: str, query_path: Path) -> list[str]:
    if name == "cvc5":
        return [binary, "--lang=smt2", str(query_path)]
    if name == "boolector":
        return [binary, "--smt2", str(query_path)]
    return [binary, str(query_path)]


def smt_rtl_equiv_multi(
    rtl_a: str,
    rtl_b: str,
    in_words: list[Word] | None,
    out_words: list[Word] | None,
    timeout: float,
    *,
    top: str = "top",
    legal: dict[str, list[int]] | None = None,
    validate_closure: bool = True,
) -> dict:
    """Multi-solver word-level SMT-LIB2 equivalence check (`bitwuzla`/`boolector`/`z3`/`cvc5`).

    Never bit-blasts to AIGs. Validates strict 2-state combinational closure on BOTH RTLs
    via `elaborate_closed_word_json` before racing installed BV SMT solvers.
    """
    started = time.monotonic()
    deadline = started + timeout
    solvers = discover_bv_smt_solvers()
    if not solvers or timeout <= 0.5:
        return {"status": "unknown", "reason": "no BV SMT solver available"}

    if validate_closure:
        try:
            mod_a = elaborate_closed_word_json(
                rtl_a, min(max(0.0, deadline - time.monotonic()) * 0.35, 30.0), top=top
            )
            mod_b = elaborate_closed_word_json(
                rtl_b, min(max(0.0, deadline - time.monotonic()) * 0.45, 30.0), top=top
            )
        except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
            return {"status": "unknown", "reason": f"word closure check failed: {exc}"[:300]}
        if module_port_interface(mod_a) != module_port_interface(mod_b):
            return {"status": "refuted", "method": "word-smt-interface", "reason": "port interface mismatch"}
        if in_words is None or out_words is None:
            in_words, out_words = module_words(mod_a)
        else:
            expected_iface = {(w.name, w.width, w.is_input) for w in in_words + out_words}
            if module_port_interface(mod_a) != expected_iface:
                return {"status": "refuted", "method": "word-smt-interface", "reason": "port interface mismatch"}
    elif in_words is None or out_words is None:
        return {"status": "unknown", "reason": "port words required when validate_closure=False"}

    left_rem = deadline - time.monotonic()
    if left_rem <= 0.3:
        return {"status": "unknown", "reason": "word-smt deadline"}

    with tempfile.TemporaryDirectory(prefix="netx-word-smt-") as td:
        root = Path(td)
        (root / "left.v").write_text(rtl_a)
        (root / "right.v").write_text(rtl_b)
        span = lambda n: f"[{n - 1}:0] " if n > 1 else ""
        esc = lambda n: "\\" + n + " "
        decls = [f"  input {span(w.width)}{esc(w.name)};" for w in in_words]
        out_wires = []
        diffs = []
        l_outs = []
        r_outs = []
        for idx, w in enumerate(out_words):
            lw, rw = f"__l_{idx}", f"__r_{idx}"
            out_wires.append(f"  wire {span(w.width)}{lw}; wire {span(w.width)}{rw};")
            diffs.append(f"({lw} !== {rw})")
            l_outs.append(f".{esc(w.name)}({lw})")
            r_outs.append(f".{esc(w.name)}({rw})")
        legal_terms = []
        if legal:
            in_by_name = {w.name: w for w in in_words}
            for lname, lvals in legal.items():
                if lname not in in_by_name or not lvals:
                    return {"status": "unknown", "reason": f"unsupported legal domain for {lname!r}"}
                w = in_by_name[lname]
                disj = " || ".join(f"({esc(lname)} == {w.width}'d{int(v) & ((1 << w.width) - 1)})" for v in lvals)
                legal_terms.append(f"({disj})")
        in_conn = ", ".join(f".{esc(w.name)}({esc(w.name)})" for w in in_words)
        l_conn = ", ".join(([in_conn] if in_conn else []) + l_outs)
        r_conn = ", ".join(([in_conn] if in_conn else []) + r_outs)
        port_list = [esc(w.name) for w in in_words] + ["__netx_legal", "__netx_diff"]
        legal_expr = " && ".join(legal_terms) if legal_terms else "1'b1"
        miter = "\n".join([
            f"module __miter({', '.join(port_list)});",
            *decls,
            "  output __netx_legal;",
            "  output __netx_diff;",
            *out_wires,
            f"  m_left u_l({l_conn});",
            f"  m_right u_r({r_conn});",
            f"  assign __netx_legal = {legal_expr};",
            f"  assign __netx_diff = {' | '.join(diffs)};",
            "endmodule",
        ])
        (root / "miter.v").write_text(miter)
        try:
            flag_hit, _rc, _out, _err = run_yosys_verilog_with_fallback(
                lambda fl: (
                    f"read_verilog {fl} -icells left.v; hierarchy -check -top {top}; {COMB_PROC}; flatten; rename {top} m_left; "
                    "design -stash left; "
                    f"read_verilog {fl} -icells right.v; hierarchy -check -top {top}; {COMB_PROC}; flatten; rename {top} m_right; "
                    "design -stash right; "
                    "design -copy-from left -as m_left m_left; design -copy-from right -as m_right m_right; "
                    "read_verilog -sv miter.v; hierarchy -check -top __miter; proc; flatten; opt_clean; "
                    "write_smt2 -wires miter.smt2"
                ),
                root,
                min(left_rem * 0.4, 10.0),
                flags=("-sv", ""),
            )
            if flag_hit is None or not (root / "miter.smt2").is_file():
                return {"status": "unknown", "reason": "yosys smt2 export failed"}
            smt_txt = (root / "miter.smt2").read_text()
            query = (
                smt_txt
                + "\n(declare-const s0 |__miter_s|)\n"
                + "(assert (|__miter_n __netx_legal| s0))\n"
                + "(assert (|__miter_n __netx_diff| s0))\n"
                + "(check-sat)\n"
            )
            qpath = root / "query.smt2"
            qpath.write_text(query)
        except (OSError, subprocess.SubprocessError) as exc:
            return {"status": "unknown", "reason": f"smt2 setup failed: {exc}"[:300]}

        left_solve = deadline - time.monotonic()
        if left_solve <= 0.15:
            return {"status": "unknown", "reason": "word-smt deadline"}

        # Race top 3 available BV solvers (bitwuzla, boolector, z3) in parallel!
        active_solvers = solvers[:3]
        cancel_ev = threading.Event()

        def _run_one(sname: str, sbin: str) -> dict:
            t0 = time.monotonic()
            rem_s = deadline - t0
            if rem_s <= 0.05 or cancel_ev.is_set():
                return {"status": "unknown", "solver": sname, "reason": "cancelled"}
            outcome, _rc_b, stdout_b, _stderr_b = run_cancellable_cmd(
                _solver_argv(sname, sbin, qpath),
                timeout=rem_s,
                cancel_event=cancel_ev,
            )
            if outcome != "ok":
                return {"status": "unknown", "solver": sname, "reason": outcome}
            ans = [ln.strip() for ln in (stdout_b or "").splitlines() if ln.strip()]
            verdict = ans[0] if ans else ""
            if verdict == "unsat" and time.monotonic() < deadline:
                return {
                    "status": "proved",
                    "method": f"{sname}-word-smt2",
                    "solver": sname,
                    "seconds": round(time.monotonic() - started, 4),
                }
            if verdict == "sat":
                return {
                    "status": "refuted",
                    "method": f"{sname}-word-smt2",
                    "solver": sname,
                    "seconds": round(time.monotonic() - started, 4),
                }
            return {"status": "unknown", "solver": sname, "reason": verdict[:120] or "undecided"}

        if len(active_solvers) == 1:
            return _run_one(*active_solvers[0])

        pool = ThreadPoolExecutor(max_workers=len(active_solvers))
        futs = [pool.submit(_run_one, nm, bn) for nm, bn in active_solvers]
        pending = set(futs)
        winner = None
        try:
            while pending:
                wto = min(0.5, max(0.05, deadline - time.monotonic())) if winner is not None else None
                done, pending = cf_wait(pending, timeout=wto, return_when=FIRST_COMPLETED)
                if not done and winner is not None:
                    break
                for f in done:
                    try:
                        r = f.result()
                    except Exception:
                        r = {"status": "unknown"}
                    if winner is None and r.get("status") in ("proved", "refuted"):
                        winner = r
                        cancel_ev.set()
        finally:
            cancel_ev.set()
            pool.shutdown(wait=False, cancel_futures=True)
        if winner is not None:
            return winner
    return {
        "status": "unknown",
        "reason": f"word-smt undecided ({','.join(n for n, _ in solvers[:3])})",
        "seconds": round(time.monotonic() - started, 4),
    }


# ---------------------------------------------------------------------------
# 3. Safe Mathematical / Verilog-Style Expression Parser (NO eval!)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EConst:
    val: int


@dataclass(frozen=True)
class EVar:
    name: str


@dataclass(frozen=True)
class EUnary:
    op: str  # "-", "+", "!", "~"
    a: Any


@dataclass(frozen=True)
class EBin:
    op: str  # "+", "-", "*", "/", "//", "%", "<<", ">>", "**", "&", "|", "^", "&&", "||"
    a: Any
    b: Any


@dataclass(frozen=True)
class ECmp:
    ops: tuple[str, ...]  # chained comparisons: e.g. a <= b < c
    vals: tuple[Any, ...]


@dataclass(frozen=True)
class EIte:
    cond: Any
    t: Any
    f: Any


@dataclass(frozen=True)
class ESlice:
    base: Any
    hi: int
    lo: int


_TOK_RE = re.compile(
    r"\s*(?:"
    r"(?P<vlit>\d+'[bBdDhH][0-9a-fA-F_]+)"
    r"|(?P<hex>0[xX][0-9a-fA-F_]+)"
    r"|(?P<bin>0[bB][01_]+)"
    r"|(?P<num>\d+)"
    r"|(?P<op>\*\*|<<|>>|//|<=|>=|==|!=|&&|\|\||[+\-*/%&|^~!<>=?:(),\[\]])"
    r"|(?P<ident>[A-Za-z_][A-Za-z0-9_$]*)"
    r")"
)


def _tokenize_expr(text: str) -> list[tuple[str, str]]:
    pos = 0
    n = len(text)
    toks: list[tuple[str, str]] = []
    while pos < n:
        if text[pos].isspace():
            pos += 1
            continue
        m = _TOK_RE.match(text, pos)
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


class _ExprParser:
    def __init__(self, text: str):
        self.toks = _tokenize_expr(text)
        self.pos = 0

    def peek(self) -> tuple[str, str] | None:
        return self.toks[self.pos] if self.pos < len(self.toks) else None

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
        while self.peek() == ("op", "["):
            self.eat("op", "[")
            hi_e = self.parse_add()
            hi = _eval_const_int(hi_e)
            if self.peek() == ("op", ":"):
                self.eat("op", ":")
                lo = _eval_const_int(self.parse_add())
            else:
                lo = hi
            self.eat("op", "]")
            if hi < lo or lo < 0:
                raise WordSmtUnsupported(f"invalid bit slice [{hi}:{lo}]")
            node = ESlice(node, hi, lo)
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
                if nm == "ite" and len(args) == 3:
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


def parse_math_expr(text: str) -> Any:
    if not isinstance(text, str) or not text.strip():
        raise WordSmtUnsupported("empty expression")
    return _ExprParser(text).parse()


def _eval_const_int(node: Any, env: dict[str, int] | None = None) -> int:
    env = env or {}
    if isinstance(node, EConst):
        return node.val
    if isinstance(node, EVar):
        if node.name in env:
            return env[node.name]
        raise WordSmtUnsupported(f"non-constant variable {node.name!r} in constant expression")
    if isinstance(node, EUnary):
        v = _eval_const_int(node.a, env)
        if node.op == "-":
            return -v
        if node.op == "+":
            return v
        if node.op == "!":
            return int(v == 0)
        raise WordSmtUnsupported(f"unsupported const unary op {node.op!r}")
    if isinstance(node, EBin):
        a = _eval_const_int(node.a, env)
        b = _eval_const_int(node.b, env)
        if node.op == "+":
            return a + b
        if node.op == "-":
            return a - b
        if node.op == "*":
            return a * b
        if node.op in ("/", "//"):
            if b <= 0:
                raise WordSmtUnsupported("non-positive constant divisor")
            return a // b
        if node.op == "%":
            if b <= 0:
                raise WordSmtUnsupported("non-positive constant modulus")
            return a % b
        if node.op == "<<":
            if not 0 <= b <= 1024:
                raise WordSmtUnsupported(f"constant shift {b} out of bounds")
            return a << b
        if node.op == ">>":
            if not 0 <= b <= 1024:
                raise WordSmtUnsupported(f"constant shift {b} out of bounds")
            return a >> b
        if node.op == "**":
            if not 0 <= b <= 1024:
                raise WordSmtUnsupported(f"constant exponent {b} out of bounds")
            return a ** b
        if node.op == "&":
            return a & b
        if node.op == "|":
            return a | b
        if node.op == "^":
            return a ^ b
    raise WordSmtUnsupported(f"cannot fold constant expression {node!r}")


def _expr_vars(node: Any) -> set[str]:
    if isinstance(node, EConst):
        return set()
    if isinstance(node, EVar):
        return {node.name}
    if isinstance(node, EUnary):
        return _expr_vars(node.a)
    if isinstance(node, EBin):
        return _expr_vars(node.a) | _expr_vars(node.b)
    if isinstance(node, ECmp):
        out: set[str] = set()
        for v in node.vals:
            out |= _expr_vars(v)
        return out
    if isinstance(node, EIte):
        return _expr_vars(node.cond) | _expr_vars(node.t) | _expr_vars(node.f)
    if isinstance(node, ESlice):
        return _expr_vars(node.base)
    return set()


def _substitute_template(text: str, bindings: dict[str, int]) -> str:
    """Substitute `{var}` placeholders in wire/expression templates deterministically."""
    out = text
    for k, v in bindings.items():
        out = out.replace("{" + k + "}", str(v))
    return out


# ---------------------------------------------------------------------------
# 4. Exact Yosys RTLIL JSON -> Z3 QF_BV Translator + Concrete Simulator
# ---------------------------------------------------------------------------

def _param_int(cell: dict, key: str, default: int = 0) -> int:
    raw = cell.get("parameters", {}).get(key)
    if raw is None:
        return default
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        return int(raw, 2) if set(raw) <= {"0", "1"} else int(raw)
    raise WordSmtUnsupported(f"unexpected parameter {key}={raw!r}")


def _topological_cells_of_type(mod: dict, cell_type: str) -> list[tuple[str, dict]]:
    """Return cells of `cell_type` ordered deterministically by combinational DAG depth."""
    cells = mod.get("cells", {})
    bit_driver: dict[int, str] = {}
    for cname, cell in cells.items():
        pdirs = cell.get("port_directions", {})
        for pin, bits in cell.get("connections", {}).items():
            if pdirs.get(pin) == "output":
                for b in bits:
                    if type(b) is int:
                        bit_driver[b] = cname
    memo: dict[str, int] = {}

    def depth(cname: str) -> int:
        if cname in memo:
            return memo[cname]
        memo[cname] = 0
        cell = cells[cname]
        pdirs = cell.get("port_directions", {})
        best = 0
        for pin, bits in cell.get("connections", {}).items():
            if pdirs.get(pin) == "input":
                for b in bits:
                    if type(b) is int and b in bit_driver and bit_driver[b] != cname:
                        d = depth(bit_driver[b]) + 1
                        if d > best:
                            best = d
        memo[cname] = best
        return best

    matched = [(cname, cell) for cname, cell in cells.items() if cell.get("type") == cell_type]
    matched.sort(key=lambda item: (depth(item[0]), item[0]))
    return matched


def resolve_rtlil_signal_bits(mod: dict, selector: str) -> list[Any]:
    """Resolve a wire/port/slice or `@div[k].{A,B,Y}` / `@mul[k].{A,B,Y}` selector to LSB-first bits."""
    s = selector.strip()
    m_cell = re.fullmatch(r"@(div|mul|add|sub|mux)\[(\d+)\]\.(A|B|S|Y)", s)
    if m_cell:
        kind, idx_s, pin = m_cell.groups()
        ordered = _topological_cells_of_type(mod, "$" + kind)
        idx = int(idx_s)
        if not 0 <= idx < len(ordered):
            raise WordSmtUnsupported(f"selector {selector!r} out of range (found {len(ordered)} ${kind} cells)")
        conns = ordered[idx][1].get("connections", {})
        if pin not in conns:
            raise WordSmtUnsupported(f"pin {pin!r} missing on {selector!r}")
        return list(conns[pin])

    # Optional trailing constant bit/part-select `[hi:lo]` or `[i]`
    # Be careful: generate scopes contain `[127]` BEFORE `.sig` (e.g. `digit[127].next_prefix`)!
    ports = mod.get("ports", {})
    netnames = mod.get("netnames", {})

    def _lookup_exact(name: str) -> list[Any] | None:
        for cand in (name, "\\" + name, name.lstrip("\\")):
            if cand in ports:
                return list(ports[cand]["bits"])
            if cand in netnames:
                return list(netnames[cand]["bits"])
        return None

    direct = _lookup_exact(s)
    if direct is not None:
        return direct

    m_sel = re.match(r"^(.*)\[(\d+)(?::(\d+))?\]$", s)
    if m_sel:
        base_nm, hi_s, lo_s = m_sel.groups()
        base_bits = _lookup_exact(base_nm.strip())
        if base_bits is not None:
            hi = int(hi_s)
            lo = int(lo_s) if lo_s is not None else hi
            if hi < lo or lo < 0 or hi >= len(base_bits):
                raise WordSmtUnsupported(f"slice [{hi}:{lo}] out of bounds for {base_nm!r} (width {len(base_bits)})")
            return base_bits[lo : hi + 1]

    sample = sorted(netnames.keys())[:15]
    raise WordSmtUnsupported(f"RTLIL signal {selector!r} not found (sample nets: {sample})")


class RtlilToZ3:
    """Bit-exact translator from validated Yosys RTLIL JSON to Z3 `QF_BV` BitVec expressions."""

    _instance_seq: int = 0

    def __init__(self, mod: dict):
        import z3

        RtlilToZ3._instance_seq += 1
        self._sym_prefix = f"r{RtlilToZ3._instance_seq}_"
        self.z3 = z3
        self.mod = mod
        self.cells = mod.get("cells", {})
        self.bit_driver: dict[int, tuple[str, int]] = {}
        for cname, cell in self.cells.items():
            pdirs = cell.get("port_directions", {})
            for pin, bits in cell.get("connections", {}).items():
                if pdirs.get(pin) == "output":
                    for pos, b in enumerate(bits):
                        if type(b) is int:
                            self.bit_driver[b] = (cname, pos)
        self.bound_bits: dict[int, Any] = {}  # net_id -> 1-bit z3 BitVecRef
        self.bound_bit_src: dict[int, tuple[Any, int]] = {}  # net_id -> (parent_bv, bit_idx)
        self.bound_words: dict[tuple[Any, ...], Any] = {}  # exact bit-tuple -> multi-bit z3 BitVecRef
        self.cell_cache: dict[str, Any] = {}
        self.div_cells_seen: list[tuple[str, Any, Any, int, bool]] = []  # (cname, A_bv, B_bv, w, signed)
        self.mul_cells_seen: list[tuple[str, Any, Any, int, bool]] = []
        self.abstract_divs: dict[str, tuple[Any, Any, Any, int, bool]] = {}  # cname -> (sym_Y, A_bv, B_bv, w, signed)
        self.abstract_muls: dict[str, tuple[Any, Any, Any, int, bool]] = {}
        self.abstract_wide_ops: bool = False
        self.wide_op_threshold: int = 8

    def reset(self, *, abstract_wide_ops: bool = False) -> None:
        self.bound_bits.clear()
        self.bound_bit_src.clear()
        self.bound_words.clear()
        self.cell_cache.clear()
        self.div_cells_seen.clear()
        self.mul_cells_seen.clear()
        self.abstract_divs.clear()
        self.abstract_muls.clear()
        self.abstract_wide_ops = abstract_wide_ops

    def bind_bits(self, bits: list[Any], bv_expr: Any) -> None:
        z3 = self.z3
        if len(bits) != bv_expr.size():
            raise WordSmtUnsupported(f"bind width mismatch: {len(bits)} vs {bv_expr.size()}")
        self.bound_words[tuple(bits)] = bv_expr
        for i, b in enumerate(bits):
            if type(b) is int:
                self.bound_bits[b] = z3.Extract(i, i, bv_expr)
                self.bound_bit_src[b] = (bv_expr, i)

    def _fit(self, bv: Any, width: int, signed: bool) -> Any:
        z3 = self.z3
        cur = bv.size()
        if cur == width:
            return bv
        if cur > width:
            return z3.Extract(width - 1, 0, bv)
        return z3.SignExt(width - cur, bv) if signed else z3.ZeroExt(width - cur, bv)

    def _ensure_cells_evaluated(self, root_bits: list[Any]) -> None:
        """Iteratively evaluate all transitive uncached cells feeding `root_bits` in post-order.

        Prevents Python `RecursionError` on deep combinational chains (e.g., 1001-stage adder trees).
        """
        need_roots: list[str] = []
        for b in root_bits:
            if type(b) is int and b not in self.bound_bits and b not in self.bound_bit_src:
                drv = self.bit_driver.get(b)
                if drv is not None and drv[0] not in self.cell_cache:
                    need_roots.append(drv[0])
        if not need_roots:
            return
        stack: list[tuple[str, bool]] = [(cn, False) for cn in need_roots]
        visiting: set[str] = set()
        while stack:
            cn, expanded = stack.pop()
            if cn in self.cell_cache:
                continue
            if expanded:
                visiting.discard(cn)
                self._eval_cell(cn)
                continue
            if cn in visiting:
                continue
            visiting.add(cn)
            stack.append((cn, True))
            cell = self.cells[cn]
            pdirs = cell.get("port_directions", {})
            for pin, pbits in cell.get("connections", {}).items():
                if pdirs.get(pin) == "input":
                    for pb in pbits:
                        if type(pb) is int and pb not in self.bound_bits and pb not in self.bound_bit_src:
                            pdrv = self.bit_driver.get(pb)
                            if pdrv is not None and pdrv[0] not in self.cell_cache and pdrv[0] not in visiting:
                                stack.append((pdrv[0], False))

    def expr_bits(self, bits: list[Any]) -> Any:
        z3 = self.z3
        if not bits:
            raise WordSmtUnsupported("empty bit vector")
        key = tuple(bits)
        if key in self.bound_words:
            return self.bound_words[key]
        self._ensure_cells_evaluated(bits)
        # Fast contiguous-run extraction from a single cell output or bound word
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
            if b in self.bound_bit_src:
                parent_bv, start_pos = self.bound_bit_src[b]
                j = i + 1
                while j < n and type(bits[j]) is int:
                    nxt_src = self.bound_bit_src.get(bits[j])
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
            drv = self.bit_driver.get(b)
            if drv is None:
                raise WordSmtUnsupported(f"unbound RTLIL bit {b!r} (not driven and not bound to a cut/input)")
            cname, start_pos = drv
            j = i + 1
            while (
                j < n
                and type(bits[j]) is int
                and bits[j] not in self.bound_bits
                and self.bit_driver.get(bits[j]) == (cname, start_pos + (j - i))
            ):
                j += 1
            cell_bv = self._eval_cell(cname)
            run_len = j - i
            if start_pos == 0 and run_len == cell_bv.size():
                chunks.append(cell_bv)
            else:
                chunks.append(z3.Extract(start_pos + run_len - 1, start_pos, cell_bv))
            i = j
        if len(chunks) == 1:
            return chunks[0]
        # LSB-first bits -> z3.Concat takes MSB-first
        return z3.Concat(*reversed(chunks))

    def _eval_cell(self, cname: str) -> Any:
        if cname in self.cell_cache:
            return self.cell_cache[cname]
        z3 = self.z3
        cell = self.cells[cname]
        op = cell["type"]
        conns = cell["connections"]
        yw = len(conns["Y"])
        a_signed = bool(_param_int(cell, "A_SIGNED", 0))
        b_signed = bool(_param_int(cell, "B_SIGNED", 0))
        both_signed = a_signed and b_signed

        def get(pin: str) -> Any:
            return self.expr_bits(conns[pin])

        res: Any
        if op == "$_BUF_":
            res = get("A")
        elif op == "$_NOT_":
            res = ~get("A")
        elif op == "$_AND_":
            res = get("A") & get("B")
        elif op == "$_OR_":
            res = get("A") | get("B")
        elif op == "$_XOR_":
            res = get("A") ^ get("B")
        elif op == "$_XNOR_":
            res = ~(get("A") ^ get("B"))
        elif op == "$_NAND_":
            res = ~(get("A") & get("B"))
        elif op == "$_NOR_":
            res = ~(get("A") | get("B"))
        elif op == "$_ANDNOT_":
            res = get("A") & (~get("B"))
        elif op == "$_ORNOT_":
            res = get("A") | (~get("B"))
        elif op == "$_MUX_":
            res = z3.If(get("S") == z3.BitVecVal(1, 1), get("B"), get("A"))
        elif op == "$_NMUX_":
            res = ~z3.If(get("S") == z3.BitVecVal(1, 1), get("B"), get("A"))
        elif op == "$pos":
            res = self._fit(get("A"), yw, a_signed)
        elif op == "$neg":
            res = -self._fit(get("A"), yw, a_signed)
        elif op == "$not":
            res = ~self._fit(get("A"), yw, a_signed)
        elif op in ("$and", "$or", "$xor", "$xnor"):
            a = self._fit(get("A"), yw, both_signed)
            b = self._fit(get("B"), yw, both_signed)
            if op == "$and":
                res = a & b
            elif op == "$or":
                res = a | b
            elif op == "$xor":
                res = a ^ b
            else:
                res = ~(a ^ b)
        elif op == "$reduce_and":
            a = get("A")
            all_ones = z3.BitVecVal((1 << a.size()) - 1, a.size())
            res = z3.If(a == all_ones, z3.BitVecVal(1, yw), z3.BitVecVal(0, yw))
        elif op in ("$reduce_or", "$reduce_bool"):
            a = get("A")
            res = z3.If(a != z3.BitVecVal(0, a.size()), z3.BitVecVal(1, yw), z3.BitVecVal(0, yw))
        elif op in ("$reduce_xor", "$reduce_xnor"):
            a = get("A")
            acc = z3.Extract(0, 0, a)
            for idx in range(1, a.size()):
                acc = acc ^ z3.Extract(idx, idx, a)
            if op == "$reduce_xnor":
                acc = ~acc
            res = self._fit(acc, yw, False)
        elif op == "$logic_not":
            a = get("A")
            res = z3.If(a == z3.BitVecVal(0, a.size()), z3.BitVecVal(1, yw), z3.BitVecVal(0, yw))
        elif op == "$logic_and":
            a, b = get("A"), get("B")
            cond = z3.And(a != z3.BitVecVal(0, a.size()), b != z3.BitVecVal(0, b.size()))
            res = z3.If(cond, z3.BitVecVal(1, yw), z3.BitVecVal(0, yw))
        elif op == "$logic_or":
            a, b = get("A"), get("B")
            cond = z3.Or(a != z3.BitVecVal(0, a.size()), b != z3.BitVecVal(0, b.size()))
            res = z3.If(cond, z3.BitVecVal(1, yw), z3.BitVecVal(0, yw))
        elif op in ("$add", "$sub", "$mul"):
            a = self._fit(get("A"), yw, both_signed)
            b = self._fit(get("B"), yw, both_signed)
            if op == "$add":
                res = a + b
            elif op == "$sub":
                res = a - b
            else:
                self.mul_cells_seen.append((cname, a, b, yw, both_signed))
                is_const_mul = z3.is_bv_value(z3.simplify(a)) or z3.is_bv_value(z3.simplify(b))
                if self.abstract_wide_ops and yw >= self.wide_op_threshold and not is_const_mul:
                    sym = z3.BitVec(f"__{self._sym_prefix}mul_{len(self.abstract_muls)}", yw)
                    self.abstract_muls[cname] = (sym, a, b, yw, both_signed)
                    res = sym
                else:
                    res = a * b
        elif op in ("$div", "$mod"):
            raw_a, raw_b = get("A"), get("B")
            w = max(raw_a.size(), raw_b.size(), yw)
            a = self._fit(raw_a, w, both_signed)
            b = self._fit(raw_b, w, both_signed)
            self.div_cells_seen.append((cname, a, b, w, both_signed))
            b_simp = z3.simplify(b)
            is_pow2_udiv = (
                not both_signed
                and z3.is_bv_value(b_simp)
                and b_simp.as_long() > 0
                and (b_simp.as_long() & (b_simp.as_long() - 1)) == 0
            )
            if self.abstract_wide_ops and w >= self.wide_op_threshold and not is_pow2_udiv:
                sym = z3.BitVec(f"__{self._sym_prefix}div_{len(self.abstract_divs)}", w)
                self.abstract_divs[cname] = (sym, a, b, w, both_signed)
                res = self._fit(sym, yw, both_signed)
            else:
                if op == "$div":
                    val = (a / b) if both_signed else z3.UDiv(a, b)
                else:
                    val = z3.SRem(a, b) if both_signed else z3.URem(a, b)
                res = self._fit(val, yw, both_signed)
        elif op in ("$eq", "$ne", "$eqx", "$nex", "$lt", "$le", "$gt", "$ge"):
            raw_a, raw_b = get("A"), get("B")
            w = max(raw_a.size(), raw_b.size())
            a = self._fit(raw_a, w, both_signed)
            b = self._fit(raw_b, w, both_signed)
            if op in ("$eq", "$eqx"):
                cond = a == b
            elif op in ("$ne", "$nex"):
                cond = a != b
            elif op == "$lt":
                cond = (a < b) if both_signed else z3.ULT(a, b)
            elif op == "$le":
                cond = (a <= b) if both_signed else z3.ULE(a, b)
            elif op == "$gt":
                cond = (a > b) if both_signed else z3.UGT(a, b)
            else:
                cond = (a >= b) if both_signed else z3.UGE(a, b)
            res = z3.If(cond, z3.BitVecVal(1, yw), z3.BitVecVal(0, yw))
        elif op in ("$shl", "$sshl", "$shr", "$sshr"):
            if b_signed:
                raise WordSmtUnsupported(f"signed shift amount on {op}")
            raw_a, raw_b = get("A"), get("B")
            if op in ("$shl", "$sshl"):
                w = max(raw_a.size(), yw)
                a = self._fit(raw_a, w, a_signed)
                b = self._fit(raw_b, w, False)
                shifted = z3.If(z3.UGE(raw_b, z3.BitVecVal(w, raw_b.size())), z3.BitVecVal(0, w), a << b) if raw_b.size() >= w.bit_length() else (a << b)
                res = self._fit(shifted, yw, False)
            else:
                w = max(raw_a.size(), yw)
                a = self._fit(raw_a, w, a_signed)
                b = self._fit(raw_b, w, False)
                if op == "$sshr" and a_signed:
                    fill = z3.If(a < 0, z3.BitVecVal((1 << w) - 1, w), z3.BitVecVal(0, w))
                    shifted = z3.If(z3.UGE(raw_b, z3.BitVecVal(w, raw_b.size())), fill, a >> b) if raw_b.size() >= w.bit_length() else (a >> b)
                else:
                    shifted = z3.If(z3.UGE(raw_b, z3.BitVecVal(w, raw_b.size())), z3.BitVecVal(0, w), z3.LShR(a, b)) if raw_b.size() >= w.bit_length() else z3.LShR(a, b)
                res = self._fit(shifted, yw, a_signed and op == "$sshr")
        elif op == "$mux":
            res = z3.If(get("S") == z3.BitVecVal(1, 1), get("B"), get("A"))
        elif op == "$pmux":
            s_bv = get("S")
            b_bits = conns["B"]
            acc = get("A")
            n_arms = s_bv.size()
            if len(b_bits) != n_arms * yw:
                raise WordSmtUnsupported(f"unexpected $pmux B width on {cname}")
            # Yosys $pmux assumes at most one S bit is high (priority/one-hot); evaluate deterministically
            for idx in range(n_arms - 1, -1, -1):
                arm = self.expr_bits(b_bits[idx * yw : (idx + 1) * yw])
                acc = z3.If(z3.Extract(idx, idx, s_bv) == z3.BitVecVal(1, 1), arm, acc)
            res = acc
        elif op == "$bwmux":
            s_bv = get("S")
            res = (get("B") & s_bv) | (get("A") & (~s_bv))
        elif op == "$bmux":
            s_bv = get("S")
            a_bits = conns["A"]
            n_entries = 1 << s_bv.size()
            if len(a_bits) != n_entries * yw:
                raise WordSmtUnsupported(f"unexpected $bmux A width on {cname}")
            acc = self.expr_bits(a_bits[0:yw])
            for idx in range(1, n_entries):
                entry = self.expr_bits(a_bits[idx * yw : (idx + 1) * yw])
                acc = z3.If(s_bv == z3.BitVecVal(idx, s_bv.size()), entry, acc)
            res = acc
        else:
            raise WordSmtUnsupported(f"unsupported RTLIL cell type {op!r} in {cname}")

        self.cell_cache[cname] = res
        return res


def _concrete_eval_rtlil(mod: dict, bindings: dict[tuple[Any, ...], int], out_bits_map: dict[str, list[Any]]) -> dict[str, int]:
    """Exact bit-accurate Python evaluation of a validated word-level Yosys RTLIL module.

    Also enforces nonzero divisors on every executed `$div`/`$mod` cell so IEEE 1364
    4-state and 2-state semantics agree unconditionally.
    """
    cells = mod.get("cells", {})
    bit_driver: dict[int, tuple[str, int]] = {}
    for cname, cell in cells.items():
        pdirs = cell.get("port_directions", {})
        for pin, bits in cell.get("connections", {}).items():
            if pdirs.get(pin) == "output":
                for pos, b in enumerate(bits):
                    if type(b) is int:
                        bit_driver[b] = (cname, pos)
    bit_val: dict[int, int] = {}
    for btuple, val in bindings.items():
        for i, b in enumerate(btuple):
            if type(b) is int:
                bit_val[b] = (val >> i) & 1
    cell_val: dict[str, int] = {}

    def _sxt(val: int, w: int) -> int:
        mask = (1 << w) - 1
        v = val & mask
        return v - (1 << w) if (w > 0 and (v >> (w - 1)) & 1) else v

    def _fit_int(val: int, src_w: int, dst_w: int, signed: bool) -> int:
        v = _sxt(val, src_w) if signed else (val & ((1 << src_w) - 1))
        return v & ((1 << dst_w) - 1)

    def eval_bits(bits: list[Any]) -> int:
        res = 0
        for i, b in enumerate(bits):
            if b == "0":
                continue
            if b == "1":
                res |= 1 << i
            elif b in bit_val:
                if bit_val[b]:
                    res |= 1 << i
            else:
                drv = bit_driver.get(b)
                if drv is None:
                    raise WordSmtUnsupported(f"unbound bit {b} in concrete eval")
                cname, pos = drv
                cv = eval_cell(cname)
                if (cv >> pos) & 1:
                    res |= 1 << i
        return res

    def eval_cell(cname: str) -> int:
        if cname in cell_val:
            return cell_val[cname]
        cell = cells[cname]
        op = cell["type"]
        conns = cell["connections"]
        yw = len(conns["Y"])
        ymask = (1 << yw) - 1
        a_s = bool(_param_int(cell, "A_SIGNED", 0))
        b_s = bool(_param_int(cell, "B_SIGNED", 0))
        both_s = a_s and b_s

        def g(pin: str) -> tuple[int, int]:
            bs = conns[pin]
            return eval_bits(bs), len(bs)

        if op == "$_BUF_":
            out = g("A")[0]
        elif op == "$_NOT_":
            out = g("A")[0] ^ 1
        elif op == "$_AND_":
            out = g("A")[0] & g("B")[0]
        elif op == "$_OR_":
            out = g("A")[0] | g("B")[0]
        elif op == "$_XOR_":
            out = g("A")[0] ^ g("B")[0]
        elif op == "$_XNOR_":
            out = (g("A")[0] ^ g("B")[0]) ^ 1
        elif op == "$_NAND_":
            out = (g("A")[0] & g("B")[0]) ^ 1
        elif op == "$_NOR_":
            out = (g("A")[0] | g("B")[0]) ^ 1
        elif op == "$_ANDNOT_":
            out = g("A")[0] & (g("B")[0] ^ 1)
        elif op == "$_ORNOT_":
            out = g("A")[0] | (g("B")[0] ^ 1)
        elif op == "$_MUX_":
            out = g("B")[0] if g("S")[0] else g("A")[0]
        elif op == "$_NMUX_":
            out = (g("B")[0] if g("S")[0] else g("A")[0]) ^ 1
        elif op == "$pos":
            a, aw = g("A")
            out = _fit_int(a, aw, yw, a_s)
        elif op == "$neg":
            a, aw = g("A")
            out = (-_fit_int(a, aw, yw, a_s)) & ymask
        elif op == "$not":
            a, aw = g("A")
            out = (~_fit_int(a, aw, yw, a_s)) & ymask
        elif op in ("$and", "$or", "$xor", "$xnor"):
            a, aw = g("A")
            b, bw = g("B")
            af = _fit_int(a, aw, yw, both_s)
            bf = _fit_int(b, bw, yw, both_s)
            out = (af & bf) if op == "$and" else (af | bf) if op == "$or" else (af ^ bf) if op == "$xor" else (~(af ^ bf) & ymask)
        elif op == "$reduce_and":
            a, aw = g("A")
            out = int(a == ((1 << aw) - 1))
        elif op in ("$reduce_or", "$reduce_bool"):
            a, _ = g("A")
            out = int(a != 0)
        elif op in ("$reduce_xor", "$reduce_xnor"):
            a, _ = g("A")
            p = a.bit_count() & 1
            out = p if op == "$reduce_xor" else (p ^ 1)
        elif op == "$logic_not":
            out = int(g("A")[0] == 0)
        elif op == "$logic_and":
            out = int(g("A")[0] != 0 and g("B")[0] != 0)
        elif op == "$logic_or":
            out = int(g("A")[0] != 0 or g("B")[0] != 0)
        elif op in ("$add", "$sub", "$mul"):
            a, aw = g("A")
            b, bw = g("B")
            af = _fit_int(a, aw, yw, both_s)
            bf = _fit_int(b, bw, yw, both_s)
            out = ((af + bf) if op == "$add" else (af - bf) if op == "$sub" else (af * bf)) & ymask
        elif op in ("$div", "$mod"):
            a, aw = g("A")
            b, bw = g("B")
            w = max(aw, bw, yw)
            ai = _sxt(a, aw) if both_s else a
            bi = _sxt(b, bw) if both_s else b
            if bi == 0:
                raise WordSmtUnsupported(f"division by zero encountered in {cname}")
            if both_s:
                q = int(abs(ai) // abs(bi)) * (-1 if (ai < 0) ^ (bi < 0) else 1)
                r = ai - q * bi
                out = (q if op == "$div" else r) & ymask
            else:
                out = ((ai // bi) if op == "$div" else (ai % bi)) & ymask
        elif op in ("$eq", "$ne", "$eqx", "$nex", "$lt", "$le", "$gt", "$ge"):
            a, aw = g("A")
            b, bw = g("B")
            ai = _sxt(a, aw) if both_s else a
            bi = _sxt(b, bw) if both_s else b
            if op in ("$eq", "$eqx"):
                out = int(ai == bi)
            elif op in ("$ne", "$nex"):
                out = int(ai != bi)
            elif op == "$lt":
                out = int(ai < bi)
            elif op == "$le":
                out = int(ai <= bi)
            elif op == "$gt":
                out = int(ai > bi)
            else:
                out = int(ai >= bi)
        elif op in ("$shl", "$sshl", "$shr", "$sshr"):
            a, aw = g("A")
            b, _ = g("B")
            if op in ("$shl", "$sshl"):
                out = ((a << b) if b < yw else 0) & ymask
            else:
                ai = _sxt(a, aw) if (op == "$sshr" and a_s) else a
                out = (ai >> min(b, max(aw, yw))) & ymask
        elif op == "$mux":
            out = g("B")[0] if g("S")[0] else g("A")[0]
        elif op == "$pmux":
            s, sw = g("S")
            b_bits = conns["B"]
            out = g("A")[0]
            for idx in range(sw):
                if (s >> idx) & 1:
                    out = eval_bits(b_bits[idx * yw : (idx + 1) * yw])
                    break
        elif op == "$bwmux":
            a, _ = g("A")
            b, _ = g("B")
            s, _ = g("S")
            out = (b & s) | (a & ((~s) & ymask))
        elif op == "$bmux":
            s, _ = g("S")
            a_bits = conns["A"]
            out = eval_bits(a_bits[s * yw : (s + 1) * yw])
        else:
            raise WordSmtUnsupported(f"unsupported cell {op!r} in concrete eval")
        out &= ymask
        cell_val[cname] = out
        return out

    return {nm: eval_bits(bits) for nm, bits in out_bits_map.items()}


# ---------------------------------------------------------------------------
# 5. Declarative Unique Relational Contract & Staged Invariant Certifier
# ---------------------------------------------------------------------------

def _to_z3_real(
    node: Any,
    rvars: dict[str, Any],
    aux_constraints: list[Any],
    *,
    allow_bool: bool = False,
    div_obligs: list[Any] | None = None,
) -> Any:
    """Translate an integer/real math AST node into Z3 `QF_NRA` Real/Bool expressions.

    Floor division `a / b` (or `a // b`) and right shift `a >> k` introduce fresh integer-like
    Real variables constrained by exact Euclidean floor inequalities:
      - `a // b`: `b >= 1`, `a >= 0` (pushed to `div_obligs` if supplied — NEVER assumed
        unproved in a goal!), `q >= 0`, `q * b <= a`, `a <= (q + 1) * b - 1`
      - `a >> k`: `2^k * y <= a`, `a <= 2^k * y + (2^k - 1)` (unconditionally valid over Z)
    """
    import z3

    if isinstance(node, EConst):
        return z3.RealVal(node.val)
    if isinstance(node, EVar):
        if node.name not in rvars:
            raise WordSmtUnsupported(f"unknown variable {node.name!r} in math formula")
        return rvars[node.name]
    if isinstance(node, EUnary):
        if node.op == "!":
            if not allow_bool:
                raise WordSmtUnsupported("boolean negation in arithmetic position")
            return _int_negate_z3(_to_z3_real(node.a, rvars, aux_constraints, allow_bool=True, div_obligs=div_obligs))
        v = _to_z3_real(node.a, rvars, aux_constraints, div_obligs=div_obligs)
        if node.op == "-":
            return -v
        if node.op == "+":
            return v
        raise WordSmtUnsupported(f"unsupported unary op {node.op!r} in QF_NRA")
    if isinstance(node, EBin):
        if node.op in ("&&", "||"):
            if not allow_bool:
                raise WordSmtUnsupported(f"boolean {node.op} in arithmetic position")
            la = _to_z3_real(node.a, rvars, aux_constraints, allow_bool=True, div_obligs=div_obligs)
            lb = _to_z3_real(node.b, rvars, aux_constraints, allow_bool=True, div_obligs=div_obligs)
            return z3.And(la, lb) if node.op == "&&" else z3.Or(la, lb)
        if node.op == "<<":
            sh = _eval_const_int(node.b)
            return _to_z3_real(node.a, rvars, aux_constraints, div_obligs=div_obligs) * z3.RealVal(1 << sh)
        if node.op == ">>":
            sh = _eval_const_int(node.b)
            a = _to_z3_real(node.a, rvars, aux_constraints, div_obligs=div_obligs)
            scale = 1 << sh
            y = z3.Real(f"__shr_{len(aux_constraints)}")
            aux_constraints.append(z3.RealVal(scale) * y <= a)
            aux_constraints.append(a <= z3.RealVal(scale) * y + z3.RealVal(scale - 1))
            return y
        if node.op in ("/", "//"):
            if div_obligs is None:
                raise WordSmtUnsupported("division '/' not allowed in unguarded formula (rewrite multiplicatively)")
            a = _to_z3_real(node.a, rvars, aux_constraints, div_obligs=div_obligs)
            b = _to_z3_real(node.b, rvars, aux_constraints, div_obligs=div_obligs)
            div_obligs.append(b >= z3.RealVal(1))
            div_obligs.append(a >= z3.RealVal(0))
            q = z3.Real(f"__div_{len(aux_constraints)}")
            aux_constraints.append(q >= z3.RealVal(0))
            aux_constraints.append(q * b <= a)
            aux_constraints.append(a <= (q + z3.RealVal(1)) * b - z3.RealVal(1))
            return q
        if node.op == "%":
            if div_obligs is None:
                raise WordSmtUnsupported("modulo '%' not allowed in unguarded formula (rewrite multiplicatively)")
            a = _to_z3_real(node.a, rvars, aux_constraints, div_obligs=div_obligs)
            b = _to_z3_real(node.b, rvars, aux_constraints, div_obligs=div_obligs)
            div_obligs.append(b >= z3.RealVal(1))
            div_obligs.append(a >= z3.RealVal(0))
            q = z3.Real(f"__modq_{len(aux_constraints)}")
            r = z3.Real(f"__modr_{len(aux_constraints)}")
            aux_constraints.append(q >= z3.RealVal(0))
            aux_constraints.append(r >= z3.RealVal(0))
            aux_constraints.append(r <= b - z3.RealVal(1))
            aux_constraints.append(a == q * b + r)
            return r
        if node.op == "**":
            exp_i = _eval_const_int(node.b)
            if not 0 <= exp_i <= 16:
                return z3.RealVal(_eval_const_int(node))
            a = _to_z3_real(node.a, rvars, aux_constraints, div_obligs=div_obligs)
            acc = z3.RealVal(1)
            for _ in range(exp_i):
                acc = acc * a
            return acc
        a = _to_z3_real(node.a, rvars, aux_constraints, div_obligs=div_obligs)
        b = _to_z3_real(node.b, rvars, aux_constraints, div_obligs=div_obligs)
        if node.op == "+":
            return a + b
        if node.op == "-":
            return a - b
        if node.op == "*":
            return a * b
        raise WordSmtUnsupported(f"unsupported binary op {node.op!r} in QF_NRA")
    if isinstance(node, ECmp):
        if not allow_bool:
            raise WordSmtUnsupported("comparison in arithmetic position")
        rvals = [_to_z3_real(v, rvars, aux_constraints, div_obligs=div_obligs) for v in node.vals]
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
        c = _to_z3_real(node.cond, rvars, aux_constraints, allow_bool=True, div_obligs=div_obligs)
        t = _to_z3_real(node.t, rvars, aux_constraints, allow_bool=allow_bool, div_obligs=div_obligs)
        f = _to_z3_real(node.f, rvars, aux_constraints, allow_bool=allow_bool, div_obligs=div_obligs)
        return z3.If(c, t, f)
    raise WordSmtUnsupported(f"unsupported expression node {node!r} in QF_NRA")


def _int_negate_z3(formula: Any) -> Any:
    """Sound integer-gap negation of a Z3 Real formula over integer-valued terms!

    For any integer-valued terms A, B in Z:
      not(A >= B)  <=>  A <= B - 1
      not(A <= B)  <=>  A >= B + 1
      not(A >  B)  <=>  A <= B
      not(A <  B)  <=>  A >= B
      not(A == B)  <=>  A <= B - 1  or  A >= B + 1
    Because Z is a subset of R, UNSAT over R of this exact integer negation implies
    the original goal holds for ALL integers!
    """
    import z3

    kind = formula.decl().kind()
    if kind == z3.Z3_OP_AND:
        return z3.Or(*[_int_negate_z3(ch) for ch in formula.children()])
    if kind == z3.Z3_OP_OR:
        return z3.And(*[_int_negate_z3(ch) for ch in formula.children()])
    if kind == z3.Z3_OP_NOT:
        return formula.children()[0]
    if kind == z3.Z3_OP_ITE:
        c, t, f = formula.children()
        return z3.If(c, _int_negate_z3(t), _int_negate_z3(f))
    if kind == z3.Z3_OP_LE:
        a, b = formula.children()
        return a >= b + z3.RealVal(1)
    if kind == z3.Z3_OP_GE:
        a, b = formula.children()
        return a <= b - z3.RealVal(1)
    if kind == z3.Z3_OP_LT:
        a, b = formula.children()
        return a >= b
    if kind == z3.Z3_OP_GT:
        a, b = formula.children()
        return a <= b
    if kind == z3.Z3_OP_EQ:
        a, b = formula.children()
        return z3.Or(a <= b - z3.RealVal(1), a >= b + z3.RealVal(1))
    return z3.Not(formula)


def _z3_nra_unsat(assumptions: list[Any], goal: Any, timeout_ms: int) -> bool:
    """Prove `assumptions => goal` over integers via exact integer-negation in Z3 `QF_NRA`."""
    import z3

    s = z3.SolverFor("QF_NRA")
    s.set(timeout=max(50, int(timeout_ms)))
    s.add(*assumptions)
    s.add(_int_negate_z3(goal))
    return s.check() == z3.unsat


def _z3_nra_prove_all(assumptions: list[Any], goals: list[Any], timeout_ms: int) -> int | None:
    """Prove ALL `goals` from `assumptions` in a single batched `QF_NRA` query!

    Returns `None` if ALL goals hold (UNSAT), or the first failing goal index on failure.
    """
    import z3

    if not goals:
        return None
    if len(goals) == 1:
        return None if _z3_nra_unsat(assumptions, goals[0], timeout_ms) else 0
    s = z3.SolverFor("QF_NRA")
    s.set(timeout=max(50, int(timeout_ms)))
    s.add(*assumptions)
    s.push()
    s.add(z3.Or(*[_int_negate_z3(g) for g in goals]))
    if s.check() == z3.unsat:
        return None
    s.pop()
    for idx, g in enumerate(goals):
        s.push()
        s.add(_int_negate_z3(g))
        ok = s.check() == z3.unsat
        s.pop()
        if not ok:
            return idx
    return None


def _to_z3_bv(
    node: Any,
    bvars: dict[str, tuple[Any, bool]],  # name -> (BitVecRef, is_signed)
    *,
    target_width: int | None = None,
    allow_bool: bool = False,
    div_collector: list[tuple[Any, Any, int, bool]] | None = None,
    mul_collector: list[tuple[Any, Any, int, bool]] | None = None,
) -> Any:
    """Translate a math/Verilog expression AST into Z3 `QF_BV` at exact non-overflowing or target width."""
    import z3

    def _fit(bv: Any, w: int, signed: bool) -> Any:
        if bv.size() == w:
            return bv
        if bv.size() > w:
            return z3.Extract(w - 1, 0, bv)
        return z3.SignExt(w - bv.size(), bv) if signed else z3.ZeroExt(w - bv.size(), bv)

    def _infer_w(n: Any) -> tuple[int, bool]:
        if isinstance(n, EConst):
            if n.val < 0:
                return max(2, (-n.val - 1).bit_length() + 1), True
            return max(1, n.val.bit_length()), False
        if isinstance(n, EVar):
            if n.name not in bvars:
                raise WordSmtUnsupported(f"unknown BV variable {n.name!r}")
            bv, sg = bvars[n.name]
            return bv.size(), sg
        if isinstance(n, ESlice):
            return n.hi - n.lo + 1, False
        if isinstance(n, EUnary):
            if n.op == "!":
                return 1, False
            aw, sg = _infer_w(n.a)
            return (aw + 1, True) if n.op == "-" else (aw, sg)
        if isinstance(n, EBin):
            if n.op in ("&&", "||"):
                return 1, False
            if n.op == "<<":
                aw, sg = _infer_w(n.a)
                sh = _eval_const_int(n.b)
                return aw + sh, sg
            if n.op == ">>":
                aw, sg = _infer_w(n.a)
                return aw, sg
            if n.op == "**":
                v = _eval_const_int(n)
                return max(1, v.bit_length()), v < 0
            aw, asg = _infer_w(n.a)
            bw, bsg = _infer_w(n.b)
            sg = asg or bsg
            if n.op in ("+", "-"):
                return max(aw, bw) + 1, sg or (n.op == "-")
            if n.op == "*":
                return aw + bw, sg
            if n.op in ("/", "//", "%"):
                return max(aw, bw), sg
            return max(aw, bw), sg
        if isinstance(n, ECmp):
            return 1, False
        if isinstance(n, EIte):
            tw, tsg = _infer_w(n.t)
            fw, fsg = _infer_w(n.f)
            return max(tw, fw), tsg or fsg
        raise WordSmtUnsupported(f"cannot infer BV width for {n!r}")

    def _eval(n: Any, force_w: int | None = None, expect_bool: bool = False) -> Any:
        if isinstance(n, EConst):
            if expect_bool:
                return z3.BoolVal(n.val != 0)
            w = force_w or max(1, (abs(n.val) + 1).bit_length() + (1 if n.val < 0 else 0))
            return z3.BitVecVal(n.val, w)
        if isinstance(n, EVar):
            if n.name not in bvars:
                raise WordSmtUnsupported(f"unknown BV variable {n.name!r}")
            bv, sg = bvars[n.name]
            if expect_bool:
                return bv != z3.BitVecVal(0, bv.size())
            return _fit(bv, force_w, sg) if force_w is not None else bv
        if isinstance(n, ESlice):
            base = _eval(n.base)
            sl = z3.Extract(n.hi, n.lo, base)
            if expect_bool:
                return sl != z3.BitVecVal(0, sl.size())
            return _fit(sl, force_w, False) if force_w is not None else sl
        if isinstance(n, EUnary):
            if n.op == "!":
                b = z3.Not(_eval(n.a, expect_bool=True))
                if expect_bool:
                    return b
                return z3.If(b, z3.BitVecVal(1, force_w or 1), z3.BitVecVal(0, force_w or 1))
            if n.op == "~":
                a = _eval(n.a, force_w=force_w)
                return ~a
            if n.op == "+":
                return _eval(n.a, force_w=force_w)
            if n.op == "-":
                w, sg = _infer_w(n)
                ew = force_w or w
                return -_fit(_eval(n.a), ew, sg)
        if isinstance(n, EBin):
            if n.op in ("&&", "||"):
                la = _eval(n.a, expect_bool=True)
                lb = _eval(n.b, expect_bool=True)
                res_b = z3.And(la, lb) if n.op == "&&" else z3.Or(la, lb)
                if expect_bool:
                    return res_b
                return z3.If(res_b, z3.BitVecVal(1, force_w or 1), z3.BitVecVal(0, force_w or 1))
            if n.op == "**":
                # Constant power
                val = _eval_const_int(n)
                w = force_w or max(1, val.bit_length())
                return z3.BitVecVal(val, w)
            if n.op == "<<":
                sh = _eval_const_int(n.b)
                aw, asg = _infer_w(n.a)
                w = force_w or (aw + sh)
                a = _fit(_eval(n.a), w, asg)
                return a << z3.BitVecVal(sh, w)
            if n.op == ">>":
                sh = _eval_const_int(n.b)
                aw, asg = _infer_w(n.a)
                w = max(aw, force_w or aw)
                a = _fit(_eval(n.a), w, asg)
                shifted = (a >> z3.BitVecVal(sh, w)) if asg else z3.LShR(a, z3.BitVecVal(sh, w))
                return _fit(shifted, force_w, asg) if force_w is not None else shifted
            aw, asg = _infer_w(n.a)
            bw, bsg = _infer_w(n.b)
            sg = asg or bsg
            if n.op in ("+", "-"):
                w = force_w or (max(aw, bw) + 1)
                a = _fit(_eval(n.a), w, asg)
                b = _fit(_eval(n.b), w, bsg)
                return (a + b) if n.op == "+" else (a - b)
            if n.op == "*":
                w = force_w or (aw + bw)
                a = _fit(_eval(n.a), w, asg)
                b = _fit(_eval(n.b), w, bsg)
                if mul_collector is not None and w >= 8:
                    sym = z3.BitVec(f"__spec_mul_{len(mul_collector)}", w)
                    mul_collector.append((a, b, w, sg))
                    return sym
                return a * b
            if n.op in ("/", "//", "%"):
                w = force_w or max(aw, bw)
                a = _fit(_eval(n.a), w, asg)
                b = _fit(_eval(n.b), w, bsg)
                if div_collector is not None and w >= 8 and n.op in ("/", "//"):
                    sym = z3.BitVec(f"__spec_div_{len(div_collector)}", w)
                    div_collector.append((a, b, w, sg))
                    return sym
                if n.op in ("/", "//"):
                    return (a / b) if sg else z3.UDiv(a, b)
                return z3.SRem(a, b) if sg else z3.URem(a, b)
            w = force_w or max(aw, bw)
            a = _fit(_eval(n.a), w, asg)
            b = _fit(_eval(n.b), w, bsg)
            if n.op == "&":
                return a & b
            if n.op == "|":
                return a | b
            if n.op == "^":
                return a ^ b
        if isinstance(n, ECmp):
            parts = []
            for idx, op in enumerate(n.ops):
                a_node, b_node = n.vals[idx], n.vals[idx + 1]
                aw, asg = _infer_w(a_node)
                bw, bsg = _infer_w(b_node)
                sg = asg or bsg
                w = max(aw, bw) + (1 if asg != bsg else 0)
                a = _fit(_eval(a_node), w, asg)
                b = _fit(_eval(b_node), w, bsg)
                if op == "==":
                    parts.append(a == b)
                elif op == "!=":
                    parts.append(a != b)
                elif op == "<":
                    parts.append((a < b) if sg else z3.ULT(a, b))
                elif op == "<=":
                    parts.append((a <= b) if sg else z3.ULE(a, b))
                elif op == ">":
                    parts.append((a > b) if sg else z3.UGT(a, b))
                else:
                    parts.append((a >= b) if sg else z3.UGE(a, b))
            res_b = parts[0] if len(parts) == 1 else z3.And(*parts)
            if expect_bool:
                return res_b
            return z3.If(res_b, z3.BitVecVal(1, force_w or 1), z3.BitVecVal(0, force_w or 1))
        if isinstance(n, EIte):
            c = _eval(n.cond, expect_bool=True)
            if expect_bool:
                return z3.If(c, _eval(n.t, expect_bool=True), _eval(n.f, expect_bool=True))
            tw, tsg = _infer_w(n.t)
            fw, fsg = _infer_w(n.f)
            w = force_w or max(tw, fw)
            return z3.If(c, _fit(_eval(n.t), w, tsg), _fit(_eval(n.f), w, fsg))
        raise WordSmtUnsupported(f"unsupported BV expression node {n!r}")

    return _eval(node, force_w=target_width, expect_bool=allow_bool)


def _z3_bv_equiv_with_euf(
    actual_bv: Any,
    expected_bv: Any,
    rtl: RtlilToZ3,
    spec_divs: list[tuple[Any, Any, int, bool]],
    spec_muls: list[tuple[Any, Any, int, bool]],
    assumptions: list[Any],
    timeout_ms: int,
) -> tuple[bool, list[str]]:
    """Prove `assumptions => (actual_bv == expected_bv)` in `QF_BV` with sound EUF congruence on wide `$div`/`$mul`.

    Returns `(proved, notes)`. If `actual_bv` and `expected_bv` share wide `$div` or `$mul`
    cells whose operands are proved equal in `QF_BV`, replaces matched pairs with identical
    symbolic BV variables (100% sound by congruence `a1==a2 & b1==b2 => f(a1,b1)==f(a2,b2)`),
    avoiding bit-blasting 256-bit dividers/multipliers!
    """
    import z3

    # Sound constant-assumption propagation (`var == const` in `assumptions`):
    # collapses wide zero-padded slices (e.g. `lo == 0`, `hi == 0`) BEFORE solver bit-blasting!
    subst_pairs: list[tuple[Any, Any]] = []
    for a in assumptions:
        if z3.is_eq(a):
            lhs, rhs = a.children()
            lhs_s, rhs_s = z3.simplify(lhs), z3.simplify(rhs)
            if z3.is_const(lhs_s) and not z3.is_bv_value(lhs_s) and z3.is_bv_value(rhs_s):
                subst_pairs.append((lhs_s, rhs_s))
            elif z3.is_const(rhs_s) and not z3.is_bv_value(rhs_s) and z3.is_bv_value(lhs_s):
                subst_pairs.append((rhs_s, lhs_s))
    if subst_pairs:
        actual_bv = z3.simplify(z3.substitute(actual_bv, *subst_pairs))
        expected_bv = z3.simplify(z3.substitute(expected_bv, *subst_pairs))

    if z3.eq(z3.simplify(actual_bv), z3.simplify(expected_bv)):
        return True, ["syntactic-eq"]

    s = z3.SolverFor("QF_BV")
    s.set(timeout=max(50, int(timeout_ms)))
    s.add(*assumptions)

    def _prove_eq(x: Any, y: Any) -> bool:
        if x.size() != y.size():
            return False
        if z3.eq(z3.simplify(x), z3.simplify(y)):
            return True
        s.push()
        s.add(x != y)
        ok = s.check() == z3.unsat
        s.pop()
        return ok

    # Match abstracted RTLIL `$div` cells against spec `$div` calls by proving operand equality
    if rtl.abstract_divs or spec_divs:
        if len(rtl.abstract_divs) != len(spec_divs):
            return False, [f"div count mismatch: rtlil={len(rtl.abstract_divs)} spec={len(spec_divs)}"]
        used_spec: set[int] = set()
        for cname, (sym_rtl, a_r, b_r, w_r, sg_r) in rtl.abstract_divs.items():
            matched_idx = None
            for s_idx, (a_s, b_s, w_s, sg_s) in enumerate(spec_divs):
                if s_idx in used_spec or sg_r != sg_s:
                    continue
                w_cmp = max(w_r, w_s)
                fit_r = lambda v, sg: v if v.size() == w_cmp else (z3.SignExt(w_cmp - v.size(), v) if sg else z3.ZeroExt(w_cmp - v.size(), v))
                if _prove_eq(fit_r(a_r, sg_r), fit_r(a_s, sg_s)) and _prove_eq(fit_r(b_r, sg_r), fit_r(b_s, sg_s)):
                    matched_idx = s_idx
                    break
            if matched_idx is None:
                return False, [f"could not match RTLIL $div cell {cname} to spec division"]
            used_spec.add(matched_idx)
            spec_sym = z3.BitVec(f"__spec_div_{matched_idx}", spec_divs[matched_idx][2])
            if spec_sym.size() == sym_rtl.size():
                s.add(sym_rtl == spec_sym)
            elif spec_sym.size() < sym_rtl.size():
                s.add(z3.Extract(spec_sym.size() - 1, 0, sym_rtl) == spec_sym)
            else:
                s.add(z3.Extract(sym_rtl.size() - 1, 0, spec_sym) == sym_rtl)

    # Match abstracted RTLIL `$mul` cells against spec `$mul` calls (commutative!)
    if rtl.abstract_muls or spec_muls:
        if len(rtl.abstract_muls) != len(spec_muls):
            return False, [f"mul count mismatch: rtlil={len(rtl.abstract_muls)} spec={len(spec_muls)}"]
        used_m: set[int] = set()
        for cname, (sym_rtl, a_r, b_r, w_r, sg_r) in rtl.abstract_muls.items():
            matched_idx = None
            for s_idx, (a_s, b_s, w_s, sg_s) in enumerate(spec_muls):
                if s_idx in used_m or sg_r != sg_s or w_r != w_s:
                    continue
                if (_prove_eq(a_r, a_s) and _prove_eq(b_r, b_s)) or (_prove_eq(a_r, b_s) and _prove_eq(b_r, a_s)):
                    matched_idx = s_idx
                    break
            if matched_idx is None:
                return False, [f"could not match RTLIL $mul cell {cname} to spec multiplication"]
            used_m.add(matched_idx)
            spec_sym = z3.BitVec(f"__spec_mul_{matched_idx}", spec_muls[matched_idx][2])
            s.add(sym_rtl == spec_sym)

    s.push()
    s.add(actual_bv != expected_bv)
    ok = s.check() == z3.unsat
    s.pop()
    return ok, ["qf_bv+euf"]


def _extract_step_overflow_obligations(
    node: Any,
    rvars: dict[str, Any],
    aux_constraints: list[Any],
    wire_width: int,
    wire_signed: bool,
    div_widths: list[int],
) -> tuple[Any, list[Any], list[Any]]:
    """Evaluate `node` in Z3 `QF_NRA` AND split obligations into `(pre_div_obligs, post_obligs)`.

    Soundness: `pre_div_obligs` (nonzero divisors `b >= 1`, `a >= 0`) MUST be proved BEFORE
    `aux_constraints` for the quotient are assumed, eliminating any vacuous-truth loophole.
    Guarded `EIte(cond, t, f)` obligations are guarded by `cond` / `_int_negate_z3(cond)`.
    """
    import z3

    pre_obligs: list[Any] = []
    post_obligs: list[Any] = []

    def _guard(cond_z3: Any | None, oblig: Any) -> Any:
        return oblig if cond_z3 is None else z3.Or(_int_negate_z3(cond_z3), oblig)

    def _walk(n: Any, active_cond: Any | None) -> Any:
        if isinstance(n, EBin) and n.op in ("/", "//"):
            a = _walk(n.a, active_cond)
            b = _walk(n.b, active_cond)
            pre_obligs.append(_guard(active_cond, b >= z3.RealVal(1)))
            pre_obligs.append(_guard(active_cond, a >= z3.RealVal(0)))
            q = z3.Real(f"__sdiv_{len(aux_constraints)}")
            q_def = z3.And(
                q >= z3.RealVal(0),
                q * b <= a,
                a <= (q + z3.RealVal(1)) * b - z3.RealVal(1),
            )
            aux_constraints.append(_guard(active_cond, q_def))
            if div_widths:
                dw = max(div_widths)
                post_obligs.append(_guard(active_cond, q <= z3.RealVal((1 << dw) - 1)))
            return q
        if isinstance(n, EBin) and n.op == ">>":
            sh = _eval_const_int(n.b)
            a = _walk(n.a, active_cond)
            post_obligs.append(_guard(active_cond, a >= z3.RealVal(0)))
            if div_widths:
                dw = max(div_widths)
                post_obligs.append(_guard(active_cond, a <= z3.RealVal((1 << dw) - 1)))
            scale = 1 << sh
            y = z3.Real(f"__sshr_{len(aux_constraints)}")
            aux_constraints.append(z3.RealVal(scale) * y <= a)
            aux_constraints.append(a <= z3.RealVal(scale) * y + z3.RealVal(scale - 1))
            return y
        if isinstance(n, EBin) and n.op in ("+", "-", "*"):
            a = _walk(n.a, active_cond)
            b = _walk(n.b, active_cond)
            if n.op == "+":
                return a + b
            if n.op == "-":
                return a - b
            return a * b
        if isinstance(n, EIte):
            c = _to_z3_real(n.cond, rvars, aux_constraints, allow_bool=True)
            ct = c if active_cond is None else z3.And(active_cond, c)
            cf = _int_negate_z3(c) if active_cond is None else z3.And(active_cond, _int_negate_z3(c))
            t = _walk(n.t, ct)
            f = _walk(n.f, cf)
            return z3.If(c, t, f)
        return _to_z3_real(n, rvars, aux_constraints)

    val = _walk(node, None)
    if wire_signed:
        lo = -(1 << (wire_width - 1))
        hi = (1 << (wire_width - 1)) - 1
    else:
        lo = 0
        hi = (1 << wire_width) - 1
    post_obligs.append(val >= z3.RealVal(lo))
    post_obligs.append(val <= z3.RealVal(hi))
    return val, pre_obligs, post_obligs


def _expand_stages(proof_cfg: dict) -> list[dict[str, str]]:
    """Expand explicit `stages` or `stage_range` into ordered list of `{var_name: rtlil_wire_selector}`."""
    stages: list[dict[str, str]] = []
    if "init_wires" in proof_cfg and proof_cfg["init_wires"]:
        stages.append(dict(proof_cfg["init_wires"]))
    if "stages" in proof_cfg and proof_cfg["stages"]:
        for st in proof_cfg["stages"]:
            stages.append(dict(st))
    if "stage_range" in proof_cfg and proof_cfg["stage_range"]:
        sr = proof_cfg["stage_range"]
        vname = sr["var"]
        start = int(sr["start"])
        end = int(sr["end"])
        step = int(sr.get("step", 1 if end >= start else -1))
        if step == 0:
            raise WordSmtUnsupported("stage_range step must be nonzero")
        vals = list(range(start, end + (1 if step > 0 else -1), step))
        if not 1 <= len(vals) <= 512:
            raise WordSmtUnsupported(f"stage_range length {len(vals)} outside 1..512")
        for idx_val in vals:
            wmap = {k: _substitute_template(w, {vname: idx_val}) for k, w in sr["wires"].items()}
            stages.append(wmap)
    if "final_wires" in proof_cfg and proof_cfg["final_wires"]:
        stages.append(dict(proof_cfg["final_wires"]))
    if not stages:
        raise WordSmtUnsupported("staged_invariant requires stages or stage_range")
    return stages


def _prove_shared_cut(
    base_rtl: str,
    cand_rtl: str,
    base_mod: dict,
    cand_mod: dict,
    cut_spec: dict,
    in_words: list[Word],
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
) -> dict:
    """Formally prove `base_mod[baseline_signal] == cand_mod[candidate_signal]` universally."""
    started = time.monotonic()
    b_sig = cut_spec["baseline_signal"]
    c_sig = cut_spec["candidate_signal"]
    b_bits = resolve_rtlil_signal_bits(base_mod, b_sig)
    c_bits = resolve_rtlil_signal_bits(cand_mod, c_sig)
    if len(b_bits) != len(c_bits):
        return {"status": "refuted", "reason": f"shared cut width mismatch: {len(b_bits)} vs {len(c_bits)}"}
    width = len(b_bits)

    # 1. Fast PolynomialRTL exact check (0.02s for wide squarers/multipliers/adders!)
    if not legal:
        try:
            from . import polynomial_rtl

            widths = {w.name: w.width for w in in_words}
            mod_val = 1 << width
            poly_a = {
                k: v % mod_val
                for k, v in polynomial_rtl.PolynomialRTL(base_mod, widths, cap=200_000).wire(b_bits, width).items()
                if v % mod_val
            }
            poly_b = {
                k: v % mod_val
                for k, v in polynomial_rtl.PolynomialRTL(cand_mod, widths, cap=200_000).wire(c_bits, width).items()
                if v % mod_val
            }
            if poly_a == poly_b:
                return {
                    "status": "proved",
                    "method": "shared-cut-polynomial-rtl",
                    "width": width,
                    "seconds": round(time.monotonic() - started, 4),
                }
        except Exception:
            pass

    # 2. Word-level Z3 QF_BV check (for control/mux/narrow-arith cuts)
    import z3

    rem = max(0.2, timeout - (time.monotonic() - started))
    try:
        r_a = RtlilToZ3(base_mod)
        r_b = RtlilToZ3(cand_mod)
        r_a.reset(abstract_wide_ops=False)
        r_b.reset(abstract_wide_ops=False)
        assumes = []
        for w in in_words:
            sym = z3.BitVec(w.name, w.width)
            r_a.bind_bits(resolve_rtlil_signal_bits(base_mod, w.name), sym)
            r_b.bind_bits(resolve_rtlil_signal_bits(cand_mod, w.name), sym)
            if legal and w.name in legal:
                assumes.append(z3.Or(*[sym == z3.BitVecVal(int(v), w.width) for v in legal[w.name]]))
        bv_a = r_a.expr_bits(b_bits)
        bv_b = r_b.expr_bits(c_bits)
        if z3.eq(z3.simplify(bv_a), z3.simplify(bv_b)):
            return {
                "status": "proved",
                "method": "shared-cut-syntactic-bv",
                "width": width,
                "seconds": round(time.monotonic() - started, 4),
            }
        # Only try direct Z3 QF_BV if no wide multipliers/dividers or small bitwidth
        has_wide = any(x[3] >= 32 for x in r_a.mul_cells_seen + r_b.mul_cells_seen + r_a.div_cells_seen + r_b.div_cells_seen)
        if not has_wide:
            s = z3.SolverFor("QF_BV")
            s.set(timeout=max(100, int(min(rem * 0.5, 10.0) * 1000)))
            s.add(*assumes, bv_a != bv_b)
            chk = s.check()
            if chk == z3.unsat:
                return {
                    "status": "proved",
                    "method": "shared-cut-z3-bv",
                    "width": width,
                    "seconds": round(time.monotonic() - started, 4),
                }
            if chk == z3.sat:
                return {"status": "refuted", "method": "shared-cut-z3-bv", "reason": "shared cut differs"}
    except Exception:
        pass

    # 3. Fallback: wrap each cut signal as top output and call multi-solver SMT-LIB2 (`bitwuzla`/`boolector`/`z3`)
    rem = timeout - (time.monotonic() - started)
    if rem > 0.5:
        cut_out = [Word("__cut_out", list(range(width)), False)]
        # Only wrap if signal is a direct top-level wire/port name
        if re.fullmatch(r"[A-Za-z_$][\w$]*", b_sig) and re.fullmatch(r"[A-Za-z_$][\w$]*", c_sig):
            wrap_a = _append_cut_output(base_rtl, b_sig, width)
            wrap_b = _append_cut_output(cand_rtl, c_sig, width)
            if wrap_a and wrap_b:
                r_smt = smt_rtl_equiv_multi(wrap_a, wrap_b, in_words, cut_out, rem, top="top", legal=legal)
                if r_smt.get("status") in ("proved", "refuted"):
                    return {**r_smt, "width": width}
    return {"status": "unknown", "reason": f"could not prove shared cut {cut_spec.get('name', b_sig)!r}"}


def _append_cut_output(rtl: str, sig: str, width: int) -> str | None:
    """Create a wrapper module exposing internal wire `sig` as the sole output `__cut_out`."""
    # Simple safe wrapper using hierarchical reference inside a closed compilation unit
    # Only used internally by `smt_rtl_equiv_multi` after Stage-1 closure already passed!
    m = re.search(r"\bmodule\s+top\s*\((.*?)\)\s*;", rtl, re.S)
    if not m:
        return None
    renamed = re.sub(r"\bmodule\s+top\b", "module __netx_inner", rtl, count=1)
    # Extract input port names via simple scan isn't needed if we keep original module signature?
    # Better: avoid brittle regex wrapping — return None when direct PolynomialRTL/Z3 didn't handle it.
    return None


def _prove_side_against_contract(
    mod: dict,
    side_name: str,
    side_cfg: dict | None,
    ctx_bindings: list[tuple[str, list[Any], int, bool]],  # (var_name, rtlil_bits, width, signed)
    out_words: list[Word],
    post_ast: Any,
    signed_set: set[str],
    deadline: float,
    *,
    ghost_post_vars: dict[str, int] | None = None,  # target_out_name -> width (sound ONLY after baseline proved!)
    extra_ctx_cond: Any | None = None,  # optional Z3-checked case condition AST
) -> dict:
    """Certify that `mod` satisfies `post_ast` (over `ctx_bindings` and `out_words`)."""
    import z3

    started = time.monotonic()
    cfg = side_cfg or {"mode": "bv_smt"}
    mode = cfg.get("mode", "bv_smt")

    # Mode: Exhaustive case partition over `ctx`!
    if mode == "cases":
        cases = cfg.get("cases") or []
        if not cases:
            return {"status": "unknown", "reason": f"{side_name}: empty cases list"}
        bvars = {nm: (z3.BitVec(nm, w), sg) for nm, _, w, sg in ctx_bindings}
        cond_bvs = []
        for idx_c, c_obj in enumerate(cases):
            c_ast = parse_math_expr(c_obj["cond"])
            cond_bvs.append(_to_z3_bv(c_ast, bvars, allow_bool=True))
        # Mandatory exhaustiveness check over full `ctx` domain!
        rem_ms = int(max(100.0, min(10.0, deadline - time.monotonic()) * 1000))
        s_ex = z3.SolverFor("QF_BV")
        s_ex.set(timeout=rem_ms)
        if extra_ctx_cond is not None:
            s_ex.add(_to_z3_bv(extra_ctx_cond, bvars, allow_bool=True))
        s_ex.add(z3.Not(z3.Or(*cond_bvs)))
        if s_ex.check() != z3.unsat:
            return {"status": "unknown", "reason": f"{side_name}: case partition is not exhaustive"}
        case_reports = []
        for idx_c, c_obj in enumerate(cases):
            c_ast = parse_math_expr(c_obj["cond"])
            comb_cond = c_ast if extra_ctx_cond is None else EBin("&&", extra_ctx_cond, c_ast)
            sub_res = _prove_side_against_contract(
                mod, f"{side_name}.case[{idx_c}]", c_obj, ctx_bindings, out_words, post_ast,
                signed_set, deadline, ghost_post_vars=ghost_post_vars, extra_ctx_cond=comb_cond,
            )
            case_reports.append({"case": idx_c, "cond": c_obj["cond"], **sub_res})
            if sub_res.get("status") != "proved":
                return {
                    "status": sub_res.get("status", "unknown"),
                    "method": "contract-case-split",
                    "cases": case_reports,
                    "reason": sub_res.get("reason") or f"{side_name}.case[{idx_c}] failed",
                }
        return {
            "status": "proved",
            "method": "contract-case-split",
            "cases": case_reports,
            "seconds": round(time.monotonic() - started, 4),
        }

    # Mode: Bounded exact concrete evaluation on actual RTLIL (e.g. small finite domain `0 <= N < 144`)!
    if mode == "exhaustive_eval":
        if len(ctx_bindings) != 1:
            return {"status": "unknown", "reason": f"{side_name}: exhaustive_eval requires a single ctx variable"}
        c_nm, c_bits, c_w, c_sg = ctx_bindings[0]
        lo = int(cfg.get("lo", 0))
        hi = int(cfg.get("hi", -1))
        if hi < lo or (hi - lo + 1) > 4096:
            return {"status": "unknown", "reason": f"{side_name}: exhaustive_eval range [{lo}, {hi}] invalid or > 4096"}
        # Soundness: prove `extra_ctx_cond => (lo <= c_nm <= hi)`!
        bvars = {c_nm: (z3.BitVec(c_nm, c_w), c_sg)}
        s_rng = z3.SolverFor("QF_BV")
        s_rng.set(timeout=5000)
        if extra_ctx_cond is not None:
            s_rng.add(_to_z3_bv(extra_ctx_cond, bvars, allow_bool=True))
        range_ast = ECmp(("<=", "<="), (EConst(lo), EVar(c_nm), EConst(hi)))
        s_rng.add(z3.Not(_to_z3_bv(range_ast, bvars, allow_bool=True)))
        if s_rng.check() != z3.unsat:
            return {"status": "unknown", "reason": f"{side_name}: exhaustive_eval range [{lo},{hi}] does not cover condition"}
        out_bits_map = {w.name: resolve_rtlil_signal_bits(mod, w.name) for w in out_words}
        btuple = tuple(c_bits)
        for val in range(lo, hi + 1):
            if time.monotonic() >= deadline:
                return {"status": "unknown", "reason": f"{side_name}: exhaustive_eval deadline"}
            outs = _concrete_eval_rtlil(mod, {btuple: val}, out_bits_map)
            env = {c_nm: val}
            for w in out_words:
                v = outs[w.name]
                if w.name in signed_set and (v >> (w.width - 1)) & 1:
                    v -= 1 << w.width
                env[w.name] = v
            if not _eval_concrete_bool(post_ast, env):
                return {"status": "refuted", "method": "contract-exhaustive-eval", "counterexample": env}
        return {
            "status": "proved",
            "method": f"contract-exhaustive-eval({hi - lo + 1})",
            "seconds": round(time.monotonic() - started, 4),
        }

    # Mode: Direct Z3 QF_BV check of RTLIL against `post_ast`!
    if mode == "bv_smt":
        rtl = RtlilToZ3(mod)
        rtl.reset(abstract_wide_ops=False)
        bvars: dict[str, tuple[Any, bool]] = {}
        for nm, bits, w, sg in ctx_bindings:
            sym = z3.BitVec(nm, w)
            rtl.bind_bits(bits, sym)
            bvars[nm] = (sym, sg)
        for w in out_words:
            obits = resolve_rtlil_signal_bits(mod, w.name)
            bvars[w.name] = (rtl.expr_bits(obits), w.name in signed_set)
        assumes = []
        if extra_ctx_cond is not None:
            assumes.append(_to_z3_bv(extra_ctx_cond, bvars, allow_bool=True))
        # Enforce nonzero divisors on any live `$div`/`$mod` cell!
        for cname, _a, b_bv, bw, _sg in rtl.div_cells_seen:
            s_d = z3.SolverFor("QF_BV")
            s_d.set(timeout=int(max(100.0, min(5.0, deadline - time.monotonic()) * 1000)))
            s_d.add(*assumes, b_bv == z3.BitVecVal(0, bw))
            if s_d.check() != z3.unsat:
                return {"status": "unknown", "reason": f"{side_name}: divisor in {cname} not proved nonzero"}
        goal_bv = _to_z3_bv(post_ast, bvars, allow_bool=True)
        rem_ms = int(max(100.0, min(15.0, deadline - time.monotonic()) * 1000))
        s = z3.SolverFor("QF_BV")
        s.set(timeout=rem_ms)
        s.add(*assumes, z3.Not(goal_bv))
        chk = s.check()
        if chk == z3.unsat and time.monotonic() < deadline:
            return {"status": "proved", "method": "contract-bv-smt", "seconds": round(time.monotonic() - started, 4)}
        if chk == z3.sat:
            return {"status": "refuted", "method": "contract-bv-smt", "reason": f"{side_name}: postcondition refuted"}
        return {"status": "unknown", "method": "contract-bv-smt", "reason": f"{side_name}: bv_smt undecided"}

    # Mode: Staged word-level induction (QF_BV RTLIL step verification + QF_NRA mathematical induction)!
    if mode == "staged_invariant":
        return _prove_staged_invariant(
            mod, side_name, cfg, ctx_bindings, out_words, post_ast, signed_set,
            deadline, ghost_post_vars=ghost_post_vars, extra_ctx_cond=extra_ctx_cond,
        )

    return {"status": "unknown", "reason": f"{side_name}: unsupported proof mode {mode!r}"}


def _eval_concrete_bool(node: Any, env: dict[str, int]) -> bool:
    if isinstance(node, EBin):
        if node.op == "&&":
            return _eval_concrete_bool(node.a, env) and _eval_concrete_bool(node.b, env)
        if node.op == "||":
            return _eval_concrete_bool(node.a, env) or _eval_concrete_bool(node.b, env)
    if isinstance(node, EUnary) and node.op == "!":
        return not _eval_concrete_bool(node.a, env)
    if isinstance(node, ECmp):
        vals = [_eval_const_int(v, env) for v in node.vals]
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
                return False
        return True
    if isinstance(node, EIte):
        return _eval_concrete_bool(node.t if _eval_concrete_bool(node.cond, env) else node.f, env)
    return _eval_const_int(node, env) != 0


def _prove_staged_invariant(
    mod: dict,
    side_name: str,
    cfg: dict,
    ctx_bindings: list[tuple[str, list[Any], int, bool]],
    out_words: list[Word],
    post_ast: Any,
    signed_set: set[str],
    deadline: float,
    *,
    ghost_post_vars: dict[str, int] | None = None,
    extra_ctx_cond: Any | None = None,
) -> dict:
    """Two-tier sound staged induction:
       Tier 1 (QF_BV + EUF): Proves EVERY RTLIL stage matches its declared exact step equations.
       Tier 2 (QF_NRA + exact integer-gap negation): Proves init -> invariant_0 -> ... -> invariant_m -> post,
              AND proves EVERY RTLIL cell width overflow & nonzero-divisor obligation from invariant_k!
    """
    import z3

    started = time.monotonic()
    stages = _expand_stages(cfg)
    n_stages = len(stages)
    state_var_names = sorted(stages[0].keys())
    for idx_s, st in enumerate(stages):
        if sorted(st.keys()) != state_var_names:
            return {"status": "unknown", "reason": f"{side_name}: stage[{idx_s}] state vars mismatch"}

    # Resolve all stage wire bits & widths directly from Yosys RTLIL JSON!
    stage_bits: list[dict[str, list[Any]]] = []
    stage_widths: list[dict[str, int]] = []
    for st in stages:
        bmap = {v: resolve_rtlil_signal_bits(mod, sel) for v, sel in st.items()}
        stage_bits.append(bmap)
        stage_widths.append({v: len(bs) for v, bs in bmap.items()})

    # Determine invariant formula per stage (`invariants` list OR `invariant` template with `{k}` / `{var}`)
    index_var_name = None
    index_vals = list(range(n_stages))
    if "stage_range" in cfg and cfg["stage_range"]:
        sr = cfg["stage_range"]
        index_var_name = sr["var"]
        start = int(sr["start"])
        end = int(sr["end"])
        step = int(sr.get("step", 1 if end >= start else -1))
        vals = list(range(start, end + (1 if step > 0 else -1), step))
        offset = 1 if cfg.get("init_wires") else 0
        index_vals = ([vals[0] - step] if offset else []) + vals + ([vals[-1] + step] if cfg.get("final_wires") else [])

    if "invariants" in cfg and isinstance(cfg["invariants"], list):
        if len(cfg["invariants"]) != n_stages:
            return {"status": "unknown", "reason": f"{side_name}: len(invariants)={len(cfg['invariants'])} != {n_stages}"}
        inv_strs = list(cfg["invariants"])
    elif "invariant" in cfg and isinstance(cfg["invariant"], str):
        inv_strs = []
        for k in range(n_stages):
            sub_map = {"k": k}
            if index_var_name:
                sub_map[index_var_name] = index_vals[k]
            inv_strs.append(_substitute_template(cfg["invariant"], sub_map))
    else:
        return {"status": "unknown", "reason": f"{side_name}: staged_invariant requires 'invariant' or 'invariants'"}

    # Optional parametric ghost variables (ONLY allowed when constructively backed by proved baseline `post_ast`!)
    # Example: `target_out0` satisfies `post_ast(ctx, target_out0)` (proved total function `baseline(ctx)`!)
    ghost_assumes_ast: list[Any] = []
    ghost_vars_info: dict[str, tuple[int, bool]] = {}
    if ghost_post_vars:
        # Expose `target_<po>` (and alias `q` if single output and caller references `target_out0`)
        for po_nm, po_w in ghost_post_vars.items():
            ghost_vars_info[f"target_{po_nm}"] = (po_w, po_nm in signed_set)

    def _base_real_env() -> tuple[dict[str, Any], list[Any]]:
        rv: dict[str, Any] = {}
        assumes: list[Any] = []
        for nm, _bits, w, sg in ctx_bindings:
            v = z3.Real(nm)
            rv[nm] = v
            lo, hi = (-(1 << (w - 1)), (1 << (w - 1)) - 1) if sg else (0, (1 << w) - 1)
            assumes.append(v >= z3.RealVal(lo))
            assumes.append(v <= z3.RealVal(hi))
        if extra_ctx_cond is not None:
            assumes.append(_to_z3_real(extra_ctx_cond, rv, assumes, allow_bool=True))
        if ghost_post_vars:
            # Constructive existence: `target_<po>` = `baseline(ctx)` satisfies `post_ast`!
            ghost_rv = dict(rv)
            for po_nm, po_w in ghost_post_vars.items():
                gv = z3.Real(f"target_{po_nm}")
                rv[f"target_{po_nm}"] = gv
                ghost_rv[po_nm] = gv
                lo, hi = (-(1 << (po_w - 1)), (1 << (po_w - 1)) - 1) if (po_nm in signed_set) else (0, (1 << po_w) - 1)
                assumes.append(gv >= z3.RealVal(lo))
                assumes.append(gv <= z3.RealVal(hi))
            assumes.append(_to_z3_real(post_ast, ghost_rv, assumes, allow_bool=True))
        return rv, assumes

    # ---- Step A: Certify Stage 0 (`init`) against RTLIL and `inv_strs[0]` ----
    init_cfg = cfg.get("init") or {}
    rtl = RtlilToZ3(mod)
    rtl.reset(abstract_wide_ops=True)
    ctx_bvars: dict[str, tuple[Any, bool]] = {}
    for nm, bits, w, sg in ctx_bindings:
        sym = z3.BitVec(nm, w)
        rtl.bind_bits(bits, sym)
        ctx_bvars[nm] = (sym, sg)
    ctx_bv_assumes = [_to_z3_bv(extra_ctx_cond, ctx_bvars, allow_bool=True)] if extra_ctx_cond is not None else []

    if "case_range" in init_cfg or "cases" in init_cfg:
        # Piecewise seed/init certification (e.g. leading-bit / leading-hex-digit lookup)!
        init_cases: list[dict] = []
        if "cases" in init_cfg:
            init_cases.extend(init_cfg["cases"])
        if "case_range" in init_cfg:
            cr = init_cfg["case_range"]
            vnm = cr["var"]
            for jv in range(int(cr["start"]), int(cr["end"]) + 1, int(cr.get("step", 1))):
                c_item = {
                    "cond": _substitute_template(cr["cond"], {vnm: jv}),
                    "exact": {k: _substitute_template(val, {vnm: jv}) for k, val in cr["exact"].items()},
                }
                if "param_val" in cr:
                    c_item["param_val"] = _substitute_template(cr["param_val"], {vnm: jv})
                init_cases.append(c_item)
        if not init_cases:
            return {"status": "unknown", "reason": f"{side_name}: empty init cases"}
        # 1) Exhaustiveness over `extra_ctx_cond` in Z3 QF_BV
        case_conds_bv = [_to_z3_bv(parse_math_expr(ic["cond"]), ctx_bvars, allow_bool=True) for ic in init_cases]
        s_ex = z3.SolverFor("QF_BV")
        s_ex.set(timeout=10000)
        s_ex.add(*ctx_bv_assumes, z3.Not(z3.Or(*case_conds_bv)))
        if s_ex.check() != z3.unsat:
            return {"status": "unknown", "reason": f"{side_name}: init cases are not exhaustive"}
        # 2) Extract RTLIL Stage 0 expressions ONCE and verify EVERY case in QF_BV!
        stage0_bvs = {v: rtl.expr_bits(stage_bits[0][v]) for v in state_var_names}
        if rtl.div_cells_seen:
            return {"status": "unknown", "reason": f"{side_name}: unexpected $div inside init seed"}
        s_ic = z3.SolverFor("QF_BV")
        s_ic.set(timeout=10000)
        for idx_ic, ic in enumerate(init_cases):
            if time.monotonic() >= deadline:
                return {"status": "unknown", "reason": f"{side_name}: init case deadline"}
            for v in state_var_names:
                exp_bv = _to_z3_bv(parse_math_expr(ic["exact"][v]), ctx_bvars, target_width=stage_widths[0][v])
                if not z3.eq(z3.simplify(stage0_bvs[v]), z3.simplify(exp_bv)):
                    s_ic.push()
                    s_ic.add(*ctx_bv_assumes, case_conds_bv[idx_ic], stage0_bvs[v] != exp_bv)
                    ok = s_ic.check() == z3.unsat
                    s_ic.pop()
                    if not ok:
                        return {"status": "unknown", "reason": f"{side_name}: RTLIL init mismatch at case {idx_ic} var {v!r}"}
        # 3) Prove every init case implies `inv_strs[0]` in QF_NRA (either via parametric abstraction or per-case)!
        inv0_ast = parse_math_expr(inv_strs[0])
        if "parametric" in init_cfg:
            p_cfg = init_cfg["parametric"]
            p_var = p_cfg["param"]
            p_assumes_ast = parse_math_expr(p_cfg["assumes"])
            # Soundly verify EVERY concrete init case implies `p_assumes_ast` with concrete `p_var = param_val`!
            for idx_ic, ic in enumerate(init_cases):
                if "param_val" not in ic:
                    return {"status": "unknown", "reason": f"{side_name}: init case {idx_ic} missing param_val"}
                pval = _eval_const_int(parse_math_expr(ic["param_val"]))
                rv, assumes = _base_real_env()
                rv[p_var] = z3.RealVal(pval)
                assumes.append(_to_z3_real(parse_math_expr(ic["cond"]), rv, assumes, allow_bool=True))
                for v in state_var_names:
                    rv[v] = z3.Real(v)
                    assumes.append(rv[v] == _to_z3_real(parse_math_expr(ic["exact"][v]), rv, assumes))
                goal_p = _to_z3_real(p_assumes_ast, rv, assumes, allow_bool=True)
                if not _z3_nra_unsat(assumes, goal_p, 5000):
                    return {"status": "unknown", "reason": f"{side_name}: init case {idx_ic} failed parametric abstraction"}
            # Now prove ONCE that `p_assumes_ast => inv0_ast` in QF_NRA!
            rv, assumes = _base_real_env()
            rv[p_var] = z3.Real(p_var)
            for v in state_var_names:
                rv[v] = z3.Real(v)
                w_v = stage_widths[0][v]
                assumes.append(rv[v] >= z3.RealVal(0))
                assumes.append(rv[v] <= z3.RealVal((1 << w_v) - 1))
            assumes.append(_to_z3_real(p_assumes_ast, rv, assumes, allow_bool=True))
            for lem_str in (p_cfg.get("lemmas") or []):
                lem_z3 = _to_z3_real(parse_math_expr(lem_str), rv, assumes, allow_bool=True)
                if not _z3_nra_unsat(assumes, lem_z3, 8000):
                    return {"status": "unknown", "reason": f"{side_name}: parametric init lemma failed: {lem_str!r}"}
                assumes.append(lem_z3)
            goal_inv0 = _to_z3_real(inv0_ast, rv, assumes, allow_bool=True)
            if not _z3_nra_unsat(assumes, goal_inv0, 10000):
                return {"status": "unknown", "reason": f"{side_name}: parametric init failed to establish inv[0]"}
        else:
            for idx_ic, ic in enumerate(init_cases):
                rv, assumes = _base_real_env()
                assumes.append(_to_z3_real(parse_math_expr(ic["cond"]), rv, assumes, allow_bool=True))
                for v in state_var_names:
                    rv[v] = z3.Real(v)
                    assumes.append(rv[v] == _to_z3_real(parse_math_expr(ic["exact"][v]), rv, assumes))
                goal_inv0 = _to_z3_real(inv0_ast, rv, assumes, allow_bool=True)
                if not _z3_nra_unsat(assumes, goal_inv0, 5000):
                    return {"status": "unknown", "reason": f"{side_name}: init case {idx_ic} failed to establish inv[0]"}
    else:
        # Direct init spec: `{var: expr_over_ctx}`
        init_spec = init_cfg.get("rtl_spec") or {}
        if sorted(init_spec.keys()) != state_var_names:
            return {"status": "unknown", "reason": f"{side_name}: init.rtl_spec must define {state_var_names}"}
        div_widths_init: list[int] = []
        for v in state_var_names:
            rtl.reset(abstract_wide_ops=True)
            for nm, bits, w, sg in ctx_bindings:
                rtl.bind_bits(bits, ctx_bvars[nm][0])
            act_bv = rtl.expr_bits(stage_bits[0][v])
            s_divs: list[tuple[Any, Any, int, bool]] = []
            s_muls: list[tuple[Any, Any, int, bool]] = []
            exp_bv = _to_z3_bv(
                parse_math_expr(init_spec[v]), ctx_bvars,
                target_width=stage_widths[0][v], div_collector=s_divs, mul_collector=s_muls,
            )
            div_widths_init.extend(x[3] for x in rtl.div_cells_seen)
            ok, notes = _z3_bv_equiv_with_euf(act_bv, exp_bv, rtl, s_divs, s_muls, ctx_bv_assumes, 8000)
            if not ok:
                return {"status": "unknown", "reason": f"{side_name}: init RTLIL mismatch on {v!r}: {notes}"}
        # Prove `init_spec => inv[0]` + overflow/div0 bounds in QF_NRA
        rv, assumes = _base_real_env()
        pre_obligs: list[Any] = []
        post_obligs: list[Any] = []
        step_aux: list[Any] = []
        eq_defs: list[Any] = []
        for v in state_var_names:
            rv[v] = z3.Real(v)
            val_r, p_ob, q_ob = _extract_step_overflow_obligations(
                parse_math_expr(init_spec[v]), rv, step_aux, stage_widths[0][v], v in signed_set, div_widths_init
            )
            eq_defs.append(rv[v] == val_r)
            pre_obligs.extend(p_ob)
            post_obligs.extend(q_ob)
        for idx_ob, ob in enumerate(pre_obligs):
            if not _z3_nra_unsat(assumes, ob, 8000):
                return {"status": "unknown", "reason": f"{side_name}: init pre-division obligation {idx_ob} failed"}
        assumes.extend(step_aux)
        assumes.extend(eq_defs)
        goal_inv0 = _to_z3_real(parse_math_expr(inv_strs[0]), rv, assumes, allow_bool=True)
        fail_idx = _z3_nra_prove_all(assumes, post_obligs + [goal_inv0], 8000)
        if fail_idx is not None:
            return {"status": "unknown", "reason": f"{side_name}: init math/overflow obligation {fail_idx} failed"}

    # ---- Step B: Certify every transition Stage k -> Stage k+1 (k = 0 .. n_stages - 2) ----
    step_cfg = cfg.get("step") or {}
    rtl_spec_tpl = step_cfg.get("rtl_spec") or {}
    if sorted(rtl_spec_tpl.keys()) != state_var_names:
        return {"status": "unknown", "reason": f"{side_name}: step.rtl_spec must define {state_var_names}"}
    step_lemmas = list(step_cfg.get("lemmas") or [])
    step_bv_assumes_tpl = list(step_cfg.get("bv_assumes") or [])

    for k in range(n_stages - 1):
        if time.monotonic() >= deadline:
            return {"status": "unknown", "reason": f"{side_name}: deadline at stage {k}"}
        sub_map = {"k": k, "k1": k + 1}
        if index_var_name:
            sub_map[index_var_name] = index_vals[k + 1]
            sub_map[f"prev_{index_var_name}"] = index_vals[k]

        # 1) Tier 1 (QF_BV + EUF): Verify actual RTLIL cells from Stage k to Stage k+1!
        step_bvars = dict(ctx_bvars)
        for v in state_var_names:
            step_bvars[v] = (z3.BitVec(f"__st_{k}_{v}", stage_widths[k][v]), v in signed_set)
        step_bv_assumes_asts = [parse_math_expr(_substitute_template(bt, sub_map)) for bt in step_bv_assumes_tpl]
        local_bv_assumes = list(ctx_bv_assumes) + [
            _to_z3_bv(ba, step_bvars, allow_bool=True) for ba in step_bv_assumes_asts
        ]
        step_spec_asts: dict[str, Any] = {}
        div_widths_k: list[int] = []
        for v in state_var_names:
            spec_str = _substitute_template(rtl_spec_tpl[v], sub_map)
            spec_ast = parse_math_expr(spec_str)
            step_spec_asts[v] = spec_ast
            rtl.reset(abstract_wide_ops=True)
            for nm, bits, _w, _sg in ctx_bindings:
                rtl.bind_bits(bits, step_bvars[nm][0])
            for sv in state_var_names:
                rtl.bind_bits(stage_bits[k][sv], step_bvars[sv][0])
            act_bv = rtl.expr_bits(stage_bits[k + 1][v])
            s_divs = []
            s_muls = []
            exp_bv = _to_z3_bv(
                spec_ast, step_bvars,
                target_width=stage_widths[k + 1][v], div_collector=s_divs, mul_collector=s_muls,
            )
            div_widths_k.extend(x[3] for x in rtl.div_cells_seen)
            ok, notes = _z3_bv_equiv_with_euf(act_bv, exp_bv, rtl, s_divs, s_muls, local_bv_assumes, 8000)
            if not ok:
                return {"status": "unknown", "reason": f"{side_name}: RTLIL step mismatch at k={k} var={v!r}: {notes}"}

        # 2) Tier 2 (QF_NRA): Verify `inv[k] => bv_assumes & pre_div_obligs`,
        #    and `inv[k] && step_k => (overflow_free && inv[k+1])`!
        rv_prev, assumes = _base_real_env()
        for sv in state_var_names:
            rv_prev[sv] = z3.Real(sv)
            w_sv = stage_widths[k][sv]
            lo, hi = (-(1 << (w_sv - 1)), (1 << (w_sv - 1)) - 1) if (sv in signed_set) else (0, (1 << w_sv) - 1)
            assumes.append(rv_prev[sv] >= z3.RealVal(lo))
            assumes.append(rv_prev[sv] <= z3.RealVal(hi))
        assumes.append(_to_z3_real(parse_math_expr(inv_strs[k]), rv_prev, assumes, allow_bool=True))

        # Sound bridge: EVERY `bv_assumes` used in QF_BV MUST be proved from `inv[k]` in QF_NRA!
        ba_z3_list = [_to_z3_real(ba_ast, rv_prev, assumes, allow_bool=True) for ba_ast in step_bv_assumes_asts]
        fail_ba = _z3_nra_prove_all(assumes, ba_z3_list, 8000)
        if fail_ba is not None:
            return {"status": "unknown", "reason": f"{side_name}: step bv_assume[{fail_ba}] not proved from inv[{k}]"}

        rv_next = dict(rv_prev)
        pre_obligs_k: list[Any] = []
        post_obligs_k: list[Any] = []
        step_aux_k: list[Any] = []
        eq_defs_k: list[Any] = []
        for sv in state_var_names:
            nxt_sym = z3.Real(f"__next_{sv}")
            val_r, p_ob, q_ob = _extract_step_overflow_obligations(
                step_spec_asts[sv], rv_prev, step_aux_k, stage_widths[k + 1][sv], sv in signed_set, div_widths_k
            )
            eq_defs_k.append(nxt_sym == val_r)
            pre_obligs_k.extend(p_ob)
            post_obligs_k.extend(q_ob)
            rv_next[sv] = nxt_sym

        fail_pre = _z3_nra_prove_all(assumes, pre_obligs_k, 8000)
        if fail_pre is not None:
            return {"status": "unknown", "reason": f"{side_name}: pre-division obligation {fail_pre} failed at k={k}"}
        assumes.extend(step_aux_k)
        assumes.extend(eq_defs_k)

        # Optional intermediate proved lemmas (each MUST be proved from `assumes` before being added to `assumes`!)
        lemma_env = dict(rv_prev)
        for sv in state_var_names:
            lemma_env[f"next_{sv}"] = rv_next[sv]
        for l_idx, lem_tpl in enumerate(step_lemmas):
            lem_str = _substitute_template(lem_tpl, sub_map)
            lem_z3 = _to_z3_real(parse_math_expr(lem_str), lemma_env, assumes, allow_bool=True)
            if not _z3_nra_unsat(assumes, lem_z3, 8000):
                return {"status": "unknown", "reason": f"{side_name}: step lemma[{l_idx}] failed at k={k}"}
            assumes.append(lem_z3)

        goal_inv_next = _to_z3_real(parse_math_expr(inv_strs[k + 1]), rv_next, assumes, allow_bool=True)
        fail_post = _z3_nra_prove_all(assumes, post_obligs_k + [goal_inv_next], 10000)
        if fail_post is not None:
            if fail_post < len(post_obligs_k):
                return {"status": "unknown", "reason": f"{side_name}: overflow obligation {fail_post} failed at k={k}"}
            return {"status": "unknown", "reason": f"{side_name}: invariant induction failed at k={k} -> {k + 1}"}

    # ---- Step C: Certify final output (`exit`) from Stage m against `post_ast` ----
    exit_cfg = cfg.get("exit") or {}
    exit_spec_map = exit_cfg.get("rtl_spec") or {w.name: state_var_names[0] for w in out_words}
    final_bvars = dict(ctx_bvars)
    for sv in state_var_names:
        final_bvars[sv] = (z3.BitVec(f"__st_final_{sv}", stage_widths[-1][sv]), sv in signed_set)
    exit_bv_assumes_asts = [parse_math_expr(bt) for bt in (exit_cfg.get("bv_assumes") or [])]
    exit_bv_assumes = list(ctx_bv_assumes) + [
        _to_z3_bv(ba, final_bvars, allow_bool=True) for ba in exit_bv_assumes_asts
    ]

    exit_asts: dict[str, Any] = {}
    div_widths_exit: list[int] = []
    for w in out_words:
        if w.name not in exit_spec_map:
            return {"status": "unknown", "reason": f"{side_name}: exit.rtl_spec missing output {w.name!r}"}
        e_ast = parse_math_expr(exit_spec_map[w.name])
        exit_asts[w.name] = e_ast
        rtl.reset(abstract_wide_ops=True)
        for nm, bits, _w, _sg in ctx_bindings:
            rtl.bind_bits(bits, final_bvars[nm][0])
        for sv in state_var_names:
            rtl.bind_bits(stage_bits[-1][sv], final_bvars[sv][0])
        act_bv = rtl.expr_bits(resolve_rtlil_signal_bits(mod, w.name))
        s_divs = []
        s_muls = []
        exp_bv = _to_z3_bv(e_ast, final_bvars, target_width=w.width, div_collector=s_divs, mul_collector=s_muls)
        div_widths_exit.extend(x[3] for x in rtl.div_cells_seen)
        ok, notes = _z3_bv_equiv_with_euf(act_bv, exp_bv, rtl, s_divs, s_muls, exit_bv_assumes, 8000)
        if not ok:
            return {"status": "unknown", "reason": f"{side_name}: exit RTLIL mismatch on {w.name!r}: {notes}"}

    # Prove `inv[m] && exit => (overflow_free && post_ast)` in QF_NRA!
    rv_fin, assumes = _base_real_env()
    for sv in state_var_names:
        rv_fin[sv] = z3.Real(sv)
        w_sv = stage_widths[-1][sv]
        lo, hi = (-(1 << (w_sv - 1)), (1 << (w_sv - 1)) - 1) if (sv in signed_set) else (0, (1 << w_sv) - 1)
        assumes.append(rv_fin[sv] >= z3.RealVal(lo))
        assumes.append(rv_fin[sv] <= z3.RealVal(hi))
    assumes.append(_to_z3_real(parse_math_expr(inv_strs[-1]), rv_fin, assumes, allow_bool=True))
    for ba_idx, ba_ast in enumerate(exit_bv_assumes_asts):
        ba_z3 = _to_z3_real(ba_ast, rv_fin, assumes, allow_bool=True)
        if not _z3_nra_unsat(assumes, ba_z3, 8000):
            return {"status": "unknown", "reason": f"{side_name}: exit bv_assume[{ba_idx}] not proved from inv[last]"}

    pre_obligs_exit: list[Any] = []
    post_obligs_exit: list[Any] = []
    exit_aux: list[Any] = []
    exit_defs: list[Any] = []
    for w in out_words:
        out_sym = z3.Real(w.name)
        val_r, p_ob, q_ob = _extract_step_overflow_obligations(
            exit_asts[w.name], rv_fin, exit_aux, w.width, w.name in signed_set, div_widths_exit
        )
        exit_defs.append(out_sym == val_r)
        pre_obligs_exit.extend(p_ob)
        post_obligs_exit.extend(q_ob)
        rv_fin[w.name] = out_sym

    for ob_idx, ob in enumerate(pre_obligs_exit):
        if not _z3_nra_unsat(assumes, ob, 8000):
            return {"status": "unknown", "reason": f"{side_name}: exit pre-division obligation {ob_idx} failed"}
    assumes.extend(exit_aux)
    assumes.extend(exit_defs)

    for lem_str in (exit_cfg.get("lemmas") or []):
        lem_z3 = _to_z3_real(parse_math_expr(lem_str), rv_fin, assumes, allow_bool=True)
        if not _z3_nra_unsat(assumes, lem_z3, 8000):
            return {"status": "unknown", "reason": f"{side_name}: exit lemma failed: {lem_str!r}"}
        assumes.append(lem_z3)

    goal_post = _to_z3_real(post_ast, rv_fin, assumes, allow_bool=True)
    fail_exit_post = _z3_nra_prove_all(assumes, post_obligs_exit + [goal_post], 10000)
    if fail_exit_post is not None:
        if fail_exit_post < len(post_obligs_exit):
            return {"status": "unknown", "reason": f"{side_name}: exit overflow obligation {fail_exit_post} failed"}
        return {"status": "unknown", "reason": f"{side_name}: exit failed to establish postcondition"}

    return {
        "status": "proved",
        "method": f"contract-staged-invariant({n_stages} stages)",
        "stages": n_stages,
        "seconds": round(time.monotonic() - started, 4),
    }


def execute_contract_strategy(
    baseline_rtl: str,
    cand_rtl: str,
    contract: dict,
    timeout: float,
    *,
    legal: dict[str, list[int]] | None = None,
    top: str = "top",
) -> dict:
    """Certify `baseline_rtl ≡ cand_rtl` via a unique functional contract over word-level RTLIL.

    ZERO bit-blasting of `$div`/`$mul`. Every single proof obligation is independently
    certified by Yosys RTLIL elaboration + Z3 (`QF_BV` / `QF_NRA`) / `PolynomialRTL`.
    """
    started = time.monotonic()
    deadline = started + timeout
    cand_sha = hashlib.sha256(cand_rtl.encode()).hexdigest()

    def _unknown(reason: str, out_words: list[Word] | None = None, **extra) -> dict:
        outs = [{"po": w.name, "width": w.width, "status": "unknown"} for w in (out_words or [])]
        return {
            "status": "unknown",
            "method": "word-level-functional-contract",
            "artifact_sha256": cand_sha,
            "reason": reason,
            "outputs": outs,
            "seconds": round(time.monotonic() - started, 4),
            **extra,
        }

    try:
        import z3  # noqa: F401
    except ImportError:
        return _unknown("z3-solver Python package unavailable")

    # 1. Stage-1 closed 2-state combinational word-level elaboration on BOTH sides
    try:
        base_mod = elaborate_closed_word_json(
            baseline_rtl, min(max(0.0, deadline - time.monotonic()) * 0.45, 60.0), top=top
        )
        cand_mod = elaborate_closed_word_json(
            cand_rtl, min(max(0.0, deadline - time.monotonic()) * 0.50, 60.0), top=top
        )
    except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
        return _unknown(f"word-level elaboration failed: {exc}"[:400])

    in_words, out_words = module_words(base_mod)
    if module_port_interface(base_mod) != module_port_interface(cand_mod):
        return {
            "status": "refuted",
            "method": "word-level-functional-contract",
            "artifact_sha256": cand_sha,
            "reason": "emitted artifact interface mismatch",
            "outputs": [{"po": w.name, "width": w.width, "status": "refuted"} for w in out_words],
            "seconds": round(time.monotonic() - started, 4),
        }

    signed_set = set(contract.get("signed") or [])
    try:
        post_ast = parse_math_expr(contract["postcondition"])
    except WordSmtUnsupported as exc:
        return _unknown(f"invalid postcondition: {exc}", out_words)

    # 2. Obligation 1 — Prove every shared cut equal between `baseline` and `candidate`
    shared_cuts = list(contract.get("shared_cuts") or [])
    cut_reports = []
    base_ctx: list[tuple[str, list[Any], int, bool]] = []
    cand_ctx: list[tuple[str, list[Any], int, bool]] = []
    ctx_widths: dict[str, int] = {}

    if shared_cuts:
        for sc in shared_cuts:
            rem = deadline - time.monotonic()
            if rem <= 0.5:
                return _unknown("deadline before shared_cut check", out_words, shared_cuts=cut_reports)
            nm = sc.get("name") or sc["candidate_signal"]
            try:
                cr = _prove_shared_cut(
                    baseline_rtl, cand_rtl, base_mod, cand_mod, sc, in_words,
                    min(rem * 0.4, 30.0), legal=legal,
                )
            except WordSmtUnsupported as exc:
                cr = {"status": "unknown", "reason": str(exc)}
            cut_reports.append({"name": nm, **cr})
            if cr.get("status") != "proved":
                return _unknown(
                    f"shared cut {nm!r} not proved: {cr.get('reason', cr.get('status'))}",
                    out_words,
                    shared_cuts=cut_reports,
                )
            b_bits = resolve_rtlil_signal_bits(base_mod, sc["baseline_signal"])
            c_bits = resolve_rtlil_signal_bits(cand_mod, sc["candidate_signal"])
            base_ctx.append((nm, b_bits, len(b_bits), nm in signed_set))
            cand_ctx.append((nm, c_bits, len(c_bits), nm in signed_set))
            ctx_widths[nm] = len(b_bits)
        # Also expose any primary input explicitly referenced in `postcondition` or proofs
        referenced_pis = _expr_vars(post_ast) - set(ctx_widths) - {w.name for w in out_words}
        for w in in_words:
            if w.name in referenced_pis:
                base_ctx.append((w.name, resolve_rtlil_signal_bits(base_mod, w.name), w.width, w.name in signed_set))
                cand_ctx.append((w.name, resolve_rtlil_signal_bits(cand_mod, w.name), w.width, w.name in signed_set))
                ctx_widths[w.name] = w.width
    else:
        for w in in_words:
            base_ctx.append((w.name, resolve_rtlil_signal_bits(base_mod, w.name), w.width, w.name in signed_set))
            cand_ctx.append((w.name, resolve_rtlil_signal_bits(cand_mod, w.name), w.width, w.name in signed_set))
            ctx_widths[w.name] = w.width

    # 3. Obligation 2 — Mathematical uniqueness of `postcondition` over exact integers Z (via Z3 QF_NRA)
    rv1: dict[str, Any] = {}
    rv2: dict[str, Any] = {}
    u_assumes: list[Any] = []
    for nm, _, w, sg in base_ctx:
        v = z3.Real(nm)
        rv1[nm] = v
        rv2[nm] = v
        lo, hi = (-(1 << (w - 1)), (1 << (w - 1)) - 1) if sg else (0, (1 << w) - 1)
        u_assumes.append(v >= z3.RealVal(lo))
        u_assumes.append(v <= z3.RealVal(hi))
    eq_goals = []
    for w in out_words:
        v1 = z3.Real(f"{w.name}__u1")
        v2 = z3.Real(f"{w.name}__u2")
        rv1[w.name] = v1
        rv2[w.name] = v2
        lo, hi = (-(1 << (w.width - 1)), (1 << (w.width - 1)) - 1) if (w.name in signed_set) else (0, (1 << w.width) - 1)
        u_assumes.extend([v1 >= z3.RealVal(lo), v1 <= z3.RealVal(hi), v2 >= z3.RealVal(lo), v2 <= z3.RealVal(hi)])
        eq_goals.append(v1 == v2)
    try:
        p1 = _to_z3_real(post_ast, rv1, u_assumes, allow_bool=True)
        p2 = _to_z3_real(post_ast, rv2, u_assumes, allow_bool=True)
    except WordSmtUnsupported as exc:
        return _unknown(f"postcondition unsupported in uniqueness check: {exc}", out_words, shared_cuts=cut_reports)
    u_assumes.extend([p1, p2])
    uniq_goal = eq_goals[0] if len(eq_goals) == 1 else z3.And(*eq_goals)
    if not _z3_nra_unsat(u_assumes, uniq_goal, int(max(500.0, min(10.0, deadline - time.monotonic()) * 1000))):
        return _unknown("postcondition is not proved mathematically unique over integers", out_words, shared_cuts=cut_reports)

    # 4. Obligation 3a — Certify `baseline` satisfies `postcondition`!
    try:
        base_res = _prove_side_against_contract(
            base_mod, "baseline", contract.get("baseline_proof"), base_ctx, out_words,
            post_ast, signed_set, deadline, ghost_post_vars=None,
        )
    except WordSmtUnsupported as exc:
        base_res = {"status": "unknown", "reason": str(exc)}
    if base_res.get("status") != "proved":
        return _unknown(
            f"baseline contract proof failed: {base_res.get('reason', base_res.get('status'))}",
            out_words,
            shared_cuts=cut_reports,
            uniqueness="proved",
            baseline_proof=base_res,
        )

    # 5. Obligation 3b — Certify `candidate` satisfies `postcondition`!
    # Because `baseline` is now proved to satisfy `postcondition` on ALL inputs,
    # `target_<po> = baseline(ctx)` constructively exists and satisfies `postcondition`!
    ghost_map = {w.name: w.width for w in out_words}
    try:
        cand_res = _prove_side_against_contract(
            cand_mod, "candidate", contract.get("candidate_proof"), cand_ctx, out_words,
            post_ast, signed_set, deadline, ghost_post_vars=ghost_map,
        )
    except WordSmtUnsupported as exc:
        cand_res = {"status": "unknown", "reason": str(exc)}
    if cand_res.get("status") != "proved":
        if cand_res.get("status") == "refuted":
            return {
                "status": "refuted",
                "method": "word-level-functional-contract",
                "artifact_sha256": cand_sha,
                "reason": cand_res.get("reason", "candidate refuted postcondition"),
                "counterexample": cand_res.get("counterexample"),
                "outputs": [{"po": w.name, "width": w.width, "status": "refuted"} for w in out_words],
                "shared_cuts": cut_reports,
                "uniqueness": "proved",
                "baseline_proof": base_res,
                "candidate_proof": cand_res,
                "seconds": round(time.monotonic() - started, 4),
            }
        return _unknown(
            f"candidate contract proof failed: {cand_res.get('reason', cand_res.get('status'))}",
            out_words,
            shared_cuts=cut_reports,
            uniqueness="proved",
            baseline_proof=base_res,
            candidate_proof=cand_res,
        )

    if time.monotonic() >= deadline:
        return _unknown("contract proof exceeded deadline", out_words, shared_cuts=cut_reports)

    return {
        "status": "proved",
        "method": "word-level-functional-contract",
        "artifact_sha256": cand_sha,
        "shared_cuts": cut_reports,
        "uniqueness": "proved",
        "baseline_proof": base_res,
        "candidate_proof": cand_res,
        "outputs": [
            {"po": w.name, "width": w.width, "status": "proved", "method": "word-level-functional-contract"}
            for w in out_words
        ],
        "seconds": round(time.monotonic() - started, 4),
    }
