"""Whole-DUT recovery with isolated tools and host-timestamped submissions."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import tempfile
import threading
import time

from benchmarks.dataset.builder import DatasetError, sha256, write_json
from benchmarks.dataset.recovery import recovery_input
from .model_proxy import BudgetProxy
from .namespace_bridge import forward
from .hard import HARD_SECONDS, PROTOCOL
from .storage import STREAM_BYTES, clean_completed, experiment_root, prune_recovery_work, require_space

ROOT = Path(__file__).resolve().parents[1]
MODEL = "gpt-6-astra"
RUNTIME = {"bridge.py": ROOT / "exp/namespace_bridge.py", "check.py": ROOT / "exp/public_check.py",
           "submit.py": ROOT / "exp/submit.py",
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
include shell, Python, Yosys/ABC and Icarus. For a local reset-based check use
python3 /runtime/check.py candidate.sv check-name [--timeout SECONDS] [--state-map
named_state_map.json] (60 seconds by default, at most 300); this helper has no
reference RTL or hidden state map. An unknown/timeout is not proof.
You may write your own analysis scripts, copy and modify the common checker,
change its timeout, and tune the generic tools. NetX is not part of the
generic-tools baseline.
Python dependencies are available with /python-runtime/bin/python3.12.
For a combinational contract, preserve all outputs for every allowed input
without adding state or latency.
Submit EVERY complete candidate immediately with:
python3 /runtime/submit.py candidate.sv
The host only records immutable contents; it returns no verdict and gives no
feedback on any submission. Judge candidates solely by your own checks against
netlist.v. The public checker also submits before checking. Submit even when an
online proof is unknown. Keep improving until your own checks prove a
functionally abstract candidate equivalent to the netlist.
Write explanation.txt identifying the functional operations,
state updates, control priorities and any residual low-level implementation.
If you derive a state correspondence for the common checker, save the proposed
mapping as named_state_map.json so independent verification can replay it. The
checker must prove this relation; supplying a mapping is not a proof by itself.
"""

NETX_MCP_PROMPT = """
This run adds the NetX MCP server (tools of server `netx`). load("netlist.v")
builds an arbitrary-state step view: each flip-flop becomes a 1-bit input word
named after its Q net and a `<q>.next` output word; ports keep their names and
the clock is not an input. `state` lists flip-flops in the index order that
named_state_map.json uses. `define` names an ordered word over any nets, `cone`
shows a word's fanin as labeled bit expressions, and `focus(targets, cuts)` makes
every other tool work on the cone of the targets with the cut words as free
inputs. Expressions are Verilog-like over input words. A `check` on the step
view holds for every current state, reachable or not; with cuts it holds for all
cut values, and a counterexample there may be unreachable. `presumed` means
simulation evidence only. No NetX result replaces the reset-based check of the
whole design. `state_map` writes named_state_map.json from state bits or defined
words to candidate register names; `check_candidate` runs the same check as
/runtime/check.py without submitting. Submission rules are unchanged.
"""
# The server runs inside the recovery sandbox from a read-only NetX copy; its
# dependencies come from the same mirrored site-packages as the shell's Python.
NETX_MCP = {"command": "/python-runtime/bin/python3.12", "args": ["-m", "netx.mcp_server"], "cwd": "/work",
            "env": {"PYTHONPATH": "/netx-mcp:/python-deps", "PYTHONDONTWRITEBYTECODE": "1",
                    "PATH": "/opt/oss-cad-suite/bin:/python-runtime/bin:/usr/bin:/bin"}}


