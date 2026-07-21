"""ICCAD-2021 CAD Contest Problem A: Functional ECO with Behavioral Change
Guidance — adapter onto NetX's ECO flow.

Inputs per case: R1.v (old spec), R2.v (new spec), G1.v (implementation,
synthesized+optimized from R1, so G1 == R1).  Goal: emit patch.v (module
`top_eco`) that rectifies some wire(s) of G1 so the patched G1 == R2, minimising
patch size.  This is *rectification at an existing signal*: unlike the 2017
undriven-target format, the target wire already has a driver we replace.

Key reuse: NetX's `EcoSession` auto-detects any **undriven** net as a target.
So to rectify an existing wire `o` we emit G1 with `o`'s driver removed — `o`
becomes undriven and the whole existing pipeline (rectify / SAT support
validation / min patch / CEC) applies unchanged.  R1 is behavioral-change
guidance: since G1 == R1, the R1->R2 diff localises which region changed and
thus which targets to try first.
"""

from __future__ import annotations

import os
import tempfile

from ..circuit.verilog import parse_verilog_file
from ..circuit.netlist import Netlist


# --------------------------------------------------------------------------- #
#  Full structural emit (optionally leaving one net undriven = the target)     #
# --------------------------------------------------------------------------- #
def emit_full(nl: Netlist, omit_out: int | None = None,
              module: str = "top") -> str:
    """Emit every gate of `nl` as structural Verilog.  If `omit_out` is given,
    the gate driving that net is skipped, so the net is left undriven (a NetX
    ECO target)."""
    pi_ref = {b: (f"{w.name}[{i}]" if w.width > 1 else w.name)
              for w in nl.in_words for i, b in enumerate(w.bits)}
    pi_bits = set(pi_ref)
    po_bits = {b for w in nl.out_words for b in w.bits}

    def ref(n: int) -> str:                      # net -> a wire expression
        if n in pi_ref:
            return pi_ref[n]
        if n == nl.const0:
            return "1'b0"
        if n == nl.const1:
            return "1'b1"
        return f"w{n}"

    lines = [f"module {module}("
             + ", ".join(w.name for w in nl.in_words + nl.out_words) + ");"]
    for w in nl.in_words:
        rng = f"[{w.width - 1}:0] " if w.width > 1 else ""
        lines.append(f"  input {rng}{w.name};")
    for w in nl.out_words:
        rng = f"[{w.width - 1}:0] " if w.width > 1 else ""
        lines.append(f"  output {rng}{w.name};")
    # a wire for every gate output (drives internal nets and, via assign, POs)
    for g in nl.gates:
        if g.out not in pi_bits:
            lines.append(f"  wire w{g.out};")
    # gates, in topological order (2021 netlists are not topo-sorted)
    from ..sat.engine import Tseitin
    driven = set()
    for g in Tseitin._topo(nl):
        if omit_out is not None and g.out == omit_out:
            continue
        ins = ", ".join(ref(i) for i in g.ins)
        lines.append(f"  {g.kind} g{g.out}(w{g.out}, {ins});")
        driven.add(g.out)
    # drive PO ports from their driver wire (skip the omitted target -> undriven)
    for w in nl.out_words:
        for i, b in enumerate(w.bits):
            if b == omit_out:
                continue
            sel = f"[{i}]" if w.width > 1 else ""
            src = f"w{b}" if b in driven else ("1'b0" if b not in pi_bits
                                               else ref(b))
            lines.append(f"  assign {w.name}{sel} = {src};")
    lines.append("endmodule")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
