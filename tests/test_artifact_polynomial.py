"""Provided-text verification: fresh source, exact actual artifact, owned budget."""

import asyncio
import copy
import hashlib
import json
import os
import subprocess
import sys
import time
import pytest
from netx.api.session import Session
from netx.application.service import Investigation
from netx.domain.identity import digest
from netx.providers import arithmetic, rtl_artifact
from netx.verify import polynomial_rtl

SOURCE = """module original(a,b,c,y,z);input a,b,c;output [1:0] y;output z;
wire x,p,q,r,k;xor(x,a,b);xor(y[0],x,c);and(p,a,b);and(q,a,c);and(r,b,c);
or(k,p,q,r);buf(y[1],k);and(z,a,b);endmodule"""
CANDIDATE = "module top(input a,b,c,output[1:0]y,output z);assign y=a+b+c;assign z=a*b;endmodule"


def target(tmp_path):
    p = tmp_path / "source.v"
    p.write_text(SOURCE)
    return p, Session(str(p))


def test_default_check_verifies_exact_text_without_extracting_or_flat_miter(tmp_path, monkeypatch):
    p, s = target(tmp_path)
    before = copy.deepcopy((s.entries, s.solved))

    def forbidden(*a, **k):
        raise AssertionError("provided-text verification attempted answer extraction/legacy miter")

    monkeypatch.setattr(arithmetic, "_extract", forbidden)
    monkeypatch.setattr(rtl_artifact, "verify_hybrid_public", forbidden)
    q = rtl_artifact.check_artifact(s, CANDIDATE, {"y": "0"}, abc_timeout=5)
    assert q["status"] == q["artifact_status"] == "proved" and q["witnesses_used"] is False
    assert q["artifact_proof"]["method"] == "source-certified-adder-polynomial"
    assert q["outputs_total"] == q["proved_outputs"] == 2
    assert q["artifact_proof"]["original_bridge"]["status"] == "proved"
    assert q["artifact_proof"]["artifact_sha256"] == hashlib.sha256(CANDIDATE.encode()).hexdigest()
    assert q["candidate_verilog"] == CANDIDATE and "verification_hints" not in q
    assert q["original_source_sha256"] == hashlib.sha256(p.read_bytes()).hexdigest()
    assert before == (s.entries, s.solved)


def test_wrong_artifact_has_real_fallback_and_never_fake_polynomial_cex(tmp_path):
    _, s = target(tmp_path)
    wrong = CANDIDATE.replace("a+b+c", "a+b+c+1")
    q = rtl_artifact.check_artifact(s, wrong, abc_timeout=5)
    assert q["status"] == "refuted"
    a = q["artifact_proof"]["arithmetic_attempt"]
    assert a["status"] == "unknown" and "counterexample" not in a
    assert not q["quality_accepted"]
    assert (
        rtl_artifact.check_artifact(
            s, CANDIDATE.replace("output z", "output[1:0]z"), abc_timeout=5
        )["status"]
        == "refuted"
    )


def test_unsupported_actual_shape_is_rejected_before_source_recovery(tmp_path, monkeypatch):
    _, s = target(tmp_path)

    def forbidden(*a, **k):
        raise AssertionError("unsupported actual artifact triggered source polynomial search")

    monkeypatch.setattr(arithmetic, "recover_polynomials", forbidden)
    unsupported = CANDIDATE.replace("a+b+c", "a^b^c")
    q = arithmetic.recover_arithmetic(s, verilog=unsupported, budget_s=5)
    assert q["status"] == "unknown" and "unsupported RTL cell" in q["reason"]
    assert "source_recovery" not in q["artifact_proof"]


def test_restricted_legal_domain_is_not_used_to_forge_universal_polynomial_proof(tmp_path):
    p = tmp_path / "identity.v"
    p.write_text("module original(a,y);input a;output y;buf(y,a);endmodule")
    s = Session(str(p))
    s.legal = {"a": [0]}
    q = rtl_artifact.check_artifact(
        s, "module top(input a,output y);assign y=0;endmodule", abc_timeout=5
    )
    assert q["status"] == "proved" and q["legal_domain"] == {"a": [0]}
    assert q["artifact_proof"]["arithmetic_attempt"]["status"] == "unknown"
    assert q["artifact_proof"]["method"] == "public-hybrid-output-certificates"


def test_zero_budget_skips_only_arithmetic_backend(tmp_path, monkeypatch):
    _, s = target(tmp_path)

    def forbidden(*a, **k):
        raise AssertionError("disabled arithmetic backend ran")

    monkeypatch.setattr(arithmetic, "recover_arithmetic", forbidden)
    q = rtl_artifact.check_artifact(s, CANDIDATE, arithmetic_timeout=0, abc_timeout=5)
    assert q["status"] == "proved"
    assert q["artifact_proof"]["arithmetic_attempt"]["status"] == "skipped"


