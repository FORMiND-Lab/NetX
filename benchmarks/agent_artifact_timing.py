"""Offline timing of an archived final artifact whose independent grade is proved."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path

_ARTIFACTS = {"reverse": "candidate.v", "eco2021": "patch.v"}


def _sha(data):
    return sha256(data).hexdigest()


def _records(path):
    if not path.is_file():
        return
    with path.open() as stream:
        for line in stream:
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                # A killed client can leave the final JSONL record incomplete.
                continue
            if isinstance(record, dict):
                yield record


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _snapshots(trial, data, digest, budget):
    snapshot_name = digest + ".v"
    path = trial / "artifact-snapshots" / snapshot_name
    if not path.is_file() or path.read_bytes() != data:
        return
    for row in _records(trial / "artifact-observations.jsonl"):
        if (
            row.get("schema") != "agent-only-artifact-observation.v2"
            or row.get("status") != "snapshot"
            or row.get("sha256") != digest
            or row.get("bytes") != len(data)
            or row.get("snapshot") != snapshot_name
        ):
            continue
        start, end = (row.get(key) for key in ("capture_started_elapsed_seconds", "capture_completed_elapsed_seconds"))
        if _number(start) and _number(end) and 0 <= start <= end <= budget:
            yield {"method": "post-tool-snapshot", "clock": "case-monotonic", "elapsed_seconds": end}


def _file_read(item, target, data):
    if (
        item.get("type") != "mcp_tool_call"
        or item.get("server") != "lab"
        or item.get("tool") != "read_file"
        or item.get("status") != "completed"
        or item.get("error")
    ):
        return None
    args = item.get("arguments") or {}
    if args.get("path") != target or args.get("offset", 0) != 0:
        return None
    result = item.get("result") or {}
    body = result.get("structured_content")
    if body is None:
        blocks = result.get("content") or []
        if len(blocks) != 1 or blocks[0].get("type") != "text":
            return None
        try:
            body = json.loads(blocks[0]["text"])
        except (KeyError, TypeError, json.JSONDecodeError):
            return None
    if not isinstance(body, dict):
        return None
    text = body.get("text")
    if (
        not isinstance(text, str)
        or body.get("offset") != 0
        or "next_offset" not in body
        or body["next_offset"] is not None
        or body.get("characters") != len(text)
        or text.encode() != data
    ):
        return None
    return _sha(json.dumps(body, sort_keys=True).encode()), args.get("limit", 20000)


def _readbacks(trial, filename, data, budget, env):
    if env.get("AGENT_ONLY_ARTIFACT") != filename:
        return
    try:
        deadline = float(env["AGENT_ONLY_DEADLINE"])
    except (KeyError, TypeError, ValueError):
        return
    if not math.isfinite(deadline):
        return
    started = deadline - budget
    target = f"work/{filename}"
    transcript = trial / "events.jsonl"
    host = trial / "host-stdout.log"
    if host.is_file() and (not transcript.is_file() or host.read_bytes() != transcript.read_bytes()):
        return
    trusted_times = {}
    previous = -math.inf
    for row in _records(trial / "tool-events.jsonl"):
        observed = row.get("timestamp")
        if not _number(observed) or observed < previous:
            return  # The archived wall clock did not run monotonically.
        previous = observed
        args = row.get("arguments") or {}
        if row.get("operation") == "read_file" and args.get("path") == target and args.get("offset") == 0:
            if started <= observed <= deadline:
                key = row.get("result_sha256"), args.get("limit")
                trusted_times.setdefault(key, observed)
    for event in _records(transcript):
        if event.get("type") != "item.completed":
            continue
        item = event.get("item") or {}
        key = _file_read(item, target, data)
        if key in trusted_times:
            yield {
                "method": "whole-file-readback",
                "clock": "recorded-case-wall",
                "elapsed_seconds": trusted_times[key] - started,
                "event_id": item.get("id"),
                "tool_result_sha256": key[0],
            }


def observe_proved_final(trial):
    """Bound availability of the exact final bytes, preserving trial outcome and usage."""
    trial = Path(trial)
    manifest = json.loads((trial / "manifest.json").read_text())
    report = json.loads((trial / "report.json").read_text())
    budget = manifest.get("budget_seconds")
    filename = _ARTIFACTS.get(manifest.get("suite"))
    evaluation = report.get("evaluation") or {}
    if not filename or not _number(budget) or budget <= 0:
        raise ValueError("unsupported suite or invalid case budget")
    if report.get("status") != "proved" or evaluation.get("status") != "proved" or report.get("policy_violations"):
        return None
    artifact = trial / filename
    if not artifact.is_file():
        return None
    data = artifact.read_bytes()
    digest = _sha(data)
    if digest != report.get("artifact_sha256") or digest != evaluation.get("artifact_sha256"):
        raise ValueError("archived artifact bytes disagree with final proof identity")
    env = manifest.get("configuration", {}).get("mcp_servers.lab.env") or {}
    # Prefer monotonic receipts. A readback recovers a wall-clock bound for
    # frozen runs that retained only the trajectory and trusted tool log.
    earliest = min(_snapshots(trial, data, digest, budget), key=lambda row: row["elapsed_seconds"], default=None)
    if earliest is None:
        earliest = min(_readbacks(trial, filename, data, budget, env), key=lambda row: row["elapsed_seconds"], default=None)
    return {
        "case": manifest.get("case"),
        "suite": manifest["suite"],
        "artifact_sha256": digest,
        "case_budget_seconds": budget,
        "workflow_seconds": report.get("seconds"),
        "workflow_within_case_deadline": report.get("within_case_deadline"),
        "usage_complete": report.get("usage_complete"),
        "observed_proved_final_artifact": earliest,
        "scope": "Exact final bytes independently graded after the trial. The receipt bounds availability of these bytes; unread earlier revisions are unobserved.",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", nargs="+", type=Path, help="archived Agent trial directory")
    args = parser.parse_args()
    print(json.dumps([observe_proved_final(trial) for trial in args.trial], indent=2))


if __name__ == "__main__":
    main()
