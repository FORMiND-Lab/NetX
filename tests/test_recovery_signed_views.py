"""Recovered output views must not become primary-input interpretations."""
import hashlib
import pytest
from netx.api.session import Session
from netx.expr import ast
from netx.flow.wolfex import FlowResult, POResult
from netx.providers.recovery import recover


@pytest.mark.parametrize("flow", ["wolfex", "netx"])
@pytest.mark.parametrize("signed_input", [True, False])
def test_signed_output_reuse_preserves_input_semantics(tmp_path, monkeypatch, flow, signed_input):
    # Three-bit signed (a - 1), with a interpreted as a two-bit signed input.
    source = tmp_path / "signed.v"
    source.write_text("""module top(a,delta,negative);
input [1:0] a; output [2:0] delta; output negative;
not n(delta[0],a[0]); xnor x(delta[1],a[0],a[1]);
or o(delta[2],delta[0],a[1]); buf b(negative,delta[2]);
endmodule""")
    if flow == "wolfex":
        from netx.flow.wolfex import WolfexFlow as Engine
    else:
        from netx.flow.netxflow import NetxFlow as Engine

    def proposed(engine):
        engine.signed_words = {"delta"} | ({"a"} if signed_input else set())
        return FlowResult("signed", [
            POResult("delta", ast.Sub(ast.Var("a"), ast.Const(1)), "fixture", "verified", signed=True),
            POResult("negative", ast.Cmp("<", ast.Var("delta"), ast.Const(0)), "fixture", "verified"),
        ])

    # Only candidate generation is controlled. Original and emitted circuits
    # still pass through real exhaustive/CEC validation and RTL synthesis.
    monkeypatch.setattr(Engine, "run", proposed)
    result = recover(Session(str(source)), flow=flow, abc_timeout=5, egraph=False)
    if not signed_input:
        assert result["status"] != "proved"
        assert any(p["status"] == "refuted" for p in result["outputs"])
        return
    assert result["status"] == result["artifact_status"] == "proved", result
    proof = result["artifact_proof"]
    assert proof["artifact_sha256"] == hashlib.sha256(result["candidate_verilog"].encode()).hexdigest()
    assert {p["po"] for p in proof["outputs"]} == {"delta", "negative"}
    assert all(p["status"] == "proved" and p["signed_inputs"] == ["a"] for p in proof["outputs"])
