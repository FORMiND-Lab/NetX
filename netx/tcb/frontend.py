"""Trusted adapter from NetX's closed Yosys lowering to the joint AIG."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
from pathlib import Path
import re
from typing import Any

from netx.circuit.netlist import Netlist, Word
from netx.contracts.strategy import MAX_RTL_SOURCE_BYTES
from netx.domain.identity import digest
from netx.verify.rtl_text import ReplayFrontend, _primitive_keywords, lower_text

from .process import Budget

Pair = tuple[int, int]


@dataclass
class Problem:
    inputs: dict[str, int]
    outputs: dict[str, Pair]
    gates: list[Pair]
    binding: dict[str, Any]

    def search_copy(self) -> Problem:
        return Problem(self.inputs.copy(), self.outputs.copy(), self.gates.copy(), {})

    def circuit(self) -> list:
        return [len(self.inputs), [self.gates, list(self.outputs.values())]]

    def describe(self) -> dict:
        return dict(binding=self.binding, inputs=self.inputs, outputs=self.outputs, gates=self.gates)


def _bits(words: list[Word]) -> dict[str, int]:
    return {
        word.name if word.width == 1 else f"{word.name}[{i}]": bit
        for word in words
        for i, bit in enumerate(word.bits)
    }


def _append(graph: Netlist, inputs: dict[str, int], gates: list[Pair]) -> dict[str, int]:
    literals = {bit: 2 * inputs[name] for name, bit in _bits(graph.in_words).items()}
    for b, const in enumerate((graph.const0, graph.const1)):
        if const is not None:
            literals[const] = b
    for gate in graph.gates:
        if gate.out in literals or any(pin not in literals for pin in gate.ins):
            raise ValueError("non-topological or multiply driven AIG")
        if gate.kind == "and" and len(gate.ins) == 2:
            gates.append((literals[gate.ins[0]], literals[gate.ins[1]]))
            literals[gate.out] = 2 * (len(inputs) + len(gates))
        elif gate.kind in ("not", "buf") and len(gate.ins) == 1:
            literals[gate.out] = literals[gate.ins[0]] ^ (gate.kind == "not")
        else:
            raise ValueError("unexpected AIG primitive")
    return {name: literals[bit] for name, bit in _bits(graph.out_words).items()}


def _interface(graph: Netlist, ports: dict) -> dict:
    # Yosys AIGER symbols count from the LSB, even for ascending / offset buses.
    # Disallow ambiguous escaped names and retain the source ranges separately.
    if not ports or any(not re.fullmatch(r"[A-Za-z_][a-zA-Z0-9_$]*", name) for name in ports):
        raise ValueError("missing or ambiguous port names")
    for direction, words, bits in (
        ("input", graph.in_words, graph.pis),
        ("output", graph.out_words, graph.pos),
    ):
        expected = {k: len(p["bits"]) for k, p in ports.items() if p["direction"] == direction}
        if (
            {w.name: w.width for w in words} != expected
            or len(words) != len(expected)
            or sorted(_bits(words).values()) != sorted(bits)
        ):
            raise ValueError("AIG bit symbols differ from elaborated interface")
    if not graph.pos:
        raise ValueError("empty output interface")
    return {
        name: [p["direction"], len(p["bits"]), p.get("offset", 0), p.get("upto", 0), p.get("signed", 0)]
        for name, p in ports.items()
    }


def lower(
    original: bytes, candidate: bytes, top: str, candidate_top: str, work: Path, budget: Budget
) -> Problem:
    raw = original.decode()
    text, normalized = _primitive_keywords(raw)
    if normalized:
        code = re.sub(r"//[^\n]*|/\*.*?\*/", " ", raw, flags=re.S)
        for name in normalized:
            if re.search(rf"\bmodule\s+(?:(?:automatic|static)\s+)?\\?{name}\b", code):
                raise ValueError("ambiguous uppercase primitive and module name")
    gates: list[Pair] = []
    inputs: dict[str, int] = {}
    sides = []
    interfaces = []
    for name, source, module, limit in (
        ("original", text, top, 128 << 20),
        ("candidate", candidate.decode(), candidate_top, MAX_RTL_SOURCE_BYTES),
    ):
        ports: dict = {}
        path = work / f"{name}.aig"
        graph = lower_text(
            source,
            path,
            budget.remaining(),
            module,
            max_source_bytes=limit,
            replay=ReplayFrontend(ports, budget.run),
        )
        path.unlink()
        interfaces.append(_interface(graph, ports))
        if not sides:
            inputs = {k: i for i, k in enumerate(_bits(graph.in_words), 1)}
        elif interfaces[0] != interfaces[1]:
            raise ValueError("port name, direction, signedness, width or range mismatch")
        sides.append(_append(graph, inputs, gates))
        del graph
    outputs = {k: (v, sides[1][k]) for k, v in sides[0].items()}
    binding = dict(
        schema="netx.comb.v1",
        original_source_sha256=hashlib.sha256(original).hexdigest(),
        artifact_sha256=hashlib.sha256(candidate).hexdigest(),
        top=top,
        candidate_top=candidate_top,
        normalized_primitives=normalized,
        interface_sha256=digest(interfaces[0]),
    )
    problem = Problem(inputs, outputs, gates, binding)
    binding["circuit_sha256"] = digest([inputs, outputs, problem.circuit()])
    budget.remaining()
    return problem


def confirm_witness(problem: Problem, model: bytes, leaf: int) -> dict:
    # Lean DIMACS offsets variable IDs by one. Even IDs represent circuit nodes.
    positive = {
        int(v)
        for line in model.splitlines()
        if line.startswith(b"v ")
        for v in line.split()[1:]
        if int(v) > 0
    }
    values = [False] + [2 * i + 1 in positive for i in range(1, len(problem.inputs) + 1)]

    def bit(lit: int) -> bool:
        return values[lit // 2] ^ bool(lit % 2)

    for left, right in problem.gates:
        values.append(bit(left) and bit(right))
    diffs = [name for name, (a, b) in problem.outputs.items() if bit(a) != bit(b)]
    if not diffs:
        return dict(status="unknown", leaf=leaf, reason="SAT at a proposed lemma or invalid witness")
    return dict(
        status="refuted",
        leaf=leaf,
        differing_bits=diffs,
        inputs={k: int(values[i]) for k, i in problem.inputs.items()},
    )
