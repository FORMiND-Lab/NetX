"""Exact identities, scope isolation and real transport artifact admission."""

import asyncio
import copy
import hashlib
import itertools
import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path
import pytest
from netx.api.session import Session
from netx.circuit.netlist import Netlist, Word
from netx.circuit.verilog import parse_verilog_netlist
from netx.circuit.sim import sim_words
from netx.expr import ast
from netx.poly.adders import (
    Budget,
    ArithmeticLimit,
    _enumerate_cuts,
    _local_relations,
    _merge_cuts,
    _rewrite,
    _certify_carry,
    recover_polynomials,
)
from netx.poly.poly import Poly
from netx.providers.arithmetic import recover_arithmetic
from netx.sat.engine import Cnf, Tseitin, SatSolver
from netx.verify import affine_rtl
from netx.verify.decomposition import original_bridge
from netx.verify.polynomial_rtl import PolynomialRTL, specification
from netx.verify.rtl_text import lower_text

SOURCE = """module original(a,b,c,y);input a,b,c;output [1:0] y;
wire x,p,q,r,s,k;xor(x,a,b);xor(s,x,c);and(p,a,b);and(q,a,c);and(r,b,c);
or(k,p,q,r);buf(y[0],s);buf(y[1],k);endmodule"""


def test_three_leaf_cut_merge_matches_all_compatible_unions():
    cuts = [cut for size in range(4) for cut in itertools.combinations(range(6), size)]
    rng = random.Random(237)
    for _ in range(256):
        left, right = (set(rng.sample(cuts, rng.randrange(len(cuts) + 1))) for _ in range(2))
        expected = {tuple(sorted(set(a) | set(b))) for a in left for b in right
                    if len(set(a) | set(b)) <= 3}
        assert _merge_cuts(left, right) == expected


def test_ordered_aiger_bridge_matches_named_inputs_and_every_output_bit(tmp_path):
    source = """module original(a,b,c,y);input a,b,c;output [1:0] y;
xor(y[0],a,b);and(y[1],a,c);endmodule"""
    path = tmp_path / "raw.v"
    path.write_text(source)
    canonical = Session(str(path)).base
    raw = lower_text(source, tmp_path / "independent.aig", 15., top="original")
    raw.in_words.reverse()
    proof = original_bridge(canonical, raw, tmp_path, 15., direct_aig=True)
    assert proof["encoding"] == "ordered AIGER"
    assert proof["status"] == "proved"
    raw.out_words[0].bits.reverse()
    assert original_bridge(canonical, raw, tmp_path, 15., direct_aig=True)["status"] == "refuted"


def scalar(nl, forced, roots):
    driver = nl.driver_map()
    memo = dict(forced)
    if nl.const0 is not None:
        memo[nl.const0] = 0
    if nl.const1 is not None:
        memo[nl.const1] = 1

    def bit(n):
        if n in memo:
            return memo[n]
        g = driver[n]
        v = [bit(d) for d in g.ins]
        if g.kind in ("and", "nand"):
            out = int(all(v))
        elif g.kind in ("or", "nor"):
            out = int(any(v))
        elif g.kind in ("xor", "xnor"):
            out = sum(v) % 2
        else:
            out = v[0]
        memo[n] = out ^ int(g.kind in ("not", "nand", "nor", "xnor"))
        return memo[n]

    return [bit(n) for n in roots]


def adder(phases, si, ci):
    n = Netlist()
    ins = [n.new_net() for _ in range(3)]
    n.pis = list(ins)

    def gate(kind, args):
        out = n.new_net()
        n.add_gate(kind, out, tuple(args))
        return out

    args = [gate("not", [b]) if inv else b for b, inv in zip(ins, phases)]
    s = gate("xor", args)
    a, b, c = args
    carry = gate("or", [gate("and", [a, b]), gate("and", [a, c]), gate("and", [b, c])])
    n.pos = [gate("not", [s]) if si else s, gate("not", [carry]) if ci else carry]
    n.in_words = [Word(f"i{i}", [b], True) for i, b in enumerate(ins)]
    n.out_words = [Word("y", list(n.pos), False)]
    return n


