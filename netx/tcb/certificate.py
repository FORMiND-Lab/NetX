"""Static certificate transport and independent replay. No solver or ledger dependency."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import BinaryIO

from netx.domain.identity import canonical
from .frontend import Problem
from .plan import MAX_HEADER, MAX_PROOF, compile_plan, has_algebra
from .process import Budget, health


def checker() -> str:
    configured = os.environ.get("NETX_LEAN_CHECKER")
    path = (
        Path(configured)
        if configured
        else (Path(__file__).resolve().parents[2] / "lean/.lake/build/bin/netx-check")
    )
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("build lean/ with lake build or set NETX_LEAN_CHECKER to the trusted executable")
    return str(path.resolve())


def prepare(problem: Problem, plan: list[dict], work: Path) -> int:
    steps, count = compile_plan(problem, plan)
    if has_algebra(plan):
        extra, multiples = plan[-1]["algebra"]
        (work / "extra.json").write_text(canonical(extra))
        (work / "multiples.json").write_text(canonical(multiples))
    (work / "circuit.json").write_text(canonical(problem.circuit()))
    (work / "plan.json").write_text(canonical(steps))
    return count


def verify(problem: Problem, plan: list[dict], work: Path, budget: Budget) -> int:
    count = prepare(problem, plan, work)
    _, output = budget.run([checker(), "check-algebra" if has_algebra(plan) else "check"], work)
    if output != f"VERIFIED {count}\n".encode():
        raise ValueError("missing Lean verification result")
    return count


def _copy(src: BinaryIO, dst: BinaryIO, size: int, budget: Budget) -> str:
    digest = hashlib.sha256()
    while size:
        budget.remaining()
        chunk = src.read(min(size, 1 << 20))
        if not chunk:
            raise ValueError("truncated LRAT")
        digest.update(chunk)
        dst.write(chunk)
        size -= len(chunk)
    return digest.hexdigest()


def publish(path: Path, problem: Problem, plan: list[dict], work: Path, count: int, budget: Budget) -> None:
    """Publish only a complete, checked bundle, without replacing any existing file."""
    health(path.parent)
    proofs = []
    for i in range(count):
        proof = work / f"{i}.lrat"
        sha = hashlib.sha256()
        with proof.open("rb") as src:
            while chunk := src.read(1 << 20):
                budget.remaining()
                sha.update(chunk)
        proofs.append([proof.stat().st_size, sha.hexdigest()])
    header = canonical(dict(binding=problem.binding, plan=plan, proofs=proofs)).encode()
    if len(header) > MAX_HEADER or sum(p[0] for p in proofs) > MAX_PROOF:
        raise ValueError("certificate exceeds size limit")
    with tempfile.NamedTemporaryFile(dir=path.parent) as tmp:
        tmp.write(header + b"\n")
        for i, (size, sha) in enumerate(proofs):
            with (work / f"{i}.lrat").open("rb") as src:
                if _copy(src, tmp, size, budget) != sha:
                    raise ValueError("proof changed during publication")
        tmp.flush()
        budget.remaining()
        os.link(tmp.name, path)


def replay(path: Path, problem: Problem, work: Path, budget: Budget) -> tuple[int, bool]:
    with path.open("rb") as src:
        header = src.readline(MAX_HEADER + 2)
        data = json.loads(header)
        if (
            type(data) is not dict
            or data.keys() != {"binding", "plan", "proofs"}
            or canonical(data).encode() + b"\n" != header
            or len(header) > MAX_HEADER + 1
            or canonical(data["binding"]) != canonical(problem.binding)
        ):
            raise ValueError("certificate header or source binding mismatch")
        plan = data["plan"]
        _, count = compile_plan(problem, plan)
        proofs = data["proofs"]
        if type(proofs) is not list or len(proofs) != count:
            raise ValueError("incomplete proof set")
        remaining = MAX_PROOF
        for i, record in enumerate(proofs):
            if (
                type(record) is not list
                or len(record) != 2
                or type(record[0]) is not int
                or not 0 < record[0] <= remaining
            ):
                raise ValueError("invalid proof length")
            size, sha = record
            remaining -= size
            with (work / f"{i}.lrat").open("xb") as dst:
                if _copy(src, dst, size, budget) != sha:
                    raise ValueError(f"LRAT checksum mismatch at leaf {i}")
        if src.read(1):
            raise ValueError("trailing certificate bytes")
    return verify(problem, plan, work, budget), has_algebra(plan)
