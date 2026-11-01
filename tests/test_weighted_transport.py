"""Exact weighted proofs share the application, CLI/MCP and artifact bindings."""

import asyncio
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import pytest
from jsonschema import ValidationError
from netx.application.service import Investigation
from netx.api.session import Session
from netx.circuit.verilog import parse_verilog_netlist
from netx.domain.identity import digest
from netx.poly.adders import recover_polynomials
from netx.poly.poly import Poly
from netx.providers.arithmetic import recover_arithmetic

SOURCE = "module original(a,b,y);input a,b;output[1:0]y;xor(y[0],a,b);buf(y[1],a);endmodule"
CANDIDATE = "module top(input a,b,output[1:0]y);assign y=3*a+b-2*a*b;endmodule"
sha = lambda s: hashlib.sha256(s.encode()).hexdigest()


@pytest.mark.parametrize("transport", ["application", "cli", "mcp"])
def test_actual_source_capacity_proof_and_exact_export_in_each_real_transport(tmp_path, transport):
    p = tmp_path / "original.v"
    p.write_text(SOURCE)
    app = Investigation(tmp_path / "db")
    sid = app.open({"path": str(p)})["session_id"]
    before = app.ledger.get(sid)[2]
    args = {"verilog": CANDIDATE, "max_terms": 3, "budget_s": 8, "polynomial_backend": "weighted"}

    def call(operation, arguments):
        return app.call(
            {"session_id": sid, "operation": operation, "arguments": arguments, "timeout": 20}
        )

    sparse = call("recover_arithmetic", dict(args, polynomial_backend="sparse"))
    assert sparse["status"] == "unknown"
    if transport == "application":
        answer = call("recover_arithmetic", args)
    elif transport == "cli":
        command = [
            sys.executable,
            "-m",
            "netx.cli",
            "--workspace",
            str(app.ledger.root),
            "call",
            sid,
            "recover_arithmetic",
            "--args",
            json.dumps(args),
            "--timeout",
            "20",
        ]
        answer = json.loads(
            subprocess.run(command, capture_output=True, text=True, check=True, timeout=30).stdout
        )
    else:
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client

        async def run():
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "netx.server.mcp"],
                env=dict(
                    os.environ,
                    NETX_WORKSPACE=str(app.ledger.root),
                    PYTHONPATH=str(Path(__file__).parents[1]),
                ),
            )

            def value(r):
                assert not r.isError
                return r.structuredContent or json.loads(r.content[0].text)

            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    catalog = value(await client.call_tool("operations", {"session_id": sid}))
                    for op in ["recover_arithmetic", "check_artifact"]:
                        assert catalog[op]["schema"]["properties"]["polynomial_backend"][
                            "enum"
                        ] == ["sparse", "weighted"]
                    return value(
                        await client.call_tool(
                            "invoke",
                            {
                                "session_id": sid,
                                "operation": "recover_arithmetic",
                                "arguments": args,
                                "timeout": 20.0,
                            },
                        )
                    )

        answer = asyncio.run(run())
    record = app.ledger.evidence(answer["evidence_id"])
    q = record["result"]
    proof = q["artifact_proof"]
    assert record["status"] == q["artifact_status"] == proof["status"] == "proved"
    assert digest({k: v for k, v in record.items() if k != "evidence_id"}) == record["evidence_id"]
    assert q["polynomial_backend"] == proof["source_recovery"]["polynomial_backend"] == "weighted"
    assert q["candidate_verilog"] == CANDIDATE and not q["staged"]
    assert proof["artifact_sha256"] == sha(CANDIDATE) and q["original_source_sha256"] == sha(SOURCE)
    assert proof["original_bridge"]["status"] == "proved"
    assert (
        proof["source_recovery"]["outputs"][0]["representation"]
        == "precision-aware modular weighted moment DAG"
    )
    assert app.ledger.get(sid)[2] == before
    out = tmp_path / "export"
    out.mkdir()
    receipt = app.export_artifact(sid, record["evidence_id"], sha(CANDIDATE), out)
    assert receipt["source_status"] == "proved" and not receipt["proof_admission"]
    assert (out / "candidate.v").read_text() == CANDIDATE
    checked = call(
        "check_artifact", {"verilog": CANDIDATE, "polynomial_backend": "weighted", "abc_timeout": 5}
    )
    cq = app.ledger.evidence(checked["evidence_id"])["result"]
    assert checked["status"] == "proved" and cq["artifact_proof"]["artifact_sha256"] == sha(
        CANDIDATE
    )
    assert cq["artifact_proof"]["source_recovery"]["polynomial_backend"] == "weighted"
    wrong = call(
        "recover_arithmetic",
        dict(args, verilog="module top(input a,b,output[1:0]y);assign y=0;endmodule"),
    )
    assert wrong["status"] == "unknown" and app.ledger.get(sid)[2] == before
    with pytest.raises(ValidationError):
        call("recover_arithmetic", dict(args, polynomial_backend="approximate"))


def test_weighted_facts_are_fresh_for_independent_cut_and_ignore_restored_assertions(tmp_path):
    text = "module original(a,b,y);input a,b;output y;and(y,a,b);endmodule"
    p = tmp_path / "original.v"
    p.write_text(text)
    s = Session(str(p))
    s.base = parse_verilog_netlist(text.replace("and(y,a,b)", "or(y,a,b)"))
    s.entries["fake"] = {"bits": [0], "status": "verified", "expr": "a"}
    before = copy.deepcopy(s.entries)
    q = recover_arithmetic(s, polynomial_backend="weighted", budget_s=8)
    assert q["status"] == "proved" and s.entries == before and not s.solved
    n = parse_verilog_netlist(text)
    target = n.out_words[0].bits[0]
    from netx.circuit.netlist import Word

    cut = n.cut(n.out_words, [Word("free", [target], True)])
    a, ap = recover_polynomials(n, deadline=time.monotonic() + 5, max_queries=0, backend="weighted")
    b, bp = recover_polynomials(
        cut, deadline=time.monotonic() + 5, max_queries=0, backend="weighted"
    )
    assert ap["view_digest"] != bp["view_digest"] and a["y"] != b["y"]
    assert b["y"] == Poly.word([target], mod_bits=1)
