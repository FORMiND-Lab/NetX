"""Exact arithmetic certificates over the independent bits of THIS proof view.

No saved labels or original-PI facts are imported. Every call reconstructs the
bit graph relations. A coefficient difference is unknown, never a fabricated
counterexample. The enclosing worker owns the hard process deadline.
"""

from __future__ import annotations
import copy
import math
import time
from netx.domain.identity import digest
from netx.expr import ast
from netx.poly.adders import ArithmeticLimit, recover_polynomials
from netx.verify.affine_rtl import Unsupported
from netx.verify.polynomial_rtl import specification, from_native


def _guard_polynomial(expr, widths):
    """Eliminate only conditionals with an exact integer zero/one predicate."""
    from netx.verify.sca import _boolean_guard

    def visit(value):
        if isinstance(value, ast.Ite):
            guard = _boolean_guard(value.c, widths)
            if guard is None:
                raise Unsupported("unsupported non-Boolean conditional guard")
            return ast.Add(
                ast.Mul(guard, visit(value.t)),
                ast.Mul(ast.Sub(ast.Const(1), guard), visit(value.f)),
            )
        if isinstance(value, ast.Expr):
            return type(value)(**{n: visit(getattr(value, n)) for n in value.__dataclass_fields__})
        if isinstance(value, tuple):
            return tuple(visit(v) for v in value)
        return value

    return visit(expr)


def prove(nl, po, expr, signed, timeout, *, max_terms=200000):
    """Return an observed certificate, with success only for exact equality.

    The view's PIs include independent free word cuts. Proving the stronger
    all-input identity is valid even when a caller later restricts legal PIs.
    This helper itself never admits a word or mutates a session.
    """
    started = time.monotonic()
    report = {
        "status": "unknown",
        "method": "scoped-certified-adder-polynomial",
        "target": po.name,
        "width": po.width,
        "domain": "all independent input bits of this supplied view; no saved facts",
    }
    try:
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout <= 0
        ):
            raise ArithmeticLimit("nonpositive or invalid scoped proof budget")
        if len(nl.gates) > 1024:
            raise ArithmeticLimit("scoped fast-path gate bound 1024")
        deadline = started + timeout
        widths = {w.name: w.width for w in nl.in_words}
        # NetX interprets native one-bit input words as 0/1, including signed
        # declarations. This agrees with signed_env and the expression emitter.
        signed = {n for n in signed if widths.get(n, 0) > 1}
        normalized = _guard_polynomial(expr, widths)
        expected = specification(normalized, widths, po.width, signed, max_terms)
        if time.monotonic() >= deadline:
            raise ArithmeticLimit("scoped arithmetic deadline")
        view = copy.copy(nl)
        view.pos = list(po.bits)
        view.out_words = [copy.deepcopy(po)]
        polys, observations = recover_polynomials(view, deadline=deadline, max_terms=max_terms)
        report.update(
            view_digest=observations["view_digest"],
            relation_digest=observations["relation_digest"],
            queries=observations["queries"],
            bounded_sat_available=observations["bounded_sat_available"],
            rewrite=observations["outputs"][0],
        )
        poly = polys[po.name]
        if poly is None:
            raise ArithmeticLimit("scoped output polynomial exceeds method bounds")
        actual = from_native(poly, view.in_words)
        if actual != expected:
            raise Unsupported("coefficient mismatch; no counterexample inferred")
        if time.monotonic() >= deadline:
            raise ArithmeticLimit("scoped arithmetic deadline")
        canonical = sorted((sorted(k) if k else [], v) for k, v in actual.items())
        report.update(status="proved", polynomial_digest=digest(canonical), terms=len(actual))
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        report["reason"] = (type(exc).__name__ + ": " + str(exc))[:1000]
    report["seconds"] = time.monotonic() - started
    return report
