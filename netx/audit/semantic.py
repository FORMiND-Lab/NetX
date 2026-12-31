"""Semantic gate-level hardware security lifting & formal multi-cycle invariant auditing.

Built cleanly on top of NetX's deterministic sequential lifting engine (`netx.seq`)
and formal solvers (`yosys`, `btormc`, `iverilog`/`vvp`). Targets real-world SoC/CPU
semantic vulnerabilities and backdoors (privilege escalation, PMP bypass, register-lock
asymmetry, reset-retention leaks, debug-halt bypass, atomic-commit races, FSM protocol
bypass) that exhibit zero topological Trojan anomalies.

Soundness & Resource Discipline:
  - Structural findings from `audit_semantic_lift` are strictly labeled as observations
    to guide auditing — NEVER reported as formal proofs.
  - Formal verdicts come exclusively from `audit_verify_invariant` / `audit_verify_invariants`
    backed by `yosys sat` (combinational) or `yosys + btormc` BMC (sequential), with
    independent `iverilog`/`vvp` witness replay (`self_verified=True`).
  - Solver errors, timeouts, syntax errors, and missing `assert(...)` statements NEVER
    silently degrade to `HOLDS`.
  - All subprocesses run in isolated process groups with virtual-memory caps (`RLIMIT_AS`),
    host memory guard checks, hard timeouts, process-group kill on timeout/error, zero
    VCD/FST waveform dumps, and immediate temporary-directory cleanup.
"""

from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict
import concurrent.futures
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from typing import Any

from netx.application.toolchain import ensure_tool_path
from netx.seq.analyze import analyze_sequential_netlist
from netx.seq.wordlift import wordlift_netlist
from netx.verify.resource_guard import check_memory_guard, make_child_preexec


_SECURITY_TOKEN_RE = re.compile(
    r"(rst|reset|lock|unlock|jtag|we_flag|flag|priv|sec|debug|dbg|halt|mode|"
    r"acct|reglk|pmp|err|exc|valid|ack|mret|uret|sret|dret|irq|amo|abort|"
    r"pass|auth|key|csr|en\b)",
    re.I,
)
_LOCK_GUARD_RE = re.compile(r"(lock|reglk|acct|priv|sec|pmp|auth|we_flag|prot)", re.I)
_CLOCK_NAME_RE = re.compile(r"^(?:.*_)?(?:h?clk|clock|tck)(?:_[io])?$", re.I)
_RESET_NAME_RE = re.compile(r"^(?:.*_)?(?:h?rst|h?reset|trst)(?:_?n)?(?:_?[io])?$", re.I)


def _run_guarded_solver(
    cmd: list[str],
    *,
    timeout_s: float = 45.0,
    mem_limit_mb: int = 4096,
    cwd: str | None = None,
) -> tuple[int, str, str, bool]:
    """Run an EDA/formal subprocess with host memory guard, RLIMIT_AS, and process-group kill."""
    ensure_tool_path()
    guard_msg = check_memory_guard()
    if guard_msg:
        raise RuntimeError(f"Memory guard blocked solver execution: {guard_msg}")
    base_preexec = make_child_preexec(oom_score_adj=500)
    limit_bytes = max(1024, int(mem_limit_mb)) * 1024 * 1024

    def _preexec() -> None:
        if base_preexec is not None:
            base_preexec()
        try:
            soft, hard = resource.getrlimit(resource.RLIMIT_AS)
            target = limit_bytes if hard in (-1, resource.RLIM_INFINITY) else min(limit_bytes, hard)
            resource.setrlimit(resource.RLIMIT_AS, (target, hard))
        except Exception:
            pass

    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        preexec_fn=_preexec,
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


@dataclass
class PortInfo:
    name: str
    direction: str  # "input" | "output" | "inout"
    width: int
    bits: list[int | str] = field(default_factory=list)


@dataclass
class DesignInterface:
    path: str
    sha256: str
    top: str
    ports: list[PortInfo]
    n_cells: int
    n_ffs: int
    n_comb: int
    clock_port: str | None
    reset_port: str | None
    reset_active: int | None
    is_sequential: bool
    pi_to_po_deps: dict[str, list[str]] = field(default_factory=dict)
    po_const_map: dict[str, str] = field(default_factory=dict)
    derived_async_reset_pis: list[list[str]] = field(default_factory=list)

    def port_by_name(self, name: str) -> PortInfo | None:
        for p in self.ports:
            if p.name == name:
                return p
        return None


def _infer_clock_reset_from_ports(ports: list[PortInfo], ff_clks: set[int], ff_rsts: dict[int, set[int]]) -> tuple[str | None, str | None, int | None]:
    bit_to_port: dict[int, str] = {}
    for p in ports:
        if p.direction == "input" and p.width == 1 and p.bits and isinstance(p.bits[0], int):
            bit_to_port[p.bits[0]] = p.name

    clk: str | None = None
    for b in sorted(ff_clks):
        if b in bit_to_port:
            clk = bit_to_port[b]
            break
    if clk is None:
        for p in ports:
            if p.direction == "input" and p.width == 1 and _CLOCK_NAME_RE.match(p.name):
                clk = p.name
                break

    rst: str | None = None
    rst_active: int | None = None
    if ff_rsts:
        # Pick the most common reset net that directly matches a top-level PI
        for b, pols in sorted(ff_rsts.items(), key=lambda kv: -len(kv[1])):
            if b in bit_to_port:
                rst = bit_to_port[b]
                rst_active = next(iter(pols))
                break
    if rst is None:
        for p in ports:
            if p.direction == "input" and p.width == 1 and _RESET_NAME_RE.match(p.name):
                rst = p.name
                nm = p.name.lower()
                rst_active = 0 if (
                    "rstn" in nm or "rst_n" in nm or "resetn" in nm or "reset_n" in nm
                    or nm.endswith("_ni") or nm.endswith("_n")
                    or nm.startswith("nrst") or nm.startswith("n_rst")
                ) else 1
                break
    return clk, rst, rst_active


