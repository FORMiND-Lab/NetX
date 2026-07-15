"""Benchmark case definitions (ground truth in netx AST form).

Each case mirrors an operation mix from ICCAD'22 Problem A (Table II of the
WolFEx paper). The ground-truth cost is computed from the ASTs.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from netx.expr.ast import (Add, Cmp, Const, Eq, Expr, Ite, Mul, Neg, Pow, Shl,
                           Sub, Var, cost)


@dataclass
class Case:
    name: str
    # input words: (name, width); signed semantics live in the exprs
    inputs: list[tuple[str, int]]
    # outputs: name -> (expr over input words, output width, signed?)
    outputs: dict[str, tuple[Expr, int, bool]]
    signed_inputs: set[str] = field(default_factory=set)

    @property
    def true_cost(self) -> int:
        return sum(cost(e) for e, _w, _s in self.outputs.values())


def v(n: str) -> Var:
    return Var(n)


CASES: list[Case] = [
    # add3, truncated (mirrors contest test01)
    Case("g01_add3", [("in1", 4), ("in2", 4), ("in3", 4)],
         {"out1": (Add(Add(v("in1"), v("in2")), v("in3")), 4, False)}),
    # mac: full width
    Case("g02_mac", [("in1", 8), ("in2", 8), ("in3", 16)],
         {"out1": (Add(Mul(v("in1"), v("in2")), v("in3")), 17, False)}),
    # sub with constant + comparators (mirrors test17, narrower)
    Case("g03_subcmp", [("in1", 16), ("in2", 16)],
         {"out1": (Sub(Sub(v("in2"), v("in1")), Const(2)), 17, True),
          "out2": (Cmp(">", Sub(Sub(v("in2"), v("in1")), Const(2)), Const(7)), 1, False),
          "out3": (Cmp("<", Sub(Sub(v("in2"), v("in1")), Const(2)), Const(-4)), 1, False)}),
    # product of sum and difference (signed inputs)
    Case("g04_sumdiff", [("in1", 8), ("in2", 8)],
         {"out1": (Mul(Add(v("in1"), v("in2")), Sub(v("in1"), v("in2"))), 17, True)},
         signed_inputs={"in1", "in2"}),
    # square plus word (X^k extraction)
    Case("g05_square", [("in1", 8), ("in2", 12)],
         {"out1": (Add(Mul(v("in1"), v("in1")), v("in2")), 17, False)}),
    # left shift by a small word (2^X extraction)
    Case("g06_shift", [("in1", 10), ("in2", 3)],
         {"out1": (Shl(v("in1"), v("in2")), 17, False)}),
    # comparator battery, signed
    Case("g07_cmps", [("in1", 12), ("in2", 12)],
         {"out1": (Cmp("<", v("in1"), v("in2")), 1, False),
          "out2": (Cmp(">=", v("in1"), Add(v("in2"), Const(3))), 1, False)},
         signed_inputs={"in1", "in2"}),
    # equality-guarded mux
    Case("g08_eqmux", [("in1", 6), ("in2", 10), ("in3", 10)],
         {"out1": (Ite(Eq(v("in1"), Const(5)), Add(v("in2"), Const(3)),
                       Sub(v("in3"), Const(1))), 11, False)}),
    # linear combination of five words (LCF target)
    Case("g09_linear", [(f"in{i}", 10) for i in range(1, 6)],
         {"out1": (Add(Add(Add(Add(Mul(Const(3), v("in1")), Mul(Const(-2), v("in2"))),
                               v("in3")), Mul(Const(4), v("in4"))), v("in5")), 14, True)}),
    # three-word product
    Case("g10_prod3", [("in1", 6), ("in2", 6), ("in3", 6)],
         {"out1": (Mul(Mul(v("in1"), v("in2")), v("in3")), 18, False)}),
    # nested mux over single-bit controls (control enumeration target)
    Case("g11_muxes", [("c1", 1), ("c2", 1), ("in1", 8), ("in2", 8), ("in3", 8)],
         {"out1": (Ite(v("c1"), Add(v("in1"), v("in2")),
                       Ite(v("c2"), Sub(v("in1"), v("in3")), v("in2"))), 9, True)}),
    # two-element dot product on separate words
    Case("g12_dot2", [("a1", 8), ("a2", 8), ("b1", 8), ("b2", 8)],
         {"out1": (Add(Mul(v("a1"), v("b1")), Mul(v("a2"), v("b2"))), 17, False)}),
    # truncated wide multiply (modular arithmetic stress)
    Case("g13_multrunc", [("in1", 16), ("in2", 16)],
         {"out1": (Mul(v("in1"), v("in2")), 16, False)}),
    # mixed: (a+b)*c + (a==0)
    Case("g14_mixed", [("in1", 8), ("in2", 8), ("in3", 8)],
         {"out1": (Add(Mul(Add(v("in1"), v("in2")), v("in3")),
                       Eq(v("in1"), Const(0))), 17, False)}),
]


def by_name(name: str) -> Case:
    for c in CASES:
        if c.name == name:
            return c
    raise KeyError(name)
