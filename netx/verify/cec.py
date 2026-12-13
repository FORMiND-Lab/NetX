"""Combinational equivalence checking of a candidate word expression against
one PO word of a gate-level netlist.

Pipeline, each step a complete decision when it applies:
  1. word-level random + corner simulation  -> fast counterexamples
  2. enumeration of every legal input when there are at most 2^24 -> proof / cex
  3. SCA (Arisca, AMulet2) for polynomial expressions -> proof
  4. exhaustive small-control partitions, with every arithmetic/constant leaf proved
  5. bounded finite-control CEC partitions, with complete exact coverage
  6. yosys+abc `cec` on two AIGs            -> proof / cex (bounded by timeout)
If abc times out without a counterexample, the result is reported as
`presumed` equivalent (the contest/WolFEx policy); it is not a proof.
"""

from __future__ import annotations

import os
import random
import re
import subprocess
import tempfile
import time
from pathlib import Path
from dataclasses import dataclass, field

import numpy as np

from ..circuit.netlist import Netlist, Word
from ..circuit.sim import sim_words, simulate
from ..expr import ast
from ..expr.ast import Expr, evaluate, expr_to_verilog, variables, verilog_name
from . import sca
from .diagnostics import stage, traced

YOSYS = os.environ.get("NETX_YOSYS", "yosys")
ABC = os.environ.get("NETX_ABC", "yosys-abc")


@dataclass
class CecResult:
    status: str                      # 'equiv' | 'cex' | 'presumed' | 'error'
    cex: dict[str, int] | None = None
    detail: str = ""
    proof_diagnostics: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "equiv"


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
    corner_pool = {nm: _corner_values(widths[nm]) for nm in names}
    # full cartesian product of corner values for small input counts:
    # catches truncation/sign boundary bugs that random sampling misses
    n_cart = 1
    for nm in names:
        n_cart *= len(corner_pool[nm])
        if n_cart > 8192:
            break
    in_vals: dict[str, list[int]] = {nm: [p[nm] for p in (extra or ())] for nm in names}
    if n_cart <= 8192:
        import itertools
        for combo in itertools.product(*(corner_pool[nm] for nm in names)):
            for nm, val in zip(names, combo):
                in_vals[nm].append(val)
    else:
        n_corner = 512
        for nm in names:
            pool = corner_pool[nm]
            if len(pool) == 2 and pool[0] == 0 and pool[1] == 1:
                bits = rng.getrandbits(n_corner)
                in_vals[nm].extend((bits >> k) & 1 for k in range(n_corner))
            else:
                in_vals[nm].extend(rng.choices(pool, k=n_corner))
    # random + small-magnitude random
    n_small = n_random // 4
    for nm in names:
        w = widths[nm]
        col = in_vals[nm]
        if nm in legal:
            col.extend(rng.choices(legal[nm], k=n_random))
        elif w == 1:
            bits = rng.getrandbits(n_random)
            col.extend((bits >> k) & 1 for k in range(n_random))
        else:
            col.extend(rng.getrandbits(w) for _ in range(n_random))
        sw = min(6, w)
        if sw == 1:
            bits = rng.getrandbits(n_small)
            col.extend((bits >> k) & 1 for k in range(n_small))
        else:
            col.extend(rng.getrandbits(sw) for _ in range(n_small))
    n_pats = len(in_vals[names[0]]) if names else 0
    out = sim_words(nl, in_vals, out_names=(po.name,))[po.name] if n_pats else []
    mask = (1 << po.width) - 1
    from ..expr.ast import variables as _expr_vars
    eval_names = sorted((_expr_vars(expr) & set(widths)) | set(legal))
    legal_sets = {nm: set(values) for nm, values in legal.items() if nm in widths}
    signed_eval = signed_inputs & set(eval_names)
    for i in range(n_pats):
        if legal_sets and any(in_vals[nm][i] not in vals for nm, vals in legal_sets.items()):
            continue
        want = out[i]
        env = {nm: in_vals[nm][i] for nm in eval_names}
        if signed_eval:
            env = signed_env(env, widths, signed_eval)
        got = evaluate(expr, env) & mask
        if got != want:
            return {nm: in_vals[nm][i] for nm in names}
    return None


