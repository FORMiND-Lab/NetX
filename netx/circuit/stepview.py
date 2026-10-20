"""Arbitrary-state step view of a sequential gate-level netlist.

The view comes from the checker's own step graph (`step_model`), so state
indices are the ones a named_state_map.json uses. Each state bit becomes a
1-bit input word named after its Q net and a `<q>.next` output word with its
next-state function; ports keep their contract names and the clock is not an
input. Checks on this view hold for every current state, not only reachable
ones; they never replace the reset-based equivalence check.

An asynchronously reset flop's reset is folded into its next state, which is
its value after the next clock edge. Outputs read the stored state, so while
such a reset is asserted the view differs from the flop, which already shows
its reset value; the state table names each async reset net and the D net
before folding.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import tempfile

from ..verify.sequential import STEP_STATES, step_model
from .netlist import Netlist, Word

# Next state of each flip-flop kind from D and its async reset R, as (gate,
# invert R): PN0 = D & R, PN1 = D | ~R, PP0 = D & ~R, PP1 = D | R.
ASYNC_RESET = {"$_DFF_PN0_": ("and", False), "$_DFF_PN1_": ("or", True),
               "$_DFF_PP0_": ("and", True), "$_DFF_PP1_": ("or", False)}


def bit_names(module: dict) -> dict:
    """A readable name per bit, `name[i]` for vectors.

    The netlist's own wires come first; flattening also creates public
    `<cell>.<pin>` aliases. Nets inside a library cell only have generated
    names (which embed the cells.v path), so they become `<cell>.t<k>`.
    """
    names = {}
    internal: dict = {}
    rank = lambda item: (bool(item[1].get("hide_name")), "." in item[0])
    for name, wire in sorted(module["netnames"].items(), key=rank):
        for i, bit in enumerate(wire["bits"]):
            if not isinstance(bit, int) or bit in names:
                continue
            if wire.get("hide_name"):
                match = re.match(r"\$flatten\\([^.]+)\.", name)
                cell = match.group(1) if match else "net"
                internal[cell] = internal.get(cell, 0) + 1
                names[bit] = f"{cell}.t{internal[cell]}"
            else:
                names[bit] = name if len(wire["bits"]) == 1 else f"{name}[{i}]"
    return names


def state_name(name: str, taken: set) -> str:
    """An identifier for a state word, which expressions must be able to
    name and which must differ from every port: a flop driving port bit
    `p0[3]` becomes `p0_3`, one driving 1-bit port `q` becomes `q_state`."""
    base = re.sub(r"\W", "_", name).strip("_") or "state"
    if base[0].isdigit():
        base = "s_" + base
    candidate, k = base, 1
    while candidate in taken:
        candidate = f"{base}_state" + (str(k) if k > 1 else "")
        k += 1
    taken.add(candidate)
    return candidate


def load_step_view(netlist: Path, cells: Path | None, contract: dict, timeout: float = 600):
    """Returns (Netlist, states); states[i] describes checker state index i."""
    with tempfile.TemporaryDirectory(prefix="netx-step-view-") as directory:
        module, states = step_model(Path(netlist), Path(directory), "view", top="original", cells=cells,
                                    remaining=lambda: timeout)
    clock = contract.get("clock")
    names = bit_names(module)
    nl = Netlist(name="step")
    nets: dict = {}

    def net(bit):
        if bit in ("0", "1"):
            return nl.get_const(int(bit))
        if bit in ("x", "z"):
            raise ValueError("undefined bits are outside the step view's two-state scope")
        if bit not in nets:
            nets[bit] = nl.new_net(names.get(bit, f"b{bit}"))
        return nets[bit]

    clock_bits = set(module["ports"][clock]["bits"]) if clock else set()
    for cell in module["cells"].values():
        kind, pins = cell["type"], {p: v[0] for p, v in cell["connections"].items()}
        if kind in STEP_STATES:
            continue
        if clock_bits & set(pins.values()):
            raise ValueError("the clock is used as data; such designs are excluded")
        if kind == "$_MUX_":
            low, high, select = net(pins["A"]), net(pins["B"]), net(pins["S"])
            inverted, a, b = nl.new_net(), nl.new_net(), nl.new_net()
            nl.add_gate("not", inverted, (select,))
            nl.add_gate("and", a, (low, inverted))
            nl.add_gate("and", b, (high, select))
            nl.add_gate("or", net(pins["Y"]), (a, b))
        else:
            gate = {"$_NOT_": "not", "$_AND_": "and", "$_OR_": "or", "$_XOR_": "xor", "$_XNOR_": "xnor"}.get(kind)
            if gate is None:
                raise ValueError(f"step graph contains unsupported cell {kind}")
            ins = (net(pins["A"]),) if gate == "not" else (net(pins["A"]), net(pins["B"]))
            nl.add_gate(gate, net(pins["Y"]), ins)
    for port, info in module["ports"].items():
        if port == clock:
            continue
        is_input = info["direction"] == "input"
        word = Word(port, [net(b) for b in info["bits"]], is_input)
        (nl.in_words if is_input else nl.out_words).append(word)
    table = []
    taken = set(names.values()) | set(module["ports"])
    for index, cell in enumerate(states):
        pins = {p: v[0] for p, v in cell["connections"].items()}
        q_net = names.get(pins["Q"], f"state{index}")
        plain = re.fullmatch(r"[A-Za-z_]\w*", q_net) and q_net not in module["ports"]
        name = q_net if plain else state_name(q_net, taken)
        nl.in_words.append(Word(name, [net(pins["Q"])], True))
        nxt = net(pins["D"])
        reset_info = {}
        if cell["type"] in ASYNC_RESET:
            op, invert = ASYNC_RESET[cell["type"]]
            reset = net(pins["R"])
            # $_DFF_<clock><reset polarity><reset value>_
            reset_info = {"async_reset": {"net": nl.net_names[reset], "active": int(cell["type"][7] == "P"),
                                          "value": int(cell["type"][8]), "d": nl.net_names[nxt]}}
            if invert:
                inverted = nl.new_net()
                nl.add_gate("not", inverted, (reset,))
                reset = inverted
            combined = nl.new_net()
            nl.add_gate(op, combined, (nxt, reset))
            nxt = combined
        nl.out_words.append(Word(name + ".next", [nxt], False))
        init = next((w.get("attributes", {}).get("init") for w in module["netnames"].values()
                     if w["bits"] == [pins["Q"]] and w.get("attributes", {}).get("init")), None)
        table.append({"index": index, "q": name, "kind": cell["type"], "init": init}
                     | ({"net": q_net} if q_net != name else {}) | reset_info)
    nl.pis = [b for w in nl.in_words for b in w.bits]
    nl.pos = [b for w in nl.out_words for b in w.bits]
    return nl, table


def read_contract(netlist: Path) -> dict:
    """contract.json beside the netlist, or the `// NETX CONTRACT` header of a published one."""
    beside = Path(netlist).with_name("contract.json")
    if beside.is_file():
        return json.loads(beside.read_text())
    first = Path(netlist).read_text().split("\n", 2)
    if first[0].startswith("// NETX CONTRACT "):
        return json.loads(first[0][len("// NETX CONTRACT "):])
    raise ValueError("no contract.json beside the netlist")