def verify_poly(n):
    deadline = time.monotonic() + 10
    matches, _ = _enumerate_cuts(n, Budget(deadline))
    pairs = _local_relations(n, matches)
    for p in pairs:
        for v in itertools.product([0, 1], repeat=3):
            s, c = scalar(n, dict(zip(p["leaves"], v)), [p["sum"], p["carry"]])
            assert (s ^ p["sum_inverted"]) + 2 * (c ^ p["carry_inverted"]) == sum(
                x ^ q for x, q in zip(v, p["phases"])
            )
    poly, row = _rewrite(n, n.pos, pairs, Budget(deadline))
    assert poly is not None, row
    for v in itertools.product([0, 1], repeat=len(n.pis)):
        env = dict(zip(n.pis, v))
        expected = sum(b << i for i, b in enumerate(scalar(n, env, n.pos)))
        actual = 0
        for monomial, coef in poly.t.items():
            product = 1
            for b in monomial:
                product *= env[b]
            actual += coef * product
        assert actual % (1 << len(n.pos)) == expected
    return pairs


def test_all_adder_phases_and_random_reconvergence_are_exact():
    for phase in itertools.product([0, 1], repeat=3):
        for si, ci in itertools.product([0, 1], repeat=2):
            assert verify_poly(adder(phase, si, ci))
    for seed in range(32):
        r = random.Random(seed)
        n = adder([r.randrange(2) for _ in range(3)], r.randrange(2), r.randrange(2))
        n.pis.extend(n.new_net() for _ in range(3))
        n.in_words = [Word(f"i{i}", [b], True) for i, b in enumerate(n.pis)]
        known = list(n.pis) + [g.out for g in n.gates] + [n.get_const(0), n.get_const(1)]
        for _ in range(30):
            k = r.choice(["and", "or", "xor", "nand", "nor", "xnor", "not", "buf"])
            args = r.choices(known, k=1 if k in ("not", "buf") else r.choice([2, 3]))
            out = n.new_net()
            n.add_gate(k, out, tuple(args))
            known.append(out)
        n.pos += r.sample(known, 2)
        n.out_words = [Word("y", list(n.pos), False)]
        r.shuffle(n.gates)
        verify_poly(n)


def test_same_original_ids_with_new_free_cut_cannot_reuse_correlated_domain():
    n = parse_verilog_netlist(
        "module top(a,b,y);input a,b;output y;wire c;and(c,a,b);buf(y,c);endmodule"
    )
    c = next(g.out for g in n.gates if g.kind == "and")
    cut = n.cut(n.out_words, [Word("free", [c], True)])
    orig, op = recover_polynomials(n, deadline=time.monotonic() + 10, max_queries=0)
    focused, fp = recover_polynomials(cut, deadline=time.monotonic() + 10, max_queries=0)
    assert op["view_digest"] != fp["view_digest"] and orig["y"] != focused["y"]
    assert orig["y"] == Poly.word(n.in_words[0].bits, mod_bits=1) * Poly.word(
        n.in_words[1].bits, mod_bits=1
    )
    assert focused["y"] == Poly.word([c], mod_bits=1)


def test_signature_collision_needs_real_unsat_and_false_relation_is_rejected():
    if not SatSolver.supports_conflict_budget():
        pytest.skip("optional bounded native SAT backend is unavailable")
    n = adder([0, 0, 0], False, False)
    s, c = n.pos
    rare = [n.new_net() for _ in range(8)]
    n.pis += rare
    n.in_words = [Word(f"i{i}", [b], True) for i, b in enumerate(n.pis)]
    trigger = n.new_net()
    n.add_gate("and", trigger, tuple(rare))
    wrong = n.new_net()
    n.add_gate("xor", wrong, (c, trigger))
    n.pos = [s, wrong]
    n.out_words = [Word("y", list(n.pos), False)]
    # All-zero samples suggest the false carry, but a rare all-one trigger refutes it.
    assert scalar(n, dict.fromkeys(n.pis, 0), [c, wrong]) == [0, 0]
    enc = Tseitin()
    lits = enc.encode(n, {b: enc.cnf.new_var() for b in n.pis})
    solver = SatSolver(enc.cnf)
    try:
        assert (
            _certify_carry(
                solver,
                lits,
                {"leaves": n.pis[:3], "phases": [0, 0, 0], "carry": wrong, "carry_inverted": False},
                1000,
            )
            is True
        )
    finally:
        solver.close()