class Submissions:
    def __init__(self, output, row, started, evaluate=None):
        self.output, self.row, self.started = output, row, started
        self.lock = threading.RLock()
        self.evaluate = evaluate
        self.pool = ThreadPoolExecutor(max_workers=4) if evaluate else None
        self.ready = threading.Event()
        row["candidates"] = []

    def save(self, **updates):
        with self.lock:
            self.row.update(updates)
            temporary = self.output/'episode.tmp'
            write_json(temporary, self.row)
            temporary.replace(self.output/'episode.json')

    def capture(self, rtl, explanation="", state_map=None):
        data = rtl.encode()
        digest = hashlib.sha256(data).hexdigest()
        with self.lock:
            for item in self.row["candidates"]:
                if item["sha256"] == digest:
                    return item
            elapsed = time.monotonic() - self.started
            if elapsed > self.row["budget_seconds"]:
                return {"error": "submissions are closed"}
            directory = self.output / "candidates"
            directory.mkdir(exist_ok=True)
            (directory / (digest + ".sv")).write_bytes(data)
            (directory / (digest + ".txt")).write_text(explanation)
            item = {"sha256": digest, "submitted_seconds": elapsed,
                    "submitted_utc": datetime.now(timezone.utc).isoformat(), 'status': 'submitted'}
            if isinstance(state_map, dict):
                write_json(directory/(digest+'.json'), state_map)
            self.row["candidates"].append(item)
            self.save()
            if self.pool:
                self.pool.submit(self._evaluate, item, state_map)
            return item

    def _evaluate(self, item, state_map):
        def phase(name):
            with self.lock:
                item[name+'_seconds'] = time.monotonic()-self.started
                item[name+'_utc'] = datetime.now(timezone.utc).isoformat()
                self.save()
        with self.lock:
            if time.monotonic()-self.started >= self.row['budget_seconds']:
                item['status'] = 'not_started_at_cutoff'
                self.save()
                return
            item['status'] = 'checking'
            phase('validation_started')
        digest = item['sha256']
        try:
            result = self.evaluate(self.output/'candidates'/(digest+'.sv'), self.output/'evaluation'/digest,
                                   state_map=state_map, on_phase=phase)
        except Exception as exc:
            result = {'success': False, 'status': 'checker_error', 'reason': str(exc),
                      'error_type': type(exc).__name__}
            if isinstance(exc, (TypeError, AttributeError, KeyError)):
                self.save(confirmed_code_bug=type(exc).__name__+': '+str(exc))
        phase('validation_ended')
        with self.lock:
            item['status'] = result['status']
            item['evaluation'] = {k: result[k] for k in ('success','status','reason','error_type') if k in result}
            if result.get('success'):
                item['answer_ready_seconds'] = time.monotonic()-self.started
                item['answer_ready_utc'] = datetime.now(timezone.utc).isoformat()
                if 'answer_ready_seconds' not in self.row:
                    self.row.update(answer_ready_seconds=item['answer_ready_seconds'],
                                    answer_ready_utc=item['answer_ready_utc'], accepted_sha256=digest,
                                    accepted_submitted_seconds=item['submitted_seconds'])
                self.ready.set()
            self.save()

    def finish(self):
        if self.pool:
            self.pool.shutdown(wait=True)


def mirror(source: Path, target: Path) -> Path:
    """Hard-link a read-only tree into the stage so bind sources reveal no host path.

    bwrap records each bind source in /proc/self/mountinfo. The editable NetX
    install and its dist-info only name the repository; the sandbox never needs them.
    """
    if not target.exists():
        shutil.copytree(source, target, symlinks=True, copy_function=os.link,
                        ignore=shutil.ignore_patterns("__editable__*", "netx-*.dist-info", "__pycache__"))
    return target