#  Case container + candidate-target selection                                 #
# --------------------------------------------------------------------------- #
class Case2021:
    def __init__(self, case_dir: str):
        self.dir = case_dir
        self.r1 = parse_verilog_file(os.path.join(case_dir, "r1.v"))
        self.r2 = parse_verilog_file(os.path.join(case_dir, "r2.v"))
        self.g1 = parse_verilog_file(os.path.join(case_dir, "g1.v"))
        self.name = os.path.basename(case_dir.rstrip("/"))

    def _po_bits(self, nl):
        return {w.name: w.bits for w in nl.out_words}

    def differing_pos(self) -> list[str]:
        """PO words where G1 and R2 differ (exact SAT miter)."""
        from ..sat.equiv import differing_outputs
        return differing_outputs(self.g1, self.r2)

    @staticmethod
    def _map_pi(nl, stim):
        return {b: stim[(w.name, i)] for w in nl.in_words
                for i, b in enumerate(w.bits) if (w.name, i) in stim}

    def candidate_targets(self, diff_pos: list[str]) -> list[int]:
        """Gate-output nets in the fanin cone of the differing POs (the region
        the ECO must touch), outputs-first."""
        roots = [b for w in self.g1.out_words if w.name in diff_pos
                 for b in w.bits]
        nets, cone = self.g1.fanin_cone(roots)
        # order: PO bits first, then by reverse-topo (closer to outputs first)
        order = [g.out for g in reversed(cone)]
        return order


# --------------------------------------------------------------------------- #
#  Solve: rectify one target, patch, verify, size                              #
# --------------------------------------------------------------------------- #
def _session_for_target(case: "Case2021", target_net: int, tmp: str):
    """EcoSession with impl = G1 minus target's driver (target undriven)."""
    from .session import EcoSession
    gp = os.path.join(tmp, "g1_mod.v")
    rp = os.path.join(tmp, "r2.v")
    open(gp, "w").write(emit_full(case.g1, omit_out=target_net))
    open(rp, "w").write(emit_full(case.r2))
    return EcoSession(gp, rp)


def solve_target(case: "Case2021", target_net: int, budget_s: float = 120.0):
    """Try to rectify a single existing wire.  Returns dict with patch + sizes
    or None if infeasible / no verified patch."""
    from .optimal import optimal_support
    from .patchgen import _realize_verified, _patch_module, _abc_stats
    from ..verify.cec import _to_aig
    tname = case.g1.net_names.get(target_net, str(target_net))
    tmp = tempfile.mkdtemp(prefix="netx21_")
    s = _session_for_target(case, target_net, tmp)
    if tname not in s.targets:
        return None                              # not detected as undriven
    s._cur_target = tname
    sup, _cost, opt = optimal_support(s, tname, budget_s=budget_s)
    if sup is None:
        return None                              # single-target infeasible
    patch = _realize_verified(s, tname, sup, 60.0)
    if patch is None:
        return None
    # patch size (optimized AIG nodes)
    aig = 0
    if patch.ops:
        vp = os.path.join(tmp, "p.v"); ap = os.path.join(tmp, "p.aig")
        open(vp, "w").write(_patch_module(patch))
        _to_aig(vp, ap, "patch", 120.0)
        aig = _abc_stats(ap).get("aig_nodes") or 0
    # _realize_verified already abc-CEC'd patched-G1 == R2; patch_v is a faithful
    # re-serialisation of the same gate ops
    patch_v = emit_patch(patch, [tname])
    return {"target": tname, "support": sup, "n_support": len(sup),
            "aig_nodes": aig, "raw_gates": len(patch.ops),
            "proven_optimal_support": opt, "patch": patch,
            "patch_v": patch_v, "cec": "equiv", "session": s}


def emit_single_output(nl: Netlist, bit_net: int, port: str = "po",
                       omit: bool = False, module: str = "top") -> str:
    """Emit the whole netlist but with a single 1-bit output `port` driven by
    `bit_net`.  All other logic stays (as candidate signals).  If `omit`, the
    driver of `bit_net` is dropped so `port` is left undriven (the ECO target).
    Uses the same `w<netid>` naming as emit_full so support names are shared."""
    from ..sat.engine import Tseitin
    pi_ref = {b: (f"{w.name}[{i}]" if w.width > 1 else w.name)
              for w in nl.in_words for i, b in enumerate(w.bits)}
    pi_bits = set(pi_ref)

    def ref(n):
        if n == bit_net:            # the single output net is the port itself
            return port
        if n in pi_ref:
            return pi_ref[n]
        if n == nl.const0:
            return "1'b0"
        if n == nl.const1:
            return "1'b1"
        return f"w{n}"

    lines = [f"module {module}({', '.join([w.name for w in nl.in_words] + [port])});"]
    for w in nl.in_words:
        rng = f"[{w.width - 1}:0] " if w.width > 1 else ""
        lines.append(f"  input {rng}{w.name};")
    lines.append(f"  output {port};")
    for g in nl.gates:
        if g.out not in pi_bits and g.out != bit_net:
            lines.append(f"  wire w{g.out};")
    for g in Tseitin._topo(nl):
        if omit and g.out == bit_net:
            continue                # leave the output port `port` undriven
        ins = ", ".join(ref(i) for i in g.ins)
        lines.append(f"  {g.kind} g{g.out}({ref(g.out)}, {ins});")
    lines.append("endmodule")
    return "\n".join(lines)


