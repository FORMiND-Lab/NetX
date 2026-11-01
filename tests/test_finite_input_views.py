"""Finite input views agree with independent integer evaluation and real proofs."""

import itertools
import os
import re
import shutil
import pytest
from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Word
from netx.circuit.sim import sim_words
from netx.expr import ast
from netx.verify import sca
from netx.verify.cec import _to_aig, signed_env
from netx.verify.finite_views import admissible, specification


def views():
    a, b, c = map(ast.Var, ("a", "b", "c"))
    atoms = [
        a,
        b,
        c,
        ast.Const(-3),
        ast.Const(0),
        ast.Slice(a, 1, 0),
        ast.Slice(a, 4, 2),
        ast.Mod2k(a, 2, True),
        ast.Mod2k(c, 1, True),
        ast.Mod2k(b, 5, False),
    ]
    packed = [
        ast.Concat(((x, w), (y, v)))
        for x, w in zip(atoms, [1, 2, 3, 4, 1, 4, 1, 2, 3, 5])
        for y, v in [(a, 1), (b, 4), (ast.Const(0), 7), (ast.Mod2k(a, 2, True), 5)]
    ]
    return packed + [
        ast.Concat(((ast.Slice(e, 10, 1), 4), (ast.Mod2k(e, 3, True), 7))) for e in packed[:10]
    ]


def numeric_spec(text):
    # Independent interpretation of the backend's documented bit-range syntax.
    return compile(
        re.sub(
            r"\[(\d+):(\d+)\]",
            lambda m: f"((packed>>{m[2]})&{(1 << int(m[1])) - 1})",
            text,
        ),
        "<integer-spec>",
        "eval",
    )


def test_complete_integer_semantics_of_packing_truncation_and_signed_extension():
    widths = {"a": 3, "b": 2, "c": 1}
    offsets = {"a": (0, 3), "b": (3, 2), "c": (5, 1)}
    checked = 0
    for signed in [set(), {"a"}, {"a", "b", "c"}, {"c"}]:
        for expr in views():
            assert sca._polynomial(expr, 16, widths)
            if ast.variables(expr):
                assert sca.split_polynomial(expr, 16, widths) is not None
            code = numeric_spec(sca._spec(expr, offsets, signed))
            for values in itertools.product(*(range(1 << w) for w in widths.values())):
                raw = dict(zip(widths, values))
                packed = sum(raw[n] << offsets[n][0] for n in widths)
                actual = eval(code, {"__builtins__": {}}, {"packed": packed})
                expected = ast.evaluate(expr, signed_env(raw, widths, signed))
                assert actual == expected, (expr, signed, raw, actual, expected)
                checked += 1
    assert checked == 12800


def test_truncated_arithmetic_and_malformed_or_exhausted_views_are_ineligible():
    a, b = ast.Var("a"), ast.Var("b")
    widths = {"a": 3, "b": 2}
    invalid = [
        ast.Concat(((ast.Add(a, b), 2),)),
        ast.Concat(((ast.Var("missing"), 2),)),
        ast.Concat(((a, 0),)),
        ast.Concat(((a, 4097),)),
        ast.Concat(((a, 3000), (b, 3000))),
        ast.Concat(((ast.Slice(a, 1, 2), 1),)),
        ast.Concat(((ast.Mod2k(a, 0, True), 1),)),
        ast.Concat(((ast.Const(1 << 4097), 1),)),
        ast.Concat(()),
    ]
    deep = a
    for _ in range(140):
        deep = ast.Mod2k(deep, 3, False)
    # The generic simplifier can safely collapse this to a small eligible view.
    # The finite-view translator must nevertheless bound the unnormalized input.
    invalid.append(ast.Concat(((deep, 3),)))
    for expr in invalid:
        assert not admissible(expr, widths)
        if expr is not invalid[-1]:
            assert sca.split_polynomial(expr, 16, widths) is None
        with pytest.raises(ValueError):
            specification(expr, {"a": (0, 3), "b": (3, 2)}, set())


def test_packed_negative_and_native_one_bit_signed_values_are_distinct():
    c = ast.Var("c")
    native = ast.Concat(((c, 5),))
    explicit = ast.Concat(((ast.Mod2k(c, 1, True), 5),))
    offsets = {"c": (0, 1)}
    for expr, expected in [(native, 1), (explicit, 31)]:
        code = numeric_spec(specification(expr, offsets, {"c"}))
        assert eval(code, {"__builtins__": {}}, {"packed": 1}) == expected


def test_real_arithmetic_backend_checks_actual_packed_witness_and_rejects_wrong_one(
    tmp_path, monkeypatch
):
    executable = os.environ.get("NETX_ARISCA") or shutil.which("arisca")
    if not executable or not os.path.isfile(executable):
        pytest.skip("optional Arisca executable unavailable")
    from netx.verify import scoped_polynomial

    monkeypatch.setattr(scoped_polynomial, "prove", lambda *a, **k: {"status": "unknown"})
    a, b = ast.Var("a"), ast.Var("b")
    widths = {"a": 3, "b": 2}
    words = [Word("a", list(range(3)), True), Word("b", list(range(3, 5)), True)]
    left = ast.Concat(((ast.Const(0), 5), (ast.Slice(a, 2, 0), 3)))
    right = ast.Concat(((ast.Mod2k(b, 2, True), 4),))
    expr = ast.Mul(left, right)
    text = ast.expr_to_verilog("top", words, {"y": (expr, 8, False)}, set())
    source, aig = tmp_path / "actual.v", tmp_path / "actual.aig"
    source.write_text(text)
    _to_aig(str(source), str(aig), "top", 10)
    nl = parse_aiger(str(aig))
    envs = [dict(zip(widths, v)) for v in itertools.product(range(8), range(4))]
    simulated = sim_words(nl, {n: [e[n] for e in envs] for n in widths})["y"]
    assert list(simulated) == [ast.evaluate(expr, e) & 255 for e in envs]
    assert sca.prove(nl, nl.out_words[0], expr, set(), 10) == "arisca"
    assert sca.prove(nl, nl.out_words[0], ast.Add(expr, ast.Const(1)), set(), 10) is None
