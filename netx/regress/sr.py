"""Symbolic regression with SAT-based refinement (WolFEx Alg. 2).

The regression engine is a deterministic enumerative searcher over the
contest operator grammar with on-the-fly integer constant fitting: it plays
the role PySR plays in WolFEx (exact-fit search over sampled word patterns),
but needs no Julia runtime. The CEGIS wrapper (sample -> fit -> CEC ->
counterexample) follows the paper.

Samples are (env, target) pairs where env maps word name -> integer value
(already sign-adjusted for signed views) and target is the PO value reduced
mod 2^width; comparisons/ite make the search piecewise, so exact fitting uses
`eval(e) == target (mod 2^w)` for multi-bit POs and plain equality
for 1-bit POs.
"""

from __future__ import annotations

import itertools
import random
import time
from dataclasses import dataclass

from ..expr.ast import (Add, Cmp, Const, Eq, Expr, Ite, Mul, Shr, Sub, Var,
                        cost, evaluate)


@dataclass
class SRProblem:
    var_names: list[str]                  # candidate word variables
    samples: list[tuple[dict[str, int], int]]
    mod: int | None                       # 2^width for multi-bit POs, None for 1-bit
    mod_hints: tuple[int, ...] = ()       # word widths: modular-equality guesses

    def fits(self, e: Expr) -> bool:
        for env, t in self.samples:
            v = evaluate(e, env)
            if self.mod is not None:
                if (v - t) % self.mod:
                    return False
            elif v != t:
                return False
        return True


def _residues(prob: SRProblem, e: Expr) -> list[int] | None:
    """target - eval(e) per sample (None if non-constant); used to fit +c."""
    out = []
    for env, t in prob.samples:
        out.append(t - evaluate(e, env))
    return out


def _fit_affine(prob: SRProblem, base: Expr) -> Expr | None:
    """Try target = a*base + c with integer a, c fitted from samples.

    Screens on a small prefix of the samples before evaluating everything."""
    screen = prob.samples[:24]
    xs = [evaluate(base, env) for env, _ in screen]
    ts = [t for _, t in screen]
    # pick two samples with distinct base values
    pairs = [(i, j) for i, j in itertools.combinations(range(len(xs)), 2)
             if xs[i] != xs[j]]
    if not pairs:
        return None
    i, j = pairs[0]
    num = ts[i] - ts[j]
    den = xs[i] - xs[j]
    if num % den:
        return None
    a = num // den
    c = ts[i] - a * xs[i]
    if a == 0:
        return None
    e: Expr = base if a == 1 else Mul(Const(a), base)
    if c:
        e = Add(e, Const(c)) if c > 0 else Sub(e, Const(-c))
    got = e
    for env, t in prob.samples:
        v = evaluate(got, env)
        if prob.mod is not None:
            if (v - t) % prob.mod:
                return None
        elif v != t:
            return None
    return got


def _fit_linear_mul(prob: SRProblem, deadline: float) -> Expr | None:
    """Exact fit of  t = c0 + sum ci*vi (+ cm * va*vb)  over the samples.

    Solves on wrap-free (small-magnitude) rows with exact rational
    elimination, then verifies on all samples modulo 2^w. Covers branch
    bodies like in9 + in11 + in1*in10 that skeleton search misses.
    """
    from .lcf import _solve_exact

    names = prob.var_names
    if not names or len(prob.samples) < len(names) + 4:
        return None
    small = [(env, t) for env, t in prob.samples
             if all(abs(env[v]) <= 4096 for v in names)]
    if len(small) < len(names) + 4:
        return None
    small = small[: 3 * (len(names) + 3)]

    def attempt(mul_pair: tuple[str, str] | None) -> Expr | None:
        A, b = [], []
        for env, t in small:
            row = [1] + [env[v] for v in names]
            if mul_pair:
                row.append(env[mul_pair[0]] * env[mul_pair[1]])
            A.append(row)
            b.append(_center(t, prob.mod))
        x = _solve_exact(A, b)
        if x is None or any(v.denominator != 1 for v in x):
            return None
        coeffs = [int(v) for v in x]
        e: Expr | None = None
        parts = list(zip(coeffs[1:1 + len(names)], [Var(n) for n in names]))
        if mul_pair:
            parts.append((coeffs[-1],
                          Mul(Var(mul_pair[0]), Var(mul_pair[1]))))
        for c, term in parts:
            if c == 0:
                continue
            p: Expr = term if c == 1 else Mul(Const(c), term)
            e = p if e is None else Add(e, p)
        if coeffs[0]:
            e = Const(coeffs[0]) if e is None else Add(e, Const(coeffs[0]))
        if e is None:
            e = Const(0)
        return e if prob.fits(e) else None

    e = attempt(None)
    if e is not None:
        return e
    for i in range(len(names)):
        for j in range(i, len(names)):
            if time.time() > deadline:
                return None
            e = attempt((names[i], names[j]))
            if e is not None:
                return e
    return None


