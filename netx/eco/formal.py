"""SAT-based rectification-signal validation for functional ECO (z3).

The simulation side (session.py) proposes candidate rectification signals
cheaply but its care set is incomplete, so a support that separates the
*sampled* onset/offset can still be wrong.  This module supplies the exact
formal counterpart, following the paper's "rectification signal validation":

A support set S is a *valid* single-target rectification support iff there is
no input pair (x1, x2) that S fails to distinguish yet that demand opposite
target values:

    UNSAT of   S(x1)=S(x2)  &&  onset(x1)  &&  offset(x2)

where, forcing the target net t,
    onset(x)  = (F|t=1 == G)(x) && (F|t=0 != G)(x)   -> t must be 1
    offset(x) = (F|t=0 == G)(x) && (F|t=1 != G)(x)   -> t must be 0

The single fixed constraint  onset(x1) && offset(x2)  is asserted once; each
candidate support is then just extra `s(x1)==s(x2)` equalities checked under
push/pop.  When SAT, the model's (x1, x2) is a *distinguishing counterexample*
that tells the greedy exactly which signal to add — CEGIS over supports, and
the same model feeds the simulation bank.  Feasibility (a single-target patch
can fix every input) is the separate query  F|t=0 != G && F|t=1 != G.
"""

from __future__ import annotations

import z3

from ..circuit.netlist import Gate, Netlist


def _full_topo(nl: Netlist) -> list[Gate]:
    cached = getattr(nl, "_eco_full_topo", None)
    if cached is not None and cached[0] == len(nl.gates):
        return cached[1]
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
    object.__setattr__(nl, "_eco_full_topo", (len(nl.gates), order))
    return order


def _encode(nl: Netlist, xs: dict[int, z3.BoolRef], pref: str,
            forced: dict[int, bool] | None = None) -> dict[int, z3.BoolRef]:
    """Encode the fanin cone of the POs as z3 Bool equalities. `xs` maps PI
    net -> z3 Bool; returns net -> z3 Bool for every evaluated net.  `forced`
    pins a net to a constant (the target-net forcing)."""
    forced = forced or {}
    v: dict[int, z3.BoolRef] = dict(xs)
    if nl.const0 is not None:
        v[nl.const0] = z3.BoolVal(False)
    if nl.const1 is not None:
        v[nl.const1] = z3.BoolVal(True)
    for net, val in forced.items():
        v[net] = z3.BoolVal(val)
    for g in _full_topo(nl):
        if g.out in forced:
            continue
        ins = [v[i] for i in g.ins]
        k = g.kind
        if k == "buf":
            e = ins[0]
        elif k == "not":
            e = z3.Not(ins[0])
        elif k == "and":
            e = z3.And(*ins)
        elif k == "nand":
            e = z3.Not(z3.And(*ins))
        elif k == "or":
            e = z3.Or(*ins)
        elif k == "nor":
            e = z3.Not(z3.Or(*ins))
        elif k == "xor":
            e = ins[0]
            for x in ins[1:]:
                e = z3.Xor(e, x)
        elif k == "xnor":
            e = ins[0]
            for x in ins[1:]:
                e = z3.Xor(e, x)
            e = z3.Not(e)
        else:
            raise ValueError(k)
        v[g.out] = e
    return v