def netlist_to_verilog(nl: Netlist, po_words: list[Word], module: str = "orig") -> str:
    """Emit the cone of `po_words` as structural Verilog."""
    # Exact whole-word aliases need no scalar unpack/repack logic. Keep
    # scalar nets only when another residual cone actually reads them.
    inputs_by_bits = {tuple(w.bits): verilog_name(w.name) for w in nl.in_words}
    aliases = {w.name: inputs_by_bits[tuple(w.bits)] for w in po_words
               if tuple(w.bits) in inputs_by_bits}
    roots = [b for w in po_words if w.name not in aliases for b in w.bits]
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
        if w.name in aliases:
            lines.append(f"  assign {verilog_name(w.name)} = {aliases[w.name]};")
            continue
        for i, b in enumerate(w.bits):
            sel = f"[{i}]" if w.width > 1 else ""
            src = ref(b) if (b in driven or b in nets) else "1'b0"
            lines.append(f"  assign {verilog_name(w.name)}{sel} = {src};")
    lines.append("endmodule")
    return "\n".join(lines)


def _to_aig(vpath: str, apath: str, module: str, timeout: float, *, source_format: str = "verilog") -> None:
    if source_format not in {"verilog", "json"}:
        raise ValueError("unsupported Yosys input format")
    from .power import CONSTANT_POWER_MAP
    from .rtl_text import CONSTANT_SHR_BMUX_MAP
    with tempfile.TemporaryDirectory(prefix="netx-power-map-") as directory:
        mapping = Path(directory) / "constant_power.v"
        mapping.write_text(CONSTANT_POWER_MAP)
        shr_map = Path(directory) / "shr_bmux.v"
        shr_map.write_text(CONSTANT_SHR_BMUX_MAP)
        vsize = Path(vpath).stat().st_size if Path(vpath).is_file() else 0
        opt_step = "opt_expr; opt_clean" if vsize > 150_000 else "opt"
        cmd = [YOSYS, "-q", "-p",
               f"read_{source_format} {vpath}; hierarchy -top {module}; proc; flatten; "
               f"wreduce; peepopt; opt_expr; opt_clean; techmap -autoproc -map {mapping}; "
               f"techmap -map {shr_map}; opt_expr; opt_clean; "
               f"techmap; {opt_step}; aigmap; write_aiger -symbols {apath}"]
        subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)


def _abc_cec(a1: str, a2: str, timeout: float, *, cancel_event=None) -> tuple[str, str]:
    """Returns (status in equiv|cex|presumed|error, abc stdout)."""
    from .elaborate import run_cancellable_cmd

    cmd = [ABC, "-c", f"cec {a1} {a2}"]
    try:
        outcome, rc, stdout, stderr = run_cancellable_cmd(cmd, timeout=timeout, cancel_event=cancel_event)
    except OSError as exc:
        return "error", f"ABC launch failed: {exc}"
    if outcome == "cancelled":
        return "presumed", "cancelled"
    if outcome == "timeout":
        return "presumed", "abc timeout"
    out = stdout + stderr
    if rc != 0:
        return "error", f"ABC exit {rc}: {out}"
    if "Networks are equivalent" in out:
        return "equiv", out
    if "Networks are NOT EQUIVALENT" in out:
        return "cex", out
    return "error", out