def _center(t: int, mod: int | None) -> int:
    if mod is None:
        return t
    t %= mod
    return t - mod if t >= mod // 2 else t


def _fit_shift(prob: SRProblem, base: Expr, max_k: int = 48) -> Expr | None:
    """Try target = base >> k (constant right shift).

    Screens on a small prefix of the samples before verifying everything."""
    screen = prob.samples[:24]
    xs = [evaluate(base, env) for env, _ in screen]
    ts = [t for _, t in screen]
    if any(x < 0 for x in xs):
        return None
    for k in range(1, max_k + 1):
        ok = True
        nonzero = False
        for x, t in zip(xs, ts):
            v = x >> k
            if prob.mod is not None:
                if (v - t) % prob.mod:
                    ok = False
                    break
            elif v != t:
                ok = False
                break
            nonzero = nonzero or v
        if ok and nonzero:
            e = Shr(base, k)
            return e if prob.fits(e) else None
        if all((x >> k) == 0 for x in xs):
            break
    return None


def _skeletons(vars_: list[str], level: int):
    """Yield expression skeletons of increasing structural size."""
    V = [Var(n) for n in vars_]
    if level == 0:
        yield from V
        return
    if level == 1:
        for a, b in itertools.combinations_with_replacement(V, 2):
            yield Add(a, b)
            yield Mul(a, b)
        for a, b in itertools.permutations(V, 2):
            yield Sub(a, b)
        return
    if level == 2:
        for a, b, c in itertools.combinations_with_replacement(V, 3):
            yield Add(Add(a, b), c)
            yield Mul(Mul(a, b), c)
            # all pairings of {a,b,c} into Mul(x,y)+z
            yield Add(Mul(a, b), c)
            yield Add(Mul(a, c), b)
            yield Add(Mul(b, c), a)
        for (a, b) in itertools.permutations(V, 2):
            for c in V:
                yield Sub(Mul(a, b), c)
                yield Sub(c, Mul(a, b))
        for a, b, c, d in itertools.combinations_with_replacement(V, 4):
            yield Add(Mul(a, b), Mul(c, d))
        for a, b, c, d in itertools.permutations(V, 4):
            yield Mul(Add(a, b), Sub(c, d))
            yield Sub(Mul(a, b), Mul(c, d))
        return


def _search_arith(prob: SRProblem, deadline: float) -> Expr | None:
    for level in (0, 1, 2):
        for skel in _skeletons(prob.var_names, level):
            if time.time() > deadline:
                return None
            if prob.fits(skel):
                return skel
            got = _fit_affine(prob, skel)
            if got is not None:
                return got
    return None