def _extract_design_interface(
    netlist_path: str | Path,
    *,
    top: str | None = None,
    cells_path: str | Path | None = None,
    timeout_s: float = 45.0,
) -> DesignInterface:
    """Parse any Verilog netlist via Yosys JSON to obtain exact ports, FF stats, and PI->PO reachability."""
    p = Path(netlist_path).expanduser().resolve(strict=True)
    sha = hashlib.sha256(p.read_bytes()).hexdigest()

    with tempfile.TemporaryDirectory(prefix="nx_sem_iface_") as td:
        jpath = Path(td) / "design.json"
        ys = Path(td) / "iface.ys"
        read_cells = f"read_verilog {Path(cells_path).expanduser().resolve()}\n" if cells_path else ""
        hier = f"hierarchy -check -top {top}" if top else "hierarchy -check -auto-top"
        ys.write_text(
            f"{read_cells}"
            f"read_verilog {p}\n"
            f"{hier}\n"
            f"proc; flatten; opt_clean\n"
            f"dfflegalize -cell $_DFF_P_ 01 -cell $_DFF_PN0_ 01 -cell $_DFF_PN1_ 01 "
            f"-cell $_DFF_PP0_ 01 -cell $_DFF_PP1_ 01\n"
            f"opt_clean\n"
            f"write_json {jpath}\n",
            encoding="utf-8",
        )
        rc, out, err, timed_out = _run_guarded_solver(
            ["yosys", "-q", "-s", str(ys)], timeout_s=timeout_s, mem_limit_mb=6144, cwd=td
        )
        if timed_out:
            raise TimeoutError(f"Yosys interface extraction timed out after {timeout_s}s")
        if rc != 0 or not jpath.is_file():
            raise RuntimeError(f"Yosys failed to read {p} (rc={rc}): {(err or out)[-400:]}")
        data = json.loads(jpath.read_text(encoding="utf-8"))

    modules = data.get("modules", {})
    if not modules:
        raise ValueError(f"No modules found in {p}")
    if top and top in modules:
        top_name = top
    else:
        top_name = next(
            (m for m, info in modules.items() if (info.get("attributes") or {}).get("top")),
            next(iter(modules.keys())),
        )
    mod = modules[top_name]

    ports: list[PortInfo] = []
    pi_bit_to_port: dict[int, str] = {}
    for pname, pinfo in mod.get("ports", {}).items():
        bits = list(pinfo.get("bits", []))
        pi = PortInfo(name=pname, direction=pinfo["direction"], width=len(bits), bits=bits)
        ports.append(pi)
        if pi.direction == "input":
            for b in bits:
                if isinstance(b, int):
                    pi_bit_to_port[b] = pname

    cells = mod.get("cells", {})
    ff_clks: set[int] = set()
    ff_rsts: dict[int, set[int]] = defaultdict(set)
    n_ffs = 0
    # Build net adjacency for fast 1-step & full transitive PI->PO reachability (over comb + DFF edges)
    adj_rev: dict[int, list[int]] = defaultdict(list)

    for cinfo in cells.values():
        ct = cinfo.get("type", "")
        conns = cinfo.get("connections", {})
        pdirs = cinfo.get("port_directions", {})
        is_ff = "DFF" in ct or ct.startswith("$dff") or ct.startswith("$adff") or ct.startswith("$sdff")
        if is_ff:
            n_ffs += 1
            for ck_k in ("C", "CLK"):
                if ck_k in conns and conns[ck_k] and isinstance(conns[ck_k][0], int):
                    ff_clks.add(conns[ck_k][0])
            params = cinfo.get("parameters", {})
            for r_k in ("R", "ARST", "SRST"):
                if r_k in conns and conns[r_k] and isinstance(conns[r_k][0], int):
                    if ct.startswith("$_"):
                        pol = 0 if ("PN" in ct or "NN" in ct) else 1
                    else:
                        pkey = "SRST_POLARITY" if r_k == "SRST" else "ARST_POLARITY"
                        raw_p = params.get(pkey)
                        if isinstance(raw_p, int):
                            pol = 0 if raw_p == 0 else 1
                        elif isinstance(raw_p, str) and raw_p:
                            pol = 0 if int(raw_p, 2) == 0 else 1
                        else:
                            pol = 1
                    ff_rsts[conns[r_k][0]].add(pol)
        out_bits: list[int] = []
        in_bits: list[int] = []
        for pk, bv in conns.items():
            d = pdirs.get(pk)
            if d == "output" or pk in ("Y", "Q", "Z", "O"):
                out_bits.extend(b for b in bv if isinstance(b, int))
            elif pk not in ("C", "CLK"):
                in_bits.extend(b for b in bv if isinstance(b, int))
        for ob in out_bits:
            adj_rev[ob].extend(in_bits)

    n_cells = len(cells)
    clk, rst, rst_active = _infer_clock_reset_from_ports(ports, ff_clks, ff_rsts)

    # Detect combinational/derived async reset nets feeding FFs (e.g. `rst_ni && !jtag_unlock`)
    derived_async_reset_pis: list[list[str]] = []
    seen_rst_sets: set[tuple[str, ...]] = set()
    for rb in sorted(ff_rsts.keys()):
        if rb in pi_bit_to_port:
            continue
        vis: set[int] = set()
        stk = [rb]
        pis: set[str] = set()
        while stk:
            u = stk.pop()
            if u in vis:
                continue
            vis.add(u)
            pn = pi_bit_to_port.get(u)
            if pn is not None:
                pis.add(pn)
            for nxt in adj_rev.get(u, ()):
                if nxt not in vis:
                    stk.append(nxt)
        if len(pis) >= 2:
            key = tuple(sorted(pis))
            if key not in seen_rst_sets:
                seen_rst_sets.add(key)
                derived_async_reset_pis.append(list(key))

    # Compute transitive PI -> PO port-level dependency map & detect constant POs
    po_const_map: dict[str, str] = {}
    pi_to_po: dict[str, set[str]] = defaultdict(set)
    for po in ports:
        if po.direction != "output":
            continue
        if all(b in ("0", "1") for b in po.bits):
            val_bits = "".join(str(b) for b in reversed(po.bits))
            po_const_map[po.name] = f"{po.width}'b{val_bits}" if po.width <= 16 else f"{po.width}'h{int(val_bits, 2):x}"
            continue
        # Reverse BFS from this PO's bits to find all influencing input ports
        visited: set[int] = set()
        stack = [b for b in po.bits if isinstance(b, int)]
        hit_pis: set[str] = set()
        while stack:
            u = stack.pop()
            if u in visited:
                continue
            visited.add(u)
            pn = pi_bit_to_port.get(u)
            if pn is not None:
                hit_pis.add(pn)
            for nxt in adj_rev.get(u, ()):
                if nxt not in visited:
                    stack.append(nxt)
        for pn in hit_pis:
            pi_to_po[pn].add(po.name)

    return DesignInterface(
        path=str(p),
        sha256=sha,
        top=top_name,
        ports=ports,
        n_cells=n_cells,
        n_ffs=n_ffs,
        n_comb=n_cells - n_ffs,
        clock_port=clk,
        reset_port=rst,
        reset_active=rst_active,
        is_sequential=n_ffs > 0,
        pi_to_po_deps={k: sorted(v) for k, v in sorted(pi_to_po.items())},
        po_const_map=po_const_map,
        derived_async_reset_pis=derived_async_reset_pis,
    )


def _parse_folded_group_blocks(folded_text: str) -> dict[str, list[str]]:
    """Parse `folded_cones.v` into per-register-group / per-PO equation blocks."""
    blocks: dict[str, list[str]] = defaultdict(list)
    cur_key: str | None = None
    hdr_re = re.compile(
        r"^//\s*(?:===+\s*(?:Register group|PO)\s+`?([A-Za-z0-9_\[\]:]+)`?"
        r"|([A-Za-z_][A-Za-z0-9_]*)(?:\[\d+:\d+\])?\s*\()"
    )
    loop_re = re.compile(r"^//\s*for\s+[A-Za-z_]\w*\s*=\s*\d+\.\.\d+:\s*(.+)$")
    assign_re = re.compile(r"^\s*(?:assign\s+)?([A-Za-z_][A-Za-z0-9_]*)(?:_next)?(?:\[[^\]]+\])?\s*=")
    for ln in folded_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if s.startswith("// ==="):
            m_old = hdr_re.match(s)
            cur_key = (m_old.group(1) or m_old.group(2)) if m_old else None
            continue
        lm = loop_re.match(s)
        if lm and cur_key is not None:
            blocks[cur_key].append(lm.group(1).strip())
            continue
        m = hdr_re.match(s)
        if m:
            cur_key = m.group(1) or m.group(2)
            continue
        if cur_key is not None and not s.startswith("//"):
            blocks[cur_key].append(s)
        elif not s.startswith("//"):
            am = assign_re.match(s)
            if am:
                blocks[am.group(1)].append(s)
    return dict(blocks)


