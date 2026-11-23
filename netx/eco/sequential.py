"""Multi-target rectification one target at a time.

A joint support has to determine every target at once, and synthesizing over
it enumerates every reachable support pattern; both blow up when targets need
different signals. Here targets are patched in order instead. While target t
is patched, earlier targets are already driven by their patches and later
targets are free. An input x *requires* t = 1 when no assignment of the later
targets makes the outputs match with t = 0, and requires t = 0 symmetrically.
Any patch inside that interval keeps every input fixable by the remaining
targets, so the last target is an ordinary single-target problem and the
whole patched design is finally checked by CEC.

"No assignment of the later targets" is universal, so the conditions are
solved by counterexample-guided refinement. A set U of later-target vectors
under-approximates "some assignment fixes x": the solver only knows that the
vectors in U fail. UNSAT answers over U are therefore sound. Every SAT answer
is checked by a second solver that picks the later targets freely; a spurious
answer adds the vector it found to U. Only the transitive fanout of the
targets is copied per vector.

Synthesis is SAT cube enlargement over a validated support: take an input
that requires 1, keep only the support literals whose removal would let the
cube reach an input that requires 0 (unsat core, then single-literal drops),
block the cube and repeat. Its cost is the number of cubes, not the number of
reachable support patterns. Nothing here is specific to a contest: the
weights are just a cost per candidate signal (1 when none are given).
"""
from __future__ import annotations

import os
import sys
import time

import numpy as np

from ..sat.engine import SatSolver, Tseitin, Cnf
from ..sat.learn import _set_cover
from .functional import _forward_reachable
from .joint import apply_patches, net_names, verify_patches
from .sweep import add_equalities, proved_equalities

REUSED = 1e-3          # cost of a signal an earlier target already reads
# Ablation switches for evaluation runs; both default on.
LEMMAS = os.environ.get('NETX_SEQ_LEMMAS', '1') != '0'
TARGET_READS = os.environ.get('NETX_SEQ_TARGET_READS', '1') != '0'


TRACE = bool(os.environ.get('NETX_SEQ_TRACE'))


def _trace(*args):
    if TRACE:
        print('[seq]', *args, file=sys.stderr, flush=True)


class _Deadline(Exception):
    pass