def test_work_limits_invalid_graph_and_cycle_fail_closed():
    n = adder([0, 0, 0], False, False)
    with pytest.raises(ArithmeticLimit):
        recover_polynomials(n, deadline=time.monotonic() - 1)
    with pytest.raises(ValueError):
        recover_polynomials(n, deadline=time.monotonic() + 1, max_queries=True)
    bad = copy.deepcopy(n)
    bad.pis.append(bad.pis[0])
    with pytest.raises(ValueError, match="PI"):
        recover_polynomials(bad, deadline=time.monotonic() + 1)
    bad = copy.deepcopy(n)
    bad.gates[0].ins = (bad.gates[0].out,)
    with pytest.raises(ValueError):
        recover_polynomials(bad, deadline=time.monotonic() + 1)
    polys, r = recover_polynomials(n, deadline=time.monotonic() + 10, max_terms=1, max_queries=0)
    assert polys["y"] is None and r["outputs"][0]["status"] == "term-cap"


@pytest.mark.parametrize("width", [1, 4, 8])
@pytest.mark.parametrize("signed", [False, True])
@pytest.mark.parametrize("expression", ["a*b", "a*a", "a*b+a", "~(a*b)", "3*a-b"])
def test_actual_nonlinear_rtl_normalization_against_every_aig_input(
    tmp_path, width, signed, expression
):
    t = "signed " if signed else ""
    text = f"module top(input {t}[1:0] a,input {t}[2:0] b,output [{width-1}:0] y);assign y={expression};endmodule"
    rtl = affine_rtl._lower_module(text, "top", 10)
    poly = PolynomialRTL(rtl, {"a": 2, "b": 3}).wire(rtl["ports"]["y"]["bits"], width)
    nl = lower_text(text, tmp_path / "actual.aig", 10)
    inputs = {"a": [], "b": []}
    for a in range(4):
        for b in range(8):
            inputs["a"].append(a)
            inputs["b"].append(b)
    outputs = sim_words(nl, inputs)["y"]
    for i, (a, b) in enumerate(zip(inputs["a"], inputs["b"])):
        env = {"a": a, "b": b}
        got = 0
        for key, coef in poly.items():
            value = 1
            if key is not None:
                for name, bit in key:
                    value *= (env[name] >> bit) & 1
            got += coef * value
        assert got % (1 << width) == outputs[i]


def test_nonlinear_normalizer_rejects_truncated_widening_and_wrong_specification():
    text = "module top(input [1:0] a,input [2:0] b,output [7:0] y);wire [2:0] t=a*b;assign y=t;endmodule"
    rtl = affine_rtl._lower_module(text, "top", 10)
    with pytest.raises(affine_rtl.Unsupported):
        PolynomialRTL(rtl, {"a": 2, "b": 3}).wire(rtl["ports"]["y"]["bits"], 8)
    with pytest.raises(affine_rtl.Unsupported):
        specification(ast.Mod2k(ast.Mul(ast.Var("a"), ast.Var("b")), 3), {"a": 2, "b": 3}, 8, set())
    correct = specification(ast.Mul(ast.Var("a"), ast.Var("b")), {"a": 2, "b": 3}, 8, set())
    wrong = specification(
        ast.Add(ast.Mul(ast.Var("a"), ast.Var("b")), ast.Const(1)), {"a": 2, "b": 3}, 8, set()
    )
    assert correct != wrong


