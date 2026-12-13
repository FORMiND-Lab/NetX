"""NetX PoC flow: decomposition-first word-level function extraction.

Differences from the WolFEx-style flow:
  * control skeleton first: recursive Shannon cofactoring on small support
    words with cofactor de-duplication by simulation signature, *before* any
    arithmetic fitting;
  * exact sparse word interpolation (regress/interp.py) replaces both the
    SR arithmetic search and LCF - deterministic, no timeout knobs;
  * truncated polynomial rewriting is computed once per PO and cofactored by
    partial assignment (reused as an oracle instead of re-run per attempt);
  * one persistent sample bank per case; counterexamples feed every later
    sub-problem; CEC calls are counted and minimized.
"""

from __future__ import annotations

import random
import time
from functools import cached_property

from ..circuit.netlist import Netlist, Word
from ..circuit.sim import sim_words
from ..expr.ast import (Add, Cmp, Const, Eq, Expr, Ite, Sub, Var, cost,
                        evaluate, to_string, variables)
from ..expr.share import share_boolean_products
from ..expr.simplify import simplify
from ..poly.extract import ExtractFail, WordVars, poly_extract
from ..poly.rewrite import RewriteBlowup, backward_rewrite
from ..regress.interp import modular_quadratic, word_interpolate
from ..regress.lcf import lcf_comparator
from ..regress.sr import SRProblem, _search_predicate
from ..verify.cec import check_expr, signed_env
from .wolfex import FlowResult, POResult, WolfexFlow, _substitute_po_vars

PR_TRUNC = 8
MAX_CTRL_DEPTH = 4


