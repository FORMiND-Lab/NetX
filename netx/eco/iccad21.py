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


def emit_single_output(nl: Netlist, bit_net: int, port: str = "po",
                       omit: bool = False, module: str = "top") -> str:
    """Emit the whole netlist but with a single 1-bit output `port` driven by
    `bit_net`.  All other logic stays (as candidate signals).  If `omit`, the
    driver of `bit_net` is dropped so `port` is left undriven (the ECO target).
    Uses the same `w<netid>` naming as emit_full so support names are shared."""
    from ..verify.sat import Tseitin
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
    """Exact per-bit diff (word, idx, g1_net, r2_net) via one SAT miter."""
    from ..verify.sat import Tseitin, SatSolver
    enc = Tseitin()
    by_name = {}
    for w in case.g1.in_words:
        for i in range(w.width):
            by_name[(w.name, i)] = enc.cnf.new_var()
    g_pi = {b: by_name[(w.name, i)] for w in case.g1.in_words
            for i, b in enumerate(w.bits)}
    r_pi = {b: by_name[(w.name, i)] for w in case.r2.in_words
            for i, b in enumerate(w.bits) if (w.name, i) in by_name}
    gl = enc.encode(case.g1, g_pi)
    rl = enc.encode(case.r2, r_pi)
    rmap = {w.name: w for w in case.r2.out_words}
    checks = []
    for w in case.g1.out_words:
        wg = rmap.get(w.name)
        if wg is None:
            continue
        for i, (bg, br) in enumerate(zip(w.bits, wg.bits)):
            d = enc.cnf.new_var()
            enc.cnf.gate_xor2(d, gl[bg], rl[br])
            checks.append((w.name, i, bg, br, d))
    solver = SatSolver(enc.cnf)
    return [(nm, i, bg, br) for (nm, i, bg, br, d) in checks
            if solver.solve([d]) is True]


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


def _g1_netid(case, name):
    if name.startswith("w") and name[1:].isdigit():
        return int(name[1:])
    for nid, nm in case.g1.net_names.items():
        if nm == name:
            return nid
    for w in case.g1.in_words:
        for i, b in enumerate(w.bits):
            if name in (w.name, f"{w.name}[{i}]"):
                return b
    raise KeyError(name)


def _exact_patch(case, session, target, r2_bit, support_names):
    """Build the target's function EXACTLY (SAT truth-table over the support),
    bypassing simulation — needed when a bit's onset is too rare for sampling.
    Returns a Patch, or None if the support is too wide to enumerate."""
    from ..verify.sat import Tseitin, SatSolver
    k = len(support_names)
    if k > 16:
        return None
    enc = Tseitin()
    by_name = {}
    for w in case.g1.in_words:
        for i in range(w.width):
            by_name[(w.name, i)] = enc.cnf.new_var()
    g_pi = {b: by_name[(w.name, i)] for w in case.g1.in_words
            for i, b in enumerate(w.bits)}
    r_pi = {b: by_name[(w.name, i)] for w in case.r2.in_words
            for i, b in enumerate(w.bits) if (w.name, i) in by_name}
    gl = enc.encode(case.g1, g_pi)
    rl = enc.encode(case.r2, r_pi)
    sup_lits = [gl[_g1_netid(case, nm)] for nm in support_names]
    gbit = rl[r2_bit]
    from .session import Patch
    solver = SatSolver(enc.cnf)
    cubes = []
    for a in range(1 << k):
        assume = [sup_lits[j] if (a >> j) & 1 else -sup_lits[j] for j in range(k)]
        if solver.solve(assume) is not True:
            continue                              # infeasible support pattern
        if solver.value(gbit):                    # target must be 1 here
            lits = [(support_names[j], ((a >> j) & 1) == 0) for j in range(k)]
            desc = "&".join(f"{'~' if inv else ''}{nm}" for nm, inv in lits)
            cubes.append((None, desc, lits))
    if not cubes:
        return session._finish(Patch(target, "const", "0", const=0))
    return session._finish(session._build_sop_patch(target, cubes))


