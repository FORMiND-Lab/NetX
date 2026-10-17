"""Evaluator-side check of recovered RTL against the hidden reference RTL.

Recovery never sees ``evaluator/reference.v``; this check exists only for
dataset construction and for comparing model candidates. Both sides are
word-level RTL, so a bit-vector SMT engine shares identical operators instead
of comparing bit-blasted circuits. Equality to the reference implies equality
to the anonymous netlist only when the reference itself was proven equal to
that netlist (build status ``qualified``); otherwise the verdict relies on
Yosys synthesis being correct and is reported as ``equiv_reference_only``.
Check time is evaluator time and is never part of recovery time.
"""

import csv
import json
import shutil
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from netx.verify.sequential import check_rtl

ENGINE = "smtbmc bitwuzla"


def name_pairs(sample, candidate_map):
    """Compose reference->netlist and netlist->candidate state maps by netlist index."""
    reference_map = Path(sample) / "evaluator/gold-state-relation/named_state_map.json"
    if not (candidate_map and Path(candidate_map).is_file() and reference_map.is_file()):
        return None
    left, right = (json.loads(Path(p).read_text()) for p in (reference_map, candidate_map))
    return [(left[k], right[k]) for k in left
            if isinstance(left[k], str) and isinstance(right.get(k), str) and not left[k].startswith("1'b")]


def check(sample, candidate, *, timeout=300, engine=ENGINE, counterexample=None, candidate_map=None):
    sample = Path(sample)
    contract = json.loads((sample / "agent/contract.json").read_text())
    gold = json.loads((sample / "evaluator/build.json").read_text())["status"]
    with tempfile.TemporaryDirectory(prefix="netx-reference-") as work:
        formal = check_rtl(sample / "evaluator/reference.v", candidate, Path(work), original_top="recovered",
                           timeout=timeout, reset_hint=contract["reset"], allow_undef=True, engine=engine,
                           input_constraints=contract.get("input_constraints"),
                           name_pairs=name_pairs(sample, candidate_map))
        traces = formal.get("counterexamples") or []
        if counterexample and formal["status"] == "different" and traces:
            Path(counterexample).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(traces[0], counterexample)
    status = formal["status"]
    if status == "equiv" and gold != "qualified":
        status = "equiv_reference_only"
    return {"status": status, "reason": str(formal.get("reason", ""))[:300], "seconds": round(formal["seconds"], 3),
            "engine": engine, "gold": gold, "counterexample": str(counterexample) if status == "different" and counterexample else ""}


def check_run(run, *, timeout=300, engine=ENGINE, workers=4, circuits=None):
    """Check every submitted candidate of a run into ``reference-checks.csv``."""
    run = Path(run)
    jobs = []
    for path in sorted((run / "recovery").rglob("episode.json")):
        episode = json.loads(path.read_text())
        sample = run / "dataset" / episode.get("sample", "")
        if not (sample / "evaluator/reference.v").is_file() or (circuits and episode["sample"] not in circuits):
            continue
        for item in episode.get("candidates", []):
            candidate = path.parent / "candidates" / (item["sha256"] + ".sv")
            if candidate.is_file():
                jobs.append((episode["sample"], path.parent.relative_to(run), item, sample, candidate))

    def one(job):
        circuit, episode, item, sample, candidate = job
        trace = run / "reference-counterexamples" / circuit / (item["sha256"] + ".vcd")
        # The model's proposed netlist->candidate state map, when it saved one.
        row = check(sample, candidate, timeout=timeout, engine=engine, counterexample=trace,
                    candidate_map=run / episode / "work/named_state_map.json")
        return {"circuit": circuit, "episode": str(episode), "candidate_sha256": item["sha256"],
                "submitted_seconds": round(item["submitted_seconds"], 3), **row}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(one, jobs))
    output = run / "reference-checks.csv"
    with output.open("w", newline="") as stream:
        fields = ["circuit", "episode", "candidate_sha256", "submitted_seconds", "status", "seconds",
                  "engine", "gold", "reason", "counterexample"]
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return output