def _abc_dcec(a1: str, a2: str, timeout: float, *, cancel_event=None) -> tuple[str, str]:
    """Run ABC `dcec` (deep SAT-sweeping combinational equivalence) on two AIGs."""
    from .elaborate import run_cancellable_cmd

    cmd = [ABC, "-c", f"dcec {a1} {a2}"]
    try:
        outcome, rc, stdout, stderr = run_cancellable_cmd(cmd, timeout=timeout, cancel_event=cancel_event)
    except OSError as exc:
        return "error", f"ABC dcec launch failed: {exc}"
    if outcome == "cancelled":
        return "presumed", "cancelled"
    if outcome == "timeout":
        return "presumed", "abc dcec timeout"
    out = stdout + stderr
    if rc != 0:
        return "error", f"ABC dcec exit {rc}: {out}"
    if "Networks are equivalent" in out:
        return "equiv", out
    if "Networks are NOT EQUIVALENT" in out:
        return "cex", out
    return "error", out


_CEX_BIT = re.compile(r"([A-Za-z_$][\w$.]*(?:\[\d+\])?)\s*=\s*([01])")
_CEX_RADIX = re.compile(r"([A-Za-z_$][\w$.]*)\s*=\s*(\d+)'([hb])([0-9A-Fa-f]+)")


def _parse_cex(text: str, in_words: list[Word]) -> dict[str, int] | None:
    original = {verilog_name(w.name): w.name for w in in_words}
    # Prefer ABC's untruncated word-level `INPUT: w = N'hHEX, ...` line first:
    # on wide (>100 PI) miters, `Input pattern:` is truncated by ABC at ~1024 chars!
    m_in = re.search(r"INPUT:(.*?)(?:OUTPUT:|\n|$)", text, re.S)
    if m_in:
        parsed_hex = {w.name: 0 for w in in_words}
        found_hex = False
        for name, _width, base, digits in _CEX_RADIX.findall(m_in.group(1)):
            wn = original.get(name)
            if wn is not None:
                parsed_hex[wn] = int(digits, 16 if base == "h" else 2)
                found_hex = True
        if found_hex:
            return parsed_hex
    m = re.search(r"Input pattern:([^\n]*)", text)
    if not m:
        return None
    vals: dict[str, dict[int, int]] = {w.name: {} for w in in_words}
    for name, bit in _CEX_BIT.findall(m.group(1)):
        mb = re.match(r"^(.*)\[(\d+)\]$", name)
        base, idx = (mb.group(1), int(mb.group(2))) if mb else (name, 0)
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


EXHAUSTIVE_CASES = 1 << 24
_CHUNK = 1 << 16


def _lane_bits(e: Expr, widths: dict[str, int]) -> int | None:
    """b with |value| < 2^b at every node of `e`, or None when a node may
    leave int64 and lanes could not evaluate `e` exactly."""
    vals: list[int | None] = []
    stack: list[tuple[Expr, bool]] = [(e, False)]
    while stack:
        cur, done = stack.pop()
        if not done:
            kids = ast.children(cur)
            if not kids:
                if isinstance(cur, ast.Var):
                    b = widths[cur.name]
                elif isinstance(cur, ast.Const):
                    b = abs(cur.val).bit_length()
                else:
                    return None
                if b > 62:
                    return None
                vals.append(b)
            else:
                stack.append((cur, True))
                for k in reversed(kids):
                    stack.append((k, False))
        else:
            kids_list = ast.children(cur)
            n = len(kids_list)
            kids = vals[-n:] if n else []
            if n:
                del vals[-n:]
            if None in kids:
                return None
            if isinstance(cur, (ast.Add, ast.Sub, ast.BitAnd, ast.BitOr, ast.BitXor)):
                b = max(kids) + 1
            elif isinstance(cur, (ast.Neg, ast.Shr)):
                b = kids[0]
            elif isinstance(cur, ast.BitNot):
                b = kids[0] + 1
            elif isinstance(cur, ast.Mul):
                b = sum(kids)
            elif isinstance(cur, ast.Pow):
                b = kids[0] * cur.k if cur.k else 1
            elif isinstance(cur, ast.Shl):
                b = kids[0] + (cur.b.val if isinstance(cur.b, ast.Const) else (1 << kids[1]) - 1)
            elif isinstance(cur, (ast.Cmp, ast.Eq, ast.Ne)):
                b = 1
            elif isinstance(cur, ast.Ite):
                b = max(kids[1:])
            elif isinstance(cur, ast.Mod2k):
                b = cur.k
            elif isinstance(cur, ast.Slice):
                b = cur.hi - cur.lo + 1
            elif isinstance(cur, ast.Concat):
                b = sum(w for _, w in cur.parts)
            else:
                return None
            if b > 62:
                return None
            vals.append(b)
    return vals[0]


