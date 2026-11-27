"""Reusable cut-graph primitives and Assume-Guarantee predicate gating.

Shared by `netx.verify.strategy` (explicit LLM cuts/invariants) and
`netx.verify.word_frontier` (automatic zero-hint topological word-frontier CEC).

Soundness invariant: every cut-view construction preserves exact bit order and
polarity; Assume-Guarantee predicates bind strictly to full-width exact cut/PI
bit vectors and reject malformed or unsafe Verilog fragments fail-closed.
"""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from netx.circuit.netlist import Gate, Netlist, Word
from .cec import YOSYS
from .telemetry import _yosys_mod_to_netlist


_MULTI_WIRE_DECL_RE = re.compile(r"\bwire\s+(?:signed\s+)?\[(\d+):(\d+)\]\s+([A-Za-z_]\w*)")
_UNSAFE_PRED_RE = re.compile(
    r"(?:`|\b(?:module|endmodule|function|endfunction|task|endtask|always|initial|reg|wire|assign|include)\b|;)"
)
_SYSTEM_CALL_RE = re.compile(r"\$(?!signed\b|unsigned\b)[A-Za-z_]\w*")


def has_multi_word_candidates(cand_verilog: str, *, min_wires: int = 4, min_width: int = 4) -> bool:
    """Fast O(n) pre-screen: does candidate RTL declare >= min_wires internal multi-bit buses?"""
    found: set[str] = set()
    for hi, lo, nm in _MULTI_WIRE_DECL_RE.findall(cand_verilog):
        if abs(int(hi) - int(lo)) + 1 >= min_width:
            found.add(nm)
            if len(found) >= min_wires:
                return True
    return False


class SignedUF:
    """Signed Union-Find for merging overlapping proved `(orig, cand, polarity)` cut classes."""

    def __init__(self) -> None:
        self.parent: dict[tuple[str, int], tuple[str, int]] = {}
        self.parity: dict[tuple[str, int], int] = {}

    def find(self, x: tuple[str, int]) -> tuple[tuple[str, int], int]:
        if x not in self.parent:
            self.parent[x] = x
            self.parity[x] = 0
            return x, 0
        path: list[tuple[str, int]] = []
        cur = x
        while self.parent[cur] != cur:
            path.append(cur)
            cur = self.parent[cur]
        root_n = cur
        acc = 0
        for node in reversed(path):
            acc ^= self.parity[node]
            self.parent[node] = root_n
            self.parity[node] = acc
        return root_n, (self.parity[x] if x != root_n else 0)

    def union(self, x: tuple[str, int], y: tuple[str, int], pol: int) -> bool:
        rx, px = self.find(x)
        ry, py = self.find(y)
        if rx == ry:
            return (px ^ py) == (pol & 1)
        self.parent[ry] = rx
        self.parity[ry] = px ^ py ^ (pol & 1)
        return True


def merge_cut_groups(
    up_names: list[str],
    proved_o: dict[str, list[list[tuple[int, bool]]]],
    proved_c: dict[str, list[int]],
) -> tuple[list[tuple[str, list[list[tuple[int, bool]]]]], list[tuple[str, list[list[tuple[int, bool]]]]]]:
    """Merge overlapping proved cuts into signed equivalence classes so shared nodes get one free PI."""
    uf = SignedUF()
    active_nodes: set[tuple[str, int]] = set()
    for u in up_names:
        for o_targets, cb in zip(proved_o.get(u, ()), proved_c.get(u, ())):
            c_key = ("c", cb)
            active_nodes.add(c_key)
            for onid, inv in o_targets:
                o_key = ("o", onid)
                active_nodes.add(o_key)
                if not uf.union(c_key, o_key, 1 if inv else 0):
                    return [], []
    comps: dict[tuple[str, int], tuple[list[tuple[int, bool]], list[tuple[int, bool]]]] = {}
    for node in sorted(active_nodes):
        r, p = uf.find(node)
        comps.setdefault(r, ([], []))[0 if node[0] == "o" else 1].append((node[1], bool(p)))
    o_list: list[list[tuple[int, bool]]] = []
    c_list: list[list[tuple[int, bool]]] = []
    for r in sorted(comps):
        os_l, cs_l = comps[r]
        if os_l and cs_l:
            o_list.append(os_l)
            c_list.append(cs_l)
    return ([("merged", o_list)] if o_list else []), ([("merged", c_list)] if c_list else [])


