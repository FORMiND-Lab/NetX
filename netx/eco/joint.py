"""ECO joint multi-target rectification, expressed on the general SAT joint
resynthesis engine (netx.sat.learn.JointResynthesizer).

The ECO-specific part is only the *joint care model*: forcing all `k` undriven
targets to a vector v and comparing to golden gives work(v,x) = "v is correct
at x".  Everything else — joint support validation, minimum/greedy search,
per-target truth-table synthesis — is the task-neutral machinery shared with
single-target rectification (netx.eco.formal_inc.RectifyCare is the k=1 case
of the same idea).  `JointRectify` adds only ECO-domain glue: building `Patch`
objects from the synthesized truth tables, splicing them into the netlist, and
abc-CEC verification.
"""

from __future__ import annotations

import copy
import os
import tempfile

import numpy as np

from ..sat.engine import Tseitin
from ..sat.learn import JointFreeInstance, JointResynthesizer
from .functional import _forward_reachable


class JointRectifyCare:
    """Joint care model for all of an EcoSession's undriven targets: work(v,x)
    = forcing every target to v's bits makes the implementation match golden."""

    def __init__(self, session):
        self.s = session
        self.impl = session.impl
        self.golden = session.golden
        self.targets = list(session.targets)
        self.tnets = [session._net_by_name(self.impl, t) for t in self.targets]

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
        return {self.tnets[i]: bool((v >> i) & 1) for i in range(len(self.tnets))}

    def _ipi_gpi_from_by(self, by):
        """Rebuild the impl/golden PI maps from an existing `pi_by_name` dict
        (shares the SAME variables as a prior `free_instance` call for the
        same tag, so the encoded input is the identical logical x)."""
        ipi = {b: by[(w.name, i)]
               for w in self.impl.in_words for i, b in enumerate(w.bits)}
        gpi = {b: by[(w.name, i)]
               for w in self.golden.in_words for i, b in enumerate(w.bits)}
        return ipi, gpi

    def _work(self, enc, tag, k):
        by, ipi, gpi = self._pi(enc, tag)
        g = enc.encode(self.golden, gpi)
        work = [self._po_eq(enc, enc.encode(self.impl, ipi, self._forcing(v)), g)
                for v in range(1 << k)]
        clean = enc.encode(self.impl, ipi, {n: False for n in self.tnets})
        return by, work, clean

    # ---- JointCareModel interface -----------------------------------------
    def free_instance(self, enc: Tseitin, tag: str, k: int) -> JointFreeInstance:
        """O(1)-cost instance: the k targets driven by k FRESH free variables
        (not enumerated) via Tseitin.encode's literal-forcing; work = "some
        assignment of those free vars fixes this input" (existential — the SAT
        solver picks the target vector jointly with the input, one circuit
        copy regardless of k)."""
        by, ipi, gpi = self._pi(enc, tag)
        g = enc.encode(self.golden, gpi)
        tvars = [enc.cnf.new_var() for _ in range(k)]
        forced = {self.tnets[i]: tvars[i] for i in range(k)}
        fv = enc.encode(self.impl, ipi, forced)
        work = self._po_eq(enc, fv, g)
        return JointFreeInstance(by, work, fv, tvars)

    def instance_for_vs(self, enc: Tseitin, tag: str, pi_by_name: dict, vs):
        """Encode work(v,x) for a specific subset of vectors, over the SAME x
        as a prior `free_instance(enc, tag, k)` call (`pi_by_name` shares its
        variables) — the incremental-exclusion building block."""
        ipi, gpi = self._ipi_gpi_from_by(pi_by_name)
        g = enc.encode(self.golden, gpi)
        return {v: self._po_eq(enc, enc.encode(self.impl, ipi, self._forcing(v)), g)
                for v in vs}

    def simulate_work(self, pattern: dict, v: int) -> bool:
        """Cheap check (no SAT): does target vector v fix `pattern`?  Reuses
        the session's existing single-pattern simulation helpers."""
        forced_pi = self.s._forced_from_pat(pattern)     # name-keyed PI forcing
        forced_impl = dict(forced_pi)
        z = np.zeros(self.s.n_lanes, np.uint64)
        for i, t in enumerate(self.targets):
            arr = z.copy()
            if (v >> i) & 1:
                arr[0] = np.uint64(1)
            forced_impl[t] = arr
        fv = self.s._sim(self.impl, forced_impl)
        gv = self.s._sim(self.golden, forced_pi)
        for wi in self.impl.out_words:
            wg = next(x for x in self.golden.out_words if x.name == wi.name)
            for bi, bg in zip(wi.bits, wg.bits):
                if (int(fv[bi][0]) & 1) != (int(gv[bg][0]) & 1):
                    return False
        return True

    def synth_instance(self, enc: Tseitin, tag: str, k: int):
        _by, work, clean = self._work(enc, tag, k)
        return clean, work

    def infeasible_literal(self, enc: Tseitin, tag: str, k: int):
        """A literal true iff no target vector v fixes x: ⋀_v ¬work(v,x)."""
        _by, work, _clean = self._work(enc, tag, k)
        neg = []
        for w in work:
            n = enc.cnf.new_var()
            enc.cnf.add([-n, -w]); enc.cnf.add([n, w])
            neg.append(n)
        v = enc.cnf.new_var(); enc.cnf.gate_and(v, neg); return v