def isolated_command(work: Path, state: Path, relay: Path, argv: list[str]) -> list[str]:
    # The EDA distribution also ships a nonfunctional bwrap shell stub.
    # Use the user's installed runtime, which the preflight actually tests.
    search_path = str(Path.home() / ".local/bin") + os.pathsep + os.environ.get("PATH", "")
    bwrap, codex = shutil.which("bwrap", path=search_path), shutil.which("codex")
    if not bwrap or not codex:
        raise DatasetError("recovery requires bubblewrap and Codex CLI")
    stage = work.parent
    package = mirror(Path(codex).resolve().parents[1], stage / "mirror-agent")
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
        frozen = work.parent / "runtime" / target
        if frozen.is_file():
            source = frozen
        args += ["--ro-bind", str(source), "/runtime/" + target]
    python_root = mirror((ROOT / ".venv/bin/python").resolve().parents[1], stage / "mirror-python")
    site = mirror(next((ROOT / ".venv/lib").glob("python*/site-packages")), stage / "mirror-deps")
    args += ["--ro-bind", str(python_root), "/python-runtime", "--ro-bind", str(site), "/python-deps"]
    if (stage / "netx-mcp").is_dir():
        args += ["--ro-bind", str(stage / "netx-mcp"), "/netx-mcp"]
    args += ["--clearenv", "--setenv", "PATH", "/opt/oss-cad-suite/bin:/python-runtime/bin:/usr/bin:/bin",
             "--setenv", "PYTHONPATH", "/python-deps",
             "--setenv", "HOME", "/home/agent", "--setenv", "CODEX_HOME", "/codex",
             "--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--setenv", "LANG", "C.UTF-8",
             "--chdir", "/work", *argv]
    return args


def descendants(pid):
    """Host pids below pid; bwrap --new-session moves the sandbox out of our process group."""
    found, todo = [], [pid]
    while todo:
        for task in Path(f"/proc/{todo.pop()}/task").glob("*"):
            try:
                children = [int(c) for c in (task / "children").read_text().split()]
            except (OSError, ValueError):
                continue
            found += children
            todo += children
    return found


def stop(process, grace=5):
    """Let Codex finish its session file, then kill whatever remains."""
    if process.poll() is None:
        for pid in descendants(process.pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=grace)
        except subprocess.TimeoutExpired:
            pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait()


ROLLOUT = re.compile(r"rollout-[0-9T:-]+?-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:_[0-9a-f-]+)?\.jsonl")


def persist_sessions(codex_home, destination):
    """Copy every rollout segment of a finished Codex home; one record per thread."""
    threads = {}
    for path in sorted(Path(codex_home).glob("sessions/**/rollout-*.jsonl")):
        match = ROLLOUT.fullmatch(path.name)
        if not match:
            continue
        destination.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination / path.name)
        thread = threads.setdefault(match.group(1), {"thread_id": match.group(1), "files": [], "bytes": 0})
        thread["files"].append(path.name)
        thread["bytes"] += path.stat().st_size
    return list(threads.values())


def netx_mcp_overrides():
    """`-c` pairs that register the NetX server for one Codex run.

    Codex passes only a few environment variables to MCP servers, so the
    server environment is explicit. Under `-a never` a tool call needs an
    approve mode per tool, and the tool timeout covers a 300 s check.
    """
    from netx.api.ops import op_schemas
    tools = sorted(["load"] + [spec["name"] for spec in op_schemas()])
    pairs = [(f"mcp_servers.netx.{key}", NETX_MCP[key]) for key in ("command", "args", "cwd")]
    pairs += [(f"mcp_servers.netx.env.{key}", value) for key, value in NETX_MCP["env"].items()]
    pairs += [("mcp_servers.netx.enabled", True), ("mcp_servers.netx.required", True),
              ("mcp_servers.netx.startup_timeout_sec", 60), ("mcp_servers.netx.tool_timeout_sec", 330),
              ("mcp_servers.netx.enabled_tools", tools)]
    pairs += [(f"mcp_servers.netx.tools.{tool}.approval_mode", "approve") for tool in tools]
    return [(key, json.dumps(value)) for key, value in pairs]


def stage_netx(stage_root):
    shutil.copytree(ROOT / "netx", stage_root / "netx-mcp/netx", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))