class TargetProblem:
    """Care model and solvers for one target given earlier patches."""

    def __init__(self, session, nl, target, later, candidates, deadline, use_lemmas=LEMMAS):
        self.s, self.nl, self.deadline = session, nl, deadline
        names = net_names(nl)
        self.t = names[target]
        self.target_name = target
        self.later = [names[x] for x in later]
        tfo = _forward_reachable(nl, {self.t, *self.later})
        self.tfo = tfo
        # Proved impl/golden equalities outside every target's fanout (SAT lemmas).
        self.lemmas = proved_equalities(session) if use_lemmas else []
        self.cone = [g for g in Tseitin._topo(nl) if g.out in tfo]
        gold = {w.name: w for w in session.golden.out_words}
        self.outs = [(bi, bg) for w in nl.out_words for bi, bg in zip(w.bits, gold[w.name].bits)
                     if bi in tfo]
        self.cands = [n for n in candidates if names.get(n) is not None and names[n] not in tfo]
        self.read_net = {n: names[n] for n in self.cands}
        self.vectors = []
        self.refinements = 0
        self.shrink_conflicts = 20000
        self.beat_conflicts = 200000
        self.admit_conflicts = 400000
        # main solver: two inputs p (requires 1) and q (requires 0)
        self.solver = SatSolver(Cnf())
        self.enc = Tseitin(sink=self.solver)
        self.sides = [self._side(self.enc) for _ in range(2)]
        self.sel = {}
        p, q = self.sides
        for n, net in self.read_net.items():
            a, b = p['lit'][net], q['lit'][net]
            e = self.solver.new_var()
            self.solver.add([-e, -a, b]); self.solver.add([-e, a, -b])
            self.sel[n] = e
        # checker: one input, current and later targets free, outputs must match
        self.check = SatSolver(Cnf())
        enc = Tseitin(sink=self.check)
        self.cside = self._side(enc)
        self.bvar = self.check.new_var()
        self.uvars = [self.check.new_var() for _ in self.later]
        m = self._match(enc, self.cside, self.bvar, self.uvars)
        self.check.add([m])
        if not self.later:
            self.add_vector(())

    # ---- encoding ---------------------------------------------------------
    def _side(self, enc):
        impl, golden = self.nl, self.s.golden
        pis = {}
        for w in impl.in_words:
            for i in range(w.width):
                pis[(w.name, i)] = enc.cnf.new_var()
        ipi = {b: pis[(w.name, i)] for w in impl.in_words for i, b in enumerate(w.bits)}
        gpi = {b: pis[(w.name, i)] for w in golden.in_words for i, b in enumerate(w.bits)}
        lit = enc.encode(impl, ipi, {n: False for n in (self.t, *self.later)})
        gold = enc.encode(golden, gpi)
        add_equalities(enc.cnf, lit, gold, self.lemmas, self.tfo)
        return {'pis': pis, 'lit': lit, 'gold': gold,
                'ng': [enc.cnf.new_var(), enc.cnf.new_var()]}

    def _match(self, enc, side, b, u):
        """Literal: outputs match golden with target = b and later targets = u."""
        lit = dict(side['lit'])
        lit[self.t] = b
        for net, value in zip(self.later, u):
            lit[net] = value
        for g in self.cone:
            if g.out in (self.t, *self.later):
                continue
            lit[g.out] = enc.gate(g.kind, [lit[i] for i in g.ins])
        eqs = []
        for bi, bg in self.outs:
            e = enc.cnf.new_var()
            enc.cnf.gate_xor2(e, lit[bi], side['gold'][bg])
            eqs.append(-e)
        m = enc.cnf.new_var()
        enc.cnf.gate_and(m, eqs)
        return m

    def _const(self, value):
        v = self.solver.new_var()
        self.solver.add([v] if value else [-v])
        return v

    def add_vector(self, u):
        """Exclude one more later-target vector: ng[b] now also implies it fails."""
        self.vectors.append(tuple(u))
        lits = [self._const(x) for x in u]
        for side in self.sides:
            for b in (0, 1):
                m = self._match(self.enc, side, self._const(b), lits)
                self.solver.add([-side['ng'][b], -m])

    # ---- queries ----------------------------------------------------------
    def _tick(self):
        if time.monotonic() > self.deadline:
            raise _Deadline

    def _input(self, side):
        return {k: self.solver.value(v) for k, v in side['pis'].items()}

    def fixer(self, x, b):
        """A later-target vector making x match with target = b, or None."""
        assume = [v if x[k] else -v for k, v in self.cside['pis'].items()]
        assume.append(self.bvar if b else -self.bvar)
        if self.check.solve(assume) is not True:
            return None
        return tuple(int(self.check.value(v)) for v in self.uvars)

    def _refine(self, side, b):
        """Check the model's input on `side` really cannot match with target=b."""
        u = self.fixer(self._input(side), b)
        if u is None:
            return False
        self.refinements += 1
        self.add_vector(u)
        return True

    def solve(self, assume, conflicts=None):
        self._tick()
        t = time.monotonic()
        r = self.solver.solve(assume, conflicts=conflicts)
        if time.monotonic() - t > 2:
            _trace('slow solve', round(time.monotonic() - t, 2), len(assume), r)
        return r

    def _beat(self, pool, weight, covers, note, cost, until, shrink, upper):
        """A valid support cheaper than `upper`, or None. The second value is
        True when set cover proves no support is cheaper than `upper`."""
        while time.monotonic() < until:
            left = max(0.05, min(20.0, until - time.monotonic()))
            picked, opt = _set_cover(pool, weight, covers, time_limit=left)
            if picked is None:
                return None, False
            if cost(picked) >= upper - 1e-9:
                return None, opt
            ok, got = self.validate(picked, shrink=shrink, conflicts=self.beat_conflicts)
            if ok is None:
                return None, False
            if ok:
                return got, opt
            note(got)
        return None, False

    def _conflict(self, names, conflicts=None):
        """None if no genuine conflict agrees on `names`, else the separating
        signals. With a conflict budget, an undecided query returns False."""
        p, q = self.sides
        assume = [self.sel[n] for n in names] + [p['ng'][0], q['ng'][1]]
        while True:
            r = self.solve(assume, conflicts)
            if r is False:
                return None
            if r is None:
                if conflicts:
                    return False
                raise _Deadline
            if self._refine(p, 0) or self._refine(q, 1):
                continue
            return {n for n, net in self.read_net.items()
                    if self.solver.value(p['lit'][net]) != self.solver.value(q['lit'][net])}

    def validate(self, support, shrink=0, conflicts=None):
        """(True, the part of `support` in the unsat core), (False, separating
        signals of a genuine conflict) or, past a conflict budget, (None, None).
        With `shrink`, up to that many extra queries look for a conflict pair
        that differs on fewer signals."""
        cover = self._conflict(support, conflicts)
        if cover is False:
            return None, None
        if cover is None:
            core = set(self.solver.core() or ())
            kept = [n for n in support if self.sel[n] in core]
            return True, kept if core else list(support)
        if shrink:
            cover = self._shrink(support, cover, shrink)
        return False, cover

    def _shrink(self, support, cover, limit):
        cover = sorted(cover)
        others = set(self.cands) - set(cover)
        chunk, calls = len(cover) // 2, 0
        while chunk >= 1 and calls < limit:
            for start in range(0, len(cover), chunk):
                calls += 1
                found = self._conflict(set(support) | others | set(cover[start:start + chunk]),
                                       self.shrink_conflicts)
                if found:
                    others |= set(cover) - found
                    cover = sorted(found)
                    chunk = min(chunk, max(1, len(cover) // 2))
                    break
                if calls >= limit:
                    break
            else:
                chunk //= 2
        return set(cover)

    def support(self, weight, budget_until, shrink=24, upper=None):
        """A valid support of low total weight, and whether it is proven minimal.

        An incumbent comes from the unsat core of the cheapest prefix of
        candidates that already determines the target, shrunk by dropping its
        most expensive members. Set cover over the (shrunk) conflicts seen so
        far then searches for a cheaper support until the budget runs out; when
        the cover bound reaches the incumbent's weight, it is optimal."""
        pool = sorted((n for n in self.cands if weight(n) < float('inf')), key=weight)
        index = {n: i for i, n in enumerate(pool)}
        covers = []
        cost = lambda names: sum(weight(n) for n in names)

        def note(cover):
            c = {index[n] for n in cover if n in index}
            if not c:
                raise ValueError('conflict with no separating candidate')
            covers.append(c)
        if upper is not None:
            return self._beat(pool, weight, covers, note, cost, budget_until, shrink, upper)
        best, size = None, min(32, len(pool))
        while best is None:
            t = time.monotonic()
            ok, got = self.validate(pool[:size], shrink=shrink)
            _trace('prefix', size, ok, len(got), round(time.monotonic() - t, 2), 'vectors', len(self.vectors))
            if ok:
                best = got
            elif size >= len(pool):
                raise ValueError('target is not a function of the candidates')
            else:
                note(got)
                size = min(len(pool), size * 2)
        _trace('incumbent', len(best), cost(best), 'prefix', size)
        for n in sorted(best, key=weight, reverse=True):
            if n not in best or time.monotonic() > budget_until:
                continue
            ok, got = self.validate([x for x in best if x != n], shrink=shrink)
            if ok:
                best = got
            else:
                note(got)
        _trace('shrunk', len(best), cost(best), 'covers', len(covers))
        optimal = False
        while time.monotonic() < budget_until:
            left = max(0.05, min(20.0, budget_until - time.monotonic()))
            picked, opt = _set_cover(pool, weight, covers, time_limit=left)
            if picked is None:
                break
            if cost(picked) >= cost(best) - 1e-9:
                optimal = opt
                break
            ok, got = self.validate(picked, shrink=shrink)
            if ok:
                best = got
                _trace('improved', len(best), cost(best), 'covers', len(covers))
            else:
                note(got)
                _trace('cover', len(covers), 'size', len(got), 'bound', round(cost(picked), 3),
                       'best', round(cost(best), 3), 'vectors', len(self.vectors))
        return best, optimal

    def required(self, x):
        """1, 0 or None (either value works) for the target at input x."""
        can0, can1 = self.fixer(x, 0) is not None, self.fixer(x, 1) is not None
        return None if can0 == can1 else int(can1)

    def admits(self, literal, conflicts=None):
        """Does the function `literal(side)` lie inside the target's interval?
        Returns (True, None), (False, (golden values at the counterexample,
        required value)) or, when a conflict budget runs out, (None, None)."""
        p, q = self.sides
        for side, b in ((p, 0), (q, 1)):
            while True:
                lit = literal(side)
                r = self.solve([side['ng'][b], lit if b else -lit], conflicts)
                if r is False:
                    break
                if r is None:
                    if conflicts:
                        return None, None
                    raise _Deadline
                if self._refine(side, b):
                    continue
                values = {n: self.solver.value(v) for n, v in side['gold'].items()}
                return False, (values, 1 - b)
        return True, None

    def cubes(self, support):
        """SAT-certified cover of the inputs requiring 1, as cubes over support."""
        p, q = self.sides
        act = self.solver.new_var()
        rp = [p['lit'][self.read_net[n]] for n in support]
        rq = [q['lit'][self.read_net[n]] for n in support]
        result = []
        while True:
            r = self.solve([p['ng'][0], act])
            if r is False:
                return result
            if r is None:
                raise _Deadline
            if self._refine(p, 0):
                continue
            values = [self.solver.value(x) for x in rp]
            lits = [x if v else -x for x, v in zip(rq, values)]

            def excludes(keep):
                while True:
                    verdict = self.solve([q['ng'][1]] + [lits[i] for i in keep])
                    if verdict is False:
                        return True
                    if verdict is None:
                        raise _Deadline
                    if not self._refine(q, 1):
                        return False
            if not excludes(range(len(support))):
                raise ValueError('support is not valid')
            core = set(self.solver.core() or lits)
            keep = [i for i, x in enumerate(lits) if x in core]
            for i in list(keep):
                trial = [j for j in keep if j != i]
                if excludes(trial):
                    keep = trial
            result.append([(support[i], bool(values[i])) for i in keep])
            _trace('cube', len(result), 'literals', len(keep), 'vectors', len(self.vectors))
            self.solver.add([-act] + [-(rp[i] if values[i] else -rp[i]) for i in keep])


def _stimulus_input(session, index):
    return {key: bool(col[index]) for key, col in session._pi_bits.items()}


def _transplant(session, problem, match, cost, samples=256, max_candidates=48):
    """Cheapest valid golden-net patch for the problem's target, or None."""
    from .transplant import golden_cut, transplant_patch
    lanes = session.n_lanes
    on, off = np.zeros(lanes, np.uint64), np.zeros(lanes, np.uint64)
    for index in range(min(samples, session.n_pat)):
        need = problem.required(_stimulus_input(session, index))
        if need is not None:
            word, bit = divmod(index, 64)
            (on if need else off)[word] |= np.uint64(1) << np.uint64(bit)
    extra = []

    def consistent(g, inv):
        sig = match.vg[g] ^ (match.mask if inv else np.uint64(0))
        if ((sig & on) != on).any() or (sig & off).any():
            return False
        return all(values[g] ^ inv == bool(need) for values, need in extra)
    pool = [(g, inv) for g in match.vg for inv in (False, True)
            if g not in (session.golden.const0, session.golden.const1) and consistent(g, inv)]
    _trace('golden candidates', len(pool), 'care', int(sum(bin(int(x)).count('1') for x in on | off)))
    if not pool:
        return None
    pool.sort(key=lambda c: len(session.golden.fanin_cone([c[0]])[0]))
    scored = []
    for g, inv in pool[:max_candidates]:
        problem._tick()
        got = golden_cut(match, g, cost)
        if got is not None:
            scored.append((got[0], g, inv, got[1]))
    scored.sort(key=lambda c: c[0])
    provisional = None
    for value, g, inv, cut in scored:
        if not consistent(g, inv):
            continue
        ok, cex = problem.admits(lambda side: side['gold'][g] if not inv else -side['gold'][g],
                                 problem.admit_conflicts)
        _trace('golden', g, inv, 'cut cost', round(value, 3), 'leaves', len(cut), 'valid', ok)
        if ok is None:
            # Undecided within the budget: keep it provisionally; the final
            # whole-design CEC is the check that decides.
            provisional = provisional or (g, inv, cut, value)
            continue
        if ok:
            return transplant_patch(session, problem_target(problem), g, inv, cut), value, True
        extra.append(cex)
    if provisional:
        g, inv, cut, value = provisional
        return transplant_patch(session, problem_target(problem), g, inv, cut), value, False
    return None


def problem_target(problem):
    return problem.target_name


def _patch_target(session, nl, target, later, candidates, used, match, deadline, sat_until,
                  use_golden=True, require_golden=False, banned=frozenset()):
    """Cheapest patch found for `target` given earlier patches in `nl`.

    Weights of signals in `used` are nearly free. A golden transplant gives an
    incumbent; SAT support search then looks for a cheaper support until
    `sat_until`, and proves the incumbent minimal when set cover reaches it."""
    from .session import Patch
    t0 = time.monotonic()
    problem = TargetProblem(session, nl, target, later, candidates, deadline)
    _trace('target', target, 'outputs', len(problem.outs), 'cands', len(problem.cands),
           'cone', len(problem.cone))
    weight = lambda n: float('inf') if n in banned else REUSED if n in used else float(session.w(n))
    entry = {'target': target, 'outputs': len(problem.outs), 'candidates': len(problem.cands)}
    patch, optimal, cubes = None, False, 0
    if not problem.outs:
        patch, optimal, entry['method'] = Patch(target, 'const', '0', const=0), True, 'unobservable'
    else:
        upper = None
        if use_golden:
            got = _transplant(session, problem, match, weight)
            if got is not None:
                patch, upper, entry['method'] = got[0], got[1], 'golden-transplant'
                entry['interval_proved'] = got[2]
            elif require_golden:
                return None, entry
        if time.monotonic() < sat_until or patch is None:
            support, optimal = problem.support(weight, sat_until, upper=upper)
            if support is not None:
                cover = problem.cubes(support)
                desc = lambda c: '&'.join(('' if v else '~') + n for n, v in c) or '1'
                patch = session._build_sop_patch(target, [(None, desc(c), [(n, not v) for n, v in c])
                                                          for c in cover])
                cubes, entry['method'] = len(cover), 'sat-support'
            _trace('sat support', support, 'optimal', optimal, round(time.monotonic() - t0, 2))
    patch = session._finish(patch)
    entry.update(support=list(patch.support), added_cost=sum(session.w(n) for n in patch.support if n not in used),
                 minimal_for_target=bool(optimal), cubes=cubes, vectors=len(problem.vectors),
                 refinements=problem.refinements, seconds=round(time.monotonic() - t0, 3))
    return patch, entry


def _eliminate(session, patches, targets, candidates, match, deadline, sat_share, use_golden, total,
               reads=lambda patched: []):
    """Ban each costly support signal in turn and re-patch every target that
    reads it with the others fixed; keep the change when the total drops."""
    log, tried = [], set()
    while time.monotonic() < deadline:
        union = {x for p in patches.values() for x in p.support} - set(session.targets)
        order = sorted((n for n in union if n not in tried), key=session.w, reverse=True)
        if not order:
            return log
        n = order[0]
        tried.add(n)
        trial, entries = dict(patches), []
        for t in [t for t in targets if n in patches[t].support]:
            others = {k: v for k, v in trial.items() if k != t}
            used = {x for p in others.values() for x in p.support} | set(reads(others))
            rest = apply_patches(session, session.impl, others)
            left = max(0.0, deadline - time.monotonic())
            try:
                patch, entry = _patch_target(session, rest, t, [], candidates + reads(others), used, match, deadline,
                                             time.monotonic() + sat_share * left / len(targets), use_golden,
                                             banned={n})
            except ValueError:               # the target needs the banned signal
                patch = None
            if patch is None or n in patch.support:
                trial = None
                break
            trial[t] = patch
            entries.append({**entry, 'eliminated': n})
        if trial is not None and total(trial) < total(patches):
            _trace('eliminated', n, total(patches), '->', total(trial))
            patches.update(trial)
            log.extend(entries)
            tried.clear()
    return log


def _joint_cover(session, patches, targets, candidates, deadline, total, shrink=16, reads=lambda patched: []):
    """Choose one shared support for all targets by set cover over every
    target's conflicts, then re-patch the targets in order over it, earlier
    ones with their new patches and later ones free. Conflicts depend on the
    earlier targets' new patches, so this is a search, not a proof; a support
    is accepted only when every target is re-patched over it and the total
    cost drops."""
    from .session import Patch
    # A target re-patched earlier in the order may be read by later ones at
    # no cost; TargetProblem drops the ones that would close a loop.
    free = set(reads(dict.fromkeys(targets)))
    weight = lambda n: 0.0 if n in free else float(session.w(n))
    pool = sorted(list(candidates) + sorted(free), key=weight)
    index = {n: i for i, n in enumerate(pool)}
    covers, log, rounds = [], [], 0
    while time.monotonic() < deadline:
        rounds += 1
        left = max(0.05, min(20.0, deadline - time.monotonic()))
        picked, _opt = _set_cover(pool, weight, covers, time_limit=left)
        if picked is None or sum(map(weight, picked)) >= total(patches) - 1e-9:
            break
        chosen, trial, entries, nl = set(picked), {}, [], session.impl
        for i, t in enumerate(targets):
            # Earlier targets carry their new patches, later targets are free.
            problem = TargetProblem(session, nl, t, targets[i + 1:],
                                    candidates + [x for x in targets[:i] if x in free], deadline)
            support = [n for n in problem.cands if n in chosen]
            ok, got = problem.validate(support, shrink=shrink, conflicts=problem.beat_conflicts)
            if not ok:
                if ok is False:
                    c = {index[n] for n in got if n in index}
                    if c:
                        covers.append(c)
                trial = None
                break
            cover = problem.cubes(got)
            desc = lambda c: '&'.join(('' if v else '~') + n for n, v in c) or '1'
            patch = session._build_sop_patch(t, [(None, desc(c), [(n, not v) for n, v in c]) for c in cover])
            trial[t] = session._finish(patch)
            nl = apply_patches(session, nl, {t: trial[t]})
            entries.append({'target': t, 'method': 'joint-cover', 'support': list(trial[t].support),
                            'cubes': len(cover)})
        if trial is None:
            continue
        if total(trial) < total(patches):
            _trace('joint cover', total(patches), '->', total(trial), 'covers', len(covers))
            patches.update(trial)
            log.extend(entries)
    _trace('joint cover rounds', rounds, 'covers', len(covers))
    return log


def _all_signals(session):
    """Every named implementation signal a patch may read (weighted ones when
    weights are given), targets excluded."""
    impl, seen, names = session.impl, set(), []
    targets = set(session.targets)
    for w in impl.in_words:
        for i, b in enumerate(w.bits):
            names.append(w.name if w.width == 1 else f'{w.name}[{i}]'); seen.add(b)
    for g in impl.gates:
        nm = session._name_net.get(g.out)
        if g.out not in seen and nm is not None and nm not in targets:
            names.append(nm); seen.add(g.out)
    return [n for n in names if n in session.weights] if session.weights else names


def rectify(session, order=None, budget_s=600.0, sat_share=0.5, verify=True, use_golden=True,
            improve=True, fanout_reads=True, target_reads=TARGET_READS, polish_share=None):
    """Patch every target of `session` in `order`, then re-patch each target with
    the others fixed while that lowers the total cost. Returns patches, support,
    cost and the CEC verdict of the final patched design."""
    from .transplant import GoldenMatch
    started = time.monotonic()
    deadline = started + budget_s
    targets = list(order or session.targets)
    forbid = _forward_reachable(session.impl, {session._net_by_name(session.impl, t)
                                               for t in session.targets})
    names = net_names(session.impl)
    independent = [n for n in session.candidate_nets(targets[0]) if names[n] not in forbid]
    # Golden matches are proved on the unpatched implementation, so they use
    # only signals outside every target's fanout. SAT support search may also
    # read the fanout of already patched targets: TargetProblem drops the
    # fanout of the current and later targets in the patched netlist, which
    # is exactly what would close a combinational loop.
    candidates = _all_signals(session) if fanout_reads else independent
    match = GoldenMatch(session, independent, set(session.weights) or set(independent)) if use_golden else None
    tset = set(session.targets)
    # A repaired target is a signal like any other: a patch may read it (inside
    # the patch module) at no cost of its own. TargetProblem drops a target from
    # the candidates when reading it would close a loop.
    reads = (lambda patched: [x for x in patched if x in tset]) if target_reads else (lambda patched: [])
    total = lambda ps: sum(session.w(n) for n in {x for p in ps.values() for x in p.support} if n not in tset)
    nl, patches, log, passes = session.impl, {}, [], 0
    try:
        # A target with no valid golden net is retried after the others; SAT
        # support search runs only when every remaining target lacks one.
        queue, deferred, done = list(targets), set(), []
        while queue:
            t = queue.pop(0)
            used = {x for p in patches.values() for x in p.support} | set(reads(patches))
            share = (deadline - time.monotonic()) / (len(queue) + 1)
            only_golden = use_golden and bool(queue) and not set(queue) <= deferred
            patch, entry = _patch_target(session, nl, t, queue, candidates + reads(patches), used, match, deadline,
                                         time.monotonic() + sat_share * share, use_golden, only_golden)
            if patch is None:
                deferred.add(t)
                queue.append(t)
                continue
            deferred.clear()
            patches[t] = patch
            done.append(t)
            nl = apply_patches(session, nl, {t: patch})
            log.append(entry)
        targets = done
        while improve and time.monotonic() < deadline and len(targets) > 1:
            passes += 1
            before = total(patches)
            for i, t in enumerate(targets):
                if time.monotonic() >= deadline:
                    break
                others = {k: v for k, v in patches.items() if k != t}
                used = {x for p in others.values() for x in p.support} | set(reads(others))
                rest = apply_patches(session, session.impl, others)
                share = (deadline - time.monotonic()) / (len(targets) - i)
                patch, entry = _patch_target(session, rest, t, [], candidates + reads(others), used, match, deadline,
                                             time.monotonic() + sat_share * share, use_golden)
                if total({**others, t: patch}) < total(patches):
                    patches[t] = patch
                    entry['pass'] = passes
                    log.append(entry)
            _trace('pass', passes, before, '->', total(patches))
            if total(patches) >= before:
                break
        if improve and len(targets) > 1:
            # Elimination and joint cover run until their deadline; bounding them
            # leaves time for other target orders in `search`.
            polish = deadline if polish_share is None else min(deadline, time.monotonic() + polish_share * budget_s)
            try:
                eliminated = _eliminate(session, patches, targets, candidates, match, polish, sat_share,
                                        use_golden, total, reads)
                log.extend(eliminated)
                log.extend(_joint_cover(session, patches, targets, candidates, polish, total, reads=reads))
            except _Deadline:
                pass
    except _Deadline:
        if len(patches) < len(targets):
            return {'ok': False, 'reason': 'sequential rectification exceeded its budget',
                    'targets': log, 'seconds': round(time.monotonic() - started, 3)}
    support = sorted({x for p in patches.values() for x in p.support} - tset)
    out = {'ok': True, 'order': targets, 'support': support, 'resource_cost': total(patches),
           'improvement_passes': passes, 'targets': log, '_patches': patches}
    if verify:
        out['cec'] = verify_patches(session, patches)
        out['ok'] = out['cec'] == 'equiv'
    out['seconds'] = round(time.monotonic() - started, 3)
    return out


def search(session, budget_s=1200.0, seed=0, first_share=0.5, max_orders=64, patience=4,
           polish_share=float(os.environ['NETX_SEQ_POLISH']) if os.environ.get('NETX_SEQ_POLISH') else None):
    """Rectify under several target orders and keep the cheapest proved result.

    The first order (as given) gets `first_share` of the budget; the reversed
    order and random shuffles follow while the remaining time exceeds twice
    the slowest run so far, until `patience` orders in a row bring no
    improvement. Only the final choice is CEC-checked; if it fails,
    the next cheapest is checked."""
    import random
    started = time.monotonic()
    deadline = started + budget_s
    targets = list(session.targets)
    rng = random.Random(seed)
    orders, seen = [targets, targets[::-1]], set()
    runs, slowest, stale, best = [], 0.0, 0, float('inf')
    for k in range(max_orders):
        order = orders[k] if k < len(orders) else rng.sample(targets, len(targets))
        if tuple(order) in seen:
            continue
        seen.add(tuple(order))
        left = deadline - time.monotonic()
        if k and left < 2 * slowest + 30:
            break
        budget = left * first_share if not k else left - 30
        t0 = time.monotonic()
        r = rectify(session, order=order, budget_s=budget, verify=False, polish_share=polish_share)
        slowest = max(slowest, time.monotonic() - t0)
        runs.append(r)
        _trace('order', k, r.get('resource_cost'), round(time.monotonic() - t0, 1))
        if len(targets) == 1:
            break
        cost = r.get('resource_cost', float('inf')) if r['ok'] else float('inf')
        stale = 0 if cost < best else stale + 1
        best = min(best, cost)
        if stale >= patience:
            break
    for r in sorted((r for r in runs if r['ok']), key=lambda r: r['resource_cost']):
        r['cec'] = verify_patches(session, r['_patches'])
        if r['cec'] == 'equiv':
            r['orders_tried'] = len(runs)
            r['order_costs'] = [x.get('resource_cost') for x in runs]
            r['seconds'] = round(time.monotonic() - started, 3)
            return r
    return {'ok': False, 'reason': 'no order produced a proved patch', 'orders_tried': len(runs),
            'seconds': round(time.monotonic() - started, 3)}
