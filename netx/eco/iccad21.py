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
    from ..verify.sat import Tseitin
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
        """PO words where G1 and R2 differ — exact, via a per-PO SAT miter
        (simulation misses rare-input differences on these benchmarks)."""
        from ..verify.sat import Tseitin, SatSolver
        enc = Tseitin()
        by_name = {}
        for w in self.g1.in_words:
            for i in range(w.width):
                by_name[(w.name, i)] = enc.cnf.new_var()
        g_pi = {b: by_name[(w.name, i)] for w in self.g1.in_words
                for i, b in enumerate(w.bits)}
        r_pi = {b: by_name[(w.name, i)] for w in self.r2.in_words
                for i, b in enumerate(w.bits) if (w.name, i) in by_name}
        gl = enc.encode(self.g1, g_pi)
        rl = enc.encode(self.r2, r_pi)
        rmap = {w.name: w for w in self.r2.out_words}
        diff_sel = {}                            # PO name -> selector var
        for w in self.g1.out_words:
            wg = rmap.get(w.name)
            if wg is None:
                continue
            bit_diffs = []
            for bg, br in zip(w.bits, wg.bits):
                d = enc.cnf.new_var()            # d <-> (gl[bg] xor rl[br])
                enc.cnf.gate_xor2(d, gl[bg], rl[br])
                bit_diffs.append(d)
            sel = enc.cnf.new_var()
            enc.cnf.gate_or(sel, bit_diffs)      # sel <-> any bit differs
            diff_sel[w.name] = sel
        solver = SatSolver(enc.cnf)
        return [name for name, sel in diff_sel.items()
                if solver.solve([sel]) is True]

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