def _differing_bits(case: "Case2021"):
    """Exact per-bit diff (word, idx, g1_net, r2_net) — general SAT miter."""
    from ..sat.equiv import differing_bits
    return differing_bits(case.g1, case.r2)


def _verified_matches(case: "Case2021", lanes: int = 64) -> dict:
    """{r2_net: (g1_net, inverted)} for R2 wires that are *provably* equal (or
    complementary) to a G1 wire.  Simulation proposes candidates by signature;
    a shared-PI SAT miter verifies each, so no false match survives.  These are
    the frontier leaves for copying R2's changed logic onto existing G1 wires."""
    import numpy as np
    from ..circuit.sim import simulate
    from ..sat.engine import Tseitin, SatSolver
    rng = np.random.default_rng(0)
    stim = {(w.name, i): rng.integers(0, 1 << 63, size=lanes, dtype=np.uint64)
            for w in case.g1.in_words for i in range(w.width)}

    def mp(nl):
        return {b: stim[(w.name, i)] for w in nl.in_words
                for i, b in enumerate(w.bits) if (w.name, i) in stim}
    gv = simulate(case.g1, mp(case.g1), lanes)
    rv = simulate(case.r2, mp(case.r2), lanes)
    mask = (1 << 64) - 1

    def sg(a):
        return tuple(int(x) for x in a)
    g1_by = {}
    for n, a in gv.items():
        g1_by.setdefault(sg(a), n)
    cand = {}                                    # r2_net -> (g1_net, inv) by sim
    for n, a in rv.items():
        s = sg(a)
        if s in g1_by:
            cand[n] = (g1_by[s], False)
        elif tuple(x ^ mask for x in s) in g1_by:
            cand[n] = (g1_by[tuple(x ^ mask for x in s)], True)
    # SAT-verify each candidate over a shared-input miter
    enc = Tseitin()
    by = {}
    for w in case.g1.in_words:
        for i in range(w.width):
            by[(w.name, i)] = enc.cnf.new_var()
    gpi = {b: by[(w.name, i)] for w in case.g1.in_words
           for i, b in enumerate(w.bits)}
    rpi = {b: by[(w.name, i)] for w in case.r2.in_words
           for i, b in enumerate(w.bits) if (w.name, i) in by}
    gl = enc.encode(case.g1, gpi)
    rl = enc.encode(case.r2, rpi)
    checks = {}
    for r2net, (g1net, inv) in cand.items():
        d = enc.cnf.new_var()                    # d <-> (g1 XOR r2)
        enc.cnf.gate_xor2(d, gl[g1net], rl[r2net])
        checks[r2net] = (d, inv)
    solver = SatSolver(enc.cnf)
    verified = {}
    for r2net, (d, inv) in checks.items():
        # inv=False: g1==r2  -> d never true; inv=True: g1==~r2 -> d never false
        probe = -d if inv else d
        if solver.solve([probe]) is False:
            verified[r2net] = cand[r2net]
    return verified


def _forward_reachable(nl: Netlist, seeds: set) -> set:
    """All nets transitively driven-from `seeds` (their fanout), inclusive."""
    fanout = {}
    for g in nl.gates:
        for i in g.ins:
            fanout.setdefault(i, []).append(g.out)
    seen, stack = set(seeds), list(seeds)
    while stack:
        n = stack.pop()
        for m in fanout.get(n, ()):
            if m not in seen:
                seen.add(m); stack.append(m)
    return seen


