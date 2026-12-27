"""Certify exact closed combinational source pairs under NetX's Yosys semantics."""

from __future__ import annotations

from pathlib import Path
import tempfile
import time
from typing import Literal

from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES
from netx.domain.identity import canonical
from .plan import MAX_HEADER, automatic, has_algebra


def read_file(path: Path, limit: int) -> bytes:
    if not path.is_file() or path.stat().st_size > limit:
        raise ValueError(f"expected a regular file of at most {limit} bytes")
    with path.open("rb") as f:
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input grew past size limit")
    return data


def run(
    action: Literal["describe", "prove", "check"],
    original: Path,
    candidate: Path,
    certificate: Path | None = None,
    *,
    top: str = "top",
    candidate_top: str = "top",
    plan: list[dict] | None = None,
    direct: bool = False,
    timeout: float = 60,
) -> dict:
    """Only a complete Lean replay can return proved. All times share one deadline."""
    from .certificate import publish, replay, verify
    from .frontend import confirm_witness, lower
    from .process import Budget, health

    started = time.monotonic()
    stage = "inputs"
    result: dict = {"status": "unknown", "scope": "closed-two-state-combinational-all-outputs"}
    try:
        budget = Budget(timeout)
        health(Path(tempfile.gettempdir()))
        if action not in ("describe", "prove", "check"):
            raise ValueError("expected describe, prove or check")
        if (plan is not None or direct) and (action != "prove" or (direct and plan is not None)):
            raise ValueError("only prove accepts either plan or direct")
        if action != "describe" and certificate is None:
            raise ValueError("missing certificate path")
        if action == "prove" and certificate is not None:
            health(certificate.parent)
            if certificate.exists():
                raise ValueError("certificate path already exists")
        if action == "check" and certificate is not None and not certificate.is_file():
            raise ValueError("expected a regular certificate file")
        gold = read_file(original, 128 << 20)
        rtl = read_file(candidate, MAX_RTL_SOURCE_BYTES)
        with tempfile.TemporaryDirectory(prefix="netx-tcb-") as tmp:
            work = Path(tmp).resolve()
            stage = "lower"
            problem = lower(gold, rtl, top, candidate_top, work, budget)
            result.update(
                binding=problem.binding,
                output_bits=len(problem.outputs),
                gates=len(problem.gates),
                lower_s=time.monotonic() - started,
            )
            if action == "describe":
                return dict(result, **problem.describe(), status="described")
            assert certificate is not None
            if action == "prove":
                from .search import generate

                stage = "generate"
                start = time.monotonic()
                # The searcher gets its own data. Only the locked problem reaches verify.
                proposal = problem.search_copy()
                if plan is None and not direct:
                    from .algebra import propose

                    plan = propose(proposal, budget)
                    if plan is None or len(canonical(plan)) > MAX_HEADER - 8192:
                        plan = automatic(proposal)
                if plan is None:
                    plan = [{"outputs": list(problem.outputs)}]
                failure = generate(proposal, plan, work, budget)
                result["generate_s"] = time.monotonic() - start
                if failure is not None:
                    return {**result, **confirm_witness(problem, failure[1], failure[0])}
                stage = "verify"
                start = time.monotonic()
                count = verify(problem, plan, work, budget)
                combined = has_algebra(plan)
            else:
                stage = "replay"
                start = time.monotonic()
                count, combined = replay(certificate, problem, work, budget)
            method = "checkCombined_sound" if combined else "checkRecovery_sound"
            result.update(queries=count, check_s=time.monotonic() - start)
            stage = "binding"
            if read_file(original, 128 << 20) != gold or read_file(candidate, MAX_RTL_SOURCE_BYTES) != rtl:
                raise ValueError("source changed during certification")
            budget.remaining()
            if action == "prove":
                stage = "publish"
                publish(certificate, problem, plan, work, count, budget)
        return dict(result, status="proved", method=f"Lean NetX.{method}")
    except (ValueError, OSError, RuntimeError, KeyError, IndexError, MemoryError, OverflowError) as exc:
        return dict(result, stage=stage, reason=f"{type(exc).__name__}: {exc}"[:1500])
