"""Behavioral checks for shared old sources, arbitrary cut counts and admission."""

import asyncio
import copy
import hashlib
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from jsonschema import ValidationError
from netx.application.service import Investigation
from netx.application.artifacts import improvement_input
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.identity import digest
from netx.domain.patch_cost import eco_patch_cost
from netx.eco.iccad21 import Case2021
from netx.eco.constant_repair import _values
from netx.eco import source_sharing as engine
from netx.providers.eco_proof import prove
from netx.sat.engine import Cnf, SatSolver

sha = lambda text: hashlib.sha256(text.encode()).hexdigest()


def many(root, n=16):
    root.mkdir(exist_ok=True)
    pins = [f"a{i}" for i in range(n)]
    outs = [f"y{i}" for i in range(n)]
    head = (
        "module top("
        + ",".join(pins + outs)
        + ");input "
        + ",".join(pins)
        + ";output "
        + ",".join(outs)
        + ";"
    )
    old = head + "".join(f"buf({y},{a});" for a, y in zip(pins, outs)) + "endmodule"
    new = head + "".join(f"buf({y},1'b1);" for y in outs) + "endmodule"
    for name, text in [("g1.v", old), ("r1.v", old), ("r2.v", new)]:
        (root / name).write_text(text)
    patch = (
        "module top_eco("
        + ",".join(outs + ["a0"])
        + ");output "
        + ",".join(outs)
        + ";input a0;wire n;xor(n,a0,a0);not(y0,n);"
        + "".join(f"buf({y},y0);" for y in outs[1:])
        + "endmodule"
    )
    assert eco_patch_cost(patch)["cost"] == 2
    return Case2021(str(root)), patch


def test_sixteen_independent_outputs_need_more_than_eight_joint_cuts_at_constant_cost_one(tmp_path):
    case, text = many(tmp_path)
    limited = engine.search(case, max_cost=1, max_targets=8, budget_s=5)
    assert limited["status"] == "unknown" and not limited["ok"] and "patch_verilog" not in limited
    q = engine.propose(case, text, max_cost=1, budget_s=8)
    assert q["ok"] and q["status"] == "candidate" and q["max_targets"] is None
    candidate = q["candidates"][0]
    assert candidate["cost"] == 1 and len(candidate["repairs"]) >= 16
    assert candidate["max_targets"] is None and candidate["target_pool_size"] == 32
    p = prove(case, candidate["patch_verilog"], 5)
    assert p["status"] == p["raw_source"]["status"] == "proved"
    assert p["raw_source"]["artifact_sha256"] == sha(candidate["patch_verilog"])
    assert q["phases"][0]["mode"] == "incumbent-imports"


@pytest.mark.parametrize("first_value", [0, 1])
def test_mixed_constants_share_one_source_with_both_root_polarities(tmp_path, first_value):
    case, _ = many(tmp_path, n=10)
    text = (tmp_path / "r2.v").read_text()
    for i in range(10):
        text = text.replace(f"buf(y{i},1'b1);", f"buf(y{i},1'b{(i + first_value) % 2});")
    (tmp_path / "r2.v").write_text(text)
    case = Case2021(str(tmp_path))
    q = engine.search(case, max_cost=1, support_bits=[], budget_s=8)
    assert q["ok"] and q["cost"] == 1
    candidate = q["patch_verilog"]
    audit = eco_patch_cost(candidate)
    assert audit["constant_count"] == 1 and audit["cost"] == 1
    assert len(q["repairs"]) >= 10
    proof = prove(case, candidate, 5)
    assert proof["status"] == proof["raw_source"]["status"] == "proved"
    assert proof["raw_source"]["artifact_sha256"] == sha(candidate)


