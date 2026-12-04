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
        """Optional: (literal, pi_by_name) where the literal is true on inputs
        no single-target patch can fix (feasibility check); pi_by_name lets
        the caller read back which input that is, on SAT, as a counterexample.
        Return None if the task is always feasible."""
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
        """(feasible, counterexample): counterexample is a PI-word dict, the
        input on which no single-target patch can fix the output (None unless
        infeasible is proven)."""
        enc = Tseitin()
        res = self.care.infeasible_literal(enc, "f")
        if res is None:
            return True, None
        lit, by_name = res
        s = SatSolver(enc.cnf)
        r = s.solve([lit])
        if r is False:
            return True, None
        if r is None:
            return None, None
        pat = {}
        for (w, i), v in by_name.items():
            if s.value(v):
                pat[w] = pat.get(w, 0) | (1 << i)
            else:
                pat.setdefault(w, 0)
        return False, pat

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
            support, cover_optimal = _set_cover(pool, self.weight, covers, time_limit=min(10.0,max(0.001,budget_s-(time.time()-t0))))
            if support is None:
                return None, False
            ok, cover, _ = self.validate(support, timeout_ms)
            if ok is True:
                return support, cover_optimal and feas is True
            if cover is None:
                break
            c = {idx[n] for n in cover if n in idx}
            if not c:
                return None, False
            covers.append(c)
        return None, False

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

    def exact_cubes(self, support, max_cubes=10000, budget_s=30.0):
        """SAT-certified SOP over support; None means incomplete/invalid.

        Each cube contains 0/1/None in support order. An offset query proves
        the cube never forces a required zero to one; blocking the cube in an
        onset solver skips all covered patterns at once. Final onset UNSAT
        proves coverage. Unreachable and don't-care patterns may be assigned
        either value. Budget checks are cooperative between SAT calls; the
        application worker supplies the hard wall-clock deadline.
        """
        if max_cubes<1 or budget_s<=0:raise ValueError('positive cube and time budgets required')
        if len(set(support))!=len(support):raise ValueError('duplicate support')
        deadline=time.monotonic()+budget_s
        enc=Tseitin();instance=self.care.instance(enc,'cubes')
        if any(n not in instance.read for n in support):return None
        literals=[instance.read[n] for n in support]
        search,exclude=SatSolver(enc.cnf),SatSolver(enc.cnf)
        cubes=[]
        while time.monotonic()<deadline:
            found=search.solve([instance.onset])
            if found is False:return cubes
            if found is not True or len(cubes)>=max_cubes:return None
            assignment=[lit if search.value(lit) else -lit for lit in literals]
            if exclude.solve([instance.offset]+assignment) is not False:return None
            core=exclude.core()
            keep=list(range(len(support))) if core is None else [i for i,a in enumerate(assignment) if a in core]
            for index in list(keep):
                if time.monotonic()>=deadline:return None
                trial=[i for i in keep if i!=index]
                verdict=exclude.solve([instance.offset]+[assignment[i] for i in trial])
                if verdict is False:keep=trial
                elif verdict is None:return None
            cube=tuple(int(assignment[i]==literals[i]) if i in keep else None for i in range(len(support)))
            cubes.append(cube)
            search.add_clause([-assignment[i] for i in keep])
        return None

    # ---- exact function (truth table over a validated support) -----------
    def exact_function(self, support, max_support: int | None = None,
                       max_patterns: int = 1_000_000,
                       budget_s: float | None = None):
        """Return a list of minterms (each a tuple of bits over `support`) on
        which the target is 1 — the exact function.  None if it doesn't fit
        `max_patterns` or `budget_s` (safety caps, not a width cap — see below).

        This does NOT enumerate all 2**|support| assignments (impractical past
        ~20 support bits).  Instead it's an **AllSAT / projected enumeration**:
        repeatedly ask the solver for ANY still-unvisited support pattern, add
        a blocking clause for it (so the next `solve` finds a different one),
        and stop when UNSAT (every reachable pattern has been seen).  Cost is
        O(number of DISTINCT REACHABLE support patterns), not O(2**|support|)
        — for real circuits that is typically far smaller (support bits are
        rarely independent), so this scales to arbitrarily wide supports as
        long as the function itself has bounded reachable-pattern count — but
        that count is NOT always small (a wide support with genuinely many
        reachable behaviours costs proportionally more), so an OPTIONAL wall-
        clock `budget_s` lets a caller bound this like `validate`/`feasible`
        rather than relying on `max_patterns` alone.
        `max_support` is accepted for backward compatibility but unused."""
        import time
        t0 = time.time()
        enc = Tseitin()
        read, want1 = self.care.synth_instance(enc, "s")
        sup_lits = [read[n] for n in support]
        s = SatSolver(enc.cnf)
        minterms = []
        for _ in range(max_patterns):
            if budget_s is not None and time.time() - t0 > budget_s:
                return None
            r = s.solve([])                       # any still-unblocked input
            if r is not True:
                return minterms if r is False else None   # None = unknown
            a_bits = tuple(1 if s.value(l) else 0 for l in sup_lits)
            assume = [sup_lits[j] if a_bits[j] else -sup_lits[j]
                      for j in range(len(sup_lits))]
            # target must be 1 for this pattern iff SOME care input matching it
            # is in the onset (want1); an arbitrary witness could be a don't-
            # care (internal targets have large don't-care sets), so check
            # explicitly rather than trusting the free-search model's want1.
            if s.solve(assume + [want1]) is True:
                minterms.append(a_bits)
            s.add_clause([-l for l in assume])    # block this pattern, find next
        return None                                # exceeded the safety cap