def solve_bit(case: "Case2021", g1_bit: int, r2_bit: int, budget_s=120.0,
              forbid_nets: set | None = None):
    """Rectify one differing PO bit as a clean single-output problem.  Support
    must avoid `forbid_nets` (other rectified targets + their fanout), whose
    values change once every target is patched."""
    from .session import EcoSession
    from .optimal import optimal_support, greedy_support
    from .patchgen import _realize_verified
    tmp = tempfile.mkdtemp(prefix="netx21b_")
    ip = os.path.join(tmp, "impl.v"); gp = os.path.join(tmp, "gold.v")
    open(ip, "w").write(emit_single_output(case.g1, g1_bit, omit=True))
    open(gp, "w").write(emit_single_output(case.r2, r2_bit, omit=False))
    s = EcoSession(ip, gp)
    if not s.targets:
        return None
    tname = s.targets[0]
    s._cur_target = tname
    forbid = {f"w{n}" for n in (forbid_nets or set())}
    # min-cardinality support if the MILP *proves* optimal quickly, else a fast
    # guaranteed-valid greedy one (a timed-out MILP support is NOT validated)
    sup, _c, opt = optimal_support(s, tname, budget_s=min(budget_s, 30),
                                   forbid=forbid)
    if sup is None or not opt:
        sup = greedy_support(s, tname, budget_s=budget_s, forbid=forbid)
        opt = False
    if sup is None:
        return None
    # build the function EXACTLY over the SAT-validated support (sampling can
    # miss rare onsets), then confirm with CEC; fall back to sim realization for
    # supports too wide to enumerate
    patch = _exact_patch(case, s, tname, r2_bit, sup)
    if patch is None or not s.verify(patch, 60.0)["ok"]:
        patch = _realize_verified(s, tname, sup, 60.0)
        if patch is None:
            return None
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
    """Contest top_eco with all rectified bits as outputs."""
    tnames = [case.g1.net_names.get(bp["g1_bit"], f"w{bp['g1_bit']}")
              for bp in bit_patches]
    out_ports, in_ports, body = list(tnames), [], []
    supports = []
    for bp, tn in zip(bit_patches, tnames):
        p = bp["patch"]
        for s in p.support:
            if s not in supports:
                supports.append(s)
        pre = f"p{bp['g1_bit']}_"
        if not p.ops:
            if p.kind == "const":
                body.append(f"  assign {tn} = 1'b{p.const};")
            elif p.support:
                body.append(f"  buf {pre}b({tn}, {p.support[0]});")
            continue
        root = p.ops[-1][2]
        internal = {o for _k, _i, o in p.ops}
        for _k, _i, o in p.ops:
            if o != root:
                body.append(f"  wire {pre}{o};")
        for k, ins, o in p.ops:
            oo = tn if o == root else f"{pre}{o}"
            args = ", ".join((f"{pre}{x}" if x in internal else x) for x in ins)
            body.append(f"  {k} g_{pre}{o}({oo}, {args});")
    in_ports = [(s + "_in" if s in out_ports else s) for s in supports]
    lines = [f"module top_eco({', '.join(out_ports + in_ports)});"]
    lines += [f"  output {o};" for o in out_ports]
    lines += [f"  input {p};" for p in in_ports]
    lines += body + ["endmodule"]
    return "\n".join(lines)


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
            return {"case": case.name, "status": "bit-infeasible",
                    "failed_bit": f"{nm}[{i}]"}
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
    # total patch size (optimized AIG over the union of patch gates)
    total_aig = 0
    for bp in patches:
        if bp["patch"].ops:
            vp = os.path.join(tmp, f"p{bp['g1_bit']}.v")
            ap = os.path.join(tmp, f"p{bp['g1_bit']}.aig")
            open(vp, "w").write(_patch_module(bp["patch"]))
            _to_aig(vp, ap, "patch", 120)
            total_aig += _abc_stats(ap).get("aig_nodes") or 0
    return {"case": case.name, "status": "patched", "n_targets": len(patches),
            "differing_bits": [f"{nm}[{i}]" for (nm, i, _g, _r) in bits],
            "aig_nodes": total_aig, "cec": cec,
            "patch_v": emit_patch_multi(case, patches)}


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