def build_multi_cut_view(
    nl: Netlist,
    target_words: list[Word],
    cut_groups: list[tuple[str, list[list[tuple[int, bool]]]]],
    exact_subs: dict[int, tuple] | None = None,
    *,
    drv: dict[int, Gate] | None = None,
    pi_words_ordered: list[Word] | None = None,
) -> Netlist:
    """Build an abstract miter view substituting proved cut equivalence classes and exact const/PIs."""
    if drv is None:
        drv = nl.driver_map()
    next_nid = nl.n_nets
    c0 = nl.const0 if nl.const0 is not None else next_nid
    if nl.const0 is None:
        next_nid += 1
    c1 = nl.const1 if nl.const1 is not None else next_nid
    if nl.const1 is None:
        next_nid += 1
    base_in_words = pi_words_ordered if pi_words_ordered is not None else nl.in_words
    in_words = [Word(w.name, list(w.bits), True) for w in base_in_words]
    node_to_cut: dict[int, tuple[int, bool]] = {}
    for nm, bit_targets in cut_groups:
        cut_pis: list[int] = []
        for targets in bit_targets:
            fpi = next_nid
            next_nid += 1
            cut_pis.append(fpi)
            for nid, inv in targets:
                if nid not in node_to_cut:
                    node_to_cut[nid] = (fpi, inv)
        in_words.append(Word(f"__cut_{nm}", cut_pis, True))
    exact_subs = exact_subs or {}
    state: dict[int, int] = {}
    local_gates: list[Gate] = []
    cut_needed: set[int] = set()
    exact_needed: set[int] = set()
    for w in target_words:
        for b in w.bits:
            if b in node_to_cut:
                cut_needed.add(b)
                continue
            if b in exact_subs:
                exact_needed.add(b)
                continue
            if state.get(b, 0) == 2 or b not in drv:
                continue
            stack = [b]
            while stack:
                u = stack[-1]
                st = state.get(u, 0)
                if st == 2:
                    stack.pop()
                    continue
                if st == 0:
                    state[u] = 1
                    for inp in drv[u].ins:
                        if inp in node_to_cut:
                            cut_needed.add(inp)
                        elif inp in exact_subs:
                            exact_needed.add(inp)
                        elif state.get(inp, 0) == 0 and inp in drv:
                            stack.append(inp)
                else:
                    stack.pop()
                    state[u] = 2
                    local_gates.append(drv[u])
    extra_gates: list[Gate] = [
        Gate("not" if node_to_cut[n][1] else "buf", n, (node_to_cut[n][0],))
        for n in sorted(cut_needed)
    ]
    for n in sorted(exact_needed):
        sub = exact_subs[n]
        if sub[0] == "const":
            extra_gates.append(Gate("buf", n, (c1 if sub[1] else c0,)))
        else:
            extra_gates.append(Gate("not" if sub[2] else "buf", n, (sub[1],)))
    pis = [b for w in in_words for b in w.bits]
    pos = [b for w in target_words for b in w.bits]
    return Netlist(
        "mcut", next_nid, dict(nl.net_names), extra_gates + local_gates,
        pis, pos, in_words, target_words, c0, c1,
    )


def strip_not_buf(nid: int, drv: dict[int, Gate]) -> tuple[int, bool]:
    inv = False
    cur = nid
    while True:
        g = drv.get(cur)
        if g is None:
            break
        if g.kind == "not":
            inv = not inv
            cur = g.ins[0]
        elif g.kind == "buf":
            cur = g.ins[0]
        else:
            break
    return cur, inv


def dedup_not_buf(hits: list[tuple[int, bool]], drv: dict[int, Gate]) -> list[tuple[int, bool]]:
    canon: dict[int, bool] = {}
    for nid, inv in hits:
        base, binv = strip_not_buf(nid, drv)
        canon.setdefault(base, inv ^ binv)
    return list(canon.items())


