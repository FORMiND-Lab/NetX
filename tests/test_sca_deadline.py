"""A single SCA call shares one deadline across exact proof and fallback."""

import math
import pytest
from netx.circuit.verilog import parse_verilog_netlist
from netx.expr import ast
from netx.verify import sca, scoped_polynomial, shifted


def setup(monkeypatch):
    n = parse_verilog_netlist(
        "module top(a,b,y);input a,b;output [1:0] y;xor(y[0],a,b);and(y[1],a,b);endmodule"
    )
    clock = [0.0]
    monkeypatch.setattr(sca, "monotonic", lambda: clock[0])
    monkeypatch.setattr(sca, "write_aag", lambda *a, **k: None)
    return n, ast.Add(ast.Var("a"), ast.Var("b")), clock


def unexpected(*args, **kwargs):
    raise AssertionError("exhausted or invalid budget must not invoke fallback")


@pytest.mark.parametrize("budget", [0, -1, True, False, math.inf, -math.inf, math.nan, "5"])
def test_invalid_budget_never_enters_any_proof_backend(monkeypatch, budget):
    n, e, clock = setup(monkeypatch)
    monkeypatch.setattr(scoped_polynomial, "prove", unexpected)
    monkeypatch.setattr(sca, "prove_aig", unexpected)
    assert sca.prove(n, n.out_words[0], e, set(), budget) is None


def test_fallback_only_gets_time_left_after_scoped_proof_and_frontend(monkeypatch):
    n, e, clock = setup(monkeypatch)
    calls = []

    def scoped(*args):
        assert args[4] == 5
        clock[0] = 3
        return {"status": "unknown"}

    def frontend(*args, **kwargs):
        clock[0] += 1

    def backend(aig, spec, signed, work, budget, kind):
        calls.append(budget)
        clock[0] += 0.5
        return {"status": "equiv", "backend": "bounded-test"}

    monkeypatch.setattr(scoped_polynomial, "prove", scoped)
    monkeypatch.setattr(sca, "write_aag", frontend)
    monkeypatch.setattr(sca, "prove_aig", backend)
    assert sca.prove(n, n.out_words[0], e, set(), 5) == "bounded-test"
    assert calls == [1]


@pytest.mark.parametrize("status", ["proved", "unknown"])
def test_scoped_result_at_deadline_cannot_succeed_or_start_fallback(monkeypatch, status):
    n, e, clock = setup(monkeypatch)

    def scoped(*args):
        clock[0] = 5
        return {"status": status}

    monkeypatch.setattr(scoped_polynomial, "prove", scoped)
    monkeypatch.setattr(sca, "prove_aig", unexpected)
    assert sca.prove(n, n.out_words[0], e, set(), 5) is None


def test_frontend_exhaustion_does_not_start_external_backend(monkeypatch):
    n, e, clock = setup(monkeypatch)
    monkeypatch.setattr(scoped_polynomial, "prove", lambda *a: {"status": "unknown"})

    def frontend(*args, **kwargs):
        clock[0] = 5.1

    monkeypatch.setattr(sca, "write_aag", frontend)
    monkeypatch.setattr(sca, "prove_aig", unexpected)
    assert sca.prove(n, n.out_words[0], e, set(), 5) is None


def test_external_success_after_deadline_remains_unknown(monkeypatch):
    n, e, clock = setup(monkeypatch)
    monkeypatch.setattr(scoped_polynomial, "prove", lambda *a: {"status": "unknown"})

    def backend(*args):
        clock[0] = 5.1
        return {"status": "equiv", "backend": "late"}

    monkeypatch.setattr(sca, "prove_aig", backend)
    assert sca.prove(n, n.out_words[0], e, set(), 5) is None


@pytest.mark.parametrize("finish,expected", [(4.9, "bounded-shift"), (5, None)])
def test_shifted_fallback_inherits_remaining_budget_and_rejects_late_success(
    monkeypatch, finish, expected
):
    n, e, clock = setup(monkeypatch)
    calls = []

    def scoped(*args):
        clock[0] = 1.5
        return {"status": "unknown"}

    def backend(nl, po, expr, signed, budget, work):
        calls.append(budget)
        clock[0] = finish
        return "bounded-shift"

    def split(*args):
        clock[0] += 0.75
        return None

    monkeypatch.setattr(scoped_polynomial, "prove", scoped)
    monkeypatch.setattr(sca, "split_polynomial", split)
    monkeypatch.setattr(shifted, "prove", backend)
    proposal = ast.Shr(ast.Mul(ast.Var("a"), ast.Var("b")), 1)
    assert sca.prove(n, n.out_words[0], proposal, set(), 5) == expected
    assert calls == [2.75]
