"""ECO rectification expressed on the general SAT resynthesis engine.

The ECO-specific part is only the *care model*: forcing a target net to 1 vs 0
and comparing the forced implementation to golden yields the target's onset /
offset / don't-care.  Everything else — support validation, minimum/greedy
support search, exact function synthesis — is the task-neutral machinery in
netx.sat.learn.  `RectifyCare` is that care model; `RectifyIncremental` is a
thin backward-compatible wrapper (feasible/validate) over a Resynthesizer.
"""

from __future__ import annotations

from ..sat.engine import Tseitin
from ..sat.learn import Resynthesizer, Instance


class RectifyCare:
    """Target-forcing care model for one EcoSession target (net or word bit)."""

    def __init__(self, session, target: str):
        self.s = session
        self.impl = session.impl
        self.golden = session.golden
        self.target = target
        self.tnet = session._net_by_name(self.impl, target)
        self._tnets = {session._net_by_name(self.impl, t): t
                       for t in session.targets}

    # every undriven target needs a value; force the current one, baseline rest
    def _base(self, cur):
        f = {n: False for n in self._tnets}
        if cur is not None:
            f[self.tnet] = cur
        return f

    def _pi_vars(self, enc, tag):
        by_name = {}
        for w in self.impl.in_words:
            for i in range(w.width):
                by_name[(w.name, i)] = enc.cnf.new_var()
        ipi = {b: by_name[(w.name, i)]
               for w in self.impl.in_words for i, b in enumerate(w.bits)}
        gpi = {b: by_name[(w.name, i)]
               for w in self.golden.in_words for i, b in enumerate(w.bits)}
        return by_name, ipi, gpi

    def _po_eq(self, enc, fv, gv) -> int:
        cnf = enc.cnf
        eqs = []
        for wi in self.impl.out_words:
            wg = next(x for x in self.golden.out_words if x.name == wi.name)
            for bi, bg in zip(wi.bits, wg.bits):
                e = cnf.new_var()
                a, b = fv[bi], gv[bg]
                cnf.add([-e, -a, b]); cnf.add([-e, a, -b])
                cnf.add([e, -a, -b]); cnf.add([e, a, b])
                eqs.append(e)
        allv = cnf.new_var()
        cnf.gate_and(allv, eqs)
        return allv

    def _neg(self, enc, lit) -> int:
        n = enc.cnf.new_var()
        enc.cnf.add([-n, -lit]); enc.cnf.add([n, lit])
        return n

    def _forced(self, enc, tag):
        """Encode F|t=1, F|t=0, G under one PI instance; return (by_name,
        onset, offset, f0-net→lit)."""
        by_name, ipi, gpi = self._pi_vars(enc, tag)
        f1 = enc.encode(self.impl, ipi, self._base(True))
        f0 = enc.encode(self.impl, ipi, self._base(False))
        g = enc.encode(self.golden, gpi)
        eq1 = self._po_eq(enc, f1, g)
        eq0 = self._po_eq(enc, f0, g)
        onset = enc.cnf.new_var()
        enc.cnf.gate_and(onset, [eq1, self._neg(enc, eq0)])   # t must be 1
        offset = enc.cnf.new_var()
        enc.cnf.gate_and(offset, [eq0, self._neg(enc, eq1)])  # t must be 0
        return by_name, onset, offset, f0

    # ---- CareModel interface ---------------------------------------------
    def instance(self, enc: Tseitin, tag: str) -> Instance:
        by_name, onset, offset, f0 = self._forced(enc, tag)
        return Instance(by_name, onset, offset, f0)

    def synth_instance(self, enc: Tseitin, tag: str):
        _n, onset, _off, f0 = self._forced(enc, tag)
        return f0, onset

    def infeasible_literal(self, enc: Tseitin, tag: str):
        by_name, ipi, gpi = self._pi_vars(enc, tag)
        f1 = enc.encode(self.impl, ipi, self._base(True))
        f0 = enc.encode(self.impl, ipi, self._base(False))
        g = enc.encode(self.golden, gpi)
        eq1 = self._po_eq(enc, f1, g)
        eq0 = self._po_eq(enc, f0, g)
        infeas = enc.cnf.new_var()
        enc.cnf.gate_and(infeas, [self._neg(enc, eq1), self._neg(enc, eq0)])
        return infeas, by_name


def _resynth(session, target) -> Resynthesizer:
    care = RectifyCare(session, target)
    cand_ids = [session._net_by_name(session.impl, n)
                for n in session.candidate_nets(target)]
    id2name = {session._net_by_name(session.impl, n): n
               for n in session.candidate_nets(target)}
    return Resynthesizer(care, cand_ids,
                         weight=lambda nid: session.w(id2name.get(nid, ""))), id2name


class RectifyIncremental:
    """Backward-compatible ECO facade over the general Resynthesizer."""

    def __init__(self, session, target: str):
        self.s = session
        self.target = target
        self.r, self._id2name = _resynth(session, target)
        self._name2id = {v: k for k, v in self._id2name.items()}

    def feasible(self, timeout_ms: int = 20000):
        return self.r.feasible(timeout_ms)

    def validate(self, support, timeout_ms: int = 20000):
        ids = [self._name2id[n] for n in support if n in self._name2id]
        ok, _cover, pair = self.r.validate(ids, timeout_ms)
        return ok, pair
