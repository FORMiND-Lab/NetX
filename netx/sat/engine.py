"""NetX symbolic SAT engine — a first-class symbolic reasoning primitive.

SAT is a symbolic method (a propositional decision procedure over a Boolean
encoding of the netlist), so it belongs in NetX's verify layer alongside CEC,
not as an ad-hoc external call.  This module gives two reusable pieces:

  * `Tseitin` — encodes a NetX `Netlist` (or several copies of one, under
    different input-variable namespaces) into CNF, one propositional variable
    per net.  This is the symbolic *encoding* of gate-level logic.

  * `SatSolver` — an **incremental** solver wrapper (CaDiCaL via python-sat,
    with a z3 fallback).  The circuit is encoded once; queries differ only in
    their *assumption literals*, so repeated validation (e.g. testing many
    rectification supports) never re-encodes the netlist.  UNSAT under
    assumptions yields an unsat core; SAT yields a model.

The incrementality is the whole point: the reference ECO paper's rectification
validation is fast because it toggles selection variables over a fixed proof
model instead of rebuilding a fresh QBF/SAT instance per candidate.  `SatSolver`
gives NetX the same capability.
"""

from __future__ import annotations

from ..circuit.netlist import Gate, Netlist

try:                                             # preferred: incremental CaDiCaL
    from pysat.solvers import Cadical195 as _Cadical
    _HAVE_PYSAT = True
except Exception:                                # noqa: BLE001
    _HAVE_PYSAT = False


# --------------------------------------------------------------------------- #
#  CNF container + Tseitin gate encoding                                       #
# --------------------------------------------------------------------------- #
class Cnf:
    """A growing CNF: variables are positive ints, literals are signed ints."""

    def __init__(self) -> None:
        self.nvars = 0
        self.clauses: list[list[int]] = []

    def new_var(self) -> int:
        self.nvars += 1
        return self.nvars

    def add(self, clause: list[int]) -> None:
        self.clauses.append(clause)

    # y <-> const
    def set_const(self, y: int, val: bool) -> None:
        self.add([y] if val else [-y])

    # y <-> x
    def eq(self, y: int, x: int) -> None:
        self.add([-y, x])
        self.add([y, -x])

    # y <-> AND(xs)
    def gate_and(self, y: int, xs: list[int]) -> None:
        for x in xs:
            self.add([-y, x])
        self.add([y] + [-x for x in xs])

    # y <-> OR(xs)
    def gate_or(self, y: int, xs: list[int]) -> None:
        for x in xs:
            self.add([y, -x])
        self.add([-y] + xs)

    # y <-> a XOR b
    def gate_xor2(self, y: int, a: int, b: int) -> None:
        self.add([-y, -a, -b])
        self.add([-y, a, b])
        self.add([y, -a, b])
        self.add([y, a, -b])


class Tseitin:
    """Encode netlist gate cones into a shared CNF, one var per (instance,net)."""

    def __init__(self) -> None:
        self.cnf = Cnf()

    # ---- topo over ALL gates (dangling nets included, as ECO needs) -------
    @staticmethod
    def _topo(nl: Netlist) -> list[Gate]:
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

    def encode(self, nl: Netlist, in_lit: dict[int, int],
               forced: dict[int, bool | int] | None = None) -> dict[int, int]:
        """Encode one instance of `nl`.  `in_lit` maps PI net -> literal (the
        instance's input namespace).  `forced` pins nets either to a CONSTANT
        (bool — target forcing / baselining) or to an existing LITERAL (int —
        wires the net to a free/shared variable or another signal entirely,
        e.g. an existentially-quantified "some assignment" var shared across
        several encoded instances).  Returns net -> literal for every net."""
        cnf = self.cnf
        forced = forced or {}
        lit: dict[int, int] = dict(in_lit)
        if nl.const0 is not None:
            v = cnf.new_var(); cnf.set_const(v, False); lit[nl.const0] = v
        if nl.const1 is not None:
            v = cnf.new_var(); cnf.set_const(v, True); lit[nl.const1] = v
        for net, val in forced.items():
            if isinstance(val, bool):
                v = cnf.new_var(); cnf.set_const(v, val); lit[net] = v
            else:
                lit[net] = val                    # drive net from an existing literal
        for g in self._topo(nl):
            if g.out in forced:
                continue
            ins = [lit[i] for i in g.ins]
            y = cnf.new_var()
            k = g.kind
            if k == "buf":
                cnf.eq(y, ins[0])
            elif k == "not":
                cnf.eq(y, -ins[0])
            elif k == "and":
                cnf.gate_and(y, ins)
            elif k == "nand":
                t = cnf.new_var(); cnf.gate_and(t, ins); cnf.eq(y, -t)
            elif k == "or":
                cnf.gate_or(y, ins)
            elif k == "nor":
                t = cnf.new_var(); cnf.gate_or(t, ins); cnf.eq(y, -t)
            elif k in ("xor", "xnor"):
                acc = ins[0]
                for x in ins[1:]:
                    t = cnf.new_var(); cnf.gate_xor2(t, acc, x); acc = t
                cnf.eq(y, acc if k == "xor" else -acc)
            else:
                raise ValueError(f"unsupported gate kind {k}")
            lit[g.out] = y
        return lit