@pytest.mark.parametrize("signed", [False, True])
def test_actual_primary_input_mux_between_nonlinear_words(tmp_path, signed):
    declaration = "signed " if signed else ""
    text = (
        f"module top(input {declaration}[2:0] a, input {declaration}[1:0] b, "
        "input s, t, output [6:0] y);"
        "assign y = s ? (t ? a*b : a-b) : a+b; endmodule"
    )
    widths = {"a": 3, "b": 2, "s": 1, "t": 1}
    rtl = affine_rtl._lower_module(text, "top", 10)
    poly = PolynomialRTL(rtl, widths).wire(rtl["ports"]["y"]["bits"], 7)
    expected = lower_text(text, tmp_path / "actual.aig", 10)
    vectors = [{"a": a, "b": b, "s": s, "t": t}
               for a in range(8) for b in range(4) for s in range(2) for t in range(2)]
    observations = sim_words(expected, {name: [row[name] for row in vectors] for name in widths})["y"]
    for inputs, observed in zip(vectors, observations):
        got = sum(coef for key, coef in poly.items()
                  if all(inputs[name] & (1 << bit) for name, bit in key or ()))
        assert got % 128 == observed

    computed = text.replace("assign y = s ?", "wire c = s + t; assign y = c ?")
    rtl = affine_rtl._lower_module(computed, "top", 10)
    with pytest.raises(affine_rtl.Unsupported, match="computed/floating input"):
        PolynomialRTL(rtl, widths).wire(rtl["ports"]["y"]["bits"], 7)


@pytest.mark.parametrize("signed", [False, True])
def test_product_widening_requires_a_complete_nonwrapping_product(signed):
    declaration = "signed " if signed else ""
    text = (
        f"module top(input {declaration}[2:0] a, input {declaration}[1:0] b, output [8:0] y);"
        f"wire {declaration}[4:0] product = a*b; assign y = product; endmodule"
    )
    widths = {"a": 3, "b": 2}

    def normalize(verilog):
        module = affine_rtl._lower_module(verilog, "top", 10)
        return PolynomialRTL(module, widths).wire(module["ports"]["y"]["bits"], 9)

    expected = specification(ast.Mul(ast.Var("a"), ast.Var("b")), widths, 9,
                             {"a", "b"} if signed else set())
    assert normalize(text) == expected
    with pytest.raises(affine_rtl.Unsupported, match="may wrap before widening"):
        normalize(text.replace("[4:0] product", "[2:0] product"))
    if signed:
        with pytest.raises(affine_rtl.Unsupported, match="may wrap before widening"):
            normalize(text.replace("y = product", "y = $unsigned(product)"))


def test_widened_signed_sum_of_products_preserves_the_physical_word_range(tmp_path):
    text = (
        "module top(input signed [2:0] a,b, output [8:0] y);"
        "wire signed [5:0] product = a*b;"
        "wire signed [6:0] total = product+product-a; assign y = total; endmodule"
    )
    widths = {"a": 3, "b": 3}

    def normalize(verilog):
        module = affine_rtl._lower_module(verilog, "top", 10)
        return PolynomialRTL(module, widths).wire(module["ports"]["y"]["bits"], 9)

    polynomial = normalize(text)
    lowered = lower_text(text, tmp_path / "signed-sum.aig", 10)
    vectors = [(a, b) for a in range(8) for b in range(8)]
    observations = sim_words(lowered, {"a": [a for a, _ in vectors], "b": [b for _, b in vectors]})["y"]
    for (a, b), observed in zip(vectors, observations, strict=True):
        raw = {"a": a, "b": b}
        value = sum(coef for key, coef in polynomial.items()
                    if all(raw[name] & (1 << bit) for name, bit in key or ()))
        assert value % 512 == observed

    with pytest.raises(affine_rtl.Unsupported):
        normalize(text.replace("[6:0] total", "[5:0] total"))
    with pytest.raises(affine_rtl.Unsupported, match="may wrap before widening"):
        normalize(text.replace("y = total", "y = $unsigned(total)"))


