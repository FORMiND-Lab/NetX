"""A declared capability arm preserves old policies and final-file proof rules."""

import asyncio
import hashlib
import itertools
import json
import os
from pathlib import Path
import sys
import time
import pytest
from benchmarks.agent_only import configuration, instructions, audit_trajectory
from benchmarks.bound_mcp import available
from benchmarks.programming_grade import grade_final_rtl
from netx.application.service import Investigation
from netx.domain.identity import digest

SOURCE = """module original(a,b,c,y);input a,b,c;output[1:0]y;
wire x,p,q,r,k;xor(x,a,b);xor(y[0],x,c);and(p,a,b);and(q,a,c);and(r,b,c);
or(y[1],p,q,r);endmodule"""


def investigation(tmp_path):
    case = tmp_path / "input"
    case.mkdir()
    source = case / "top_primitive.v"
    source.write_text(SOURCE)
    app = Investigation(tmp_path / "db")
    opened = app.open({"path": str(source)})
    return case, app, opened["session_id"]


def test_new_policy_adds_only_explicit_arithmetic_and_keeps_target_binding(tmp_path):
    _, app, sid = investigation(tmp_path)
    atomic = available(app, sid, "atomic")
    mixed = available(app, sid, "mixed")
    added = available(app, sid, "arithmetic")
    assert set(added) - set(mixed) == {"recover_arithmetic"}
    assert {n: s for n, s in added.items() if n != "recover_arithmetic"} == mixed
    for operations in (atomic, mixed, added):
        assert not {"recover", "recover_portfolio", "solve", "rectify_all"} & operations.keys()
    assert "recover_arithmetic" not in atomic and "recover_arithmetic" not in mixed
    assert "decomposition" not in atomic["check_artifact"]["schema"]["properties"]
    assert "decomposition" in added["check_artifact"]["schema"]["properties"]
    with pytest.raises(ValueError, match="unknown tool policy"):
        available(app, sid, "undeclared")
    base = configuration(tmp_path, tmp_path / "case", tmp_path / "out", 123.0, {}, "high")
    arm = configuration(
        tmp_path,
        tmp_path / "case",
        tmp_path / "out",
        123.0,
        {},
        "high",
        netx_binding={
            "session_id": sid,
            "policy": "arithmetic",
            "runtime_root": tmp_path / "private",
        },
    )
    assert {k: v for k, v in arm.items() if not k.startswith("mcp_servers.netx.")} == base
    assert arm["mcp_servers.netx.env"]["NETX_EVAL_SESSION"] == sid
    assert arm["mcp_servers.netx.env"]["NETX_EVAL_POLICY"] == "arithmetic"
    assert "recover_arithmetic" in instructions("reverse", 28800, "arithmetic", "hybrid")
    assert "recover_arithmetic" not in instructions("reverse", 28800, "mixed", "hybrid")
    assert instructions("eco2021", 3600, "arithmetic", "hybrid") == instructions(
        "eco2021", 3600, "mixed", "hybrid"
    )


def test_reverse_portfolio_policy_adds_one_workflow_to_arithmetic(tmp_path):
    _, app, sid = investigation(tmp_path)
    old = available(app, sid, "arithmetic")
    current = available(app, sid, "reverse-portfolio")
    assert "recover_portfolio" in current
    assert {k:v for k,v in current.items() if k!="recover_portfolio"} == old
    assert "recover_portfolio" in instructions("reverse", 28800, "reverse-portfolio", "partitioned")
    assert "recover_portfolio" not in instructions("reverse", 28800, "arithmetic", "partitioned")


def test_guided_eco_policy_changes_only_the_functional_eco_catalog(tmp_path):
    from jsonschema import Draft202012Validator

    _, app, reverse_session = investigation(tmp_path)
    assert available(app, reverse_session, "guided-eco") == available(app, reverse_session, "mixed")
    case = Path(__file__).parents[1] / "benchmarks/iccad21/test01"
    eco_session = app.open({"path": str(case/"g1.v"), "task": "eco2021",
                            "old_spec": str(case/"r1.v"), "golden": str(case/"r2.v")})["session_id"]
    mixed = available(app, eco_session, "mixed")
    guided = available(app, eco_session, "guided-eco")
    solve = guided.pop("solve")
    assert guided == mixed
    validator = Draft202012Validator(solve["schema"])
    assert validator.is_valid({"strategy": "guided", "budget_s": 160})
    assert not validator.is_valid({"strategy": "frontier"})
    assert not validator.is_valid({})
    assert not validator.is_valid({"strategy": "guided", "budget_s": 1801})
    assert 'solve(strategy="guided"' in instructions("eco2021", 3600, "guided-eco")
    assert 'solve(strategy="guided"' not in instructions("eco2021", 3600, "mixed")


