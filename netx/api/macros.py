"""Derived-operation layer: reusable netlist-reasoning tactics built purely
from the kernel ops (simulate / sim_signature).  These add no new *engine*
access — they are compositions — but they collapse tactics that would
otherwise cost the agent hundreds of individual op calls into one, and they
hand structured evidence (affine forms, cofactor tables, residual structure)
up to the agent instead of raw samples.

This is the "wide part above the waist" of the hourglass: the kernel stays
~10 semantic ops; capability grows here without adding semantics.

Every function takes a Session and returns JSON-serializable data.  Nothing
here decides *which* macro to run on *which* PO — that judgement stays with
the agent.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass, field

from ..circuit.netlist import Word
from ..expr.ast import (Add, Const, Expr, Ite, Mul, Shr, Sub, Var, cost,
                        evaluate, to_string, variables)
from ..expr.parse import parse_expr
from ..expr.simplify import simplify


# --------------------------------------------------------------------------
# affine forms: offset + per-word integer coefficient + signedness + carries
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Affine:
    offset: int
    coeffs: tuple[tuple[str, int], ...]           # (word, coeff), coeff != 0
    signed: tuple[str, ...] = ()                   # words read two's-complement
    carries: tuple[tuple[int, str, str, int], ...] = ()  # (d, wa, wb, k): d*((wa+wb)>>k)

    def to_expr(self, widths: dict[str, int]) -> Expr:
        sset = set(self.signed)

        def wref(w: str) -> Expr:
            if w in sset:
                b = widths[w]
                return Sub(Var(w), Mul(Const(1 << b), Shr(Var(w), b - 1)))
            return Var(w)

        e: Expr | None = Const(self.offset) if self.offset else None
        for w, c in self.coeffs:
            t = wref(w) if c == 1 else Mul(Const(c), wref(w))
            e = t if e is None else Add(e, t)
        for d, wa, wb, k in self.carries:
            t = Mul(Const(d), Shr(Add(Var(wa), Var(wb)), k))
            e = t if e is None else Add(e, t)
        return e if e is not None else Const(0)


def _centered(v: int, mod: int) -> int:
    v %= mod
    return v - mod if v >= mod // 2 else v


def _batch(sess, po: Word, vectors: list[dict[str, int]],
           fixed: dict[str, int], chunk: int = 16384) -> list[int]:
    """Directed simulation of explicit input vectors (zero fill, fixed on
    top) — the observe primitive, batched.  Returns raw (mod 2^width) outs.
    Chunked so a wide probe table (100k+ vectors) stays memory-bounded."""
    base = {nm: 0 for nm in sess.widths}
    out: list[int] = []
    for i in range(0, len(vectors), chunk):
        envs = []
        for v in vectors[i:i + chunk]:
            e = dict(base)
            e.update(v)
            e.update(fixed)
            envs.append(e)
        out.extend(sess._sim_po(po, envs))
    return out


# --------------------------------------------------------------------------
# leaf reader: the affine form of a PO under a fixed control assignment
# --------------------------------------------------------------------------
def probe_affine(sess, po: str, fixed: dict | None = None,
                 words: list[str] | None = None,
                 signed: bool = True, carry: bool = True,
                 n_check: int = 256) -> dict:
    """Read the affine form (offset + integer word coefficients + per-word
    signedness + ``d*((a+b)>>k)`` carry corrections) that the PO computes
    under the given control assignment, using directed one-hot / sign / carry
    probes.  Reports the residual fraction on random samples so the caller
    knows whether the leaf is genuinely affine."""
    w = sess._po(po)
    fixed = sess._fixed_norm(fixed)
    words = words or [x.name for x in sess._support(w) if x.name not in fixed]
    af = _read_affine(sess, w, fixed, words, signed, carry)
    resid = _residual_fraction(sess, w, fixed, words, af, n_check)
    e = simplify(af.to_expr(sess.widths))
    return {"ok": True, "expr": to_string(e), "cost": cost(e),
            "offset": af.offset, "coeffs": dict(af.coeffs),
            "signed": list(af.signed),
            "carries": [list(c) for c in af.carries],
            "residual_fraction": resid,
            "affine": resid == 0.0}


def _read_affine(sess, w: Word, fixed: dict[str, int], words: list[str],
                 signed: bool, carry: bool) -> Affine:
    mod = 1 << w.width
    vecs = [{}]                                          # offset
    vecs += [{wd: 1} for wd in words]                    # one-hot coefficients
    outs = _batch(sess, w, vecs, fixed)
    off = _centered(outs[0], mod)
    coeffs = {wd: _centered(outs[1 + i] - outs[0], mod)
              for i, wd in enumerate(words)}
    nz = [(wd, c) for wd, c in coeffs.items() if c]
    sset: set[str] = set()
    if signed:
        svecs = [{wd: 1 << (sess.widths[wd] - 1)} for wd, _c in nz
                 if sess.widths[wd] > 1]
        souts = _batch(sess, w, svecs, fixed)
        j = 0
        for wd, c in nz:
            if sess.widths[wd] <= 1:
                continue
            got = _centered(souts[j] - outs[0], mod)
            j += 1
            tb = 1 << (sess.widths[wd] - 1)
            if got != _centered(c * tb, mod) and \
                    got == _centered(c * (tb - (1 << sess.widths[wd])), mod):
                sset.add(wd)
    af = Affine(off, tuple(nz), tuple(sorted(sset)))
    if carry:
        af = _fit_carries(sess, w, fixed, words, af)
    return af


def _eval_affine(af: Affine, widths: dict[str, int], env: dict[str, int]) -> int:
    sset = set(af.signed)
    v = af.offset
    for wd, c in af.coeffs:
        x = env[wd]
        if wd in sset and widths[wd] > 1 and x >> (widths[wd] - 1):
            x -= 1 << widths[wd]
        v += c * x
    for d, wa, wb, k in af.carries:
        v += d * ((env[wa] + env[wb]) >> k)
    return v


def _fit_carries(sess, w: Word, fixed: dict[str, int], words: list[str],
                 af: Affine) -> Affine:
    """Explain the residual of a pure-affine fit with a few ``d*((a+b)>>k)``
    terms — the wraps a summing/shifting datapath leaves behind.  Greedy
    sparse match on a directed sample batch."""
    mod = 1 << w.width
    rng = sess.rng
    samples = []
    for _ in range(160):
        env = {nm: rng.getrandbits(sess.widths[nm]) for nm in words}
        samples.append(env)
    outs = _batch(sess, w, [dict(s) for s in samples], fixed)
    resid = [_centered(o - _eval_affine(af, sess.widths, s), mod)
             for o, s in zip(outs, samples)]
    if not any(resid):
        return af
    # candidate carry features: (a+b)>>k over ALL multi-bit datapath words —
    # a carry can involve a word whose linear coefficient in this leaf is 0
    # (the summed value is truncated away but its overflow still shows), so
    # restricting to coefficient-bearing words misses those
    cw = [wd for wd in words if sess.widths[wd] > 1]
    pairs = [(a, b) for i, a in enumerate(cw) for b in cw[i:]]
    ks = range(4, 17)
    carries: list[tuple[int, str, str, int]] = []
    for _round in range(4):
        if not any(resid):
            break
        best = None
        for (a, b), k in itertools.product(pairs, ks):
            feats = [(s[a] + s[b]) >> k for s in samples]
            ds = {r // f for r, f in zip(resid, feats) if f and r % f == 0}
            if len(ds) != 1:
                continue
            d = next(iter(ds))
            if d == 0:
                continue
            newr = [r - d * f for r, f in zip(resid, feats)]
            score = sum(1 for x in newr if x == 0) - sum(1 for x in resid if x == 0)
            if best is None or score > best[0]:
                best = (score, d, a, b, k, newr)
        if best is None or best[0] <= 0:
            break
        _s, d, a, b, k, newr = best
        carries.append((d, a, b, k))
        resid = newr
    return Affine(af.offset, af.coeffs, af.signed, tuple(carries))


def _residual_fraction(sess, w: Word, fixed: dict[str, int],
                       words: list[str], af: Affine, n: int) -> float:
    mod = 1 << w.width
    rng = sess.rng
    samples = [{nm: rng.getrandbits(sess.widths[nm]) for nm in words}
               for _ in range(n)]
    outs = _batch(sess, w, [dict(s) for s in samples], fixed)
    bad = sum(1 for o, s in zip(outs, samples)
              if (o - _eval_affine(af, sess.widths, s)) % mod)
    return round(bad / max(1, len(samples)), 4)


# --------------------------------------------------------------------------
# control relevance: which 1-bit words actually steer the PO
# --------------------------------------------------------------------------
def relevant_controls(sess, po: str, fixed: dict | None = None,
                      n: int = 1024) -> dict:
    """Split the 1-bit support words of a PO into those it depends on and
    inert ones, by *paired* toggling: a control is inert iff forcing it to 0
    vs 1 leaves the output unchanged on every one of `n` random inputs.
    Single-baseline signature scans miss "modifier" controls that only act
    in a deep cofactor; the paired test over random contexts catches them
    because some sample lands in the region where the control bites."""
    w = sess._po(po)
    fixed = sess._fixed_norm(fixed)
    ctrls = [x.name for x in sess._support(w)
             if x.width == 1 and x.name not in fixed]
    rng = sess.rng
    base = [{nm: rng.getrandbits(sess.widths[nm]) for nm in sess.widths}
            for _ in range(n)]
    for e in base:
        e.update(fixed)
    active, inert = [], []
    for c in ctrls:
        e0 = [dict(e, **{c: 0}) for e in base]
        e1 = [dict(e, **{c: 1}) for e in base]
        o0 = sess._sim_po(w, e0)
        o1 = sess._sim_po(w, e1)
        (active if o0 != o1 else inert).append(c)
    return {"po": po, "active": active, "inert": inert}


# --------------------------------------------------------------------------
# decompile: mux-nest-over-datapath -> nested ?: of affine leaves
# --------------------------------------------------------------------------
def decompile(sess, po: str, ctrls: list[str] | None = None,
              words: list[str] | None = None, signed: bool = True,
              carry: bool = True, max_ctrls: int = 14,
              n_screen: int = 4096) -> dict:
    """Reconstruct a 1-bit-control mux nest over an affine datapath as a
    nested ``?:`` of affine leaves.  Enumerates the relevant controls,
    reads each cofactor's affine form (batched directed probes, two-phase:
    coefficients per leaf, signedness/carries per distinct form), then
    compresses the assignment->form table into a tree by splitting on the
    control that minimises child diversity.

    Returns a candidate expression and its screen mismatch count.  When some
    leaf is not affine (residual > 0), it is reported; the caller can then
    split further, supply more controls, or fall back to search."""
    w = sess._po(po)
    if words is None:
        words = [x.name for x in sess._support(w) if x.width > 1]
    if ctrls is None:
        ctrls = relevant_controls(sess, po)["active"]
    if len(ctrls) > max_ctrls:
        return {"ok": False, "error": f"{len(ctrls)} relevant controls "
                f"exceeds max_ctrls={max_ctrls}; pass a control subset in "
                f"`ctrls` (freeze the rest via successive decompile calls) "
                f"or raise max_ctrls", "active_controls": ctrls}
    other = [c for c in ctrls]
    n = len(other)

    # phase A: linear coefficients + offset for every control assignment
    per_leaf = 1 + len(words)
    vecs, keyidx = [], []
    for bits in itertools.product((0, 1), repeat=n):
        cvec = {c: b for c, b in zip(other, bits)}
        keyidx.append(bits)
        vecs.append(dict(cvec))
        for wd in words:
            vecs.append(dict(cvec, **{wd: 1}))
    outs = _batch(sess, w, vecs, {})
    mod = 1 << w.width
    lin: dict[tuple, tuple] = {}
    forms_seen: dict[tuple, Affine] = {}
    i = 0
    for bits in keyidx:
        off = _centered(outs[i], mod)
        base = outs[i]
        co = tuple((wd, _centered(outs[i + 1 + j] - base, mod))
                   for j, wd in enumerate(words))
        i += per_leaf
        lin[bits] = (off, tuple((wd, c) for wd, c in co if c))

    # phase B: refine each *distinct* linear form once (signedness + carries)
    refined: dict[tuple, Affine] = {}
    for bits, (off, nz) in lin.items():
        key = (off, nz)
        if key not in forms_seen:
            fixed = {c: b for c, b in zip(other, bits)}
            af = Affine(off, nz)
            if signed or carry:
                # carries may reference full-width words with zero linear
                # coefficient here, so hand _refine_form the whole datapath
                af = _refine_form(sess, w, fixed, words, af, signed, carry)
            forms_seen[key] = af
        refined[bits] = forms_seen[key]

    # compress assignment -> form table into a min-diversity ?: tree
    def form_expr(af: Affine) -> Expr:
        return af.to_expr(sess.widths)

    import functools

    @functools.lru_cache(maxsize=None)
    def build(left: tuple, assigns: tuple) -> Expr:
        forms = {refined[a] for a in assigns}
        if len(forms) == 1:
            return form_expr(next(iter(forms)))
        best = None
        for ci in left:
            a0 = tuple(a for a in assigns if a[ci] == 0)
            a1 = tuple(a for a in assigns if a[ci] == 1)
            sc = len({refined[a] for a in a0}) + len({refined[a] for a in a1})
            if best is None or sc < best[0]:
                best = (sc, ci, a0, a1)
        _s, ci, a0, a1 = best
        rest = tuple(x for x in left if x != ci)
        e0, e1 = build(rest, a0), build(rest, a1)
        return e0 if _same(e0, e1) else Ite(Var(other[ci]), e1, e0)

    all_assigns = tuple(itertools.product((0, 1), repeat=n))
    e = simplify(build(tuple(range(n)), all_assigns)) if n else \
        form_expr(refined[()])
    scr = _screen(sess, w, e, n_screen)
    resid_leaves = sum(1 for af in forms_seen.values()
                       if _residual_fraction(sess, w, {}, words, af, 64) > 0)
    return {"ok": True, "expr": to_string(e), "cost": cost(e),
            "controls": other, "n_leaves": len(all_assigns),
            "distinct_forms": len(forms_seen),
            "nonaffine_forms": resid_leaves,
            "screen_mismatches": scr, "screen_n": n_screen}


def _refine_form(sess, w: Word, fixed: dict[str, int], words: list[str],
                 af: Affine, signed: bool, carry: bool) -> Affine:
    if signed:
        af = _read_affine(sess, w, fixed, words, signed=True, carry=False)
        # keep the coefficients we already have; _read_affine recomputes them
    if carry:
        af = _fit_carries(sess, w, fixed, words, af)
    return af


def _same(a: Expr, b: Expr) -> bool:
    return to_string(a) == to_string(b)


def _screen(sess, w: Word, e: Expr, n: int) -> int:
    rng = sess.rng
    mod = 1 << w.width
    samples = [{nm: rng.getrandbits(sess.widths[nm]) for nm in sess.widths}
               for _ in range(n)]
    outs = sess._sim_po(w, samples)
    bad = 0
    for s, o in zip(samples, outs):
        if (evaluate(e, s) - o) % mod:
            bad += 1
    return bad


# --------------------------------------------------------------------------
# residual: structured diagnosis of what a candidate gets wrong
# --------------------------------------------------------------------------
def residual(sess, po: str, expr: str, n: int = 2048,
             signed: list[str] | None = None) -> dict:
    """Diagnose (circuit - candidate): the distribution of centred
    differences and, for each recurring nonzero difference, which input word
    high-bit thresholds it correlates with — the hint that names a missing
    carry / mux branch instead of leaving the agent to eyeball samples."""
    from ..verify.cec import signed_env
    w = sess._po(po)
    e = sess._parse(expr)
    signed_v = set(signed or [])
    mod = 1 << w.width
    rng = sess.rng
    samples = [{nm: rng.getrandbits(sess.widths[nm]) for nm in sess.widths}
               for _ in range(n)]
    outs = sess._sim_po(w, samples)
    e_pi = sess._pi_expr(e)
    diffs: dict[int, int] = {}
    bad_samples = []
    for s, o in zip(samples, outs):
        v = signed_env(s, sess.widths, signed_v)
        d = _centered((o - evaluate(e_pi, v)) % mod, mod)
        diffs[d] = diffs.get(d, 0) + 1
        if d:
            bad_samples.append((s, d))
    sup = [x.name for x in sess._support(w)]
    corr = []
    if bad_samples:
        # for the most common nonzero diff, which word's top bits predict it
        top_d = max((d for d in diffs if d), key=lambda d: diffs[d])
        hit = [s for s, d in bad_samples if d == top_d]
        for nm in sup:
            if sess.widths[nm] <= 1:
                continue
            wd = sess.widths[nm]
            # threshold that best separates hit vs all
            his = sorted(s[nm] for s in hit)
            allv = sorted(s[nm] for s in samples)
            lo = his[0] if his else 0
            frac_hit_high = sum(1 for v in (s[nm] for s in hit) if v >= lo) / max(1, len(hit))
            frac_all_high = sum(1 for v in allv if v >= lo) / max(1, len(allv))
            if frac_hit_high - frac_all_high > 0.3:
                corr.append({"word": nm, "diff": top_d, "threshold_ge": lo})
    return {"po": po, "n": n,
            "mismatches": sum(v for d, v in diffs.items() if d),
            "diff_distribution": dict(sorted(diffs.items(),
                                             key=lambda kv: -kv[1])[:8]),
            "correlations": corr[:5]}



def probe_shifted_quadratic(sess, po: str, names: list[str] | None = None,
                            fixed: dict | None = None, signed: list[str] | None = None,
                            max_shift: int = 16, coefficient_bound: int = 64,
                            n_check: int = 512, max_probes: int = 32768) -> dict:
    """Propose compact floor(quadratic/2**shift) expressions using bounded
    directed finite differences and validation samples, including modular
    outputs and an unknown constant remainder. Candidates are NOT proofs:
    check/commit/finalize separately. Scope is this view and fixed inputs.
    At most 32 selected words, shifts 0..32, 1024 validation samples and 32768
    total oracle probes; narrow words can limit identifiable shifts. Signed
    interpretations must be selected explicitly. Returns up to 8 candidates.
    """
    from ..regress.shifted import fit
    w=sess._po(po);fixed=sess._fixed_norm(fixed)
    if not 2<=w.width<=4096:
        return {'status':'unsupported','reason':'shifted quadratic output width must be 2..4096'}
    if not 1<=n_check<=1024:raise ValueError('n_check must be 1..1024')
    if names is None:
        names=[x.name for x in sess._support(w) if x.name not in fixed]
        if not 1<=len(names)<=32:
            return {'status':'unsupported','reason':'automatic support has outside 1..32 words; select a bounded subset or use another method','support_words':len(names)}
    if set(names)&fixed.keys():raise ValueError('selected words cannot also be fixed')
    validation=sess._full_envs(fixed,n_check,seed=sess.seed+1984)
    # Zero-filled directed probes fix the other inputs. Random validation
    # varies every non-fixed input, so omitted dependencies can reject a fit.
    result=fit(lambda vectors:_batch(sess,w,vectors,fixed),sess.widths,w.width,names,validation,
               signed=signed or (),max_shift=max_shift,coefficient_bound=coefficient_bound,max_probes=max_probes)
    sess.stats['fit_calls']+=1
    result.update(po=po,fixed=fixed,signed=list(signed or []),legal_domain=sess.legal,
                  limitations=['finite samples cannot certify equivalence or completeness; every candidate requires an independent check',
                               'small centered coefficients and sufficiently wide probe axes are search restrictions'])
    return result