class RectifyFormal:
    """Formal single-target rectification queries for one EcoSession target."""

    def __init__(self, session, target: str):
        self.s = session
        self.impl = session.impl
        self.golden = session.golden
        self.target = target
        self.tnet = session._net_by_name(self.impl, target)
        # every undriven target net needs a value to encode its fanout; the
        # current one is forced 0/1 for onset/offset, the rest baseline to 0
        self._tnets = {session._net_by_name(self.impl, t): t
                       for t in session.targets}
        self._build()

    def _base(self, cur: bool | None) -> dict:
        f = {n: False for n in self._tnets}
        if cur is not None:
            f[self.tnet] = cur
        return f

    # ---- shared PI vars (impl and golden reference the same names) --------
    def _pi(self, tag: str) -> dict:
        by_name = {}
        for w in self.impl.in_words:
            for i in range(w.width):
                by_name[(w.name, i)] = z3.Bool(f"{tag}_{w.name}_{i}")
        impl_pi = {b: by_name[(w.name, i)]
                   for w in self.impl.in_words for i, b in enumerate(w.bits)}
        gold_pi = {b: by_name[(w.name, i)]
                   for w in self.golden.in_words for i, b in enumerate(w.bits)}
        return by_name, impl_pi, gold_pi

    def _po_eq(self, fv, gv) -> z3.BoolRef:
        terms = []
        for wi in self.impl.out_words:
            wg = next(x for x in self.golden.out_words if x.name == wi.name)
            for bi, bg in zip(wi.bits, wg.bits):
                terms.append(fv[bi] == gv[bg])
        return z3.And(*terms) if terms else z3.BoolVal(True)

    def _onset(self, tag):
        _n, ipi, gpi = self._pi(tag)
        f1 = _encode(self.impl, ipi, tag + "1", self._base(True))
        f0 = _encode(self.impl, ipi, tag + "0", self._base(False))
        g = _encode(self.golden, gpi, tag + "g")
        eq1 = self._po_eq(f1, g)
        eq0 = self._po_eq(f0, g)
        return _n, z3.And(eq1, z3.Not(eq0)), z3.And(eq0, z3.Not(eq1)), \
            z3.And(z3.Not(eq0), z3.Not(eq1))     # onset, offset, infeasible

    def _build(self):
        # feasibility: any x with neither forcing matching G -> not single-fixable
        n_f, _on_f, _off_f, infeas = self._onset("f")
        self._feas_solver = z3.Solver()
        self._feas_solver.add(infeas)
        self._feas_names = n_f
        # conflict: onset(x1) && offset(x2) fixed; support adds S(x1)==S(x2)
        n1, on1, _o1, _i1 = self._onset("a")
        n2, _o2, off2, _i2 = self._onset("b")
        self._names1, self._names2 = n1, n2
        self._conf = z3.Solver()
        self._conf.add(on1, off2)
        # signal-value handles for the two instances (built lazily)
        self._sigcache: dict[str, tuple] = {}

    # ---- feasibility ------------------------------------------------------
    def feasible(self, timeout_ms: int = 20000) -> tuple[bool, dict | None]:
        self._feas_solver.set("timeout", timeout_ms)
        r = self._feas_solver.check()
        if r == z3.unsat:
            return True, None
        if r == z3.sat:
            return False, self._model_pattern(self._feas_solver.model(),
                                              self._feas_names)
        return None, None                        # unknown (timeout)

    # ---- support validation ----------------------------------------------
    def _sig(self, name: str):
        # value of `name` under each instance's PI vars (same-named z3 Bools
        # as onset("a") / offset("b"), so z3 interns them to the same vars)
        if not hasattr(self, "_v1"):
            self._v1 = _encode(self.impl, self._instance_pi("a"), "a",
                               self._base(None))
            self._v2 = _encode(self.impl, self._instance_pi("b"), "b",
                               self._base(None))
        net = self.s._net_by_name(self.impl, name)
        return self._v1[net], self._v2[net]

    def _instance_pi(self, tag):
        by_name = {}
        for w in self.impl.in_words:
            for i in range(w.width):
                by_name[(w.name, i)] = z3.Bool(f"{tag}_{w.name}_{i}")
        return {b: by_name[(w.name, i)]
                for w in self.impl.in_words for i, b in enumerate(w.bits)}

    def validate(self, support: list[str],
                 timeout_ms: int = 20000) -> tuple[bool, tuple | None]:
        """UNSAT -> support valid.  SAT -> (x1, x2) distinguishing cex pair
        (as PI-word dicts) that the support fails to separate."""
        self._conf.push()
        for nm in support:
            s1, s2 = self._sig(nm)
            self._conf.add(s1 == s2)
        self._conf.set("timeout", timeout_ms)
        r = self._conf.check()
        out: tuple | None = None
        if r == z3.sat:
            m = self._conf.model()
            out = (self._model_pattern(m, self._names1),
                   self._model_pattern(m, self._names2))
        self._conf.pop()
        return (r == z3.unsat), out

    def distinguisher(self, support, timeout_ms: int = 20000):
        """If `support` is invalid, return the cheapest signal that
        distinguishes the returned conflict pair (for the greedy)."""
        ok, pair = self.validate(support, timeout_ms)
        if ok or pair is None:
            return ok, None, pair
        x1, x2 = pair
        # evaluate all candidate signals on the two patterns via simulation
        vals = self.s._eval_two(x1, x2)          # {name: (bit1, bit2)}
        best = None
        for nm, (b1, b2) in vals.items():
            if b1 != b2 and (best is None or self.s.w(nm) < self.s.w(best)):
                best = nm
        return False, best, pair

    @staticmethod
    def _model_pattern(model, names) -> dict:
        pat: dict[str, int] = {}
        for (wname, i), var in names.items():
            b = model.eval(var, model_completion=True)
            if z3.is_true(b):
                pat[wname] = pat.get(wname, 0) | (1 << i)
            else:
                pat.setdefault(wname, 0)
        return pat