def test_real_bound_stdio_producer_explicit_export_and_independent_last_file_grade(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    case, app, sid = investigation(tmp_path)
    before = app.ledger.get(sid)[2]
    anonymous = tmp_path / "anonymous"
    work = anonymous / "work"
    work.mkdir(parents=True)
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH=str(Path(__file__).parents[1]),
        NETX_EVAL_WORKSPACE=str(tmp_path / "db"),
        NETX_EVAL_SESSION=sid,
        NETX_EVAL_DEADLINE=str(time.time() + 120),
        NETX_EVAL_POLICY="arithmetic",
        NETX_EVAL_RESPONSE_VIEW="full",
        NETX_EVAL_BATCH_CALLS="1",
        NETX_ARTIFACT_DIRECTORY=str(work),
    )

    def value(result):
        assert not result.isError, str(result.content)
        return result.structuredContent or json.loads(result.content[0].text)

    async def run():
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "benchmarks.bound_mcp"], env=env
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                schemas = value(await client.call_tool("operation_schemas", {}))
                assert "recover_arithmetic" in schemas and "recover" not in schemas
                response = value(
                    await client.call_tool(
                        "invoke",
                        {
                            "operation": "recover_arithmetic",
                            "arguments": {"budget_s": 5},
                            "timeout": 30,
                        },
                    )
                )
                assert response["status"] == "proved", (
                    response.get("reason"),
                    response.get("result"),
                )
                record = value(
                    await client.call_tool(
                        "read_evidence", {"evidence_id": response["evidence_id"]}
                    )
                )
                q = record["result"]
                artifact_sha = q["artifact_proof"]["artifact_sha256"]
                assert not (work / "candidate.v").exists()
                receipt = value(
                    await client.call_tool(
                        "export_artifact",
                        {"evidence_id": record["evidence_id"], "artifact_sha256": artifact_sha},
                    )
                )
                assert receipt["status"] == "observed"
                wrong = await client.call_tool(
                    "export_artifact",
                    {"evidence_id": record["evidence_id"], "artifact_sha256": "0" * 64},
                )
                assert wrong.isError
                return record

    record = asyncio.run(run())
    q = record["result"]
    assert record["arguments"] == {"budget_s": 5}  # No expression or artifact supplied.
    assert digest({k: v for k, v in record.items() if k != "evidence_id"}) == record["evidence_id"]
    artifact = (work / "candidate.v").read_bytes()
    assert artifact == q["candidate_verilog"].encode()
    assert hashlib.sha256(artifact).hexdigest() == q["artifact_proof"]["artifact_sha256"]
    assert q["original_source_sha256"] == hashlib.sha256(SOURCE.encode()).hexdigest()
    assert q["artifact_proof"]["original_bridge"]["status"] == "proved"
    assert app.ledger.get(sid)[2] == before and not before["entries"] and not before["solved"]
    good = tmp_path / "grade-good"
    good.mkdir()
    assert grade_final_rtl(case, anonymous, good, timeout=5)["status"] == "proved"
    (work / "candidate.v").write_text("module top(input a,b,c,output[1:0]y);assign y=0;endmodule")
    bad = tmp_path / "grade-bad"
    bad.mkdir()
    result = grade_final_rtl(case, anonymous, bad, timeout=5)
    assert result["status"] == "refuted"
    assert result["witnesses"]["status"].startswith("ignored-invalid:")


def test_arithmetic_arm_trajectory_still_rejects_unbound_and_foreign_tools(tmp_path):
    rows = [
        {
            "type": "item.completed",
            "item": {"type": "mcp_tool_call", "id": str(i), "server": server, "tool": tool},
        }
        for i, (server, tool) in enumerate(
            [
                ("lab", "run_program"),
                ("netx", "invoke"),
                ("netx", "open_target"),
                ("other", "read_evidence"),
            ]
        )
    ]
    path = tmp_path / "events.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in rows))
    assert audit_trajectory(path, "arithmetic")["policy_violations"] == ["2", "3"]


@pytest.mark.parametrize("spacing", list(itertools.product(["", " "], repeat=3)))
def test_legal_compact_body_declarations_keep_exact_bit_graph_and_yosys_semantics(
    tmp_path, spacing
):
    from netx.circuit.verilog import parse_verilog_netlist
    from netx.circuit.sim import sim_words
    from netx.poly.adders import view_digest
    from netx.verify.rtl_text import lower_text

    source = """module original(a,b,y);input [1:0]a,b;output [2:0]y;wire [1:0]x;
wire c,p,q,r,s;assign x=a;xor(y[0],x[0],b[0]);and(c,x[0],b[0]);
xor(s,x[1],b[1]);xor(y[1],s,c);and(p,x[1],b[1]);and(q,x[1],c);and(r,b[1],c);or(y[2],p,q,r);endmodule"""
    text = source
    for keyword, space in zip(["input", "output", "wire"], spacing):
        text = text.replace(keyword + " [", keyword + space + "[")
    reference = parse_verilog_netlist(source)
    actual = parse_verilog_netlist(text)
    assert view_digest(reference) == view_digest(actual)
    aig = lower_text(text, tmp_path / "actual.aig", 5, "original")
    values = [(a, b) for a in range(4) for b in range(4)]
    inputs = {"a": [a for a, b in values], "b": [b for a, b in values]}
    expected = [a + b for a, b in values]
    assert list(sim_words(actual, inputs)["y"]) == list(sim_words(aig, inputs)["y"]) == expected
    with pytest.raises(ValueError, match="unparsed statement"):
        parse_verilog_netlist("module top(a,y);inputx a;output y;buf(y,a);endmodule")