class NetxFlow:
    def __init__(self, nl: Netlist, seed: int = 0, abc_timeout: float = 30.0,
                 rewrite_budget: int = 150_000, verbose: bool = False,
                 use_egraph: bool = True,
                 deadline_monotonic: float | None = None):
        self.use_egraph = use_egraph
        self.nl = nl
        self.rng = random.Random(seed)
        self.abc_timeout = abc_timeout
        self.rewrite_budget = rewrite_budget
        self.verbose = verbose
        self.deadline_monotonic = deadline_monotonic
        self.widths = {w.name: w.width for w in nl.in_words}
        self.solved: dict[str, tuple[Expr, Word]] = {}
        self.signed_words: set[str] = set()
        self.stats = {"abc_cec": 0, "sim_batches": 0, "interp_calls": 0,
                      "pr_rewrites": 0}
        # persistent sample bank (raw PI envs), shared across POs
        self.bank: list[dict[str, int]] = [
            {nm: self.rng.getrandbits(w) for nm, w in self.widths.items()}
            for _ in range(96)]
        self._po_cache: dict[str, list[int]] = {}

    def _expired(self) -> bool:
        return self.deadline_monotonic is not None and time.monotonic() >= self.deadline_monotonic

    def _remaining(self, cap: float) -> float:
        if self.deadline_monotonic is None:
            return cap
        return max(0.0, min(cap, self.deadline_monotonic - time.monotonic()))

    def log(self, *a):
        if self.verbose:
            print("   ", *a, flush=True)

    # ---- simulation helpers -------------------------------------------------
    def _sim_po(self, po: Word, envs: list[dict[str, int]]) -> list[int]:
        self.stats["sim_batches"] += 1
        ins = {nm: [e[nm] for e in envs] for nm in self.widths}
        mask = (1 << po.width) - 1
        return [v & mask for v in sim_words(self.nl, ins, out_names=(po.name,))[po.name]]

    def _support_words(self, po: Word) -> list[Word]:
        sup = self.nl.support_pis(po.bits)
        return [w for w in self.nl.in_words if sup & set(w.bits)]

    def _check(self, po: Word, e: Expr, signed_inputs: set[str]):
        self.stats["abc_cec"] += 1
        e_pi = _substitute_po_vars(e, {n: x for n, (x, _w) in self.solved.items()})
        return check_expr(self.nl, po, e_pi, signed_inputs=signed_inputs,
                          rng=self.rng, abc_timeout=self.abc_timeout)

    # ---- truncated PR oracle -------------------------------------------------
    def _pr_poly(self, po: Word):
        """Lazy truncated PI polynomial of the PO word (thunk with cache)."""
        cache: list = []

        def thunk():
            if not cache:
                k = min(po.width, PR_TRUNC)
                try:
                    self.stats["pr_rewrites"] += 1
                    cache.append(backward_rewrite(self.nl, po.bits[:k],
                                                  mod_bits=k,
                                                  max_terms=self.rewrite_budget))
                except RewriteBlowup:
                    cache.append(None)
            return cache[0]
        return thunk

    # ---- leaf solvers ---------------------------------------------------------
    def _leaf_arith(self, po: Word, fixed: dict[str, int], names: list[str],
                    signed_views: set[str], P=None) -> Expr | None:
        mod = 1 << po.width if po.width > 1 else None

        def fun(envs: list[dict[str, int]]) -> list[int]:
            # unfixed variables outside `names` get fresh random values: a
            # leaf fit may only succeed if the function truly ignores them
            full = []
            for e in envs:
                f = {nm: e.get(nm, self.rng.getrandbits(self.widths[nm]))
                     for nm in self.widths}
                f.update(fixed)
                full.append(f)
            return self._sim_po(po, full)

        self.stats["interp_calls"] += 1
        e = word_interpolate(fun, names, self.widths, mod, self.rng,
                             signed_views=signed_views)
        if e is not None:
            return e
        # PR oracle cofactor: assign fixed control bits inside the polynomial
        P = P() if callable(P) else P
        if P is not None:
            assign = {}
            for nm, val in fixed.items():
                w = next(w for w in self.nl.in_words if w.name == nm)
                for i, b in enumerate(w.bits):
                    assign[b] = (val >> i) & 1
            Pc = P.assign(assign) if assign else P
            words = [WordVars(w.name, w.bits) for w in self.nl.in_words
                     if w.name in names]
            try:
                ec = poly_extract(Pc, words)
                for w in words:
                    if w.signed:
                        self.signed_words.add(w.name)
                return ec
            except ExtractFail:
                return None
        return None

    def _po_deps(self, name: str) -> set[str]:
        """PO names transitively referenced by the solved expr of `name`."""
        seen: set[str] = set()
        stack = [name]
        while stack:
            n = stack.pop()
            if n not in self.solved:
                continue
            for v in variables(self.solved[n][0]) - set(self.widths):
                if v not in seen:
                    seen.add(v)
                    stack.append(v)
        return seen

    def _leaf_pred(self, po: Word, fixed: dict[str, int], names: list[str],
                   signed_views: set[str],
                   exclude: set[str] | None = None) -> Expr | None:
        if self._expired():
            return None
        # sample-based quick predicate search over support + solved POs
        exclude = (exclude or set()) | {po.name}
        derived = {n: (self._solved_pi_expr(n), w) for n, (e, w) in
                   self.solved.items()
                   if n not in exclude and not (self._po_deps(n) & exclude)}
        cand_names = names + [n for n in derived
                              if derived[n][1].width > 1]
        # Word-level arithmetic predicate / comparator fitting cannot synthesize
        # dense unstructured Boolean logic over >16 single-bit control signals.
        if len(cand_names) > 16 and all(
            (self.widths[n] if n in self.widths else derived[n][1].width) == 1
            for n in cand_names
        ):
            return None

        def viewed(env: dict[str, int]) -> dict[str, int]:
            v = signed_env(env, self.widths, signed_views)
            for n, (epi, w) in derived.items():
                val = evaluate(epi, v) & ((1 << w.width) - 1)
                if w.width > 1 and val >> (w.width - 1) and \
                        self._po_reports_signed.get(n, False):
                    val -= 1 << w.width
                v[n] = val
            return v

        envs = [dict(b, **fixed) for b in self.bank]
        ys = self._sim_po(po, envs)
        samples = [(viewed(e), y) for e, y in zip(envs, ys)]
        hints = tuple(sorted({self.widths[n] for n in names
                              if self.widths[n] > 1} |
                             {derived[n][1].width for n in derived
                              if derived[n][1].width > 1}))
        prob = SRProblem(cand_names, samples, None, hints)
        pred_cap = 10.0 if len(self.nl.out_words) <= 32 else 2.0
        pred_budget = self._remaining(pred_cap)
        if pred_budget <= 0.01:
            return None
        e = _search_predicate(prob, time.time() + pred_budget)
        if e is not None:
            return e
        if self._expired():
            return None
        # boundary binary search (exact thresholds, vectorized probes)
        ctx_fill = {nm: self.rng.getrandbits(self.widths[nm])
                    for nm in self.widths}

        def sample_fn(env: dict[str, int]) -> int:
            full = {nm: env.get(nm, ctx_fill[nm]) for nm in self.widths}
            full.update(fixed)
            return self._sim_po(po, [full])[0]

        def batch_fn(envs: list[dict[str, int]]) -> list[int]:
            fulls = []
            for e in envs:
                full = {nm: e.get(nm, ctx_fill[nm]) for nm in self.widths}
                full.update(fixed)
                fulls.append(full)
            return self._sim_po(po, fulls)

        lcf_dl = time.monotonic() + self._remaining(pred_cap)
        return lcf_comparator(self.nl, po, names, self.widths, sample_fn,
                              self.rng, signed_views=signed_views,
                              batch_fn=batch_fn,
                              deadline_monotonic=lcf_dl)

    def _solved_pi_expr(self, name: str) -> Expr:
        return _substitute_po_vars(self.solved[name][0],
                                   {n: x for n, (x, _w) in self.solved.items()})

    # ---- recursive skeleton -----------------------------------------------------
    def _solve_rec(self, po: Word, fixed: dict[str, int], ctrls: list[str],
                   names: list[str], signed_views: set[str], P,
                   memo: dict, depth: int) -> Expr | None:
        if self._expired():
            return None
        # cofactor signature for de-duplication
        envs = [dict(b, **fixed) for b in self.bank[:48]]
        sig = tuple(self._sim_po(po, envs))
        if sig in memo:
            return memo[sig]
        if all(s == sig[0] for s in sig):
            cands: Expr | None = Const(sig[0])
        else:
            cands = None
        if cands is None and po.width > 1:
            cands = self._leaf_arith(po, fixed, names, signed_views, P)
        if cands is None and po.width == 1:
            cands = self._leaf_pred(po, fixed, names, signed_views)
        if cands is None and depth < MAX_CTRL_DEPTH and ctrls:
            c, rest = ctrls[0], ctrls[1:]
            rest_names = [n for n in names if n != c]
            width = self.widths[c]
            branches = []
            for value in range(1 << width):
                leaf = self._solve_rec(po, {**fixed, c: value}, rest, rest_names,
                                       signed_views, P, memo, depth + 1)
                if leaf is None:break
                branches.append(leaf)
            if len(branches) == 1 << width:
                if width == 1:
                    cands = branches[0] if branches[0] == branches[1] else Ite(Var(c), branches[1], branches[0])
                else:
                    cands = branches[-1]
                    for value in reversed(range(len(branches)-1)):
                        interpreted = value - (1 << width) if c in signed_views and value >> (width-1) else value
                        if branches[value] != cands:
                            cands = Ite(Eq(Var(c), Const(interpreted)), branches[value], cands)
        memo[sig] = cands
        return cands

    _po_reports_signed: dict[str, bool]

    @cached_property
    def modular_hypotheses(self):
        bit_inputs = {name for name, width in self.widths.items() if width == 1}
        if not bit_inputs:
            return None
        all_single_bit = (
            len(bit_inputs) == len(self.widths)
            and all(w.width == 1 for w in self.nl.out_words)
        )
        words = self._po_order()
        rng = random.Random(0)
        cap = 15.0 if (all_single_bit and (len(self.nl.in_words) > 32 or len(self.nl.out_words) > 32)) else 90.0
        deadline = time.monotonic() + cap
        if self.deadline_monotonic is not None:
            deadline = min(deadline, self.deadline_monotonic)
        zeros = dict.fromkeys(self.widths, 0)
        forms = {}
        for po in words:
            names = [word.name for word in self._support_words(po)]
            if time.monotonic() >= deadline:
                return None

            def sample(rows):
                return self._sim_po(po, [zeros | row for row in rows])

            expr = modular_quadratic(sample, names, self.widths, 1 << po.width, rng)
            if expr is None:
                return None
            forms[po.name] = simplify(expr)

        return forms, share_boolean_products(forms, bit_inputs)

    def _modular_outputs(self, started: float) -> FlowResult | None:
        if self.modular_hypotheses is None:
            return None
        forms, shared = self.modular_hypotheses
        words = self._po_order()
        rng = random.Random(0)
        deadline = time.monotonic() + 90.
        if self.deadline_monotonic is not None:
            deadline = min(deadline, self.deadline_monotonic)
        out = FlowResult(self.nl.name)
        for po in words:
            before = time.monotonic()
            for expr in dict.fromkeys((shared[po.name], forms[po.name])):
                remaining = min(self.abc_timeout, 5., deadline - time.monotonic())
                if remaining <= 0:
                    return None
                self.stats["abc_cec"] += 1
                checked = check_expr(self.nl, po, expr, rng=rng, abc_timeout=remaining)
                if checked.status == "equiv" and time.monotonic() < deadline:
                    break
            else:
                return None
            row = POResult(po.name)
            row.expr, row.method, row.status = expr, "NetX modular quadratic", "verified"
            row.seconds = time.monotonic() - before
            out.pos.append(row)
        self.solved = {row.po: (row.expr, word) for row, word in zip(out.pos, words)}
        self._po_reports_signed = dict.fromkeys(self.solved, False)
        WolfexFlow._egraph_minimize(self, out)
        out.seconds = time.time() - started
        out.stats = dict(self.stats)
        return out

    def run(self) -> FlowResult:
        t0 = time.time()
        t0_mono = time.monotonic()
        # On large pure-single-bit control netlists (zero multi-bit ports), bound
        # NetxFlow's arithmetic/word search so downstream idiom/agent stages keep budget.
        prev_deadline = self.deadline_monotonic
        all_single_bit = (
            all(w.width == 1 for w in self.nl.in_words)
            and all(w.width == 1 for w in self.nl.out_words)
        )
        large_single_bit = all_single_bit and (len(self.nl.in_words) > 32 or len(self.nl.out_words) > 32)
        if large_single_bit:
            bit_cap = t0_mono + 8.0
            self.deadline_monotonic = bit_cap if prev_deadline is None else min(prev_deadline, bit_cap)
        try:
            modular = self._modular_outputs(t0)
            if modular is not None:
                return modular
            self._po_reports_signed = {}
            out = FlowResult(self.nl.name)
            unsolved_single_bit = 0
            for po in self._po_order():
                t = time.time()
                r = POResult(po.name)
                if self._expired() or (large_single_bit and len(self.nl.out_words) > 32 and unsolved_single_bit >= 8):
                    r.seconds = time.time() - t
                    out.pos.append(r)
                    continue
                sup = self._support_words(po)
                names_all = [w.name for w in sup]
                # Bound the complete control domain to 16 assignments. Prefer
                # narrower words; data words outside this budget remain operands.
                ctrls = []; control_bits = 0
                for word in sorted(sup, key=lambda w:(w.width,w.name)):
                    if word.width <= 3 and control_bits + word.width <= MAX_CTRL_DEPTH:
                        ctrls.append(word.name); control_bits += word.width
                # A small bus may be arithmetic data. Keep it available until a
                # branch assignment actually fixes it; retain the original Boolean
                # control heuristic only for one-bit words.
                arith_names = [n for n in names_all if n not in ctrls or self.widths[n] > 1]
                P = self._pr_poly(po) if po.width > 1 else None
                e = None
                for views in WolfexFlow._views_list(self, po):
                    if self._expired():
                        break
                    memo: dict = {}
                    cand = self._solve_rec(po, {}, ctrls,
                                           arith_names or names_all, views, P,
                                           memo, 0)
                    if cand is None:
                        continue
                    cand = simplify(cand)
                    # CEGIS at the PO level
                    ok = False
                    for _ in range(6):
                        if self._expired():
                            break
                        res = self._check(po, cand, views & set(self.widths))
                        if res.ok:
                            ok = True
                            self._final_status = "verified" \
                                if res.status == "equiv" else "presumed"
                            break
                        if res.cex is None:
                            break
                        self.bank.append(res.cex)
                        for _j in range(4):
                            p = dict(res.cex)
                            for nm in self.widths:
                                if self.rng.random() < 0.3:
                                    p[nm] = (p[nm] + self.rng.randint(-2, 2)) \
                                        % (1 << self.widths[nm])
                            self.bank.append(p)
                        memo = {}
                        cand = self._solve_rec(po, {}, ctrls,
                                               arith_names or names_all, views, P,
                                               memo, 0)
                        if cand is None:
                            break
                        cand = simplify(cand)
                    if ok and cand is not None:
                        e = cand
                        self.signed_words |= views
                        break
                r.seconds = time.time() - t
                if e is not None:
                    e = simplify(e)
                    r.expr, r.method = e, "NetX"
                    r.status = getattr(self, "_final_status", "verified")
                    r.signed = self._po_signed(po, e)
                    self._po_reports_signed[po.name] = r.signed
                    self.solved[po.name] = (e, po)
                    self.log(f"{po.name} <- {to_string(e)} cost={cost(e)} "
                             f"{r.seconds:.1f}s")
                else:
                    unsolved_single_bit += 1
                    self.log(f"{po.name}: UNSOLVED {r.seconds:.1f}s")
                out.pos.append(r)
            # second pass: with the full solved pool, 1-bit POs may get cheaper
            # forms (e.g. `out2 = out1 > 7` instead of re-deriving the sum)
            for r in out.pos:
                if self._expired():
                    break
                if r.expr is None or r.status == "unsolved":
                    continue
                po = next(w for w in self.nl.out_words if w.name == r.po)
                if po.width != 1:
                    continue
                sup = [w.name for w in self._support_words(po)]
                e2 = self._leaf_pred(po, {}, sup, self.signed_words)
                if e2 is None:
                    continue
                e2 = simplify(e2)
                if cost(e2) < r.cost and self._check(po, e2,
                                                     self.signed_words).ok:
                    self.log(f"{r.po} improved: {to_string(e2)} cost={cost(e2)}")
                    r.expr = e2
                    self.solved[r.po] = (e2, po)
            WolfexFlow._egraph_minimize(self, out)
            out.seconds = time.time() - t0
            out.stats = dict(self.stats)
            return out
        finally:
            self.deadline_monotonic = prev_deadline

    def _po_order(self) -> list[Word]:
        sized = [(len(self.nl.fanin_cone(w.bits)[0]), w)
                 for w in self.nl.out_words]
        return [w for _n, w in sorted(sized, key=lambda x: x[0])]

    def _po_signed(self, po: Word, e: Expr) -> bool:
        e_pi = _substitute_po_vars(e, {n: x for n, (x, _w) in
                                       self.solved.items()})
        for _ in range(64):
            p = {nm: self.rng.getrandbits(w) for nm, w in self.widths.items()}
            env = signed_env(p, self.widths, self.signed_words)
            if evaluate(e_pi, env) < 0:
                return True
        return False
