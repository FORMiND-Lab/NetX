"""Transitive intermediate RTL bridge & lossless reverse-delta chain verification.

Certifies untrusted `strategy.bridge` proposals (`Orig ≡ Bridge ≡ Cand` or multi-step
`Orig ≡ V_0 ≡ ... ≡ V_{k-1} ≡ Cand`) using the unified kernel, polynomial-pair fast
path, and optional Bitwuzla word-level SMT on compact RTL-to-RTL hops.

Soundness invariant: every intermediate RTL is validated and independently proved;
`refuted` is emitted ONLY if every earlier leg proved and the final leg refuted.
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import zlib

from netx.circuit.netlist import Netlist, Word
from netx.contracts.strategy import MAX_BRIDGE_STEPS
from .cache import VerifyStore
from .cec import YOSYS
from .elaborate import COMB_PROC, run_cancellable_cmd, run_yosys_verilog_with_fallback
from .kernel import adaptive_cec_prove, auto_poly_sca_prove, eps_prove_pair
from .rtl_text import lower_text, validate_text


MAX_BRIDGE_DELTA_ZLIB_BYTES = 16_000_000
MAX_BRIDGE_TOTAL_RTL_BYTES = 32_000_000


def encode_reverse_delta_chain(intermediates: list[str], final_verilog: str) -> dict:
    """Encode an ordered intermediate bridge chain `[V_0, ..., V_{k-1}]` backwards from `final_verilog`."""
    if not intermediates or len(intermediates) > MAX_BRIDGE_STEPS:
        raise ValueError(f"bridge chain requires 1..{MAX_BRIDGE_STEPS} intermediate RTLs")
    full = list(intermediates) + [final_verilog]
    deltas: list[list] = []
    for i in range(len(full) - 1, 0, -1):
        a = full[i].splitlines(keepends=True)
        b = full[i - 1].splitlines(keepends=True)
        ops = []
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
            if tag == "equal":
                continue
            if tag == "delete":
                ops.append(["d", i1, i2])
            elif tag == "insert":
                ops.append(["i", i1, "".join(b[j1:j2])])
            elif tag == "replace":
                ops.append(["r", i1, i2, "".join(b[j1:j2])])
        deltas.append(ops)
    raw = json.dumps(deltas, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.b64encode(zlib.compress(raw, level=9)).decode("ascii")
    return {"reverse_deltas_b64": b64, "steps": len(intermediates)}


def decode_reverse_delta_chain(
    b64_payload: str, final_verilog: str, *, expected_steps: int | None = None
) -> list[str]:
    """Safely reconstruct `[V_0, ..., V_{k-1}]` backwards from `final_verilog` with strict zip-bomb bounds."""
    if not isinstance(b64_payload, str) or not 1 <= len(b64_payload) <= 950_000:
        raise ValueError("invalid reverse_deltas_b64 payload size")
    try:
        comp = base64.b64decode(b64_payload.encode("ascii"), validate=True)
        decomp = zlib.decompressobj()
        raw = decomp.decompress(comp, MAX_BRIDGE_DELTA_ZLIB_BYTES + 1)
        if len(raw) > MAX_BRIDGE_DELTA_ZLIB_BYTES or decomp.unconsumed_tail:
            raise ValueError("bridge delta payload exceeds decompressed size bound")
        deltas = json.loads(raw.decode("utf-8"))
    except (ValueError, zlib.error, UnicodeDecodeError) as exc:
        raise ValueError(f"invalid bridge delta encoding: {exc}") from exc
    if not isinstance(deltas, list) or not 1 <= len(deltas) <= MAX_BRIDGE_STEPS:
        raise ValueError(f"bridge delta chain must have 1..{MAX_BRIDGE_STEPS} steps")
    if expected_steps is not None and len(deltas) != expected_steps:
        raise ValueError(f"bridge steps mismatch: declared {expected_steps}, decoded {len(deltas)}")

    reconstructed_rev: list[str] = []
    cur = final_verilog
    total_bytes = 0
    for step_idx, ops in enumerate(deltas):
        if not isinstance(ops, list):
            raise ValueError(f"bridge delta step {step_idx} must be a list")
        lines = cur.splitlines(keepends=True)
        out: list[str] = []
        pos = 0
        for op in ops:
            if not isinstance(op, list) or not op:
                raise ValueError("malformed bridge delta opcode")
            kind = op[0]
            if kind == "d" and len(op) == 3 and isinstance(op[1], int) and isinstance(op[2], int):
                i1, i2 = op[1], op[2]
                if i1 < pos or i2 < i1 or i2 > len(lines):
                    raise ValueError("bridge delete indices out of range")
                out.extend(lines[pos:i1])
                pos = i2
            elif kind == "i" and len(op) == 3 and isinstance(op[1], int) and isinstance(op[2], str):
                i1 = op[1]
                if i1 < pos or i1 > len(lines):
                    raise ValueError("bridge insert index out of range")
                out.extend(lines[pos:i1])
                out.append(op[2])
                pos = i1
            elif kind == "r" and len(op) == 4 and isinstance(op[1], int) and isinstance(op[2], int) and isinstance(op[3], str):
                i1, i2 = op[1], op[2]
                if i1 < pos or i2 < i1 or i2 > len(lines):
                    raise ValueError("bridge replace indices out of range")
                out.extend(lines[pos:i1])
                out.append(op[3])
                pos = i2
            else:
                raise ValueError("unsupported bridge delta opcode")
        out.extend(lines[pos:])
        cur = "".join(out)
        validate_text(cur)
        total_bytes += len(cur.encode("utf-8"))
        if total_bytes > MAX_BRIDGE_TOTAL_RTL_BYTES:
            raise ValueError("reconstructed bridge chain exceeds total size bound")
        reconstructed_rev.append(cur)
    reconstructed_rev.reverse()
    return reconstructed_rev


def bitwuzla_rtl_equiv(
    rtl_a: str, rtl_b: str, in_words: list[Word], out_words: list[Word], timeout: float, *, top: str = "top"
) -> dict:
    """Optional word-level Bitwuzla SMT equivalence check for compact closed RTL-to-RTL bridges."""
    from netx.application.toolchain import toolchain_dir
    bw = os.environ.get("NETX_BITWUZLA") or shutil.which("bitwuzla")
    if not bw:
        for cand_bw in (
            toolchain_dir() / "bin" / "bitwuzla",
            Path.home() / ".local" / "bin" / "bitwuzla",
            Path.home() / ".local" / "opt" / "oss-cad-suite" / "bin" / "bitwuzla",
            Path("/opt/oss-cad-suite/bin/bitwuzla"),
        ):
            if cand_bw.is_file():
                bw = str(cand_bw)
                break
    if bw is None or timeout <= 0.5:
        return {"status": "unknown", "reason": "bitwuzla unavailable"}
    started = time.monotonic()
    deadline = started + timeout
    with tempfile.TemporaryDirectory(prefix="netx-bw-bridge-") as td:
        root = Path(td)
        (root / "left.v").write_text(rtl_a)
        (root / "right.v").write_text(rtl_b)
        span = lambda n: f"[{n-1}:0] " if n > 1 else ""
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
        in_conn = ", ".join(f".{esc(w.name)}({esc(w.name)})" for w in in_words)
        l_conn = ", ".join(([in_conn] if in_conn else []) + l_outs)
        r_conn = ", ".join(([in_conn] if in_conn else []) + r_outs)
        miter = "\n".join([
            f"module __miter({', '.join(esc(w.name) for w in in_words)});",
            *decls, *out_wires,
            f"  m_left u_l({l_conn});",
            f"  m_right u_r({r_conn});",
            f"  wire diff = {' | '.join(diffs)};",
            "  always @* assert(!diff);",
            "endmodule",
        ])
        (root / "miter.v").write_text(miter)
        try:
            flag_hit, _rc, _out, _err = run_yosys_verilog_with_fallback(
                lambda fl: (
                    f"read_verilog {fl} left.v; hierarchy -check -top {top}; {COMB_PROC}; flatten; rename {top} m_left; "
                    "design -stash left; "
                    f"read_verilog {fl} right.v; hierarchy -check -top {top}; {COMB_PROC}; flatten; rename {top} m_right; "
                    "design -stash right; "
                    "design -copy-from left -as m_left m_left; design -copy-from right -as m_right m_right; "
                    "read_verilog -sv -formal miter.v; hierarchy -check -top __miter; proc; flatten; opt_clean; "
                    "write_smt2 -wires miter.smt2"
                ),
                root,
                min(timeout * 0.4, 8.0),
                flags=("-sv", ""),
            )
            if flag_hit is None or not (root / "miter.smt2").is_file():
                return {"status": "unknown", "reason": "yosys smt2 export failed"}
            smt_txt = (root / "miter.smt2").read_text()
            query = smt_txt + "\n(declare-const s0 |__miter_s|)\n(assert (not (|__miter_a| s0)))\n(check-sat)\n"
            (root / "query.smt2").write_text(query)
            left = deadline - time.monotonic()
            if left <= 0.1:
                return {"status": "unknown", "reason": "bitwuzla deadline"}
            outcome, _rc_b, stdout_b, _stderr_b = run_cancellable_cmd([bw, str(root / "query.smt2")], timeout=left)
            if outcome != "ok":
                return {"status": "unknown", "reason": "bitwuzla deadline", "seconds": round(time.monotonic() - started, 4)}
            ans = (stdout_b or "").strip().splitlines()
            verdict = ans[0].strip() if ans else ""
            if verdict == "unsat" and time.monotonic() < deadline:
                return {"status": "proved", "method": "bitwuzla-word-smt2", "seconds": round(time.monotonic() - started, 4)}
            if verdict == "sat":
                return {"status": "refuted", "method": "bitwuzla-word-smt2", "seconds": round(time.monotonic() - started, 4)}
        except (OSError, subprocess.SubprocessError):
            pass
    return {"status": "unknown", "reason": "bitwuzla undecided", "seconds": round(time.monotonic() - started, 4)}


def bridge_leg_count(strategy: dict | None, _depth: int = 0) -> int:
    """Count total equivalence legs in a (possibly nested or delta-chained) bridge strategy."""
    if not isinstance(strategy, dict) or "bridge" not in strategy or _depth >= 6:
        return 1
    br = strategy["bridge"]
    if isinstance(br, dict) and "reverse_deltas_b64" in br:
        steps = br.get("steps")
        if type(steps) is not int or steps < 1:
            steps = 2
        return min(MAX_BRIDGE_STEPS, steps) + bridge_leg_count(br.get("strategy"), _depth + 1)
    return 1 + bridge_leg_count(br.get("strategy") if isinstance(br, dict) else None, _depth + 1)


def execute_bridge_chain(
    orig: Netlist,
    cand: Netlist,
    cand_verilog: str,
    orig_aig: Path | None,
    cand_aig: Path | None,
    bridge: dict,
    timeout: float,
    execute_strategy_fn,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
) -> dict:
    """Independently certify an untrusted multi-step rewrite chain `Orig ≡ V_0 ≡ ... ≡ V_{k-1} ≡ Cand`."""
    started = time.monotonic()
    deadline = started + timeout
    try:
        intermediates = decode_reverse_delta_chain(
            bridge["reverse_deltas_b64"],
            cand_verilog,
            expected_steps=bridge.get("steps"),
        )
    except ValueError as exc:
        return {
            "status": "unknown", "method": "transitive-rtl-bridge-chain",
            "reason": str(exc)[:400],
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
        }

    iface = lambda nl: {(w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words}
    orig_iface = iface(orig)
    n_legs = len(intermediates) + 1
    leg_reports: list[dict] = []

    with tempfile.TemporaryDirectory(prefix="netx-bridge-chain-") as td:
        root = Path(td)
        prev_nl = orig
        prev_aig = orig_aig
        prev_rtl = None

        for step_idx in range(n_legs):
            rem = deadline - time.monotonic()
            if rem <= 0.3:
                return {
                    "status": "unknown", "method": "transitive-rtl-bridge-chain",
                    "legs_total": n_legs, "legs_proved": len(leg_reports),
                    "legs": leg_reports, "reason": f"deadline before leg {step_idx}/{n_legs}",
                    "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                    "seconds": round(time.monotonic() - started, 4),
                }
            is_final = step_idx == len(intermediates)
            cur_rtl = cand_verilog if is_final else intermediates[step_idx]
            if is_final:
                cur_nl = cand
                cur_aig = cand_aig
            else:
                cur_aig = root / f"step_{step_idx}.aig"
                try:
                    cur_nl = lower_text(cur_rtl, cur_aig, min(rem * 0.5, 45.0))
                except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
                    return {
                        "status": "unknown", "method": "transitive-rtl-bridge-chain",
                        "legs_total": n_legs, "legs_proved": len(leg_reports),
                        "legs": leg_reports, "reason": f"bridge step {step_idx} lowering failed: {exc}"[:400],
                        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                        "seconds": round(time.monotonic() - started, 4),
                    }
                if iface(cur_nl) != orig_iface:
                    return {
                        "status": "unknown", "method": "transitive-rtl-bridge-chain",
                        "legs_total": n_legs, "legs_proved": len(leg_reports),
                        "legs": leg_reports, "reason": f"bridge step {step_idx} interface mismatch",
                        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                        "seconds": round(time.monotonic() - started, 4),
                    }

            rem = deadline - time.monotonic()
            rem_legs = n_legs - step_idx
            reserve_tail = max(0.0, (rem_legs - 1) * 2.0)
            leg_budget = max(0.5, min(rem - reserve_tail, max(120.0 if rem_legs > 1 else rem, (rem / rem_legs) * 3.0)))
            if leg_budget > rem:
                leg_budget = max(0.2, rem)

            t_leg = time.monotonic()
            if step_idx == 0 and bridge.get("strategy"):
                res = execute_strategy_fn(
                    orig, cur_nl, cur_rtl, orig_aig, cur_aig, bridge["strategy"],
                    leg_budget, legal=legal, store=store,
                )
            else:
                res = {}
                eps_leg = eps_prove_pair(
                    prev_nl, cur_nl,
                    max(0.1, min(leg_budget * 0.45, 15.0, deadline - time.monotonic())),
                    legal=legal,
                )
                if eps_leg.get("status") in ("proved", "refuted"):
                    res = eps_leg
                if res.get("status") not in ("proved", "refuted"):
                    if step_idx == 0 and len(cur_rtl) <= 32_000:
                        res = auto_poly_sca_prove(orig, cur_rtl, min(leg_budget * 0.25, 10.0)) or {}
                    elif prev_rtl is not None and not legal and len(prev_rtl) <= 64_000 and len(cur_rtl) <= 64_000:
                        from .polynomial_pair import matching_outputs
                        matched = matching_outputs(prev_rtl, cur_rtl, orig.in_words, orig.out_words, min(leg_budget * 0.25, 5.0))
                        if len(matched) == len(orig.out_words):
                            res = {"status": "proved", "method": "bridge-polynomial-pair"}
                if res.get("status") not in ("proved", "refuted"):
                    res = adaptive_cec_prove(
                        prev_nl, cur_nl, prev_aig, cur_aig,
                        max(0.2, min(leg_budget, deadline - time.monotonic())),
                        legal=legal, store=store, deadline_monotonic=deadline,
                    )

            row = {
                "leg": step_idx,
                "status": res.get("status", "unknown"),
                "method": res.get("method", "unknown"),
                "seconds": round(time.monotonic() - t_leg, 3),
            }
            leg_reports.append(row)
            if row["status"] != "proved":
                final_status = "refuted" if (is_final and row["status"] == "refuted") else "unknown"
                out_dict = {
                    "status": final_status,
                    "method": "transitive-rtl-bridge-chain",
                    "legs_total": n_legs,
                    "legs_proved": step_idx,
                    "legs": leg_reports,
                    "reason": f"bridge leg {step_idx}/{n_legs} {row['status']}",
                    "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                    "seconds": round(time.monotonic() - started, 4),
                }
                if final_status == "refuted" and res.get("counterexample"):
                    out_dict["counterexample"] = res["counterexample"]
                return out_dict

            prev_nl, prev_aig, prev_rtl = cur_nl, cur_aig, cur_rtl

    if time.monotonic() < deadline:
        return {
            "status": "proved",
            "method": "transitive-rtl-bridge-chain",
            "legs_total": n_legs,
            "legs_proved": n_legs,
            "legs": leg_reports,
            "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "transitive-rtl-bridge-chain"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
    return {
        "status": "unknown", "method": "transitive-rtl-bridge-chain",
        "legs_total": n_legs, "legs_proved": n_legs, "legs": leg_reports,
        "reason": "deadline",
        "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
        "seconds": round(time.monotonic() - started, 4),
    }


def execute_single_bridge(
    orig: Netlist,
    cand: Netlist,
    cand_verilog: str,
    orig_aig: Path | None,
    cand_aig: Path | None,
    strategy: dict,
    timeout: float,
    execute_strategy_fn,
    *,
    legal: dict[str, list[int]] | None = None,
    store: VerifyStore | None = None,
) -> dict:
    """Certify a single-hop intermediate RTL bridge `Orig ≡ Bridge ≡ Cand`."""
    started = time.monotonic()
    deadline = started + timeout
    bridge = strategy["bridge"]
    bridge_rtl = bridge["verilog"]
    n_legs = bridge_leg_count(strategy)
    with tempfile.TemporaryDirectory(prefix="netx-bridge-") as td:
        root = Path(td)
        br_aig = root / "bridge.aig"
        try:
            br_nl = lower_text(bridge_rtl, br_aig, min(timeout * 0.25, 45.0))
        except (OSError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
            return {
                "status": "unknown", "method": "transitive-rtl-bridge",
                "reason": f"bridge lowering failed: {exc}"[:400],
                "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            }
        iface = lambda nl: {(w.name, w.width, w.is_input) for w in nl.in_words + nl.out_words}
        if iface(br_nl) != iface(orig):
            return {
                "status": "unknown", "method": "transitive-rtl-bridge",
                "reason": "bridge interface does not match original ports",
                "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            }

        base_share = 0.75 if bridge.get("strategy") else 0.50
        left1 = (deadline - time.monotonic()) * max(base_share, (n_legs - 1) / max(1, n_legs))
        if bridge.get("strategy"):
            leg1 = execute_strategy_fn(
                orig, br_nl, bridge_rtl, orig_aig, br_aig, bridge["strategy"],
                max(0.5, left1), legal=legal, store=store,
            )
        else:
            leg1 = {}
            eps1 = eps_prove_pair(orig, br_nl, max(0.1, min(left1 * 0.45, 15.0)), legal=legal)
            if eps1.get("status") in ("proved", "refuted"):
                leg1 = eps1
            if leg1.get("status") not in ("proved", "refuted") and len(bridge_rtl) <= 32_000:
                leg1 = auto_poly_sca_prove(orig, bridge_rtl, min(left1 * 0.25, 10.0)) or {}
            if leg1.get("status") not in ("proved", "refuted"):
                leg1 = adaptive_cec_prove(orig, br_nl, orig_aig, br_aig, max(0.5, left1), legal=legal, store=store, cand_verilog=bridge_rtl)

        left2 = deadline - time.monotonic()
        if leg1.get("status") != "proved":
            left2 = min(left2, 15.0)
        leg2 = {"status": "unknown", "reason": "deadline"}
        if left2 > 0.4:
            leg2_deadline = time.monotonic() + left2
            from .polynomial_pair import matching_outputs
            matched = matching_outputs(bridge_rtl, cand_verilog, orig.in_words, orig.out_words, min(left2 * 0.25, 5.0)) if not legal else {}
            if len(matched) == len(orig.out_words):
                leg2 = {"status": "proved", "method": "bridge-polynomial-pair"}
            else:
                eps2 = eps_prove_pair(br_nl, cand, max(0.1, min(left2 * 0.45, 15.0)), legal=legal)
                if eps2.get("status") in ("proved", "refuted"):
                    leg2 = eps2
                if leg2.get("status") not in ("proved", "refuted") and not legal and len(bridge_rtl) <= 32_000 and len(cand_verilog) <= 32_000:
                    bw = bitwuzla_rtl_equiv(
                        bridge_rtl, cand_verilog, orig.in_words, orig.out_words,
                        min(left2 * 0.35, 10.0),
                    )
                    if bw["status"] in ("proved", "refuted"):
                        leg2 = bw
                if leg2.get("status") not in ("proved", "refuted") and (leg2_deadline - time.monotonic()) > 0.2:
                    leg2 = adaptive_cec_prove(br_nl, cand, br_aig, cand_aig, leg2_deadline - time.monotonic(), legal=legal, store=store, cand_verilog=cand_verilog)

        if leg1.get("status") == "proved" and leg2.get("status") == "proved" and time.monotonic() < deadline:
            return {
                "status": "proved",
                "method": "transitive-rtl-bridge",
                "bridge_sha256": hashlib.sha256(bridge_rtl.encode()).hexdigest(),
                "leg1_orig_vs_bridge": leg1,
                "leg2_bridge_vs_cand": leg2,
                "outputs": [{"po": w.name, "width": w.width, "status": "proved", "method": "transitive-rtl-bridge"} for w in orig.out_words],
                "seconds": round(time.monotonic() - started, 4),
            }
        if leg1.get("status") == "proved" and leg2.get("status") == "refuted":
            return {
                "status": "refuted",
                "method": "transitive-rtl-bridge",
                "counterexample": leg2.get("counterexample"),
                "leg1_orig_vs_bridge": leg1,
                "leg2_bridge_vs_cand": leg2,
                "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
                "seconds": round(time.monotonic() - started, 4),
            }
        return {
            "status": "unknown",
            "method": "transitive-rtl-bridge",
            "leg1_orig_vs_bridge": leg1,
            "leg2_bridge_vs_cand": leg2,
            "reason": f"bridge leg1={leg1.get('status')} leg2={leg2.get('status')}",
            "outputs": [{"po": w.name, "width": w.width, "status": "unknown"} for w in orig.out_words],
            "seconds": round(time.monotonic() - started, 4),
        }
