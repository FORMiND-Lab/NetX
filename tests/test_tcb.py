"""Linux integration tests. Build the pinned checker and put CaDiCaL on PATH."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

import pytest

from netx.circuit.aiger import parse_aiger
from netx.domain.identity import canonical
from netx.tcb import run
from netx.tcb.certificate import checker
from netx.tcb.frontend import Problem
from netx.tcb.plan import compile_plan
from netx.tcb.process import Budget, health

ORIGINAL = "module gold(input a,b,s,output y,z); and (y,a,b); xor (z,y,s); endmodule"
RTL = "module top(input s,b,a,output z,y);assign y=b&a;assign z=s^y;endmodule"


@pytest.fixture
def pair(tmp_path):
    original, rtl, proof = (tmp_path / name for name in ("original.v", "rtl.v", "pair.nxc"))
    original.write_text(ORIGINAL)
    rtl.write_text(RTL)
    return original, rtl, proof


def test_invalid_plans():
    p = Problem({"x": 1}, {"y": (2, 2)}, [], {})
    assert compile_plan(p, [{"outputs": ["y"], "split": ["x"]}]) == ([([(2, 2)], [1])], 2)
    for bad in (
        [],
        [{"cuts": [[2, 2]]}],
        [{"outputs": []}],
        [{"outputs": ["y", "y"]}],
        [{"outputs": ["y"], "assume": [1]}],
        [{"outputs": ["y"], "split": ["y"]}],
        [{"outputs": ["y"], "split": ["x", "x"]}],
        [{"cuts": [[0, True]]}, {"outputs": ["y"]}],
        [{"cuts": [[0, 4]]}, {"outputs": ["y"]}],
    ):
        with pytest.raises(ValueError):
            compile_plan(p, bad)


def test_strict_symbols(tmp_path):
    file = tmp_path / "x.aig"
    header = b"aig 1 1 0 1 0\n2\n"
    file.write_bytes(header + b"i0 a\no0 y\n")
    assert parse_aiger(str(file), strict_symbols=True).out_words[0].name == "y"
    for symbols in (b"o0 y\n", b"i0 a\ni0 b\no0 y\n", b"i0 a[2]\no0 y\n"):
        file.write_bytes(header + symbols)
        with pytest.raises(ValueError):
            parse_aiger(str(file), strict_symbols=True)


def test_resource_failures(tmp_path, monkeypatch):
    with pytest.raises(TimeoutError):
        Budget(0.05).run([sys.executable, "-c", "import time; time.sleep(3)"], tmp_path)
    with pytest.raises(RuntimeError, match="exited 7"):
        Budget(3).run([sys.executable, "-c", "raise SystemExit(7)"], tmp_path)
    monkeypatch.setattr("psutil.virtual_memory", lambda: SimpleNamespace(available=15 << 30))
    with pytest.raises(RuntimeError, match="memory"):
        health(tmp_path)
    monkeypatch.setattr("psutil.virtual_memory", lambda: SimpleNamespace(available=16 << 30))
    monkeypatch.setattr(shutil, "disk_usage", lambda _: SimpleNamespace(free=49 << 30))
    with pytest.raises(RuntimeError, match="storage"):
        health(tmp_path)


def test_replay_checked_cuts_splits_and_source_binding(pair, monkeypatch):
    original, rtl, proof = pair
    view = run("describe", original, rtl, top="gold")
    assert view["status"] == "described", view
    plan = [{"cuts": [list(view["outputs"]["y"])]}, {"outputs": ["z"], "split": ["s"]}, {"outputs": ["y"]}]
    result = run("prove", *pair, top="gold", plan=plan)
    assert result["status"] == "proved" and result["queries"] == 4, result
    monkeypatch.setenv("NETX_CADICAL", "/missing")
    assert run("check", *pair, top="gold")["status"] == "proved"
    assert run("prove", *pair, top="gold")["status"] == "unknown"
    for f in (original, rtl):
        raw = f.read_bytes()
        f.write_bytes(raw + b"\n")
        assert "binding" in run("check", *pair, top="gold")["reason"]
        f.write_bytes(raw)
    assert run("check", *pair)["status"] == "unknown"
    header, body = proof.read_bytes().split(b"\n", 1)
    data = json.loads(header)
    for corrupted in (body[:-1], body + b"x", b""):
        proof.write_bytes(header + b"\n" + corrupted)
        assert run("check", *pair, top="gold")["status"] == "unknown"
    # Recompute the transport digest. Lean must still reject forged proof bytes.
    n = data["proofs"][0][0]
    data["proofs"][0][1] = hashlib.sha256(b"x" * n).hexdigest()
    proof.write_bytes(canonical(data).encode() + b"\n" + b"x" * n + body[n:])
    assert "netx-check exited" in run("check", *pair, top="gold")["reason"]


def test_failed_lemma_is_not_a_refutation(pair):
    plan = [{"cuts": [[0, 1]]}, {"outputs": ["y", "z"]}]
    result = run("prove", *pair, top="gold", plan=plan)
    assert result["status"] == "unknown" and result["leaf"] == 0, result
    assert not pair[2].exists()


def test_refutation_replays_inputs(pair):
    pair[1].write_text(RTL.replace("b&a", "b|a"))
    result = run("prove", *pair, top="gold")
    assert result["status"] == "refuted", result
    assert result["inputs"]["a"] != result["inputs"]["b"]
    assert set(result["differing_bits"]) == {"y", "z"}
    assert not pair[2].exists()


def test_fake_unsat_and_cache_cannot_prove(pair, monkeypatch):
    def no_cache(*args):
        pytest.fail("certification cannot read the cache")

    monkeypatch.setattr("netx.verify.cache.load_cached_aig", no_cache)
    fake = pair[0].parent / "solver"
    fake.write_text('#!/bin/sh\necho "s UNSATISFIABLE"\necho bogus > 0.lrat\nexit 20\n')
    fake.chmod(0o700)
    monkeypatch.setenv("NETX_CADICAL", str(fake))
    pair[1].write_text(RTL.replace("s^y", "s|y"))
    result = run("prove", *pair, top="gold")
    assert result["status"] == "unknown" and result["stage"] == "verify", result
    assert not pair[2].exists()


def test_reject_bad_rtl_and_ranges(pair):
    pair[0].write_text("module top(input [4:1] x, output y); assign y=x[1]; endmodule")
    for declaration in ("input [1:4] x,output y", "input [3:0] x,output y", "input [4:1] x,output y,o"):
        pair[1].write_text(f"module top({declaration});assign y=x[1];endmodule")
        assert run("prove", *pair)["status"] == "unknown"
    for text in (
        "assign y=1'bx;",
        "always @(posedge x[1]) y<=x[2];",
        "assign y=~y;",
        "assign y=x[1]&x[2];assign y=1;",
        "assign y=missing;",
    ):
        pair[1].write_text(f"module top(input [4:1] x,output reg y);{text}endmodule")
        assert run("prove", *pair)["status"] == "unknown"
    assert not pair[2].exists()


def test_signed_ascending_truncation(pair):
    pair[0].write_text("module top(input signed [0:3] x,output [6:5] y);assign y=x>>>1;endmodule")
    pair[1].write_text("module top(input signed [0:3] x,output [6:5] y);assign y=x[1:2];endmodule")
    result = run("prove", *pair)
    assert result["status"] == "proved", result
    assert run("check", *pair)["status"] == "proved"


def test_lean_rejects_partial_and_circular_proofs(tmp_path):
    # The first output is trivially true, the second differs for x = true.
    circuit = [1, [[], [[2, 2], [2, 0]]]]
    (tmp_path / "circuit.json").write_text(canonical(circuit))
    (tmp_path / "plan.json").write_text(canonical([[[[2, 2]], []]]))
    b = Budget(5)
    b.run([checker(), "emit"], tmp_path)
    solver = os.environ.get("NETX_CADICAL") or shutil.which("cadical")
    if solver is None:
        shutil.copyfile(Path(__file__).parents[1] / "lean/lean-toolchain", tmp_path / "lean-toolchain")
        solver = b.run(["elan", "which", "cadical"], tmp_path)[1].decode().strip()
    b.run([solver, "-q", "--lrat", "--binary", "0.cnf", "0.lrat"], tmp_path, codes=(20,))
    with pytest.raises(RuntimeError, match="incomplete coverage"):
        b.run([checker(), "check"], tmp_path)
    (tmp_path / "plan.json").write_text(canonical([[[[2, 2], [2, 0]], []]]))
    with pytest.raises(RuntimeError):
        b.run([checker(), "check"], tmp_path)
    (tmp_path / "circuit.json").write_text(canonical([1, [[[4, 2]], [[4, 4]]]]))
    with pytest.raises(RuntimeError, match="invalid circuit"):
        b.run([checker(), "check"], tmp_path)


def test_algebra_uses_checked_equalities(pair):
    src, rtl, cert = pair
    src.write_text("module top(input a,b,output y);and(y,a,b);endmodule")
    rtl.write_text("module top(input b,a,output y);assign y=b&a;endmodule")
    view = run("describe", src, rtl)
    left, right = view["outputs"]["y"]
    plan = [{"cuts": [[left, right]]}, {"algebra": [[], [[1, [[], 1]]]]}]
    result = run("prove", *pair, plan=plan)
    assert result["status"] == "proved" and result["queries"] == 1, result
    assert run("check", *pair)["status"] == "proved"
    header, body = cert.read_bytes().split(b"\n", 1)
    data = json.loads(header)
    data["plan"][-1]["algebra"][1][0][1][1] = 0
    cert.write_bytes(canonical(data).encode() + b"\n" + body)
    assert "netx-check exited" in run("check", *pair)["reason"]
    cert.unlink()
    # Neither a cyclic gate nor a missing cut may supply the equation.
    for bad in ([{"algebra": [[[1000, 2]], []]}], [plan[-1]]):
        assert run("prove", *pair, plan=bad)["status"] == "unknown"
    rtl.write_text(rtl.read_text().replace("b&a", "b|a"))
    assert run("prove", *pair, plan=[{"algebra": [[], []]}])["status"] == "unknown"
    assert not cert.exists()


def test_generator_cannot_replace_problem(pair, monkeypatch):
    def forged(problem, budget):
        problem.outputs = {"y": (0, 0)}
        return [{"algebra": [[], []]}]

    monkeypatch.setattr("netx.tcb.algebra.propose", forged)
    pair[1].write_text(RTL.replace("b&a", "b|a"))
    result = run("prove", *pair, top="gold")
    assert result["status"] == "unknown" and result["stage"] == "verify", result
    assert not pair[2].exists()


@pytest.mark.parametrize("width", [3, 6, 9])
def test_unsigned_array_matches_independent_shift_sum(pair, width):
    src, rtl, cert = pair
    module = f"module top(input [3:0] a,input [2:0] b,output [{width-1}:0] y);"
    src.write_text(module + "assign y=a*b;endmodule")
    rtl.write_text(module + "wire [8:0] v=a; assign y=(b[0]?v:0)+(b[1]?v<<1:0)+(b[2]?v<<2:0);endmodule")
    result = run("prove", *pair)
    assert result["status"] == "proved" and result["method"].endswith("Combined_sound"), result
    assert run("check", *pair)["status"] == "proved"
    cert.unlink()
    rtl.write_text(rtl.read_text().replace("v<<2", "v<<1"))
    assert run("prove", *pair)["status"] == "refuted"


def test_signed_multiplication_and_shift(pair):
    src, rtl, _ = pair
    module = "module top(input signed [3:0] a,b,output signed [7:0] y);"
    src.write_text(module + "assign y=(a*b)>>>2;endmodule")
    rtl.write_text(module + "wire signed [7:0] p=b*a;assign y={{2{p[7]}},p[7:2]};endmodule")
    assert run("prove", *pair, direct=True)["status"] == "proved"
    pair[2].unlink()
    rtl.write_text(rtl.read_text().replace("{{2{p[7]}},p[7:2]}", "p>>2"))
    assert run("prove", *pair, direct=True)["status"] == "refuted"


def test_corrupted_algebra_only_and_cli(pair, capsys):
    from netx.cli import main

    src, rtl, cert = pair
    src.write_text("module top(input [3:0] x, output [4:0] y);assign y=x+1;endmodule")
    rtl.write_text(src.read_text())
    args = list(map(str, pair))
    assert main(["tcb", "prove", *args]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["queries"] == 0 and result["method"].endswith("Combined_sound")
    assert main(["tcb", "check", *args]) == 0
    capsys.readouterr()
    data = json.loads(cert.read_bytes())
    data["plan"][-1]["algebra"][1].pop()
    cert.write_text(canonical(data) + "\n")
    assert main(["tcb", "check", *args]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "unknown"


@pytest.mark.parametrize("bits, width", [(4, 3), (4, 8), (4, 10), (32, 64)])
def test_multiplier_against_stock_yosys(tmp_path, bits, width):
    from netx.tcb.frontend import _append, _bits
    from netx.verify.cec import YOSYS
    from netx.verify.rtl_text import ReplayFrontend, lower_text

    source = f"module top(input [{bits-1}:0] a,b, output [{width-1}:0] y);assign y=a*b;endmodule"
    (tmp_path / "design.v").write_text(source)
    b = Budget(15)
    b.run(
        [
            YOSYS,
            "-Q",
            "-q",
            "-p",
            "read_verilog design.v; hierarchy -check -top top; proc; techmap; opt; "
            "aigmap; check -assert; write_aiger -symbols stock.aig",
        ],
        tmp_path,
    )
    ref = parse_aiger(str(tmp_path / "stock.aig"), strict_symbols=True)
    actual = lower_text(source, tmp_path / "mapped.aig", b.remaining(), replay=ReplayFrontend({}, b.run))
    samples = range(16) if bits == 4 else [0, 1, 2**31, 2**32 - 1, 0xA5A5A5A5]
    for graph in (ref, actual):
        inputs = {n: i for i, n in enumerate(_bits(graph.in_words), 1)}
        gates = []
        outputs = _append(graph, inputs, gates)
        for a in samples:
            for v in samples:
                values = [0] * (len(inputs) + 1)
                for name, value in (("a", a), ("b", v)):
                    for i in range(bits):
                        values[inputs[f"{name}[{i}]"]] = (value >> i) & 1

                def bit(lit):
                    return values[lit // 2] ^ (lit & 1)

                for l, r in gates:
                    values.append(bit(l) & bit(r))
                y = sum(bit(outputs[f"y[{i}]"]) << i for i in range(width))
                assert y == (a * v) % (1 << width)
    (tmp_path / "stock.aig").unlink()
    (tmp_path / "mapped.aig").unlink()


def test_false_sat_model_cannot_refute(pair, monkeypatch):
    monkeypatch.setattr("netx.tcb.search.generate", lambda *args: (0, b"v 3 -5 7 0"))
    assert run("prove", *pair, top="gold")["status"] == "unknown"
    assert not pair[2].exists()


def test_primitive_dialect_is_explicit_and_unambiguous(pair):
    original, rtl, proof = pair
    original.write_text("module top(input a,b,output y); AND g(y,a,b);endmodule")
    rtl.write_text("module top(input a,b,output y); assign y=a&b;endmodule")
    result = run("prove", *pair)
    assert result["status"] == "proved" and result["binding"]["normalized_primitives"] == ["AND"]
    proof.unlink()
    custom = "module AND(output y,input a,b); assign y=a|b;endmodule\n"
    original.write_text(custom + original.read_text())
    assert "ambiguous" in run("prove", *pair)["reason"]


def test_replayed_lrat_never_trusts_rewritten_header(pair):
    original, rtl, proof = pair
    assert run("prove", *pair, top="gold", direct=True)["status"] == "proved"
    header, body = proof.read_bytes().split(b"\n", 1)
    rtl.write_text(RTL.replace("b&a", "b|a"))
    data = json.loads(header)
    data["binding"] = run("describe", original, rtl, top="gold")["binding"]
    proof.write_bytes(canonical(data).encode() + b"\n" + body)
    result = run("check", *pair, top="gold")
    assert result["status"] == "unknown" and "netx-check exited" in result["reason"]
