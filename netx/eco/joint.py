"""Joint multi-output rectification for several undriven ECO targets.

Marginalising each target over the others makes every target's individual
function complex (it never converges).  The targets are interdependent, so they
must be synthesised *jointly*, over a **shared** base-signal support S, with a
single consistent target vector chosen per S-value:

  * validity — S is a valid joint support iff there is no input pair (x1, x2)
    with S(x1)=S(x2) that no single target vector v can fix at both:

        UNSAT of  S(x1)=S(x2)  ∧  ⋀_v ( ¬work(v,x1) ∨ ¬work(v,x2) )

    where work(v, x) = ( F[t:=v] ≡ G )(x).  This reuses the CEGIS + weighted
    set-cover support search (SAT model names the separating candidates).
  * synthesis — for each S-value a, pick a v that fixes *every* input with
    S=a (∀x, checked as UNSAT of  S=a ∧ ¬work(v)); target t_i's function is the
    a → v_i truth table.

The 2^k `work(v,·)` copies make this exact for a handful of targets (k ≤ 4).
"""

from __future__ import annotations

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from ..sat.engine import Tseitin, SatSolver
from .iccad21 import _forward_reachable


class JointRectify:
    def __init__(self, session):
        self.s = session
        self.impl = session.impl
        self.golden = session.golden
        self.targets = list(session.targets)
        self.tnets = [session._net_by_name(self.impl, t) for t in self.targets]
        self.k = len(self.targets)
        # candidate base signals: not any target's fanout, not a target
        forbid = _forward_reachable(self.impl, set(self.tnets))
        pool = {}
        for t in self.targets:
            for n in session.candidate_nets(t):
                nid = session._net_by_name(self.impl, n)
                if nid not in forbid:
                    pool[nid] = n
        self.cand = list(pool)                    # net ids
        self.id2name = pool
        self._build()

    # ---- encodings --------------------------------------------------------
    def _pi(self, enc, tag):
        by = {}
        for w in self.impl.in_words:
            for i in range(w.width):
                by[(w.name, i)] = enc.cnf.new_var()
        ipi = {b: by[(w.name, i)]
               for w in self.impl.in_words for i, b in enumerate(w.bits)}
        gpi = {b: by[(w.name, i)]
               for w in self.golden.in_words for i, b in enumerate(w.bits)}
        return by, ipi, gpi

    def _po_eq(self, enc, fv, gv):
        eqs = []
        for wi in self.impl.out_words:
            wg = next(x for x in self.golden.out_words if x.name == wi.name)
            for bi, bg in zip(wi.bits, wg.bits):
                e = enc.cnf.new_var()
                a, b = fv[bi], gv[bg]
                enc.cnf.add([-e, -a, b]); enc.cnf.add([-e, a, -b])
                enc.cnf.add([e, -a, -b]); enc.cnf.add([e, a, b])
                eqs.append(e)
        v = enc.cnf.new_var(); enc.cnf.gate_and(v, eqs); return v

    def _forcing(self, v):
        return {self.tnets[i]: bool((v >> i) & 1) for i in range(self.k)}

    def _instance(self, enc, tag):
        """Return (pi_by_name, [work(v) for v in 2^k], clean net->lit)."""
        by, ipi, gpi = self._pi(enc, tag)
        g = enc.encode(self.golden, gpi)
        work = [self._po_eq(enc, enc.encode(self.impl, ipi, self._forcing(v)), g)
                for v in range(1 << self.k)]
        clean = enc.encode(self.impl, ipi, {n: False for n in self.tnets})
        return by, work, clean

    def _build(self):
        enc = Tseitin()
        na, wa, ca = self._instance(enc, "a")
        nb, wb, cb = self._instance(enc, "b")
        for v in range(1 << self.k):              # ⋀_v (¬work_a[v] ∨ ¬work_b[v])
            enc.cnf.add([-wa[v], -wb[v]])
        self._sel, self._ra, self._rb = {}, {}, {}
        for nid in self.cand:
            sa, sb = ca[nid], cb[nid]
            e = enc.cnf.new_var()
            enc.cnf.add([-e, -sa, sb]); enc.cnf.add([-e, sa, -sb])
            self._sel[nid] = e; self._ra[nid] = sa; self._rb[nid] = sb
        self._na, self._nb = na, nb
        self._conf = SatSolver(enc.cnf)

    # ---- feasibility ------------------------------------------------------
    def feasible(self, timeout_ms=20000):
        enc = Tseitin()
        _n, work, _c = self._instance(enc, "f")
        # infeasible input exists iff SAT that every v fails: ⋀_v ¬work[v]
        return SatSolver(enc.cnf).solve([-w for w in work]) is False

    # ---- support validation + search -------------------------------------
    def validate(self, support):
        r = self._conf.solve([self._sel[n] for n in support])
        if r is False:
            return True, None
        if r is None:
            return None, None
        cover = {n for n in self._sel
                 if self._conf.value(self._ra[n]) != self._conf.value(self._rb[n])}
        return False, cover

    def min_support(self, budget_s=300.0, timeout_ms=20000):
        import time
        pool = sorted(self.cand, key=lambda n: self.s.w(self.id2name[n]))
        idx = {n: i for i, n in enumerate(pool)}
        covers, t0, sup = [], time.time(), []
        while time.time() - t0 < budget_s:
            sup = _set_cover(pool, lambda n: self.s.w(self.id2name[n]), covers)
            if sup is None:
                return None, False
            ok, cover = self.validate(sup)
            if ok is True:
                return sup, True
            if cover is None:
                break
            c = {idx[n] for n in cover if n in idx}
            if not c:
                return None, False
            covers.append(c)
        return (sup or None), False

    def greedy_support(self, budget_s=120.0):
        import time
        sup, t0 = [], time.time()
        while time.time() - t0 < budget_s:
            ok, cover = self.validate(sup)
            if ok is True:
                break
            if not cover:
                return None
            sup.append(min(cover, key=lambda n: self.s.w(self.id2name[n])))
        else:
            return None
        for n in sorted(sup, key=lambda n: self.s.w(self.id2name[n]), reverse=True):
            if self.validate([x for x in sup if x != n])[0] is True:
                sup = [x for x in sup if x != n]
        return sup

    # ---- joint synthesis --------------------------------------------------
    def solve(self, budget_s=180.0, prove_optimal=False):
        """Rectify all targets jointly.  Returns dict with per-target patches,
        the shared support, resource weight, and the abc-CEC result."""
        from .session import Patch
        if not self.feasible():
            return {"ok": False, "reason": "jointly infeasible (no target vector "
                    "fixes some input)"}
        sup = None
        if prove_optimal:
            sup, _opt = self.min_support(budget_s=budget_s)
            if sup is not None and self.validate(sup)[0] is not True:
                sup = None
        if sup is None:
            sup = self.greedy_support(budget_s=budget_s)
        if sup is None:
            return {"ok": False, "reason": "no valid joint support in budget"}
        onsets = self.synthesize(sup)
        if onsets is None:
            return {"ok": False, "reason": "support too wide / not realizable"}
        supn = [self.id2name[n] for n in sup]
        patches = {}
        for t in self.targets:
            mt = onsets[t]
            if not mt:
                patches[t] = self.s._finish(Patch(t, "const", "0", const=0))
                continue
            cubes = [(None,
                      "&".join(f"{'~' if b[j] == 0 else ''}{supn[j]}"
                               for j in range(len(b))),
                      [(supn[j], b[j] == 0) for j in range(len(b))]) for b in mt]
            patches[t] = self.s._finish(self.s._build_sop_patch(t, cubes))
        cec = self._verify(patches)
        return {"ok": cec == "equiv", "cec": cec, "patches": patches,
                "support": supn, "n_support": len(supn),
                "resource_cost": sum(self.s.w(n) for n in supn)}

    def _verify(self, patches):
        import copy, os, tempfile
        from ..verify.cec import netlist_to_verilog, _to_aig, _abc_cec
        nl = copy.deepcopy(self.impl)
        for t, p in patches.items():
            tnet = self.s._net_by_name(nl, t)
            nl.gates = [g for g in nl.gates if g.out != tnet]
            name2net = {}

            def net_of(nm):
                return name2net[nm] if nm in name2net else self.s._net_by_name(nl, nm)
            if p.kind == "const":
                nl.add_gate("buf", tnet, (nl.get_const(p.const),))
            else:
                for k, ins, out in p.ops[:-1]:
                    nid = nl.new_net(out); name2net[out] = nid
                    nl.add_gate(k, nid, tuple(net_of(i) for i in ins))
                k, ins, _o = p.ops[-1]
                nl.add_gate(k, tnet, tuple(net_of(i) for i in ins))
        object.__setattr__(nl, "_topo_cache", None)
        object.__setattr__(nl, "_driver_map", None)
        tmp = tempfile.mkdtemp(prefix="netxjoint_")
        pv = os.path.join(tmp, "p.v"); gv = os.path.join(tmp, "g.v")
        open(pv, "w").write(netlist_to_verilog(nl, nl.out_words, "top"))
        open(gv, "w").write(netlist_to_verilog(self.golden, self.golden.out_words, "top"))
        pa = os.path.join(tmp, "pa.aig"); ga = os.path.join(tmp, "ga.aig")
        _to_aig(pv, pa, "top", 240); _to_aig(gv, ga, "top", 240)
        return _abc_cec(pa, ga, 180)[0]

    def synthesize(self, support, max_support=18):
        """Truth tables per target over `support`: for each S-value pick a v
        fixing every input with S=a.  Returns {target: [minterm bit tuples]}."""
        m = len(support)
        if m > max_support:
            return None
        enc = Tseitin()
        _n, work, clean = self._instance(enc, "s")
        sup_lits = [clean[n] for n in support]
        solver = SatSolver(enc.cnf)
        onsets = {t: [] for t in self.targets}
        for a in range(1 << m):
            assume = [sup_lits[j] if (a >> j) & 1 else -sup_lits[j]
                      for j in range(m)]
            if solver.solve(assume) is not True:
                continue                          # S-value a unreachable
            chosen = None
            for v in range(1 << self.k):          # a v that fixes all x with S=a
                # UNSAT of (S=a ∧ ¬work[v]) => v fixes every input with S=a
                if solver.solve(assume + [-work[v]]) is False:
                    chosen = v; break
            if chosen is None:
                return None                       # support not actually valid
            bits = tuple((a >> j) & 1 for j in range(m))
            for i, t in enumerate(self.targets):
                if (chosen >> i) & 1:
                    onsets[t].append(bits)
        return onsets


def _set_cover(cands, weight, covers, time_limit=10.0):
    n = len(cands)
    if not covers:
        return []
    cost = np.array([weight(c) for c in cands], dtype=float)
    rows = []
    for cov in covers:
        row = np.zeros(n)
        for i in cov:
            row[i] = 1.0
        rows.append(row)
    A = np.vstack(rows)
    cons = LinearConstraint(A, lb=np.ones(len(rows)), ub=np.full(len(rows), np.inf))
    res = milp(c=cost, constraints=[cons], integrality=np.ones(n),
               bounds=Bounds(0, 1), options={"time_limit": time_limit})
    if res.x is None:
        return None
    return [cands[i] for i in range(n) if res.x[i] > 0.5]