def _lanes(e: Expr, env: dict[str, np.ndarray]):
    """`evaluate` on int64 arrays; exact when `_lane_bits` bounds `e`."""
    vals = []
    stack: list[tuple[Expr, bool]] = [(e, False)]
    while stack:
        cur, done = stack.pop()
        if not done:
            if isinstance(cur, ast.Var):
                vals.append(env[cur.name])
            elif isinstance(cur, ast.Const):
                vals.append(np.int64(cur.val))
            else:
                stack.append((cur, True))
                kids = [p for p, _w in cur.parts] if isinstance(cur, ast.Concat) else ast.children(cur)
                for k in reversed(kids):
                    stack.append((k, False))
        else:
            if isinstance(cur, ast.Add):
                b, a = vals.pop(), vals.pop(); vals.append(a + b)
            elif isinstance(cur, ast.Sub):
                b, a = vals.pop(), vals.pop(); vals.append(a - b)
            elif isinstance(cur, ast.Neg):
                vals.append(-vals.pop())
            elif isinstance(cur, ast.Mul):
                b, a = vals.pop(), vals.pop(); vals.append(a * b)
            elif isinstance(cur, ast.Pow):
                vals.append(vals.pop() ** cur.k)
            elif isinstance(cur, ast.Shl):
                b, a = vals.pop(), vals.pop(); vals.append(np.left_shift(a, b))
            elif isinstance(cur, ast.Shr):
                vals.append(vals.pop() >> cur.k)
            elif isinstance(cur, ast.Cmp):
                b, a = vals.pop(), vals.pop()
                compare = {"<": np.less, "<=": np.less_equal, ">": np.greater, ">=": np.greater_equal}[cur.op]
                vals.append(compare(a, b).astype(np.int64))
            elif isinstance(cur, ast.Eq):
                b, a = vals.pop(), vals.pop(); vals.append((a == b).astype(np.int64))
            elif isinstance(cur, ast.Ne):
                b, a = vals.pop(), vals.pop(); vals.append((a != b).astype(np.int64))
            elif isinstance(cur, ast.Ite):
                f_v, t_v, c_v = vals.pop(), vals.pop(), vals.pop()
                vals.append(np.where(c_v != 0, t_v, f_v))
            elif isinstance(cur, ast.Mod2k):
                v = vals.pop() & np.int64((1 << cur.k) - 1)
                vals.append(v - (((v >> (cur.k - 1)) & 1) << cur.k) if cur.signed and cur.k > 0 else v)
            elif isinstance(cur, ast.BitAnd):
                b, a = vals.pop(), vals.pop(); vals.append(a & b)
            elif isinstance(cur, ast.BitOr):
                b, a = vals.pop(), vals.pop(); vals.append(a | b)
            elif isinstance(cur, ast.BitXor):
                b, a = vals.pop(), vals.pop(); vals.append(a ^ b)
            elif isinstance(cur, ast.BitNot):
                vals.append(~vals.pop())
            elif isinstance(cur, ast.Slice):
                vals.append((vals.pop() >> cur.lo) & np.int64((1 << (cur.hi - cur.lo + 1)) - 1))
            elif isinstance(cur, ast.Concat):
                n = len(cur.parts)
                pvals = vals[-n:] if n else []
                if n:
                    del vals[-n:]
                v = np.int64(0)
                for pv, (_p, w) in zip(pvals, cur.parts):
                    v = (v << w) | (pv & np.int64((1 << w) - 1))
                vals.append(v)
            else:
                raise TypeError(cur)
    return vals[0]


