"""Structural equivalence matching between two netlists that share a set of
primary inputs.

This is one operation wearing several names depending on where it's used:
resubstitution ("does some existing signal already compute this node?"),
technology mapping, logic-sharing / don't-care-based simplification, and --
the use this was extracted from (`netx.eco.functional.frontier_copy_solve`) --
finding the frontier of provably-equivalent wires between an implementation
netlist and a golden/reference netlist so a structural patch can stop
recursing into the reference and splice onto the implementation's own,
already-computed signal instead.

`verified_matches` is deliberately two-phase, exact-not-probabilistic:

  1. SIMULATE both netlists on a shared random PI stimulus (with optional
     per-net `forced` overrides, e.g. baselining an undriven net to 0) and
     propose candidate matches by exact signature equality (up to global
     inversion) -- cheap, and narrows millions of net-pairs down to a
     shortlist no matter how large either netlist is.
  2. VERIFY every proposal with a SAT miter over a SHARED symbolic PI
     instance (same `forced` overrides re-encoded, not resimulated) --
     `net_a == net_b` (or `!=`, for the inverted case) is proven UNSAT to
     fail, so a match that survives is exact regardless of how few patterns
     were sampled in step 1.  Sampling can only produce false NEGATIVES
     (missing a true match because the random stimulus didn't separate it
     from everything else) -- never false positives.
"""

from __future__ import annotations

import time

import numpy as np

from ..circuit.netlist import Netlist
from ..circuit.sim import simulate
from .engine import SatSolver, Tseitin

_MASK64 = (1 << 64) - 1


def _default_pi_pairs(net_a: Netlist, net_b: Netlist) -> list[tuple[int, int]]:
    """Match net_a's and net_b's primary inputs by (word name, bit index) --
    the natural correspondence when both netlists implement the same
    interface (as ECO's impl/golden pair, or a case's g1/r2 pair, do)."""
    a_by_name = {(w.name, i): b for w in net_a.in_words for i, b in enumerate(w.bits)}
    pairs = []
    for w in net_b.in_words:
        for i, b in enumerate(w.bits):
            key = (w.name, i)
            if key in a_by_name:
                pairs.append((a_by_name[key], b))
    return pairs


def verified_matches(
    net_a: Netlist,
    net_b: Netlist,
    *,
    lanes: int = 64,
    seed: int = 0,
    forced_a: dict[int, bool] | None = None,
    forced_b: dict[int, bool] | None = None,
    pi_pairs: list[tuple[int, int]] | None = None,
    eligible_a: set[int] | None = None,
    eligible_b: set[int] | None = None,
    deadline: float | None = None,
) -> dict[int, tuple[int, bool]]:
    """{b_net: (a_net, inverted)} for every net_b signal PROVABLY equal (or,
    if `inverted`, complementary) to some net_a signal.

    eligible_a restricts reusable representatives before signature indexing;
    it does not constrain inputs or weaken the SAT equivalence query.
    eligible_b restricts the signals whose matches are requested. deadline is
    an optional absolute monotonic deadline checked between phases and SAT
    queries. It returns only already certified matches when exhausted; an
    individual SAT solve is not interruptible here. Callers needing a hard
    deadline must use the application process worker.

    `pi_pairs` (a_net_id, b_net_id) gives the shared-input correspondence; if
    omitted, it's inferred by matching net_a's and net_b's own PI words by
    (name, bit index) -- the common case where both netlists share an
    interface.  `forced_a`/`forced_b` pin specific nets of either netlist to a
    constant boolean before comparing (e.g. baselining an ECO target net that
    has no driver yet), in both the simulation and the SAT-verification
    steps, so the comparison reflects "netlist X with these nets held fixed"
    rather than the raw (possibly under-constrained) netlist.
    """
    def expired():
        return deadline is not None and time.monotonic() >= deadline

    if expired() or eligible_b == set():
        return {}
    pi_pairs = pi_pairs if pi_pairs is not None else _default_pi_pairs(net_a, net_b)
    if not pi_pairs:
        return {}
    rng = np.random.default_rng(seed)
    stim_a: dict[int, np.ndarray] = {}
    stim_b: dict[int, np.ndarray] = {}
    for a_net, b_net in pi_pairs:
        col = rng.integers(0, 1 << 63, size=lanes, dtype=np.uint64)
        stim_a[a_net] = col
        stim_b[b_net] = col

    def _forced_arrays(forced):
        if not forced:
            return {}
        z = np.zeros(lanes, np.uint64)
        return {n: (z ^ np.uint64(_MASK64) if v else z) for n, v in forced.items()}

    # `simulate`'s `forced=` kwarg only short-circuits recomputation of a net
    # that already has a driving gate; a true ECO "undriven target" net has
    # NO gate at all, so it must be seeded into the pi_vals dict itself (the
    # seed `simulate` initializes `vals` from) to get a value in the first
    # place -- pass it both ways so driven and undriven forced nets both work.
    fa = _forced_arrays(forced_a)
    fb = _forced_arrays(forced_b)
    av = simulate(net_a, {**stim_a, **fa}, lanes, forced=fa)
    bv = simulate(net_b, {**stim_b, **fb}, lanes, forced=fb)

    if expired():
        return {}

    def _sig(a):
        return tuple(int(x) for x in a)

    a_by_sig: dict[tuple, int] = {}
    for n, a in av.items():
        if eligible_a is None or n in eligible_a:
            a_by_sig.setdefault(_sig(a), n)
    candidates: dict[int, tuple[int, bool]] = {}
    for n, a in bv.items():
        if eligible_b is not None and n not in eligible_b:
            continue
        s = _sig(a)
        if s in a_by_sig:
            candidates[n] = (a_by_sig[s], False)
        else:
            inv = tuple(x ^ _MASK64 for x in s)
            if inv in a_by_sig:
                candidates[n] = (a_by_sig[inv], True)
    if not candidates or expired():
        return {}

    # SAT-verify every candidate over ONE shared-input miter instance.
    enc = Tseitin()
    shared_lit = {}
    for a_net, _b_net in pi_pairs:
        shared_lit[a_net] = enc.cnf.new_var()
    a_in = dict(shared_lit)
    b_in = {b_net: shared_lit[a_net] for a_net, b_net in pi_pairs}

    def _forced_lits(forced):
        return dict(forced) if forced else {}

    a_lit = enc.encode(net_a, a_in, _forced_lits(forced_a))
    b_lit = enc.encode(net_b, b_in, _forced_lits(forced_b))
    checks = {}
    for b_net, (a_net, inv) in candidates.items():
        if a_net not in a_lit or b_net not in b_lit:
            continue
        d = enc.cnf.new_var()               # d <-> (a XOR b)
        enc.cnf.gate_xor2(d, a_lit[a_net], b_lit[b_net])
        checks[b_net] = (d, inv, a_net)
    if expired():
        return {}
    solver = SatSolver(enc.cnf)
    verified: dict[int, tuple[int, bool]] = {}
    for b_net, (d, inv, a_net) in checks.items():
        if expired():
            break
        # inv=False: a==b -> d never true; inv=True: a==~b -> d never false
        probe = -d if inv else d
        if solver.solve([probe]) is False:
            verified[b_net] = (a_net, inv)
    return verified
