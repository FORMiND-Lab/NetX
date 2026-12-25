"""Formal subcircuit equivalence (`audit_equiv`), deep cone probing (`audit_cone`),
batch auditing (`audit_batch`), and exact original-gate provenance export (`audit_export_gates`).
"""

from __future__ import annotations

from collections import OrderedDict
import concurrent.futures
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any

import numpy as np

from netx.application.toolchain import ensure_tool_path, fingerprints
from netx.circuit.aiger import parse_aiger
from netx.expr import ast
from netx.verify.polynomial_rtl import actual_outputs, specification
from netx.verify.resource_guard import check_memory_guard, make_child_preexec
from netx.verify.sca import prove as sca_prove

from .analyzers import _bits_to_words, _probe_arithmetic_relations, _rand_source_vals, build_audit_dossier
from .graph import CONST_NETS, ConeProvenance, GateGraph, _split_base_index, parse_gate_netlist


def _run_guarded(
    cmd: list[str],
    *,
    timeout_s: float = 30.0,
    cwd: str | None = None,
) -> tuple[int, str, str, bool]:
    """Run a solver subprocess in its own process group with hard timeout and memory guard."""
    ensure_tool_path()
    guard_msg = check_memory_guard()
    if guard_msg:
        raise RuntimeError(f"Memory guard blocked solver execution: {guard_msg}")
    preexec = make_child_preexec(oom_score_adj=500)
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=preexec,
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout_s)
        rc = int(proc.returncode)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            pass
        time.sleep(0.2)
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            out, err = proc.communicate(timeout=2.0)
        except Exception:
            out, err = "", ""
        rc = -9
    return rc, out, err, timed_out


