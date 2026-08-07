#!/usr/bin/env python3
"""Run rIC3-only screening on every circuit in data/dataset.

The script derives an rIC3-only SBY configuration from each sample's existing
``formal/btor_benchmark.sby`` file.  It keeps all generated configurations and
logs outside the sample directories and writes resumable CSV/Markdown reports
under ``data/dataset``.
"""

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
DEFAULT_DATASET_ROOT = REPO_ROOT / "data" / "dataset"
CSV_FIELDS = (
    "class",
    "sample",
    "status",
    "wall_seconds",
    "timeout_seconds",
    "mode",
    "returncode",
    "log",
)
FINAL_STATUSES = {"PASS", "FAIL", "TIMEOUT", "UNKNOWN", "ERROR"}


@dataclass(frozen=True)
class Sample:
    circuit_class: str
    name: str
    root: Path
    benchmark: Path


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run rIC3 on all LEC/SEC samples and rank their difficulty."
    )
    parser.add_argument(
        "--dataset-root",
        type=Path,
        default=DEFAULT_DATASET_ROOT,
        help="dataset root containing lec/ and sec/ (default: data/dataset)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=900,
        help="per-circuit SBY timeout in seconds (default: 900)",
    )
    parser.add_argument(
        "--hard-threshold",
        type=float,
        default=300.0,
        help="solved circuits taking at least this many seconds are difficult (default: 300)",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=1,
        help="number of circuits to run concurrently (default: 1 for comparable timing)",
    )
    parser.add_argument(
        "--sample",
        action="append",
        default=[],
        metavar="NAME",
        help="run only the named sample; may be specified multiple times",
    )
    parser.add_argument(
        "--timeout-samples-from",
        type=Path,
        metavar="CSV",
        help="run samples whose status is TIMEOUT in a previous result CSV",
    )
    parser.add_argument(
        "--run-name",
        default="ric3",
        metavar="NAME",
        help="prefix for result files and run directory (default: ric3)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="rerun samples already recorded for the selected timeout",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="list selected samples without invoking SBY",
    )
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if args.hard_threshold < 0:
        parser.error("--hard-threshold cannot be negative")
    if args.jobs <= 0:
        parser.error("--jobs must be positive")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", args.run_name):
        parser.error("--run-name must contain only letters, digits, dot, underscore, or dash")
    return args


def section_lines(text: str, section: str) -> list[str]:
    lines = text.splitlines()
    marker = f"[{section}]"
    try:
        start = lines.index(marker) + 1
    except ValueError as exc:
        raise ValueError(f"missing {marker} section") from exc
    result: list[str] = []
    for line in lines[start:]:
        if line.startswith("[") and line.endswith("]"):
            break
        if line.strip():
            result.append(line)
    return result


def discover_samples(dataset_root: Path, selected_names: set[str]) -> list[Sample]:
    samples: list[Sample] = []
    for circuit_class in ("lec", "sec"):
        class_root = dataset_root / circuit_class
        if not class_root.is_dir():
            raise FileNotFoundError(f"missing dataset class directory: {class_root}")
        for sample_root in sorted(path for path in class_root.iterdir() if path.is_dir()):
            if selected_names and sample_root.name not in selected_names:
                continue
            benchmark = sample_root / "formal" / "btor_benchmark.sby"
            if not benchmark.is_file():
                print(f"warning: skipping incomplete sample {sample_root}", file=sys.stderr)
                continue
            samples.append(
                Sample(
                    circuit_class=circuit_class,
                    name=sample_root.name,
                    root=sample_root.resolve(),
                    benchmark=benchmark.resolve(),
                )
            )
    if selected_names:
        found = {sample.name for sample in samples}
        missing = sorted(selected_names - found)
        if missing:
            raise ValueError(f"unknown or incomplete sample(s): {', '.join(missing)}")
    return samples


def generated_sby(sample: Sample, timeout_seconds: int) -> str:
    source_text = sample.benchmark.read_text(encoding="utf-8")
    script = section_lines(source_text, "script")
    required_files = {
        "spec_model.v": sample.root / "spec" / "model.v",
        "impl_model.v": sample.root / "impl" / "model.v",
        "arithmetic_gates.v": sample.root / "impl" / "arithmetic_gates.v",
        "primitive_cells.v": sample.root / "impl" / "primitive_cells.v",
        "miter.sv": sample.root / "formal" / "miter.sv",
    }
    missing = [str(path) for path in required_files.values() if not path.is_file()]
    if missing:
        raise FileNotFoundError("missing SBY input(s): " + ", ".join(missing))
    if any(" " in str(path) for path in required_files.values()):
        raise ValueError("dataset paths containing spaces are not supported by this SBY runner")

    lines = [
        "[options]",
        "mode prove",
        f"timeout {timeout_seconds}",
        "expect pass,fail",
        "",
        "[engines]",
        "btor rIC3",
        "",
        "[script]",
        *script,
        "",
        "[files]",
    ]
    lines.extend(f"{destination} {source}" for destination, source in required_files.items())
    lines.append("")
    return "\n".join(lines)