def _search_predicate(prob: SRProblem, deadline: float) -> Expr | None:
    """1-bit targets: comparisons of arithmetic combinations vs constants."""
    V = [Var(n) for n in prob.var_names]
    bases: list[Expr] = list(V)
    for a, b in itertools.combinations(V, 2):
        bases += [Add(a, b), Sub(a, b), Sub(b, a)]
    for base in bases:
        if time.time() > deadline:
            return None
        xs = [evaluate(base, env) for env, _ in prob.samples]
        ts = [t for _, t in prob.samples]
        ones = [x for x, t in zip(xs, ts) if t == 1]
        zeros = [x for x, t in zip(xs, ts) if t == 0]
        if not ones or not zeros:
            continue
        lo1, hi1, lo0, hi0 = min(ones), max(ones), min(zeros), max(zeros)
        cands: list[Expr] = []
        if hi0 < lo1:   # x > k
            cands.append(Cmp(">", base, Const(hi0)))
            cands.append(Cmp(">=", base, Const(lo1)))
        if hi1 < lo0:   # x < k
            cands.append(Cmp("<", base, Const(lo0)))
            cands.append(Cmp("<=", base, Const(hi1)))
        if lo1 == hi1:
            cands.append(Eq(base, Const(lo1)))
        if lo0 == hi0:
            from ..expr.ast import Ne
            cands.append(Ne(base, Const(lo0)))
        # modular equality: subtraction/addition wrapped at a word width
        from ..expr.ast import Mod2k, Ne
        for k in prob.mod_hints:
            m = 1 << k
            rs1 = {x % m for x in ones}
            rs0 = {x % m for x in zeros}
            if len(rs1) == 1 and not (rs1 & rs0):
                cands.append(Eq(Mod2k(base, k), Const(rs1.pop())))
            elif len(rs0) == 1 and not (rs0 & rs1):
                cands.append(Ne(Mod2k(base, k), Const(rs0.pop())))
        for e in cands:
            if prob.fits(e):
                return e
    # comparisons between two word combinations
    for a, b in itertools.permutations(bases, 2):
        if time.time() > deadline:
            return None
        for op in ("<", "<=", ">", ">="):
            e = Cmp(op, a, b)
            if prob.fits(e):
                return e
    return None


def symbolic_regression(prob: SRProblem, one_bit_vars: list[str] | None = None,
                        timeout: float = 30.0,
                        small_vars: list[tuple[str, int]] | None = None
                        ) -> Expr | None:
    """Loss-0 expression search (the 'PySR' role). Returns None on failure.

    Order: cheap arithmetic levels -> nested mux splits on 1-bit variables
    (control enumeration, Sec. V-D) -> value splits on 2-3 bit select words
    -> predicates -> deep arithmetic.
    """
    deadline = time.time() + timeout
    one_bit_vars = one_bit_vars or []
    small_vars = small_vars or []

    def quick(p: SRProblem, dl: float) -> Expr | None:
        ts = {t for _, t in p.samples}
        if len(ts) == 1:
            return Const(ts.pop())
        for level in (0, 1):
            for skel in _skeletons(p.var_names, level):
                if time.time() > dl:
                    return None
                if p.fits(skel):
                    return skel
                got = _fit_affine(p, skel)
                if got is not None:
                    return got
                got = _fit_shift(p, skel)
                if got is not None:
                    return got
        return None

    def full(p: SRProblem, obv: list[str], sv: list[tuple[str, int]],
             dl: float) -> Expr | None:
        e = quick(p, dl)
        if e is not None:
            return e
        # predicates before any case splitting: a single comparator beats a
        # spurious per-branch fit both in cost and in CEGIS convergence
        if p.mod is None:
            e = _search_predicate(p, dl)
            if e is not None:
                return e
        else:
            e = _fit_linear_mul(p, dl)
            if e is not None:
                return e
        # nested Shannon split on 1-bit control variables, most influential
        # first (redundant controls sort last and usually collapse via e1==e0)
        def influence(c: str) -> float:
            s1 = [t for env, t in p.samples if env[c] == 1]
            s0 = [t for env, t in p.samples if env[c] == 0]
            if not s1 or not s0:
                return -1.0
            m1 = sum(s1) / len(s1)
            m0 = sum(s0) / len(s0)
            # symmetric mux effects cancel in the mean; compare spreads too
            v1 = sum((t - m1) ** 2 for t in s1) / len(s1)
            v0 = sum((t - m0) ** 2 for t in s0) / len(s0)
            return abs(m1 - m0) + abs(v1 ** 0.5 - v0 ** 0.5)

        for c in sorted(obv, key=influence, reverse=True):
            if time.time() > dl:
                return None
            s1 = [(env, t) for env, t in p.samples if env[c] == 1]
            s0 = [(env, t) for env, t in p.samples if env[c] == 0]
            if len(s1) < 12 or len(s0) < 12:
                continue
            rest = [v for v in p.var_names if v != c]
            obv_rest = [v for v in obv if v != c]
            e1 = full(SRProblem(rest, s1, p.mod, p.mod_hints), obv_rest, sv, dl)
            if e1 is None:
                continue
            e0 = full(SRProblem(rest, s0, p.mod, p.mod_hints), obv_rest, sv, dl)
            if e0 is None:
                continue
            return e1 if e1 == e0 else Ite(Var(c), e1, e0)
        # value split on small (2-3 bit) select words
        for c, wdt in sv:
            if time.time() > dl:
                return None
            groups = [[(env, t) for env, t in p.samples if env[c] == j]
                      for j in range(1 << wdt)]
            if sum(1 for g in groups if g) < 2:
                continue
            rest = [v for v in p.var_names if v != c]
            sv_rest = [x for x in sv if x[0] != c]
            branches = []
            fail = False
            for g in groups:
                if not g:
                    branches.append(None)
                    continue
                eb = full(SRProblem(rest, g, p.mod, p.mod_hints), obv, sv_rest, dl)
                if eb is None:
                    fail = True
                    break
                branches.append(eb)
            if fail:
                continue
            present = [b for b in branches if b is not None]
            e = present[-1]
            for j in range(len(branches) - 1, -1, -1):
                if branches[j] is None or branches[j] == e:
                    continue
                e = Ite(Eq(Var(c), Const(j)), branches[j], e)
            return e
        for skel in _skeletons(p.var_names, 2):
            if time.time() > dl:
                return None
            if p.fits(skel):
                return skel
            got = _fit_affine(p, skel)
            if got is not None:
                return got
            got = _fit_shift(p, skel)
            if got is not None:
                return got
        return None

    return full(prob, one_bit_vars, small_vars, deadline)