@pytest.mark.parametrize("first_value", [0, 1])
def test_shared_constant_escaped_names_read_new_root_and_keep_old_import(first_value):
    text = "module top(a,y,z,w);input a;output y,z,w;buf(y,a);buf(z,a);buf(w,a);endmodule"
    a = parse_verilog_netlist(text)
    ids = {v: k for k, v in a.net_names.items()}
    # Exercise legal Verilog escaping without changing the graph IDs.
    a.net_names[ids["y"]] = "\\root.with.dot"
    a.net_names[ids["z"]] = "\\opposite.with.dot"
    chosen = [
        {"target": ids[n], "kind": "const", "inputs": [], "inverted": [], "value": v}
        for n, v in [("y", first_value), ("z", 1 - first_value)]
    ]
    chosen.append({"target": ids["w"], "kind": "buf", "inputs": [ids["y"]], "inverted": [False]})
    patch, composed, cost = engine._shared_patch(a, chosen)
    assert cost == 2 and eco_patch_cost(patch)["constant_count"] == 1
    assert [w.name for w in parse_verilog_netlist(patch).in_words] == ["root.with.dot_in"]
    for value in [0, 1]:
        assert _values(composed, {"a": value}) == {
            "y": [first_value],
            "z": [1 - first_value],
            "w": [value],
        }


FIXTURES = [
    (
        "module top(a,y);input a;output y;wire t,u;buf(t,a);buf(u,t);buf(y,u);endmodule",
        ["a", "t", "u"],
    ),
    (
        "module top(a,b,y);input a,b;output y;wire t;and(t,a,b);xor(y,t,a);endmodule",
        ["a", "t", "y"],
    ),
    ("module top(a,b,y,z);input a,b;output y,z;buf(y,a);buf(z,b);endmodule", ["a", "b", "y"]),
]


@pytest.mark.parametrize("text,names", FIXTURES)
@pytest.mark.parametrize("target_limit", [None, 1])
def test_all_finite_programs_match_materialized_dag_and_exhaustive_patched_behavior(
    text, names, target_limit
):
    a = parse_verilog_netlist(text)
    ids = {v: k for k, v in a.net_names.items()}
    targets = [ids[n] for n in names]
    known = sorted(set(a.pis) | set(a.driver_map()))
    cnf = Cnf()
    p = engine._selectors(cnf, a, known, targets, 2, target_limit, None)
    pi = {n: cnf.new_var() for n in a.pis}
    actual = engine._encode(cnf, p, pi, a, known, targets)
    solver = SatSolver(cnf)
    options = (
        [None]
        + [{"kind": "const", "inputs": [], "inverted": [], "value": v} for v in [0, 1]]
        + [{"kind": k, "inputs": [n], "inverted": [False]} for n in known for k in ["buf", "not"]]
    )
    checked = 0
    for ops in itertools.product(options, repeat=len(targets)):
        support = sorted({n for o in ops if o for n in o["inputs"]})
        constants = {o["value"] for o in ops if o and o["kind"] == "const"}
        if len(support) + bool(constants) > 2:
            continue
        mask = {v: False for v in p["choices"]}
        for j, n in enumerate(support):
            mask[p["slots"][j][known.index(n)]] = True
        chosen = []
        for t, o in zip(targets, ops):
            if o is None:
                continue
            o = dict(o, target=t)
            chosen.append(o)
            label = (
                o["value"]
                if o["kind"] == "const"
                else 2 + 2 * support.index(o["inputs"][0]) + int(o["kind"] == "not")
            )
            mask[p["labels"][t][label]] = True
        pins = [v if mask[v] else -v for v in p["choices"]]
        try:
            composed = engine._shared_patch(a, chosen)[1] if chosen else a
            expected = target_limit is None or len(chosen) <= target_limit
        except ValueError as e:
            if "cyclic" not in str(e):
                raise
            expected = False
        assert solver.solve(pins) is expected, chosen
        if expected:
            for values in itertools.product([0, 1], repeat=len(a.in_words)):
                inputs = dict(zip([w.name for w in a.in_words], values))
                assignment = pins + [
                    pi[w.bits[0]] if inputs[w.name] else -pi[w.bits[0]] for w in a.in_words
                ]
                expected_outputs = _values(composed, inputs)
                assert solver.solve(assignment) is True
                for w in a.out_words:
                    for i, n in enumerate(w.bits):
                        bit = bool((expected_outputs[w.name][0] >> i) & 1)
                        assert (
                            solver.solve(assignment + [-actual[n] if bit else actual[n]]) is False
                        )
        checked += 1
    assert checked == 851


