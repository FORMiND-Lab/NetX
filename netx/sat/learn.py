"""Resynthesis / function learning by SAT — a domain-agnostic symbolic engine.

The question "can signal T be expressed as a function of a set of existing
signals S, and if so what function?" underlies functional ECO (rectification),
resubstitution, and Boolean matching.  This module answers it exactly, on the
SAT engine, independent of any task:

  * **support validation** — S is a valid support for T iff there is no input
    pair (x1, x2) that S fails to separate yet on which T must take opposite
    values.  UNSAT of  onset(x1) ∧ offset(x2) ∧ ⋀_{s∈S} s(x1)=s(x2)  proves it;
    a SAT model is a distinguishing counterexample *and* names (from the same
    model) exactly which candidate signals separate that pair — no simulation.
  * **minimum support** — the least-weight valid S is a weighted minimum set
    cover of the discovered conflict pairs; solved exactly by CEGIS + MILP
    (add a pair on SAT, re-cover, until UNSAT ⇒ provably optimal).
  * **exact function** — with S validated, the truth table of T over S is read
    off by one SAT query per support assignment.

A `CareModel` supplies what is task-specific: how to encode, for a shared input
space, the onset/offset of the target and the candidate signals' values.  ECO's
target-forcing model and pure resubstitution against a golden output are two
such models (see netx.eco).  Everything below is task-neutral.
"""

from __future__ import annotations

import time
from typing import Protocol

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp

from .engine import Tseitin, SatSolver


# --------------------------------------------------------------------------- #
#  What a task must provide                                                    #
# --------------------------------------------------------------------------- #
class Instance:
    """One input-namespace copy: PI vars, the target's onset/offset literals,
    and a net->literal map for reading candidate signal values."""
    def __init__(self, pi_by_name, onset, offset, read):
        self.pi_by_name = pi_by_name
        self.onset = onset
        self.offset = offset
        self.read = read


class CareModel(Protocol):
    """Task-specific encoding of a resynthesis target over an input space."""

    def instance(self, enc: Tseitin, tag: str) -> Instance: ...

    def synth_instance(self, enc: Tseitin, tag: str):
        """Return (read: net->lit, want1: lit) for the exact-function query:
        want1 is true exactly on inputs where the target must be 1."""
        ...

    def infeasible_literal(self, enc: Tseitin, tag: str):
        """Optional: a literal true on inputs no single-target patch can fix
        (feasibility check).  Return None if the task is always feasible."""
        return None


