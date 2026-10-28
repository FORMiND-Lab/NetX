"""Minimum-weight ECO rectification support — a thin adapter over the general
SAT resynthesis engine (netx.sat.learn).

The weighted-min-set-cover CEGIS and the greedy fallback are task-neutral and
live in `Resynthesizer`; here we only build the ECO care model for an
EcoSession target and translate between signal names (the ECO layer) and net
ids (the SAT engine).
"""

from __future__ import annotations

from .formal_inc import _resynth


def optimal_support(session, target, budget_s=600.0, pool_cap=None,
                    timeout_ms=20000, verbose=False, forbid=None):
    """(support_names, cost, proven_optimal) — minimum-weight valid support."""
    session._cur_target = target
    r, id2name = _resynth(session, target)
    forbid_ids = {i for i, n in id2name.items() if n in (forbid or set())}
    sup, opt = r.min_support(budget_s=budget_s, forbid=forbid_ids,
                             timeout_ms=timeout_ms)
    if sup is None:
        return None, None, False
    names = [id2name[i] for i in sup]
    return names, sum(session.w(n) for n in names), opt


def greedy_support(session, target, budget_s=120.0, forbid=None,
                   timeout_ms=20000):
    """A fast guaranteed-valid support (names); not weight-optimal."""
    session._cur_target = target
    r, id2name = _resynth(session, target)
    forbid_ids = {i for i, n in id2name.items() if n in (forbid or set())}
    sup = r.greedy_support(budget_s=budget_s, forbid=forbid_ids,
                           timeout_ms=timeout_ms)
    return None if sup is None else [id2name[i] for i in sup]