def mcp_calls(events, truncated):
    """Completed MCP tool calls per tool and status from the exec event stream."""
    calls = {}
    with Path(events).open(errors="replace") as stream:
        for line in stream:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            item = event.get("item") or {}
            if event.get("type") == "item.completed" and item.get("type") == "mcp_tool_call":
                per_tool = calls.setdefault(item.get("tool", "?"), {})
                per_tool[item.get("status", "?")] = per_tool.get(item.get("status", "?"), 0) + 1
    return {"calls": calls, "complete": not truncated}


def drain_stream(source, target, limit):
    """Keep draining after the retained-log cap so logging never stops a run."""
    total = retained = 0
    while data := source.read1(65536):
        total += len(data)
        keep = data[:max(0, limit - retained)]
        if keep:
            target.write(keep)
            target.flush()
            retained += len(keep)
    return {"total_bytes": total, "retained_bytes": retained, "truncated": total > retained}


def codex_arguments(prompt, base_url, directory, *, model=MODEL, executable='/agent/bin/codex', sandbox='danger-full-access', overrides=()):
    # Sessions persist so each formal run can be reviewed; memories stay off so
    # persistence adds no background model requests or cross-run state. An
    # empty Codex home would otherwise fetch the plugin marketplace and offer
    # app tools, so those are off as well.
    provider = '{name="Recovery",base_url=' + json.dumps(base_url) + ',wire_api="responses",requires_openai_auth=false}'
    extra = [arg for key, value in overrides for arg in ('-c', f'{key}={value}')]
    features = [arg for name in ('multi_agent', 'memories', 'plugins', 'remote_plugin', 'apps')
                for arg in ('-c', f'features.{name}=false')]
    return [executable, '--no-daemon', '-a', 'never', 'exec', '--ignore-user-config',
            '--json', '--skip-git-repo-check', '--color', 'never', '--sandbox', sandbox, '-m', model,
            '-c', 'model_provider="pilot"', '-c', 'model_providers.pilot='+provider,
            '-c', 'model_reasoning_effort="high"', '-c', 'web_search="disabled"',
            *features, *extra, '-C', directory, prompt]


# Preflight fixture: one flip-flop behind library cells, enough to build a step
# view. The flop drives port q, so its state word is q_state.
PREFLIGHT_NETLIST = """module original(input clk, rst, a, output q);
wire d;
AND2 g0(.A(a), .B(nr), .Y(d));
NOT1 g1(.A(rst), .Y(nr));
DFF ff(.C(clk), .D(d), .Q(q));
endmodule
"""
PREFLIGHT_CELLS = """module AND2(input A, B, output Y); assign Y = A & B; endmodule
module NOT1(input A, output Y); assign Y = ~A; endmodule
module DFF(input C, D, output reg Q); always @(posedge C) Q <= D; endmodule
"""
PREFLIGHT_CONTRACT = {"clock": "clk", "candidate_top": "recovered", "input_constraints": [],
                      "ports": [{"name": "a", "direction": "input", "width": 1},
                                {"name": "q", "direction": "output", "width": 1}]}
MCP_PROBE = """import asyncio, json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
async def main():
    server = json.loads(SERVER)
    params = StdioServerParameters(command=server["command"], args=server["args"], cwd=server["cwd"], env=server["env"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = sorted(t.name for t in (await session.list_tools()).tools)
            loaded = await session.call_tool("load", {"path": "netlist.v"})
            cone = await session.call_tool("cone", {"word": "q_state.next"})
            print(json.dumps({"tools": tools, "load": json.loads(loaded.content[0].text),
                              "cone": json.loads(cone.content[0].text)}))
asyncio.run(main())
"""


