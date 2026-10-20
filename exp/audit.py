"""Mutation audit of the live screen: `python -m exp screen-audit`.

Measures how often the current formal screen refutes deliberately wrong
candidates within its 300 s budget. Bases are candidates already screened in
earlier runs; mutants are single-bit Yosys `mutate` faults applied after
`proc; flatten`. A mutant enters the denominator only if an independent
two-state co-simulation against the reference witnesses a difference, so
equivalent mutants are never counted as misses. The same co-simulation on the
bases checks the witness itself (proved bases must never differ) and looks for
false passes among accepted no-counterexample bases. No model is called.
"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shutil
import subprocess
import threading

from benchmarks.dataset.builder import sha256
from benchmarks.dataset.recovery import reference_clock_as_data
from netx.verify.sequential import COSIM_PROFILES, EDA, cosimulate, write_log
from .reference_check import check, screening_verdict

PREP = "hierarchy -check -top recovered\nproc\nflatten\nmemory -nomap\nopt_clean\n"


def discover_bases(sources):
    """Unique screened candidates with their sample package and state proposal."""
    bases = {}
    for source in sources:
        for path in sorted(Path(source).glob("recovery/**/evaluation/**/result.json")):
            try:
                result = json.loads(path.read_text())
            except ValueError:
                continue
            candidate = path.parent / "candidate.sv"
            episode = next((p for p in path.parents if (p / "episode.json").is_file()), None)
            if "formal" not in result or not candidate.is_file() or episode is None:
                continue
            row = json.loads((episode / "episode.json").read_text())
            # Older episodes only name the sample inside their own run.
            sample = Path(row.get("sample_path") or Path(source) / "dataset" / row.get("sample", ""))
            if not (sample / "evaluator/reference.v").is_file() or reference_clock_as_data(sample):
                continue
            digest = result.get("candidate_sha256") or sha256(candidate)
            if digest in bases or result.get("reference_sha256") != sha256(sample / "evaluator/reference.v"):
                continue
            state_map = episode / "candidates" / f"{digest}.json"
            bases[digest] = {"sha256": digest, "sample": str(sample), "candidate": str(candidate),
                             "state_map": str(state_map) if state_map.is_file() else None,
                             "evaluation": str(path.parent),
                             "verdict": screening_verdict(result["formal"]),
                             "accepted": bool(result.get("success"))}
    return list(bases.values())


def witness(reference, candidate, work, contract, cycles, seed):
    """First co-simulation difference over all profiles, or no_mismatch."""
    runs = []
    for index, profile in enumerate(COSIM_PROFILES):
        run = cosimulate(reference, candidate, work / profile, contract=contract, cycles=cycles,
                         seed=seed + index, profile=profile)
        runs.append(run)
        if run["status"] == "different":
            break
    found = next((r for r in runs if r["status"] == "different"), None)
    return {"status": "different" if found else "no_mismatch", "first": found,
            "cycles": sum(r.get("cycles", 0) for r in runs), "seconds": sum(r["seconds"] for r in runs)}


def mutants(candidate, work, count, seed):
    """Write `count` single-fault mutants of a candidate; returns (command, path) pairs."""
    work.mkdir(parents=True, exist_ok=True)
    source = work / "base.sv"
    shutil.copyfile(candidate, source)
    (work / "list.ys").write_text(f"read_verilog -sv base.sv\n{PREP}mutate -list {count} -seed {seed} -o mutations.ys\n")
    run = subprocess.run([str(EDA / "yosys"), "-Q", "-T", "-s", "list.ys"], cwd=work, capture_output=True, text=True, timeout=600)
    write_log(work / "list.log", run.stdout + run.stderr)
    if run.returncode:
        raise ValueError(run.stdout[-2000:])
    made = []
    for index, line in enumerate((work / "mutations.ys").read_text().splitlines()):
        command = re.sub(r" -src \S+", "", line).strip()
        if not command.startswith("mutate "):
            continue
        target = work / f"mutant-{index}.v"
        script = (f"read_verilog -sv base.sv\n{PREP}{command}\nopt_clean\n"
                  f"write_verilog -noattr -renameprefix netx_mutant {target.name}\n")
        (work / f"mutant-{index}.ys").write_text(script)
        run = subprocess.run([str(EDA / "yosys"), "-Q", "-T", "-s", f"mutant-{index}.ys"], cwd=work,
                             capture_output=True, text=True, timeout=600)
        if run.returncode == 0 and target.is_file():
            made.append((command, target))
    return made


def audit(sources, output, *, mutate_samples, count=6, seed=0, cycles=2000, workers=48, timeout=300):
    output = Path(output)
    output.mkdir(parents=True)
    root = Path(__file__).resolve().parents[1]
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True).stdout.strip()
    dirty = bool(subprocess.run(["git", "status", "--porcelain", "--", "exp", "netx", "benchmarks"], cwd=root,
                                capture_output=True, text=True).stdout.strip())
    bases = discover_bases(sources)
    for base in bases:
        base.update(revision=revision, working_tree_dirty=dirty, mutants=count, seed=seed, cycles=cycles)
        name = Path(base["sample"]).name
        base["role"] = ("mutate" if base["verdict"] == "proved_equivalent" or
                        (base["verdict"] == "no_counterexample_300s_unproved" and name in mutate_samples)
                        else "witness" if base["accepted"] and base["verdict"] != "not_passed" else None)
    bases = [b for b in bases if b["role"]]
    lock = threading.Lock()

    def append(name, record):
        with lock, (output / name).open("a") as stream:
            stream.write(json.dumps(record) + "\n")

    def prepare(base):
        sample = Path(base["sample"])
        contract = json.loads((sample / "agent/contract.json").read_text())
        reference = sample / "evaluator/reference.v"
        work = output / "work" / base["sha256"][:12]
        record = dict(base)
        try:
            record["witness"] = witness(reference, Path(base["candidate"]), work / "base", contract, cycles, seed + 1000)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            record["witness"] = {"status": "error", "reason": str(exc)[-500:]}
        append("bases.jsonl", record)
        jobs = []
        if base["role"] == "mutate":
            try:
                made = mutants(Path(base["candidate"]), output / "mutants" / base["sha256"][:12], count, seed)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                append("records.jsonl", {"base": base["sha256"], "error": str(exc)[-500:]})
                made = []
            for index, (command, path) in enumerate(made):
                try:
                    seen = witness(reference, path, work / f"mutant-{index}", contract, cycles, seed + 2000 + index)
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    seen = {"status": "error", "reason": str(exc)[-500:]}
                jobs.append({"base": base["sha256"], "sample": sample.name, "mutation": command,
                             "mutant": str(path), "witness": seen})
        return jobs

    with ThreadPoolExecutor(max_workers=workers) as pool:
        jobs = [job for batch in pool.map(prepare, bases) for job in batch]

    def screen(job):
        if job["witness"]["status"] != "different":
            append("records.jsonl", job)
            return
        base = next(b for b in bases if b["sha256"] == job["base"])
        path = Path(job["mutant"])
        formal = check(Path(base["sample"]), path, timeout=timeout, candidate_map=base["state_map"],
                       counterexample=path.with_suffix(".cex"), failure_log=path.with_suffix(".log"))
        append("records.jsonl", job | {"formal": formal, "verdict": screening_verdict(formal)})

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(screen, jobs))
    return summarize(output)


def summarize(output):
    bases = [json.loads(l) for l in (Path(output) / "bases.jsonl").read_text().splitlines()]
    records = [json.loads(l) for l in (Path(output) / "records.jsonl").read_text().splitlines()]
    screened = [r for r in records if "verdict" in r]
    refuted = lambda r: r["formal"]["status"] == "different"
    # Which part of the screen refuted: the proof itself, or one of the lanes.
    # The co-simulation lane resembles the witness, so BMC and proof kills are
    # the independent evidence.
    source = lambda r: (r["formal"].get("attempts") or [{}])[-1].get("refuted_by") or "proof"
    steps = lambda r: (r["formal"].get("attempts") or [{}])[-1].get("bmc", {}).get("steps_checked")
    per_sample = {}
    for r in records:
        if "witness" not in r:
            continue
        row = per_sample.setdefault(r["sample"], {"mutants": 0, "witnessed": 0, "refuted": 0, "passed": 0, "proved": 0})
        row["mutants"] += 1
        if "verdict" in r:
            row["witnessed"] += 1
            row["refuted"] += refuted(r)
            row["passed"] += r["verdict"] == "no_counterexample_300s_unproved"
            row["proved"] += r["verdict"] == "proved_equivalent"
    return {
        "revision": bases[0].get("revision") if bases else None,
        "working_tree_dirty": bases[0].get("working_tree_dirty") if bases else None,
        "bases": {"mutated": sum(b["role"] == "mutate" for b in bases), "witness_only": sum(b["role"] == "witness" for b in bases)},
        "witness_on_proved_bases": [b["witness"]["status"] for b in bases if b["verdict"] == "proved_equivalent"].count("different"),
        "false_passes": [{"sha256": b["sha256"], "sample": Path(b["sample"]).name, "first": b["witness"].get("first")}
                         for b in bases if b["verdict"] != "proved_equivalent" and b["witness"]["status"] == "different"],
        "mutants": len([r for r in records if "witness" in r]),
        "witnessed": len(screened),
        "refuted_in_budget": sum(refuted(r) for r in screened),
        "refuted_by": dict(sorted(Counter(source(r) for r in screened if refuted(r)).items())),
        "passed_unproved": sum(r["verdict"] == "no_counterexample_300s_unproved" for r in screened),
        "proved_equivalent": sum(r["verdict"] == "proved_equivalent" for r in screened),
        "other_verdicts": sorted({(r["verdict"], r["formal"]["status"], str(r["formal"].get("reason", ""))[:40])
                                  for r in screened if not refuted(r)}),
        "seconds_to_refute": sorted(round(r["formal"]["seconds"], 1) for r in screened if refuted(r)),
        "survivor_bmc_steps": sorted(s for r in screened if not refuted(r) and (s := steps(r)) is not None),
        "per_sample": per_sample,
    }
