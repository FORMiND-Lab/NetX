from hashlib import sha256
import json

import pytest

from benchmarks.agent_artifact_timing import observe_proved_final


def _json(path, value):
    path.write_text(json.dumps(value))


def _trial(root):
    data = b"module top_eco(); endmodule\n"
    digest = sha256(data).hexdigest()
    (root / "patch.v").write_bytes(data)
    _json(root / "manifest.json", {
        "suite": "eco2021", "case": "test09", "budget_seconds": 3600,
        "configuration": {"mcp_servers.lab.env": {
            "AGENT_ONLY_ARTIFACT": "patch.v", "AGENT_ONLY_DEADLINE": "13600.0",
        }},
    })
    _json(root / "report.json", {
        "status": "proved", "evaluation": {"status": "proved", "artifact_sha256": digest},
        "artifact_sha256": digest, "seconds": 3600.005,
        "within_case_deadline": False, "usage_complete": False,
    })
    return data, digest


def _read(root, data, timestamp=10059.5, next_offset=None):
    content = {"text": data.decode(), "characters": len(data), "offset": 0, "next_offset": next_offset}
    result = sha256(json.dumps(content, sort_keys=True).encode()).hexdigest()
    event = {
        "type": "item.completed",
        "item": {
            "id": "item_22", "type": "mcp_tool_call", "server": "lab", "tool": "read_file",
            "status": "completed", "arguments": {"path": "work/patch.v"},
            "result": {"content": [{"type": "text", "text": json.dumps(content)}]},
        },
    }
    log = {"operation": "read_file", "arguments": {"path": "work/patch.v", "offset": 0, "limit": 20000},
           "result_sha256": result, "timestamp": timestamp}
    _json(root / "events.jsonl", event)
    _json(root / "tool-events.jsonl", log)


def test_exact_readback_preserves_timeout_and_missing_usage(tmp_path):
    data, _ = _trial(tmp_path)
    _read(tmp_path, data)
    receipt = observe_proved_final(tmp_path)
    assert receipt["observed_proved_final_artifact"]["elapsed_seconds"] == 59.5
    assert receipt["observed_proved_final_artifact"]["clock"] == "recorded-case-wall"
    assert receipt["workflow_seconds"] == 3600.005
    assert not receipt["workflow_within_case_deadline"] and not receipt["usage_complete"]


@pytest.mark.parametrize("error", ["wrong-bytes", "truncated", "late", "tool-log", "host-log", "clock-rollback"])
def test_readback_rejects_unbound_or_out_of_deadline_reports(tmp_path, error):
    data, _ = _trial(tmp_path)
    _read(tmp_path, b"other" if error == "wrong-bytes" else data,
          timestamp=13600.5 if error == "late" else 10059.5,
          next_offset=10 if error == "truncated" else None)
    if error == "tool-log":
        (tmp_path / "tool-events.jsonl").unlink()
    if error == "host-log":
        (tmp_path / "host-stdout.log").write_text("different transcript")
    if error == "clock-rollback":
        log = tmp_path / "tool-events.jsonl"
        log.write_text(log.read_text() + "\n" + json.dumps({"timestamp": 10056.0}))
    result = observe_proved_final(tmp_path)
    assert result["observed_proved_final_artifact"] is None


def test_monotonic_snapshot_requires_completion_of_exact_saved_bytes(tmp_path):
    data, digest = _trial(tmp_path)
    directory = tmp_path / "artifact-snapshots"
    directory.mkdir()
    snapshot = digest + ".v"
    (directory / snapshot).write_bytes(data)
    observations = tmp_path / "artifact-observations.jsonl"
    base = {"schema": "agent-only-artifact-observation.v2", "status": "snapshot",
            "sha256": digest, "bytes": len(data), "snapshot": snapshot}
    near_deadline = dict(base, capture_started_elapsed_seconds=3599, capture_completed_elapsed_seconds=3601)
    valid = dict(base, capture_started_elapsed_seconds=71, capture_completed_elapsed_seconds=77)
    observations.write_text(json.dumps(near_deadline) + "\n" + json.dumps(valid) + "\n")
    assert observe_proved_final(tmp_path)["observed_proved_final_artifact"] == {
        "method": "post-tool-snapshot", "clock": "case-monotonic", "elapsed_seconds": 77,
    }
    (directory / snapshot).write_bytes(b"wrong")
    assert observe_proved_final(tmp_path)["observed_proved_final_artifact"] is None


def test_grade_and_artifact_digest_disagreement_cannot_produce_receipt(tmp_path):
    data, _ = _trial(tmp_path)
    _read(tmp_path, data)
    (tmp_path / "patch.v").write_bytes(b"changed")
    with pytest.raises(ValueError, match="final proof identity"):
        observe_proved_final(tmp_path)