def filter_support_bounded(
    proved_hits: list[tuple[int, bool]],
    ov_ref: Netlist,
    orig_drv: dict[int, Gate],
    orig_level: dict[int, int],
) -> list[tuple[int, bool]]:
    """Retain Pareto-minimal support copies; discard downstream don't-care/cancellation ghosts."""
    canon = dict(dedup_not_buf(proved_hits, orig_drv))
    if len(canon) <= 1:
        return list(canon.items())
    sups = {b: ov_ref.support_pis([b]) for b in canon}
    min_lvl = min(orig_level.get(b, 0) for b in canon)
    bases = sorted(canon.keys(), key=lambda b: (len(sups[b]), orig_level.get(b, 0)))
    kept: list[tuple[int, bool]] = []
    kept_set: set[int] = set()
    for b in bases:
        if any(sups[u] < sups[b] for u in kept_set):
            continue
        if kept_set:
            drop = False
            seen = {b}
            stk = [b]
            while stk and not drop:
                u = stk.pop()
                g = orig_drv.get(u)
                if g is None:
                    continue
                for inp in g.ins:
                    if inp in kept_set:
                        if not (sups[b] <= sups[inp]):
                            drop = True
                            break
                    elif inp not in seen and orig_level.get(inp, 0) >= min_lvl:
                        seen.add(inp)
                        stk.append(inp)
            if drop:
                continue
        kept.append((b, canon[b]))
        kept_set.add(b)
    return kept


def validate_predicate_expr(expr_text: str) -> str:
    """Validate a pure combinational Verilog Boolean predicate expression."""
    if not isinstance(expr_text, str):
        raise ValueError("predicate expression must be a string")
    text = expr_text.strip()
    if not 1 <= len(text) <= 16384:
        raise ValueError("predicate expression length must be 1..16384")
    if _UNSAFE_PRED_RE.search(text) or _SYSTEM_CALL_RE.search(text):
        raise ValueError("predicate expression contains disallowed Verilog syntax")
    return text


def _elaborate_predicate_netlist(
    port_widths: list[tuple[str, int]],
    expr_text: str,
    timeout: float,
) -> Netlist | None:
    """Lower a 1-bit combinational Verilog predicate over `port_widths` into a Netlist."""
    if timeout <= 0.2:
        return None
    expr = validate_predicate_expr(expr_text)
    port_decls = []
    for name, width in port_widths:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name) or width <= 0:
            return None
        if width == 1:
            port_decls.append(f"input wire {name}")
        else:
            port_decls.append(f"input wire [{width - 1}:0] {name}")
    port_decls.append("output wire __ag_out")
    vsrc = (
        f"module __ag_pred({', '.join(port_decls)});\n"
        f"assign __ag_out = ({expr}) ? 1'b1 : 1'b0;\n"
        "endmodule\n"
    )
    with tempfile.TemporaryDirectory(prefix="netx-ag-pred-") as td:
        root = Path(td)
        (root / "pred.v").write_text(vsrc)
        cmd = (
            "read_verilog -sv pred.v; hierarchy -check -top __ag_pred; "
            "proc; flatten -noscopeinfo; opt; techmap; aigmap; opt_clean; "
            "write_json pred.json"
        )
        try:
            r = subprocess.run(
                [YOSYS, "-Q", "-q", "-p", cmd],
                cwd=root, capture_output=True, text=True, timeout=timeout,
            )
            if r.returncode != 0 or not (root / "pred.json").is_file():
                return None
            mod = json.loads((root / "pred.json").read_bytes()).get("modules", {}).get("__ag_pred")
            if mod is None:
                return None
            parsed = _yosys_mod_to_netlist(mod)
            if parsed is None:
                return None
            pred_nl, _ = parsed
            return pred_nl
        except (OSError, ValueError, subprocess.SubprocessError):
            return None


