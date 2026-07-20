"""ECO session: two netlists (implementation to patch + golden spec) and the
atomic operations that turn a functional difference into a minimal patch.

The single-target flow (one patch net, the common ECO base case):
  1. `diff_outputs()`  — which POs differ (localization signal).
  2. `rectify(net)`    — the target signal's required value (onset / offset /
     don't-care) as a function of the primary inputs, computed by forcing the
     net to 0 vs 1 and comparing the patched implementation to the golden.
  3. `synthesize(net)` — the smallest patch over existing implementation
     signals that realises that function on its care set (tiered: constant →
     wire/inverter → one 2-input gate → SOP over a candidate pool).
  4. `verify(patch)`   — splice the patch and CEC the result against golden.

Cost = number of added gates (the contest objective); reusing an existing
signal (a wire) is free.
"""

from __future__ import annotations

import itertools
import os
import random
import subprocess
import tempfile
from dataclasses import dataclass, field

import numpy as np

from ..circuit.netlist import Gate, Netlist
from ..circuit.sim import simulate
from ..circuit.verilog import parse_verilog_file
from ..verify.cec import _abc_cec, _to_aig, netlist_to_verilog

_ALL1 = np.uint64(0xFFFFFFFFFFFFFFFF)


@dataclass
class Patch:
    """A synthesized patch for one target net, as a small gate DAG over
    existing implementation nets (referenced by name).  `ops` lists added
    gates in order; the last drives the target.  `cost` = len(ops)."""
    target: str
    kind: str                       # const|wire|gate|sop|unpatched
    expr: str                       # human-readable, over signal names
    ops: list = field(default_factory=list)   # [(gatekind, [in_names], out_name)]
    const: int | None = None
    feasible: bool = True

    @property
    def cost(self) -> int:
        return len(self.ops)