def isolation_preflight(output: Path, netx=False) -> dict:
    """Fail before model requests if the host cannot enforce the input boundary.

    With `netx`, also start the NetX MCP server as Codex would inside the
    sandbox, list its tools, load a fixture step view, and let Codex parse
    the same server overrides.
    """
    with tempfile.TemporaryDirectory(prefix="netx-recovery-preflight-") as directory:
        root = Path(directory)
        work, relay = root / "work", root / "relay"
        work.mkdir(); relay.mkdir()
        (work / "netlist.v").write_text(PREFLIGHT_NETLIST)
        (work / "cells.v").write_text(PREFLIGHT_CELLS)
        (work / "contract.json").write_text(json.dumps(PREFLIGHT_CONTRACT))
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
            if netx and report["ok"]:
                stage_netx(root)
                probe = f"SERVER = {json.dumps(json.dumps(NETX_MCP))}\n" + MCP_PROBE
                proc = subprocess.run(isolated_command(work, root / "state", relay, ["/python-runtime/bin/python3.12", "-c", probe]),
                                      capture_output=True, text=True, timeout=120)
                server = json.loads(proc.stdout.splitlines()[-1]) if proc.returncode == 0 else {"stderr": proc.stderr[-4000:]}
                listing = subprocess.run(isolated_command(work, root / "state", relay, [
                    "/agent/bin/codex", "mcp", "list", "--json",
                    *[arg for key, value in netx_mcp_overrides() for arg in ("-c", f"{key}={value}")]]),
                    capture_output=True, text=True, timeout=60)
                expected = sorted(json.loads(dict(netx_mcp_overrides())["mcp_servers.netx.enabled_tools"]))
                report["netx_mcp"] = {"server": server, "codex_mcp_list": listing.stdout[-4000:] or listing.stderr[-4000:]}
                report["ok"] = (server.get("tools") == expected and server.get("load", {}).get("state_bits") == 1
                                and server.get("cone", {}).get("bits") == [{"bit": 0, "expr": "(a & ~rst)"}]
                                and listing.returncode == 0 and '"netx"' in listing.stdout)
        except (OSError, DatasetError, subprocess.TimeoutExpired, ValueError) as exc:
            report = {"ok": False, "reason": str(exc), "model_requests": 0}
    write_json(output, report)
    return report


