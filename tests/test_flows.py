"""End-to-end flow tests on small benchmark cases (needs yosys/yosys-abc)."""

import os
import shutil

import pytest

from benchmarks.cases import by_name
from benchmarks.gen import generate
from netx.circuit.aiger import parse_aiger

HERE = os.path.dirname(__file__)
GEN = os.path.join(HERE, "..", "benchmarks", "gen")

pytestmark = pytest.mark.skipif(shutil.which("yosys-abc") is None,
                                reason="yosys-abc not available")


def _load(name):
    path = os.path.join(GEN, name + ".aig")
    if not os.path.exists(path):
        generate(by_name(name), GEN)
    nl = parse_aiger(path)
    nl.name = name
    return nl


def test_wolfex_flow_add3():
    from netx.flow.wolfex import WolfexFlow
    res = WolfexFlow(_load("g01_add3")).run()
    assert res.solved and res.total_cost == 2


def test_netx_flow_add3():
    from netx.flow.netxflow import NetxFlow
    res = NetxFlow(_load("g01_add3")).run()
    assert res.solved and res.total_cost == 2


def test_netx_flow_subcmp_po_reuse():
    from netx.flow.netxflow import NetxFlow
    res = NetxFlow(_load("g03_subcmp")).run()
    assert res.solved
    # second pass should express the comparators via out1 (cost 4 total)
    assert res.total_cost <= 6


def test_netx_flow_eqmux():
    from netx.flow.netxflow import NetxFlow
    res = NetxFlow(_load("g08_eqmux")).run()
    assert res.solved and res.total_cost <= 4