def _exact_patch(session, target, support_names):
    """Build the target's function EXACTLY via the general SAT resynthesis
    engine (truth table over the validated support), bypassing simulation —
    needed when a bit's onset is too rare for sampling.  Returns a Patch, or
    None if the support is too wide to enumerate."""
    from .session import Patch
    from .formal_inc import _resynth
    r, id2name = _resynth(session, target)
    name2id = {v: k for k, v in id2name.items()}
    sup_ids = [name2id[n] for n in support_names]
    minterms = r.exact_function(sup_ids, max_support=18)   # tuples over support
    if minterms is None:
        return None                               # too wide
    if not minterms:
        return session._finish(Patch(target, "const", "0", const=0))
    cubes = []
    for bits in minterms:
        lits = [(support_names[j], bits[j] == 0) for j in range(len(bits))]
        desc = "&".join(f"{'~' if inv else ''}{nm}" for nm, inv in lits)
        cubes.append((None, desc, lits))
    return session._finish(session._build_sop_patch(target, cubes))


def _try_support(s, tname, forbid, budget_s):
    """Find a valid support and a REALIZED+verified patch over it, or None."""
    from .optimal import optimal_support, greedy_support
    from .patchgen import _realize_verified
    sup, _c, opt = optimal_support(s, tname, budget_s=min(budget_s, 30),
                                   forbid=forbid)
    if sup is None or not opt:
        g = greedy_support(s, tname, budget_s=budget_s, forbid=forbid)
        if g is not None:
            sup, opt = g, False
    if sup is None:
        return None
    patch = _exact_patch(s, tname, sup)          # exact truth-table if enumerable
    if patch is None or not s.verify(patch, 60.0)["ok"]:
        patch = _realize_verified(s, tname, sup, 60.0)   # sim fallback
        if patch is None:
            return None
    return sup, opt, patch


def solve_bit(case: "Case2021", g1_bit: int, r2_bit: int, budget_s=120.0,
              forbid_nets: set | None = None):
    """Rectify one differing PO bit as a clean single-output problem.  Support
    avoids `forbid_nets` (other rectified targets + fanout).  Returns None if
    the bit's support is too wide to realize at the PO — the case then falls
    back to frontier-copy (structural rectification)."""
    from .session import EcoSession
    tmp = tempfile.mkdtemp(prefix="netx21b_")
    ip = os.path.join(tmp, "impl.v"); gp = os.path.join(tmp, "gold.v")
    open(ip, "w").write(emit_single_output(case.g1, g1_bit, omit=True))
    open(gp, "w").write(emit_single_output(case.r2, r2_bit, omit=False))
    s = EcoSession(ip, gp)
    if not s.targets:
        return None
    tname = s.targets[0]
    s._cur_target = tname
    base = {f"w{n}" for n in (forbid_nets or set())}
    r = _try_support(s, tname, base, budget_s)
    if r is None:
        return None
    sup, opt, patch = r
    return {"g1_bit": g1_bit, "support": sup, "patch": patch,
            "n_support": len(sup), "proven_optimal_support": opt}


def emit_patch(patch, targets: list[str]) -> str:
    """Contest patch.v: module `top_eco` with the rectified wires as outputs,
    the support wires as inputs (a wire that is both gets an `_in` input)."""
    supports = list(dict.fromkeys(patch.support))
    out_ports = list(targets)
    in_ports = [(s + "_in" if s in out_ports else s) for s in supports]
    ref = {s: (s + "_in" if s in out_ports else s) for s in supports}
    tgt = out_ports[0]
    lines = [f"module top_eco({', '.join(out_ports + in_ports)});"]
    for o in out_ports:
        lines.append(f"  output {o};")
    for p in in_ports:
        lines.append(f"  input {p};")
    if not patch.ops:                            # const / single-wire patch
        if patch.kind == "const":
            lines.append(f"  assign {tgt} = 1'b{patch.const};")
        elif supports:                           # buffer an existing wire
            lines.append(f"  buf g_{tgt}({tgt}, {ref[supports[0]]});")
        lines.append("endmodule")
        return "\n".join(lines)
    for _k, _i, o in patch.ops:
        if o not in out_ports:
            lines.append(f"  wire {o};")
    for k, ins, o in patch.ops:
        args = ", ".join(ref.get(x, x) for x in ins)
        lines.append(f"  {k} g_{o}({o}, {args});")
    lines.append("endmodule")
    return "\n".join(lines)