def command_version(executable: str) -> str:
    completed = subprocess.run(
        [executable, "--version"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
        check=False,
    )
    output = completed.stdout.strip().splitlines()
    return output[0] if output else f"{executable} (version unavailable)"


def stop_process_group(process: subprocess.Popen[str]) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def read_status(work_dir: Path, log_text: str, returncode: int, external_timeout: bool) -> str:
    if external_timeout:
        return "TIMEOUT"
    status_path = work_dir / "status"
    if status_path.is_file():
        status = status_path.read_text(encoding="utf-8", errors="replace").strip().upper()
        if status in FINAL_STATUSES:
            return status
    matches = re.findall(r"\b(PASS|FAIL|TIMEOUT|UNKNOWN|ERROR)\b", log_text.upper())
    if matches:
        return matches[-1]
    if returncode == 8:
        return "TIMEOUT"
    return "ERROR"


def run_sample(
    sample: Sample,
    dataset_root: Path,
    runs_root: Path,
    timeout_seconds: int,
) -> dict[str, str]:
    run_dir = runs_root / sample.circuit_class / sample.name
    work_dir = run_dir / "work"
    config_path = run_dir / "ric3_benchmark.sby"
    log_path = run_dir / "sby.log"
    run_dir.mkdir(parents=True, exist_ok=True)
    config_path.write_text(generated_sby(sample, timeout_seconds), encoding="utf-8")

    command = ["sby", "-f", "-d", str(work_dir), str(config_path)]
    started = time.monotonic()
    external_timeout = False
    process = subprocess.Popen(
        command,
        cwd=run_dir,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        output, _ = process.communicate(timeout=timeout_seconds + 90)
    except KeyboardInterrupt:
        stop_process_group(process)
        process.communicate()
        raise
    except subprocess.TimeoutExpired:
        external_timeout = True
        stop_process_group(process)
        output, _ = process.communicate()
        output += f"\nEXTERNAL TIMEOUT after {timeout_seconds + 90} seconds\n"
    wall_seconds = time.monotonic() - started
    returncode = process.returncode if process.returncode is not None else -1
    log_path.write_text(output, encoding="utf-8", errors="replace")
    status = read_status(work_dir, output, returncode, external_timeout)

    try:
        relative_log = log_path.relative_to(dataset_root)
    except ValueError:
        relative_log = log_path
    return {
        "class": sample.circuit_class,
        "sample": sample.name,
        "status": status,
        "wall_seconds": f"{wall_seconds:.3f}",
        "timeout_seconds": str(timeout_seconds),
        "mode": "prove-unbounded",
        "returncode": str(returncode),
        "log": str(relative_log),
    }


def load_results(csv_path: Path) -> dict[tuple[str, str], dict[str, str]]:
    if not csv_path.is_file():
        return {}
    with csv_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    return {(row["class"], row["sample"]): row for row in rows}


def timeout_sample_names(csv_path: Path) -> set[str]:
    if not csv_path.is_file():
        raise FileNotFoundError(f"timeout source CSV does not exist: {csv_path}")
    with csv_path.open(newline="", encoding="utf-8") as handle:
        rows = list(csv.DictReader(handle))
    names = {row["sample"] for row in rows if row.get("status") == "TIMEOUT"}
    if not names:
        raise ValueError(f"no TIMEOUT samples found in {csv_path}")
    return names


def write_csv(csv_path: Path, results: dict[tuple[str, str], dict[str, str]]) -> None:
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = csv_path.with_suffix(csv_path.suffix + ".tmp")
    with temporary.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_FIELDS)
        writer.writeheader()
        for key in sorted(results):
            writer.writerow({field: results[key].get(field, "") for field in CSV_FIELDS})
    os.replace(temporary, csv_path)


def markdown_table(rows: list[dict[str, str]]) -> list[str]:
    lines = [
        "| 类型 | 电路 | 状态 | 时间（秒） | 模式 | 日志 |",
        "|---|---|---:|---:|---:|---|",
    ]
    for row in rows:
        log = row.get("log", "")
        log_cell = f"[{log}]({log})" if log else ""
        lines.append(
            f"| {row['class'].upper()} | `{row['sample']}` | {row['status']} | "
            f"{float(row['wall_seconds']):.3f} | {row.get('mode', 'legacy-bmc')} | {log_cell} |"
        )
    return lines


def write_summary(
    summary_path: Path,
    results: dict[tuple[str, str], dict[str, str]],
    timeout_seconds: int,
    hard_threshold: float,
    ric3_version: str,
    sby_version: str,
) -> None:
    rows = list(results.values())
    normal = [row for row in rows if row["status"] != "ERROR"]
    errors = [row for row in rows if row["status"] == "ERROR"]
    easy = [
        row
        for row in normal
        if row["status"] in {"PASS", "FAIL"}
        and float(row["wall_seconds"]) < hard_threshold
    ]
    difficult = [row for row in normal if row not in easy]
    easy.sort(key=lambda row: float(row["wall_seconds"]))
    difficult.sort(
        key=lambda row: (row["status"] == "TIMEOUT", float(row["wall_seconds"])),
        reverse=True,
    )
    errors.sort(key=lambda row: (row["class"], row["sample"]))
    status_counts = {status: 0 for status in sorted(FINAL_STATUSES)}
    for row in rows:
        status_counts[row["status"]] = status_counts.get(row["status"], 0) + 1

    lines = [
        "# rIC3 电路难度筛选结果",
        "",
        f"生成时间：{dt.datetime.now().astimezone().isoformat(timespec='seconds')}",
        "",
        f"- rIC3：`{ric3_version}`",
        f"- SBY：`{sby_version}`",
        f"- 单电路超时：{timeout_seconds} 秒",
        "- 求解模式：无界证明（`mode prove`，`btor rIC3`）",
        f"- 困难阈值：{hard_threshold:g} 秒",
        f"- 已统计电路：{len(rows)}",
        "",
        "难度规则：在困难阈值内得到 PASS/FAIL 的电路归为简单；耗时达到阈值、"
        "TIMEOUT 或 UNKNOWN 的电路归为困难；ERROR 表示工具或配置异常，不参与难度判断。",
        "",
        "## 状态汇总",
        "",
        "| 状态 | 数量 |",
        "|---|---:|",
    ]
    lines.extend(f"| {status} | {count} |" for status, count in status_counts.items())
    lines.extend(["", f"## 简单电路（{len(easy)}）", ""])
    lines.extend(markdown_table(easy) if easy else ["暂无。"])
    lines.extend(["", f"## 困难电路（{len(difficult)}）", ""])
    lines.extend(markdown_table(difficult) if difficult else ["暂无。"])
    lines.extend(["", f"## 异常电路（{len(errors)}）", ""])
    lines.extend(markdown_table(errors) if errors else ["无。"])
    lines.append("")
    summary_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    args = parse_args()
    dataset_root = args.dataset_root.resolve()
    selected_names = set(args.sample)
    if args.timeout_samples_from:
        selected_names.update(timeout_sample_names(args.timeout_samples_from.resolve()))
    samples = discover_samples(dataset_root, selected_names)
    if not samples:
        print("no samples selected", file=sys.stderr)
        return 2

    print(f"selected {len(samples)} sample(s); timeout={args.timeout}s; jobs={args.jobs}")
    if args.dry_run:
        for sample in samples:
            print(f"{sample.circuit_class}\t{sample.name}\tmode=prove-unbounded")
        return 0

    missing_tools = [tool for tool in ("sby", "rIC3") if shutil.which(tool) is None]
    if missing_tools:
        print(
            "missing executable(s): "
            + ", ".join(missing_tools)
            + "; source the OSS CAD Suite environment first",
            file=sys.stderr,
        )
        return 2

    ric3_version = command_version("rIC3")
    sby_version = command_version("sby")
    csv_path = dataset_root / f"{args.run_name}_results.csv"
    summary_path = dataset_root / f"{args.run_name}_summary.md"
    runs_root = dataset_root / f"{args.run_name}_runs"
    loaded_results = load_results(csv_path)
    results = {
        key: row
        for key, row in loaded_results.items()
        if row.get("timeout_seconds") == str(args.timeout)
        and row.get("mode") == "prove-unbounded"
    }
    pending = []
    for sample in samples:
        existing = results.get((sample.circuit_class, sample.name))
        same_run = (
            existing
            and existing.get("timeout_seconds") == str(args.timeout)
            and existing.get("mode") == "prove-unbounded"
        )
        if same_run and not args.force:
            print(f"skip {sample.circuit_class}/{sample.name}: already recorded")
        else:
            pending.append(sample)

    def save_result(result: dict[str, str]) -> None:
        key = (result["class"], result["sample"])
        results[key] = result
        write_csv(csv_path, results)
        write_summary(
            summary_path,
            results,
            args.timeout,
            args.hard_threshold,
            ric3_version,
            sby_version,
        )
        print(
            f"{result['class']}/{result['sample']}: {result['status']} "
            f"in {result['wall_seconds']}s",
            flush=True,
        )

    if args.jobs == 1:
        for sample in pending:
            save_result(run_sample(sample, dataset_root, runs_root, args.timeout))
    else:
        with ThreadPoolExecutor(max_workers=args.jobs) as executor:
            futures: dict[Future[dict[str, str]], Sample] = {
                executor.submit(run_sample, sample, dataset_root, runs_root, args.timeout): sample
                for sample in pending
            }
            for future in as_completed(futures):
                sample = futures[future]
                try:
                    save_result(future.result())
                except Exception as exc:
                    print(f"error running {sample.circuit_class}/{sample.name}: {exc}", file=sys.stderr)
                    raise

    if not pending:
        write_summary(
            summary_path,
            results,
            args.timeout,
            args.hard_threshold,
            ric3_version,
            sby_version,
        )
    print(f"CSV: {csv_path}")
    print(f"summary: {summary_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