# --------------------------------------------------------------------------- #
#  Incremental solver wrapper                                                  #
# --------------------------------------------------------------------------- #
class SatSolver:
    """Incremental SAT over a fixed CNF; queries vary by assumption literals.

    Backed by CaDiCaL (python-sat) when available, else z3 as a fallback so the
    engine is always usable.  `solve(assumptions)` returns True/False/None
    (None = solver-reported unknown, only possible with a budget)."""

    def __init__(self, cnf: Cnf):
        self.cnf = cnf
        self._model: list[int] | None = None
        self._core: list[int] | None = None
        if _HAVE_PYSAT:
            self._s = _Cadical(bootstrap_with=cnf.clauses, with_proof=False)
            self._z3 = None
        else:
            self._init_z3()

    # ---- incremental growth (selectors added after bootstrap) -------------
    def new_var(self) -> int:
        return self.cnf.new_var()

    def add_clause(self, clause: list[int]) -> None:
        self.cnf.add(clause)
        if _HAVE_PYSAT:
            self._s.add_clause(clause)
        else:
            for l in clause:
                self._b.setdefault(abs(l), self._z3.Bool(f"v{abs(l)}"))
            self._solver.add(self._z3.Or(*[self._lit(l) for l in clause]))

    # ---- CaDiCaL path -----------------------------------------------------
    def solve(self, assumptions: list[int] | None = None) -> bool | None:
        assumptions = assumptions or []
        if _HAVE_PYSAT:
            r = self._s.solve(assumptions=assumptions)
            self._model = self._s.get_model() if r else None
            self._core = self._s.get_core() if r is False else None
            return r
        return self._solve_z3(assumptions)

    def value(self, lit: int) -> bool:
        """Truth value of a variable/literal in the last SAT model."""
        if self._model is None:
            raise RuntimeError("no model; call solve() and get SAT first")
        var = abs(lit)
        val = self._model[var - 1] > 0 if _HAVE_PYSAT else self._zval[var]
        return val if lit > 0 else not val

    def core(self) -> list[int] | None:
        """Assumption literals in the unsat core of the last UNSAT solve."""
        return self._core

    # ---- z3 fallback ------------------------------------------------------
    def _init_z3(self):
        import z3
        self._z3 = z3
        self._b = {v: z3.Bool(f"v{v}") for v in range(1, self.cnf.nvars + 1)}
        self._solver = z3.Solver()
        for cl in self.cnf.clauses:
            self._solver.add(z3.Or(*[self._lit(l) for l in cl]))

    def _lit(self, l):
        b = self._b[abs(l)]
        return b if l > 0 else self._z3.Not(b)

    def _solve_z3(self, assumptions):
        r = self._solver.check([self._lit(l) for l in assumptions])
        if r == self._z3.sat:
            m = self._solver.model()
            self._zval = {v: bool(m.eval(self._b[v], model_completion=True))
                          for v in self._b}
            self._model = True
            self._core = None
            return True
        if r == self._z3.unsat:
            self._model = None
            core = self._solver.unsat_core()
            self._core = None       # z3 core is over expr; skip literal mapping
            return False
        return None
