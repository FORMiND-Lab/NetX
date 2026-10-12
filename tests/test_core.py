"""Core infrastructure tests: parsers, simulation, polynomials, extraction, CEC."""

import os
import random
import subprocess

import pytest

from benchmarks.cases import by_name
from benchmarks.gen import generate
from netx.circuit.aiger import parse_aiger
from netx.circuit.sim import sim_words
from netx.circuit.verilog import parse_verilog_netlist
from netx.expr.ast import (Add, Const, Mul, Pow, Sub, Var, cost, evaluate,
                           to_string)
from netx.poly.extract import ExtractFail, WordVars, poly_extract
from netx.poly.poly import Poly
from netx.poly.rewrite import backward_rewrite

HERE = os.path.dirname(__file__)
GEN = os.path.join(HERE, "..", "benchmarks", "gen")

SIMPLE_V = """
module top(a, b, y);
  input [1:0] a, b;
  output [2:0] y;
  wire c0, s1a, c1a;
  xor gx0(y[0], a[0], b[0]);
  and ga0(c0, a[0], b[0]);
  xor gx1(s1a, a[1], b[1]);
  xor gx2(y[1], s1a, c0);
  and ga1(c1a, a[1], b[1]);
  wire t;
  and ga2(t, s1a, c0);
  or  go1(y[2], c1a, t);
endmodule
"""


def test_verilog_parse_sim_adder():
    nl = parse_verilog_netlist(SIMPLE_V)
    outs = sim_words(nl, {"a": [1, 2, 3, 3], "b": [1, 3, 3, 1]})
    assert outs["y"] == [2, 5, 6, 4]


def test_poly_mod_reduction():
    p = Poly.word([0, 1, 2], mod_bits=3)      # x0 + 2x1 + 4x2  (mod 8: 4 -> -4)
    assert p.t[frozenset((2,))] == -4
    q = p * p                                  # X^2 mod 8
    r = q.assign({0: 1, 1: 1, 2: 0})           # X=3 -> 9 mod 8 = 1
    assert r.const_val() % 8 == 1 % 8


def test_rewrite_extract_adder():
    nl = parse_verilog_netlist(SIMPLE_V)
    w = nl.out_words[0]
    P = backward_rewrite(nl, w.bits, mod_bits=w.width)
    E = poly_extract(P, [WordVars(x.name, x.bits) for x in nl.in_words])
    env = {"a": 3, "b": 2}
    assert evaluate(E, env) == 5


def _case_netlist(name):
    path = os.path.join(GEN, name + ".aig")
    if not os.path.exists(path):
        generate(by_name(name), GEN)
    return parse_aiger(path)


def test_extract_mac_case():
    # truncated rewrite (WolFEx Sec. V-A): low 8 bits are enough to guess
    nl = _case_netlist("g02_mac")
    w = nl.out_words[0]
    P = backward_rewrite(nl, w.bits[:8], mod_bits=8)
    E = poly_extract(P, [WordVars(x.name, x.bits) for x in nl.in_words])
    rng = random.Random(3)
    for _ in range(50):
        env = {"in1": rng.getrandbits(8), "in2": rng.getrandbits(8),
               "in3": rng.getrandbits(16)}
        assert evaluate(E, env) % (1 << 8) == \
            (env["in1"] * env["in2"] + env["in3"]) % (1 << 8)


def test_extract_square_case():
    nl = _case_netlist("g05_square")
    w = nl.out_words[0]
    P = backward_rewrite(nl, w.bits[:8], mod_bits=8)
    E = poly_extract(P, [WordVars(x.name, x.bits) for x in nl.in_words])
    s = to_string(E)
    assert "in1 ** 2" in s          # identical factors fold to a power
    env = {"in1": 200, "in2": 3000}
    assert evaluate(E, env) % (1 << 8) == (200 * 200 + 3000) % (1 << 8)


def test_cost_model():
    e = Add(Mul(Var("a"), Var("b")), Const(3))
    assert cost(e) == 2
    # x**k is one `**` operator (contest counting), not k-1 multiplications
    assert cost(Pow(Var("a"), 3)) == 1


@pytest.mark.skipif(subprocess.run(["which", "yosys-abc"], capture_output=True).returncode != 0,
                    reason="yosys-abc not available")
def test_cec_good_and_bad():
    from netx.verify.cec import check_expr
    nl = _case_netlist("g01_add3")
    w = nl.out_words[0]
    good = Add(Add(Var("in1"), Var("in2")), Var("in3"))
    bad = Add(Add(Var("in1"), Var("in2")), Const(1))
    assert check_expr(nl, w, good).status == "equiv"
    r = check_expr(nl, w, bad)
    assert r.status == "cex" and r.cex is not None