def episode(sample: Path, output: Path, *, model=MODEL, seconds=HARD_SECONDS, netx=False, final_seconds=300, service_attempts=3, model_slots=None,
            prompt=None, evaluate=None, protocol=PROTOCOL, seed_files=None, retry_seconds=1, input_check=recovery_input):
    """One recovery flow. By default a whole-DUT recovery screened against the
    reference RTL; another task supplies its prompt, `evaluate(candidate,
    destination, state_map=, on_phase=)` for submissions, and `seed_files`
    {name: path} copied writable into the workspace; `input_check(sample)`
    rejects an input that is not the prepared one. After the k-th service
    failure the flow waits retry_seconds * 2**(k-1) (or the provider's
    Retry-After) on the same clock."""
    if output.exists():
        raise DatasetError(f"episode exists; no implicit retry: {output}")
    storage_root = experiment_root(output.parent)
    require_space(storage_root)
    input_check(sample)
    output.mkdir(parents=True)
    stage = tempfile.TemporaryDirectory(prefix="netx-recovery-")
    stage_root = Path(stage.name)
    work = stage_root / "work"
    shutil.copytree(sample / "agent", work)
    for name, source in (seed_files or {}).items():
        shutil.copyfile(source, work / name)
    (stage_root / "runtime").mkdir()
    for target, source in RUNTIME.items():
        shutil.copyfile(source, stage_root / "runtime" / target)
    if netx:
        stage_netx(stage_root)
    hashes = {name: sha256(work / name) for name in ("netlist.v", "cells.v", "contract.json")}
    prompt = prompt or PROMPT + (NETX_MCP_PROMPT if netx else "")
    (output / "prompt.txt").write_text(prompt)
    source_diff = subprocess.check_output(["git", "diff", "HEAD", "--", "exp", "benchmarks", "netx"], cwd=ROOT)
    if model_slots:
        model_slots.acquire()
    slot_held = model_slots is not None
    def release_slot():
        nonlocal slot_held
        if slot_held:
            model_slots.release()
            slot_held = False
    started = time.monotonic()
    row = {"sample": sample.name, "sample_path": str(sample.resolve()),
           "runner_pid": os.getpid(),
           "model": model, "effort": "high", "budget_seconds": seconds, "protocol": protocol,
           "service_attempts": service_attempts, "retry_seconds": retry_seconds,
           "deadline_disclosed": False, "tools": "netx-mcp" if netx else "generic",
           "feedback_policy": "submission-sha256-only",
           "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
           "verification_budget_seconds": 300, "attempts": [], "input_hashes": hashes,
           "started_utc": datetime.now(timezone.utc).isoformat(),
           "git_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
           "working_tree_dirty": bool(source_diff),
           "working_tree_diff_sha256": hashlib.sha256(source_diff).hexdigest(),
           "codex_version": subprocess.check_output(["codex", "--version"], text=True).strip(),
           "isolation_profile": "opaque-staging-piped-stdio"}
    if evaluate is None:
        from .reference_check import screen_candidate
        evaluate = lambda candidate, destination, **kw: screen_candidate(sample, candidate, destination, **kw)
    submissions = Submissions(output, row, started, evaluate=evaluate)
    submissions.save()
    proxy = None

    class Upstream(socketserver.BaseRequestHandler):
        def handle(self):
            try:
                with socket.create_connection(proxy.server.server_address, timeout=120) as upstream:
                    forward(self.request, upstream)
            except (OSError, ConnectionError):
                pass

    class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True

    class Submit(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(10)
            try:
                body = self.rfile.readline(32 * 1024 * 1024 + 1)
                if len(body)>32 * 1024 * 1024 or not body.endswith(b"\n"):
                    raise ValueError("submission too large or incomplete")
                body = json.loads(body)
                # The host's verdicts come from the hidden reference RTL; recovery
                # must never observe them, so a submission is only acknowledged.
                item = submissions.capture(body["rtl"], body.get("explanation", ""), body.get("state_map"))
                reply = {k: item[k] for k in ('sha256', 'error') if k in item}
            except (ValueError, KeyError, TypeError) as exc:
                reply = {"error": str(exc)}
            self.wfile.write(json.dumps(reply).encode()+b"\n")

    reason, api_failures, model_end = None, 0, 0
    with tempfile.TemporaryDirectory(prefix="netx-recovery-relay-") as directory:
        relay = Path(directory)
        server = UnixServer(str(relay/"api.sock"), Upstream)
        submit_server = UnixServer(str(relay/"submit.sock"), Submit)
        for listener in (server, submit_server):
            threading.Thread(target=listener.serve_forever, daemon=True).start()
        try:
            while time.monotonic()-started < seconds:
                index = len(row['attempts'])+1
                attempt = {'index': index, 'started_seconds': time.monotonic()-started,
                           'started_utc': datetime.now(timezone.utc).isoformat()}
                row['attempts'].append(attempt)
                submissions.save()
                suffix = '' if index == 1 else '-'+str(index)
                proxy = BudgetProxy(output/('requests'+suffix+'.jsonl'), calls=1000000,
                                    output_tokens=None, retries=0, trust_env=False)
                continuation = ''
                if index>1:
                    continuation = '\nContinue from your existing working files after the transport interruption. Judge correctness only by your own checks against netlist.v.'
                argv = ["/usr/bin/python3", "/runtime/bridge.py",
                        *codex_arguments(prompt+continuation, "http://127.0.0.1:8787/v1", "/work", model=model,
                                         overrides=netx_mcp_overrides() if netx else ())]
                command = isolated_command(work, stage_root/("state"+suffix), relay, argv)
                attempt_reason = None
                streams = {}
                try:
                    with (output/('events'+suffix+'.jsonl')).open('wb') as stdout, (output/('stderr'+suffix+'.log')).open('wb') as stderr:
                        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                   stdin=subprocess.DEVNULL, start_new_session=True)
                        def drain(source, target):
                            streams[Path(target.name).name] = drain_stream(source, target, STREAM_BYTES)
                        readers = [threading.Thread(target=drain, args=(s,t), daemon=True)
                                   for s,t in ((process.stdout,stdout),(process.stderr,stderr))]
                        for reader in readers:
                            reader.start()
                        try:
                            while process.poll() is None:
                                if time.monotonic()-started >= seconds:
                                    attempt_reason = 'recovery_timeout'
                                    proxy.deadline_reached.set()
                                    proxy.cancelled.set()
                                    break
                                if proxy.stop.is_set():
                                    attempt_reason = proxy.stop_reason or 'transport_error'
                                    proxy.cancelled.set()
                                    break
                                proxy.stop.wait(.1)
                        finally:
                            # The model is cut off here; the stop grace only
                            # lets Codex close its session file.
                            model_end = time.monotonic()-started
                            stop(process)
                            if attempt_reason in {'answer_ready','recovery_timeout'}:
                                release_slot()
                            for reader in readers:
                                reader.join(timeout=10)
                    if (work/'candidate.sv').is_file():
                        proposal = None
                        try:
                            if (work/'named_state_map.json').is_file():
                                proposal = json.loads((work/'named_state_map.json').read_text())
                        except ValueError:
                            pass
                        submissions.capture((work/'candidate.sv').read_text(),
                                            (work/'explanation.txt').read_text() if (work/'explanation.txt').exists() else "",
                                            proposal)
                finally:
                    proxy.close()
                    attempt['sessions'] = {'directory': f'sessions/attempt-{index}',
                                           'threads': persist_sessions(stage_root/("state"+suffix), output/'sessions'/f'attempt-{index}')}
                attempt.update(ended_seconds=time.monotonic()-started,
                               ended_utc=datetime.now(timezone.utc).isoformat(), exit_code=process.returncode,
                               termination=attempt_reason or ('completed' if process.returncode==0 else 'model_process_error'),
                               stream_capture=streams, **proxy.usage())
                if netx:
                    attempt['mcp'] = mcp_calls(output/('events'+suffix+'.jsonl'),
                                               streams.get('events'+suffix+'.jsonl', {}).get('truncated', True))
                submissions.save(model_ended_seconds=model_end)
                reason = attempt['termination']
                if reason in {'answer_ready', 'recovery_timeout'}:
                    break
                if not attempt['model_calls']:
                    break
                if reason.startswith('provider_') or reason=='transport_error':
                    api_failures += 1
                    if api_failures>=service_attempts:
                        reason = 'api_retries_exhausted'
                        break
                    # Same clock, same working files, including the retry wait.
                    delay = min(max(retry_seconds * 2**(api_failures-1), attempt.get('retry_after_seconds',0)),
                                max(0, seconds-(time.monotonic()-started)))
                    attempt['retry_wait_seconds'] = delay
                    submissions.save()
                    time.sleep(delay)
                    continue
                # Normal model completion never causes a host-verdict-driven
                # restart, reminder, or other feedback into the recovery context.
                break
            if time.monotonic()-started >= seconds and not submissions.ready.is_set():
                reason = 'recovery_timeout'
        finally:
            for listener in (server, submit_server):
                listener.shutdown()
                listener.server_close()
            release_slot()
    # Already-started checks finish; queued checks cannot start after cutoff.
    submissions.finish()
    ended = time.monotonic()-started
    if submissions.ready.is_set():
        reason = 'answer_ready' if row['answer_ready_seconds']<=seconds else 'recovery_timeout'
    attempts = row['attempts']
    submissions.save(
        termination=reason or 'model_finished_without_answer',
        recovery_seconds=model_end, seconds=row.get('answer_ready_seconds', ended),
        flow_ended_seconds=ended, ended_utc=datetime.now(timezone.utc).isoformat(),
        final_seconds=max(0, ended-model_end),
        model_calls=sum(a['model_calls'] for a in attempts),
        input_tokens=sum(a['input_tokens'] for a in attempts),
        output_tokens=sum(a['output_tokens'] for a in attempts),
        usage_complete=all(a['usage_complete'] for a in attempts),
        service_healthy=all(a['service_healthy'] for a in attempts),
        api_failures=sum(a.get('service_errors',0) or int((a.get('stop_reason') or '').startswith('provider_')
                         or a.get('stop_reason')=='transport_error') for a in attempts),
        exit_code=attempts[-1]['exit_code'] if attempts else None,
        stream_capture=attempts[-1]['stream_capture'] if attempts else {},
        inputs_unchanged=all(sha256(work/name)==value for name,value in hashes.items()),
        evaluation={'success':submissions.ready.is_set(), 'status':reason or 'no_qualified_answer'})
    prune_recovery_work(work)
    shutil.copytree(work, output/'work', symlinks=True)
    stage.cleanup()
    return row


