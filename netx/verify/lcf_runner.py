"""Process-isolated RPC supervisor for NetX's LCF Python proof kernel.

Architecture (Milner LCF + OS Process Isolation):
  1. The trusted `LemmaKernelSession` (Yosys RTLIL elaboration, Z3 solvers, private
     certified fact table, final output gate) lives strictly inside the NetX parent process.
  2. The untrusted user/LLM `proof_script` executes in a separate child Python process
     communicating ONLY via newline-delimited JSON RPC over a private Unix domain socket.
  3. The child cannot access, reflect on, monkey-patch, or forge any kernel fact, solver,
     or circuit object. Its OOM score is elevated (+800), its scratch `TMPDIR` is isolated
     and always deleted, and physical RSS / host MemAvailable / disk headroom are monitored.
  4. On success, the parent emits a pure static `strategy.proof` trace (`recorded_proof_strategy`)
     suitable for `witnesses.json` so independent `certify_proof` replay NEVER executes Python.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
import time
from typing import Any

from netx.application.process import kill_tree
from netx.contracts.strategy import validate_strategy
from .lemma_kernel import LemmaKernelSession, MAX_PROOF_EXPANDED_STEPS
from .resource_guard import (
    check_memory_guard,
    check_storage_guard,
    make_child_preexec,
    memory_snapshot,
)
from .word_smt import WordSmtUnsupported


MAX_PROOF_SCRIPT_BYTES = 256 * 1024
MAX_RPC_LINE_BYTES = 256 * 1024
MAX_CHILD_STDIO_BYTES = 1024 * 1024
MAX_CHILD_TMP_BYTES = 256 * 1024 * 1024
MAX_RECORDED_TRACE_BYTES = 750_000


def _child_rss_cap_bytes() -> int:
    """Generous RSS cap for the untrusted Python script process (Z3 runs in parent)."""
    snap = memory_snapshot()
    if snap is None:
        return 4 * 1024 * 1024 * 1024
    # Allow up to min(8 GiB, 25% of effective RAM) for the lightweight tactic script
    return max(1024 * 1024 * 1024, min(8 * 1024 * 1024 * 1024, int(snap.total_bytes * 0.25)))


def _dispatch_rpc(
    session: LemmaKernelSession,
    req: dict[str, Any],
    last_failure: dict[str, Any],
) -> dict[str, Any]:
    """Handle one validated JSON-RPC request strictly against the trusted kernel session."""
    if not isinstance(req, dict):
        return {"ok": False, "error": "RPC request must be a JSON object"}
    op = req.get("op")
    try:
        if op == "ping":
            return {"ok": True, "data": "pong"}
        if op == "ports":
            return {"ok": True, "data": session.ports_info()}
        if op == "signals":
            data = session.list_signals(
                str(req.get("side", "cand")),
                pattern=req.get("pattern"),
                limit=int(req.get("limit", 200)),
                include_internal=bool(req.get("include_internal", False)),
            )
            return {"ok": True, "data": data}
        if op == "width":
            sel = req.get("selector")
            if not isinstance(sel, str) or not sel.strip():
                return {"ok": False, "error": "width requires non-empty selector"}
            return {"ok": True, "data": session.signal_width(sel, side=req.get("side"))}
        if op == "define":
            nm = req.get("name")
            ex = req.get("expr")
            if not isinstance(nm, str) or not isinstance(ex, str):
                return {"ok": False, "error": "define requires string name and expr"}
            session.define(nm, ex)
            return {"ok": True}
        if op == "signed":
            sigs = req.get("signals")
            if not isinstance(sigs, list) or not all(isinstance(s, str) for s in sigs):
                return {"ok": False, "error": "signed requires list of signal name strings"}
            session.mark_signed(sigs)
            return {"ok": True}
        if op == "bv":
            expr = req.get("expr")
            if not isinstance(expr, str) or not 1 <= len(expr.strip()) <= 16384:
                return {"ok": False, "error": "bv requires non-empty expr (<=16384 chars)"}
            fid, err, cex = session.prove_bv(
                expr,
                assume=req.get("assume"),
                cuts=req.get("cuts"),
                side=req.get("side"),
                name=req.get("name"),
            )
            if fid is not None:
                return {"ok": True, "fact_id": fid}
            last_failure.clear()
            last_failure.update({
                "op": "bv",
                "step_name": req.get("name") or f"bv_{len(session.recorded_steps) + 1}",
                "reason": err or "bv step failed",
                "counterexample": cex,
                "expr": expr[:400],
            })
            return {"ok": False, "error": err or "bv step failed", "counterexample": cex, "step_name": last_failure["step_name"]}
        if op == "eval":
            sig = req.get("signal")
            lo = req.get("lo")
            hi = req.get("hi")
            expr = req.get("expr")
            if not isinstance(sig, str) or type(lo) is not int or type(hi) is not int or not isinstance(expr, str):
                return {"ok": False, "error": "eval requires (signal: str, lo: int, hi: int, expr: str)"}
            fid, err, cex = session.prove_eval(sig, lo, hi, expr, side=req.get("side"), name=req.get("name"))
            if fid is not None:
                return {"ok": True, "fact_id": fid}
            last_failure.clear()
            last_failure.update({
                "op": "eval",
                "step_name": req.get("name") or f"eval_{len(session.recorded_steps) + 1}",
                "reason": err or "eval step failed",
                "counterexample": cex,
                "expr": expr[:400],
            })
            return {"ok": False, "error": err or "eval step failed", "counterexample": cex, "step_name": last_failure["step_name"]}
        if op == "math":
            expr = req.get("expr")
            if not isinstance(expr, str) or not 1 <= len(expr.strip()) <= 16384:
                return {"ok": False, "error": "math requires non-empty expr (<=16384 chars)"}
            using = req.get("using")
            if using is not None and (not isinstance(using, list) or not all(isinstance(u, str) for u in using)):
                return {"ok": False, "error": "math.using must be a list of fact IDs"}
            fid, err, cex = session.prove_math(
                expr,
                using=using,
                assume=req.get("assume"),
                side=req.get("side"),
                name=req.get("name"),
            )
            if fid is not None:
                return {"ok": True, "fact_id": fid}
            last_failure.clear()
            last_failure.update({
                "op": "math",
                "step_name": req.get("name") or f"math_{len(session.recorded_steps) + 1}",
                "reason": err or "math step failed",
                "counterexample": cex,
                "expr": expr[:400],
            })
            return {"ok": False, "error": err or "math step failed", "counterexample": cex, "step_name": last_failure["step_name"]}
        return {"ok": False, "error": f"unsupported LCF RPC op: {op!r}"}
    except (WordSmtUnsupported, ValueError, TimeoutError, MemoryError) as exc:
        msg = str(exc)[:500]
        last_failure.clear()
        last_failure.update({
            "op": str(op),
            "step_name": req.get("name") or f"{op}_{len(session.recorded_steps) + 1}",
            "reason": msg,
            "counterexample": None,
        })
        return {"ok": False, "error": msg, "step_name": last_failure["step_name"]}


def execute_lcf_proof_script(
    baseline_verilog: str,
    candidate_verilog: str,
    proof_script: str,
    timeout: float,
    *,
    top: str = "top",
    legal: dict[str, list[int]] | None = None,
    max_steps: int = MAX_PROOF_EXPANDED_STEPS,
) -> dict[str, Any]:
    """Execute an untrusted LCF Python proof script in an isolated child process against NetX's kernel."""
    started = time.monotonic()
    deadline = started + timeout

    if not isinstance(proof_script, str) or not proof_script.strip():
        return {
            "status": "unknown",
            "method": "lcf-python-kernel",
            "reason": "proof_script must be a non-empty Python source string",
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }
    if len(proof_script.encode("utf-8")) > MAX_PROOF_SCRIPT_BYTES:
        return {
            "status": "unknown",
            "method": "lcf-python-kernel",
            "reason": f"proof_script exceeds {MAX_PROOF_SCRIPT_BYTES} byte limit",
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }

    mem_err = check_memory_guard()
    if mem_err:
        return {
            "status": "unknown",
            "method": "lcf-python-kernel",
            "reason": mem_err,
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }

    try:
        session = LemmaKernelSession(
            baseline_verilog,
            candidate_verilog,
            timeout,
            top=top,
            legal=legal,
            max_steps=max_steps,
        )
    except (OSError, ValueError, TimeoutError, WordSmtUnsupported, RuntimeError) as exc:
        return {
            "status": "unknown",
            "method": "lcf-python-kernel",
            "reason": f"kernel initialization failed: {exc}"[:400],
            "outputs": [],
            "seconds": round(time.monotonic() - started, 4),
        }

    if not session.interface_match:
        return session.finalize()

    out_unknown = [{"po": w.name, "width": w.width, "status": "unknown"} for w in session.out_words]

    # Isolate socket dir (0700, kernel-owned; always under /tmp to stay well below
    # Linux's 107-byte AF_UNIX sun_path limit even when worker TMPDIR is deeply nested)
    # and child TMPDIR (always cleaned in finally).
    sock_base = "/tmp" if (os.path.isdir("/tmp") and os.access("/tmp", os.W_OK)) else None
    with tempfile.TemporaryDirectory(prefix="nlcf-", dir=sock_base) as sock_td, \
         tempfile.TemporaryDirectory(prefix="netx-lcf-child-") as child_td:
        os.chmod(sock_td, 0o700)
        sock_path = Path(sock_td) / "k.sock"
        child_dir = Path(child_td)
        script_path = child_dir / "proof_script.py"
        script_path.write_text(proof_script, encoding="utf-8")
        os.chmod(script_path, 0o444)
        stdout_path = child_dir / "child.stdout"
        stderr_path = child_dir / "child.stderr"

        disk_err = check_storage_guard(child_dir)
        if disk_err:
            return {
                "status": "unknown",
                "method": "lcf-python-kernel",
                "reason": disk_err,
                "outputs": out_unknown,
                "seconds": round(time.monotonic() - started, 4),
            }

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        srv.listen(1)
        srv.setblocking(False)

        source_root = str(Path(__file__).resolve().parents[2])
        child_env = {
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": source_root,
            "TMPDIR": str(child_dir),
            "HOME": str(child_dir),
            "NETX_LCF_SOCK": str(sock_path),
            "PYTHONUNBUFFERED": "1",
        }
        preexec = make_child_preexec(
            oom_score_adj=800,
            max_file_bytes=MAX_CHILD_TMP_BYTES,
        ) if sys.platform == "linux" else None

        last_failure: dict[str, Any] = {}
        abort_reason: str | None = None
        child_rss_cap = _child_rss_cap_bytes()
        conn: socket.socket | None = None
        rx_buf = bytearray()

        with stdout_path.open("wb") as out_f, stderr_path.open("wb") as err_f:
            proc = subprocess.Popen(
                [sys.executable, "-m", "netx.verify.lcf_client", str(script_path)],
                cwd=str(child_dir),
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=out_f,
                stderr=err_f,
                start_new_session=True,
                preexec_fn=preexec,
            )
            try:
                last_guard = time.monotonic()
                while True:
                    now = time.monotonic()
                    if now >= deadline:
                        abort_reason = "LCF proof script deadline exceeded"
                        break
                    if now - last_guard >= 0.5:
                        last_guard = now
                        mem_err = check_memory_guard(proc.pid, extra_max_rss_bytes=child_rss_cap)
                        if mem_err:
                            abort_reason = mem_err
                            break
                        disk_err = check_storage_guard(
                            child_dir, call_dir=child_dir, max_dir_bytes=MAX_CHILD_TMP_BYTES
                        )
                        if disk_err:
                            abort_reason = disk_err
                            break
                        try:
                            if stdout_path.stat().st_size + stderr_path.stat().st_size > MAX_CHILD_STDIO_BYTES:
                                abort_reason = "LCF proof script stdout/stderr exceeded 1 MiB limit"
                                break
                        except OSError:
                            pass

                    watch = [conn] if conn is not None else [srv]
                    rlist, _, _ = select.select(watch, [], [], min(0.15, max(0.01, deadline - now)))
                    if rlist:
                        if conn is None:
                            conn, _ = srv.accept()
                            conn.setblocking(True)
                            conn.settimeout(0.2)
                        else:
                            try:
                                chunk = conn.recv(65536)
                            except socket.timeout:
                                chunk = b""
                            except OSError:
                                chunk = b""
                            if not chunk:
                                try:
                                    conn.close()
                                except OSError:
                                    pass
                                conn = None
                                if proc.poll() is not None:
                                    break
                                continue
                            rx_buf.extend(chunk)
                            if len(rx_buf) > MAX_RPC_LINE_BYTES:
                                abort_reason = "LCF RPC request exceeded 256 KiB limit"
                                break
                            while True:
                                nl = rx_buf.find(b"\n")
                                if nl < 0:
                                    break
                                raw_line = bytes(rx_buf[:nl])
                                del rx_buf[: nl + 1]
                                try:
                                    req = json.loads(raw_line.decode("utf-8"))
                                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                                    resp = {"ok": False, "error": f"malformed RPC JSON: {exc}"}
                                else:
                                    resp = _dispatch_rpc(session, req, last_failure)
                                try:
                                    conn.sendall((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
                                except OSError:
                                    break
                    else:
                        if proc.poll() is not None:
                            break
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except OSError:
                        pass
                try:
                    srv.close()
                except OSError:
                    pass
                kill_tree(proc)

        rc = proc.returncode
        stdout_tail = stdout_path.read_bytes()[-4000:].decode("utf-8", errors="replace").strip() if stdout_path.exists() else ""
        stderr_tail = stderr_path.read_bytes()[-4000:].decode("utf-8", errors="replace").strip() if stderr_path.exists() else ""

    if abort_reason is not None:
        resp_abort: dict[str, Any] = {
            "status": "unknown",
            "method": "lcf-python-kernel",
            "facts_certified": len(session.env.fact_order),
            "reason": abort_reason,
            "outputs": out_unknown,
            "seconds": round(time.monotonic() - started, 4),
        }
        if last_failure:
            resp_abort["failed_step"] = last_failure.get("step_name")
            if last_failure.get("counterexample"):
                resp_abort["counterexample"] = last_failure["counterexample"]
        if stdout_tail:
            resp_abort["script_stdout"] = stdout_tail[-1500:]
        if stderr_tail:
            resp_abort["script_stderr"] = stderr_tail[-2000:]
        return resp_abort

    # Final independent TCB gate: certify all primary outputs from kernel-private facts!
    final = session.finalize()
    if final["status"] == "proved":
        rec_strat = final.get("recorded_proof_strategy")
        if rec_strat is not None:
            try:
                validate_strategy(rec_strat)
                if len(json.dumps(rec_strat, ensure_ascii=False).encode("utf-8")) > MAX_RECORDED_TRACE_BYTES:
                    final.pop("recorded_proof_strategy", None)
            except ValueError:
                final.pop("recorded_proof_strategy", None)
        if stdout_tail:
            final["script_stdout"] = stdout_tail[-1000:]
        return final

    # Not proved: surface rich diagnostic feedback (exact failed step, Z3 CEX, Python traceback)
    if last_failure:
        final["failed_step"] = last_failure.get("step_name")
        if last_failure.get("reason"):
            final["reason"] = f"{last_failure['reason']} (at {last_failure.get('step_name')})"
        if last_failure.get("counterexample"):
            final["counterexample"] = last_failure["counterexample"]
    elif rc not in (0, None):
        final["reason"] = f"LCF proof script exited with code {rc}"
    if stdout_tail:
        final["script_stdout"] = stdout_tail[-1500:]
    if stderr_tail:
        final["script_stderr"] = stderr_tail[-2500:]
    return final