@pytest.mark.parametrize("transport", ["application", "cli", "mcp"])
def test_real_transports_keep_staging_and_require_actual_source_proof_and_explicit_export(
    tmp_path, transport
):
    case, text = many(tmp_path / "case")
    app = Investigation(tmp_path / "db")
    sid = app.open(
        {
            "task": "eco2021",
            "path": str(tmp_path / "case/g1.v"),
            "old_spec": str(tmp_path / "case/r1.v"),
            "golden": str(tmp_path / "case/r2.v"),
        }
    )["session_id"]

    def call(op, args):
        return app.call({"session_id": sid, "operation": op, "arguments": args, "timeout": 25})

    assert call("propose_patch", {"verilog": text})["status"] == "candidate"
    baseline = call("combine", {"abc_timeout": 5})
    assert baseline["status"] == "proved"
    before = app.ledger.get(sid)[2]
    prior = app.ledger.evidence(baseline["evidence_id"])
    original = prior["result"]["patch_v"]
    assert eco_patch_cost(original)["cost"] == 2
    args = {
        "evidence_id": prior["evidence_id"],
        "artifact_sha256": sha(original),
        "source_sharing": True,
        "sharing_pool_cap": 64,
        "budget_s": 12.0,
        "abc_timeout": 3.0,
        "max_targets": 1,
        "local_resubstitution": False,
    }
    if transport == "application":
        result = call("improve_patch", args)
    elif transport == "cli":
        command = [
            sys.executable,
            "-m",
            "netx.cli",
            "--workspace",
            str(app.ledger.root),
            "call",
            sid,
            "improve_patch",
            "--args",
            json.dumps(args),
            "--timeout",
            "25",
        ]
        result = json.loads(
            subprocess.run(command, capture_output=True, text=True, check=True, timeout=30).stdout
        )
    else:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def go():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "netx.server.mcp"],
                env=dict(
                    os.environ,
                    NETX_WORKSPACE=str(app.ledger.root),
                    PYTHONPATH=str(Path(__file__).parents[1]),
                ),
            )

            def val(r):
                assert not r.isError
                return r.structuredContent or json.loads(r.content[0].text)

            async with stdio_client(params) as (reader, writer):
                async with ClientSession(reader, writer) as client:
                    await client.initialize()
                    spec = val(await client.call_tool("operations", {"session_id": sid}))[
                        "improve_patch"
                    ]["schema"]
                    assert spec["properties"]["source_sharing"] == {"type": "boolean"}
                    assert spec["properties"]["sharing_pool_cap"]["maximum"] == 512
                    return val(
                        await client.call_tool(
                            "invoke",
                            {
                                "session_id": sid,
                                "operation": "improve_patch",
                                "arguments": args,
                                "timeout": 25.0,
                            },
                        )
                    )

        result = asyncio.run(go())
    record = app.ledger.evidence(result["evidence_id"])
    q = record["result"]
    assert result["status"] == "proved"
    assert (
        q["improvement"]["selected_cost"] == 1
        and q["improvement"]["selected_source"] == "incumbent-sharing"
    )
    assert len(parse_verilog_netlist(q["patch_v"]).out_words) >= 16
    assert (
        q["improvement"]["source_sharing"]["requested"]
        and q["improvement"]["attempts"][0]["search"]["max_targets"] is None
    )
    assert (
        q["artifact_application"]["status"]
        == q["artifact_application"]["raw_source"]["status"]
        == "proved"
    )
    assert (
        q["artifact_application"]["raw_source"]["artifact_sha256"] == sha(q["patch_v"])
        and q["proof_reuse"] is None
    )
    assert digest({k: v for k, v in record.items() if k != "evidence_id"}) == record["evidence_id"]
    assert app.ledger.get(sid)[2] == before and app.ledger.evidence(prior["evidence_id"]) == prior
    out = tmp_path / "export"
    out.mkdir()
    receipt = app.export_artifact(sid, record["evidence_id"], sha(q["patch_v"]), out)
    assert (
        receipt["status"] == "observed"
        and not receipt["proof_admission"]
        and (out / "patch.v").read_text() == q["patch_v"]
    )
    with pytest.raises(ValueError):
        app.export_artifact(sid, record["evidence_id"], "0" * 64, out)
    for option in [{"source_sharing": 1}, {"sharing_pool_cap": 0}, {"sharing_pool_cap": 513}]:
        with pytest.raises((ValueError, ValidationError)):
            call("improve_patch", dict(args, **option))


