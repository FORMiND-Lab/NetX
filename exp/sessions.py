"""List the Codex sessions retained in a run and register them with the local Codex App.

Every formal Codex run (recovery attempt or abstraction review) keeps its
rollout under ``.../sessions/`` inside the run. Registration copies those files
into the host Codex home and indexes them only through the official app-server
API; the app's databases are never written directly. Registered threads get a
descriptive name, memory disabled (review sessions contain the hidden
reference RTL) and one sidebar section per run.
"""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

from .recovery import ROLLOUT

CODEX_HOME = Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex")))


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def discover(run):
    """One record per thread: role, owning episode, label and rollout files."""
    run = Path(run).resolve()
    threads = {}
    for path in sorted(run.rglob("rollout-*.jsonl")):
        match = ROLLOUT.fullmatch(path.name)
        if not match or "sessions" not in path.relative_to(run).parts:
            continue
        episode = next((p for p in path.parents if (p / "episode.json").is_file()), None)
        # Reviews live in <evaluation or screen dir>/semantic/sessions/, recovery
        # attempts in <episode>/sessions/attempt-N/.
        anchor = "semantic" if "semantic" in path.relative_to(run).parts else "sessions"
        container = next(p for p in path.parents if p.name == anchor).parent
        owner = (episode or container).relative_to(run).as_posix()
        if anchor == "semantic":
            label = "review " + container.name[:12] if episode else "review"
        else:
            label = path.parent.name if path.parent.name != "sessions" else "session"
        record = threads.setdefault(match.group(1), {"thread_id": match.group(1), "owner": owner,
                                                     "label": label, "files": []})
        record["files"].append(path)
    return list(threads.values())


def host_copy(path):
    """Target in the Codex home, dated from the rollout file name."""
    day = path.name.split("-", 4)
    return CODEX_HOME / "sessions" / day[1] / day[2] / day[3][:2] / path.name


class AppServer:
    """Minimal JSON-RPC client for a short-lived `codex app-server` on stdio."""

    def __init__(self):
        self.process = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True)
        self.next_id = 0
        self.call("initialize", {"clientInfo": {"name": "netx-sessions", "version": "1"},
                                 "capabilities": {"experimentalApi": True}})
        self.send({"jsonrpc": "2.0", "method": "initialized"})

    def send(self, message):
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def call(self, method, params):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params})
        for line in self.process.stdout:
            message = json.loads(line)
            if message.get("id") == self.next_id:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message.get("result") or {}
        raise RuntimeError(f"{method}: app-server closed")

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.kill()


def section_id(server, name):
    for section in server.call("threadSection/list", {}).get("data", []):
        if section["name"] == name:
            return section["id"]
    return server.call("threadSection/create", {"name": name})["section"]["id"]


def register(run, threads):
    """Copy, index, name and file each thread; never overwrite a different file."""
    for thread in threads:
        for path in thread["files"]:
            target = host_copy(path)
            if target.exists():
                if digest(target) != digest(path):
                    raise RuntimeError(f"refusing to overwrite a different session file: {target}")
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    server = AppServer()
    try:
        section = section_id(server, f"NetX {Path(run).resolve().name}")
        for thread in threads:
            server.call("thread/read", {"threadId": thread["thread_id"]})
            server.call("thread/name/set", {"threadId": thread["thread_id"],
                                            "name": f"NetX {thread['owner']} {thread['label']}"})
            server.call("thread/memoryMode/set", {"threadId": thread["thread_id"], "mode": "disabled"})
            server.call("thread/section/move", {"threadId": thread["thread_id"], "sectionId": section})
            thread["registered"] = True
    finally:
        server.close()


def sessions(run, *, register_threads=False):
    threads = discover(run)
    if register_threads:
        register(run, threads)
    rows = []
    for thread in threads:
        copied = all(host_copy(p).is_file() and digest(host_copy(p)) == digest(p) for p in thread["files"])
        rows.append({"thread_id": thread["thread_id"], "owner": thread["owner"], "label": thread["label"],
                     "link": f"codex://threads/{thread['thread_id']}", "files": len(thread["files"]),
                     "in_codex_home": copied})
    return rows
