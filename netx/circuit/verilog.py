"""Parser for ICCAD-2022-contest-style structural Verilog.

Supported subset: one module; `input/output/wire` declarations with optional
`[msb:lsb]` ranges; primitive gate instantiations
`<kind> <inst>(out, in...);` for not/buf/and/nand/or/nor/xor/xnor (n-ary);
`assign a = b;`, `assign a = 1'b0/1;`. Bit-selects `sig[i]` on ports.
"""

from __future__ import annotations

import re

from .netlist import GATE_TYPES, Netlist, Word

_COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.S)
_DECL = re.compile(r"^(input|output|wire)\s+(?:\[(\d+)\s*:\s*(\d+)\]\s*)?(.+)$", re.S)
# gate: `kind [instname] ( ports )` — instance name optional (ICCAD-2017
# benchmarks write `and ( g1 , a , b )` with no instance name)
_INST = re.compile(r"^([a-zA-Z_]\w*)\s*(?:([\\\w$]+)\s*)?\((.*)\)$", re.S)
_ASSIGN = re.compile(r"^assign\s+(\S+)\s*=\s*(\S+)$")
_LIT = re.compile(r"^(\d+)'([bBdDhH])([0-9a-fA-Fxz_]+)$")


def _split_terms(s: str) -> list[str]:
    return [t.strip() for t in s.split(",") if t.strip()]


def parse_verilog_netlist(text: str) -> Netlist:
    text = _COMMENT.sub(" ", text)
    m = re.search(r"module\s+([\\\w$]+)\s*\(.*?\)\s*;(.*)endmodule", text, re.S)
    if not m:
        raise ValueError("no module found")
    nl = Netlist(name=m.group(1))
    body = m.group(2)

    net_of: dict[str, int] = {}

    def net(ref: str) -> int:
        ref = ref.strip()
        if ref.startswith("\\"):
            ref = ref[1:].strip()
        lit = _LIT.match(ref)
        if lit:
            width, base, digits = lit.groups()
            val = int(digits.replace("_", ""), {"b": 2, "d": 10, "h": 16}[base.lower()])
            if int(width) != 1:
                raise ValueError(f"multi-bit literal in gate position: {ref}")
            return nl.get_const(val & 1)
        if ref not in net_of:
            net_of[ref] = nl.new_net(ref)
        return net_of[ref]

    inputs: list[tuple[str, int, int]] = []   # (name, msb, lsb)
    outputs: list[tuple[str, int, int]] = []

    for raw in body.split(";"):
        stmt = " ".join(raw.split())
        if not stmt:
            continue
        d = _DECL.match(stmt)
        if d:
            kind, msb, lsb, names = d.groups()
            if kind == "wire":
                continue
            hi = int(msb) if msb is not None else 0
            lo = int(lsb) if lsb is not None else 0
            for nm in _split_terms(names):
                (inputs if kind == "input" else outputs).append((nm, hi, lo))
            continue
        a = _ASSIGN.match(stmt)
        if a:
            lhs, rhs = a.groups()
            nl.add_gate("buf", net(lhs), (net(rhs),))
            continue
        g = _INST.match(stmt)
        if g:
            kind, _inst, ports = g.group(1), g.group(2), g.group(3)
            kind = kind.lower()
            if kind not in GATE_TYPES:
                raise ValueError(f"unsupported cell type: {kind}")
            terms = _split_terms(ports)
            out, ins = terms[0], terms[1:]
            nl.add_gate(kind, net(out), tuple(net(i) for i in ins))
            continue
        raise ValueError(f"unparsed statement: {stmt[:120]}")

    for name, hi, lo in inputs:
        bits = [net(name) if hi == lo == 0 and f"{name}[0]" not in net_of
                else net(f"{name}[{i}]") for i in range(lo, hi + 1)]
        w = Word(name, bits, is_input=True)
        nl.in_words.append(w)
        nl.pis.extend(bits)
    for name, hi, lo in outputs:
        bits = [net(name) if hi == lo == 0 and f"{name}[0]" not in net_of
                else net(f"{name}[{i}]") for i in range(lo, hi + 1)]
        w = Word(name, bits, is_input=False)
        nl.out_words.append(w)
        nl.pos.extend(bits)
    return nl


def parse_verilog_file(path: str) -> Netlist:
    with open(path) as f:
        return parse_verilog_netlist(f.read())