def _pack(bits: np.ndarray, lanes: int) -> np.ndarray:
    """0/1 per pattern -> `simulate` lanes (pattern p is lane p//64, bit p%64
    on this little-endian host)."""
    packed = np.zeros(lanes * 8, dtype=np.uint8)
    p = np.packbits(bits.astype(np.uint8), bitorder="little")
    packed[:len(p)] = p
    return packed.view(np.uint64)


def _cases(in_words: list[Word], legal: dict[str, list[int]]) -> int:
    count = 1
    for w in in_words:
        count *= len(legal[w.name]) if w.name in legal else 1 << w.width
        if count > EXHAUSTIVE_CASES:
            break
    return count


def _exhaustive(nl: Netlist, po: Word, expr: Expr, signed_inputs: set[str],
                legal: dict[str, list[int]], *, deadline: float | None = None) -> CecResult | None:
    """Simulate every legal input once, 2^16 patterns at a time; None when
    `expr` may leave int64."""
    widths = {w.name: w.width for w in nl.in_words}
    if _lane_bits(expr, widths) is None:
        return None
    radices = [len(legal[w.name]) if w.name in legal else 1 << w.width for w in nl.in_words]
    total = _cases(nl.in_words, legal)
    tables = {nm: np.array(values, dtype=np.int64) for nm, values in legal.items()}
    for start in range(0, total, _CHUNK):
        if deadline is not None and time.monotonic() >= deadline:
            return None
        count = min(_CHUNK, total - start)
        lanes = (count + 63) // 64
        index, raw, pis = np.arange(start, start + count, dtype=np.int64), {}, {}
        for w, radix in zip(nl.in_words, radices):
            digit, index = index % radix, index // radix
            raw[w.name] = tables[w.name][digit] if w.name in tables else digit
            pis.update({b: _pack((raw[w.name] >> i) & 1, lanes) for i, b in enumerate(w.bits)})
        values = simulate(nl, pis, lanes)
        env = {nm: v - (((v >> (widths[nm] - 1)) & 1) << widths[nm]) if nm in signed_inputs and widths[nm] > 1 else v
               for nm, v in raw.items()}
        got = np.broadcast_to(_lanes(expr, env), (count,))
        wrong = np.zeros(count, dtype=bool)
        for i, b in enumerate(po.bits):
            want = np.unpackbits(values[b].view(np.uint8), bitorder="little")[:count]
            wrong |= ((got >> min(i, 63)) & 1).astype(np.uint8) != want
        if wrong.any():
            k = int(np.argmax(wrong))
            return CecResult("cex", {nm: int(v[k]) for nm, v in raw.items()}, "exhaustive")
    if deadline is not None and time.monotonic() >= deadline:
        return None
    return CecResult("equiv", None, "exhaustive")