def _splice_predicate(
    base_nl: Netlist,
    pred_nl: Netlist,
    port_bit_bindings: dict[str, list[tuple[int, bool]]],
) -> tuple[Netlist, int]:
    """Splice `pred_nl` into a copy of `base_nl` by wiring each predicate input port to `port_bit_bindings`.

    Each entry in `port_bit_bindings[port_name]` is `(net_id_in_base, inverted)` (LSB first).
    Returns `(new_nl, pred_output_net_id)`.
    """
    next_nid = base_nl.n_nets
    gates = list(base_nl.gates)
    c0 = base_nl.const0
    if c0 is None:
        c0 = next_nid
        next_nid += 1
    c1 = base_nl.const1
    if c1 is None:
        c1 = next_nid
        next_nid += 1

    remap: dict[int, int] = {}
    if pred_nl.const0 is not None:
        remap[pred_nl.const0] = c0
    if pred_nl.const1 is not None:
        remap[pred_nl.const1] = c1

    inv_cache: dict[int, int] = {}
    for w in pred_nl.in_words:
        binding = port_bit_bindings.get(w.name)
        if binding is None or len(binding) != w.width:
            raise ValueError(f"predicate port {w.name!r} width mismatch or missing binding")
        for pb, (base_nid, inv) in zip(w.bits, binding):
            if inv:
                if base_nid not in inv_cache:
                    t = next_nid
                    next_nid += 1
                    gates.append(Gate("not", t, (base_nid,)))
                    inv_cache[base_nid] = t
                remap[pb] = inv_cache[base_nid]
            else:
                remap[pb] = base_nid

    for g in pred_nl.topo_gates():
        mapped_ins = tuple(remap[i] for i in g.ins)
        out_id = next_nid
        next_nid += 1
        remap[g.out] = out_id
        gates.append(Gate(g.kind, out_id, mapped_ins))

    out_bit = remap[pred_nl.out_words[0].bits[0]]
    new_nl = Netlist(
        base_nl.name, next_nid, dict(base_nl.net_names), gates,
        list(base_nl.pis), list(base_nl.pos),
        list(base_nl.in_words), list(base_nl.out_words), c0, c1,
    )
    return new_nl, out_bit


def gate_view_by_predicate(
    view: Netlist,
    guard_expr: str,
    port_bit_bindings: dict[str, list[tuple[int, bool]]],
    timeout: float,
) -> Netlist | None:
    """Gate every output bit of `view` by `guard_expr`: `y'_j = guard & y_j`.

    Under this transformation, `gate(o_view, G) ≡ gate(c_view, G)` holds over all
    unconstrained inputs iff `G => (o_view ≡ c_view)`!
    """
    port_widths = [(nm, len(bits)) for nm, bits in port_bit_bindings.items() if bits]
    pred_nl = _elaborate_predicate_netlist(port_widths, guard_expr, timeout)
    if pred_nl is None:
        return None
    spliced, g_bit = _splice_predicate(view, pred_nl, port_bit_bindings)
    next_nid = spliced.n_nets
    gates = list(spliced.gates)
    new_out_words: list[Word] = []
    new_pos: list[int] = []
    for w in spliced.out_words:
        g_bits: list[int] = []
        for b in w.bits:
            out_n = next_nid
            next_nid += 1
            gates.append(Gate("and", out_n, (g_bit, b)))
            g_bits.append(out_n)
            new_pos.append(out_n)
        new_out_words.append(Word(w.name, g_bits, False))
    return Netlist(
        spliced.name, next_nid, spliced.net_names, gates,
        spliced.pis, new_pos, spliced.in_words, new_out_words,
        spliced.const0, spliced.const1,
    )


def build_invariant_obligation_views(
    cand_cone_view: Netlist,
    inv_expr: str,
    up_guard_expr: str | None,
    port_bit_bindings: dict[str, list[tuple[int, bool]]],
    timeout: float,
) -> tuple[Netlist, Netlist] | None:
    """Build `(lhs_view, const1_view)` checking `(up_guard => inv_expr) ≡ 1'b1`.

    `port_bit_bindings` maps every PI word, every active upstream cut name, AND the
    target cut's own name (bound to `cand_cone_view`'s actual output bits!) to exact
    bit vectors inside `cand_cone_view`.
    """
    expr = f"(!({up_guard_expr})) || ({inv_expr})" if up_guard_expr else inv_expr
    port_widths = [(nm, len(bits)) for nm, bits in port_bit_bindings.items() if bits]
    pred_nl = _elaborate_predicate_netlist(port_widths, expr, timeout)
    if pred_nl is None:
        return None
    spliced, ok_bit = _splice_predicate(cand_cone_view, pred_nl, port_bit_bindings)
    out_w = Word("__ag_inv_ok", [ok_bit], False)
    lhs = Netlist(
        "ag_inv_lhs", spliced.n_nets, spliced.net_names, spliced.gates,
        spliced.pis, [ok_bit], spliced.in_words, [out_w],
        spliced.const0, spliced.const1,
    )
    rhs_out = Word("__ag_inv_ok", [spliced.const1], False)
    rhs = Netlist(
        "ag_inv_rhs", spliced.n_nets, dict(spliced.net_names), [],
        list(spliced.pis), [spliced.const1], list(spliced.in_words), [rhs_out],
        spliced.const0, spliced.const1,
    )
    return lhs, rhs
