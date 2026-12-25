"""Exact original-gate provenance graph (`GateGraph`) and vectorized bit-parallel simulator.

Supports both Verilog built-in primitives (`and`, `or`, `nand`, `nor`, `xor`, `xnor`, `not`, `buf`)
and technology-neutral named-pin cell libraries (`AND2`, `OR2`, `NAND2`, `NOR2`, `XOR2`, `XNOR2`,
`NOT`, `BUF`, `dff`, `DFF_PN0`/`DFF_PN1`/`DFF_PP0`/`DFF_PP1`/`DFF_P`, and `dlatch`/`DLATCH_*`),
with O(|G|) bitmask Register Dependency Graph (RDG) construction scaling smoothly to 200k+ gates.
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
import re
from typing import Iterable

import numpy as np

PRIMITIVE_KINDS = frozenset({"and", "or", "nand", "nor", "xor", "xnor", "not", "buf"})
CONST_ZERO = frozenset({"1'b0", "1'd0", "0", "1'h0"})
CONST_ONE = frozenset({"1'b1", "1'd1", "1", "1'h1"})
CONST_NETS = CONST_ZERO | CONST_ONE

_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT_RE = re.compile(r"//[^\n]*")
_IDENT_PAT = r"(?:\\[^\s(]+|[A-Za-z_][A-Za-z0-9_$]*)"
_MODULE_HDR_RE = re.compile(rf"^module\s+({_IDENT_PAT})\s*\((.*)\)\s*$", re.S)
_DECL_RE = re.compile(
    r"^(input|output|inout|wire)\s+(?:(?:wire|reg)\s+)?(?:\[\s*(\d+)\s*:\s*(\d+)\s*\]\s+)?(.+)$",
    re.S,
)
_PRIM_RE = re.compile(
    rf"^(and|or|nand|nor|xor|xnor|not|buf)\s+({_IDENT_PAT})\s*\((.*)\)\s*$",
    re.S,
)
# Allow optional Verilog parameter override `#(...)` between cell type and instance name (e.g. Ibex DFF_PN0 #(.INIT(...)) g0 (...))
_INST_RE = re.compile(
    rf"^([A-Za-z_]\w*)\s*(?:#\s*\([^;]*?\)\s*)?({_IDENT_PAT})\s*\((.*)\)\s*$",
    re.S,
)
_ASSIGN_RE = re.compile(r"^assign\s+([^=]+?)\s*=\s*(.+)$", re.S)
_NAMED_PIN_RE = re.compile(r"\.([A-Za-z_]\w*)\s*\(\s*([^()]*?)\s*\)")
_BIT_REF_RE = re.compile(rf"^({_IDENT_PAT})\[(\d+)\]$")

# Map named-pin combinational cell prefixes to canonical primitive kinds
_NAMED_COMB_RE = re.compile(r"^(AND|OR|NAND|NOR|XOR|XNOR|NOT|INV|BUF)\d*(?:_X\d+)?$", re.I)


@dataclass(frozen=True)
class PortDecl:
    name: str
    direction: str  # "input" | "output" | "inout" | "wire"
    msb: int | None = None
    lsb: int | None = None

    @property
    def width(self) -> int:
        if self.msb is None or self.lsb is None:
            return 1
        return abs(self.msb - self.lsb) + 1

    def bit_names(self) -> list[str]:
        """Return bit net names ordered LSB -> MSB (or [name] for scalar)."""
        if self.msb is None or self.lsb is None:
            return [self.name]
        step = 1 if self.msb >= self.lsb else -1
        return [f"{self.name}[{i}]" for i in range(self.lsb, self.msb + step, step)]


@dataclass(frozen=True)
class Gate:
    name: str
    kind: str  # primitive kind, "dff", or "dlatch"
    output: str
    inputs: tuple[str, ...]  # positional inputs for prim; (D,) for dff/dlatch
    raw_line: str
    # Sequential-specific pins (empty for combinational gates)
    ck: str = ""  # clock for dff; enable EN for dlatch
    rn: str = ""  # active-low async reset
    sn: str = ""  # active-low async set
    qn: str = ""
    cell_type: str = ""

    @property
    def is_seq(self) -> bool:
        return self.kind in ("dff", "dlatch")

    def all_input_nets(self, include_clock: bool = False) -> tuple[str, ...]:
        if self.kind == "dff":
            nets: list[str] = list(self.inputs)
            if self.rn and self.rn not in CONST_NETS:
                nets.append(self.rn)
            if self.sn and self.sn not in CONST_NETS:
                nets.append(self.sn)
            if include_clock and self.ck and self.ck not in CONST_NETS:
                nets.append(self.ck)
            return tuple(nets)
        if self.kind == "dlatch":
            nets = list(self.inputs)
            if self.ck and self.ck not in CONST_NETS:
                nets.append(self.ck)
            return tuple(nets)
        return self.inputs


@dataclass
class RegisterGroup:
    name: str
    bits: list[str]  # Q net names ordered LSB -> MSB
    dffs: list[str]  # Gate names ordered LSB -> MSB
    clock: str
    rn_nets: tuple[str, ...]
    sn_nets: tuple[str, ...]
    is_bus_named: bool

    @property
    def width(self) -> int:
        return len(self.bits)


@dataclass
class ConeProvenance:
    target_nets: list[str]
    stop_nets: set[str]
    core_comb_gates: list[str]
    core_dff_gates: list[str]
    alias_buf_gates: list[str]
    shared_fanout_gates: list[str]
    support_nets: list[str]
    support_buses: list[str]

    @property
    def all_non_alias_gates(self) -> list[str]:
        return sorted(set(self.core_comb_gates) | set(self.core_dff_gates))

    @property
    def all_gates_with_alias_bufs(self) -> list[str]:
        return sorted(set(self.core_comb_gates) | set(self.core_dff_gates) | set(self.alias_buf_gates))


def _norm_net(tok: str) -> str:
    s = tok.strip()
    if s in CONST_ZERO:
        return "1'b0"
    if s in CONST_ONE:
        return "1'b1"
    return s


def _split_base_index(net: str) -> tuple[str, int | None]:
    m = _BIT_REF_RE.match(net)
    if m:
        return m.group(1), int(m.group(2))
    return net, None


def _split_statements(verilog_text: str) -> list[str]:
    clean = _BLOCK_COMMENT_RE.sub(" ", verilog_text)
    clean = _LINE_COMMENT_RE.sub("", clean)
    stmts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in clean:
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch == ";" and depth == 0:
            s = "".join(buf).strip()
            if s:
                stmts.append(s)
            buf.clear()
        else:
            buf.append(ch)
    rem = "".join(buf).strip()
    if rem:
        stmts.append(rem)
    return stmts


def _extract_dff_pins(ctype: str, pins: dict[str, str]) -> tuple[str, str, str, str, str, str] | None:
    """Return (Q, D, CK, RN, SN, QN) if named pins represent a D flip-flop."""
    cu = ctype.upper()
    if "LATCH" in cu:
        return None
    up = {k.upper(): v for k, v in pins.items()}
    d = up.get("D") or up.get("DATA")
    q = up.get("Q")
    qn = up.get("QN") or up.get("QB") or ""
    ck = up.get("CK") or up.get("CLK") or up.get("CP") or up.get("C") or ""
    if not d or (not q and not qn) or not ck:
        return None
    rn = up.get("RN") or up.get("RST_N") or up.get("RSTN") or up.get("CDN") or up.get("CLR_N") or "1'b1"
    sn = up.get("SN") or up.get("SET_N") or up.get("SETN") or up.get("SDN") or up.get("PRE_N") or "1'b1"
    # Handle technology-neutral Yosys/Ibex cell naming: DFF_PN0(.R(rn)) resets to 0, DFF_PN1(.R(sn)) sets to 1!
    r_pin = up.get("R") or up.get("RST")
    if r_pin:
        if "PN1" in cu or "SN" in cu:
            sn = r_pin
        else:
            rn = r_pin
    return (_norm_net(q or qn), _norm_net(d), _norm_net(ck), _norm_net(rn), _norm_net(sn), _norm_net(qn) if qn else "")


def _extract_dlatch_pins(ctype: str, pins: dict[str, str]) -> tuple[str, str, str] | None:
    """Return (Q, D, EN) if named pins represent a level-sensitive D latch."""
    cu = ctype.upper()
    if "LATCH" not in cu:
        return None
    up = {k.upper(): v for k, v in pins.items()}
    d = up.get("D") or up.get("DATA")
    q = up.get("Q")
    en = up.get("EN") or up.get("E") or up.get("G") or up.get("GATE") or ""
    if not d or not q or not en:
        return None
    return (_norm_net(q), _norm_net(d), _norm_net(en))


def _extract_named_comb_pins(ctype: str, pins: dict[str, str]) -> tuple[str, str, tuple[str, ...]] | None:
    """Return (kind, output, inputs) for technology-neutral named-pin combinational cells (AND2, OR2, NOT, BUF, ...)."""
    m = _NAMED_COMB_RE.match(ctype)
    if not m:
        return None
    base = m.group(1).lower()
    kind = "not" if base == "inv" else base
    up = {k.upper(): v for k, v in pins.items()}
    out = up.get("Y") or up.get("Z") or up.get("ZN") or up.get("Q") or up.get("O") or up.get("OUT")
    if not out:
        return None
    out_keys = {"Y", "Z", "ZN", "Q", "O", "OUT"}
    in_items = [(k, _norm_net(v)) for k, v in sorted(up.items()) if k not in out_keys]
    if not in_items:
        return None
    return (kind, _norm_net(out), tuple(v for _, v in in_items))


class GateGraph:
    """Original-gate-preserving structural Verilog netlist graph + vectorized simulator."""

    def __init__(
        self,
        *,
        path: str,
        top_module: str,
        port_order: list[str],
        inputs: dict[str, PortDecl],
        outputs: dict[str, PortDecl],
        wires: dict[str, PortDecl],
        gates: dict[str, Gate],
        gate_order: list[str],
    ) -> None:
        self.path = path
        self.top_module = top_module
        self.port_order = port_order
        self.inputs = inputs
        self.outputs = outputs
        self.wires = wires
        self.gates = gates
        self.gate_order = gate_order

        self.pi_bits: list[str] = []
        self.pi_bit_set: set[str] = set()
        for decl in inputs.values():
            for b in decl.bit_names():
                self.pi_bits.append(b)
                self.pi_bit_set.add(b)

        self.po_bits: list[str] = []
        self.po_bit_set: set[str] = set()
        for decl in outputs.values():
            for b in decl.bit_names():
                self.po_bits.append(b)
                self.po_bit_set.add(b)

        self.all_buses: dict[str, PortDecl] = {}
        self.all_buses.update(wires)
        self.all_buses.update(inputs)
        self.all_buses.update(outputs)

        self.driver: dict[str, str] = {}
        self.sinks: dict[str, list[str]] = defaultdict(list)
        self.dff_names: list[str] = []
        self.latch_names: list[str] = []
        self.comb_names: list[str] = []
        self.dff_q_set: set[str] = set()
        self.latch_q_set: set[str] = set()

        for gname in gate_order:
            g = gates[gname]
            if g.output:
                self.driver[g.output] = gname
            if g.kind == "dff":
                self.dff_names.append(gname)
                self.dff_q_set.add(g.output)
                for s in g.all_input_nets(include_clock=False):
                    self.sinks[s].append(gname)
                if g.ck and g.ck not in CONST_NETS and g.ck not in self.pi_bit_set:
                    self.sinks[g.ck].append(gname)
            elif g.kind == "dlatch":
                self.latch_names.append(gname)
                self.latch_q_set.add(g.output)
                for s in g.all_input_nets(include_clock=False):
                    self.sinks[s].append(gname)
            else:
                self.comb_names.append(gname)
                for s in g.inputs:
                    if s not in CONST_NETS:
                        self.sinks[s].append(gname)

        self.seq_names: list[str] = self.dff_names + self.latch_names
        self.seq_q_set: set[str] = self.dff_q_set | self.latch_q_set
        self.clocks: list[str] = sorted({gates[d].ck for d in self.dff_names if gates[d].ck})
        self.clock_set: set[str] = set(self.clocks)
        self.alias_buf_set: set[str] = self._classify_alias_bufs()
        self.topo_comb: list[str] = self._toposort_comb()

        # O(|G|) single-pass bitmask Register Dependency Graph + combinational depth
        self.dff_index: dict[str, int] = {d: i for i, d in enumerate(self.dff_names)}
        self.dff_q_to_idx: dict[str, int] = {gates[d].output: i for i, d in enumerate(self.dff_names)}
        self.net_dff_mask: dict[str, int] = {}
        self.net_comb_depth: dict[str, int] = {}
        self._compute_fast_masks_and_depth()

        self.reg_group_by_name: dict[str, RegisterGroup] = {}
        self.reg_group_by_q: dict[str, RegisterGroup] = {}
        self.register_groups: list[RegisterGroup] = self._build_register_groups()
        self.reg_group_by_name = {rg.name: rg for rg in self.register_groups}
        self.reg_group_by_q = {
            b: rg for rg in self.register_groups for b in rg.bits
        }

    @property
    def is_sequential(self) -> bool:
        return len(self.dff_names) > 0 or len(self.latch_names) > 0

    def _compute_fast_masks_and_depth(self) -> None:
        """Single O(|G|) topological pass computing exact 1-cycle DFF support bitmasks and combinational depth."""
        masks: dict[str, int] = {}
        depths: dict[str, int] = {"1'b0": 0, "1'b1": 0}
        for net in self.pi_bits:
            masks[net] = 0
            depths[net] = 0
        for i, dname in enumerate(self.dff_names):
            q = self.gates[dname].output
            masks[q] = 1 << i
            depths[q] = 0
        for lname in self.latch_names:
            q = self.gates[lname].output
            masks[q] = 0
            depths[q] = 0

        gates = self.gates
        alias = self.alias_buf_set
        for gname in self.topo_comb:
            g = gates[gname]
            m = 0
            md = 0
            for inp in g.inputs:
                im = masks.get(inp)
                if im:
                    m |= im
                id_ = depths.get(inp, 0)
                if id_ > md:
                    md = id_
            masks[g.output] = m
            # Pure top-level PO buf (or 1-input pass-through buf driving a PO directly) adds 0 logical depth
            if gname in alias or (g.kind == "buf" and g.output in self.po_bit_set):
                depths[g.output] = md
            else:
                depths[g.output] = md + 1

        self.net_dff_mask = masks
        self.net_comb_depth = depths

    def _classify_alias_bufs(self) -> set[str]:
        """Classify pure top-level PO wire-alias/replication `buf` gates."""
        alias: set[str] = set()
        for gname in self.comb_names:
            g = self.gates[gname]
            if g.kind != "buf" or len(g.inputs) != 1:
                continue
            out_n, in_n = g.output, g.inputs[0]
            if out_n not in self.po_bit_set:
                continue
            if in_n in CONST_NETS or in_n in self.pi_bit_set or in_n in self.po_bit_set:
                alias.add(gname)
        return alias

    def _toposort_comb(self) -> list[str]:
        indeg: dict[str, int] = {}
        adj: dict[str, list[str]] = defaultdict(list)
        comb_set = set(self.comb_names)
        for gname in self.comb_names:
            g = self.gates[gname]
            deg = 0
            for inp in g.inputs:
                drv = self.driver.get(inp)
                if drv is not None and drv in comb_set:
                    adj[drv].append(gname)
                    deg += 1
            indeg[gname] = deg
        q = deque(g for g in self.comb_names if indeg[g] == 0)
        order: list[str] = []
        while q:
            u = q.popleft()
            order.append(u)
            for v in adj[u]:
                indeg[v] -= 1
                if indeg[v] == 0:
                    q.append(v)
        if len(order) < len(self.comb_names):
            seen = set(order)
            order.extend(g for g in self.comb_names if g not in seen)
        return order

    def _build_register_groups(self) -> list[RegisterGroup]:
        """Group DFFs by declared vector bus name, and cluster scalar DFFs in O(|G|) via precomputed bitmasks."""
        bus_buckets: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
        scalars: list[str] = []
        for gname in self.dff_names:
            g = self.gates[gname]
            base, idx = _split_base_index(g.output)
            if idx is not None:
                bus_buckets[base].append((idx, g.output, gname))
            else:
                scalars.append(gname)

        groups: list[RegisterGroup] = []
        for base in sorted(bus_buckets.keys(), key=lambda s: (len(s), s)):
            items = sorted(bus_buckets[base], key=lambda t: t[0])
            bits = [t[1] for t in items]
            dffs = [t[2] for t in items]
            clks = {self.gates[d].ck for d in dffs}
            rns = tuple(sorted({self.gates[d].rn for d in dffs if self.gates[d].rn not in ("", "1'b1")}))
            sns = tuple(sorted({self.gates[d].sn for d in dffs if self.gates[d].sn not in ("", "1'b1")}))
            groups.append(
                RegisterGroup(
                    name=base,
                    bits=bits,
                    dffs=dffs,
                    clock=next(iter(clks)) if clks else "",
                    rn_nets=rns,
                    sn_nets=sns,
                    is_bus_named=True,
                )
            )

        # Group scalar DFFs via O(|DFF|) bitmask lookup (instead of O(|DFF|*|G|) cone traversals!)
        if scalars:
            scalar_idx_set = {self.dff_index[d] for d in scalars}
            scalar_mask = 0
            for si in scalar_idx_set:
                scalar_mask |= 1 << si
            adj: dict[str, set[str]] = defaultdict(set)
            for d in scalars:
                g = self.gates[d]
                d_mask = self.net_dff_mask.get(g.inputs[0], 0) & scalar_mask
                my_i = self.dff_index[d]
                d_mask &= ~(1 << my_i)
                while d_mask:
                    lsb = d_mask & -d_mask
                    oi = lsb.bit_length() - 1
                    other = self.dff_names[oi]
                    if self.gates[other].ck == g.ck:
                        adj[d].add(other)
                        adj[other].add(d)
                    d_mask ^= lsb
            seen: set[str] = set()
            sc_idx = 0
            for d in scalars:
                if d in seen:
                    continue
                comp: list[str] = []
                q = deque([d])
                seen.add(d)
                while q:
                    u = q.popleft()
                    comp.append(u)
                    for v in sorted(adj[u]):
                        if v not in seen:
                            seen.add(v)
                            q.append(v)
                comp.sort(key=lambda x: self.gates[x].output)
                bits = [self.gates[x].output for x in comp]
                name = bits[0] if len(bits) == 1 else f"scalar_rg{sc_idx}"
                if len(bits) > 1:
                    sc_idx += 1
                rns = tuple(sorted({self.gates[x].rn for x in comp if self.gates[x].rn not in ("", "1'b1")}))
                sns = tuple(sorted({self.gates[x].sn for x in comp if self.gates[x].sn not in ("", "1'b1")}))
                groups.append(
                    RegisterGroup(
                        name=name,
                        bits=bits,
                        dffs=comp,
                        clock=self.gates[comp[0]].ck,
                        rn_nets=rns,
                        sn_nets=sns,
                        is_bus_named=False,
                    )
                )
        return groups

    def expand_targets(self, items: Iterable[str]) -> list[str]:
        """Expand bus names, register group names, slice syntax `bus[hi:lo]`, or bit names into exact bit nets."""
        out: list[str] = []
        seen: set[str] = set()

        def add(net: str) -> None:
            if net not in seen and net not in CONST_NETS:
                seen.add(net)
                out.append(net)

        for raw in items:
            tok = raw.strip()
            if not tok:
                continue
            for prefix in ("reg:", "wire:", "po:", "pi:", "net:"):
                if tok.startswith(prefix):
                    tok = tok[len(prefix) :].strip()
                    break
            if not tok:
                continue
            ms = re.match(r"^([A-Za-z_\\]\S*?)\[\s*(\d+)\s*:\s*(\d+)\s*\]$", tok)
            if ms:
                base, hi, lo = ms.group(1), int(ms.group(2)), int(ms.group(3))
                step = 1 if hi >= lo else -1
                for i in range(lo, hi + step, step):
                    add(f"{base}[{i}]")
                continue
            if tok in self.all_buses:
                for b in self.all_buses[tok].bit_names():
                    add(b)
                continue
            if tok in self.reg_group_by_name:
                for b in self.reg_group_by_name[tok].bits:
                    add(b)
                continue
            if tok in self.gates:
                add(self.gates[tok].output)
                continue
            add(tok)
        return out

    def group_nets_to_buses(self, nets: Iterable[str]) -> list[str]:
        """Compact a set of bit nets into readable bus/slice notation."""
        by_base: dict[str, list[int]] = defaultdict(list)
        scalars: list[str] = []
        for n in nets:
            if n in CONST_NETS:
                continue
            base, idx = _split_base_index(n)
            if idx is None:
                scalars.append(n)
            else:
                by_base[base].append(idx)
        res = sorted(set(scalars))
        for base in sorted(by_base.keys()):
            idxs = sorted(set(by_base[base]))
            decl = self.all_buses.get(base)
            if decl is not None and len(idxs) == decl.width:
                res.append(f"{base}[{decl.msb}:{decl.lsb}]")
            elif len(idxs) == 1:
                res.append(f"{base}[{idxs[0]}]")
            elif idxs == list(range(idxs[0], idxs[-1] + 1)):
                res.append(f"{base}[{idxs[-1]}:{idxs[0]}]")
            else:
                res.append(f"{base}({len(idxs)}b:{idxs[0]}..{idxs[-1]})")
        return res

    def extract_cone(
        self,
        targets: Iterable[str],
        *,
        stop_nets: Iterable[str] | None = None,
        include_dffs: bool = False,
        target_dff_qs: Iterable[str] | None = None,
        include_async_ctrl: bool = True,
    ) -> ConeProvenance:
        """Trace exact original-gate backward cone from `targets` stopping at PIs, DFFs/latches, or `stop_nets`."""
        t_nets = self.expand_targets(targets)
        stop_set = set(self.expand_targets(stop_nets or ()))
        allow_dff_q = set(self.expand_targets(target_dff_qs or ()))

        comb_gates: set[str] = set()
        dff_gates: set[str] = set()
        alias_bufs: set[str] = set()
        supports: set[str] = set()
        visited_nets: set[str] = set()
        q = deque(t_nets)

        while q:
            net = q.popleft()
            if net in CONST_NETS or net in visited_nets:
                continue
            visited_nets.add(net)
            if net in stop_set and net not in t_nets:
                supports.add(net)
                continue
            drv = self.driver.get(net)
            if drv is None:
                supports.add(net)
                continue
            g = self.gates[drv]
            if g.kind in ("dff", "dlatch"):
                can_enter = include_dffs or (net in allow_dff_q)
                if not can_enter:
                    supports.add(net)
                    continue
                if drv not in dff_gates:
                    dff_gates.add(drv)
                    in_pins = list(g.inputs)
                    if g.kind == "dff" and include_async_ctrl:
                        if g.rn and g.rn not in CONST_NETS:
                            in_pins.append(g.rn)
                        if g.sn and g.sn not in CONST_NETS:
                            in_pins.append(g.sn)
                    elif g.kind == "dlatch":
                        if g.ck and g.ck not in CONST_NETS:
                            in_pins.append(g.ck)
                    for inp in in_pins:
                        if inp in stop_set:
                            supports.add(inp)
                        elif inp not in visited_nets:
                            q.append(inp)
            else:
                if drv in self.alias_buf_set:
                    alias_bufs.add(drv)
                else:
                    comb_gates.add(drv)
                for inp in g.inputs:
                    if inp in CONST_NETS:
                        continue
                    if inp in stop_set:
                        supports.add(inp)
                    elif inp not in visited_nets:
                        q.append(inp)

        all_in_cone = comb_gates | dff_gates | alias_bufs
        t_set = set(t_nets)
        shared: list[str] = []
        for gname in sorted(comb_gates):
            out_n = self.gates[gname].output
            if out_n in t_set:
                continue
            ext_sinks = [sg for sg in self.sinks.get(out_n, ()) if sg not in all_in_cone]
            if ext_sinks or out_n in self.po_bit_set:
                shared.append(gname)

        sup_list = sorted(supports)
        return ConeProvenance(
            target_nets=t_nets,
            stop_nets=stop_set,
            core_comb_gates=sorted(comb_gates),
            core_dff_gates=sorted(dff_gates),
            alias_buf_gates=sorted(alias_bufs),
            shared_fanout_gates=shared,
            support_nets=sup_list,
            support_buses=self.group_nets_to_buses(sup_list),
        )

    def eval_comb(
        self,
        source_vals: dict[str, np.ndarray],
        *,
        gate_subset: list[str] | None = None,
        overrides: dict[str, np.ndarray] | None = None,
    ) -> dict[str, np.ndarray]:
        """Bit-parallel uint64 evaluation of the combinational DAG (or a topologically ordered subset)."""
        sample = next(iter(source_vals.values()), None)
        if sample is None and overrides:
            sample = next(iter(overrides.values()), None)
        n_words = int(sample.shape[0]) if sample is not None else 1
        zero = np.zeros(n_words, dtype=np.uint64)
        ones = np.full(n_words, np.uint64(0xFFFFFFFFFFFFFFFF), dtype=np.uint64)

        vals: dict[str, np.ndarray] = {"1'b0": zero, "1'b1": ones}
        vals.update(source_vals)
        ovr = overrides or {}
        vals.update(ovr)

        order = gate_subset if gate_subset is not None else self.topo_comb
        gates = self.gates
        for gname in order:
            g = gates[gname]
            out = g.output
            if out in ovr:
                continue
            k = g.kind
            ins = g.inputs
            if k == "not":
                vals[out] = ~vals.get(ins[0], zero)
            elif k == "buf":
                vals[out] = vals.get(ins[0], zero)
            elif k == "and":
                acc = vals.get(ins[0], zero)
                for s in ins[1:]:
                    acc = acc & vals.get(s, zero)
                vals[out] = acc
            elif k == "nand":
                acc = vals.get(ins[0], zero)
                for s in ins[1:]:
                    acc = acc & vals.get(s, zero)
                vals[out] = ~acc
            elif k == "or":
                acc = vals.get(ins[0], zero)
                for s in ins[1:]:
                    acc = acc | vals.get(s, zero)
                vals[out] = acc
            elif k == "nor":
                acc = vals.get(ins[0], zero)
                for s in ins[1:]:
                    acc = acc | vals.get(s, zero)
                vals[out] = ~acc
            elif k == "xor":
                acc = vals.get(ins[0], zero)
                for s in ins[1:]:
                    acc = acc ^ vals.get(s, zero)
                vals[out] = acc
            elif k == "xnor":
                acc = vals.get(ins[0], zero)
                for s in ins[1:]:
                    acc = acc ^ vals.get(s, zero)
                vals[out] = ~acc
        return vals

    def sub_topo(self, gate_set: set[str]) -> list[str]:
        if len(gate_set) < 256 and len(self.topo_comb) > 4096:
            # Fast local Kahn toposort avoids scanning 180k gates when cone has only 50 gates!
            indeg: dict[str, int] = {}
            adj: dict[str, list[str]] = defaultdict(list)
            for gname in gate_set:
                g = self.gates[gname]
                deg = 0
                for inp in g.inputs:
                    drv = self.driver.get(inp)
                    if drv is not None and drv in gate_set:
                        adj[drv].append(gname)
                        deg += 1
                indeg[gname] = deg
            q = deque(g for g in gate_set if indeg[g] == 0)
            order: list[str] = []
            while q:
                u = q.popleft()
                order.append(u)
                for v in adj[u]:
                    indeg[v] -= 1
                    if indeg[v] == 0:
                        q.append(v)
            if len(order) < len(gate_set):
                seen = set(order)
                order.extend(g for g in gate_set if g not in seen)
            return order
        return [g for g in self.topo_comb if g in gate_set]

    def eval_cone_exhaustive(
        self,
        cone: ConeProvenance,
        ordered_inputs: list[str],
        *,
        overrides: dict[str, int] | None = None,
    ) -> dict[str, np.ndarray]:
        """Exact exhaustive evaluation for cones with <= 14 support bits (returns uint8 array of length 2^K)."""
        k = len(ordered_inputs)
        if k > 14:
            raise ValueError(f"Exhaustive evaluation capped at 14 bits (got {k})")
        n_pats = 1 << k
        n_words = max(1, (n_pats + 63) // 64)
        idx = np.arange(n_words * 64, dtype=np.uint64)
        src: dict[str, np.ndarray] = {}
        for bit_i, net in enumerate(ordered_inputs):
            bits = ((idx >> np.uint64(bit_i)) & np.uint64(1)).reshape(n_words, 64)
            packed = np.zeros(n_words, dtype=np.uint64)
            for b in range(64):
                packed |= bits[:, b] << np.uint64(b)
            src[net] = packed
        ovr: dict[str, np.ndarray] = {}
        if overrides:
            for net, val in overrides.items():
                ovr[net] = np.full(
                    n_words,
                    np.uint64(0xFFFFFFFFFFFFFFFF) if val else np.uint64(0),
                    dtype=np.uint64,
                )
        sub_order = self.sub_topo(set(cone.core_comb_gates) | set(cone.alias_buf_gates))
        vals = self.eval_comb(src, gate_subset=sub_order, overrides=ovr)
        out: dict[str, np.ndarray] = {}
        for t in cone.target_nets:
            w = vals.get(t, np.zeros(n_words, dtype=np.uint64))
            arr = np.empty(n_words * 64, dtype=np.uint8)
            for b in range(64):
                arr[b::64] = ((w >> np.uint64(b)) & np.uint64(1)).astype(np.uint8)
            out[t] = arr[:n_pats]
        return out


def parse_gate_netlist(path: str | Path) -> GateGraph:
    """Parse a flattened structural Verilog gate-level netlist into a GateGraph."""
    p = Path(path).expanduser().resolve()
    text = p.read_text(encoding="utf-8", errors="ignore")
    stmts = _split_statements(text)

    top_module = "top"
    port_order: list[str] = []
    inputs: dict[str, PortDecl] = {}
    outputs: dict[str, PortDecl] = {}
    wires: dict[str, PortDecl] = {}
    gates: dict[str, Gate] = {}
    gate_order: list[str] = []
    assign_idx = 0

    for st in stmts:
        s = st.strip()
        if not s or s == "endmodule":
            continue
        mh = _MODULE_HDR_RE.match(s)
        if mh:
            top_module = mh.group(1).strip()
            body = mh.group(2).strip()
            if body:
                for tok in body.split(","):
                    t = tok.strip()
                    if not t:
                        continue
                    md = _DECL_RE.match(t)
                    if md:
                        d, msb_s, lsb_s, rest = md.group(1), md.group(2), md.group(3), md.group(4)
                        msb = int(msb_s) if msb_s is not None else None
                        lsb = int(lsb_s) if lsb_s is not None else None
                        pname = rest.strip()
                        port_order.append(pname)
                        decl = PortDecl(pname, d, msb, lsb)
                        if d == "input":
                            inputs[pname] = decl
                        elif d == "output":
                            outputs[pname] = decl
                        else:
                            wires[pname] = decl
                    else:
                        port_order.append(t)
            continue

        md = _DECL_RE.match(s)
        if md:
            d, msb_s, lsb_s, rest = md.group(1), md.group(2), md.group(3), md.group(4)
            msb = int(msb_s) if msb_s is not None else None
            lsb = int(lsb_s) if lsb_s is not None else None
            for raw_name in rest.split(","):
                name = raw_name.strip()
                if not name:
                    continue
                decl = PortDecl(name, d, msb, lsb)
                if d == "input":
                    inputs[name] = decl
                elif d == "output":
                    outputs[name] = decl
                elif d == "wire":
                    wires[name] = decl
            continue

        mp = _PRIM_RE.match(s)
        if mp:
            kind, gname, args_s = mp.group(1), mp.group(2), mp.group(3)
            toks = [_norm_net(t) for t in args_s.split(",") if t.strip()]
            if len(toks) < 2:
                continue
            g = Gate(
                name=gname,
                kind=kind,
                output=toks[0],
                inputs=tuple(toks[1:]),
                raw_line=s + ";",
                cell_type=kind,
            )
            gates[gname] = g
            gate_order.append(gname)
            continue

        ma = _ASSIGN_RE.match(s)
        if ma:
            lhs, rhs = _norm_net(ma.group(1)), _norm_net(ma.group(2))
            gname = f"__assign_{assign_idx}"
            assign_idx += 1
            g = Gate(
                name=gname,
                kind="buf",
                output=lhs,
                inputs=(rhs,),
                raw_line=s + ";",
                cell_type="assign",
            )
            gates[gname] = g
            gate_order.append(gname)
            continue

        mi = _INST_RE.match(s)
        if mi:
            ctype, gname, args_s = mi.group(1), mi.group(2), mi.group(3)
            pins = {k: v.strip() for k, v in _NAMED_PIN_RE.findall(args_s)}
            if pins:
                dff_p = _extract_dff_pins(ctype, pins)
                if dff_p is not None:
                    q, d, ck, rn, sn, qn = dff_p
                    g = Gate(
                        name=gname,
                        kind="dff",
                        output=q,
                        inputs=(d,),
                        raw_line=s + ";",
                        ck=ck,
                        rn=rn,
                        sn=sn,
                        qn=qn,
                        cell_type=ctype,
                    )
                    gates[gname] = g
                    gate_order.append(gname)
                    continue
                lat_p = _extract_dlatch_pins(ctype, pins)
                if lat_p is not None:
                    q, d, en = lat_p
                    g = Gate(
                        name=gname,
                        kind="dlatch",
                        output=q,
                        inputs=(d,),
                        raw_line=s + ";",
                        ck=en,
                        cell_type=ctype,
                    )
                    gates[gname] = g
                    gate_order.append(gname)
                    continue
                comb_p = _extract_named_comb_pins(ctype, pins)
                if comb_p is not None:
                    kind, out, ins = comb_p
                    g = Gate(
                        name=gname,
                        kind=kind,
                        output=out,
                        inputs=ins,
                        raw_line=s + ";",
                        cell_type=ctype,
                    )
                    gates[gname] = g
                    gate_order.append(gname)

    return GateGraph(
        path=str(p),
        top_module=top_module,
        port_order=port_order,
        inputs=inputs,
        outputs=outputs,
        wires=wires,
        gates=gates,
        gate_order=gate_order,
    )