class EcoSession:
    def __init__(self, impl_path: str, golden_path: str, seed: int = 0,
                 n_patterns: int = 4096):
        self.impl = parse_verilog_file(impl_path)
        self.golden = parse_verilog_file(golden_path)
        self.rng = random.Random(seed)
        self._check_boundary()
        self.pi_names = [w.name for w in self.impl.in_words]
        self.po_names = [w.name for w in self.impl.out_words]
        # shared PI stimulus (random + corner), packed once
        self.n_pat = n_patterns
        self.n_lanes = (self.n_pat + 63) // 64
        self._gen_stimulus()
        self._golden_po = self._sim_po_bits(self.golden, {})
        self._name_net = {}          # impl: net id -> readable name
        for w in self.impl.in_words + self.impl.out_words:
            for i, b in enumerate(w.bits):
                self._name_net[b] = w.name if w.width == 1 else f"{w.name}[{i}]"
        for nid, nm in self.impl.net_names.items():
            self._name_net.setdefault(nid, nm)

    # ------------------------------------------------------------ boundary
    def _check_boundary(self):
        pi_i = {(w.name, w.width) for w in self.impl.in_words}
        pi_g = {(w.name, w.width) for w in self.golden.in_words}
        po_i = {(w.name, w.width) for w in self.impl.out_words}
        po_g = {(w.name, w.width) for w in self.golden.out_words}
        if pi_i != pi_g or po_i != po_g:
            raise ValueError("impl and golden must share PI/PO names+widths; "
                             f"PI diff {pi_i ^ pi_g}, PO diff {po_i ^ po_g}")

    # ---------------------------------------------------------- simulation
    def _gen_stimulus(self):
        pat = self.n_pat
        cols = {}
        for w in self.impl.in_words:
            for b in w.bits:
                arr = np.array([self.rng.getrandbits(64) for _ in range(self.n_lanes)],
                               dtype=np.uint64)
                cols[b] = arr
        # a few corner lanes: all-0, all-1
        for b in cols:
            cols[b][0] = np.uint64(0)
            if self.n_lanes > 1:
                cols[b][1] = _ALL1
        self._stim = cols

    def _pi_vals(self, nl: Netlist) -> dict[int, np.ndarray]:
        # map impl PI nets to the shared stimulus by NAME (golden reuses it)
        by_name = {}
        for w in self.impl.in_words:
            for i, b in enumerate(w.bits):
                by_name[(w.name, i)] = self._stim[b]
        out = {}
        for w in nl.in_words:
            for i, b in enumerate(w.bits):
                out[b] = by_name[(w.name, i)]
        return out

    def _sim(self, nl: Netlist, forced_named=None) -> dict[int, np.ndarray]:
        forced = {}
        if forced_named:
            for nm, arr in forced_named.items():
                forced[self._net_by_name(nl, nm)] = arr
        return self._sim_all(nl, forced)

    def _sim_all(self, nl: Netlist, forced: dict) -> dict:
        """Evaluate EVERY gate (not just the PO cone) so dangling internal
        signals are still readable as patch-reuse candidates."""
        vals = dict(self._pi_vals(nl))
        z = np.zeros(self.n_lanes, np.uint64)
        if nl.const0 is not None:
            vals[nl.const0] = z
        if nl.const1 is not None:
            vals[nl.const1] = z ^ _ALL1
        vals.update(forced)
        for g in self._full_topo(nl):
            if g.out in forced:
                continue
            ins = [vals[i] for i in g.ins]
            k = g.kind
            if k == "not":
                v = ins[0] ^ _ALL1
            elif k == "buf":
                v = ins[0].copy()
            elif k in ("and", "nand"):
                v = ins[0]
                for x in ins[1:]:
                    v = v & x
                if k == "nand":
                    v = v ^ _ALL1
            elif k in ("or", "nor"):
                v = ins[0]
                for x in ins[1:]:
                    v = v | x
                if k == "nor":
                    v = v ^ _ALL1
            else:                              # xor/xnor
                v = ins[0]
                for x in ins[1:]:
                    v = v ^ x
                if k == "xnor":
                    v = v ^ _ALL1
            vals[g.out] = v
        return vals

    @staticmethod
    def _full_topo(nl: Netlist) -> list[Gate]:
        driver = {g.out: g for g in nl.gates}
        order, state = [], {}
        for root in list(driver):
            stack = [root]
            while stack:
                n = stack[-1]
                st = state.get(n, 0)
                if st == 2 or n not in driver:
                    stack.pop()
                    if st == 1:
                        state[n] = 2
                        order.append(driver[n])
                    continue
                if st == 0:
                    state[n] = 1
                    for i in driver[n].ins:
                        if state.get(i, 0) == 0 and i in driver:
                            stack.append(i)
                else:
                    stack.pop()
                    state[n] = 2
                    order.append(driver[n])
        return order

    def _po_bits(self, vals: dict[int, np.ndarray], nl: Netlist) -> np.ndarray:
        """Concatenate all PO bits into one (n_bits, n_lanes) array for
        exact per-pattern equality checks."""
        rows = []
        for w in nl.out_words:
            for b in w.bits:
                rows.append(vals[b])
        return np.stack(rows) if rows else np.zeros((0, self.n_lanes), np.uint64)

    def _sim_po_bits(self, nl: Netlist, forced_named) -> np.ndarray:
        return self._po_bits(self._sim(nl, forced_named), nl)

    def _net_by_name(self, nl: Netlist, name: str) -> int:
        for nid, nm in nl.net_names.items():
            if nm == name:
                return nid
        for w in nl.in_words + nl.out_words:
            for i, b in enumerate(w.bits):
                if name == (w.name if w.width == 1 else f"{w.name}[{i}]"):
                    return b
        raise KeyError(name)

    # -------------------------------------------------------- localization
    def diff_outputs(self) -> list[str]:
        """PO words whose bits differ between impl and golden on the stimulus."""
        gv = self._sim(self.golden)
        iv = self._sim(self.impl)
        diff = []
        for w in self.impl.out_words:
            gw = next(x for x in self.golden.out_words if x.name == w.name)
            if any(np.any(iv[bi] != gv[bg]) for bi, bg in zip(w.bits, gw.bits)):
                diff.append(w.name)
        return diff

    def candidate_nets(self, target: str) -> list[str]:
        """Impl nets usable as patch inputs: every net not in the target's
        transitive fanout (avoids combinational loops)."""
        tnet = self._net_by_name(self.impl, target)
        fanout = self._fanout(tnet)
        names = []
        seen = set()
        for w in self.impl.in_words:
            for i, b in enumerate(w.bits):
                nm = w.name if w.width == 1 else f"{w.name}[{i}]"
                names.append(nm); seen.add(b)
        for g in self.impl.gates:
            if g.out not in fanout and g.out not in seen and \
                    g.out in self._name_net:
                names.append(self._name_net[g.out]); seen.add(g.out)
        return names

    def _fanout(self, net: int) -> set[int]:
        users: dict[int, list[Gate]] = {}
        for g in self.impl.gates:
            for i in g.ins:
                users.setdefault(i, []).append(g)
        seen = {net}
        stack = [net]
        while stack:
            n = stack.pop()
            for g in users.get(n, []):
                if g.out not in seen:
                    seen.add(g.out)
                    stack.append(g.out)
        return seen

    # ------------------------------------------------------ rectification
    def rectify(self, target: str) -> dict:
        """Required value of `target` per pattern to make impl match golden.
        Returns onset/offset/dc bit-masks (packed) and their sizes; a target
        is single-patch-feasible iff no pattern is infeasible (both forcings
        wrong)."""
        z = np.zeros(self.n_lanes, np.uint64)
        po0 = self._sim_po_bits(self.impl, {target: z})
        po1 = self._sim_po_bits(self.impl, {target: z ^ _ALL1})
        g = self._golden_po
        # per-pattern (per-lane-bit) equality across all PO bits
        m0 = np.all(po0 == g, axis=0) if g.shape[0] else np.ones(self.n_lanes, bool)
        m1 = np.all(po1 == g, axis=0) if g.shape[0] else np.ones(self.n_lanes, bool)
        # note: m0/m1 are (n_lanes,) uint bit-vectors are lane-packed; compute
        # bitwise via popcount over the packed equality of every bit-row
        eq0 = self._all_bits_equal(po0, g)
        eq1 = self._all_bits_equal(po1, g)
        onset = eq1 & ~eq0        # target must be 1
        offset = eq0 & ~eq1       # target must be 0
        dc = eq0 & eq1
        infeasible = ~eq0 & ~eq1
        return {"target": target,
                "onset": onset, "offset": offset, "dc": dc,
                "n_on": self._popcount(onset), "n_off": self._popcount(offset),
                "n_dc": self._popcount(dc),
                "n_infeasible": self._popcount(infeasible),
                "feasible": self._popcount(infeasible) == 0}

    @staticmethod
    def _all_bits_equal(a: np.ndarray, b: np.ndarray) -> np.ndarray:
        """(n_bits,n_lanes) x2 -> (n_lanes,) packed: 1 where ALL bit-rows equal."""
        if a.shape[0] == 0:
            return np.full(a.shape[1] if a.ndim > 1 else 0, _ALL1, np.uint64)
        eq = _ALL1
        acc = np.full(a.shape[1], _ALL1, np.uint64)
        for r in range(a.shape[0]):
            acc = acc & ~(a[r] ^ b[r])       # bit set where a==b
        return acc

    @staticmethod
    def _popcount(packed: np.ndarray) -> int:
        return int(sum(bin(int(x)).count("1") for x in np.atleast_1d(packed)))

    # -------------------------------------------------------- synthesis
    def _signal_bits(self, names: list[str]) -> dict[str, np.ndarray]:
        vals = self._sim(self.impl)
        out = {}
        for nm in names:
            out[nm] = vals[self._net_by_name(self.impl, nm)]
        return out

    def synthesize(self, target: str, candidates: list[str] | None = None,
                   max_sop_terms: int = 4) -> Patch:
        """Smallest patch over existing signals realizing target's care set.
        Tiers: constant (0 gates) → wire/inverter → one 2-input gate → small
        SOP.  Don't-cares are free to exploit."""
        rec = self.rectify(target)
        if not rec["feasible"]:
            return Patch(target, "unpatched",
                         f"target {target} not single-patch feasible "
                         f"({rec['n_infeasible']} infeasible patterns)",
                         feasible=False)
        on, off = rec["onset"], rec["offset"]
        # tier 0: constant
        if rec["n_on"] == 0:
            return Patch(target, "const", "0", const=0)
        if rec["n_off"] == 0:
            return Patch(target, "const", "1", const=1)
        cands = candidates or self.candidate_nets(target)
        sig = self._signal_bits(cands)

        def covers(fn) -> bool:               # fn packed == care requirement
            return self._packed_zero((fn & on) ^ on) and \
                self._packed_zero(fn & off)

        # tier 1: existing signal or its complement (a wire / one inverter)
        for nm in cands:
            s = sig[nm]
            if covers(s):
                return Patch(target, "wire", nm)
            if covers(s ^ _ALL1):
                out = self._fresh("eco_n")
                return Patch(target, "gate", f"~{nm}",
                             ops=[("not", [nm], out)])
        # tier 2: one 2-input gate of two signals (each maybe inverted)
        forms = [("and", False, False), ("and", True, False),
                 ("and", False, True), ("and", True, True),
                 ("or", False, False), ("or", True, False),
                 ("or", False, True), ("or", True, True),
                 ("xor", False, False), ("xor", True, False)]
        for a, b in itertools.combinations(cands, 2):
            sa, sb = sig[a], sig[b]
            for k, ina, inb in forms:
                va = sa ^ _ALL1 if ina else sa
                vb = sb ^ _ALL1 if inb else sb
                fn = self._gate_eval(k, va, vb)
                if covers(fn):
                    return self._two_input_patch(target, k, a, ina, b, inb)
        # tier 3: SOP over the candidate pool (uses NetX-style enumerate)
        p = self._sop(target, cands, sig, on, off, max_sop_terms)
        if p is not None:
            return p
        return Patch(target, "unpatched",
                     "no patch found within tier budget", feasible=False)

    @staticmethod
    def _gate_eval(k, a, b):
        if k == "and":
            return a & b
        if k == "or":
            return a | b
        if k == "xor":
            return a ^ b
        raise ValueError(k)

    @staticmethod
    def _packed_zero(packed: np.ndarray) -> bool:
        return not np.any(packed)

    def _fresh(self, prefix: str) -> str:
        i = getattr(self, "_fresh_i", 0)
        self._fresh_i = i + 1
        return f"{prefix}{i}"

    def _two_input_patch(self, target, k, a, ina, b, inb) -> Patch:
        ops = []
        na, nb = a, b
        if ina:
            na = self._fresh("eco_n"); ops.append(("not", [a], na))
        if inb:
            nb = self._fresh("eco_n"); ops.append(("not", [b], nb))
        out = self._fresh("eco_g")
        ops.append((k, [na, nb], out))
        ea = f"~{a}" if ina else a
        eb = f"~{b}" if inb else b
        return Patch(target, "gate", f"({ea} {k} {eb})", ops=ops)

    def _sop(self, target, cands, sig, on, off, max_terms) -> Patch | None:
        """Greedy sum-of-products over up-to-2-literal cubes covering onset
        without hitting offset (don't-cares free)."""
        care_on = on
        lits = []
        for nm in cands:
            lits.append((nm, sig[nm], False))
            lits.append((nm, sig[nm] ^ _ALL1, True))
        cubes = []                            # (packed, desc, literal list)
        for (n1, v1, i1) in lits:
            cubes.append((v1, (f"~{n1}" if i1 else n1), [(n1, i1)]))
        for (n1, v1, i1), (n2, v2, i2) in itertools.combinations(lits, 2):
            if n1 == n2:
                continue
            cubes.append((v1 & v2,
                          f"{'~' if i1 else ''}{n1}&{'~' if i2 else ''}{n2}",
                          [(n1, i1), (n2, i2)]))
        # keep only cubes that never hit the offset
        cubes = [c for c in cubes if self._packed_zero(c[0] & off)]
        chosen = []
        remaining = care_on
        for _ in range(max_terms):
            if self._packed_zero(remaining):
                break
            best = None
            for c in cubes:
                gain = self._popcount(c[0] & remaining)
                cheap = len(c[2])
                if gain and (best is None or (gain, -cheap) > best[0]):
                    best = ((gain, -cheap), c)
            if best is None:
                return None
            chosen.append(best[1])
            remaining = remaining & ~best[1][0]
        if not self._packed_zero(remaining):
            return None
        return self._build_sop_patch(target, chosen)

    def _build_sop_patch(self, target, cubes) -> Patch:
        ops = []
        term_outs = []
        descs = []
        for packed, desc, lits in cubes:
            ins = []
            for nm, inv in lits:
                if inv:
                    o = self._fresh("eco_n"); ops.append(("not", [nm], o))
                    ins.append(o)
                else:
                    ins.append(nm)
            if len(ins) == 1:
                term_outs.append(ins[0])
            else:
                o = self._fresh("eco_a"); ops.append(("and", ins, o))
                term_outs.append(o)
            descs.append(desc)
        if len(term_outs) == 1:
            expr = descs[0]
            # single cube already drives; if it was a bare wire, rewrap
            if not ops:
                return Patch(target, "wire", expr)
        out = term_outs[0]
        if len(term_outs) > 1:
            out = self._fresh("eco_o")
            ops.append(("or", term_outs, out))
        return Patch(target, "sop", " | ".join(descs), ops=ops)

    # ---------------------------------------------------------- verify
    def _patched_netlist(self, patch: Patch) -> Netlist:
        """A copy of impl with the target's driver replaced by the patch."""
        import copy
        nl = copy.deepcopy(self.impl)
        tnet = self._net_by_name(nl, patch.target)
        nl.gates = [g for g in nl.gates if g.out != tnet]
        name2net = {}

        def net_of(nm: str) -> int:
            if nm in name2net:
                return name2net[nm]
            return self._net_by_name(nl, nm)
        if patch.kind == "const":
            src = nl.get_const(patch.const)
            nl.add_gate("buf", tnet, (src,))
        elif patch.kind == "wire":
            nl.add_gate("buf", tnet, (net_of(patch.expr),))
        else:
            for k, ins, out in patch.ops[:-1]:
                nid = nl.new_net(out)
                name2net[out] = nid
                nl.add_gate(k, nid, tuple(net_of(i) for i in ins))
            k, ins, _out = patch.ops[-1]
            nl.add_gate(k, tnet, tuple(net_of(i) for i in ins))
        object.__setattr__(nl, "_topo_cache", None)
        object.__setattr__(nl, "_driver_map", None)
        return nl

    def verify(self, patch: Patch, abc_timeout: float = 60.0) -> dict:
        """Simulation + abc CEC of the patched implementation vs golden."""
        if not patch.feasible:
            return {"ok": False, "reason": "infeasible patch"}
        nl = self._patched_netlist(patch)
        pv = self._po_bits(simulate(nl, self._pi_vals(nl), self.n_lanes), nl)
        sim_ok = bool(np.all(self._all_bits_equal(pv, self._golden_po) == _ALL1)) \
            if pv.shape[0] else True
        res = {"ok": sim_ok, "sim_equiv": sim_ok, "cost": patch.cost,
               "patch": patch.expr, "target": patch.target}
        if not sim_ok:
            return res
        tmp = tempfile.mkdtemp(prefix="netxeco_")
        try:
            vp = os.path.join(tmp, "patched.v")
            gp = os.path.join(tmp, "golden.v")
            open(vp, "w").write(netlist_to_verilog(nl, nl.out_words, "top"))
            open(gp, "w").write(netlist_to_verilog(self.golden,
                                                   self.golden.out_words, "top"))
            ap = os.path.join(tmp, "p.aig"); ag = os.path.join(tmp, "g.aig")
            _to_aig(vp, ap, "top", max(120.0, abc_timeout))
            _to_aig(gp, ag, "top", max(120.0, abc_timeout))
            status, _out = _abc_cec(ap, ag, abc_timeout)
            res["cec"] = status
            res["ok"] = status in ("equiv", "presumed")
        except subprocess.SubprocessError as e:
            res["cec"] = f"error:{e}"
        return res
