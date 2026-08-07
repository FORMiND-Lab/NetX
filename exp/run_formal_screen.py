#!/usr/bin/env python3
"""Screen dataset_new with Kissat for LEC and rIC3 for SEC."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DATASET_ROOT = REPO_ROOT / "data" / "dataset_new"
DEFAULT_RESULT_ROOT = REPO_ROOT / "data" / "dataset_new_results"
CSV_FIELDS = (
    "class",
    "sample",
    "solver",
    "engine",
    "status",
    "result",
    "solve_seconds",
    "prepare_seconds",
    "timeout_seconds",
    "returncode",
    "model",
    "log",
)


@dataclass(frozen=True)
class Sample:
    circuit_class: str
    name: str
    root: Path
    model: Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run LEC with Kissat and SEC with rIC3."
    )
    parser.add_argument("--dataset-root", type=Path, default=DEFAULT_DATASET_ROOT)
    parser.add_argument("--result-root", type=Path, default=DEFAULT_RESULT_ROOT)
    parser.add_argument("--run-name", default="formal_screen")
    parser.add_argument(
        "--timeout",
        type=int,
        default=3600,
        help="per-solver timeout in seconds (default: 3600)",
    )
    parser.add_argument(
        "--hard-threshold",
        type=float,
        default=300.0,
        help="solved cases at or above this time are difficult (default: 300)",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="number of circuits run concurrently (default: 1)",
    )
    parser.add_argument(
        "--class",
        dest="selected_class",
        choices=("all", "lec", "sec"),
        default="all",
    )
    parser.add_argument(
        "--sample",
        action="append",
        default=[],
        metavar="NAME",
        help="run only this sample; may be repeated",
    )
    parser.add_argument(
        "--kissat",
        default="kissat",
        metavar="PATH",
        help="Kissat executable or path (default: kissat)",
    )
    parser.add_argument(
        "--ric3",
        default="rIC3",
        metavar="PATH",
        help="rIC3 executable or path (default: rIC3)",
    )
    parser.add_argument(
        "--ric3-engine",
        choices=("portfolio", "ic3"),
        default="portfolio",
        help="rIC3 engine for SEC (default: portfolio)",
    )
    parser.add_argument("--force", action="store_true", help="rerun recorded cases")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.hard_threshold < 0:
        parser.error("--hard-threshold cannot be negative")
    if args.jobs <= 0:
        parser.error("--jobs must be positive")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.run_name):
        parser.error("--run-name contains unsupported characters")
    return args


def discover_samples(
    dataset_root: Path, selected_class: str, selected_names: set[str]
) -> list[Sample]:
    classes = ("LEC", "SEC") if selected_class == "all" else (selected_class.upper(),)
    samples: list[Sample] = []
    for circuit_class in classes:
        class_root = dataset_root / circuit_class
        if not class_root.is_dir():
            raise FileNotFoundError(f"missing dataset class directory: {class_root}")
        filename = "dut.aig" if circuit_class == "LEC" else "dut.btor2"
        for root in sorted(path for path in class_root.iterdir() if path.is_dir()):
            if selected_names and root.name not in selected_names:
                continue
            model = root / "formal" / filename
            if not model.is_file():
                raise FileNotFoundError(f"missing model: {model}")
            samples.append(Sample(circuit_class, root.name, root.resolve(), model.resolve()))
    if selected_names:
        found = {sample.name for sample in samples}
        missing = sorted(selected_names - found)
        if missing:
            raise ValueError("unknown sample(s): " + ", ".join(missing))
    return samples


def resolve_executable(value: str) -> str | None:
    if os.sep in value:
        path = Path(value).expanduser().resolve()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    return shutil.which(value)


def command_version(executable: str) -> str:
    try:
        completed = subprocess.run(
            [executable, "--version"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    lines = completed.stdout.strip().splitlines()
    return lines[0] if lines else "version unavailable"


def stop_process_group(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except ProcessLookupError:
        return
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def run_command(command: list[str], timeout: int | None = None) -> tuple[int, str, float, bool]:
    started = time.monotonic()
    process = subprocess.Popen(
        command,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    timed_out = False
    try:
        output, _ = process.communicate(timeout=timeout)
    except KeyboardInterrupt:
        stop_process_group(process)
        process.communicate()
        raise
    except subprocess.TimeoutExpired:
        timed_out = True
        stop_process_group(process)
        output, _ = process.communicate()
        output += f"\nTIMEOUT after {timeout} seconds\n"
    elapsed = time.monotonic() - started
    return process.returncode if process.returncode is not None else -1, output, elapsed, timed_out


def solver_result(returncode: int, timed_out: bool) -> tuple[str, str]:
    if timed_out:
        return "TIMEOUT", "TIMEOUT"
    if returncode == 20:
        return "PASS", "UNSAT"
    if returncode == 10:
        return "FAIL", "SAT"
    return "ERROR", "ERROR"


def relative(path: Path, base: Path) -> str:
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def run_sample(
    sample: Sample,
    run_root: Path,
    timeout_seconds: int,
    kissat: str,
    ric3: str,
    ric3_engine: str,
) -> dict[str, str]:
    run_dir = run_root / "runs" / sample.circuit_class.lower() / sample.name
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "solver.log"
    prepare_seconds = 0.0
    log_parts = [f"sample: {sample.root}", f"model: {sample.model}"]

    if sample.circuit_class == "LEC":
        output_aig = run_dir / "dut-output.aig"
        cnf = run_dir / "dut.cnf"
        output_aig.unlink(missing_ok=True)
        cnf.unlink(missing_ok=True)
        prepare_started = time.monotonic()
        for command in (
            ["aigmove", str(sample.model), str(output_aig)],
            ["aigtocnf", str(output_aig), str(cnf)],
        ):
            returncode, output, _, timed_out = run_command(command)
            log_parts.extend(("", "$ " + " ".join(command), output))
            if returncode != 0 or timed_out:
                prepare_seconds = time.monotonic() - prepare_started
                log_path.write_text("\n".join(log_parts), encoding="utf-8")
                return make_row(
                    sample,
                    "kissat",
                    "cnf",
                    "ERROR",
                    "ERROR",
                    0.0,
                    prepare_seconds,
                    timeout_seconds,
                    returncode,
                    cnf,
                    log_path,
                    run_root,
                )
        prepare_seconds = time.monotonic() - prepare_started
        command = [kissat, str(cnf)]
        solver_name, engine, solver_model = "kissat", "cnf", cnf
    else:
        command = [ric3, "-e", ric3_engine, str(sample.model)]
        solver_name, engine, solver_model = "rIC3", ric3_engine, sample.model

    returncode, output, solve_seconds, timed_out = run_command(command, timeout_seconds)
    status, result = solver_result(returncode, timed_out)
    log_parts.extend(("", "$ " + " ".join(command), output))
    log_path.write_text("\n".join(log_parts), encoding="utf-8")
    return make_row(
        sample,
        solver_name,
        engine,
        status,
        result,
        solve_seconds,
        prepare_seconds,
        timeout_seconds,
        returncode,
        solver_model,
        log_path,
        run_root,
    )


def make_row(
    sample: Sample,
    solver: str,
    engine: str,
    status: str,
    result: str,
    solve_seconds: float,
    prepare_seconds: float,
    timeout_seconds: int,
    returncode: int,
    model: Path,
    log: Path,
    run_root: Path,
) -> dict[str, str]:
    return {
        "class": sample.circuit_class,
        "sample": sample.name,
        "solver": solver,
        "engine": engine,
        "status": status,
        "result": result,
        "solve_seconds": f"{solve_seconds:.3f}",
        "prepare_seconds": f"{prepare_seconds:.3f}",
        "timeout_seconds": str(timeout_seconds),
        "returncode": str(returncode),
        "model": relative(model, run_root),
        "log": relative(log, run_root),
    }


def load_results(csv_path: Path) -> dict[tuple[str, str], dict[str, str]]:
    if not csv_path.is_file():
        return {}
    with csv_path.open(newline="", encoding="utf-8") as handle:
        return {(row["class"], row["sample"]): row for row in csv.DictReader(handle)}


def write_csv(path: Path, results: dict[tuple[str, str], dict[str, str]]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for key in sorted(results):
            writer.writerow({field: results[key].get(field, "") for field in CSV_FIELDS})
    os.replace(temporary, path)


def markdown_table(rows: list[dict[str, str]]) -> list[str]:
    lines = [
        "| 类型 | 电路 | 求解器 | 结果 | 时间（秒） | 日志 |",
        "|---|---|---|---:|---:|---|",
    ]
    for row in rows:
        log = row["log"]
        lines.append(
            f"| {row['class']} | `{row['sample']}` | "
            f"{row['solver']} ({row['engine']}) | {row['result']} | "
            f"{float(row['solve_seconds']):.3f} | [{log}]({log}) |"
        )
    return lines


def write_summary(
    path: Path,
    results: dict[tuple[str, str], dict[str, str]],
    timeout_seconds: int,
    hard_threshold: float,
    versions: dict[str, str],
) -> None:
    rows = list(results.values())
    easy = [
        row
        for row in rows
        if row["status"] == "PASS" and float(row["solve_seconds"]) < hard_threshold
    ]
    difficult = [
        row
        for row in rows
        if row["status"] == "TIMEOUT"
        or (row["status"] == "PASS" and float(row["solve_seconds"]) >= hard_threshold)
    ]
    failures = [row for row in rows if row["status"] == "FAIL"]
    errors = [row for row in rows if row["status"] == "ERROR"]
    easy.sort(key=lambda row: float(row["solve_seconds"]))
    difficult.sort(key=lambda row: float(row["solve_seconds"]), reverse=True)
    failures.sort(key=lambda row: (row["class"], row["sample"]))
    errors.sort(key=lambda row: (row["class"], row["sample"]))
    counts: dict[str, int] = {}
    for row in rows:
        counts[row["result"]] = counts.get(row["result"], 0) + 1

    lines = [
        "# dataset_new 形式验证筛选结果",
        "",
        f"生成时间：{dt.datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
        f"- Kissat：`{versions.get('kissat', 'not selected')}`",
        f"- rIC3：`{versions.get('rIC3', 'not selected')}`",
        f"- 单电路求解超时：{timeout_seconds} 秒",
        "- LEC：AIGER bad property → DIMACS CNF → Kissat",
        "- SEC：BTOR2 → rIC3 无界证明",
        f"- 困难阈值：{hard_threshold:g} 秒",
        f"- 已统计电路：{len(rows)}",
        "",
        "UNSAT 表示等价，SAT 表示找到不等价反例。CNF 转换时间单独记录在 CSV，"
        "不计入求解时间。",
        "",
        "## 结果汇总",
        "",
        "| 结果 | 数量 |",
        "|---|---:|",
    ]
    lines.extend(f"| {name} | {counts[name]} |" for name in sorted(counts))
    for title, group in (
        (f"简单电路（{len(easy)}）", easy),
        (f"困难电路（{len(difficult)}）", difficult),
        (f"不等价电路（{len(failures)}）", failures),
        (f"异常电路（{len(errors)}）", errors),
    ):
        lines.extend(("", f"## {title}", ""))
        lines.extend(markdown_table(group) if group else ["无。"])
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    args = parse_args()
    dataset_root = args.dataset_root.resolve()
    samples = discover_samples(dataset_root, args.selected_class, set(args.sample))
    if not samples:
        print("no samples selected", file=sys.stderr)
        return 2
    print(f"selected {len(samples)} sample(s); timeout={args.timeout}s; jobs={args.jobs}")
    if args.dry_run:
        for sample in samples:
            solver = "kissat" if sample.circuit_class == "LEC" else f"rIC3/{args.ric3_engine}"
            print(f"{sample.circuit_class}\t{sample.name}\t{solver}")
        return 0

    required = {"aigmove", "aigtocnf"} if any(s.circuit_class == "LEC" for s in samples) else set()
    missing = sorted(tool for tool in required if shutil.which(tool) is None)
    kissat = resolve_executable(args.kissat) if any(s.circuit_class == "LEC" for s in samples) else None
    ric3 = resolve_executable(args.ric3) if any(s.circuit_class == "SEC" for s in samples) else None
    if kissat is None and any(s.circuit_class == "LEC" for s in samples):
        missing.append(args.kissat)
    if ric3 is None and any(s.circuit_class == "SEC" for s in samples):
        missing.append(args.ric3)
    if missing:
        print(
            "missing executable(s): " + ", ".join(missing)
            + "; source the OSS CAD Suite environment and install/add Kissat to PATH",
            file=sys.stderr,
        )
        return 2

    run_root = (args.result_root / args.run_name).resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    csv_path = run_root / "results.csv"
    summary_path = run_root / "summary.md"
    versions = {
        "kissat": command_version(kissat) if kissat else "not selected",
        "rIC3": command_version(ric3) if ric3 else "not selected",
    }
    loaded = load_results(csv_path)
    results = {
        key: row
        for key, row in loaded.items()
        if row.get("timeout_seconds") == str(args.timeout)
    }
    pending = []
    for sample in samples:
        existing = results.get((sample.circuit_class, sample.name))
        expected_solver = "kissat" if sample.circuit_class == "LEC" else "rIC3"
        expected_engine = "cnf" if sample.circuit_class == "LEC" else args.ric3_engine
        same_configuration = (
            existing
            and existing.get("solver") == expected_solver
            and existing.get("engine") == expected_engine
        )
        if same_configuration and existing.get("status") != "ERROR" and not args.force:
            print(f"skip {sample.circuit_class}/{sample.name}: already recorded")
        else:
            pending.append(sample)

    def save(row: dict[str, str]) -> None:
        results[(row["class"], row["sample"])] = row
        write_csv(csv_path, results)
        write_summary(summary_path, results, args.timeout, args.hard_threshold, versions)
        print(
            f"{row['class']}/{row['sample']}: {row['result']} "
            f"in {row['solve_seconds']}s",
            flush=True,
        )

    if args.jobs == 1:
        for sample in pending:
            save(run_sample(sample, run_root, args.timeout, kissat or "", ric3 or "", args.ric3_engine))
    else:
        with ThreadPoolExecutor(max_workers=args.jobs) as executor:
            futures: dict[Future[dict[str, str]], Sample] = {
                executor.submit(
                    run_sample,
                    sample,
                    run_root,
                    args.timeout,
                    kissat or "",
                    ric3 or "",
                    args.ric3_engine,
                ): sample
                for sample in pending
            }
            for future in as_completed(futures):
                save(future.result())

    if not pending:
        write_summary(summary_path, results, args.timeout, args.hard_threshold, versions)
    print(f"CSV: {csv_path}")
    print(f"summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