def _joint_resynth(session):
    """Build a JointResynthesizer over every target, candidates = base signals
    that are not any target's fanout (their values change once patched)."""
    care = JointRectifyCare(session)
    k = len(care.tnets)
    forbid = _forward_reachable(session.impl, set(care.tnets))
    pool = {}
    for t in session.targets:
        for n in session.candidate_nets(t):
            allowed=getattr(session,'_joint_candidate_allowlist',None)
            if allowed is not None and n not in allowed:continue
            nid = session._net_by_name(session.impl, n)
            if nid not in forbid:
                pool[nid] = n
    return JointResynthesizer(care, k, list(pool),
                              weight=lambda nid: session.w(pool.get(nid, ""))), pool


class JointRectify:
    """ECO facade: joint-rectify every undriven target of an EcoSession."""

    def __init__(self, session):
        self.s = session
        self.r, self.id2name = _joint_resynth(session)
        self.targets = list(session.targets)
        self.k = self.r.k
        self.cand = list(self.id2name)

    def feasible(self, budget_s=30.0):
        return self.r.feasible(budget_s=budget_s)[0]

    def min_support(self, budget_s=600.0):
        return self.r.min_support(budget_s=budget_s)

    def greedy_support(self, budget_s=120.0):
        return self.r.greedy_support(budget_s=budget_s)

    def validate(self, support):
        ok, cover, _pair = self.r.validate(support)
        return ok, cover

    def synthesize(self, support, max_patterns=200_000, budget_s=None):
        onsets = self.r.synthesize(support, max_patterns=max_patterns,
                                   budget_s=budget_s)
        if onsets is None:
            return None
        return dict(zip(self.targets, onsets))

    def solve(self, budget_s=180.0, prove_optimal=False):
        """Rectify all targets jointly.  Returns dict with per-target patches,
        the shared support, resource weight, and the abc-CEC result."""
        import time
        t0 = time.time()
        from .session import Patch
        # a CONFIRMED infeasibility (False) aborts; an unknown/timed-out check
        # (None) does not — proving infeasibility can be as hard as the search
        # itself for some circuits, and the support search below will fail on
        # its own if the problem truly has no valid support, so it's not worth
        # blocking on an expensive one-time check that hasn't paid off quickly
        feas_budget = min(30.0, budget_s)
        if self.feasible(budget_s=feas_budget) is False:
            return {"ok": False, "reason": "jointly infeasible (no target vector "
                    "fixes some input)"}
        sup = None
        remaining = max(0.0, budget_s - (time.time() - t0))
        if prove_optimal:
            sup, _opt = self.min_support(budget_s=remaining)
            if sup is not None and self.validate(sup)[0] is not True:
                sup = None
        if sup is None:
            remaining = max(0.0, budget_s - (time.time() - t0))
            sup = self.greedy_support(budget_s=remaining)
        if sup is None:
            return {"ok": False, "reason": "no valid joint support in budget"}
        remaining = max(0.0, budget_s - (time.time() - t0))
        onsets = self.synthesize(sup, budget_s=remaining)
        if onsets is None:
            return {"ok": False, "reason": "support too wide / not realizable "
                    "in budget"}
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
        return verify_patches(self.s, patches)


def net_names(nl):
    """Name -> net id, ports by bit name, matching EcoSession._net_by_name."""
    names = {}
    for w in nl.in_words + nl.out_words:
        for i, b in enumerate(w.bits):
            names.setdefault(w.name if w.width == 1 else f"{w.name}[{i}]", b)
    for nid, nm in nl.net_names.items():
        names[nm] = nid
    return names


def apply_patches(session, nl, patches):
    """A copy of `nl` with each patched target driven by its patch gates."""
    nl = copy.deepcopy(nl)
    names = net_names(nl)
    for t, p in patches.items():
        tnet = names[t]
        nl.gates = [g for g in nl.gates if g.out != tnet]
        name2net = {}

        def net_of(nm):
            if nm in ("1'b0", "1'b1"):
                return nl.get_const(int(nm[-1]))
            return name2net[nm] if nm in name2net else names[nm]
        if p.kind == "const":
            nl.add_gate("buf", tnet, (nl.get_const(p.const),))
        elif p.kind == "wire":
            nl.add_gate("buf", tnet, (net_of(p.expr),))
        else:
            for k, ins, out in p.ops[:-1]:
                nid = nl.new_net(out); name2net[out] = nid
                nl.add_gate(k, nid, tuple(net_of(i) for i in ins))
            k, ins, _o = p.ops[-1]
            nl.add_gate(k, tnet, tuple(net_of(i) for i in ins))
    object.__setattr__(nl, "_topo_cache", None)
    object.__setattr__(nl, "_driver_map", None)
    return nl


def verify_patches(session, patches):
    """ABC CEC of the implementation with every patch applied against golden."""
    from ..verify.cec import netlist_to_verilog, _to_aig, _abc_cec
    nl = apply_patches(session, session.impl, patches)
    tmp = tempfile.mkdtemp(prefix="netxjoint_")
    pv = os.path.join(tmp, "p.v"); gv = os.path.join(tmp, "g.v")
    open(pv, "w").write(netlist_to_verilog(nl, nl.out_words, "top"))
    open(gv, "w").write(netlist_to_verilog(session.golden,
                                           session.golden.out_words, "top"))
    pa = os.path.join(tmp, "pa.aig"); ga = os.path.join(tmp, "ga.aig")
    _to_aig(pv, pa, "top", 240); _to_aig(gv, ga, "top", 240)
    return _abc_cec(pa, ga, 180)[0]
