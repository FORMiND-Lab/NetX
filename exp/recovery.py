"""Whole-DUT recovery with isolated tools and host-timestamped submissions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import shutil
import signal
import socket
import socketserver
import subprocess
import tempfile
import threading
import time

from benchmarks.dataset.builder import DatasetError, sha256, write_json
from benchmarks.dataset.recovery import check_candidate, validate_recovery
from .model_proxy import BudgetProxy
from .namespace_bridge import forward
from .storage import CHECK_BYTES, STREAM_BYTES, clean_completed, experiment_root, require_space, tree_bytes

ROOT = Path(__file__).resolve().parents[1]
MODEL = "gpt-6-astra"
RUNTIME = {"bridge.py": ROOT / "exp/namespace_bridge.py", "check.py": ROOT / "exp/public_check.py",
           "submit.py": ROOT / "exp/submit.py", "netx_view.py": ROOT / "exp/netx_view.py",
           "formal.py": ROOT / "netx/verify/sequential.py", "storage.py": ROOT / "exp/storage.py"}
PROMPT = """Recover a behaviorally abstract RTL implementation from the supplied anonymous
gate-level circuit. Read contract.json. The only design input is
netlist.v with cells.v. Write a standalone module recovered in candidate.sv,
preserving all port names and widths. Preserve all cycle-sampled behavior after
the first reset edge, including repeated resets and arbitrary stalls/inputs.
Do not merely translate or copy gates: express word operations, register updates,
control conditions and, where appropriate, compact lookup tables. Different
algorithms or state encodings are allowed if sequentially equivalent. No reference
RTL, source lookup, other cases, or external network is available. Generic tools
include shell, Python, Yosys/ABC and Icarus. For a local reset-based proof use
python3 /runtime/check.py candidate.sv check-name (60 seconds per call); this
helper has no reference RTL or hidden state map. An unknown/timeout is not proof.
You may write your own analysis scripts, copy and modify the common checker,
change its timeout, and tune the generic tools. All online work counts against
the recovery deadline. NetX is not part of the generic-tools baseline.
Python dependencies are available with /python-runtime/bin/python3.12.
For a combinational contract, preserve all outputs for every allowed input
without adding state or latency.
Submit EVERY complete candidate immediately with:
python3 /runtime/submit.py candidate.sv
The host records submission time and immutable contents. The public checker also
submits before checking. Submit even when an online proof is unknown. Keep working
on other approaches while time remains if no functionally abstract correct result
has been found. Do not wait until the deadline to submit an earlier complete result.
You have {seconds} seconds for recovery and tool work; independent final verification
runs afterward. Write explanation.txt identifying the functional operations,
state updates, control priorities and any residual low-level implementation.
If you derive a state correspondence for the common checker, save the proposed
mapping as named_state_map.json so independent verification can replay it. The
checker must prove this relation; supplying a mapping is not a proof by itself.
"""

NETX_PROMPT = """
NetX is available through `netx ops`, `netx -s SESSION load FILE`, and
`netx -s SESSION OP 'JSON'`. Its editable source is /tools/netx. You may inspect
and modify this local copy. Use /python-runtime/bin/python3.12 for its dependencies.
Run `python3 /runtime/netx_view.py view` to derive view/diagnostic.v from the input.
For sequential circuits this exposes anonymous state bits as q inputs/d outputs;
it is only an arbitrary-state diagnostic view. Full acceptance always checks the
original DUT after reset. Local NetX checks, including 'presumed', do not replace
complete equivalence. For combinational circuits preserve all outputs for every
input, without introducing latency. Write explanation.txt with your semantic
interpretation and any remaining gate cones before each candidate submission.
"""


class Submissions:
    def __init__(self, output, row, started):
        self.output, self.row, self.started = output, row, started
        self.lock = threading.Lock()
        row["candidates"] = []

    def capture(self, rtl, explanation=""):
        data = rtl.encode()
        digest = hashlib.sha256(data).hexdigest()
        with self.lock:
            for item in self.row["candidates"]:
                if item["sha256"] == digest:
                    return item
            elapsed = time.monotonic() - self.started
            if elapsed > self.row["budget_seconds"] + 1:
                return {"error": "submission after recovery deadline"}
            directory = self.output / "candidates"
            directory.mkdir(exist_ok=True)
            (directory / (digest + ".sv")).write_bytes(data)
            (directory / (digest + ".txt")).write_text(explanation)
            item = {"sha256": digest, "submitted_seconds": elapsed}
            self.row["candidates"].append(item)
            write_json(self.output / "episode.json", self.row)
            return item


def isolated_command(work: Path, state: Path, relay: Path, argv: list[str]) -> list[str]:
    # The EDA distribution also ships a nonfunctional bwrap shell stub.
    # Use the user's installed runtime, which the preflight actually tests.
    search_path = str(Path.home() / ".local/bin") + os.pathsep + os.environ.get("PATH", "")
    bwrap, codex = shutil.which("bwrap", path=search_path), shutil.which("codex")
    if not bwrap or not codex:
        raise DatasetError("recovery requires bubblewrap and Codex CLI")
    package = Path(codex).resolve().parents[1]
    state.mkdir(parents=True, exist_ok=True)
    args = [bwrap, "--die-with-parent", "--new-session", "--unshare-all"]
    for name in ("/usr", "/bin", "/lib", "/lib64", "/opt/oss-cad-suite"):
        if Path(name).exists():
            args += ["--ro-bind", name, name]
    args += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
             "--dir", "/home/agent", "--bind", str(state), "/codex",
             "--ro-bind", str(package), "/agent", "--bind", str(work), "/work",
             "--ro-bind", str(relay), "/relay"]
    for name in ("netlist.v", "contract.json", "cells.v"):
        args += ["--ro-bind", str(work / name), "/work/" + name]
    for target, source in RUNTIME.items():
        if target == 'netx_view.py' and not (work.parent/'tools').is_dir():
            continue
        frozen = work.parent / "runtime" / target
        if frozen.is_file():
            source = frozen
        args += ["--ro-bind", str(source), "/runtime/" + target]
    python_root = (ROOT / ".venv/bin/python").resolve().parents[1]
    site = next((ROOT / ".venv/lib").glob("python*/site-packages"))
    args += ["--ro-bind", str(python_root), "/python-runtime", "--ro-bind", str(site), "/python-deps"]
    netx = (work.parent / 'tools').is_dir()
    if netx:
        args += ["--bind", str(work.parent / "tools"), "/tools"]
    args += ["--clearenv", "--setenv", "PATH", ("/tools/bin:" if netx else "") + "/opt/oss-cad-suite/bin:/python-runtime/bin:/usr/bin:/bin",
             "--setenv", "PYTHONPATH", ("/tools:" if netx else "") + "/python-deps",
             "--setenv", "HOME", "/home/agent", "--setenv", "CODEX_HOME", "/codex",
             "--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--setenv", "LANG", "C.UTF-8",
             "--chdir", "/work", *argv]
    return args


def stop(process):
    if process.poll() is None:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    process.wait()


def isolation_preflight(output: Path) -> dict:
    """Fail before model requests if the host cannot enforce the input boundary."""
    with tempfile.TemporaryDirectory(prefix="netx-recovery-preflight-") as directory:
        root = Path(directory)
        work, relay = root / "work", root / "relay"
        work.mkdir(); relay.mkdir()
        for name in ("netlist.v", "cells.v", "contract.json"):
            (work / name).write_text("{}")
        secret = root / "evaluator-only"
        secret.write_text("must remain outside the recovery process")
        code = ("import pathlib,socket; "
                f"assert not pathlib.Path({str(ROOT)!r}).exists(); "
                f"assert not pathlib.Path({str(secret)!r}).exists(); "
                "s=socket.socket();s.settimeout(1);assert s.connect_ex(('1.1.1.1',80)) != 0;"
                "print('filesystem and network isolation verified')")
        try:
            command = isolated_command(work, root / "state", relay, ["/usr/bin/python3", "-c", code])
            proc = subprocess.run(command, capture_output=True, text=True, timeout=10)
            report = {"ok": proc.returncode == 0, "exit_code": proc.returncode,
                      "stdout": proc.stdout, "stderr": proc.stderr, "model_requests": 0}
        except (OSError, DatasetError, subprocess.TimeoutExpired) as exc:
            report = {"ok": False, "reason": str(exc), "model_requests": 0}
    write_json(output, report)
    return report


def episode(sample: Path, output: Path, *, model=MODEL, seconds=1800, netx=False, final_seconds=1800):
    if output.exists():
        raise DatasetError(f"episode exists; no implicit retry: {output}")
    storage_root = experiment_root(output.parent)
    require_space(storage_root)
    build = json.loads((sample / "evaluator/build.json").read_text())
    if build["status"] != "qualified":
        raise DatasetError("only reference-proved inputs can enter the recovery pilot")
    validate_recovery(sample)
    recipe = json.loads((sample / "evaluator/recipe.json").read_text())
    if recipe["recovery"].get("require_functional_test") and build.get("functional_test", {}).get("status") != "PASS":
        raise DatasetError("independent functional tests must pass before recovery")
    output.mkdir(parents=True)
    stage = tempfile.TemporaryDirectory(prefix="netx-recovery-")
    stage_root = Path(stage.name)
    work = stage_root / "work"
    shutil.copytree(sample / "agent", work)
    (stage_root / "runtime").mkdir()
    for target, source in RUNTIME.items():
        if target == 'netx_view.py' and not netx:
            continue
        shutil.copyfile(source, stage_root / "runtime" / target)
    if netx:
        toolroot = stage_root / "tools"
        shutil.copytree(ROOT / "netx", toolroot / "netx", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (toolroot / "bin").mkdir()
        entry = toolroot / "bin/netx"
        entry.write_text('#!/bin/sh\nexec /python-runtime/bin/python3.12 -m netx.api.cli "$@"\n')
        entry.chmod(0o755)
        subprocess.run(["git", "init", "-q", str(toolroot)], check=True)
        subprocess.run(["git", "add", "."], cwd=toolroot, check=True)
        subprocess.run(["git", "-c", "user.name=NetX", "-c", "user.email=local@netx", "commit", "-qm", "Isolated tool input"], cwd=toolroot, check=True)
    hashes = {name: sha256(work / name) for name in ("netlist.v", "cells.v", "contract.json")}
    prompt = PROMPT.replace('{seconds}', str(seconds)) + (NETX_PROMPT if netx else "")
    (output / "prompt.txt").write_text(prompt)
    # The wall deadline is the experimental budget. The proxy's high limits
    # are nonbinding, while its missing-usage checks remain active.
    proxy = BudgetProxy(output / "requests.jsonl", calls=1000000, output_tokens=None, retries=2, trust_env=False)

    class Upstream(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                with socket.create_connection(proxy.server.server_address, timeout=120) as upstream:
                    forward(self.request, upstream)
            except (OSError, ConnectionError):
                pass

    class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    provider = '{name="SequentialPilot",base_url="http://127.0.0.1:8787/v1",wire_api="responses",requires_openai_auth=false}'
    argv = ["/usr/bin/python3", "/runtime/bridge.py", "/agent/bin/codex", "--no-daemon", "-a", "never",
            "exec", "--ignore-user-config", "--ephemeral", "--json", "--skip-git-repo-check", "--color", "never",
            "--sandbox", "danger-full-access", "-m", model, "-c", 'model_provider="pilot"',
            "-c", "model_providers.pilot=" + provider, "-c", 'model_reasoning_effort="high"',
            "-c", 'web_search="disabled"', "-c", 'features.multi_agent=false', "-C", "/work", prompt]
    started = time.monotonic()
    row = {"sample": sample.name, "model": model, "effort": "high", "budget_seconds": seconds,
           "tools": "netx" if netx else "generic", "final_budget_seconds": final_seconds,
           "http_retry_limit": 2, "http_retry_scope": "502/503/504 before model output; within episode wall budget",
           "http_trust_environment": False,
           "isolation_profile": "opaque-staging-piped-stdio",
           "started_utc": datetime.now(timezone.utc).isoformat(), "input_hashes": hashes,
           "git_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
           "codex_version": subprocess.check_output(["codex", "--version"], text=True).strip()}
    submissions = Submissions(output, row, started)
    write_json(output / "episode.json", row)
    class Submit(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(10)
            try:
                body = self.rfile.readline(32 * 1024 * 1024 + 1)
                if len(body) > 32 * 1024 * 1024 or not body.endswith(b"\n"):
                    raise ValueError("submission too large or incomplete")
                body = json.loads(body)
                result = submissions.capture(body["rtl"], body.get("explanation", ""))
            except (ValueError, KeyError, TypeError) as exc:
                result = {"error": str(exc)}
            self.wfile.write(json.dumps(result).encode() + b"\n")
    reason = None
    with tempfile.TemporaryDirectory(prefix="netx-recovery-relay-") as directory:
        relay = Path(directory)
        server = UnixServer(str(relay / "api.sock"), Upstream)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        submit_server = UnixServer(str(relay / "submit.sock"), Submit)
        threading.Thread(target=submit_server.serve_forever, daemon=True).start()
        try:
            command = isolated_command(work, stage_root / "state", relay, argv)
            with (output / "events.jsonl").open("wb") as stdout, (output / "stderr.log").open("wb") as stderr:
                # Pipes keep semantic host output paths out of /proc/*/fd.
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           stdin=subprocess.DEVNULL, start_new_session=True)
                def drain(source, target):
                    written = 0
                    while data := source.read1(65536):
                        if written + len(data) > STREAM_BYTES:
                            proxy.stop_reason = 'recording_size_limit'
                            proxy.stop.set()
                            return
                        target.write(data); target.flush()
                        written += len(data)
                readers = [threading.Thread(target=drain, args=(source, target), daemon=True)
                           for source, target in ((process.stdout, stdout), (process.stderr, stderr))]
                for reader in readers:
                    reader.start()
                try:
                    next_storage_check = started + 15
                    while process.poll() is None:
                        if time.monotonic() >= next_storage_check:
                            try:
                                require_space(storage_root)
                                if tree_bytes(work) > CHECK_BYTES:
                                    raise OSError('recovery workspace exceeded 8 GiB')
                            except OSError:
                                reason = 'storage_limit'
                                proxy.cancelled.set()
                                break
                            next_storage_check = time.monotonic() + 15
                        if proxy.stop.is_set() or time.monotonic() - started >= seconds:
                            reason = proxy.stop_reason or "recovery_timeout"
                            if reason == 'recovery_timeout':
                                proxy.deadline_reached.set()
                            proxy.cancelled.set()
                            break
                        proxy.stop.wait(.25)
                finally:
                    stop(process)
                    for reader in readers:
                        reader.join(timeout=10)
            row["exit_code"] = process.returncode
            # Capture final text at process exit, before shutdown and final proof.
            if (work / "candidate.sv").is_file():
                submissions.capture((work / "candidate.sv").read_text(),
                                    (work / "explanation.txt").read_text() if (work / "explanation.txt").is_file() else "")
            row["recovery_seconds"] = time.monotonic() - started
        finally:
            proxy.close()
            server.shutdown(); server.server_close()
            submit_server.shutdown(); submit_server.server_close()
    row.update(termination=reason or ("completed" if row["exit_code"] == 0 else "infrastructure_error"),
               **proxy.usage())
    if netx:
        subprocess.run(["git", "add", "."], cwd=toolroot, check=True)
        subprocess.run(["git", "-c", "user.name=NetX", "-c", "user.email=local@netx", "commit", "--allow-empty", "-qm", "Tool changes at recovery end"], cwd=toolroot, check=True)
        subprocess.run(["git", "bundle", "create", str((output / "netx.bundle").resolve()), "--all"], cwd=toolroot, check=True)
    shutil.copytree(work, output / "work")
    stage.cleanup()
    work = output / "work"
    row["inputs_unchanged"] = all(sha256(work / name) == value for name, value in hashes.items())
    row["evaluation"] = {"success": False, "status": "no_candidate"}
    write_json(output / "episode.json", row)
    # A service-failed episode cannot establish recovery difficulty. Release
    # its worker for the bounded retry instead of spending the final-proof budget.
    if row['termination'] not in {'completed','recovery_timeout'} or not row['service_healthy']:
        row.update(evaluation={'success':False,'status':'excluded_episode'},final_seconds=0,
                   seconds=time.monotonic()-started)
        write_json(output/'episode.json',row)
        return row
    final_started = time.monotonic()
    if row["inputs_unchanged"]:
        for item in reversed(row["candidates"]):
            remaining = final_seconds - (time.monotonic() - final_started)
            if remaining <= 0:
                row["evaluation"] = {"success": False, "status": "final_budget_exhausted"}
                break
            digest = item["sha256"]
            # A final-work mapping is merely an untrusted proof proposal. Use it
            # only for the identical candidate, and prove its base and closure.
            proposed_map = None
            if ((work/'named_state_map.json').is_file() and (work/'candidate.sv').is_file()
                    and sha256(work/'candidate.sv') == digest):
                try:
                    value=json.loads((work/'named_state_map.json').read_text())
                    if isinstance(value,dict):proposed_map=value
                except (ValueError,OSError):
                    pass
            row["evaluation"] = check_candidate(sample, output / "candidates" / (digest + ".sv"),
                                                 output / "evaluation" / digest, timeout=remaining, skip_rejected=True,
                                                 named_state_map=proposed_map, allow_undef=True)
            if row['evaluation']['status'] == 'abstraction_review_required':
                # A proved behavioral candidate now needs coordinator review.
                # Earlier submissions remain available if that review rejects it.
                break
    row["final_seconds"] = time.monotonic() - final_started
    row["seconds"] = time.monotonic() - started
    write_json(output / "episode.json", row)
    return row


def run(samples: list[Path], output: Path, *, model=MODEL, workers=1, seconds=1800, netx=False, final_seconds=1800,
        service_attempts=3):
    storage_root = experiment_root(output)
    clean_completed(storage_root)
    require_space(storage_root)
    if not isolation_preflight(output / "isolation.json")["ok"]:
        raise DatasetError(f"input isolation unavailable; no model requests sent; see {output / 'isolation.json'}")
    def one(sample):
        for attempt in range(service_attempts):
            target = output / sample.name if attempt == 0 else output / f'retry-{attempt+1}' / sample.name
            if (target/'episode.json').is_file():
                row = json.loads((target/'episode.json').read_text())
                if 'termination' not in row:
                    print(sample.name, 'existing attempt still running', flush=True)
                    return row
            else:
                row = episode(sample, target, model=model, seconds=seconds, netx=netx, final_seconds=final_seconds)
            print(sample.name, row['termination'], row.get('evaluation',{}).get('status'), flush=True)
            retryable = row['termination'].startswith('provider_') or row['termination'] == 'transport_error'
            if row['termination'] in {'completed','recovery_timeout'} and not row.get('service_healthy', True):
                retryable = True
            if not retryable or attempt + 1 == service_attempts:
                return row
            # Restart with an empty context and the original inputs. Do not let
            # a peak-hour service interruption stop the remaining design pool.
            print(sample.name, f'service retry {attempt+2}/{service_attempts} after cooldown', flush=True)
            time.sleep(60)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(one, samples))
    clean_completed(storage_root)
    return rows