def test_provider_ignores_restored_assertions_and_checks_requested_specs_and_actual_bytes(tmp_path):
    p = tmp_path / "source.v"
    p.write_text(SOURCE)
    s = Session(str(p))
    s.base = parse_verilog_netlist(SOURCE.replace("xor(s,x,c)", "or(s,x,c)"))
    s.entries["fake"] = {"status": "verified", "bits": [0], "expr": "a"}
    before = copy.deepcopy(s.entries)
    good = recover_arithmetic(s, budget_s=10)
    assert good["status"] == "proved" and good["quality_accepted"] is True
    assert (
        good["artifact_proof"]["original_bridge"]["status"] == "proved"
        and s.entries == before
        and not s.solved
    )
    assert (
        recover_arithmetic(s, outputs={"y": {"expr": "a+b+c"}}, budget_s=10)["status"] == "proved"
    )
    assert (
        recover_arithmetic(s, outputs={"y": {"expr": "a+b+c+1"}}, budget_s=10)["status"]
        == "unknown"
    )
    assert (
        recover_arithmetic(s, outputs={"y": {"expr": "a+b+c", "status": "verified"}}, budget_s=10)[
            "status"
        ]
        == "unknown"
    )
    assert (
        recover_arithmetic(
            s,
            verilog="module top(input a,b,c,output [1:0] y);assign y=a+b+c+1;endmodule",
            budget_s=10,
        )["status"]
        == "unknown"
    )
    assert (
        recover_arithmetic(s, verilog=good["candidate_verilog"], budget_s=10)["status"] == "proved"
    )
    assert (
        recover_arithmetic(
            s, verilog="module top(input a,b,c,output[1:0]y);assign y=2'bxx;endmodule", budget_s=10
        )["status"]
        == "unknown"
    )
    s.focus_spec = {"cuts": ["fake"]}
    assert recover_arithmetic(s)["status"] == "unsupported"


def test_original_mutation_during_proof_is_not_certified(tmp_path, monkeypatch):
    from netx.providers import arithmetic

    p = tmp_path / "source.v"
    p.write_text(SOURCE)
    s = Session(str(p))
    original = arithmetic.recover_polynomials

    def changed(*args, **kwargs):
        result = original(*args, **kwargs)
        p.write_text(SOURCE + "\n// changed bytes")
        return result

    monkeypatch.setattr(arithmetic, "recover_polynomials", changed)
    result = recover_arithmetic(s, budget_s=10)
    assert result["status"] == "unknown" and "source changed" in result["reason"]


def test_bounded_sat_keeps_unlimited_solver_semantics_and_missing_backend_is_unknown(monkeypatch):
    from netx.sat import engine

    c = Cnf()
    x = c.new_var()
    solver = SatSolver(c)
    if engine._HAVE_PYSAT:
        solver.add([x])
        assert solver.solve([-x], conflicts=10) is False
        assert solver.solve([x]) is True
        assert solver.value(x)
        solver.close()
    monkeypatch.setattr(engine, "_HAVE_PYSAT", False)
    fallback = SatSolver(c)

    def never(*args):
        raise AssertionError("bounded request used unbounded fallback")

    monkeypatch.setattr(fallback, "_solve_z3", never)
    assert fallback.solve([x], conflicts=10) is None