def run(samples: list[Path], output: Path, *, model=MODEL, workers=1, seconds=HARD_SECONDS, netx=False,
        final_seconds=300, service_attempts=3, publish_hard=False):
    storage_root = experiment_root(output)
    clean_completed(storage_root)
    require_space(storage_root)
    if not isolation_preflight(output/"isolation.json", netx=netx)['ok']:
        raise DatasetError("input isolation unavailable; no model requests sent")
    model_slots = threading.Semaphore(workers)
    def one(sample):
        from .hard import decision, publish
        # One fresh replay after a service-failed flow; both clocks and all
        # failed durations remain separate in the existing episode records.
        for replay in range(2):
            target = output/sample.name if replay==0 else output/'service-retry'/sample.name
            if (target/'episode.json').is_file():
                row = json.loads((target/'episode.json').read_text())
            else:
                try:
                    row = episode(sample, target, model=model, seconds=seconds, netx=netx,
                                  final_seconds=final_seconds, service_attempts=service_attempts, model_slots=model_slots)
                except DatasetError as exc:
                    # Excluded inputs (e.g. clock used as data) never start a model run.
                    print(sample.name, 'excluded:', exc, flush=True)
                    return {'sample': sample.name, 'termination': 'excluded', 'reason': str(exc)}
            clean_completed(storage_root)
            verdict = decision(sample,target) if (target/'episode.json').is_file() else {'status':'not_run'}
            if verdict['status']!='service_failure':
                break
            print(sample.name, 'service_failure; fresh replay' if replay==0 else 'service_failure; moving on', flush=True)
        if publish_hard:
            from .storage import verification_lock
            destination=ROOT/'data/benchmarks/hard'
            if decision(sample,target)['status']=='hard':
                with verification_lock(destination,wait=True):
                    existing={p.read_text().split('// END CONTRACT\n',1)[-1] for p in destination.glob('*/*/netlist.v')}
                    if (sample/'agent/netlist.v').read_text() not in existing:
                        publish(sample,target,destination)
        print(sample.name, row.get('termination', 'running'), row.get('answer_ready_seconds'), flush=True)
        return row
    rows=[]
    # Completed model slots move to the next mother while checks finish.
    with ThreadPoolExecutor(max_workers=2*workers) as pool:
        for future in as_completed([pool.submit(one,sample) for sample in samples]):
            rows.append(future.result())
    clean_completed(storage_root)
    # Source cost elaboration can hold the interpreter for a long time. Keep
    # it outside live recovery/verification callbacks in this process.
    from .hard import write_results
    from .sessions import publish as publish_sessions
    write_results(storage_root)
    publish_sessions(output)
    return rows