import re as _re
_DRIVER_RE = _re.compile(r"^\s*\w+\s+g(\d+)\(")
_VALID_ID = _re.compile(r"^[a-zA-Z_][a-zA-Z0-9_$]*$")


def vid(name: str) -> str:
    """A G1 wire name as a legal Verilog identifier: bit-selects like `y[0]`
    become escaped identifiers `\\y[0] ` that denote the very same wire."""
    return name if _VALID_ID.match(name) else f"\\{name} "


def emit_patched_full(case: "Case2021", bit_patches: list) -> str:
    """Full G1 with every rectified bit's driver removed and its patch gates
    injected (support wires shared by the `w<netid>` naming)."""
    body = emit_full(case.g1).splitlines()
    drop = {bp["g1_bit"] for bp in bit_patches}
    keep = [ln for ln in body
            if not (_DRIVER_RE.match(ln)
                    and int(_DRIVER_RE.match(ln).group(1)) in drop)]
    inject = []
    for bp in bit_patches:
        p = bp["patch"]; wt = f"w{bp['g1_bit']}"
        if not p.ops:
            if p.kind == "const":
                inject.append(f"  assign {wt} = 1'b{p.const};")
            elif p.support:
                inject.append(f"  buf pgb_{bp['g1_bit']}({wt}, {p.support[0]});")
            continue
        root = p.ops[-1][2]
        internal = {o for _k, _i, o in p.ops}
        pre = f"pw{bp['g1_bit']}_"
        for _k, _i, o in p.ops:
            if o != root:
                inject.append(f"  wire {pre}{o};")
        for k, ins, o in p.ops:
            oo = wt if o == root else f"{pre}{o}"
            args = ", ".join((f"{pre}{x}" if x in internal else x) for x in ins)
            inject.append(f"  {k} pg{bp['g1_bit']}_{o}({oo}, {args});")
    return "\n".join(keep[:-1] + inject + [keep[-1]])


def emit_patch_multi(case: "Case2021", bit_patches: list) -> str:
    """Contest top_eco with all rectified bits as outputs (valid Verilog: G1
    bit-select wire names are emitted as escaped identifiers)."""
    tnames = [case.g1.net_names.get(bp["g1_bit"], f"w{bp['g1_bit']}")
              for bp in bit_patches]
    out_ports, body, supports = list(tnames), [], []
    for bp, tn in zip(bit_patches, tnames):
        p = bp["patch"]
        for s in p.support:
            if s not in supports:
                supports.append(s)
        pre = f"p{bp['g1_bit']}_"
        # a support that is also a rectified output is read via its `_in` port
        def portref(x):
            return vid(x + "_in") if x in out_ports else vid(x)
        if not p.ops:
            if p.kind == "const":
                body.append(f"  assign {vid(tn)} = 1'b{p.const};")
            elif p.support:
                body.append(f"  buf {pre}b({vid(tn)}, {portref(p.support[0])});")
            continue
        root = p.ops[-1][2]
        internal = {o for _k, _i, o in p.ops}
        for _k, _i, o in p.ops:
            if o != root:
                body.append(f"  wire {pre}{o};")
        for k, ins, o in p.ops:
            oo = vid(tn) if o == root else f"{pre}{o}"
            args = ", ".join((f"{pre}{x}" if x in internal else portref(x))
                             for x in ins)
            body.append(f"  {k} g_{pre}{o}({oo}, {args});")
    in_ports = [(s + "_in" if s in out_ports else s) for s in supports]
    ports = [vid(p) for p in out_ports + in_ports]
    lines = [f"module top_eco({', '.join(ports)});"]
    lines += [f"  output {vid(o)};" for o in out_ports]
    lines += [f"  input {vid(p)};" for p in in_ports]
    lines += body + ["endmodule"]
    return "\n".join(lines)


