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

from hashlib import sha256

from ..circuit.netlist import Gate, Netlist

try:                                             # preferred: incremental CaDiCaL
    from pysat.solvers import Cadical195 as _Cadical
    _HAVE_PYSAT = True
except Exception:                                # noqa: BLE001
    _HAVE_PYSAT = False


# --------------------------------------------------------------------------- #
#  CNF container + Tseitin gate encoding                                       #
# --------------------------------------------------------------------------- #
class _GateBuilder:
    """Tseitin gate constraints expressed purely via `.add(clause)` — a mixin
    shared by `Cnf` (batch: clauses land in a list, pushed to a solver as one
    bootstrap) and `SatSolver` (live: each `.add()` pushes straight into the
    running incremental solver).  This is what lets `Tseitin.encode` target
    EITHER a throwaway `Cnf` or a already-running `SatSolver` interchangeably
    — true incremental encoding (growing a live query with new gates costs
    only the new gates, no rebuild-from-scratch), not just incremental
    *solving* (new assumptions/clauses over an already-fixed CNF)."""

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


class Cnf(_GateBuilder):
    """A growing CNF: variables are positive ints, literals are signed ints."""

    def __init__(self) -> None:
        self.nvars = 0
        self.clauses: list[list[int]] = []

    def new_var(self) -> int:
        self.nvars += 1
        return self.nvars

    def add(self, clause: list[int]) -> None:
        self.clauses.append(clause)


def dimacs_lines(cnf: Cnf):
    """Serialize the variable count and ordered clauses for reproducible replay."""
    yield f'p cnf {cnf.nvars} {len(cnf.clauses)}\n'.encode('ascii')
    for clause in cnf.clauses:
        yield (' '.join(map(str, clause)) + ' 0\n').encode('ascii')


def dimacs_sha256(cnf: Cnf) -> str:
    """Fingerprint the exact DIMACS variables and ordered clauses."""
    digest = sha256()
    for line in dimacs_lines(cnf):
        digest.update(line)
    return digest.hexdigest()


class Tseitin:
    """Encode netlist gate cones into a CNF sink, one var per (instance,net).

    `sink` defaults to a fresh throwaway `Cnf` (the usual case: build once,
    hand to a new `SatSolver`).  Passing an already-running `SatSolver` as
    `sink` instead makes `encode()` push its gates directly into the LIVE
    solver — true incremental growth of a persistent query (see
    `JointResynthesizer._add_known_v` for why this matters: excluding one more
    target vector from an existing search should cost only that vector's
    circuit copy, not a full re-encode of everything excluded so far)."""

    def __init__(self, sink=None) -> None:
        self.cnf = sink if sink is not None else Cnf()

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
            lit[g.out] = self.gate(g.kind, [lit[i] for i in g.ins])
        return lit

    def gate(self, k: str, ins: list[int]) -> int:
        """Encode one gate over existing literals; return its output literal."""
        cnf = self.cnf
        y = cnf.new_var()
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
        return y


# --------------------------------------------------------------------------- #
#  Incremental solver wrapper                                                  #
# --------------------------------------------------------------------------- #
class SatSolver(_GateBuilder):
    """Incremental SAT over a fixed CNF; queries vary by assumption literals.

    Backed by CaDiCaL (python-sat) when available, else z3 as a fallback so the
    engine is always usable.  `solve(assumptions)` returns True/False/None
    (None = solver-reported unknown, only possible with a budget).

    Inherits `_GateBuilder` (set_const/eq/gate_and/gate_or/gate_xor2) via
    `.add()` = `.add_clause()`, so it satisfies the same interface `Cnf` does
    — a `Tseitin(sink=some_sat_solver)` can encode gates DIRECTLY into an
    already-running solver, incrementally, with no rebuild."""

    def __init__(self, cnf: Cnf):
        self.cnf = cnf
        self._model: dict[int, bool] | None = None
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

    add = add_clause          # `_GateBuilder` calls `.add(...)`

    # ---- CaDiCaL path -----------------------------------------------------
    def solve(self, assumptions: list[int] | None = None, *, conflicts: int | None = None) -> bool | None:
        assumptions = assumptions or []
        if conflicts is not None:
            if isinstance(conflicts,bool) or not isinstance(conflicts,int) or conflicts<1:
                raise ValueError('conflicts must be a positive integer')
            if not _HAVE_PYSAT:
                self._model=None;self._core=None
                return None  # Never substitute an unbounded fallback query.
        if _HAVE_PYSAT:
            if conflicts is None:r = self._s.solve(assumptions=assumptions)
            else:
                self._s.conf_budget(conflicts)
                try:r = self._s.solve_limited(assumptions=assumptions)
                finally:self._s.conf_budget(-1)
            # get_model() is SPARSE: it only reports variables that appear in
            # some clause seen so far, NOT a dense array indexed by var-1 (a
            # variable allocated via new_var() but never yet clause-referenced
            # — or one that only appears in clauses added after a lower-
            # numbered gap — is simply absent).  Index by variable id via a
            # dict, not by position, or reads silently misalign/IndexError.
            self._model = ({abs(l): l > 0 for l in self._s.get_model()}
                           if r else None)
            self._core = self._s.get_core() if r is False else None
            return r
        return self._solve_z3(assumptions)

    @staticmethod
    def supports_conflict_budget():
        """Whether a bounded native query is available in this installation."""
        return _HAVE_PYSAT

    def close(self):
        """Release this solver's native allocation after a bounded proof phase."""
        if _HAVE_PYSAT:self._s.delete()
        self._model=None;self._core=None

    def value(self, lit: int) -> bool:
        """Truth value of a variable/literal in the last SAT model.  A
        variable absent from the model is unconstrained by every clause seen
        (don't-care) — defaults to False, deterministically, within this
        model."""
        if self._model is None:
            raise RuntimeError("no model; call solve() and get SAT first")
        var = abs(lit)
        val = self._model.get(var, False) if _HAVE_PYSAT else self._zval[var]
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