def _sanitize_ident(net: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", net)


def _strip_target_prefix(raw: str) -> str:
    tok = raw.strip()
    for prefix in ("reg:", "wire:", "po:", "pi:", "net:"):
        if tok.startswith(prefix):
            return tok[len(prefix) :].strip()
    return tok


def _resolve_comb_targets(
    graph: GateGraph,
    targets: list[str],
    *,
    include_dffs: bool,
    eff_dff_qs: list[str],
) -> tuple[list[str], bool]:
    """Expand register-group or pure-DFF-Q targets to their next-state D pins when doing combinational inspection."""
    expanded_d_mode = False
    eff_targets: list[str] = []
    if include_dffs or eff_dff_qs:
        return list(targets), False
    for raw_t in targets:
        t = _strip_target_prefix(raw_t)
        if t in graph.reg_group_by_name:
            rg = graph.reg_group_by_name[t]
            eff_targets.extend(graph.gates[d].inputs[0] for d in rg.dffs)
            expanded_d_mode = True
            continue
        bits = graph.expand_targets([t])
        if bits and all(b in graph.dff_q_set for b in bits):
            for b in bits:
                drv = graph.driver.get(b)
                if drv is not None and graph.gates[drv].kind == "dff":
                    eff_targets.append(graph.gates[drv].inputs[0])
                else:
                    eff_targets.append(b)
            expanded_d_mode = True
        else:
            eff_targets.append(t)
    return eff_targets, expanded_d_mode


def _emit_subcircuit_verilog(
    graph: GateGraph,
    cone: ConeProvenance,
    *,
    module_name: str = "orig_sub",
    sequential: bool = False,
) -> tuple[str, list[str], list[str], list[str]]:
    """Emit a self-contained structural Verilog module for `cone`."""
    all_comb = sorted(set(cone.core_comb_gates) | set(cone.alias_buf_gates))
    in_nets = [n for n in cone.support_nets if n not in CONST_NETS]
    out_nets = list(cone.target_nets)
    dff_q_nets = [graph.gates[d].output for d in cone.core_dff_gates]

    if not sequential:
        ports = [_sanitize_ident(n) for n in in_nets] + [f"__out_{i}" for i in range(len(out_nets))]
        lines = [f"module {module_name} ({', '.join(ports)});"]
        for n in in_nets:
            lines.append(f"  input wire {_sanitize_ident(n)};")
        for i in range(len(out_nets)):
            lines.append(f"  output wire __out_{i};")
        declared = set(in_nets)
        internal_wires: set[str] = set()
        for gname in all_comb:
            g = graph.gates[gname]
            if g.output not in declared:
                internal_wires.add(g.output)
            for s in g.inputs:
                if s not in CONST_NETS and s not in declared:
                    internal_wires.add(s)
        for w in sorted(internal_wires):
            lines.append(f"  wire {_sanitize_ident(w)};")
        for gname in all_comb:
            g = graph.gates[gname]
            o_id = _sanitize_ident(g.output)
            in_ids = [s if s in CONST_NETS else _sanitize_ident(s) for s in g.inputs]
            lines.append(f"  {g.kind} {g.name} ({o_id}, {', '.join(in_ids)});")
        for i, n in enumerate(out_nets):
            src = n if n in CONST_NETS else _sanitize_ident(n)
            lines.append(f"  assign __out_{i} = {src};")
        lines.append("endmodule")
        return "\n".join(lines) + "\n", in_nets, out_nets, []

    ps_nets = sorted(set(in_nets) | set(dff_q_nets))
    ns_targets: list[tuple[str, str]] = []
    for i, n in enumerate(out_nets):
        ns_targets.append((f"__out_{i}", n))
    for i, dname in enumerate(cone.core_dff_gates):
        dg = graph.gates[dname]
        ns_targets.append((f"__ns_{i}", dg.inputs[0]))
    ports = [_sanitize_ident(n) for n in ps_nets] + [p for p, _ in ns_targets]
    lines = [f"module {module_name} ({', '.join(ports)});"]
    for n in ps_nets:
        lines.append(f"  input wire {_sanitize_ident(n)};")
    for p, _ in ns_targets:
        lines.append(f"  output wire {p};")
    declared = set(ps_nets)
    internal_wires = set()
    for gname in all_comb:
        g = graph.gates[gname]
        if g.output not in declared:
            internal_wires.add(g.output)
        for s in g.inputs:
            if s not in CONST_NETS and s not in declared:
                internal_wires.add(s)
    for w in sorted(internal_wires):
        lines.append(f"  wire {_sanitize_ident(w)};")
    for gname in all_comb:
        g = graph.gates[gname]
        o_id = _sanitize_ident(g.output)
        in_ids = [s if s in CONST_NETS else _sanitize_ident(s) for s in g.inputs]
        lines.append(f"  {g.kind} {g.name} ({o_id}, {', '.join(in_ids)});")
    for p, n in ns_targets:
        src = n if n in CONST_NETS else _sanitize_ident(n)
        lines.append(f"  assign {p} = {src};")
    lines.append("endmodule")
    return "\n".join(lines) + "\n", ps_nets, out_nets, dff_q_nets


def _build_binding_expr(graph: GateGraph, expr: str, available_nets: set[str]) -> str:
    """Rewrite a user port-binding Verilog expression into sanitized port names of `orig_sub`."""
    token_re = re.compile(
        r"\d+'[bBdDhHoO][0-9a-fA-F_xzXZ]+|"
        r"[A-Za-z_]\w*\[\s*\d+\s*:\s*\d+\s*\]|"
        r"[A-Za-z_]\w*\[\s*\d+\s*\]|"
        r"[A-Za-z_]\w*"
    )

    def repl(m: re.Match[str]) -> str:
        tok = m.group(0)
        if "'" in tok:
            return tok
        ms = re.match(r"^([A-Za-z_]\w*)\[\s*(\d+)\s*:\s*(\d+)\s*\]$", tok)
        if ms:
            base, hi, lo = ms.group(1), int(ms.group(2)), int(ms.group(3))
            step = -1 if hi >= lo else 1
            bits = [f"{base}[{i}]" for i in range(hi, lo + step, step)]
            parts = [_sanitize_ident(b) if b in available_nets else "1'b0" for b in bits]
            return "{" + ", ".join(parts) + "}"
        mb = re.match(r"^([A-Za-z_]\w*)\[\s*(\d+)\s*\]$", tok)
        if mb:
            net = f"{mb.group(1)}[{mb.group(2)}]"
            return _sanitize_ident(net) if net in available_nets else "1'b0"
        if tok in available_nets:
            return _sanitize_ident(tok)
        if tok in graph.all_buses:
            decl = graph.all_buses[tok]
            bits = list(reversed(decl.bit_names()))  # MSB -> LSB for Verilog concat
            parts = [_sanitize_ident(b) if b in available_nets else "1'b0" for b in bits]
            return "{" + ", ".join(parts) + "}" if len(parts) > 1 else parts[0]
        return tok

    return token_re.sub(repl, expr)


def _extract_module_ports(mod_text: str, module_name: str) -> tuple[list[str], list[str]]:
    """Extract (input_port_names, output_port_names) from a Verilog module definition."""
    m = re.search(
        rf"\bmodule\s+{re.escape(module_name)}\b(.*?)\bendmodule\b",
        mod_text,
        re.S,
    )
    body = m.group(1) if m else mod_text
    # Strip comments
    body = re.sub(r"/\*.*?\*/", " ", body, flags=re.S)
    body = re.sub(r"//[^\n]*", "", body)
    in_ports: list[str] = []
    out_ports: list[str] = []
    # Match ANSI & non-ANSI input/output declarations (stop before next input/output/inout keyword!)
    decl_re = re.compile(
        r"\b(input|output)\s+(?:(?:wire|reg|logic|signed|unsigned)\s+)*(?:\[\s*\d+\s*:\s*\d+\s*\]\s+)?"
        r"((?:(?!\b(?:input|output|inout)\b)[^;)])+)"
    )
    for dm in decl_re.finditer(body):
        direction = dm.group(1)
        tail = dm.group(2)
        # Stop at next keyword if ANSI header comma list contains `output` on the same line
        for piece in tail.split(","):
            tok = piece.strip()
            if not tok:
                continue
            if re.match(r"^(input|output|inout)\b", tok):
                break
            # Strip trailing assignment or qualifiers
            tok = tok.split("=")[0].strip()
            tok = re.sub(r"^(?:wire|reg|logic|signed|unsigned)\s+", "", tok)
            tok = re.sub(r"^\[\s*\d+\s*:\s*\d+\s*\]\s*", "", tok)
            if re.fullmatch(r"[A-Za-z_]\w*", tok):
                if direction == "input" and tok not in in_ports:
                    in_ports.append(tok)
                elif direction == "output" and tok not in out_ports:
                    out_ports.append(tok)
    return in_ports, out_ports


def _yosys_json_to_ast(mod_json: dict[str, Any], in_words: list[Any], out_word_name: str) -> ast.Expr | None:
    """Extract a candidate word-level `ast.Expr` from a Yosys JSON module.

    This extractor is UNTRUSTED on its own: callers MUST independently certify
    `PolynomialRTL(ref_module) == specification(expr)` before feeding `expr` to `sca.prove`.
    """
    ports = mod_json.get("ports") or {}
    cells = mod_json.get("cells") or {}
    in_bit_map: dict[int, tuple[str, int]] = {}
    for w in in_words:
        p = ports.get(w.name)
        if not p:
            continue
        for bi, b in enumerate(p["bits"]):
            if isinstance(b, int):
                in_bit_map[b] = (w.name, bi)

    drv_cell: dict[int, tuple[str, int]] = {}
    for cname, c in cells.items():
        for idx, b in enumerate(c.get("connections", {}).get("Y", ())):
            if isinstance(b, int):
                drv_cell[b] = (cname, idx)

    memo: dict[tuple[Any, ...], ast.Expr | None] = {}
    visiting: set[tuple[Any, ...]] = set()

    def bits_to_expr(bits: list[Any]) -> ast.Expr | None:
        key = tuple(bits)
        if key in memo:
            return memo[key]
        if key in visiting:
            return None
        visiting.add(key)
        try:
            res = _convert(bits)
            memo[key] = res
            return res
        finally:
            visiting.discard(key)

    def _convert(bits: list[Any]) -> ast.Expr | None:
        if not bits:
            return ast.Const(0)
        if all(b in ("0", "1") for b in bits):
            return ast.Const(sum((1 << i) for i, b in enumerate(bits) if b == "1"))
        # Strip trailing unsigned zero-extension bits
        eff = list(bits)
        while len(eff) > 1 and eff[-1] == "0":
            eff.pop()
        if all(b in ("0", "1") for b in eff):
            return ast.Const(sum((1 << i) for i, b in enumerate(eff) if b == "1"))
        # Strip leading zero bits (left shift)
        lz = 0
        while lz < len(eff) and eff[lz] == "0":
            lz += 1
        if lz > 0:
            inner = bits_to_expr(eff[lz:])
            return ast.Shl(inner, ast.Const(lz)) if inner is not None else None
        # Single input word or contiguous slice of one input word
        if all(isinstance(b, int) and b in in_bit_map for b in eff):
            pairs = [in_bit_map[b] for b in eff]
            wnames = {p[0] for p in pairs}
            if len(wnames) == 1:
                wn = next(iter(wnames))
                idxs = [p[1] for p in pairs]
                wlen = len(ports[wn]["bits"])
                if idxs == list(range(wlen)):
                    return ast.Var(wn)
                if idxs == list(range(idxs[0], idxs[0] + len(idxs))):
                    return ast.Slice(ast.Var(wn), idxs[-1], idxs[0])
        # Contiguous slice driven by a single arithmetic word cell
        b0 = eff[0]
        if isinstance(b0, int) and b0 in drv_cell:
            cname, idx0 = drv_cell[b0]
            c = cells[cname]
            ybits = c["connections"].get("Y", [])
            ct = c["type"]
            if idx0 == 0 and len(eff) <= len(ybits) and eff == ybits[: len(eff)]:
                if ct == "$add":
                    a = bits_to_expr(c["connections"]["A"])
                    b = bits_to_expr(c["connections"]["B"])
                    return ast.Add(a, b) if (a is not None and b is not None) else None
                if ct == "$sub":
                    a = bits_to_expr(c["connections"]["A"])
                    b = bits_to_expr(c["connections"]["B"])
                    return ast.Sub(a, b) if (a is not None and b is not None) else None
                if ct == "$mul":
                    a = bits_to_expr(c["connections"]["A"])
                    b = bits_to_expr(c["connections"]["B"])
                    return ast.Mul(a, b) if (a is not None and b is not None) else None
                if ct == "$neg":
                    a = bits_to_expr(c["connections"]["A"])
                    return ast.Neg(a) if a is not None else None
                if ct == "$shl":
                    a = bits_to_expr(c["connections"]["A"])
                    b = bits_to_expr(c["connections"]["B"])
                    if a is not None and isinstance(b, ast.Const):
                        return ast.Shl(a, b)
                if ct == "$mux":
                    s = bits_to_expr(c["connections"]["S"])
                    a = bits_to_expr(c["connections"]["A"])
                    b = bits_to_expr(c["connections"]["B"])
                    if s is not None and a is not None and b is not None:
                        return ast.Ite(s, b, a)
            if idx0 > 0 and idx0 + len(eff) <= len(ybits) and eff == ybits[idx0 : idx0 + len(eff)]:
                full = bits_to_expr(ybits)
                if full is not None:
                    return ast.Shr(full, idx0)
        return None

    out_port = ports.get(out_word_name)
    if not out_port:
        return None
    return bits_to_expr(out_port["bits"])


def _try_netx_sca_equiv(
    graph: GateGraph,
    in_nets: list[str],
    out_w: int,
    case_map: dict[str, int],
    tdir: Path,
    ci: int,
    yosys_bin: str,
    timeout_s: float,
) -> str | None:
    """Sound 2-step algebraic equivalence proof via NetX's `PolynomialRTL` + `arisca`/`scoped_polynomial` SCA.

    1) Groups contiguous original bus bits (`n3[0..7]` -> `input [7:0] __b_n3`) around `orig_sub` and `ref_sub`.
    2) Certifies `PolynomialRTL(ref_word) == specification(expr)` modulo 2^W.
    3) Calls `netx.verify.sca.prove(orig_aig, po, expr, ...)` to prove `orig_word == expr` modulo 2^W.
    By transitivity, `orig_word == ref_word` is formally proved; returns method string or `None` if unsupported/unknown.
    """
    if out_w < 4 or timeout_s <= 1.0:
        return None
    t0 = time.monotonic()
    free_ins = [n for n in in_nets if n not in case_map]
    if not free_ins:
        return None

    # Group free_ins into clean multi-bit bus ports (LSB->MSB) so Arisca gets word-level operands `[W:offset]`!
    by_base: dict[str, list[tuple[int, str]]] = {}
    scalars: list[str] = []
    for n in free_ins:
        base, idx = _split_base_index(n)
        if idx is None:
            scalars.append(n)
        else:
            by_base.setdefault(base, []).append((idx, n))

    word_ports: list[tuple[str, list[str]]] = []  # (port_name, [orig_net LSB..MSB])
    for base in sorted(by_base.keys()):
        items = sorted(by_base[base], key=lambda x: x[0])
        idxs = [x[0] for x in items]
        nets = [x[1] for x in items]
        if idxs == list(range(idxs[0], idxs[-1] + 1)):
            word_ports.append((f"w_{_sanitize_ident(base)}", nets))
        else:
            for n in nets:
                word_ports.append((f"w_{_sanitize_ident(n)}", [n]))
    for sc in sorted(scalars):
        word_ports.append((f"w_{_sanitize_ident(sc)}", [sc]))

    net_to_port_expr: dict[str, str] = {}
    for pname, nets in word_ports:
        if len(nets) == 1:
            net_to_port_expr[nets[0]] = pname
        else:
            for bi, n in enumerate(nets):
                net_to_port_expr[n] = f"{pname}[{bi}]"

    def _mk_word_wrap(wname: str, inner: str) -> str:
        pnames = [pn for pn, _ in word_ports] + ["__y"]
        lines = [f"module {wname} ({', '.join(pnames)});"]
        for pn, nets in word_ports:
            if len(nets) == 1:
                lines.append(f"  input wire {pn};")
            else:
                lines.append(f"  input wire [{len(nets) - 1}:0] {pn};")
        lines.append(f"  output wire [{out_w - 1}:0] __y;")
        conns = []
        for n in in_nets:
            if n in case_map:
                conns.append(f".{_sanitize_ident(n)}({'1\'b1' if case_map[n] else '1\'b0'})")
            else:
                conns.append(f".{_sanitize_ident(n)}({net_to_port_expr[n]})")
        for i in range(out_w):
            conns.append(f".__out_{i}(__y[{i}])")
        lines.append(f"  {inner} u_in ({', '.join(conns)});")
        lines.append("endmodule")
        return "\n".join(lines) + "\n"

    orig_w_v = tdir / f"sca_orig_{ci}.v"
    ref_w_v = tdir / f"sca_ref_{ci}.v"
    orig_w_v.write_text(_mk_word_wrap("top", "orig_sub"), encoding="utf-8")
    # Inline ref_sub + word wrapper into one self-contained Verilog file for `actual_outputs`!
    ref_full_text = (tdir / "ref_sub.v").read_text(encoding="utf-8") + "\n" + _mk_word_wrap("top", "ref_sub")
    ref_w_v.write_text(ref_full_text, encoding="utf-8")

    orig_aig = tdir / f"sca_orig_{ci}.aig"
    ref_json = tdir / f"sca_ref_{ci}.json"
    ys = (
        f"read_verilog -sv {tdir / 'orig_sub.v'}; read_verilog -sv {orig_w_v}; "
        f"hierarchy -check -top top; proc; flatten; opt_clean; techmap; opt_clean; aigmap; write_aiger -symbols {orig_aig}; "
        f"design -reset; "
        f"read_verilog -sv {ref_w_v}; hierarchy -check -top top; proc; flatten; opt_clean; write_json {ref_json};"
    )
    rc, _out, _err, to = _run_guarded([yosys_bin, "-q", "-p", ys], timeout_s=min(timeout_s * 0.4, 8.0))
    if to or rc != 0 or not orig_aig.is_file() or not ref_json.is_file():
        return None
    try:
        nl = parse_aiger(str(orig_aig))
        mod_json = json.loads(ref_json.read_text(encoding="utf-8"))["modules"]["top"]
        po = next((w for w in nl.out_words if w.name == "__y"), None)
        if po is None:
            return None
        expr = _yosys_json_to_ast(mod_json, nl.in_words, "__y")
        if expr is None:
            return None
        rem = timeout_s - (time.monotonic() - t0)
        if rem <= 0.8:
            return None
        widths = {w.name: w.width for w in nl.in_words}
        # Mandatory formal soundness check: certify ref_word == expr modulo 2^W via PolynomialRTL!
        act, _ = actual_outputs(ref_full_text, nl.in_words, nl.out_words, min(rem * 0.35, 5.0))
        spec_poly = specification(expr, widths, po.width, set(), cap=200000)
        if act.get(po.name) != spec_poly:
            return None
        rem = timeout_s - (time.monotonic() - t0)
        if rem <= 0.5:
            return None
        method = sca_prove(nl, po, expr, set(), rem, workdir=str(tdir))
        if method:
            return f"netx_sca:{method}"
    except Exception:
        return None
    return None


def audit_cone_behavior(
    graph: GateGraph,
    targets: list[str],
    *,
    stop_nets: list[str] | None = None,
    include_dffs: bool = False,
    trojan_regs: list[str] | None = None,
    target_dff_qs: list[str] | None = None,
    mode_bits: list[str] | None = None,
) -> dict[str, Any]:
    """Deep on-demand behavioral, forward-sink, and provenance inspection for any target net/bus/register group."""
    eff_dff_qs = list(trojan_regs or ()) + list(target_dff_qs or ())
    eff_targets, expanded_d_mode = _resolve_comb_targets(
        graph, targets, include_dffs=include_dffs, eff_dff_qs=eff_dff_qs,
    )

    cone = graph.extract_cone(
        eff_targets,
        stop_nets=stop_nets,
        include_dffs=include_dffs,
        target_dff_qs=eff_dff_qs or None,
    )
    orig_expanded = graph.expand_targets(targets)
    fwd_sinks: list[str] = []
    fwd_regs: set[str] = set()
    fwd_pos: set[str] = set()
    for net in orig_expanded:
        if net in graph.po_bit_set:
            fwd_pos.add(_split_base_index(net)[0])
        for sg_name in graph.sinks.get(net, ()):
            sg = graph.gates[sg_name]
            if len(fwd_sinks) < 16:
                fwd_sinks.append(sg.raw_line)
            if sg.kind == "dff":
                rg = graph.reg_group_by_q.get(sg.output)
                if rg:
                    fwd_regs.add(rg.name)

    res: dict[str, Any] = {
        "targets": targets,
        "inspected_next_state_d_pins": expanded_d_mode,
        "n_target_bits": len(cone.target_nets),
        "core_comb_gates": len(cone.core_comb_gates),
        "core_dff_gates": len(cone.core_dff_gates),
        "alias_buf_gates": len(cone.alias_buf_gates),
        "shared_fanout_gates": len(cone.shared_fanout_gates),
        "shared_fanout_sample": [graph.gates[g].raw_line for g in cone.shared_fanout_gates[:12]],
        "alias_buf_sample": [graph.gates[g].raw_line for g in cone.alias_buf_gates[:8]],
        "support_bits": len(cone.support_nets),
        "support_buses": cone.support_buses,
        "forward_direct_po_buses": sorted(fwd_pos),
        "forward_direct_regs": sorted(fwd_regs),
        "forward_sinks_sample": fwd_sinks,
    }

    if 0 < len(cone.support_nets) <= 10 and not include_dffs:
        ordered_in = list(cone.support_nets)
        tt = graph.eval_cone_exhaustive(cone, ordered_in)
        bit_summaries: list[dict[str, Any]] = []
        for idx, tnet in enumerate(cone.target_nets[:16]):
            arr = tt[tnet]
            ones = int(np.sum(arr))
            n_tot = len(arr)
            info: dict[str, Any] = {"bit": idx, "net": tnet, "ones": ones, "total": n_tot}
            if ones == 0:
                info["expr"] = "1'b0"
            elif ones == n_tot:
                info["expr"] = "1'b1"
            elif ones <= 8:
                mts = np.flatnonzero(arr)
                info["on_minterms"] = [format(int(m), f"0{len(ordered_in)}b") for m in mts]
            elif n_tot - ones <= 8:
                mts = np.flatnonzero(1 - arr)
                info["off_minterms"] = [format(int(m), f"0{len(ordered_in)}b") for m in mts]
            bit_summaries.append(info)
        res["exhaustive_input_order_lsb_to_msb"] = ordered_in
        res["exhaustive_summary"] = bit_summaries

    arith = _probe_arithmetic_relations(graph, cone.target_nets, cone)
    if arith is not None:
        res["arithmetic_probe"] = arith

    if mode_bits:
        mb = graph.expand_targets(mode_bits)
        if 1 <= len(mb) <= 4:
            rng = np.random.default_rng(55)
            n_words = 2
            n_samp = 128
            src = _rand_source_vals(graph, cone.support_nets, n_words, rng)
            sub_order = graph.sub_topo(set(cone.core_comb_gates) | set(cone.alias_buf_gates))
            mode_out: dict[str, Any] = {}
            for mv in range(1 << len(mb)):
                ovr = {
                    mb[bi]: np.full(
                        n_words,
                        np.uint64(0xFFFFFFFFFFFFFFFF if ((mv >> bi) & 1) else 0),
                        dtype=np.uint64,
                    )
                    for bi in range(len(mb))
                }
                v = graph.eval_comb(src, gate_subset=sub_order, overrides=ovr)
                y = _bits_to_words(v, cone.target_nets, n_samp)
                sample_vals = [int(y[i]) for i in range(min(4, len(y)))]
                mode_out[f"{mv:0{len(mb)}b}"] = {"sample_outputs": sample_vals, "all_equal": len(set(int(x) for x in y)) == 1}
            res["mode_conditioning"] = {"mode_bits": mb, "modes": mode_out}

    return res


def audit_equiv_subcircuit(
    graph: GateGraph,
    targets: list[str],
    *,
    stop_nets: list[str] | None = None,
    include_dffs: bool = False,
    target_dff_qs: list[str] | None = None,
    reference_verilog: str | None = None,
    reference_path: str | None = None,
    reference_top: str | None = None,
    port_bindings: dict[str, str] | None = None,
    output_binding: str | None = None,
    mode_split_bits: list[str] | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Formally prove combinational equivalence of an original subcircuit cone against either:
      1) inline behavioral Verilog (`reference_verilog`: statements assigning `y` OR a full `module ... endmodule`), or
      2) an external reference Verilog file (`reference_path`) with `port_bindings` (or matching port names).

    Prover portfolio (all 100% sound formal proofs):
      - Fast ABC `cec`
      - NetX native Symbolic Computer Algebra (`PolynomialRTL` + `arisca` / `scoped_polynomial` SCA) for multiplier/MAC cones
      - Yosys `sat -verify -prove-asserts` miter fallback
    """
    eff_targets, _ = _resolve_comb_targets(
        graph, targets, include_dffs=include_dffs, eff_dff_qs=list(target_dff_qs or ()),
    )

    cone = graph.extract_cone(
        eff_targets,
        stop_nets=stop_nets,
        include_dffs=include_dffs,
        target_dff_qs=target_dff_qs,
    )
    orig_v, in_nets, out_nets, _ = _emit_subcircuit_verilog(graph, cone, module_name="orig_sub", sequential=False)
    avail = set(in_nets)
    out_w = len(out_nets)

    # Detect whether reference is a full Verilog module (from `reference_path` OR inline `reference_verilog`)
    ref_file_text = ""
    is_module_ref = False
    if reference_path:
        rp = Path(reference_path).expanduser().resolve()
        ref_file_text = rp.read_text(encoding="utf-8", errors="ignore")
        is_module_ref = True
    elif reference_verilog and re.search(r"\bmodule\s+[A-Za-z_]\w*\b", reference_verilog):
        ref_file_text = reference_verilog
        is_module_ref = True

    if is_module_ref and reference_top is None:
        mods = re.findall(r"\bmodule\s+([A-Za-z_]\w*)\b", ref_file_text)
        if not mods:
            return {"status": "error", "error": "No module declaration found in reference Verilog"}
        reference_top = mods[-1]

    ports = [_sanitize_ident(n) for n in in_nets] + [f"__out_{i}" for i in range(out_w)]
    w_lines = [f"module ref_sub ({', '.join(ports)});"]
    for n in in_nets:
        w_lines.append(f"  input wire {_sanitize_ident(n)};")
    for i in range(out_w):
        w_lines.append(f"  output wire __out_{i};")

    if is_module_ref and reference_top:
        in_port_names, out_port_names = _extract_module_ports(ref_file_text, reference_top)
        bindings = dict(port_bindings or {})
        out_port_name = output_binding or (out_port_names[0] if out_port_names else "y")
        # Auto-bind any input port whose name directly matches an available netlist bus or scalar!
        for ip in in_port_names:
            if ip not in bindings and ip != out_port_name:
                if ip in avail or ip in graph.all_buses:
                    bindings[ip] = ip
        w_lines.append(f"  wire [{max(0, out_w - 1)}:0] __ref_y;")
        m_ow = re.search(
            rf"\boutput\s+(?:(?:wire|reg|logic|signed|unsigned)\s+)*\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*[^;)]*\b{re.escape(out_port_name)}\b",
            ref_file_text,
        )
        ref_ow = abs(int(m_ow.group(1)) - int(m_ow.group(2))) + 1 if m_ow else out_w
        w_lines.append(f"  wire [{max(0, ref_ow - 1)}:0] __ref_full_out;")
        conn_strs: list[str] = []
        for pname, pexpr in bindings.items():
            if pname == out_port_name:
                continue
            conn_strs.append(f".{pname}({_build_binding_expr(graph, str(pexpr), avail)})")
        conn_strs.append(f".{out_port_name}(__ref_full_out)")
        w_lines.append(f"  {reference_top} u_ref ({', '.join(conn_strs)});")
        out_expr = bindings.get(out_port_name)
        if out_expr:
            oe = str(out_expr).strip()
            if oe.startswith("["):
                w_lines.append(f"  assign __ref_y = __ref_full_out{oe};")
            else:
                w_lines.append(f"  assign __ref_y = {oe.replace(out_port_name, '__ref_full_out')};")
        else:
            w_lines.append(f"  assign __ref_y = __ref_full_out[{out_w - 1}:0];" if ref_ow > out_w else "  assign __ref_y = __ref_full_out;")
        for i in range(out_w):
            w_lines.append(f"  assign __out_{i} = __ref_y[{i}];")
        w_lines.append("endmodule")
        ref_v = ref_file_text + "\n\n" + "\n".join(w_lines) + "\n"
    elif reference_verilog:
        by_base: dict[str, list[int]] = {}
        for n in in_nets:
            base, idx = _split_base_index(n)
            if idx is not None:
                by_base.setdefault(base, []).append(idx)
        for base, idxs in sorted(by_base.items()):
            decl = graph.all_buses.get(base)
            hi = decl.msb if (decl and decl.msb is not None) else max(idxs)
            lo = decl.lsb if (decl and decl.lsb is not None) else min(idxs)
            w_lines.append(f"  wire [{hi}:{lo}] {base};")
            for i in range(lo, hi + 1):
                net = f"{base}[{i}]"
                src = _sanitize_ident(net) if net in avail else "1'b0"
                w_lines.append(f"  assign {base}[{i}] = {src};")
        w_lines.append(f"  wire [{max(0, out_w - 1)}:0] y;")
        body = reference_verilog.strip()
        if not body.endswith(";"):
            body = f"assign y = {body};"
        elif not re.search(r"\b(assign|always)\b", body):
            body = f"assign y = {body}"
        w_lines.append("  " + body)
        for i in range(out_w):
            w_lines.append(f"  assign __out_{i} = y[{i}];")
        w_lines.append("endmodule")
        ref_v = "\n".join(w_lines) + "\n"
    else:
        return {"status": "error", "error": "Provide either reference_verilog or reference_path"}

    fp = fingerprints()
    yosys_bin = (fp.get("yosys") or {}).get("path") or os.environ.get("NETX_YOSYS", "yosys")
    abc_bin = (fp.get("yosys-abc") or {}).get("path") or os.environ.get("NETX_ABC", "yosys-abc")
    t0 = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="netx_audit_eq_") as td:
        tdir = Path(td)
        (tdir / "orig_sub.v").write_text(orig_v, encoding="utf-8")
        (tdir / "ref_sub.v").write_text(ref_v, encoding="utf-8")

        split_bits = graph.expand_targets(mode_split_bits or ())
        split_cases: list[tuple[str, dict[str, int]]] = [("all", {})]
        if split_bits and len(split_bits) <= 4:
            split_cases = [
                (
                    f"{mv:0{len(split_bits)}b}",
                    {split_bits[bi]: (mv >> bi) & 1 for bi in range(len(split_bits))},
                )
                for mv in range(1 << len(split_bits))
            ]

        methods_used: list[str] = []
        proved_modes: list[str] = []
        unknown_modes: list[str] = []
        n_cases = len(split_cases)

        for ci, (mlbl, case_map) in enumerate(split_cases):
            rem_total = timeout_s - (time.monotonic() - t0)
            if rem_total <= 1.0:
                unknown_modes.append(mlbl)
                continue
            per_case_budget = max(3.0, rem_total / max(1, n_cases - ci))

            if case_map:
                free_ins = [n for n in in_nets if n not in case_map]
                wrap_ports = [_sanitize_ident(n) for n in free_ins] + [f"__out_{i}" for i in range(out_w)]

                def _mk_wrap(wname: str, inner: str) -> str:
                    wl = [f"module {wname} ({', '.join(wrap_ports)});"]
                    for n in free_ins:
                        wl.append(f"  input wire {_sanitize_ident(n)};")
                    for i in range(out_w):
                        wl.append(f"  output wire __out_{i};")
                    conns = [
                        f".{_sanitize_ident(n)}({'1\'b1' if case_map[n] else '1\'b0'})" if n in case_map
                        else f".{_sanitize_ident(n)}({_sanitize_ident(n)})"
                        for n in in_nets
                    ] + [f".__out_{i}(__out_{i})" for i in range(out_w)]
                    wl.append(f"  {inner} u_in ({', '.join(conns)});")
                    wl.append("endmodule")
                    return "\n".join(wl) + "\n"

                (tdir / f"w_{ci}.v").write_text(
                    _mk_wrap(f"orig_w_{ci}", "orig_sub") + "\n" + _mk_wrap(f"ref_w_{ci}", "ref_sub"),
                    encoding="utf-8",
                )
                o_top, r_top = f"orig_w_{ci}", f"ref_w_{ci}"
                extra_read = f"read_verilog -sv {tdir / f'w_{ci}.v'};"
            else:
                o_top, r_top = "orig_sub", "ref_sub"
                extra_read = ""

            aig_orig = tdir / f"orig_{ci}.aig"
            aig_ref = tdir / f"ref_{ci}.aig"
            ys_script = (
                f"read_verilog -sv {tdir / 'orig_sub.v'}; "
                f"read_verilog -sv {tdir / 'ref_sub.v'}; {extra_read} "
                f"hierarchy -check -top {o_top}; proc; flatten; opt_clean; techmap; opt_clean; aigmap; write_aiger -symbols {aig_orig}; "
                f"design -reset; "
                f"read_verilog -sv {tdir / 'orig_sub.v'}; "
                f"read_verilog -sv {tdir / 'ref_sub.v'}; {extra_read} "
                f"hierarchy -check -top {r_top}; proc; flatten; opt_clean; techmap; opt_clean; aigmap; write_aiger -symbols {aig_ref};"
            )
            rc, out, err, to = _run_guarded([yosys_bin, "-q", "-p", ys_script], timeout_s=min(per_case_budget, 15.0))
            if to:
                unknown_modes.append(mlbl)
                continue
            if rc != 0 or not aig_orig.is_file() or not aig_ref.is_file():
                return {
                    "status": "error",
                    "error": f"Yosys elaboration failed: {(err or out)[-600:]}",
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }

            # Engine 1: Fast ABC CEC (structural + SAT; give shorter first-pass on large arithmetic cones so SCA kicks in fast!)
            abc_first = min(per_case_budget * 0.5, 4.0 if len(cone.core_comb_gates) >= 150 else 8.0)
            rc_abc, out_abc, err_abc, to_abc = _run_guarded(
                [abc_bin, "-c", f"cec -n {aig_orig} {aig_ref}"],
                timeout_s=max(2.0, abc_first),
            )
            combined = out_abc + "\n" + err_abc
            if not to_abc and "Networks are equivalent" in combined:
                methods_used.append("abc_cec")
                proved_modes.append(mlbl)
                continue
            if not to_abc and "Networks are NOT EQUIVALENT" in combined:
                return {
                    "status": "refuted",
                    "method": "abc_cec",
                    "mode_case": case_map or None,
                    "detail": combined.strip()[-400:],
                    "elapsed_s": round(time.monotonic() - t0, 3),
                    "cone_stats": {
                        "core_comb_gates": len(cone.core_comb_gates),
                        "core_dff_gates": len(cone.core_dff_gates),
                        "alias_buf_gates": len(cone.alias_buf_gates),
                    },
                }

            # Engine 2: NetX native Symbolic Computer Algebra (`PolynomialRTL` + `arisca` / `scoped_polynomial` SCA)
            rem_case = max(1.0, min(timeout_s - (time.monotonic() - t0), per_case_budget))
            sca_method = _try_netx_sca_equiv(
                graph, in_nets, out_w, case_map, tdir, ci, yosys_bin, min(rem_case * 0.65, 12.0),
            )
            if sca_method is not None:
                methods_used.append(sca_method)
                proved_modes.append(mlbl)
                continue

            # Engine 3: Yosys SAT miter fallback (with remaining case budget)
            rem_sat = max(1.5, min(timeout_s - (time.monotonic() - t0), per_case_budget * 0.45))
            sat_ys = (
                f"read_verilog -sv {tdir / 'orig_sub.v'}; "
                f"read_verilog -sv {tdir / 'ref_sub.v'}; {extra_read} "
                f"hierarchy -top {o_top}; proc; flatten; opt_clean; "
                f"design -stash orig_d; "
                f"read_verilog -sv {tdir / 'orig_sub.v'}; "
                f"read_verilog -sv {tdir / 'ref_sub.v'}; {extra_read} "
                f"hierarchy -top {r_top}; proc; flatten; opt_clean; "
                f"design -stash ref_d; "
                f"design -copy-from orig_d -as gold {o_top}; "
                f"design -copy-from ref_d -as gate {r_top}; "
                f"miter -equiv -flatten -make_assert -make_outputs gold gate miter; "
                f"sat -verify -prove-asserts -show-inputs -show-outputs miter"
            )
            rc_sat, out_sat, err_sat, to_sat = _run_guarded([yosys_bin, "-q", "-p", sat_ys], timeout_s=rem_sat)
            sat_txt = out_sat + "\n" + err_sat
            if not to_sat and rc_sat == 0 and "SUCCESS" in sat_txt:
                methods_used.append("yosys_sat")
                proved_modes.append(mlbl)
                continue
            if not to_sat and "FAIL" in sat_txt:
                return {
                    "status": "refuted",
                    "method": "yosys_sat",
                    "mode_case": case_map or None,
                    "detail": sat_txt.strip()[-500:],
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            unknown_modes.append(mlbl)

    elapsed = round(time.monotonic() - t0, 3)
    if not unknown_modes and len(proved_modes) == len(split_cases):
        return {
            "status": "proved",
            "method": "+".join(sorted(set(methods_used))) or "abc_cec",
            "mode_cases_proved": len(proved_modes),
            "elapsed_s": elapsed,
            "cone_stats": {
                "core_comb_gates": len(cone.core_comb_gates),
                "core_dff_gates": len(cone.core_dff_gates),
                "alias_buf_gates": len(cone.alias_buf_gates),
                "shared_fanout_gates": len(cone.shared_fanout_gates),
                "support_buses": cone.support_buses,
            },
        }
    return {
        "status": "unknown",
        "reason": "solver_timeout",
        "proved_modes": proved_modes if len(split_cases) > 1 else None,
        "unknown_modes": unknown_modes if len(split_cases) > 1 else None,
        "methods_used": sorted(set(methods_used)) or None,
        "elapsed_s": elapsed,
        "cone_stats": {
            "core_comb_gates": len(cone.core_comb_gates),
            "core_dff_gates": len(cone.core_dff_gates),
            "alias_buf_gates": len(cone.alias_buf_gates),
        },
    }


def audit_batch_calls(
    graph: GateGraph,
    calls: list[dict[str, Any]],
    *,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Execute 1–16 `cone` and/or `equiv` audit queries in a single batch call (bounded concurrency <= 2)."""
    if not isinstance(calls, list) or not calls:
        raise ValueError("calls must be a non-empty list of dicts")
    if len(calls) > 16:
        raise ValueError(f"audit_batch supports at most 16 calls per batch (got {len(calls)})")

    t0 = time.monotonic()
    deadline = t0 + max(5.0, float(timeout_s))
    results: list[dict[str, Any] | None] = [None] * len(calls)
    equiv_indices: list[tuple[int, dict[str, Any]]] = []

    # 1. Execute instant in-memory `cone` queries first
    for idx, item in enumerate(calls):
        if not isinstance(item, dict):
            results[idx] = {"index": idx, "status": "error", "error": "call item must be an object"}
            continue
        op = str(item.get("op") or item.get("operation") or "").strip().lower()
        lbl = item.get("label") or f"#{idx}"
        if op in ("cone", "audit_cone"):
            try:
                r = audit_cone_behavior(
                    graph,
                    list(item.get("targets") or ()),
                    stop_nets=item.get("stop_nets"),
                    include_dffs=bool(item.get("include_dffs", False)),
                    trojan_regs=item.get("trojan_regs"),
                    mode_bits=item.get("mode_bits"),
                )
                results[idx] = {"index": idx, "label": lbl, "op": "cone", "result": r}
            except Exception as exc:
                results[idx] = {"index": idx, "label": lbl, "op": "cone", "status": "error", "error": str(exc)}
        elif op in ("equiv", "audit_equiv"):
            equiv_indices.append((idx, item))
        else:
            results[idx] = {"index": idx, "label": lbl, "status": "error", "error": f"unsupported op {op!r}; use 'cone' or 'equiv'"}

    # 2. Execute `equiv` calls with bounded concurrency <= 2 (AGENTS.md §4 safety)
    if equiv_indices:
        def _run_eq(pair: tuple[int, dict[str, Any]]) -> tuple[int, dict[str, Any]]:
            idx, item = pair
            lbl = item.get("label") or f"#{idx}"
            rem = deadline - time.monotonic()
            if rem <= 1.0:
                return idx, {"index": idx, "label": lbl, "op": "equiv", "result": {"status": "unknown", "reason": "batch_timeout"}}
            item_to = min(rem, float(item.get("timeout") or 18.0))
            try:
                r = audit_equiv_subcircuit(
                    graph,
                    list(item.get("targets") or ()),
                    stop_nets=item.get("stop_nets"),
                    reference_verilog=item.get("reference_verilog"),
                    reference_path=item.get("reference_path"),
                    reference_top=item.get("reference_top"),
                    port_bindings=item.get("port_bindings"),
                    output_binding=item.get("output_binding"),
                    mode_split_bits=item.get("mode_split_bits"),
                    timeout_s=max(3.0, item_to),
                )
                return idx, {"index": idx, "label": lbl, "op": "equiv", "result": r}
            except Exception as exc:
                return idx, {"index": idx, "label": lbl, "op": "equiv", "status": "error", "error": str(exc)}

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            for idx, rec in ex.map(_run_eq, equiv_indices):
                results[idx] = rec

    final_res = [r for r in results if r is not None]
    n_proved = sum(1 for r in final_res if r.get("op") == "equiv" and (r.get("result") or {}).get("status") == "proved")
    n_refuted = sum(1 for r in final_res if r.get("op") == "equiv" and (r.get("result") or {}).get("status") == "refuted")
    n_unknown = sum(1 for r in final_res if r.get("op") == "equiv" and (r.get("result") or {}).get("status") not in ("proved", "refuted"))
    return {
        "n_calls": len(final_res),
        "n_equiv_proved": n_proved,
        "n_equiv_refuted": n_refuted,
        "n_equiv_other": n_unknown,
        "elapsed_s": round(time.monotonic() - t0, 3),
        "results": final_res,
    }