def frontier_copy_solve(case: "Case2021") -> dict:
    """Structural ECO for large/arithmetic changes: copy R2's changed logic for
    each differing PO bit down to the frontier of wires provably equal to a G1
    wire, re-wiring those leaves to their G1 equivalents.  The patch is R2's
    incremental logic on existing G1 signals — correct by construction (matches
    are SAT-verified); a joint abc-CEC confirms it."""
    import sys, tempfile
    from ..verify.cec import _to_aig, _abc_cec
    sys.setrecursionlimit(100000)
    verified = _verified_matches(case)
    bits = _differing_bits(case)
    if not bits:
        return {"case": case.name, "status": "already-equivalent", "aig_nodes": 0}
    g1pi = {b: (f"{w.name}[{i}]" if w.width > 1 else w.name)
            for w in case.g1.in_words for i, b in enumerate(w.bits)}
    g1const = {case.g1.const0: "1'b0", case.g1.const1: "1'b1"}

    def g1ref(gn):
        return g1pi.get(gn) or g1const.get(gn) or f"w{gn}"
    r2drv = {g.out: g for g in case.r2.gates}
    r2pi = {b: (f"{w.name}[{i}]" if w.width > 1 else w.name)
            for w in case.r2.in_words for i, b in enumerate(w.bits)}
    r2const = {case.r2.const0: "1'b0", case.r2.const1: "1'b1"}
    # a differing output's R2 net, if read inside another output's cone, must
    # resolve to that output's *patched* wire (e.g. flags read the rectified y)
    r2target = {rbit: gbit for (_n, _i, gbit, rbit) in bits}
    inject, invc, decl, emitted = [], [0], set(), set()

    def leafref(n):
        if n in r2target:
            return f"w{r2target[n]}"
        if n in verified:
            gn, inv = verified[n]
            if inv:
                v = f"rcinv{invc[0]}"; invc[0] += 1
                inject.append(f"  wire {v};")
                inject.append(f"  not gi{v}({v}, {g1ref(gn)});")
                return v
            return g1ref(gn)
        if n in r2pi:
            return r2pi[n]
        if n in r2const:
            return r2const[n]
        if n in r2drv:
            return f"rc{n}"                      # another copied cone gate
        return None                              # unreachable leaf -> abort bit

    ok = True
    for (nm, i, gbit, rbit) in bits:
        order, seen = [], set()

        def rec(n):
            if n in seen or n in verified or n in r2pi or n in r2const:
                return
            if n != rbit and n in r2target:      # another rectified output = leaf
                return
            seen.add(n)
            if n not in r2drv:
                return
            for x in r2drv[n].ins:
                rec(x)
            order.append(r2drv[n])
        rec(rbit)
        # if the output itself is a leaf, drive it directly (bypass the
        # r2target self-reference leafref would return for the current rbit)
        if rbit in verified:
            gn, inv = verified[rbit]
            k = "not" if inv else "buf"
            inject.append(f"  {k} grcb{gbit}(w{gbit}, {g1ref(gn)});")
            continue
        if rbit in r2pi:
            inject.append(f"  buf grcb{gbit}(w{gbit}, {r2pi[rbit]});")
            continue
        if rbit in r2const:
            inject.append(f"  assign w{gbit} = {r2const[rbit]};")
            continue
        for g in order:
            if g.out in emitted:
                continue
            emitted.add(g.out)
            args = [leafref(x) for x in g.ins]
            if any(a is None for a in args):
                ok = False; break
            out = f"w{gbit}" if g.out == rbit else f"rc{g.out}"
            if g.out != rbit and g.out not in decl:
                decl.add(g.out); inject.append(f"  wire rc{g.out};")
            inject.append(f"  {g.kind} grc{g.out}({out}, {', '.join(args)});")
        if not ok:
            break
    if not ok:
        return {"case": case.name, "status": "frontier-incomplete"}
    body = emit_full(case.g1).splitlines()
    drop = {g for (_n, _i, g, _r) in bits}
    keep = [ln for ln in body if not (_DRIVER_RE.match(ln)
                                      and int(_DRIVER_RE.match(ln).group(1)) in drop)]
    tmp = tempfile.mkdtemp(prefix="netx21f_")
    gp = os.path.join(tmp, "p.v"); rp = os.path.join(tmp, "r.v")
    open(gp, "w").write("\n".join(keep[:-1] + inject + [keep[-1]]))
    open(rp, "w").write(emit_full(case.r2))
    ga, ra = os.path.join(tmp, "p.aig"), os.path.join(tmp, "r.aig")
    try:
        _to_aig(gp, ga, "top", 300); _to_aig(rp, ra, "top", 300)
        cec, _ = _abc_cec(ga, ra, 240)
    except Exception as e:      # noqa: BLE001
        return {"case": case.name, "status": "emit-error",
                "error": str(e)[:80], "patched_v": gp}
    ninj = sum(1 for l in inject if l.strip().startswith(("and", "or", "nand",
               "nor", "xor", "xnor", "not", "buf")))
    aig = _frontier_patch_aig(case, bits, inject, tmp) if cec == "equiv" else None
    return {"case": case.name, "status": "patched" if cec == "equiv"
            else "frontier-cex", "cec": cec, "patch_gates": ninj,
            "aig_nodes": aig, "n_verified_matches": len(verified),
            "strategy": "frontier-copy"}