# --------------------------------------------------------------------------- #
#  Joint resynthesis of several targets over a SHARED support                  #
# --------------------------------------------------------------------------- #
class JointInstance:
    """One input-namespace copy for k joint targets: PI vars, work(v) for each
    of the 2**k target-vector assignments (work(v,x) = "vector v is correct at
    x"), and a net->literal map for reading candidate signals.  Used by the
    (one-time, k-dependent-cost) feasibility and synthesis queries."""
    def __init__(self, pi_by_name, work, read):
        self.pi_by_name = pi_by_name
        self.work = work                          # list of 2**k literals
        self.read = read


class JointFreeInstance:
    """One input-namespace copy with the k targets wired to FREE variables
    (not enumerated): `work` is a single literal, "some target vector fixes
    this input" — an existential, so this costs exactly ONE circuit copy
    regardless of k (unlike `JointInstance`).  Used by the hot path
    (`validate`, called many times during support search).  `tvars` are the k
    free variables themselves — exposed so `JointResynthesizer` can force two
    instances' witnesses to differ (provably sound: see `validate`)."""
    def __init__(self, pi_by_name, work, read, tvars=()):
        self.pi_by_name = pi_by_name
        self.work = work                          # single literal
        self.read = read
        self.tvars = tvars


class JointCareModel(Protocol):
    """Task-specific encoding of k simultaneous resynthesis targets.  `work(v)`
    generalises a single target's onset/offset: for k=1, work(1)/work(0) are
    exactly `CareModel`'s onset/offset (a target is "correct" there iff forced
    to that value the spec is met) — `Resynthesizer` is the k=1 case of the
    same idea, kept separate here for its simpler API."""

    def free_instance(self, enc: Tseitin, tag: str, k: int) -> JointFreeInstance:
        """O(1)-cost instance: targets wired to k free vars; work = "some
        vector fixes this input" (existential, one circuit copy)."""
        ...

    def instance_for_vs(self, enc: Tseitin, tag: str, pi_by_name: dict, vs):
        """Encode work(v,x) for a SPECIFIC subset of target vectors `vs`,
        reusing the SAME input variables as a prior `free_instance(enc, tag, k)`
        call (`pi_by_name`) so both refer to the same input x.  Returns
        {v: work_literal}.  Used to incrementally grow the set of excluded
        target vectors without paying for all 2**k upfront."""
        ...

    def simulate_work(self, pattern, v: int) -> bool:
        """Cheap (no SAT) check: does target vector `v` fix input `pattern`
        (a word-name -> int dict)?  Used to test a candidate conflict pair
        found by `validate` without paying for 2**k circuit copies."""
        ...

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
    both:  ¬∃v. work(v,x1) ∧ work(v,x2) ⟺ ⋀_v ¬work(v,x1) ∨ ¬work(v,x2).

    That universal-over-v is the expensive part: naively it needs 2**k circuit
    copies UPFRONT (this is what `feasible`/`synthesize` still do, as one-time
    costs, since they run once).  For the *hot path* (`validate`, called many
    times during support search) that is wasteful when only a handful of the
    2**k vectors ever turn out to matter — which is typical (most inputs share
    a few "dominant" fixing vectors).  So `validate` grows the excluded-vector
    set INCREMENTALLY and lazily:

      * `_known_v` starts empty; each rebuild of the base solver only excludes
        vectors already in it (`⋀_{v∈known_v} ¬work(v,x1)∨¬work(v,x2)`), so the
        first rebuild is the O(1)-copy case (no v excluded yet, individual
        fixability is still required so trivial x1=x2 and other degenerate
        pairs are avoided).
      * a candidate pair (x1, x2) found by the solver is checked by cheap
        SIMULATION (no SAT) across all 2**k vectors.  If some vector v fixes
        both and v ∉ known_v, that is exactly the missing exclusion — add v
        to `known_v` and rebuild (one more circuit-copy pair; strictly grows
        toward, but usually stops well short of, the full 2**k old design).
        If NO vector fixes both, it is a genuine conflict.

    Worst case this converges after 2**k rebuilds (matching the old design's
    upfront cost, just paid incrementally); in practice it typically needs only
    the few vectors that actually recur across many inputs."""

    def __init__(self, care: JointCareModel, k: int, candidate_nets, weight=None):
        self.care = care
        self.k = k
        self.cands = list(candidate_nets)
        self.weight = weight or (lambda _n: 1.0)
        self._known_v: set[int] = set()
        self._build()

    def _build(self):
        """Build ONCE (O(1) circuit copies).  Excluding more target vectors
        afterwards (`_add_known_v`) is TRULY incremental — new gates are
        pushed directly into this same live solver, never rebuilt — so total
        encoding cost across the whole search is O(|known_v|), not O(|known_v|²)."""
        enc = Tseitin()
        a = self.care.free_instance(enc, "a", self.k)
        b = self.care.free_instance(enc, "b", self.k)
        enc.cnf.add([a.work])                     # x1 individually fixable
        enc.cnf.add([b.work])                     # x2 individually fixable
        # x1 != x2 (as full PI patterns) — without this the solver trivially
        # returns x1=x2, which is always "fixable by a shared v" (it's the
        # same input).
        diffs = [self._xor(enc, a.pi_by_name[key], b.pi_by_name[key])
                 for key in a.pi_by_name if key in b.pi_by_name]
        if diffs:
            v = enc.cnf.new_var(); enc.cnf.gate_or(v, diffs); enc.cnf.add([v])
        self._sel, self._ra, self._rb = {}, {}, {}
        for n in self.cands:
            if n not in a.read or n not in b.read:
                continue
            sa, sb = a.read[n], b.read[n]
            e = enc.cnf.new_var()
            enc.cnf.add([-e, -sa, sb]); enc.cnf.add([-e, sa, -sb])
            self._sel[n] = e; self._ra[n] = sa; self._rb[n] = sb
        self._names_a, self._names_b = a.pi_by_name, b.pi_by_name
        self._a, self._b = a, b
        self._conf = SatSolver(enc.cnf)            # LIVE solver, built once
        self._known_v = set()

    def _add_known_v(self, vs) -> None:
        """Incrementally exclude more target vectors from `self._conf` — no
        rebuild.  `Tseitin(sink=self._conf)` pushes the new vectors' circuit
        copies directly into the already-running solver."""
        new_vs = sorted(v for v in vs if v not in self._known_v)
        if not new_vs:
            return
        enc = Tseitin(sink=self._conf)
        aw = self.care.instance_for_vs(enc, "a", self._a.pi_by_name, new_vs)
        bw = self.care.instance_for_vs(enc, "b", self._b.pi_by_name, new_vs)
        for v in new_vs:
            self._conf.add_clause([-aw[v], -bw[v]])
        self._known_v.update(new_vs)

    @staticmethod
    def _xor(enc, x, y):
        d = enc.cnf.new_var(); enc.cnf.gate_xor2(d, x, y); return d

    def feasible(self, timeout_ms: int = 20000, budget_s: float = 20.0):
        """CEGIS-incremental, mirroring `validate`: is ∀x∃v.work(v,x)?  Grow a
        known-vector set INCREMENTALLY (true growth, no rebuild — same trick
        as `validate`/`_add_known_v`, on its own live solver since this is a
        single-instance query, not a pair): search for an x fixed by none of
        the KNOWN v's; if simulation finds an unknown v that does fix it, that
        was the missing exclusion — add it (incrementally) and retry; if no v
        fixes it at all, x is a genuine infeasible input."""
        import time
        t0 = time.time()
        known: set[int] = set()
        enc = Tseitin()
        a = self.care.free_instance(enc, "f", self.k)
        conf = SatSolver(enc.cnf)
        for _ in range((1 << self.k) + 1):
            if time.time() - t0 > budget_s:
                return None, None
            r = conf.solve([])
            if r is False:
                return True, None                  # every x fixed by a known v
            if r is None:
                return None, None
            x = self._pattern(a.pi_by_name, conf)
            missing = [v for v in range(1 << self.k)
                      if v not in known and self.care.simulate_work(x, v)]
            if missing:
                new_vs = sorted(missing)
                sink = Tseitin(sink=conf)           # incremental push, no rebuild
                aw = self.care.instance_for_vs(sink, "f", a.pi_by_name, new_vs)
                for v in new_vs:
                    conf.add_clause([-aw[v]])
                known.update(new_vs)
                continue
            return False, x                        # genuine infeasible input
        return None, None

    def validate(self, support, timeout_ms: int = 20000,
                max_rebuilds: int | None = None, budget_s: float = 120.0):
        """(valid, cover, pair).  See class docstring for the incremental
        vector-exclusion algorithm.  `max_rebuilds` defaults to 2**k (the
        worst-case bound, matching the old upfront design) — each "rebuild" is
        now a true incremental push (`_add_known_v`), not a full re-encode."""
        import time
        t0 = time.time()
        limit = (1 << self.k) + 1 if max_rebuilds is None else max_rebuilds
        for _ in range(limit):
            if time.time() - t0 > budget_s:
                return None, None, None
            assum = [self._sel[n] for n in support if n in self._sel]
            r = self._conf.solve(assum)
            if r is False:
                return True, None, None
            if r is None:
                return None, None, None
            x1 = self._pattern(self._names_a)
            x2 = self._pattern(self._names_b)
            missing = [v for v in range(1 << self.k)
                      if v not in self._known_v and self.care.simulate_work(x1, v)
                      and self.care.simulate_work(x2, v)]
            if missing:
                self._add_known_v(missing)        # incremental push, no rebuild
                continue
            cover = {n for n in self._sel
                     if self._conf.value(self._ra[n]) != self._conf.value(self._rb[n])}
            return False, cover, (x1, x2)
        return None, None, None

    def _pattern(self, names, solver=None):
        solver = solver or self._conf
        pat = {}
        for (w, i), v in names.items():
            if solver.value(v):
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
        while True:
            remaining = budget_s - (time.time() - t0)
            if remaining <= 0:
                break
            support, cover_optimal = _set_cover(pool, self.weight, covers, time_limit=min(10.0,max(0.001,budget_s-(time.time()-t0))))
            if support is None:
                return None, False
            # each validate() call has its OWN internal CEGIS loop with its own
            # budget_s (default 120s) — without capping it to what's actually
            # left, a single call can blow through the outer budget many times
            # over (this was a real bug: a 180s outer budget once ran 1243s).
            ok, cover, _ = self.validate(support, timeout_ms, budget_s=remaining)
            if ok is True:
                return support, cover_optimal and feas is True
            if cover is None:
                break
            c = {idx[n] for n in cover if n in idx}
            if not c:
                return None, False
            covers.append(c)
        return None, False

    def greedy_support(self, budget_s: float = 120.0, forbid=None,
                       timeout_ms: int = 20000):
        feas, _ = self.feasible(timeout_ms)
        if feas is False:
            return None
        forbid = forbid or set()
        sup, t0 = [], time.time()
        while True:
            remaining = budget_s - (time.time() - t0)
            if remaining <= 0:
                return None
            ok, cover, _ = self.validate(sup, timeout_ms, budget_s=remaining)
            if ok is True:
                break
            if not cover:
                return None
            choices = sorted((n for n in cover if n not in forbid),
                             key=lambda n: self.weight(n))
            if not choices:
                return None
            sup.append(choices[0])
        for n in sorted(sup, key=lambda n: self.weight(n), reverse=True):
            remaining = budget_s - (time.time() - t0)
            if remaining <= 0:
                break
            trial = [x for x in sup if x != n]
            if self.validate(trial, timeout_ms, budget_s=remaining)[0] is True:
                sup = trial
        return sup

    def synthesize(self, support, max_support: int | None = None,
                   max_patterns: int = 1_000_000, budget_s: float | None = None):
        """Return `k` minterm-lists (one per target index) over `support`, or
        None if support turns out invalid or exceeds `max_patterns`/`budget_s`.

        AllSAT / projected enumeration, same idea as `Resynthesizer.
        exact_function`: cost is O(distinct REACHABLE support patterns), not
        O(2**|support|) — but that count isn't always small (a wide, genuinely
        varied support costs proportionally more; unlike `validate`, each
        pattern here also needs a nested per-vector check, so it's the more
        expensive of the two), so an OPTIONAL wall-clock `budget_s` bounds it
        like `validate`/`feasible` do.  `max_support` is accepted for backward
        compatibility but unused."""
        import time
        t0 = time.time()
        m = len(support)
        enc = Tseitin()
        read, work = self.care.synth_instance(enc, "s", self.k)
        sup_lits = [read[n] for n in support]
        s = SatSolver(enc.cnf)
        onsets = [[] for _ in range(self.k)]
        for _ in range(max_patterns):
            if budget_s is not None and time.time() - t0 > budget_s:
                return None
            r = s.solve([])
            if r is not True:
                return onsets if r is False else None
            a_bits = tuple(1 if s.value(l) else 0 for l in sup_lits)
            assume = [sup_lits[j] if a_bits[j] else -sup_lits[j]
                      for j in range(m)]
            chosen = None
            for v in range(1 << self.k):
                if s.solve(assume + [-work[v]]) is False:
                    chosen = v; break
            if chosen is None:
                return None                       # support not actually valid
            for i in range(self.k):
                if (chosen >> i) & 1:
                    onsets[i].append(a_bits)
            s.add_clause([-l for l in assume])    # block this pattern, find next
        return None                                # exceeded the safety cap


def _set_cover(cands, weight, covers, time_limit=10.0):
    n = len(cands)
    cost = np.array([weight(c) for c in cands], dtype=float)
    if not np.isfinite(cost).all() or (cost<0).any():raise ValueError('support weights must be finite and nonnegative')
    if not covers:
        return [], True
    if not n:return None, False
    rows = []
    for cov in covers:
        row = np.zeros(n)
        for i in cov:
            row[i] = 1.0
        rows.append(row)
    try:
        from scipy.optimize import Bounds, LinearConstraint, milp
    except ImportError as exc:
        raise ImportError(
            "scipy is required for MILP minimum set-cover (`_set_cover`); install with `pip install scipy`"
        ) from exc
    A = np.vstack(rows)
    cons = LinearConstraint(A, lb=np.ones(len(rows)), ub=np.full(len(rows), np.inf))
    res = milp(c=cost, constraints=[cons], integrality=np.ones(n),
               bounds=Bounds(0, 1), options={"time_limit": time_limit,"mip_rel_gap":0.0})
    if res.x is None:
        return None, False
    selected={i for i in range(n) if res.x[i]>0.5}
    if any(not (selected & set(cover)) for cover in covers):return None, False
    integral=np.isfinite(res.x).all() and np.allclose(res.x,np.rint(res.x),rtol=0,atol=1e-7)
    optimal=bool(res.status==0 and res.success and integral and getattr(res,'mip_gap',None)==0.0)
    return [cands[i] for i in sorted(selected)], optimal
