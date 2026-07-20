"""Incremental single-target rectification validation on NetX's SAT engine.

Same queries as `formal.RectifyFormal` (feasibility + support validation) but
encoded **once** into CNF and solved incrementally with CaDiCaL: the onset/
offset miter is fixed hard clauses, and each candidate rectification signal `s`
gets a persistent *selection variable* `e_s` with

    e_s -> ( s(x1) == s(x2) )

so validating a support is just `solve(assumptions=[e_s for s in support])` —
no re-encoding.  UNSAT => the support separates every conflicting care pair =>
valid; SAT => the model is a distinguishing (x1, x2) pair.  This is the paper's
"toggle selection variables over a fixed proof model" made concrete on NetX's
symbolic verify layer, replacing the z3 six-copy rebuild per query.
"""

from __future__ import annotations

from ..verify.sat import Tseitin, SatSolver


class RectifyIncremental:
    """Drop-in for RectifyFormal, backed by the incremental NetX SAT engine."""

    def __init__(self, session, target: str):
        self.s = session
        self.impl = session.impl
        self.golden = session.golden
        self.target = target
        self.tnet = session._net_by_name(self.impl, target)
        self._tnets = {session._net_by_name(self.impl, t): t
                       for t in session.targets}
        self._sel: dict[str, int] = {}            # candidate name -> e_s var
        self._build_conf()
        self._build_feas()

    # ---- shared helpers ---------------------------------------------------
    def _base(self, cur):
        f = {n: False for n in self._tnets}
        if cur is not None:
            f[self.tnet] = cur
        return f

    def _pi_vars(self, enc: Tseitin, tag: str):
        """Fresh CNF var per PI bit, keyed by (word, bit); return (by_name,
        impl_map, golden_map) so impl and golden share the same input vars."""
        by_name = {}
        for w in self.impl.in_words:
            for i in range(w.width):
                by_name[(w.name, i)] = enc.cnf.new_var()
        impl_pi = {b: by_name[(w.name, i)]
                   for w in self.impl.in_words for i, b in enumerate(w.bits)}
        gold_pi = {b: by_name[(w.name, i)]
                   for w in self.golden.in_words for i, b in enumerate(w.bits)}
        return by_name, impl_pi, gold_pi

    def _po_eq_var(self, enc: Tseitin, fv, gv) -> int:
        """A CNF var true iff every PO bit of the impl copy equals golden."""
        cnf = enc.cnf
        eqs = []
        for wi in self.impl.out_words:
            wg = next(x for x in self.golden.out_words if x.name == wi.name)
            for bi, bg in zip(wi.bits, wg.bits):
                e = cnf.new_var()                 # e <-> (fv[bi] == gv[bg])
                a, b = fv[bi], gv[bg]
                cnf.add([-e, -a, b]); cnf.add([-e, a, -b])
                cnf.add([e, -a, -b]); cnf.add([e, a, b])
                eqs.append(e)
        allv = cnf.new_var()
        cnf.gate_and(allv, eqs)                   # allv <-> AND(eqs)
        return allv

    def _instance(self, enc: Tseitin, tag: str):
        """Encode one PI-namespace instance: F|t=1, F|t=0, G; return the input
        var map, the two PO-eq vars, and the F|t=0 net->lit map (for reading
        candidate signals, which are independent of the forced target)."""
        by_name, ipi, gpi = self._pi_vars(enc, tag)
        f1 = enc.encode(self.impl, ipi, self._base(True))
        f0 = enc.encode(self.impl, ipi, self._base(False))
        g = enc.encode(self.golden, gpi)
        eq1 = self._po_eq_var(enc, f1, g)
        eq0 = self._po_eq_var(enc, f0, g)
        return by_name, eq1, eq0, f0

    # ---- conflict model (support validation) ------------------------------
    def _build_conf(self):
        enc = Tseitin()
        na, eq1a, eq0a, self._va = self._instance(enc, "a")   # onset at a
        nb, eq1b, eq0b, self._vb = self._instance(enc, "b")   # offset at b
        # onset(a): eq1a=1, eq0a=0 ; offset(b): eq0b=1, eq1b=0  (hard)
        enc.cnf.add([eq1a]); enc.cnf.add([-eq0a])
        enc.cnf.add([eq0b]); enc.cnf.add([-eq1b])
        self._names_a, self._names_b = na, nb
        self._conf = SatSolver(enc.cnf)

    def _selector(self, name: str) -> int:
        e = self._sel.get(name)
        if e is not None:
            return e
        net = self.s._net_by_name(self.impl, name)
        sa, sb = self._va[net], self._vb[net]
        e = self._conf.new_var()
        # e -> (sa == sb)
        self._conf.add_clause([-e, -sa, sb])
        self._conf.add_clause([-e, sa, -sb])
        self._sel[name] = e
        return e

    def validate(self, support, timeout_ms: int = 20000):
        assum = [self._selector(nm) for nm in support]
        r = self._conf.solve(assum)
        if r is False:
            return True, None                     # UNSAT -> valid
        if r is None:
            return None, None
        x1 = self._model_pattern(self._conf, self._names_a)
        x2 = self._model_pattern(self._conf, self._names_b)
        return False, (x1, x2)

    # ---- feasibility model ------------------------------------------------
    def _build_feas(self):
        enc = Tseitin()
        _n, eq1, eq0, _f0 = self._instance(enc, "f")
        # infeasible(x): neither forcing matches golden -> ¬eq1 ∧ ¬eq0
        infeas = enc.cnf.new_var()
        enc.cnf.gate_and(infeas, [self._neg(enc, eq1), self._neg(enc, eq0)])
        self._feas = SatSolver(enc.cnf)
        self._feas_infeas = infeas
        self._feas_names = _n

    @staticmethod
    def _neg(enc: Tseitin, lit: int) -> int:
        n = enc.cnf.new_var()
        enc.cnf.add([-n, -lit]); enc.cnf.add([n, lit])   # n <-> ¬lit
        return n

    def feasible(self, timeout_ms: int = 20000):
        r = self._feas.solve([self._feas_infeas])
        if r is False:
            return True, None                     # no infeasible input -> feasible
        if r is None:
            return None, None
        return False, self._model_pattern(self._feas, self._feas_names)

    # ---- model -> PI-word pattern ----------------------------------------
    @staticmethod
    def _model_pattern(solver: SatSolver, names) -> dict:
        pat: dict[str, int] = {}
        for (wname, i), var in names.items():
            if solver.value(var):
                pat[wname] = pat.get(wname, 0) | (1 << i)
            else:
                pat.setdefault(wname, 0)
        return pat
