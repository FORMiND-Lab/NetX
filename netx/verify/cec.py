"""Combinational equivalence checking of a candidate word expression against
one PO word of a gate-level netlist.

Pipeline (WolFEx-style bounded CEC):
  1. word-level random + corner simulation  -> fast counterexamples
  2. yosys+abc `cec` on two AIGs            -> proof / cex (bounded by timeout)
If abc times out without a counterexample, the result is reported as
`presumed` equivalent (the contest/WolFEx policy).
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import tempfile
from dataclasses import dataclass, field

from ..circuit.netlist import Netlist, Word
from ..circuit.sim import sim_words
from ..expr.ast import Expr, evaluate, expr_to_verilog, variables, verilog_name

YOSYS = os.environ.get("NETX_YOSYS", "yosys")
ABC = os.environ.get("NETX_ABC", "yosys-abc")


@dataclass
class CecResult:
    status: str                      # 'equiv' | 'cex' | 'presumed' | 'error'
    cex: dict[str, int] | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("equiv", "presumed")


def _corner_values(width: int) -> list[int]:
    m = (1 << width) - 1
    vs = {0, 1, 2, m, m - 1, 1 << (width - 1), (1 << (width - 1)) - 1,
          (1 << (width - 1)) + 1 if width > 1 else 1}
    return [v & m for v in vs]


def signed_env(p: dict[str, int], widths: dict[str, int],
               signed_inputs: set[str]) -> dict[str, int]:
    """Reinterpret raw (unsigned) word values as signed where marked."""
    env = dict(p)
    for nm in signed_inputs:
        w = widths.get(nm, 1)
        if w > 1 and (env[nm] >> (w - 1)) & 1:
            env[nm] -= 1 << w
    return env


def sim_refute(nl: Netlist, po: Word, expr: Expr, signed_out: bool,
               rng: random.Random, n_random: int = 2048,
               signed_inputs: set[str] | None = None,
               extra: list[dict[str, int]] | None = None,
               legal: dict[str, list[int]] | None = None) -> dict[str, int] | None:
    """Random+corner word-level simulation; returns a cex input dict (raw
    unsigned values) or None. Patterns outside `legal` values are skipped."""
    signed_inputs = signed_inputs or set()
    legal = legal or {}
    names = [w.name for w in nl.in_words]
    widths = {w.name: w.width for w in nl.in_words}
    pats: list[dict[str, int]] = list(extra or [])
    corner_pool = {nm: _corner_values(widths[nm]) for nm in names}
    # full cartesian product of corner values for small input counts:
    # catches truncation/sign boundary bugs that random sampling misses
    n_cart = 1
    for nm in names:
        n_cart *= len(corner_pool[nm])
        if n_cart > 8192:
            break
    if n_cart <= 8192:
        import itertools
        for combo in itertools.product(*(corner_pool[nm] for nm in names)):
            pats.append(dict(zip(names, combo)))
    else:
        for _ in range(512):
            pats.append({nm: rng.choice(corner_pool[nm]) for nm in names})
    # random + small-magnitude random
    for _ in range(n_random):
        pats.append({nm: rng.choice(legal[nm]) if nm in legal else rng.getrandbits(widths[nm]) for nm in names})
    for _ in range(n_random // 4):
        pats.append({nm: rng.getrandbits(min(6, widths[nm])) for nm in names})
    in_vals = {nm: [p[nm] for p in pats] for nm in names}
    out = sim_words(nl, in_vals)[po.name]
    mask = (1 << po.width) - 1
    for i, p in enumerate(pats):
        if any(p[nm] not in values for nm, values in legal.items() if nm in p):
            continue
        want = out[i]
        got = evaluate(expr, signed_env(p, widths, signed_inputs)) & mask
        if got != want:
            return p
    return None


def netlist_to_verilog(nl: Netlist, po_words: list[Word], module: str = "orig") -> str:
    """Emit the cone of `po_words` as structural Verilog."""
    roots = [b for w in po_words for b in w.bits]
    nets, cone = nl.fanin_cone(roots)

    def ref(net: int) -> str:
        return f"netx_n{net}"

    lines = [f"module {module}("]
    ports = [verilog_name(w.name) for w in nl.in_words] + [verilog_name(w.name) for w in po_words]
    lines.append("  " + ", ".join(ports) + ");")
    for w in nl.in_words:
        rng_s = f"[{w.width - 1}:0] " if w.width > 1 else ""
        lines.append(f"  input {rng_s}{verilog_name(w.name)};")
    for w in po_words:
        rng_s = f"[{w.width - 1}:0] " if w.width > 1 else ""
        lines.append(f"  output {rng_s}{verilog_name(w.name)};")
    if nl.const0 in nets and nl.const0 is not None:
        lines.append(f"  wire {ref(nl.const0)} = 1'b0;")
    if nl.const1 in nets and nl.const1 is not None:
        lines.append(f"  wire {ref(nl.const1)} = 1'b1;")
    for w in nl.in_words:
        for i, b in enumerate(w.bits):
            if b in nets:
                sel = f"[{i}]" if w.width > 1 else ""
                lines.append(f"  wire {ref(b)} = {verilog_name(w.name)}{sel};")
    for g in cone:
        lines.append(f"  wire {ref(g.out)};")
    for g in cone:
        ins = ", ".join(ref(i) for i in g.ins)
        lines.append(f"  {g.kind} g{g.out}({ref(g.out)}, {ins});")
    driven = {g.out for g in cone}
    for w in po_words:
        for i, b in enumerate(w.bits):
            sel = f"[{i}]" if w.width > 1 else ""
            src = ref(b) if (b in driven or b in nets) else "1'b0"
            lines.append(f"  assign {verilog_name(w.name)}{sel} = {src};")
    lines.append("endmodule")
    return "\n".join(lines)


def _to_aig(vpath: str, apath: str, module: str, timeout: float) -> None:
    cmd = [YOSYS, "-q", "-p",
           f"read_verilog {vpath}; hierarchy -top {module}; proc; flatten; "
           f"opt_expr; opt_clean; techmap; opt; aigmap; "
           f"write_aiger -symbols {apath}"]
    subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)


def _abc_cec(a1: str, a2: str, timeout: float) -> tuple[str, str]:
    """Returns (status in equiv|cex|presumed|error, abc stdout)."""
    cmd = [ABC, "-c", f"cec {a1} {a2}"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "presumed", "abc timeout"
    out = r.stdout + r.stderr
    if "Networks are equivalent" in out:
        return "equiv", out
    if "Networks are NOT EQUIVALENT" in out:
        return "cex", out
    return "error", out


_CEX_BIT = re.compile(r"([A-Za-z_$][\w$.]*(?:\[\d+\])?)\s*=\s*([01])")


def _parse_cex(text: str, in_words: list[Word]) -> dict[str, int] | None:
    m = re.search(r"Input pattern:([^\n]*)", text)
    if not m:
        return None
    vals: dict[str, dict[int, int]] = {w.name: {} for w in in_words}
    original = {verilog_name(w.name): w.name for w in in_words}
    for name, bit in _CEX_BIT.findall(m.group(1)):
        m = re.match(r"^(.*)\[(\d+)\]$", name)
        base, idx = (m.group(1), int(m.group(2))) if m else (name, 0)
        if original.get(base) in vals:
            vals[original[base]][idx] = int(bit)
    if not any(vals.values()):
        return None
    return {w.name: sum(b << i for i, b in vals[w.name].items())
            for w in in_words}


def _gated(text: str, in_words: list[Word], po: Word, legal: dict[str, list[int]]) -> str:
    """Wrap a generated `top` so its output reads 0 outside the legal inputs.

    Both sides get the same wrapper, so the miter only compares legal inputs.
    """
    if not legal:
        return text
    rng = lambda w: f"[{w.width - 1}:0] " if w.width > 1 else ""
    names = [verilog_name(w.name) for w in in_words]
    out = verilog_name(po.name)
    lines = [text.replace("module top(", "module netx_inner(", 1), f"module top({', '.join(names + [out])});"]
    lines += [f"  input {rng(w)}{n};" for w, n in zip(in_words, names)]
    lines += [f"  output {rng(po)}{out};", f"  wire {rng(po)}netx_raw;",
              "  netx_inner inner(" + ", ".join(f".{n}({n})" for n in names) + f", .{out}(netx_raw));"]
    widths = {w.name: w.width for w in in_words}
    cond = " && ".join("(" + " || ".join(f"{verilog_name(nm)} == {widths[nm]}'d{v}" for v in values) + ")"
                       for nm, values in legal.items())
    lines += [f"  assign {out} = ({cond}) ? netx_raw : {po.width}'d0;", "endmodule"]
    return "\n".join(lines)


def check_expr(nl: Netlist, po: Word, expr: Expr, signed_out: bool = False,
               signed_inputs: set[str] | None = None,
               rng: random.Random | None = None,
               sim_patterns: int = 1 << 14,
               abc_timeout: float = 60.0,
               workdir: str | None = None,
               legal: dict[str, list[int]] | None = None) -> CecResult:
    """Equivalence of one output word with `expr` for every legal input."""
    rng = rng or random.Random(12345)
    legal = {nm: v for nm, v in (legal or {}).items() if nm in {w.name for w in nl.in_words}}
    cex = sim_refute(nl, po, expr, signed_out, rng, n_random=sim_patterns,
                     signed_inputs=signed_inputs, legal=legal)
    if cex is not None:
        return CecResult("cex", cex, "simulation")
    tmp = workdir or tempfile.mkdtemp(prefix="netxcec_")
    v1 = os.path.join(tmp, "orig.v")
    v2 = os.path.join(tmp, "cand.v")
    a1 = os.path.join(tmp, "orig.aig")
    a2 = os.path.join(tmp, "cand.aig")
    with open(v1, "w") as f:
        f.write(_gated(netlist_to_verilog(nl, [po], "top"), nl.in_words, po, legal))
    with open(v2, "w") as f:
        f.write(_gated(expr_to_verilog("top", nl.in_words,
                                       {po.name: (expr, po.width, signed_out)},
                                       signed_inputs), nl.in_words, po, legal))
    yosys_timeout = max(180.0, abc_timeout)
    try:
        _to_aig(v1, a1, "top", yosys_timeout)
        _to_aig(v2, a2, "top", yosys_timeout)
    except subprocess.SubprocessError as e:
        return CecResult("error", None, f"yosys: {e}")
    status, out = _abc_cec(a1, a2, abc_timeout)
    if status == "cex":
        cex = _parse_cex(out, nl.in_words)
        if cex is None:
            # cex parse failed; hunt harder in simulation space
            cex = sim_refute(nl, po, expr, signed_out, rng, n_random=1 << 15,
                             signed_inputs=signed_inputs, legal=legal)
        return CecResult("cex", cex, "abc")
    return CecResult(status, None, out[-200:] if status == "error" else "abc")