def _frontier_patch_aig(case, bits, inject, tmp) -> int:
    """Optimized AIG size of the frontier-copy patch alone (the injected cone,
    read from existing G1 wires + PIs, driving the rectified outputs)."""
    targets = {gbit for (_n, _i, gbit, _r) in bits}
    text = "\n".join(l for l in inject if l.strip().startswith(
        ("and", "or", "nand", "nor", "xor", "xnor", "not", "buf", "wire")))
    leaves = sorted({int(n) for n in _re.findall(r"\bw(\d+)\b", text)}
                    - targets)
    outs = [f"w{g}" for g in sorted(targets)]
    ins = [f"w{n}" for n in leaves]
    lines = ["module top_eco(" + ", ".join(
        outs + ins + [w.name for w in case.g1.in_words]) + ");"]
    lines += [f"  output w{g};" for g in sorted(targets)]
    lines += [f"  input w{n};" for n in leaves]
    for w in case.g1.in_words:
        rng = f"[{w.width - 1}:0] " if w.width > 1 else ""
        lines.append(f"  input {rng}{w.name};")
    lines += ["  " + l.strip() for l in inject]
    lines.append("endmodule")
    vp = os.path.join(tmp, "fpatch.v")
    open(vp, "w").write("\n".join(lines))
    import subprocess
    from ..verify.cec import YOSYS
    try:
        r = subprocess.run(
            [YOSYS, "-p", f"read_verilog {vp}; hierarchy -top top_eco; proc; "
             "flatten; opt_expr; opt_clean; techmap; opt; aigmap; stat"],
            capture_output=True, text=True, timeout=180)
        out = r.stdout + r.stderr
        ms = _re.findall(r"\$_AND_\s+(\d+)", out)      # last = final aigmap stat
        return int(ms[-1]) if ms else 0
    except Exception:      # noqa: BLE001
        return -1