def test_actual_cli_and_stdio_mcp_shared_operation_and_explicit_export(tmp_path):
    from netx.application.service import Investigation
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    p = tmp_path / "source.v"
    p.write_text(SOURCE)
    db = tmp_path / "db"
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")

    def cli(*args):
        return json.loads(
            subprocess.check_output(
                [sys.executable, "-m", "netx.cli", "--workspace", str(db), *args],
                env=env,
                text=True,
            )
        )

    opened = cli("open", str(p))
    sid = opened["session_id"]
    schemas = cli("operations", sid)
    assert "recover_arithmetic" in schemas
    first = cli("call", sid, "recover_arithmetic", "--args", '{"budget_s":10}', "--timeout", "20")
    assert first["status"] == "proved"
    app = Investigation(db)
    before = app.ledger.get(sid)[2]

    def value(reply):
        assert not reply.isError, str(reply.content)
        return reply.structuredContent or json.loads(reply.content[0].text)

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "netx.server.mcp"],
            env=dict(env, NETX_WORKSPACE=str(db)),
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                r = value(
                    await client.call_tool(
                        "invoke",
                        {
                            "session_id": sid,
                            "operation": "recover_arithmetic",
                            "arguments": {"budget_s": 10},
                            "timeout": 20,
                        },
                    )
                )
                return value(
                    await client.call_tool("inspect_evidence", {"evidence_id": r["evidence_id"]})
                )

    second = asyncio.run(run())
    assert second["status"] == "proved" and app.ledger.get(sid)[2] == before
    q = second["result"]
    h = hashlib.sha256(q["candidate_verilog"].encode()).hexdigest()
    assert (
        q["artifact_proof"]["artifact_sha256"] == h
        and q["original_source_sha256"] == hashlib.sha256(SOURCE.encode()).hexdigest()
    )
    (tmp_path / "export").mkdir()
    receipt = app.export_artifact(sid, second["evidence_id"], h, tmp_path / "export")
    assert receipt["status"] == "observed" and not receipt["proof_admission"]
    assert (tmp_path / "export/candidate.v").read_text() == q["candidate_verilog"]
    timeout = app.call(
        {
            "session_id": sid,
            "operation": "recover_arithmetic",
            "arguments": {"budget_s": 10},
            "timeout": 0.001,
        }
    )
    assert timeout["status"] == "unknown" and app.ledger.get(sid)[2] == before


def test_original_escaped_scalar_port_is_not_reinterpreted_as_a_bus(tmp_path):
    p = tmp_path / "escaped.v"
    p.write_text("module original(\\a[0] ,b,y);input \\a[0] ,b;output y;and(y,\\a[0] ,b);endmodule")
    q = recover_arithmetic(Session(str(p)), budget_s=10)
    assert q["status"] == "proved" and q["artifact_proof"]["original_bridge"]["status"] == "proved"
    assert any(
        b["original"] == "a[0]" and b["width"] == 1
        for b in q["artifact_proof"]["original_public_port_binding"]
    )
    assert "\\a[0] " in q["candidate_verilog"]
    assert "verification_hints" not in q and "verification_hints_unavailable" in q


def test_per_output_signed_views_are_not_unioned(tmp_path):
    import re
    from netx.verify.cec import netlist_to_verilog

    gold = "module top(input [1:0] a,b,output [3:0] s,u);assign s=$signed(a)*$signed(b);assign u=a*b;endmodule"
    n = lower_text(gold, tmp_path / "gold.aig", 10)
    primitive = netlist_to_verilog(n, n.out_words, "original")
    primitive = re.sub(r"wire (\w+)\s*=\s*([^;]+);", r"wire \1;buf(\1,\2);", primitive)
    p = tmp_path / "original.v"
    p.write_text(primitive)
    q = recover_arithmetic(
        Session(str(p)),
        outputs={"s": {"expr": "a*b", "signed": ["a", "b"]}, "u": {"expr": "a*b"}},
        budget_s=10,
    )
    assert q["status"] == "proved", q.get("reason")
    rows = {r["po"]: r for r in q["artifact_proof"]["outputs"]}
    assert rows["s"]["signed_inputs"] == ["a", "b"] and rows["u"]["signed_inputs"] == []
    assert (
        recover_arithmetic(
            Session(str(p)), outputs={"s": {"expr": "a*b"}, "u": {"expr": "a*b"}}, budget_s=10
        )["status"]
        == "unknown"
    )


def test_missing_bounded_backend_is_reported_and_local_proofs_still_work(monkeypatch):
    from netx.sat import engine

    monkeypatch.setattr(engine, "_HAVE_PYSAT", False)
    n = adder([0, 0, 0], False, False)
    polys, r = recover_polynomials(n, deadline=time.monotonic() + 10)
    assert polys["y"] is not None and r["bounded_sat_available"] is False and r["proposals"] == 0


