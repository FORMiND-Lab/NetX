"""Untrusted client proxy for NetX's process-isolated LCF proof kernel.

Runs ONLY inside the isolated child proof-script process (`NETX_LCF_SOCK`).
All formal checking (`bv`, `eval`, `math`), Yosys RTLIL elaboration, Z3 solving,
and certified fact storage live exclusively in the trusted parent NetX process.
`Fact` objects returned here are opaque handles to server-side kernel IDs; forging
or mutating a `Fact` in Python has zero effect on the parent kernel.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import socket
import sys
import traceback
import types
from typing import Any, Iterable


@dataclass(frozen=True)
class Fact:
    """Opaque handle referring to a kernel-certified fact in the parent NetX process."""

    id: str
    kind: str
    expr: str

    def __str__(self) -> str:
        return self.id


class ProofStepError(RuntimeError):
    """Raised by `k.bv` / `k.eval` / `k.math` when the trusted kernel rejects a step."""

    def __init__(
        self,
        op: str,
        reason: str,
        *,
        step_name: str | None = None,
        counterexample: dict[str, str] | None = None,
        expr: str | None = None,
    ) -> None:
        self.op = op
        self.reason = reason
        self.step_name = step_name
        self.counterexample = counterexample
        self.expr = expr
        cex_part = f" | counterexample={counterexample}" if counterexample else ""
        nm_part = f" [{step_name}]" if step_name else ""
        super().__init__(f"LCF {op}{nm_part} failed: {reason}{cex_part}")


def _norm_str_list(val: str | Iterable[str] | None) -> list[str] | None:
    if val is None:
        return None
    if isinstance(val, str):
        return [val]
    return [str(x) for x in val]


def _norm_using(val: Fact | str | Iterable[Fact | str] | None) -> list[str] | None:
    if val is None:
        return None
    if isinstance(val, (Fact, str)):
        return [str(val)]
    out: list[str] = []
    for item in val:
        if isinstance(item, (list, tuple)):
            for sub in item:
                out.append(str(sub))
        else:
            out.append(str(item))
    return out


class KernelClient:
    """RPC client speaking JSONL over a Unix domain socket to NetX's trusted LCF kernel."""

    def __init__(self, sock_path: str) -> None:
        self._sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._sock.connect(sock_path)
        self._rfile = self._sock.makefile("r", encoding="utf-8", buffering=1)
        self._wfile = self._sock.makefile("w", encoding="utf-8", buffering=1)
        self._certified_ids: list[str] = []

    def close(self) -> None:
        for obj in (self._wfile, self._rfile, self._sock):
            try:
                obj.close()
            except OSError:
                pass

    def _rpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        line = json.dumps(payload, ensure_ascii=False)
        self._wfile.write(line + "\n")
        self._wfile.flush()
        raw = self._rfile.readline()
        if not raw:
            raise RuntimeError("NetX LCF kernel closed connection unexpectedly")
        return json.loads(raw)

    # -- Read-only introspection --

    def ports(self) -> dict[str, Any]:
        """Return `{inputs, outputs, base_cells, cand_cells}` for the elaborated modules."""
        resp = self._rpc({"op": "ports"})
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", "ports query failed"))
        return resp["data"]

    def signals(
        self,
        side: str = "cand",
        pattern: str | None = None,
        *,
        limit: int = 200,
        include_internal: bool = False,
    ) -> list[dict[str, Any]]:
        """List elaborated Yosys Stage-1 signals (`name`, `local_name`, `width`, `kind`).

        Pass `pattern="@div*"` / `"@mul*"` to inspect cell operand/result pins.
        """
        resp = self._rpc({
            "op": "signals",
            "side": side,
            "pattern": pattern,
            "limit": int(limit),
            "include_internal": bool(include_internal),
        })
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", "signals query failed"))
        return resp["data"]

    def width(self, selector: str, *, side: str | None = None) -> int:
        """Return exact bitwidth of an elaborated signal (e.g. `base.out0`, `cand.x0`)."""
        resp = self._rpc({"op": "width", "selector": selector, "side": side})
        if not resp.get("ok"):
            raise RuntimeError(resp.get("error", "width query failed"))
        return int(resp["data"])

    def facts(self) -> list[str]:
        """Return list of certified fact handle IDs obtained in this session."""
        return list(self._certified_ids)

    # -- Definitions and signed annotations --

    def define(self, name: str, expr: str) -> str:
        """Define a signal alias or arithmetic macro inside the kernel (recorded for replay)."""
        resp = self._rpc({"op": "define", "name": name, "expr": expr})
        if not resp.get("ok"):
            raise ProofStepError("define", resp.get("error", "define failed"), step_name=name, expr=expr)
        return name

    alias = define

    def signed(self, signals: str | Iterable[str]) -> None:
        """Mark one or more signal names as two's-complement signed before use."""
        sigs = _norm_str_list(signals) or []
        resp = self._rpc({"op": "signed", "signals": sigs})
        if not resp.get("ok"):
            raise ProofStepError("signed", resp.get("error", "signed annotation failed"))

    # -- Three Trusted Inference Primitives (`bv`, `eval`, `math`) --

    def try_bv(
        self,
        expr: str,
        *,
        assume: str | Iterable[str] | None = None,
        cuts: str | Iterable[str] | None = None,
        side: str | None = None,
        name: str | None = None,
    ) -> tuple[Fact | None, dict[str, Any] | None]:
        """Check a bit-vector property on real Yosys RTLIL; returns `(Fact, None)` or `(None, err)`."""
        resp = self._rpc({
            "op": "bv",
            "expr": expr,
            "assume": _norm_str_list(assume),
            "cuts": _norm_str_list(cuts),
            "side": side,
            "name": name,
        })
        if resp.get("ok"):
            fid = str(resp["fact_id"])
            self._certified_ids.append(fid)
            return Fact(id=fid, kind="bv", expr=expr), None
        return None, {
            "op": "bv",
            "step_name": resp.get("step_name") or name,
            "reason": resp.get("error", "bv step failed"),
            "counterexample": resp.get("counterexample"),
            "expr": expr,
        }

    def bv(
        self,
        expr: str,
        *,
        assume: str | Iterable[str] | None = None,
        cuts: str | Iterable[str] | None = None,
        side: str | None = None,
        name: str | None = None,
    ) -> Fact:
        """Check a bit-vector property on real Yosys RTLIL; raises `ProofStepError` on failure."""
        fact, err = self.try_bv(expr, assume=assume, cuts=cuts, side=side, name=name)
        if fact is None:
            assert err is not None
            raise ProofStepError(
                "bv",
                err["reason"],
                step_name=err.get("step_name"),
                counterexample=err.get("counterexample"),
                expr=expr,
            )
        return fact

    @staticmethod
    def _unpack_eval_args(
        args: tuple[Any, ...],
        signal: str | None,
        lo: int | None,
        hi: int | None,
        expr: str | None,
        bounds: tuple[int, int] | list[int] | None,
    ) -> tuple[str, int, int, str]:
        """Support both `(signal, lo, hi, expr)` and `(expr, signal=..., range=(lo, hi))` forms."""
        if bounds is not None:
            if not isinstance(bounds, (tuple, list)) or len(bounds) != 2:
                raise ValueError("eval range must be a 2-tuple (lo, hi)")
            lo = int(bounds[0])
            hi = int(bounds[1])
        if len(args) == 4:
            return str(args[0]), int(args[1]), int(args[2]), str(args[3])
        if len(args) == 1 and expr is None and signal is not None and lo is not None and hi is not None:
            return str(signal), int(lo), int(hi), str(args[0])
        if len(args) == 0 and expr is not None and signal is not None and lo is not None and hi is not None:
            return str(signal), int(lo), int(hi), str(expr)
        raise TypeError(
            "eval expects (signal, lo, hi, expr, ...) or (expr, signal=..., range=(lo, hi), ...)"
        )

    def try_eval(
        self,
        *args: Any,
        signal: str | None = None,
        lo: int | None = None,
        hi: int | None = None,
        expr: str | None = None,
        side: str | None = None,
        name: str | None = None,
        **kwargs: Any,
    ) -> tuple[Fact | None, dict[str, Any] | None]:
        """Exhaustively evaluate real Yosys RTLIL over `lo <= signal <= hi` (<= 4096 values)."""
        bounds = kwargs.pop("range", None)
        if kwargs:
            raise TypeError(f"unexpected keyword arguments to try_eval: {sorted(kwargs)}")
        sig_s, lo_i, hi_i, expr_s = self._unpack_eval_args(args, signal, lo, hi, expr, bounds)
        resp = self._rpc({
            "op": "eval",
            "signal": sig_s,
            "lo": lo_i,
            "hi": hi_i,
            "expr": expr_s,
            "side": side,
            "name": name,
        })
        if resp.get("ok"):
            fid = str(resp["fact_id"])
            self._certified_ids.append(fid)
            return Fact(id=fid, kind="eval", expr=expr_s), None
        return None, {
            "op": "eval",
            "step_name": resp.get("step_name") or name,
            "reason": resp.get("error", "eval step failed"),
            "counterexample": resp.get("counterexample"),
            "expr": expr_s,
        }

    def eval(
        self,
        *args: Any,
        signal: str | None = None,
        lo: int | None = None,
        hi: int | None = None,
        expr: str | None = None,
        side: str | None = None,
        name: str | None = None,
        **kwargs: Any,
    ) -> Fact:
        """Exhaustively evaluate real Yosys RTLIL over `[lo, hi]`; raises `ProofStepError` on failure."""
        fact, err = self.try_eval(
            *args, signal=signal, lo=lo, hi=hi, expr=expr, side=side, name=name, **kwargs
        )
        if fact is None:
            assert err is not None
            raise ProofStepError(
                "eval",
                err["reason"],
                step_name=err.get("step_name"),
                counterexample=err.get("counterexample"),
                expr=err.get("expr") or "",
            )
        return fact

    def try_math(
        self,
        expr: str,
        *,
        using: Fact | str | Iterable[Fact | str] | None = None,
        assume: str | Iterable[str] | None = None,
        side: str | None = None,
        name: str | None = None,
    ) -> tuple[Fact | None, dict[str, Any] | None]:
        """Deduce an algebraic/inductive lemma in Z3 `QF_NRA` strictly from certified `using` facts."""
        resp = self._rpc({
            "op": "math",
            "expr": expr,
            "using": _norm_using(using),
            "assume": _norm_str_list(assume),
            "side": side,
            "name": name,
        })
        if resp.get("ok"):
            fid = str(resp["fact_id"])
            self._certified_ids.append(fid)
            return Fact(id=fid, kind="math", expr=expr), None
        return None, {
            "op": "math",
            "step_name": resp.get("step_name") or name,
            "reason": resp.get("error", "math step failed"),
            "counterexample": resp.get("counterexample"),
            "expr": expr,
        }

    def math(
        self,
        expr: str,
        *,
        using: Fact | str | Iterable[Fact | str] | None = None,
        assume: str | Iterable[str] | None = None,
        side: str | None = None,
        name: str | None = None,
    ) -> Fact:
        """Deduce a `QF_NRA` lemma from certified facts; raises `ProofStepError` on failure."""
        fact, err = self.try_math(expr, using=using, assume=assume, side=side, name=name)
        if fact is None:
            assert err is not None
            raise ProofStepError(
                "math",
                err["reason"],
                step_name=err.get("step_name"),
                counterexample=err.get("counterexample"),
                expr=expr,
            )
        return fact