@traced
def check_expr(nl: Netlist, po: Word, expr: Expr, signed_out: bool = False,
               signed_inputs: set[str] | None = None,
               rng: random.Random | None = None,
               sim_patterns: int = 1 << 14,
               abc_timeout: float = 60.0,
               workdir: str | None = None,
               legal: dict[str, list[int]] | None = None) -> CecResult:
    """Equivalence of one output word with `expr` for every legal input.
    `detail` names the deciding method: simulation, exhaustive, arisca,
    amulet or abc."""
    rng = rng or random.Random(12345)
    legal = {nm: v for nm, v in (legal or {}).items() if nm in {w.name for w in nl.in_words}}
    eff_sim = min(sim_patterns, 512) if ast.cost(expr) > 200 else sim_patterns
    with stage('simulation') as observation:
        cex = sim_refute(nl, po, expr, signed_out, rng, n_random=eff_sim,
                         signed_inputs=signed_inputs, legal=legal)
        observation['status'] = 'counterexample' if cex is not None else 'no-counterexample-in-samples'
    if cex is not None:
        return CecResult("cex", cex, "simulation")
    if _cases(nl.in_words, legal) <= EXHAUSTIVE_CASES:
        with stage('exhaustive') as observation:
            decided = _exhaustive(nl, po, expr, signed_inputs or set(), legal)
            observation['status'] = decided.status if decided is not None else 'unknown'
        if decided is not None:
            return decided
    # A proof for every input also covers the legal ones.
    with stage('arithmetic', abc_timeout) as observation:
        proof = sca.prove(nl, po, expr, signed_inputs or set(), abc_timeout, workdir)
        observation.update(status='equiv' if proof else 'unknown', method=proof)
    if not proof:
        from .cofactor import prove as prove_cofactors
        with stage('control-cofactors', abc_timeout) as observation:
            proof = prove_cofactors(nl, po, expr, signed_inputs or set(), abc_timeout, workdir)
            observation.update(status='equiv' if proof else 'unknown', method=proof)
    if not proof:
        from .finite_controls import prove as prove_finite_controls
        with stage('finite-control-partitions', abc_timeout) as observation:
            proof = prove_finite_controls(nl, po, expr, signed_inputs or set(), abc_timeout, workdir)
            observation.update(status='equiv' if proof else 'unknown', method=proof)
    if proof:
        return CecResult("equiv", None, proof)
    candidate = expr_to_verilog("top", nl.in_words, {po.name: (expr, po.width, signed_out)}, signed_inputs)
    with stage('abc-miter-including-preprocessing', abc_timeout) as observation:
        status, out = _miter(nl, po, candidate, legal, abc_timeout, workdir)
        observation.update(status=status, reason=out[-500:] if status in ('presumed', 'error') else '')
    if status == "cex":
        cex = _parse_cex(out, nl.in_words)
        if cex is None:
            # cex parse failed; hunt harder in simulation space
            cex = sim_refute(nl, po, expr, signed_out, rng, n_random=1 << 15,
                             signed_inputs=signed_inputs, legal=legal)
        return CecResult("cex", cex, "abc")
    return CecResult(status, None, out[-200:] if status == "error" else "abc")


def _miter(nl: Netlist, po: Word, candidate: str, legal: dict, abc_timeout: float,
           workdir: str | None) -> tuple[str, str]:
    """ABC cec of the PO cone against a candidate Verilog text whose `top`
    has the same ports; both read 0 outside the legal inputs."""
    return miter_texts(netlist_to_verilog(nl, [po], "top"), candidate, nl.in_words, po, legal, abc_timeout, workdir)


def miter_texts(original: str, candidate: str, in_words: list[Word], po: Word, legal: dict,
                abc_timeout: float, workdir: str | None) -> tuple[str, str]:
    """ABC cec of two Verilog texts whose `top` has the ports `in_words` and
    `po`; both read 0 outside the legal inputs."""
    tmp = workdir or tempfile.mkdtemp(prefix="netxcec_")
    v1 = os.path.join(tmp, "orig.v")
    v2 = os.path.join(tmp, "cand.v")
    a1 = os.path.join(tmp, "orig.aig")
    a2 = os.path.join(tmp, "cand.aig")
    with open(v1, "w") as f:
        f.write(_gated(original, in_words, po, legal))
    with open(v2, "w") as f:
        f.write(_gated(candidate, in_words, po, legal))
    yosys_timeout = max(5.0, abc_timeout)
    try:
        _to_aig(v1, a1, "top", yosys_timeout)
        _to_aig(v2, a2, "top", yosys_timeout)
    except subprocess.SubprocessError as e:
        return "error", f"yosys: {e}"
    return _abc_cec(a1, a2, abc_timeout)