@pytest.mark.parametrize("fault", ["timeout", "wrong-artifact", "forged-source"])
def test_source_sharing_never_admits_programmed_claims_or_loses_baseline(
    tmp_path, monkeypatch, fault
):
    from netx.providers.patch_improvement import improve
    import netx.providers.patch_improvement as provider

    case, text = many(tmp_path)
    proof = prove(case, text, 5)
    assert proof["status"] == "proved"
    baseline = {
        "patch_v": text,
        "artifact_application": proof,
        "source_evidence_id": "fixture",
        "source_revision": 1,
        "artifact_sha256": sha(text),
    }
    wrong = "module top_eco(y0);output y0;buf(y0,1'b0);endmodule"
    modes = []

    def runner(settings, seconds):
        modes.append(settings.get("strategy", "automatic"))
        assert settings["max_cost"] == 1
        if fault == "timeout":
            return {"timeout": True, "reason": "owned search phase deadline"}
        return {
            "result": {
                "ok": True,
                "status": "proved",
                "candidates": [{"patch_verilog": wrong, "cost": 0}],
            }
        }

    if fault == "forged-source":
        fake = copy.deepcopy(proof)
        fake["artifact_sha256"] = sha(wrong)
        fake["raw_source"]["artifact_sha256"] = sha(wrong)
        fake["raw_source"]["source_sha256"]["g1.v"] = "0" * 64
        monkeypatch.setattr(provider, "prove", lambda *args: fake)
    q = improve(
        tmp_path,
        baseline,
        runner,
        source_sharing=True,
        local_resubstitution=False,
        budget_s=5,
        abc_timeout=2,
    )
    assert modes[0] == "incumbent-sharing" and q["status"] == "proved" and q["patch_v"] == text
    assert (
        q["artifact_application"] == proof
        and q["proof_reuse"]["evidence_id"] == "fixture"
        and not q["improvement"]["improved"]
    )


def test_empty_support_and_no_primary_inputs_can_repair_shared_constant(tmp_path):
    for n, t in [
        ("g1.v", "module top(y);output y;buf(y,1'b0);endmodule"),
        ("r1.v", "module top(y);output y;buf(y,1'b0);endmodule"),
        ("r2.v", "module top(y);output y;buf(y,1'b1);endmodule"),
    ]:
        (tmp_path / n).write_text(t)
    case = Case2021(str(tmp_path))
    q = engine.search(case, max_cost=1, support_bits=[], budget_s=3)
    assert q["ok"] and q["cost"] == 1 and q["support_pool_size"] == 0
    assert prove(case, q["patch_verilog"], 3)["raw_source"]["status"] == "proved"


@pytest.mark.parametrize(
    "options",
    [
        {"max_cost": True},
        {"max_cost": 3},
        {"max_targets": True},
        {"max_targets": 0},
        {"max_targets": 513},
        {"pool_cap": 0},
        {"pool_cap": 513},
        {"max_iterations": 257},
        {"budget_s": float("nan")},
        {"support_bits": [True]},
        {"support_bits": [9999]},
        {"support_bits": [0, 0]},
    ],
)
def test_invalid_search_bounds_fail_closed(tmp_path, options):
    case, _ = many(tmp_path, 2)
    with pytest.raises(ValueError):
        engine.search(case, **options)