def multi_solve_case(case: "Case2021", budget_s: float = 120.0,
                     verbose: bool = False) -> dict:
    """Rectify every differing PO bit independently, splice, and joint-CEC."""
    from ..verify.cec import _to_aig, _abc_cec
    from .patchgen import _patch_module, _abc_stats
    bits = _differing_bits(case)
    if not bits:
        return {"case": case.name, "status": "already-equivalent", "aig_nodes": 0}
    # every rectified net (and its fanout) changes once patched, so no bit may
    # use one as support -> forbid the whole set from every bit's support pool
    target_nets = {gbit for (_nm, _i, gbit, _r) in bits}
    forbid_nets = _forward_reachable(case.g1, target_nets)
    patches = []
    for (nm, i, gbit, rbit) in bits:
        r = solve_bit(case, gbit, rbit, budget_s, forbid_nets=forbid_nets)
        if r is None:
            # a bit's support is too wide to rebuild at the PO (arithmetic /
            # large change) -> structural frontier-copy for the whole case
            fc = frontier_copy_solve(case)
            if fc.get("cec") == "equiv":
                return fc
            return {"case": case.name, "status": "bit-infeasible",
                    "failed_bit": f"{nm}[{i}]", "frontier": fc.get("status")}
        patches.append(r)
        if verbose:
            print(f"  bit {nm}[{i}] -> support {r['n_support']} "
                  f"opt={r['proven_optimal_support']}")
    tmp = tempfile.mkdtemp(prefix="netx21m_")
    gp = os.path.join(tmp, "patched.v"); rp = os.path.join(tmp, "r2.v")
    open(gp, "w").write(emit_patched_full(case, patches))
    open(rp, "w").write(emit_full(case.r2))
    ga, ra = os.path.join(tmp, "pg.aig"), os.path.join(tmp, "pr.aig")
    _to_aig(gp, ga, "top", 240); _to_aig(rp, ra, "top", 240)
    cec, _ = _abc_cec(ga, ra, 180)
    # patch size = the WHOLE top_eco patch optimized jointly (shares logic
    # across bits), not the sum of independently-optimized bit patches
    patch_v = emit_patch_multi(case, patches)
    total_aig = _joint_patch_aig(patch_v, tmp)
    return {"case": case.name, "status": "patched", "n_targets": len(patches),
            "differing_bits": [f"{nm}[{i}]" for (nm, i, _g, _r) in bits],
            "aig_nodes": total_aig, "cec": cec, "patch_v": patch_v}


def _joint_patch_aig(patch_v: str, tmp: str) -> int:
    """Optimized AIG-node count of the whole top_eco patch (0 for a const/wire-
    only patch that has no gates)."""
    from .patchgen import _abc_stats
    from ..verify.cec import _to_aig
    if "g_" not in patch_v and " g" not in patch_v:   # only assigns/bufs
        return 0
    vp = os.path.join(tmp, "patch_eco.v"); ap = os.path.join(tmp, "patch_eco.aig")
    open(vp, "w").write(patch_v)
    try:
        _to_aig(vp, ap, "top_eco", 180)
        return _abc_stats(ap).get("aig_nodes") or 0
    except Exception:      # noqa: BLE001
        return -1          # measurement failed (patch still CEC-validated)


def solve_case(case: "Case2021", max_targets: int = 40, budget_s: float = 120.0,
               verbose: bool = False):
    """Enumerate candidate targets (differing-PO cone), keep the smallest
    verified single-wire patch."""
    diff = case.differing_pos()
    if not diff:
        return {"case": case.name, "status": "already-equivalent", "aig_nodes": 0}
    cands = case.candidate_targets(diff)[:max_targets]
    best = None
    for net in cands:
        try:
            r = solve_target(case, net, budget_s)
        except Exception as e:                   # noqa: BLE001
            if verbose:
                print(f"  target {net}: {type(e).__name__}: {e}")
            continue
        if r is None:
            continue
        if verbose:
            print(f"  target {r['target']}: aig={r['aig_nodes']} "
                  f"nsup={r['n_support']} opt={r['proven_optimal_support']}")
        if best is None or r["aig_nodes"] < best["aig_nodes"]:
            best = r
    if best is None:
        return {"case": case.name, "status": "no-single-wire-patch",
                "differing_pos": diff}
    return {"case": case.name, "status": "patched", "differing_pos": diff,
            "target": best["target"], "support": best["support"],
            "aig_nodes": best["aig_nodes"], "raw_gates": best["raw_gates"],
            "proven_optimal_support": best["proven_optimal_support"],
            "patch_v": best["patch_v"], "cec": best.get("cec", "equiv")}