def sr_refine(nl, po, var_words: dict[str, "object"], value_of,
              check, rng: random.Random, n_samples: int = 0,
              max_iters: int = 12, sr_timeout: float = 30.0,
              signed_views: set[str] | None = None):
    """CEGIS loop (Alg. 2).

    var_words: name -> Word for candidate variables (PI support words and
      solved PO words). value_of(name, raw_pi_env) -> integer value of that
      variable under a raw PI assignment (handles PO-word variables and
      signed views).
    check(expr) -> CecResult for full verification.
    Returns (expr, CecResult) or (None, last_result).
    """
    from ..circuit.sim import sim_words

    widths = {w.name: w.width for w in nl.in_words}
    names = list(var_words)
    one_bit = [n for n, w in var_words.items() if getattr(w, "width", 1) == 1]
    if not n_samples:
        # enough samples that nested Shannon splitting keeps populated,
        # well-determined leaves (halved per split level)
        n_samples = max(64, 128 << min(len(one_bit), 4))

    def draw(n: int) -> list[dict[str, int]]:
        pats = []
        for _ in range(n):
            pats.append({nm: rng.getrandbits(widths[nm]) for nm in widths})
        # small-magnitude patterns help constant fitting
        for _ in range(n // 4):
            pats.append({nm: rng.getrandbits(min(4, widths[nm])) for nm in widths})
        return pats

    raw_pats = draw(n_samples)
    mask = (1 << po.width) - 1
    mod = (1 << po.width) if po.width > 1 else None

    last = None
    for _ in range(max_iters):
        ins = {nm: [p[nm] for p in raw_pats] for nm in widths}
        outs = sim_words(nl, ins)[po.name]
        samples = []
        for i, p in enumerate(raw_pats):
            env = {nm: value_of(nm, p) for nm in names}
            t = outs[i] & mask
            if mod is not None and t >= (mod >> 1):
                pass  # keep unsigned residue; fits() works mod 2^w
            samples.append((env, t))
        hints = tuple(sorted({getattr(w, "width", 1)
                              for w in var_words.values()
                              if getattr(w, "width", 1) > 1}))
        prob = SRProblem(names, samples, mod, hints)
        small = [(n, w.width) for n, w in var_words.items()
                 if 2 <= getattr(w, "width", 1) <= 3]
        e = symbolic_regression(prob, one_bit, timeout=sr_timeout,
                                small_vars=small)
        if e is None:
            return None, last
        res = check(e)
        last = res
        if res.ok:
            return e, res
        if res.cex is None:
            return None, res
        raw_pats.append(res.cex)
        # densify around the counterexample
        for _ in range(8):
            p = dict(res.cex)
            for nm in widths:
                if rng.random() < 0.3:
                    delta = rng.randint(-2, 2)
                    p[nm] = (p[nm] + delta) % (1 << widths[nm])
            raw_pats.append(p)
    return None, last
