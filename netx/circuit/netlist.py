"""Gate-level netlist DAG with word (bus) annotations.

Nets are integer ids. Gate types: NOT, BUF, AND, NAND, OR, NOR, XOR, XNOR
(n-ary where meaningful), plus CONST0/CONST1 pseudo-sources.
"""

from __future__ import annotations

from dataclasses import dataclass, field


GATE_TYPES = {"not", "buf", "and", "nand", "or", "nor", "xor", "xnor"}


def ordered_port_names(names, original: tuple[str, ...]) -> tuple[str, ...]:
    """Use the source header order when the emitted interface has the same names."""
    current = tuple(names)
    return original if len(original) == len(current) and set(original) == set(current) else current


@dataclass
class Gate:
    kind: str          # one of GATE_TYPES
    out: int           # net id
    ins: tuple[int, ...]


@dataclass
class Word:
    """A named multi-bit port. bits[i] is the net id of bit i (LSB first)."""

    name: str
    bits: list[int]
    is_input: bool

    @property
    def width(self) -> int:
        return len(self.bits)


@dataclass
class Netlist:
    name: str = "top"
    n_nets: int = 0
    net_names: dict[int, str] = field(default_factory=dict)
    gates: list[Gate] = field(default_factory=list)
    pis: list[int] = field(default_factory=list)     # primary input nets, flat
    pos: list[int] = field(default_factory=list)     # primary output nets, flat
    in_words: list[Word] = field(default_factory=list)
    out_words: list[Word] = field(default_factory=list)
    const0: int | None = None
    const1: int | None = None
    port_order: tuple[str, ...] = ()
    assign_buffers: int = 0

    def formal_port_names(self) -> tuple[str, ...]:
        """Names in the original formal order when this view retains every port."""
        return ordered_port_names((w.name for w in self.in_words + self.out_words), self.port_order)

    # ---- construction helpers -------------------------------------------
    def new_net(self, name: str | None = None) -> int:
        nid = self.n_nets
        self.n_nets += 1
        if name is not None:
            self.net_names[nid] = name
        return nid

    def add_gate(self, kind: str, out: int, ins: tuple[int, ...]) -> None:
        assert kind in GATE_TYPES, kind
        self.gates.append(Gate(kind, out, ins))

    def get_const(self, val: int) -> int:
        """Net that is constant 0/1 (modeled as x AND NOT x style is avoided:
        we keep dedicated nets and the simulator/rewriter special-cases them)."""
        if val:
            if self.const1 is None:
                self.const1 = self.new_net("$const1")
            return self.const1
        if self.const0 is None:
            self.const0 = self.new_net("$const0")
        return self.const0

    # ---- topology --------------------------------------------------------
    # netlists are static after parsing; expensive traversals are memoized
    def driver_map(self) -> dict[int, Gate]:
        d = getattr(self, "_driver_map", None)
        if d is None or len(d) != len(self.gates):
            d = {g.out: g for g in self.gates}
            object.__setattr__(self, "_driver_map", d)
        return d

    def topo_gates(self) -> list[Gate]:
        """Gates in topological order (inputs before users)."""
        cached = getattr(self, "_topo_cache", None)
        if cached is not None and cached[0] == len(self.gates):
            return cached[1]
        order = self._topo_gates_uncached()
        object.__setattr__(self, "_topo_cache", (len(self.gates), order))
        return order

    def _topo_gates_uncached(self) -> list[Gate]:
        driver = self.driver_map()
        order: list[Gate] = []
        state: dict[int, int] = {}  # 0 unvisited, 1 on stack, 2 done
        for root in self.pos:
            if root not in driver:
                continue
            stack = [root]
            while stack:
                net = stack[-1]
                st = state.get(net, 0)
                if st == 2 or net not in driver:
                    stack.pop()
                    if st == 1:
                        state[net] = 2
                        order.append(driver[net])
                    continue
                if st == 0:
                    state[net] = 1
                    g = driver[net]
                    for i in g.ins:
                        if state.get(i, 0) == 0 and i in driver:
                            stack.append(i)
                else:  # st == 1, children done
                    stack.pop()
                    state[net] = 2
                    order.append(driver[net])
        return order

    def fanin_cone(self, roots: list[int], stop: set[int] | frozenset = frozenset()) -> tuple[set[int], list[Gate]]:
        """Nets and gates in the transitive fanin of `roots` (gates topo-ordered).

        Nets in `stop` are leaves: their drivers are not entered.
        """
        driver = {n: g for n, g in self.driver_map().items() if n not in stop} if stop else self.driver_map()
        seen: set[int] = set()
        order: list[Gate] = []
        state: dict[int, int] = {}
        for root in roots:
            stack = [root]
            while stack:
                net = stack[-1]
                seen.add(net)
                st = state.get(net, 0)
                if st == 2 or net not in driver:
                    stack.pop()
                    state[net] = 2
                    continue
                if st == 0:
                    state[net] = 1
                    for i in driver[net].ins:
                        if state.get(i, 0) != 2:
                            stack.append(i)
                else:
                    stack.pop()
                    state[net] = 2
                    order.append(driver[net])
        return seen, order

    def cut(self, targets: list[Word], cuts: list[Word], name: str | None = None) -> "Netlist":
        """The cone of `targets` with every `cuts` bit as a free input.

        Checks on the result hold for all values of the cut words, a sound
        over-approximation of the reachable ones. Primary inputs the cone still
        reaches stay inputs (whole words); targets become the outputs.
        """
        stop = {b for w in cuts for b in w.bits}
        nets, gates = self.fanin_cone([b for w in targets for b in w.bits], stop)
        reached = [w for w in self.in_words if set(w.bits) & nets and not set(w.bits) <= stop]
        view = Netlist(name=name or self.name, n_nets=self.n_nets, net_names=dict(self.net_names),
                       gates=list(gates), const0=self.const0, const1=self.const1)
        view.in_words = [Word(w.name, list(w.bits), True) for w in cuts] + reached
        view.out_words = [Word(w.name, list(w.bits), False) for w in targets]
        view.pis = [b for w in view.in_words for b in w.bits]
        view.pos = [b for w in view.out_words for b in w.bits]
        if len(set(view.pis)) != len(view.pis):
            raise ValueError("cut words overlap each other or a primary input word")
        return view

    def support_pis(self, roots: list[int]) -> set[int]:
        nets, _ = self.fanin_cone(roots)
        return nets & set(self.pis)

    def word_of_net(self) -> dict[int, Word]:
        m: dict[int, Word] = {}
        for w in self.in_words + self.out_words:
            for b in w.bits:
                m[b] = w
        return m

    def stats(self) -> str:
        return (f"{self.name}: {len(self.gates)} gates, "
                f"{len(self.pis)} PI bits / {len(self.in_words)} words, "
                f"{len(self.pos)} PO bits / {len(self.out_words)} words")