def _install_alias_module(client: KernelClient) -> None:
    """Expose `import netx_lcf` / `from netx_lcf import k, kernel, Fact, ProofStepError`."""
    mod = types.ModuleType("netx_lcf")
    mod.k = client
    mod.kernel = client
    mod.Fact = Fact
    mod.ProofStepError = ProofStepError
    mod.KernelClient = KernelClient
    sys.modules["netx_lcf"] = mod


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        sys.stderr.write("usage: python -m netx.verify.lcf_client <script.py>\n")
        return 2
    sock_path = os.environ.get("NETX_LCF_SOCK", "").strip()
    if not sock_path:
        sys.stderr.write("NETX_LCF_SOCK is not set\n")
        return 2
    script_path = Path(argv[1])
    source = script_path.read_text(encoding="utf-8")
    client = KernelClient(sock_path)
    _install_alias_module(client)
    try:
        ns: dict[str, Any] = {
            "__name__": "__main__",
            "__file__": str(script_path),
            "k": client,
            "kernel": client,
            "Fact": Fact,
            "ProofStepError": ProofStepError,
        }
        code = compile(source, str(script_path), "exec")
        exec(code, ns)
        return 0
    except ProofStepError as exc:
        tb = traceback.format_exc()
        sys.stderr.write(tb)
        return 11
    except SystemExit as exc:
        code_val = exc.code
        return 0 if code_val in (None, 0) else 1
    except Exception:
        tb = traceback.format_exc()
        sys.stderr.write(tb)
        return 12
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