def _reset_ctrl_polarity_on_active(expr: str, prim_rst: str, rst_active: int) -> int | None:
    """Return 1 (or 0) if `expr` is forced constant 1 (or 0) whenever `prim_rst == rst_active`."""
    if not expr or not prim_rst or not re.search(rf"\b{re.escape(prim_rst)}\b", expr):
        return None
    if "?" in expr or len(expr) > 200:
        return None
    toks = re.findall(r"[A-Za-z_][A-Za-z0-9_]*(?:\[\d+\])?|[~&|^()]", expr)
    if not toks:
        return None
    var_names = sorted({
        t for t in toks
        if t not in ("~", "&", "|", "^", "(", ")") and t != prim_rst
    })
    if len(var_names) > 4:
        return None

    def _eval(assign: dict[str, int]) -> int | None:
        pos = 0

        def _parse_or() -> int:
            nonlocal pos
            v = _parse_xor()
            while pos < len(toks) and toks[pos] == "|":
                pos += 1
                v = v | _parse_xor()
            return v

        def _parse_xor() -> int:
            nonlocal pos
            v = _parse_and()
            while pos < len(toks) and toks[pos] == "^":
                pos += 1
                v = v ^ _parse_and()
            return v

        def _parse_and() -> int:
            nonlocal pos
            v = _parse_unary()
            while pos < len(toks) and toks[pos] == "&":
                pos += 1
                v = v & _parse_unary()
            return v

        def _parse_unary() -> int:
            nonlocal pos
            if pos < len(toks) and toks[pos] == "~":
                pos += 1
                return 1 - _parse_unary()
            if pos < len(toks) and toks[pos] == "(":
                pos += 1
                v = _parse_or()
                if pos >= len(toks) or toks[pos] != ")":
                    raise ValueError("unclosed paren")
                pos += 1
                return v
            if pos >= len(toks):
                raise ValueError("eof")
            tok = toks[pos]
            pos += 1
            if tok in assign:
                return assign[tok]
            raise ValueError(f"unknown {tok}")

        try:
            res = _parse_or()
            return res if pos == len(toks) else None
        except Exception:
            return None

    vals: set[int] = set()
    for mask in range(1 << len(var_names)):
        env = {prim_rst: int(rst_active)}
        for i, vn in enumerate(var_names):
            env[vn] = (mask >> i) & 1
        r = _eval(env)
        if r is None:
            return None
        vals.add(r)
        if len(vals) > 1:
            return None
    return next(iter(vals)) if len(vals) == 1 else None