@pytest.mark.parametrize("budget", [True, -1, float("nan"), float("inf"), 1801, "5"])
def test_invalid_artifact_arithmetic_budgets_rejected(tmp_path, budget):
    _, s = target(tmp_path)
    with pytest.raises(ValueError):
        rtl_artifact.check_artifact(s, CANDIDATE, arithmetic_timeout=budget)


def test_source_changed_during_global_proof_and_expired_owner_are_unknown(tmp_path, monkeypatch):
    p, s = target(tmp_path)
    real = arithmetic.recover_arithmetic

    def changed(*a, **k):
        q = real(*a, **k)
        p.write_text(SOURCE + "\n// changed source bytes")
        return q

    monkeypatch.setattr(arithmetic, "recover_arithmetic", changed)
    q = rtl_artifact.check_artifact(s, CANDIDATE, abc_timeout=5)
    assert q["status"] == "unknown" and "source changed" in q["reason"]
    assert q["quality_accepted"] is False

    def forbidden(*a, **k):
        raise AssertionError("expired owner started a proof backend")

    monkeypatch.setattr(arithmetic, "recover_arithmetic", forbidden)
    q = rtl_artifact.check_artifact(s, CANDIDATE, deadline_monotonic=time.monotonic() - 1)
    assert q["status"] == "unknown" and "owned artifact operation deadline" in q["reason"]


def test_literal_escaped_scalar_source_port_uses_independent_public_boundary(tmp_path):
    p = tmp_path / "escaped.v"
    p.write_text("module original(\\a[0] ,b,y);input \\a[0] ,b;output y;and(y,\\a[0] ,b);endmodule")
    text = "module top(input \\a[0] ,input b,output y);assign y=\\a[0] *b;endmodule"
    q = rtl_artifact.check_artifact(Session(str(p)), text, abc_timeout=5)
    assert q["status"] == "proved", q.get("reason")
    assert q["artifact_proof"]["original_bridge"]["status"] == "proved"
    assert any(
        p["original"] == "a[0]" and p["width"] == 1
        for p in q["artifact_proof"]["original_public_port_binding"]
    )


def test_actual_cli_mcp_budget_schema_evidence_and_export_are_shared(tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    p, s = target(tmp_path)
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
    assert schemas["check_artifact"]["schema"]["properties"]["arithmetic_timeout"]["minimum"] == 0
    assert "deadline_monotonic" not in schemas["check_artifact"]["schema"]["properties"]
    first = cli(
        "call",
        sid,
        "check_artifact",
        "--args",
        json.dumps({"verilog": CANDIDATE, "abc_timeout": 5, "arithmetic_timeout": 5}),
        "--timeout",
        "20",
    )
    assert first["status"] == "proved"
    app = Investigation(db)
    before = app.ledger.get(sid)[2]

    def value(r):
        assert not r.isError, str(r.content)
        return r.structuredContent or json.loads(r.content[0].text)

    async def run():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "netx.server.mcp"],
            env=dict(env, NETX_WORKSPACE=str(db)),
        )
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as c:
                await c.initialize()
                r = value(
                    await c.call_tool(
                        "invoke",
                        {
                            "session_id": sid,
                            "operation": "check_artifact",
                            "arguments": {
                                "verilog": CANDIDATE,
                                "abc_timeout": 5,
                                "arithmetic_timeout": 5,
                            },
                            "timeout": 20,
                        },
                    )
                )
                return value(
                    await c.call_tool("inspect_evidence", {"evidence_id": r["evidence_id"]})
                )

    record = asyncio.run(run())
    q = record["result"]
    assert record["status"] == "proved"
    assert digest({k: v for k, v in record.items() if k != "evidence_id"}) == record["evidence_id"]
    h = hashlib.sha256(CANDIDATE.encode()).hexdigest()
    (tmp_path / "export").mkdir()
    receipt = app.export_artifact(sid, record["evidence_id"], h, tmp_path / "export")
    assert (
        receipt["status"] == "observed"
        and (tmp_path / "export/candidate.v").read_text() == CANDIDATE
    )
    assert app.ledger.get(sid)[2] == before and not before["entries"] and not before["solved"]
    timeout = app.call(
        {
            "session_id": sid,
            "operation": "check_artifact",
            "arguments": {"verilog": CANDIDATE, "arithmetic_timeout": 1800},
            "timeout": 0.001,
        }
    )
    assert timeout["status"] == "unknown" and app.ledger.get(sid)[2] == before