# --------------------------------------------------------------------------- #
#  The engine                                                                  #
# --------------------------------------------------------------------------- #
class Resynthesizer:
    """SAT resynthesis of one target over candidate signals (net ids)."""

    def __init__(self, care: CareModel, candidate_nets, weight=None):
        self.care = care
        self.cands = list(candidate_nets)
        self.weight = weight or (lambda _n: 1.0)
        self._build()

    def _build(self):
        enc = Tseitin()
        a = self.care.instance(enc, "a")
        b = self.care.instance(enc, "b")
        enc.cnf.add([a.onset]); enc.cnf.add([b.offset])   # onset(x1) ∧ offset(x2)
        # a selection var per candidate: e_s -> read_a[s] == read_b[s]
        self._sel = {}
        self._ra, self._rb = {}, {}
        for n in self.cands:
            if n not in a.read or n not in b.read:
                continue
            sa, sb = a.read[n], b.read[n]
            e = enc.cnf.new_var()
            enc.cnf.add([-e, -sa, sb]); enc.cnf.add([-e, sa, -sb])
            self._sel[n] = e
            self._ra[n] = sa; self._rb[n] = sb
        self._names_a, self._names_b = a.pi_by_name, b.pi_by_name
        self._conf = SatSolver(enc.cnf)
        self._built_conf_enc = enc

    # ---- feasibility ------------------------------------------------------
    def feasible(self, timeout_ms: int = 20000):
        enc = Tseitin()
        lit = self.care.infeasible_literal(enc, "f")
        if lit is None:
            return True, None
        s = SatSolver(enc.cnf)
        r = s.solve([lit])
        if r is False:
            return True, None
        if r is None:
            return None, None
        return False, None

    # ---- support validation ----------------------------------------------
    def validate(self, support, timeout_ms: int = 20000):
        """(valid, cover, pair): valid True ⇒ UNSAT (support works).  On SAT,
        `cover` is the set of candidate nets that separate the cex pair and
        `pair` is (pattern_a, pattern_b) as PI-word dicts."""
        assum = [self._sel[n] for n in support if n in self._sel]
        r = self._conf.solve(assum)
        if r is False:
            return True, None, None
        if r is None:
            return None, None, None
        cover = {n for n in self._sel
                 if self._conf.value(self._ra[n]) != self._conf.value(self._rb[n])}
        pair = (self._pattern(self._names_a), self._pattern(self._names_b))
        return False, cover, pair

    def _pattern(self, names):
        pat = {}
        for (w, i), v in names.items():
            if self._conf.value(v):
                pat[w] = pat.get(w, 0) | (1 << i)
            else:
                pat.setdefault(w, 0)
        return pat

    # ---- minimum-weight support (CEGIS + weighted set cover) -------------
    def min_support(self, budget_s: float = 600.0, forbid=None,
                    timeout_ms: int = 20000):
        """Return (support, proven_optimal).  support is None if infeasible or
        no candidate pool can cover a conflict."""
        feas, _ = self.feasible(timeout_ms)
        if feas is False:
            return None, False
        forbid = forbid or set()
        pool = [n for n in self.cands if n in self._sel and n not in forbid]
        pool.sort(key=lambda n: self.weight(n))
        idx = {n: i for i, n in enumerate(pool)}
        covers, t0, support = [], time.time(), []
        while time.time() - t0 < budget_s:
            support = _set_cover(pool, self.weight, covers)
            if support is None:
                return None, False
            ok, cover, _ = self.validate(support, timeout_ms)
            if ok is True:
                return support, True
            if cover is None:
                break
            c = {idx[n] for n in cover if n in idx}
            if not c:
                return None, False
            covers.append(c)
        return (support or None), False

    def greedy_support(self, budget_s: float = 120.0, forbid=None,
                       timeout_ms: int = 20000):
        """A valid support fast (cheapest separating candidate per conflict),
        then minimised.  Not weight-optimal, but always converges."""
        feas, _ = self.feasible(timeout_ms)
        if feas is False:
            return None
        forbid = forbid or set()
        sup, t0 = [], time.time()
        while time.time() - t0 < budget_s:
            ok, cover, _ = self.validate(sup, timeout_ms)
            if ok is True:
                break
            if not cover:
                return None
            choices = sorted((n for n in cover if n not in forbid),
                             key=lambda n: self.weight(n))
            if not choices:
                return None
            sup.append(choices[0])
        else:
            return None
        for n in sorted(sup, key=lambda n: self.weight(n), reverse=True):
            trial = [x for x in sup if x != n]
            if self.validate(trial, timeout_ms)[0] is True:
                sup = trial
        return sup

    # ---- exact function (truth table over a validated support) -----------
    def exact_function(self, support, max_support: int = 16):
        """Return a list of minterms (each a tuple of bits over `support`) on
        which the target is 1 — the exact function.  None if too wide."""
        k = len(support)
        if k > max_support:
            return None
        enc = Tseitin()
        read, want1 = self.care.synth_instance(enc, "s")
        sup_lits = [read[n] for n in support]
        s = SatSolver(enc.cnf)
        minterms = []
        for a in range(1 << k):
            assume = [sup_lits[j] if (a >> j) & 1 else -sup_lits[j]
                      for j in range(k)]
            # target must be 1 for this support pattern iff SOME care input with
            # support==a is in the onset (want1).  Checking want1 on an arbitrary
            # model is wrong: a pattern shared by onset and don't-care inputs
            # could return a don't-care model (want1 false) — internal targets
            # have large don't-care sets.
            if s.solve(assume + [want1]) is True:
                minterms.append(tuple((a >> j) & 1 for j in range(k)))
        return minterms


# --------------------------------------------------------------------------- #
#  Joint resynthesis of several targets over a SHARED support                  #
# --------------------------------------------------------------------------- #
class JointInstance:
    """One input-namespace copy for k joint targets: PI vars, work(v) for each
    of the 2**k target-vector assignments (work(v,x) = "vector v is correct at
    x"), and a net->literal map for reading candidate signals."""
    def __init__(self, pi_by_name, work, read):
        self.pi_by_name = pi_by_name
        self.work = work                          # list of 2**k literals
        self.read = read


class JointCareModel(Protocol):
    """Task-specific encoding of k simultaneous resynthesis targets.  `work(v)`
    generalises a single target's onset/offset: for k=1, work(1)/work(0) are
    exactly `CareModel`'s onset/offset (a target is "correct" there iff forced
    to that value the spec is met) — `Resynthesizer` is the k=1 case of the
    same idea, kept separate here for its simpler API."""

    def instance(self, enc: Tseitin, tag: str, k: int) -> JointInstance: ...

    def synth_instance(self, enc: Tseitin, tag: str, k: int):
        """Return (read: net->lit, work: list of 2**k literals) for synthesis."""
        ...

    def infeasible_literal(self, enc: Tseitin, tag: str, k: int):
        """A literal true on inputs no target-vector fixes.  None if always
        feasible."""
        return None


