"""Compile optional, untrusted search hints into Lean's list of proof steps."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .frontend import Pair, Problem

MAX_QUERIES = 256
MAX_HEADER = 4 << 20
MAX_PROOF = 256 << 20


def automatic(problem: Problem) -> list[dict]:
    """Split scalar outputs on small sets of scalar controls in their RTL cones."""
    scalars = {i: k for k, i in problem.inputs.items() if "[" not in k}
    if not scalars or len(problem.gates) > 30_000 or len(problem.outputs) > 32:
        return [{"outputs": list(problem.outputs)}]
    groups: dict[tuple[str, ...], list[str]] = defaultdict(list)
    for name, (_, lit) in problem.outputs.items():
        pending = [lit // 2] if "[" not in name else []
        visited: set[int] = set()
        controls: set[str] = set()
        while pending and len(controls) <= 2:
            node = pending.pop()
            if node in visited:
                continue
            visited.add(node)
            if node in scalars:
                controls.add(scalars[node])
            elif node > len(problem.inputs):
                pending.extend(x // 2 for x in problem.gates[node - len(problem.inputs) - 1])
        key = tuple(sorted(controls)) if len(controls) <= 2 and len(visited) >= 100 else ()
        groups[key].append(name)
    return [{"outputs": names, "split": list(key)} for key, names in groups.items()]


def _names(names: Any, allowed: dict, what: str) -> list[str]:
    if (
        type(names) is not list
        or any(type(n) is not str or n not in allowed for n in names)
        or len(set(names)) != len(names)
    ):
        raise ValueError(f"expected distinct {what} bit names from 'describe'")
    return names


def has_algebra(plan: list[dict]) -> bool:
    return bool(plan) and type(plan[-1]) is dict and plan[-1].keys() == {"algebra"}


def _extension(data: Any, maximum: int) -> int:
    if type(data) is not list or len(data) != 2 or type(data[0]) is not list or type(data[1]) is not list:
        raise ValueError("expected auxiliary gates and gate multiples")
    for p in data[0]:
        if (
            type(p) is not list
            or len(p) != 2
            or any(type(x) is not int or not 0 <= x // 2 <= maximum for x in p)
        ):
            raise ValueError("invalid auxiliary gate")
        maximum += 1
    for item in data[1]:
        if (
            type(item) is not list
            or len(item) != 2
            or type(item[0]) is not int
            or item[0] < 0
            or type(item[1]) is not list
            or len(item[1]) != 2
            or type(item[1][1]) is not int
            or type(item[1][0]) is not list
            or len(item[1][0]) > 256
            or any(type(x) is not int or not 0 <= x <= maximum for x in item[1][0])
        ):
            raise ValueError("invalid monomial multiple")
    return maximum


def compile_plan(problem: Problem, plan: Any) -> tuple[list[tuple[list[Pair], list[int]]], int]:
    if type(plan) is not list or not 1 <= len(plan) <= MAX_QUERIES:
        raise ValueError("expected a nonempty list of at most 256 steps")
    steps = []
    count = 0
    seen: set[str] = set()
    maximum = len(problem.inputs) + len(problem.gates)
    combined = has_algebra(plan)
    if combined:
        data = plan[-1]["algebra"]
        maximum = _extension(data, maximum)
        plan = plan[:-1]
    for step in plan:
        if type(step) is not dict or step.keys() - {"split"} not in ({"outputs"}, {"cuts"}):
            raise ValueError("a step must specify either outputs or cuts, and optional split")
        controls = _names(step.get("split", []), problem.inputs, "input")
        if len(controls) > 8:
            raise ValueError("too many control bits")
        count += 1 << len(controls)
        if count > MAX_QUERIES:
            raise ValueError("more than 256 proof obligations")
        if "outputs" in step:
            names = _names(step["outputs"], problem.outputs, "output")
            if seen.intersection(names):
                raise ValueError("repeated output")
            seen.update(names)
            targets = [problem.outputs[n] for n in names]
        else:
            pairs = step["cuts"]
            if type(pairs) is not list or any(
                type(p) is not list
                or len(p) != 2
                or any(type(x) is not int or not 0 <= x // 2 <= maximum for x in p)
                for p in pairs
            ):
                raise ValueError("expected pairs of AIG literals in range")
            targets = [(l, r) for l, r in pairs]
        if not targets:
            raise ValueError("empty step")
        steps.append((targets, [problem.inputs[k] for k in controls]))
    if combined:
        facts = sum(len(pairs) for pairs, _ in steps)
        for ref, _ in data[1]:
            if ref % 2:
                if ref // 2 >= facts:
                    raise ValueError("unknown equality reference")
            elif ref and not len(problem.inputs) < ref // 2 <= maximum:
                raise ValueError("unknown gate reference")
    elif seen != problem.outputs.keys():
        raise ValueError("incomplete output coverage")
    return steps, count