def audit_export_gates(
    graph: GateGraph,
    *,
    verdict: str = "TROJANED",
    targets: list[str] | None = None,
    stop_nets: list[str] | None = None,
    include_dffs: bool = False,
    trojan_regs: list[str] | None = None,
    target_dff_qs: list[str] | None = None,
    include_async_ctrl: bool = True,
    exclude_alias_bufs: bool = True,
    exclude_shared_fanout: bool = False,
    exclude_gates: list[str] | None = None,
    extra_gates: list[str] | None = None,
    output_path: str | None = None,
) -> dict[str, Any]:
    """Extract exact original gate instance names from `GateGraph` and optionally write `result.txt`."""
    v_up = verdict.strip().upper()
    if v_up == "NO_TROJAN":
        if output_path:
            op = Path(output_path).expanduser().resolve()
            op.parent.mkdir(parents=True, exist_ok=True)
            op.write_text("NO_TROJAN\n", encoding="utf-8")
        return {"verdict": "NO_TROJAN", "n_gates": 0, "written_path": str(Path(output_path).resolve()) if output_path else None}

    if v_up != "TROJANED":
        raise ValueError(f"verdict must be 'TROJANED' or 'NO_TROJAN', got {verdict!r}")

    eff_dff_qs = list(trojan_regs or ()) + list(target_dff_qs or ())
    eff_targets = list(targets or ())
    if not eff_targets and eff_dff_qs:
        eff_targets = list(eff_dff_qs)

    cone = graph.extract_cone(
        eff_targets,
        stop_nets=stop_nets,
        include_dffs=include_dffs,
        target_dff_qs=eff_dff_qs or None,
        include_async_ctrl=include_async_ctrl,
    )
    selected = set(cone.core_comb_gates) | set(cone.core_dff_gates)
    if not exclude_alias_bufs:
        selected |= set(cone.alias_buf_gates)
    if exclude_shared_fanout:
        selected -= set(cone.shared_fanout_gates)
    for g in exclude_gates or ():
        selected.discard(g)
    invalid_extra: list[str] = []
    for g in extra_gates or ():
        if g in graph.gates:
            selected.add(g)
        else:
            invalid_extra.append(g)

    ordered = sorted(selected, key=lambda n: (int(m.group(1)) if (m := re.search(r"(\d+)$", n)) else 0, n))
    by_kind: dict[str, int] = {}
    for g in ordered:
        k = graph.gates[g].kind
        by_kind[k] = by_kind.get(k, 0) + 1

    written = None
    if output_path:
        op = Path(output_path).expanduser().resolve()
        op.parent.mkdir(parents=True, exist_ok=True)
        content = "TROJANED\nTROJAN_GATES\n" + "\n".join(ordered) + "\nEND_TROJAN_GATES\n"
        op.write_text(content, encoding="utf-8")
        written = str(op)

    all_in_cone = set(cone.core_comb_gates) | set(cone.core_dff_gates) | set(cone.alias_buf_gates)
    shared_details: list[dict[str, Any]] = []
    for gname in cone.shared_fanout_gates[:25]:
        gg = graph.gates[gname]
        ext_sinks = [sg for sg in graph.sinks.get(gg.output, ()) if sg not in all_in_cone]
        drives_ext_dff_ctrl = any(
            graph.gates[sg].kind == "dff" and gg.output in (graph.gates[sg].rn, graph.gates[sg].sn, graph.gates[sg].ck)
            for sg in ext_sinks
        )
        likely_host_ctrl = (
            gg.kind in ("not", "buf")
            and len(gg.inputs) == 1
            and gg.inputs[0] in graph.pi_bit_set
            and len(ext_sinks) > 0
        )
        shared_details.append({
            "gate": gname,
            "included": gname in selected,
            "ext_sink_count": len(ext_sinks),
            "drives_external_dff_ctrl": drives_ext_dff_ctrl,
            "likely_shared_host_ctrl": likely_host_ctrl,
            "line": gg.raw_line,
        })

    return {
        "verdict": "TROJANED",
        "n_gates": len(ordered),
        "by_kind": by_kind,
        "shared_fanout_gates": shared_details,
        "n_shared_fanout_total": len(cone.shared_fanout_gates),
        "excluded_alias_bufs": len(cone.alias_buf_gates) if exclude_alias_bufs else 0,
        "alias_buf_sample": [graph.gates[g].raw_line for g in cone.alias_buf_gates[:8]],
        "invalid_extra_gates": invalid_extra,
        "gates_preview": ordered[:20],
        "written_path": written,
    }