@traced
def check_expr_bound(nl: Netlist, po: Word, expr: Expr, bound: list[Word],
                     signed_out: bool = False, signed_inputs: set[str] | None = None,
                     rng: random.Random | None = None, sim_patterns: int = 1 << 12,
                     abc_timeout: float = 60.0, workdir: str | None = None,
                     legal: dict[str, list[int]] | None = None) -> CecResult:
    """Equivalence of one output word with `expr`, whose variables may include
    `bound` words: internal nets of `nl` (groups and replacements). Both
    simulation and the miter take their values from `nl` itself, so the
    verdict holds for every input exactly as on the netlist alone; a bound
    word never makes a check an over-approximation the way a free cut does."""
    rng = rng or random.Random(12345)
    signed_inputs = signed_inputs or set()
    widths = {w.name: w.width for w in nl.in_words}
    legal = {nm: v for nm, v in (legal or {}).items() if nm in widths}
    observed = [po] + [Word(w.name, w.bits, False) for w in bound]
    probe = Netlist(nl.name, nl.n_nets, nl.net_names, nl.gates, nl.pis,
                    [b for w in observed for b in w.bits], nl.in_words, observed, nl.const0, nl.const1)
    patterns = [{nm: rng.choice(legal[nm]) if nm in legal else rng.getrandbits(wd) for nm, wd in widths.items()}
                for _ in range(sim_patterns)]
    values = sim_words(probe, {nm: [p[nm] for p in patterns] for nm in widths})
    mask = (1 << po.width) - 1
    for i, p in enumerate(patterns):
        env = signed_env(p | {w.name: values[w.name][i] for w in bound},
                         widths | {w.name:w.width for w in bound}, signed_inputs)
        if evaluate(expr, env) & mask != values[po.name][i]:
            return CecResult("cex", p, "simulation")
    from .bound_aliases import prove as prove_aliases
    with stage('bound-aliases', abc_timeout) as observation:
        proof = prove_aliases(nl,po,expr,bound,signed_inputs,abc_timeout,workdir)
        observation.update(status='equiv' if proof else 'unknown',method=proof)
    if proof:
        return CecResult('equiv',None,proof)
    candidate = _bound_candidate(nl,po,expr,bound,signed_out,signed_inputs)
    with stage('abc-bound-miter-including-preprocessing', abc_timeout) as observation:
        status, text = _miter(nl, po, candidate, legal, abc_timeout, workdir)
        observation.update(status=status, reason=text[-500:] if status in ('presumed', 'error') else '')
    if status == "cex":
        return CecResult("cex", _parse_cex(text, nl.in_words), "abc")
    return CecResult(status, None, text[-200:] if status == "error" else "abc")


def _bound_candidate(nl, po, expr, bound, signed_out=False, signed_inputs=None):
    """Emit a candidate whose internal words use their actual original nets."""
    names = [verilog_name(w.name) for w in nl.in_words]
    out = verilog_name(po.name)
    span = lambda w: f"[{w.width - 1}:0] " if w.width > 1 else ""
    links = [f".{n}({n})" for n in names] + [f".{verilog_name(w.name)}({verilog_name(w.name)})" for w in bound]
    return "\n".join([
        netlist_to_verilog(nl, [Word(w.name, w.bits, False) for w in bound], "netx_bound"),
        expr_to_verilog("netx_expr", nl.in_words + [Word(w.name, w.bits, True) for w in bound],
                        {po.name: (expr, po.width, signed_out)}, signed_inputs),
        f"module top({', '.join(names + [out])});",
        *[f"  input {span(w)}{verilog_name(w.name)};" for w in nl.in_words],
        f"  output {span(po)}{out};",
        *[f"  wire {span(w)}{verilog_name(w.name)};" for w in bound],
        f"  netx_bound bound({', '.join(links)});",
        f"  netx_expr candidate({', '.join(links + [f'.{out}({out})'])});",
        "endmodule"])