def _analyze_semantic_security(
    iface: DesignInterface,
    summary: dict[str, Any] | None,
    folded_text: str,
) -> dict[str, Any]:
    """Run deterministic 0-token semantic security passes on lifted netlist summary & folded cones."""
    reset_audit: dict[str, Any] = {
        "primary_reset": iface.reset_port,
        "reset_active": iface.reset_active,
        "nonzero_reset_groups": [],
        "unreset_groups": [],
        "auxiliary_clear_controls": [],
    }
    symmetry_audit: dict[str, Any] = {
        "asymmetric_lock_banks": [],
        "cross_register_mux_anomalies": [],
    }
    fsm_audit: list[dict[str, Any]] = []

    blocks = _parse_folded_group_blocks(folded_text) if folded_text else {}

    if summary is not None:
        groups: list[dict[str, Any]] = list(summary.get("groups") or [])
        controls: list[dict[str, Any]] = list(summary.get("controls") or [])
        prim_rst = summary.get("reset_port") or iface.reset_port
        pi_names = {p.name for p in iface.ports if p.direction == "input"}
        other_ctrl_pis = {
            p.name for p in iface.ports
            if p.direction == "input" and p.name not in (iface.clock_port, prim_rst)
            and (p.width <= 16 or _SECURITY_TOKEN_RE.search(p.name))
        }

        # Precompute reset-polarity of shared reset controls (1=active-high on reset, 0=active-low on reset)
        rst_ctrl_pol: dict[str, int] = {}
        eff_rst_act = iface.reset_active if iface.reset_active is not None else 0
        if prim_rst:
            for cr in controls:
                expr = str(cr.get("predicate") or cr.get("expr") or "")
                pol = _reset_ctrl_polarity_on_active(expr, prim_rst, eff_rst_act)
                if pol is not None:
                    rst_ctrl_pol[cr["name"]] = pol

        # --- Pass 1: Reset, Soft-Reset & Auxiliary-Clear Audit ---
        for gs in groups:
            gname = gs["name"]
            w = int(gs.get("width", 1))
            rst_lit = str(gs.get("rst_lit", "none"))
            # 1a. Non-zero async reset values
            if rst_lit not in ("none", "0", "") and ("1" in rst_lit.split("'b")[-1] if "'b" in rst_lit else any(c in "123456789abcdefABCDEF" for c in rst_lit.split("'h")[-1])):
                is_all_ones = False
                if "'b" in rst_lit:
                    bits_s = rst_lit.split("'b", 1)[1]
                    is_all_ones = all(c == "1" for c in bits_s)
                elif "'h" in rst_lit:
                    try:
                        val = int(rst_lit.split("'h", 1)[1], 16)
                        is_all_ones = (val == ((1 << w) - 1))
                    except ValueError:
                        pass
                reset_audit["nonzero_reset_groups"].append({
                    "group": gname,
                    "width": w,
                    "rst_lit": rst_lit,
                    "all_ones": is_all_ones,
                    "in_pis": gs.get("in_pis", [])[:8],
                })
            # 1a-sync. Synchronous all-1s / non-zero reset via `rg_next[k] = cRst | (...)` (or `~cRst | (...)`)
            elif rst_lit == "none" and w >= 4 and rst_ctrl_pol:
                eqs = blocks.get(gname, [])
                matched_sync_set: str | None = None
                for cname, cpol in rst_ctrl_pol.items():
                    pat = (
                        rf"=\s*{re.escape(cname)}\s*\|\s*\("
                        if cpol == 1
                        else rf"=\s*~{re.escape(cname)}\s*\|\s*\("
                    )
                    if eqs and any(re.search(pat, e) for e in eqs[:16]):
                        matched_sync_set = cname
                        break
                if matched_sync_set is not None:
                    reset_audit["nonzero_reset_groups"].append({
                        "group": gname,
                        "width": w,
                        "rst_lit": f"sync_set_1_via_{matched_sync_set}",
                        "all_ones": True,
                        "in_pis": gs.get("in_pis", [])[:8],
                    })
            # 1b. Unreset multi-bit register groups (neither async reset nor sync reset via prim_rst)
            if rst_lit == "none" and w >= 4:
                in_pis = set(gs.get("in_pis") or [])
                has_sync_rst = bool(prim_rst and prim_rst in in_pis)
                if not has_sync_rst:
                    # Also check if any shared control used by this group mentions prim_rst
                    for cr in controls:
                        if gname in (cr.get("used_by_groups") or []):
                            expr = f"{cr.get('predicate') or ''} {cr.get('expr') or ''}"
                            if prim_rst and re.search(rf"\b{re.escape(prim_rst)}\b", expr):
                                has_sync_rst = True
                                break
                if not has_sync_rst:
                    reset_audit["unreset_groups"].append({
                        "group": gname,
                        "width": w,
                        "kind_hint": gs.get("kind_hint"),
                        "in_pis": sorted(in_pis)[:8],
                    })

        # 1c. Auxiliary clear/unlock pins combined with reset (both sync controls AND derived async resets)
        for rst_pis in iface.derived_async_reset_pis:
            aux_pins = sorted(
                pn for pn in rst_pis
                if pn != prim_rst and pn != iface.clock_port
            )
            if aux_pins:
                reset_audit["auxiliary_clear_controls"].append({
                    "control": "derived_async_reset",
                    "fanout": iface.n_ffs,
                    "expr": " & ".join(rst_pis),
                    "aux_pins": aux_pins,
                    "used_by_groups": [],
                })
        for cr in controls:
            expr = str(cr.get("predicate") or cr.get("expr") or "")
            if prim_rst and re.search(rf"\b{re.escape(prim_rst)}\b", expr):
                aux_pins = sorted(
                    pn for pn in other_ctrl_pis
                    if re.search(rf"\b{re.escape(pn)}\b", expr)
                )
                if aux_pins:
                    reset_audit["auxiliary_clear_controls"].append({
                        "control": cr["name"],
                        "fanout": cr.get("fanout", 0),
                        "expr": expr[:140],
                        "aux_pins": aux_pins,
                        "used_by_groups": (cr.get("used_by_groups") or [])[:12],
                    })

        # --- Pass 2: Register-Bank Guard-Symmetry & Cross-Register Hold Audit ---
        # Map each group -> set of specific indexed security/lock PI bits referenced in its folded equations or controls
        idx_bit_re = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:\[\d+\])?)")
        ctrl_by_name = {cr["name"]: str(cr.get("predicate") or cr.get("expr") or "") for cr in controls}
        group_guard_sigs: dict[str, set[str]] = {}
        for gs in groups:
            gname = gs["name"]
            eqs = " ".join(blocks.get(gname, [])[:40])
            # Expand any cK control references in equations
            for cname, cexpr in ctrl_by_name.items():
                if re.search(rf"\b{re.escape(cname)}\b", eqs) or gname in (
                    next((c.get("used_by_groups") or [] for c in controls if c["name"] == cname), [])
                ):
                    eqs += " " + cexpr
            guards: set[str] = set()
            for tok in idx_bit_re.findall(eqs):
                base = tok.split("[", 1)[0]
                if base in other_ctrl_pis and _LOCK_GUARD_RE.search(base):
                    guards.add(tok)
            group_guard_sigs[gname] = guards

        # Cluster sibling multi-bit registers (width >= 8, sharing the same wide non-lock data PIs)
        wide_pis = {
            p.name for p in iface.ports
            if p.direction == "input" and p.width >= 8 and not _LOCK_GUARD_RE.search(p.name)
        }
        bank_clusters: dict[tuple[str, ...], list[dict[str, Any]]] = defaultdict(list)
        for gs in groups:
            w = int(gs.get("width", 1))
            if w < 8:
                continue
            shared_data = tuple(sorted(p for p in (gs.get("in_pis") or []) if p in wide_pis))
            if not shared_data:
                continue
            bank_clusters[shared_data].append(gs)

        for data_pis, raw_members in sorted(bank_clusters.items(), key=lambda kv: -len(kv[1])):
            # Exclude small async-reset address/protocol latches (<=8b) from >=16b data-register banks
            has_wide = any(int(m["width"]) >= 16 for m in raw_members)
            members = [
                m for m in raw_members
                if not (has_wide and int(m["width"]) <= 8 and str(m.get("rst_lit", "none")) != "none")
            ]
            if len(members) < 2:
                continue
            # 2a. Check for missing lock/guard bus (a security PI bus present on >=50% of siblings but absent on >=1 sibling)
            member_buses = {
                m["name"]: {tok.split("[", 1)[0] for tok in group_guard_sigs.get(m["name"], set())}
                for m in members
            }
            bus_counts = Counter(b for bs in member_buses.values() for b in bs)
            missing_bus_outliers: list[dict[str, Any]] = []
            for bus_name, cnt in bus_counts.items():
                if cnt >= max(2, (len(members) + 1) // 2) and cnt < len(members):
                    for m in members:
                        if bus_name not in member_buses[m["name"]]:
                            missing_bus_outliers.append({
                                "group": m["name"],
                                "width": int(m.get("width", 1)),
                                "guards": sorted(group_guard_sigs.get(m["name"], set())),
                                "missing_bus": bus_name,
                                "rst_lit": m.get("rst_lit"),
                            })
            if missing_bus_outliers:
                symmetry_audit["asymmetric_lock_banks"].append({
                    "kind": "missing_lock_bus",
                    "width": f"{min(int(m['width']) for m in members)}..{max(int(m['width']) for m in members)}",
                    "shared_data_pis": list(data_pis),
                    "n_members": len(members),
                    "majority_guards": sorted(b for b, c in bus_counts.items() if c >= max(2, (len(members) + 1) // 2)),
                    "majority_count": max(bus_counts.values()),
                    "outliers": missing_bus_outliers[:12],
                })

            # 2b. Check strict-majority bit-level guard symmetry (flags wrong lock-bit index e.g. reglk_ctrl_i[3] vs [1])
            sig_counts = Counter(tuple(sorted(group_guard_sigs.get(m["name"], set()))) for m in members)
            if len(sig_counts) > 1:
                majority_sig, maj_cnt = sig_counts.most_common(1)[0]
                if maj_cnt >= 2 and maj_cnt * 2 >= len(members):
                    outliers = []
                    for m in members:
                        msig = tuple(sorted(group_guard_sigs.get(m["name"], set())))
                        if msig != majority_sig:
                            outliers.append({
                                "group": m["name"],
                                "width": int(m.get("width", 1)),
                                "guards": list(msig),
                                "rst_lit": m.get("rst_lit"),
                                "out_groups": (m.get("out_groups") or [])[:6],
                            })
                    if outliers and len(outliers) < len(members):
                        symmetry_audit["asymmetric_lock_banks"].append({
                            "kind": "guard_bit_mismatch",
                            "width": f"{min(int(m['width']) for m in members)}..{max(int(m['width']) for m in members)}",
                            "shared_data_pis": list(data_pis),
                            "n_members": len(members),
                            "majority_guards": list(majority_sig),
                            "majority_count": maj_cnt,
                            "outliers": outliers[:12],
                        })

            # Cross-register mux check inside this sibling bank
            member_names = {m["name"] for m in members}
            for m in members:
                gn = m["name"]
                eqs_text = "\n".join(blocks.get(gn, [])[:32])
                if not eqs_text:
                    continue
                foreign = sorted(
                    other for other in member_names
                    if other != gn and re.search(rf"\b{re.escape(other)}\b", eqs_text)
                )
                if foreign:
                    self_refs = len(re.findall(rf"\b{re.escape(gn)}\b", eqs_text))
                    symmetry_audit["cross_register_mux_anomalies"].append({
                        "target_group": gn,
                        "width": int(m.get("width", 1)),
                        "foreign_sibling_groups": foreign[:6],
                        "self_ref_count": self_refs,
                        "sample_eq": (blocks.get(gn, [""])[0])[:140],
                    })

        # --- Pass 4: Compact FSM State-Transition Equations ---
        for gs in groups:
            w = int(gs.get("width", 1))
            if (gs.get("kind_hint") == "fsm_scc" or (w <= 4 and "fsm" in " ".join(gs.get("hints") or []).lower())) or (
                len(groups) <= 4 and w <= 4
            ):
                gn = gs["name"]
                eqs = blocks.get(gn, [])[:12]
                fsm_audit.append({
                    "group": gn,
                    "width": w,
                    "rst_lit": gs.get("rst_lit"),
                    "kind_hint": gs.get("kind_hint"),
                    "in_pis": (gs.get("in_pis") or [])[:10],
                    "equations": [e[:160] for e in eqs],
                })

    # --- Pass 3: Security-Port Cone Reachability & Non-Interference Map ---
    sec_pi_deps: dict[str, list[str]] = {}
    for p in iface.ports:
        if p.direction == "input" and p.name != iface.clock_port:
            if _SECURITY_TOKEN_RE.search(p.name) or p.width <= 8:
                sec_pi_deps[p.name] = iface.pi_to_po_deps.get(p.name, [])

    security_port_map = {
        "constant_outputs": iface.po_const_map,
        "security_pi_to_po_reachability": sec_pi_deps,
    }

    return {
        "note": "Structural observations only — NOT formal proofs. Verify invariants via audit_verify_invariant.",
        "reset_audit": reset_audit,
        "symmetry_audit": symmetry_audit,
        "security_port_map": security_port_map,
        "fsm_audit": fsm_audit[:10],
    }


def _render_security_markdown(
    iface: DesignInterface,
    sec: dict[str, Any],
    summary: dict[str, Any] | None,
    artifacts: dict[str, str | None],
) -> str:
    lines = [
        f"# NetX Semantic Security Audit Report (`{iface.top}`)",
        "",
        f"- **Kind**: `{'sequential' if iface.is_sequential else 'combinational'}` | "
        f"**Cells**: {iface.n_cells} ({iface.n_comb} comb, {iface.n_ffs} FFs) | "
        f"**Clock**: `{iface.clock_port}` | **Reset**: `{iface.reset_port}` (active `{iface.reset_active}`)",
    ]
    if summary:
        lines.append(
            f"- **Lifting**: {summary.get('raw_lines')} raw lines -> {summary.get('folded_lines')} folded lines "
            f"({summary.get('n_groups')} reg groups, {summary.get('n_shared_controls')} shared controls)"
        )
    art_parts = [f"`{k}`={v}" for k, v in artifacts.items() if v]
    if art_parts:
        lines.append("- **Artifacts**: " + ", ".join(art_parts))
    lines.append("")
    lines.append("> **Soundness Note**: All items below are deterministic structural observations. Confirm or refute every security invariant formally via `audit_verify_invariant` / `audit_verify_invariants`.")
    lines.append("")

    # Reset audit
    ra = sec["reset_audit"]
    lines.append("## 1. Reset, Soft-Reset & Auxiliary-Clear Audit")
    if ra["auxiliary_clear_controls"]:
        lines.append("### Auxiliary Clear/Unlock Pins Combined With Reset")
        for item in ra["auxiliary_clear_controls"][:10]:
            lines.append(
                f"- `{item['control']}` (fanout {item['fanout']}): `{item['expr']}` "
                f"| aux_pins={item['aux_pins']} | affects={item['used_by_groups'][:8]}"
            )
    if ra["nonzero_reset_groups"]:
        lines.append("### Non-Zero Reset Register Groups")
        for item in ra["nonzero_reset_groups"][:12]:
            tag = " **[ALL-ONES]**" if item["all_ones"] else ""
            lines.append(f"- `{item['group']}` ({item['width']}b): reset=`{item['rst_lit']}`{tag} | PIs={item['in_pis'][:5]}")
    if ra["unreset_groups"]:
        lines.append(f"### Unreset Multi-Bit Register Groups ({len(ra['unreset_groups'])} total)")
        for item in ra["unreset_groups"][:15]:
            lines.append(f"- `{item['group']}` ({item['width']}b, `{item['kind_hint']}`): NO async/sync `{ra['primary_reset']}` | PIs={item['in_pis'][:5]}")
        if len(ra["unreset_groups"]) > 15:
            lines.append(f"- *(+ {len(ra['unreset_groups']) - 15} more unreset groups)*")
    if not (ra["auxiliary_clear_controls"] or ra["nonzero_reset_groups"] or ra["unreset_groups"]):
        lines.append("- No reset-value, unreset-bank, or auxiliary-clear anomalies flagged.")
    lines.append("")

    # Symmetry audit
    sa = sec["symmetry_audit"]
    lines.append("## 2. Register-Bank Control-Symmetry & Hold-Mux Audit")
    if sa["asymmetric_lock_banks"]:
        for b in sa["asymmetric_lock_banks"][:8]:
            kind = b.get("kind", "asymmetry")
            lines.append(
                f"- **{b['width']}b bank** (`{kind}`, n={b['n_members']}, data PIs={b['shared_data_pis']}): "
                f"majority ({b['majority_count']}/{b['n_members']}) guards=`{b['majority_guards']}`"
            )
            for out in b["outliers"][:8]:
                mb = f" **[MISSING `{out['missing_bus']}`]**" if out.get("missing_bus") else ""
                lines.append(f"  - Outlier `{out['group']}` ({out.get('width', '?')}b){mb}: guards=`{out['guards']}` (rst=`{out['rst_lit']}`)")
    if sa["cross_register_mux_anomalies"]:
        lines.append("### Cross-Register Sibling References (Potential Lock/Hold Corruption)")
        for c in sa["cross_register_mux_anomalies"][:10]:
            lines.append(
                f"- `{c['target_group']}` ({c['width']}b) references sibling(s) `{c['foreign_sibling_groups']}` "
                f"(self_refs={c['self_ref_count']}): `{c['sample_eq']}`"
            )
    if not (sa["asymmetric_lock_banks"] or sa["cross_register_mux_anomalies"]):
        lines.append("- No sibling-bank guard asymmetry or cross-register mux anomalies flagged.")
    lines.append("")

    # Security port map
    spm = sec["security_port_map"]
    lines.append("## 3. Security-Port Cone Reachability & Constant-Output Map")
    if spm["constant_outputs"]:
        lines.append("- **Constant Outputs**: " + ", ".join(f"`{k} = {v}`" for k, v in spm["constant_outputs"].items()))
    for pi_name, pos in list(spm["security_pi_to_po_reachability"].items())[:24]:
        po_str = ", ".join(f"`{p}`" for p in pos[:10]) + (" ..." if len(pos) > 10 else "")
        lines.append(f"- PI `{pi_name}` -> {po_str or '(no PO reachable)'}")
    lines.append("")

    if sec["fsm_audit"]:
        lines.append("## 4. Small FSM / State-Transition Equations")
        for f in sec["fsm_audit"][:6]:
            lines.append(f"- `{f['group']}` ({f['width']}b, rst=`{f['rst_lit']}`, PIs={f['in_pis'][:6]}):")
            for eq in f["equations"][:4]:
                lines.append(f"  - `{eq}`")
        lines.append("")

    # Shared controls summary from dossier
    if summary and summary.get("controls"):
        lines.append("## 5. Top Shared Control Signals (from `netx.seq`)")
        for cr in summary["controls"][:16]:
            expr = cr.get("predicate") or (cr.get("expr") or "")[:95]
            lines.append(f"- `{cr['name']}` (fo={cr.get('fanout')}): `{expr}` -> {(cr.get('used_by_groups') or [])[:6]}")
        lines.append("")

    return "\n".join(lines)


@dataclass
class SemanticAuditSession:
    semantic_id: str
    path: str
    sha256: str
    iface: DesignInterface
    work_dir: str
    summary: dict[str, Any] | None
    security_findings: dict[str, Any]
    artifacts: dict[str, str | None]
    report_markdown: str


class SemanticAuditManager:
    """Thread-safe LRU cache for semantic security audit sessions."""

    def __init__(self, max_sessions: int = 8) -> None:
        self._lock = threading.Lock()
        self._max = max(1, int(max_sessions))
        self._sessions: OrderedDict[str, SemanticAuditSession] = OrderedDict()

    def get(self, semantic_id: str) -> SemanticAuditSession:
        with self._lock:
            sess = self._sessions.get(semantic_id)
            if sess is None:
                raise KeyError(f"Unknown semantic_id {semantic_id!r}; pass path=... or call audit_semantic_lift first.")
            self._sessions.move_to_end(semantic_id)
            return sess

    def open_or_lift(
        self,
        path: str,
        *,
        top: str | None = None,
        cells_path: str | None = None,
        run_wordlift: bool = True,
        out_dir: str | None = None,
        timeout_s: float = 60.0,
    ) -> SemanticAuditSession:
        p = Path(path).expanduser().resolve(strict=True)
        sha = hashlib.sha256(p.read_bytes()).hexdigest()
        sid = f"sem_{sha[:16]}"
        with self._lock:
            existing = self._sessions.get(sid)
            if existing is not None and existing.path == str(p) and Path(existing.work_dir).is_dir():
                self._sessions.move_to_end(sid)
                return existing

        iface = _extract_design_interface(p, top=top, cells_path=cells_path, timeout_s=min(timeout_s, 45.0))
        if out_dir:
            wdir = Path(out_dir).expanduser().resolve()
            wdir.mkdir(parents=True, exist_ok=True)
        else:
            wdir = Path(tempfile.mkdtemp(prefix=f"netx_sem_{sha[:8]}_"))

        summary: dict[str, Any] | None = None
        folded_text = ""
        artifacts: dict[str, str | None] = {
            "dossier_md": None,
            "folded_cones_v": None,
            "prelift_v": None,
            "arch_map_json": None,
        }

        if iface.is_sequential:
            seq_dir = wdir / "seq"
            seq_dir.mkdir(parents=True, exist_ok=True)
            dos = analyze_sequential_netlist(
                p,
                out_dir=seq_dir,
                top=iface.top,
                cells_path=cells_path,
                clock_port=iface.clock_port,
                reset_port=iface.reset_port,
                reset_active=iface.reset_active,
            )
            artifacts["dossier_md"] = dos.dossier_md_path
            artifacts["folded_cones_v"] = dos.folded_cones_path
            artifacts["arch_map_json"] = dos.arch_map_path
            if Path(dos.summary_json_path).is_file():
                summary = json.loads(Path(dos.summary_json_path).read_text(encoding="utf-8"))
            if Path(dos.folded_cones_path).is_file():
                folded_text = Path(dos.folded_cones_path).read_text(encoding="utf-8", errors="replace")

            # Run wordlift on small/medium sequential IPs (<= 1000 FFs) for ultra-clean word-level prelift.v
            if run_wordlift and iface.n_ffs <= 1000 and iface.clock_port:
                pre_v = wdir / "prelift.v"
                pre_sm = wdir / "prelift_state_map.json"
                try:
                    wl = wordlift_netlist(
                        p,
                        top=iface.top,
                        cand_top=iface.top,
                        out_v=pre_v,
                        out_state_map=pre_sm,
                        clock_port=iface.clock_port,
                        reset_port=iface.reset_port,
                        reset_active=iface.reset_active,
                        timeout_s=min(25.0, max(10.0, timeout_s * 0.4)),
                    )
                    if wl.ok and pre_v.is_file():
                        artifacts["prelift_v"] = str(pre_v)
                except Exception:
                    pass

        sec_findings = _analyze_semantic_security(iface, summary, folded_text)
        report_md = _render_security_markdown(iface, sec_findings, summary, artifacts)
        (wdir / "security_report.md").write_text(report_md, encoding="utf-8")

        sess = SemanticAuditSession(
            semantic_id=sid,
            path=str(p),
            sha256=sha,
            iface=iface,
            work_dir=str(wdir),
            summary=summary,
            security_findings=sec_findings,
            artifacts=artifacts,
            report_markdown=report_md,
        )
        with self._lock:
            self._sessions[sid] = sess
            self._sessions.move_to_end(sid)
            while len(self._sessions) > self._max:
                _, victim = self._sessions.popitem(last=False)
                if not out_dir and Path(victim.work_dir).name.startswith("netx_sem_"):
                    shutil.rmtree(victim.work_dir, ignore_errors=True)
        return sess


# =============================================================================
# Formal Multi-Cycle Invariant Prover & Self-Verified Witness Replay
# =============================================================================

def _format_port_decl(p: PortInfo, direction: str) -> str:
    rng = f"[{p.width - 1}:0] " if p.width > 1 else ""
    return f"{direction} {rng}{p.name}"


def _build_wrapped_monitor(
    iface: DesignInterface,
    check_verilog: str,
    *,
    auto_reset: bool = True,
    clock_port: str | None = None,
    reset_port: str | None = None,
    reset_active: int | None = None,
) -> str:
    """Wrap concise inline Verilog assertion/assumption logic in a complete `module prop_check`."""
    clk = clock_port or iface.clock_port
    rst = reset_port if reset_port is not None else iface.reset_port
    rst_act = reset_active if reset_active is not None else iface.reset_active

    in_ports = [p for p in iface.ports if p.direction == "input"]
    out_ports = [p for p in iface.ports if p.direction == "output"]

    # If user wrote a bare boolean expression (no `assert` keyword), wrap as combinational/sequential assert
    body = check_verilog.strip()
    if "assert" not in body:
        if iface.is_sequential and clk:
            guard = "cyc >= 1" if (auto_reset and rst) else "1'b1"
            body = f"always @(posedge {clk}) begin\n  if ({guard}) assert({body});\nend"
        else:
            body = f"always @(*) begin\n  assert({body});\nend"

    header_ports = ", ".join(_format_port_decl(p, "input") for p in in_ports)
    wire_decls = "\n".join(
        f"  wire {'[' + str(p.width - 1) + ':0] ' if p.width > 1 else ''}{p.name};"
        for p in out_ports
    )
    conns = ", ".join(f".{p.name}({p.name})" for p in iface.ports)

    cyc_block = ""
    if iface.is_sequential and clk:
        rst_assume = ""
        if auto_reset and rst is not None and rst_act is not None:
            act_expr = rst if rst_act == 1 else f"!{rst}"
            inact_expr = f"!{rst}" if rst_act == 1 else rst
            rst_assume = (
                f"    if (cyc == 0) assume({act_expr});\n"
                f"    else assume({inact_expr});\n"
            )
        cyc_block = (
            f"  reg [7:0] cyc = 8'd0;\n"
            f"  always @(posedge {clk}) begin\n"
            f"    if (cyc < 8'd255) cyc <= cyc + 8'd1;\n"
            f"{rst_assume}"
            f"  end\n"
        )

    return (
        f"module prop_check(\n  {header_ports}\n);\n"
        f"{wire_decls}\n"
        f"  {iface.top} u_dut ({conns});\n"
        f"{cyc_block}\n"
        f"  // --- User Invariant Check ---\n"
        f"{body}\n"
        f"endmodule\n"
    )


def _parse_btor2_inputs(btor_text: str) -> list[tuple[int, str, int]]:
    """Return ordered list of `(btor_input_idx, port_name, width)` from BTOR2 file."""
    sort_w: dict[str, int] = {}
    inputs: list[tuple[int, str, int]] = []
    idx = 0
    for ln in btor_text.splitlines():
        parts = ln.strip().split()
        if len(parts) < 3:
            continue
        if parts[1] == "sort" and len(parts) >= 4 and parts[2] == "bitvec":
            sort_w[parts[0]] = int(parts[3])
        elif parts[1] == "input":
            w = sort_w.get(parts[2], 1)
            raw_name = parts[3] if len(parts) >= 4 else f"in_{idx}"
            # Yosys write_btor emits `$name` or `\name` or `name`
            clean_name = raw_name.lstrip("\\")
            inputs.append((idx, clean_name, w))
            idx += 1
    return inputs


def _parse_btormc_frames(btormc_out: str, btor_inputs: list[tuple[int, str, int]], dut_input_names: set[str]) -> list[dict[str, str]]:
    """Parse btormc witness output into cycle-indexed `{port_name: hex_str}` frames."""
    idx_to_meta = {idx: (name, w) for idx, name, w in btor_inputs}
    frames: dict[int, dict[str, str]] = defaultdict(dict)
    cur_k: int | None = None
    in_inputs = False

    for raw_ln in btormc_out.splitlines():
        ln = raw_ln.strip()
        if not ln or ln == "sat" or ln == ".":
            continue
        if ln.startswith("#"):
            in_inputs = False
            continue
        if ln.startswith("@"):
            try:
                cur_k = int(ln[1:].split()[0])
                in_inputs = True
            except ValueError:
                in_inputs = False
            continue
        if not in_inputs or cur_k is None:
            continue
        parts = ln.split()
        if len(parts) < 2:
            continue
        try:
            inp_idx = int(parts[0])
        except ValueError:
            continue
        bitstr = parts[1]
        meta = idx_to_meta.get(inp_idx)
        if meta is None:
            continue
        pname, w = meta
        # Map btormc input name back to DUT port name
        matched = pname if pname in dut_input_names else None
        if matched is None:
            base = pname.split(".")[-1]
            if base in dut_input_names:
                matched = base
            elif base.endswith("_in") and (base[:-3] + "_i") in dut_input_names:
                matched = base[:-3] + "_i"
        if matched is None:
            continue
        clean_bits = bitstr.replace("x", "0").replace("z", "0")
        try:
            val = int(clean_bits, 2)
        except ValueError:
            continue
        frames[cur_k][matched] = f"0x{val:x}"

    if not frames:
        return []
    max_k = max(frames.keys())
    return [frames.get(k, {}) for k in range(max_k + 1)]


def _parse_yosys_sat_cex(sat_out: str, dut_input_names: set[str], dut_output_names: set[str]) -> tuple[dict[str, str], dict[str, str]]:
    """Parse `yosys sat -show-inputs -show-outputs` counterexample table (including wide >32b ports with `--` Dec)."""
    inputs: dict[str, str] = {}
    outputs: dict[str, str] = {}
    row_re = re.compile(r"^\s*\\?([A-Za-z_][A-Za-z0-9_.$]*)\s+(?:\d+|--)\s+([0-9a-fA-FxzXZ]+|--)\s+([01xzXZ]+)")
    for ln in sat_out.splitlines():
        m = row_re.match(ln)
        if not m:
            continue
        raw_name, _hexv, binv = m.group(1), m.group(2), m.group(3)
        base = raw_name.split(".")[-1].lstrip("\\")
        clean_bits = binv.replace("x", "0").replace("z", "0")
        try:
            val = int(clean_bits, 2)
        except ValueError:
            continue
        hval = f"0x{val:x}"
        if base in dut_input_names:
            inputs[base] = hval
        elif base in dut_output_names:
            outputs[base] = hval
    return inputs, outputs


def _replay_witness_iverilog(
    dut_v: Path,
    iface: DesignInterface,
    input_frames: list[dict[str, str]],
    *,
    clock_port: str | None = None,
    timeout_s: float = 20.0,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Independently simulate `input_frames` on `dut_v` via `iverilog`/`vvp` (no VCD/FST!) to record exact outputs."""
    if not input_frames:
        return False, [], "empty_frames"
    in_ports = [p for p in iface.ports if p.direction == "input"]
    out_ports = [p for p in iface.ports if p.direction == "output"]
    clk = clock_port or iface.clock_port

    with tempfile.TemporaryDirectory(prefix="nx_replay_") as td:
        tb = Path(td) / "tb.v"
        sim = Path(td) / "sim.out"
        reg_decls = "\n".join(
            f"  reg {'[' + str(p.width - 1) + ':0] ' if p.width > 1 else ''}{p.name};"
            for p in in_ports
        )
        wire_decls = "\n".join(
            f"  wire {'[' + str(p.width - 1) + ':0] ' if p.width > 1 else ''}{p.name};"
            for p in out_ports
        )
        conns = ", ".join(f".{p.name}({p.name})" for p in iface.ports)

        disp_lines = []
        for p in out_ports:
            disp_lines.append(f'      $display("OUT %0d {p.name} %x", k, {p.name});')
        disp_block = "\n".join(disp_lines)

        step_lines = ["  integer k;", "  initial begin"]
        rst_name = iface.reset_port
        rst_act = iface.reset_active
        for p in in_ports:
            if rst_name and p.name == rst_name and rst_act == 0:
                step_lines.append(f"    {p.name} = {p.width}'h1;")
            else:
                step_lines.append(f"    {p.name} = {p.width}'h0;")
        step_lines.append("    #1;")
        for k, frame in enumerate(input_frames):
            step_lines.append(f"    k = {k};")
            for p in in_ports:
                if clk and p.name == clk:
                    continue
                val_hex = frame.get(p.name, "0x0")
                iv = int(val_hex, 16)
                step_lines.append(f"    {p.name} = {p.width}'h{iv:x};")
            step_lines.append("    #1;")
            step_lines.append(disp_block)
            if iface.is_sequential and clk:
                step_lines.append(f"    {clk} = 1'b1; #1; {clk} = 1'b0; #1;")
        step_lines.append("    $finish;")
        step_lines.append("  end")

        tb.write_text(
            f"`timescale 1ns/1ps\nmodule tb;\n{reg_decls}\n{wire_decls}\n"
            f"  {iface.top} u_dut ({conns});\n"
            + "\n".join(step_lines)
            + "\nendmodule\n",
            encoding="utf-8",
        )
        rc1, out1, err1, to1 = _run_guarded_solver(
            ["iverilog", "-g2012", "-o", str(sim), str(dut_v), str(tb)],
            timeout_s=timeout_s,
            mem_limit_mb=4096,
            cwd=td,
        )
        if to1 or rc1 != 0 or not sim.is_file():
            return False, [], f"iverilog_failed(rc={rc1}): {(err1 or out1)[-240:]}"
        rc2, out2, err2, to2 = _run_guarded_solver(
            ["vvp", str(sim)],
            timeout_s=timeout_s,
            mem_limit_mb=4096,
            cwd=td,
        )
        if to2 or rc2 != 0:
            return False, [], f"vvp_failed(rc={rc2}): {(err2 or out2)[-240:]}"

        out_by_k: dict[int, dict[str, str]] = defaultdict(dict)
        for ln in out2.splitlines():
            if not ln.startswith("OUT "):
                continue
            parts = ln.split()
            if len(parts) == 4:
                try:
                    ck = int(parts[1])
                    pname = parts[2]
                    hex_raw = parts[3].lower()
                    # Normalize hex (preserve x/z if any, otherwise canonical 0x...)
                    if any(ch in hex_raw for ch in ("x", "z")):
                        out_by_k[ck][pname] = f"0x{hex_raw}"
                    else:
                        out_by_k[ck][pname] = f"0x{int(hex_raw, 16):x}"
                except ValueError:
                    pass

        trace: list[dict[str, Any]] = []
        for k, inp_frame in enumerate(input_frames):
            # Include all non-clock inputs that are non-zero OR narrow (<= 32 bits) for clean readability,
            # while ALWAYS keeping every non-zero wide input bit-exact!
            clean_in = {}
            for p in in_ports:
                if clk and p.name == clk:
                    continue
                hv = inp_frame.get(p.name, "0x0")
                if hv != "0x0" or p.width <= 32:
                    clean_in[p.name] = hv
            clean_out = {}
            for p in out_ports:
                hv = out_by_k.get(k, {}).get(p.name, "0x0")
                if hv != "0x0" or p.width <= 64:
                    clean_out[p.name] = hv
            trace.append({"cycle": k, "inputs": clean_in, "outputs": clean_out})
        return True, trace, "ok"


def audit_verify_invariant(
    *,
    path: str | None = None,
    iface: DesignInterface | None = None,
    check_verilog: str | None = None,
    monitor_verilog: str | None = None,
    bmc_k: int = 10,
    auto_reset: bool = True,
    clock_port: str | None = None,
    reset_port: str | None = None,
    reset_active: int | None = None,
    top: str | None = None,
    cells_path: str | None = None,
    replay_witness: bool = True,
    timeout_s: float = 45.0,
) -> dict[str, Any]:
    """Formally check a Verilog security invariant (`check_verilog` or `monitor_verilog`) on a netlist.

    Returns:
      - `status`: `"HOLDS"` | `"VIOLATED"` | `"UNKNOWN"` | `"ERROR"`
      - `proof_kind`: `"exact_sat_unsat"` | `"bmc_unsat"` | `"yosys_static_unsat"` | `"sat_cex"` | `"bmc_cex"`
      - `witness_trace`: cycle-by-cycle top-level `{cycle, inputs, outputs}` (when `VIOLATED`)
      - `self_verified`: bool (True when independently replayed on `dut.v` via `iverilog`/`vvp`)
    """
    t0 = time.monotonic()
    if (check_verilog is None) == (monitor_verilog is None):
        return {
            "status": "ERROR",
            "reason": "Provide exactly one of check_verilog or monitor_verilog.",
            "elapsed_s": 0.0,
        }

    if iface is None:
        if not path:
            return {"status": "ERROR", "reason": "Provide path or semantic_id.", "elapsed_s": 0.0}
        iface = _extract_design_interface(path, top=top, cells_path=cells_path, timeout_s=min(timeout_s, 30.0))

    dut_v = Path(iface.path)
    if monitor_verilog is not None:
        mon_sv = monitor_verilog
        if "assert" not in mon_sv:
            return {
                "status": "ERROR",
                "reason": "no_assert_in_monitor: monitor_verilog must contain at least one assert(...).",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
    else:
        mon_sv = _build_wrapped_monitor(
            iface,
            check_verilog or "",
            auto_reset=auto_reset,
            clock_port=clock_port,
            reset_port=reset_port,
            reset_active=reset_active,
        )

    eff_k = max(1, min(int(bmc_k), 64))
    dut_in_names = {p.name for p in iface.ports if p.direction == "input"}
    dut_out_names = {p.name for p in iface.ports if p.direction == "output"}
    mem_mb = 6144 if iface.n_cells >= 8000 else 4096

    with tempfile.TemporaryDirectory(prefix="nx_verinv_") as td:
        mon_path = Path(td) / "monitor.sv"
        mon_path.write_text(mon_sv, encoding="utf-8")
        read_cells = f"read_verilog {Path(cells_path).expanduser().resolve()}\n" if cells_path else ""

        if not iface.is_sequential:
            ys = Path(td) / "sat.ys"
            ys.write_text(
                f"{read_cells}"
                f"read_verilog {dut_v}\n"
                f"read_verilog -sv -formal {mon_path}\n"
                f"hierarchy -check -top prop_check\n"
                f"proc; flatten; opt; techmap; opt; chformal -lower\n"
                f"sat -verify -prove-asserts -set-def-inputs -show-inputs -show-outputs prop_check\n",
                encoding="utf-8",
            )
            rc, out, err, timed_out = _run_guarded_solver(
                ["yosys", "-s", str(ys)], timeout_s=timeout_s, mem_limit_mb=mem_mb, cwd=td
            )
            combined = out + "\n" + err
            if timed_out:
                return {"status": "UNKNOWN", "reason": f"yosys_sat_timeout({timeout_s}s)", "elapsed_s": round(time.monotonic() - t0, 3)}
            if "SUCCESS!" in combined:
                return {
                    "status": "HOLDS",
                    "proof_kind": "exact_sat_unsat",
                    "bound_k": 1,
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            if "FAIL!" in combined:
                inp_map, out_map = _parse_yosys_sat_cex(combined, dut_in_names, dut_out_names)
                self_verified = False
                trace = [{"cycle": 0, "inputs": inp_map, "outputs": out_map}]
                if replay_witness and inp_map and not cells_path:
                    ok, rtrace, _ = _replay_witness_iverilog(dut_v, iface, [inp_map], timeout_s=15.0)
                    if ok and rtrace:
                        self_verified = True
                        trace = rtrace
                return {
                    "status": "VIOLATED",
                    "proof_kind": "sat_cex",
                    "failing_cycle": 0,
                    "self_verified": self_verified,
                    "witness_trace": trace,
                    "elapsed_s": round(time.monotonic() - t0, 3),
                }
            return {
                "status": "ERROR",
                "reason": f"yosys_sat_failed(rc={rc}): {combined.strip()[-400:]}",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }

        # Sequential BMC path: Yosys -> BTOR2 -> btormc
        btor_path = Path(td) / "prop.btor2"
        ys = Path(td) / "bmc.ys"
        ys.write_text(
            f"{read_cells}"
            f"read_verilog {dut_v}\n"
            f"read_verilog -sv -formal {mon_path}\n"
            f"hierarchy -check -top prop_check\n"
            f"prep -top prop_check -flatten\n"
            f"async2sync\n"
            f"opt -fast\n"
            f"dffunmap\n"
            f"setundef -undriven -anyseq\n"
            f"write_btor -s {btor_path}\n",
            encoding="utf-8",
        )
        ys_to = min(max(10.0, timeout_s * 0.5), 60.0)
        rc, out, err, timed_out = _run_guarded_solver(
            ["yosys", "-q", "-s", str(ys)], timeout_s=ys_to, mem_limit_mb=mem_mb, cwd=td
        )
        if timed_out:
            return {"status": "UNKNOWN", "reason": f"yosys_btor_timeout({ys_to:.0f}s)", "elapsed_s": round(time.monotonic() - t0, 3)}
        if rc != 0 or not btor_path.is_file():
            return {
                "status": "ERROR",
                "reason": f"yosys_btor_failed(rc={rc}): {(err or out).strip()[-400:]}",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }

        btor_text = btor_path.read_text(encoding="utf-8", errors="replace")
        has_bad = any(
            len(ln.split()) >= 2 and ln.split()[1] == "bad"
            for ln in btor_text.splitlines()
        )
        if not has_bad:
            return {
                "status": "HOLDS",
                "proof_kind": "yosys_static_unsat",
                "bound_k": eff_k,
                "elapsed_s": round(time.monotonic() - t0, 3),
            }

        rem_to = max(5.0, timeout_s - (time.monotonic() - t0))
        rc2, out2, err2, to2 = _run_guarded_solver(
            [os.environ.get("NETX_BTORMC", "btormc"), "--kmax", str(eff_k), str(btor_path)],
            timeout_s=rem_to,
            mem_limit_mb=mem_mb,
            cwd=td,
        )
        if to2:
            return {
                "status": "UNKNOWN",
                "reason": f"btormc_timeout(kmax={eff_k}, {rem_to:.0f}s)",
                "bound_k": eff_k,
                "elapsed_s": round(time.monotonic() - t0, 3),
            }
        if rc2 != 0:
            return {
                "status": "ERROR",
                "reason": f"btormc_failed(rc={rc2}): {(err2 or out2).strip()[-300:]}",
                "elapsed_s": round(time.monotonic() - t0, 3),
            }

        comb2 = out2 + "\n" + err2
        if re.search(r"(?m)^sat\s*$", comb2):
            btor_inputs = _parse_btor2_inputs(btor_text)
            raw_frames = _parse_btormc_frames(out2, btor_inputs, dut_in_names)
            m_step = re.search(r"bad state properties at bound k = (\d+)", comb2)
            fail_k = int(m_step.group(1)) if m_step else max(0, len(raw_frames) - 1)
            self_verified = False
            trace: list[dict[str, Any]] = [
                {"cycle": k, "inputs": fr, "outputs": {}} for k, fr in enumerate(raw_frames)
            ]
            if replay_witness and raw_frames and not cells_path:
                ok, rtrace, _ = _replay_witness_iverilog(
                    dut_v, iface, raw_frames, clock_port=clock_port, timeout_s=20.0
                )
                if ok and rtrace:
                    self_verified = True
                    trace = rtrace
            return {
                "status": "VIOLATED",
                "proof_kind": "bmc_cex",
                "failing_cycle": fail_k,
                "bound_k": eff_k,
                "self_verified": self_verified,
                "witness_trace": trace,
                "elapsed_s": round(time.monotonic() - t0, 3),
            }

        return {
            "status": "HOLDS",
            "proof_kind": "bmc_unsat",
            "bound_k": eff_k,
            "elapsed_s": round(time.monotonic() - t0, 3),
        }


def audit_verify_invariants_batch(
    *,
    path: str | None = None,
    iface: DesignInterface | None = None,
    checks: list[dict[str, Any]],
    top: str | None = None,
    cells_path: str | None = None,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Run 1–8 formal invariant checks in a single call (bounded <=2 parallel workers)."""
    t0 = time.monotonic()
    if not checks or len(checks) > 8:
        raise ValueError("checks must contain 1 to 8 invariant items")
    if iface is None:
        if not path:
            raise ValueError("Provide path or semantic_id")
        iface = _extract_design_interface(path, top=top, cells_path=cells_path, timeout_s=min(timeout_s, 30.0))

    per_item_to = max(10.0, min(60.0, float(timeout_s)))

    def _run_item(idx: int, item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        cid = str(item.get("id") or f"INV_{idx + 1}")
        res = audit_verify_invariant(
            iface=iface,
            check_verilog=item.get("check_verilog"),
            monitor_verilog=item.get("monitor_verilog"),
            bmc_k=int(item.get("bmc_k", 10)),
            auto_reset=bool(item.get("auto_reset", True)),
            clock_port=item.get("clock_port"),
            reset_port=item.get("reset_port"),
            reset_active=item.get("reset_active"),
            cells_path=cells_path,
            replay_witness=bool(item.get("replay_witness", True)),
            timeout_s=float(item.get("timeout_s", per_item_to)),
        )
        res["id"] = cid
        return idx, res

    # Bounded concurrency <= 2 inside a batch so host solver cap <= 4 is never exceeded
    max_w = 1 if (len(checks) == 1 or iface.n_cells >= 15000) else 2
    results: list[dict[str, Any] | None] = [None] * len(checks)
    if max_w == 1:
        for i, item in enumerate(checks):
            _, r = _run_item(i, item)
            results[i] = r
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as ex:
            futs = [ex.submit(_run_item, i, item) for i, item in enumerate(checks)]
            for f in concurrent.futures.as_completed(futs):
                i, r = f.result()
                results[i] = r

    final = [r for r in results if r is not None]
    violated = [r["id"] for r in final if r.get("status") == "VIOLATED"]
    holding = [r["id"] for r in final if r.get("status") == "HOLDS"]
    unresolved = [r["id"] for r in final if r.get("status") not in ("VIOLATED", "HOLDS")]
    return {
        "top": iface.top,
        "n_checked": len(final),
        "violated_invariants": violated,
        "holding_invariants": holding,
        "unresolved_invariants": unresolved,
        "results": final,
        "elapsed_s": round(time.monotonic() - t0, 3),
    }
