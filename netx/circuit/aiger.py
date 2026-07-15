"""AIGER (ascii .aag and binary .aig) reader producing a Netlist.

AND gates become 'and'; literal negation becomes 'not' gates. Words are
recovered from the symbol table (names like in1[3]); a sidecar word spec
("in1:31 in2:32 ..." in PI bit order) can be supplied when symbols are absent.
"""

from __future__ import annotations

import re

from .netlist import Netlist, Word


def _decode(f) -> int:
    x, shift = 0, 0
    while True:
        b = f.read(1)
        if not b:
            raise ValueError("truncated binary aiger")
        ch = b[0]
        x |= (ch & 0x7F) << shift
        if not (ch & 0x80):
            return x
        shift += 7


def parse_aiger(path: str, word_spec: str | None = None) -> Netlist:
    with open(path, "rb") as f:
        header = f.readline().decode().split()
        fmt, nums = header[0], [int(x) for x in header[1:]]
        M, I, L, O, A = nums[:5]
        if L:
            raise ValueError("sequential AIGER not supported")
        nl = Netlist(name="aig")
        # net id per AIG variable (1..M); var 0 is constant
        var_net = [0] * (M + 1)
        for v in range(1, M + 1):
            var_net[v] = nl.new_net(f"n{v}")

        neg_cache: dict[int, int] = {}

        def lit_net(lit: int) -> int:
            var, neg = lit >> 1, lit & 1
            if var == 0:
                return nl.get_const(1 if neg else 0)
            base = var_net[var]
            if not neg:
                return base
            if base not in neg_cache:
                out = nl.new_net(f"n{var}_b")
                nl.add_gate("not", out, (base,))
                neg_cache[base] = out
            return neg_cache[base]

        in_lits: list[int] = []
        out_lits: list[int] = []
        if fmt == "aag":
            for _ in range(I):
                in_lits.append(int(f.readline().split()[0]))
            for _ in range(O):
                out_lits.append(int(f.readline().split()[0]))
            ands = []
            for _ in range(A):
                lhs, r0, r1 = (int(x) for x in f.readline().split())
                ands.append((lhs, r0, r1))
        elif fmt == "aig":
            in_lits = [2 * (i + 1) for i in range(I)]
            for _ in range(O):
                out_lits.append(int(f.readline()))
            ands = []
            for i in range(A):
                lhs = 2 * (I + L + i + 1)
                d0 = _decode(f)
                d1 = _decode(f)
                r0 = lhs - d0
                r1 = r0 - d1
                ands.append((lhs, r0, r1))
        else:
            raise ValueError(f"not an AIGER file: {fmt}")

        # symbol table
        sym: dict[str, str] = {}
        for line in f.read().decode(errors="replace").splitlines():
            m = re.match(r"^([ilo])(\d+) (.*)$", line)
            if m:
                sym[m.group(1) + m.group(2)] = m.group(3)
            elif line.strip() == "c":
                break

    for lhs, r0, r1 in ands:
        nl.add_gate("and", var_net[lhs >> 1], (lit_net(r0), lit_net(r1)))

    pi_nets = [lit_net(l) for l in in_lits]
    po_src = [lit_net(l) for l in out_lits]
    # POs must be dedicated nets (a PO may alias a PI or an internal net)
    po_nets = []
    for i, src in enumerate(po_src):
        out = nl.new_net(f"po{i}")
        nl.add_gate("buf", out, (src,))
        po_nets.append(out)
    nl.pis = pi_nets
    nl.pos = po_nets

    def group(nets: list[int], prefix: str, names: dict[int, str],
              is_input: bool) -> list[Word]:
        words: dict[str, dict[int, int]] = {}
        order: list[str] = []
        for idx, n in enumerate(nets):
            nm = names.get(idx, f"{prefix}{idx}")
            m = re.match(r"^(.*)\[(\d+)\]$", nm)
            base, bit = (m.group(1), int(m.group(2))) if m else (nm, 0)
            if base not in words:
                words[base] = {}
                order.append(base)
            words[base][bit] = n
        out = []
        for base in order:
            bits = [words[base][b] for b in sorted(words[base])]
            out.append(Word(base, bits, is_input))
        return out

    in_names = {int(k[1:]): v for k, v in sym.items() if k[0] == "i"}
    out_names = {int(k[1:]): v for k, v in sym.items() if k[0] == "o"}

    if word_spec:
        # "in1:31 in2:32 -> out1:33 out2:1" assigns names to PI/PO bits in order
        in_part, _, out_part = word_spec.partition("->")

        def fill(part: str, target: dict[int, str]) -> None:
            pos = 0
            for tok in part.split():
                name, width = tok.split(":")
                for b in range(int(width)):
                    target[pos] = f"{name}[{b}]"
                    pos += 1

        if not in_names:
            fill(in_part, in_names)
        if not out_names and out_part:
            fill(out_part, out_names)

    nl.in_words = group(pi_nets, "i", in_names, True)
    nl.out_words = group(po_nets, "o", out_names, False)
    return nl