class JointResynthesizer:
    """SAT resynthesis of k targets JOINTLY over a shared candidate support.

    Marginalising each target over the others (fixing k-1 of them and asking
    "is target i a function of S") does not work — the targets are mutually
    interdependent and the marginal function is usually far more complex than
    any joint one, so its support search does not converge.  Instead, a shared
    support S is valid iff every conflicting input pair (x1, x2) — one where
    S(x1)=S(x2) — has *some* target vector v that is simultaneously correct at
    both:

        UNSAT of  S(x1)=S(x2)  ∧  ⋀_v ( ¬work(v,x1) ∨ ¬work(v,x2) )

    reusing the same CEGIS + weighted-set-cover support search as the k=1 case
    (`Resynthesizer`).  Synthesis then picks, for each reachable S-value a, a
    single v that fixes *every* input with S=a (checked as UNSAT of
    S=a ∧ ¬work(v)); target i's function is the a → v_i truth table.  Exact for
    a handful of targets (k ≲ 4-5; the validator encodes 2**k circuit copies)."""

    def __init__(self, care: JointCareModel, k: int, candidate_nets, weight=None):
        self.care = care
        self.k = k
        self.cands = list(candidate_nets)
        self.weight = weight or (lambda _n: 1.0)
        self._build()

    def _build(self):
        enc = Tseitin()
        a = self.care.instance(enc, "a", self.k)
        b = self.care.instance(enc, "b", self.k)
        for va, vb in zip(a.work, b.work):
            enc.cnf.add([-va, -vb])               # ⋀_v ¬work_a[v] ∨ ¬work_b[v]
        self._sel, self._ra, self._rb = {}, {}, {}
        for n in self.cands:
            if n not in a.read or n not in b.read:
                continue
            sa, sb = a.read[n], b.read[n]
            e = enc.cnf.new_var()
            enc.cnf.add([-e, -sa, sb]); enc.cnf.add([-e, sa, -sb])
            self._sel[n] = e; self._ra[n] = sa; self._rb[n] = sb
        self._names_a, self._names_b = a.pi_by_name, b.pi_by_name
        self._conf = SatSolver(enc.cnf)

    def feasible(self, timeout_ms: int = 20000):
        enc = Tseitin()
        lit = self.care.infeasible_literal(enc, "f", self.k)
        if lit is None:
            return True, None
        r = SatSolver(enc.cnf).solve([lit])
        if r is False:
            return True, None
        if r is None:
            return None, None
        return False, None

    def validate(self, support, timeout_ms: int = 20000):
        assum = [self._sel[n] for n in support if n in self._sel]
        r = self._conf.solve(assum)
        if r is False:
            return True, None, None
        if r is None:
            return None, None, None
        cover = {n for n in self._sel
                 if self._conf.value(self._ra[n]) != self._conf.value(self._rb[n])}
        pair = (self._pattern(self._names_a), self._pattern(self._names_b))
        return False, cover, pair

    def _pattern(self, names):
        pat = {}
        for (w, i), v in names.items():
            if self._conf.value(v):
                pat[w] = pat.get(w, 0) | (1 << i)
            else:
                pat.setdefault(w, 0)
        return pat

    def min_support(self, budget_s: float = 600.0, forbid=None,
                    timeout_ms: int = 20000):
        feas, _ = self.feasible(timeout_ms)
        if feas is False:
            return None, False
        forbid = forbid or set()
        pool = [n for n in self.cands if n in self._sel and n not in forbid]
        pool.sort(key=lambda n: self.weight(n))
        idx = {n: i for i, n in enumerate(pool)}
        covers, t0, support = [], time.time(), []
        while time.time() - t0 < budget_s:
            support = _set_cover(pool, self.weight, covers)
            if support is None:
                return None, False
            ok, cover, _ = self.validate(support, timeout_ms)
            if ok is True:
                return support, True
            if cover is None:
                break
            c = {idx[n] for n in cover if n in idx}
            if not c:
                return None, False
            covers.append(c)
        return (support or None), False

    def greedy_support(self, budget_s: float = 120.0, forbid=None,
                       timeout_ms: int = 20000):
        feas, _ = self.feasible(timeout_ms)
        if feas is False:
            return None
        forbid = forbid or set()
        sup, t0 = [], time.time()
        while time.time() - t0 < budget_s:
            ok, cover, _ = self.validate(sup, timeout_ms)
            if ok is True:
                break
            if not cover:
                return None
            choices = sorted((n for n in cover if n not in forbid),
                             key=lambda n: self.weight(n))
            if not choices:
                return None
            sup.append(choices[0])
        else:
            return None
        for n in sorted(sup, key=lambda n: self.weight(n), reverse=True):
            trial = [x for x in sup if x != n]
            if self.validate(trial, timeout_ms)[0] is True:
                sup = trial
        return sup

    def synthesize(self, support, max_support: int = 18):
        """Return `k` minterm-lists (one per target index) over `support`, or
        None if too wide to enumerate / support turns out invalid."""
        m = len(support)
        if m > max_support:
            return None
        enc = Tseitin()
        read, work = self.care.synth_instance(enc, "s", self.k)
        sup_lits = [read[n] for n in support]
        s = SatSolver(enc.cnf)
        onsets = [[] for _ in range(self.k)]
        for a in range(1 << m):
            assume = [sup_lits[j] if (a >> j) & 1 else -sup_lits[j]
                      for j in range(m)]
            if s.solve(assume) is not True:
                continue                          # S-value a unreachable
            chosen = None
            for v in range(1 << self.k):
                if s.solve(assume + [-work[v]]) is False:
                    chosen = v; break
            if chosen is None:
                return None                       # support not actually valid
            bits = tuple((a >> j) & 1 for j in range(m))
            for i in range(self.k):
                if (chosen >> i) & 1:
                    onsets[i].append(bits)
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