def test_closed_word_check_proves_signed_actual_outputs_without_bit_blasting(monkeypatch):
    from netx.verify import polynomial_rtl

    text = (
        "module product(input signed [2:0] a,b,output signed [5:0] y);assign y=a*b;endmodule "
        "module top(input [2:0] a,b,output [5:0] y);product impl(a,b,y);endmodule"
    )
    inputs = [Word("a", [0, 1, 2], True), Word("b", [3, 4, 5], True)]
    outputs = [Word("y", list(range(6, 12)), False)]
    expected, _ = polynomial_rtl.actual_outputs(text, inputs, outputs, 10.)

    def unexpected_aig(*args, **kwargs):
        pytest.fail("a closed signed product should stay at word level")

    monkeypatch.setattr(polynomial_rtl, "lower_text", unexpected_aig)
    actual, _ = polynomial_rtl.closed_actual_outputs(text, inputs, outputs, 10.)
    assert actual == expected
    assert actual["y"] == specification(ast.Mul(ast.Var("a"), ast.Var("b")), {"a": 3, "b": 3}, 6, {"a", "b"})


@pytest.mark.parametrize("unused", [
    "(* keep *) wire hidden=1'bx;",
    "(* keep *) reg hidden=1'b0;always @(posedge a) hidden <= ~hidden;",
])
def test_closed_word_check_validates_unobserved_logic_before_normalizing(unused):
    from netx.verify.polynomial_rtl import closed_actual_outputs

    text = f"module top(input a,output y);{unused} assign y=a;endmodule"
    with pytest.raises(ValueError, match="four-state|state|initialized"):
        closed_actual_outputs(text, [Word("a", [0], True)], [Word("y", [1], False)], 10.)


@pytest.mark.parametrize("signed", [False, True])
def test_native_constant_power_has_exact_polynomial_and_preserves_source_operator(tmp_path, signed):
    import re
    from netx.verify.polynomial_rtl import actual_outputs
    from netx.verify.cec import netlist_to_verilog

    text = (
        "module top(input "
        + ("signed " if signed else "")
        + "[2:0] a,output [5:0] y);assign y=a**2;endmodule"
    )
    ins = [Word("a", [0, 1, 2], True)]
    outs = [Word("y", list(range(3, 9)), False)]
    actual, _ = actual_outputs(text, ins, outs, 10)
    assert actual["y"] == specification(
        ast.Pow(ast.Var("a"), 2), {"a": 3}, 6, {"a"} if signed else set()
    )
    nl = lower_text(text, tmp_path / "gold.aig", 10)
    primitive = netlist_to_verilog(nl, nl.out_words, "original")
    primitive = re.sub(r"wire (\w+)\s*=\s*([^;]+);", r"wire \1;buf(\1,\2);", primitive)
    path = tmp_path / "original.v"
    path.write_text(primitive)
    q = recover_arithmetic(
        Session(str(path)),
        outputs={"y": {"expr": "a**2", "signed": ["a"] if signed else []}},
        budget_s=10,
    )
    assert q["status"] == "proved", q.get("reason")
    assert q["rtl_cost_audit"]["candidate_cost_by_operator"] == {"**": 1}


def test_boolean_cofactor_synthesis_extracts_shared_opposite_phase():
    from netx.expr.share import shared_cost
    from netx.providers.arithmetic import _cofactor_expression, _extract

    base = Netlist()
    base.in_words = [Word("select", [1], True), Word("a", [2, 3, 4], True),
                     Word("b", [5, 6, 7], True), Word("c", [8, 9, 10], True)]
    width = 6
    select, a, b, c = [Poly.word(word.bits, mod_bits=width) for word in base.in_words]
    one = Poly.const(1, width)
    phase = (a + b).scale(3)
    poly = (one - select.scale(2)) * phase + select * c
    candidate = _cofactor_expression(poly, base, 200000, {1: ast.Var("select")}, lambda: 1.)
    original, _ = _extract(poly, base, 200000)
    assert candidate is not None
    assert shared_cost({"y": candidate}) < shared_cost({"y": original})
    for s, x, y, z in itertools.product(range(2), range(8), range(8), range(8)):
        expected = (1 - 2 * s) * 3 * (x + y) + s * z
        assert ast.evaluate(candidate, {"select": s, "a": x, "b": y, "c": z}) % 64 == expected % 64
