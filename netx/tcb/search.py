"""Untrusted proof generation. A SAT status alone cannot decide either outcome."""

from __future__ import annotations

import os
from pathlib import Path
import shutil

from .certificate import checker, prepare
from .frontend import Problem
from .plan import MAX_PROOF, has_algebra
from .process import Budget


def generate(problem: Problem, plan: list[dict], work: Path, budget: Budget) -> tuple[int, bytes] | None:
    search = work / "search"
    search.mkdir()
    count = prepare(problem, plan, search)
    if not count:
        return None
    solver = os.environ.get("NETX_CADICAL") or shutil.which("cadical")
    pin = Path(__file__).resolve().parents[2] / "lean/lean-toolchain"
    if not solver and pin.is_file() and shutil.which("elan"):
        shutil.copyfile(pin, search / "lean-toolchain")
        _, path = budget.run(["elan", "which", "cadical"], search)
        solver = path.decode().strip()
    if not solver or not shutil.which(solver):
        raise ValueError("set NETX_CADICAL to a CaDiCaL executable with binary LRAT support")
    _, reply = budget.run([checker(), "emit-algebra" if has_algebra(plan) else "emit"], search)
    if reply != f"QUERIES {count}\n".encode():
        raise ValueError("unexpected Lean query count")
    remaining = MAX_PROOF
    for i in range(count):
        cnf = search / f"{i}.cnf"
        proof = search / f"{i}.lrat"
        try:
            code, out = budget.run(
                [solver, "-q", "--lrat", "--binary", cnf.name, proof.name], search, codes=(10, 20)
            )
        except TimeoutError as exc:
            raise TimeoutError(f"leaf {i} of {count}: {exc}") from exc
        cnf.unlink()
        if code == 10 and b"s SATISFIABLE" in out.splitlines():
            return i, out
        if code != 20 or b"s UNSATISFIABLE" not in out.splitlines():
            raise ValueError(f"inconsistent solver result at leaf {i}")
        if proof.is_symlink() or not proof.is_file() or not 0 < proof.stat().st_size <= remaining:
            raise ValueError(f"missing or oversized proof at leaf {i}")
        remaining -= proof.stat().st_size
        proof.rename(work / proof.name)
    return None