@dataclass
class AuditSession:
    audit_id: str
    path: str
    sha256: str
    graph: GateGraph
    dossier: dict[str, Any]


class AuditManager:
    """Thread-safe LRU cache of open `AuditSession` objects for zero-latency repeated MCP queries."""

    def __init__(self, max_sessions: int = 8) -> None:
        self._lock = threading.Lock()
        self._max = max(1, int(max_sessions))
        self._sessions: OrderedDict[str, AuditSession] = OrderedDict()

    def open(self, path: str) -> AuditSession:
        p = Path(path).expanduser().resolve(strict=True)
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        aid = f"aud_{sha[:16]}"
        with self._lock:
            existing = self._sessions.get(aid)
            if existing is not None and existing.path == str(p):
                self._sessions.move_to_end(aid)
                return existing
        graph = parse_gate_netlist(p)
        dossier = build_audit_dossier(graph)
        sess = AuditSession(audit_id=aid, path=str(p), sha256=sha, graph=graph, dossier=dossier)
        with self._lock:
            self._sessions[aid] = sess
            self._sessions.move_to_end(aid)
            while len(self._sessions) > self._max:
                self._sessions.popitem(last=False)
        return sess

    def get(self, audit_id: str) -> AuditSession:
        with self._lock:
            sess = self._sessions.get(audit_id)
            if sess is None:
                raise KeyError(f"Unknown audit_id {audit_id!r}; call audit_netlist(path=...) first.")
            self._sessions.move_to_end(audit_id)
            return sess
