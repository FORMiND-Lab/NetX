"""Hermetic Codex CLI runner for LOCA agents with deep-link session persistence.

Key invariants (AGENTS.md §2):
  - Default model: `gpt-6.2-astra` with `model_reasoning_effort = "high"`.
  - NEVER passes `--ephemeral` so Codex writes rollout JSONL files and preserves
    clickable `codex://threads/<thread_id>` deep links.
  - Dynamically loads `[model_providers.tbd]` from host `~/.codex/config.toml`
    (never hardcodes secrets).
  - Enforces process-group cleanup and RSS watchdog via `resources.py`.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib

from netx.verify.resource_guard import make_child_preexec
from .resources import kill_session, _session_rss_mb

CODEX_BIN = Path(os.environ.get("CODEX_BIN", "/home/xudong/.local/bin/codex"))
HOST_CODEX_DIR = Path(os.environ.get("HOST_CODEX_HOME", str(Path.home() / ".codex")))
HOST_CODEX_CFG = HOST_CODEX_DIR / "config.toml"
HOST_MODELS_CACHE = HOST_CODEX_DIR / "models_cache.json"

_ROLLOUT_RE = re.compile(
    r"rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-([0-9a-fA-F-]{36})\.jsonl"
)


@dataclass
class CodexRunResult:
    ok: bool
    returncode: int
    timed_out: bool
    oom_killed: bool
    elapsed_s: float
    thread_id: str | None
    codex_link: str | None
    last_message: str
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_output_tokens: int
    turns: int
    codex_home: str
    trajectory_log: str

    def to_dict(self) -> dict:
        return asdict(self)


def _toml_val(val) -> str:
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return repr(val)
    if isinstance(val, str):
        return json.dumps(val)
    if isinstance(val, list):
        return "[" + ", ".join(_toml_val(x) for x in val) + "]"
    raise TypeError(f"Unsupported TOML value: {type(val)}")


def _model_in_cache(model: str, cache_path: Path) -> bool:
    if not cache_path.is_file():
        return False
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        models = data.get("models") if isinstance(data, dict) else data
        if isinstance(models, list):
            return any(isinstance(m, dict) and m.get("slug") == model for m in models)
    except Exception:
        pass
    return False


def build_isolated_codex_config(
    *,
    model: str = "gpt-6.2-astra",
    reasoning: str = "high",
    models_cache_override: str | None = None,
) -> str:
    """Build an isolated config.toml reusing host `[model_providers.tbd]` dynamically."""
    host_cfg = tomllib.loads(HOST_CODEX_CFG.read_text(encoding="utf-8"))
    tbd = host_cfg["model_providers"]["tbd"]
    lines = [
        f"model = {_toml_val(model)}",
        'model_provider = "tbd"',
        f"model_reasoning_effort = {_toml_val(reasoning)}",
        'web_search = "disabled"',
    ]
    if models_cache_override:
        lines.append(f"model_catalog_json = {_toml_val(models_cache_override)}")
    elif _model_in_cache(model, HOST_MODELS_CACHE):
        lines.append(f"model_catalog_json = {_toml_val(str(HOST_MODELS_CACHE))}")
    lines += [
        "",
        "[features]",
        "memories = false",
        "plugins = false",
        "remote_plugin = false",
        "apps = false",
        "",
        "[model_providers.tbd]",
    ]
    auth_block = None
    for k, v in tbd.items():
        if k == "auth" and isinstance(v, dict):
            auth_block = v
        else:
            lines.append(f"{k} = {_toml_val(v)}")
    if auth_block is not None:
        lines += ["", "[model_providers.tbd.auth]"]
        for k, v in auth_block.items():
            lines.append(f"{k} = {_toml_val(v)}")
    return "\n".join(lines) + "\n"


def _extract_thread_id(traj_log: Path, codex_home: Path) -> str | None:
    if traj_log.is_file():
        try:
            with traj_log.open("r", encoding="utf-8", errors="replace") as fh:
                for idx, raw in enumerate(fh):
                    if idx > 40:
                        break
                    s = raw.strip()
                    if not s:
                        continue
                    ev = json.loads(s)
                    if ev.get("type") == "thread.started" and isinstance(ev.get("thread_id"), str):
                        return ev["thread_id"]
        except Exception:
            pass
    if codex_home.is_dir():
        for p in sorted(codex_home.rglob("rollout-*.jsonl")):
            m = _ROLLOUT_RE.fullmatch(p.name)
            if m:
                return m.group(1)
    return None


def _parse_usage_and_last_message(traj_log: Path, codex_home: Path) -> tuple[dict[str, int], str]:
    inp = cached = out = reas = turns = 0
    last_msg = ""
    if traj_log.is_file():
        try:
            with traj_log.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    s = raw.strip()
                    if not s:
                        continue
                    try:
                        ev = json.loads(s)
                    except Exception:
                        continue
                    etype = ev.get("type")
                    if etype == "turn.completed":
                        turns += 1
                        u = ev.get("usage") or {}
                        inp += int(u.get("input_tokens") or 0)
                        cached += int(u.get("cached_input_tokens") or 0)
                        out += int(u.get("output_tokens") or 0)
                        reas += int(u.get("reasoning_output_tokens") or 0)
                    elif etype == "item.completed":
                        item = ev.get("item") or {}
                        if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                            last_msg = item["text"]
        except Exception:
            pass

    # Prefer cumulative token_count from rollout JSONL for reasoning_output_tokens if present
    best_total_reas = reas
    for p in sorted(codex_home.rglob("rollout-*.jsonl")):
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    if "token_count" not in raw:
                        continue
                    ev = json.loads(raw)
                    info = (ev.get("payload") or {}).get("info") or {}
                    tu = info.get("total_token_usage") or {}
                    if tu:
                        r_val = int(tu.get("reasoning_output_tokens") or 0)
                        if r_val > best_total_reas:
                            best_total_reas = r_val
        except Exception:
            continue
    return (
        {
            "input_tokens": inp,
            "cached_input_tokens": cached,
            "output_tokens": out,
            "reasoning_output_tokens": best_total_reas,
            "turns": turns,
        },
        last_msg,
    )


def run_codex_worker(
    *,
    prompt: str,
    work_dir: Path,
    session_dir: Path,
    model: str = "gpt-6.2-astra",
    reasoning: str = "high",
    timeout_s: float = 300.0,
    mem_limit_mb: float = 6144.0,
    extra_env: dict[str, str] | None = None,
) -> CodexRunResult:
    """Execute one isolated `codex exec` worker WITHOUT `--ephemeral`."""
    work_dir = Path(work_dir).resolve()
    session_dir = Path(session_dir).resolve()
    work_dir.mkdir(parents=True, exist_ok=True)
    session_dir.mkdir(parents=True, exist_ok=True)

    # Place HOME and CODEX_HOME inside the opaque parent directory of work_dir
    # during execution so environment variables never leak benchmark or repo paths.
    opaque_root = work_dir.parent
    opaque_home = opaque_root / "_home"
    opaque_codex_home = opaque_home / ".codex"
    opaque_codex_home.mkdir(parents=True, exist_ok=True)

    # Detect outer bubblewrap (`bwrap`) for true OS-level read isolation:
    # hides `/home`, `/mnt`, `/root`, and unrelated `/tmp` directories so the worker cannot
    # read host repos or benchmark sources even though Codex `-s workspace-write` allows reads.
    bwrap_bin = shutil.which("bwrap") or (
        "/home/xudong/.local/bin/bwrap" if Path("/home/xudong/.local/bin/bwrap").is_file() else None
    )
    codex_real = CODEX_BIN.resolve() if CODEX_BIN.exists() else CODEX_BIN
    codex_pkg_root = codex_real.parent.parent
    use_bwrap = bool(
        bwrap_bin
        and Path(bwrap_bin).is_file()
        and (codex_pkg_root / "bin" / "codex").is_file()
    )

    models_cache_arg: str | None = None
    if _model_in_cache(model, HOST_MODELS_CACHE):
        try:
            local_cache = opaque_codex_home / "models_cache.json"
            shutil.copy2(str(HOST_MODELS_CACHE), str(local_cache))
            models_cache_arg = "/var/tmp/_nx_home/.codex/models_cache.json" if use_bwrap else str(local_cache)
        except OSError:
            models_cache_arg = None

    (opaque_codex_home / "config.toml").write_text(
        build_isolated_codex_config(
            model=model,
            reasoning=reasoning,
            models_cache_override=models_cache_arg,
        ),
        encoding="utf-8",
    )

    codex_home = session_dir / "codex_home"
    traj_log = session_dir / "trajectory.jsonl"
    stderr_log = session_dir / "codex_stderr.log"

    # Build clean isolated environment (zero host repo or benchmark path leakage)
    (work_dir / "_tmp").mkdir(parents=True, exist_ok=True)
    if use_bwrap:
        inner_home = "/var/tmp/_nx_home"
        inner_codex_home = "/var/tmp/_nx_home/.codex"
        opaque_bin = opaque_root / "_bin"
        py_root = Path(sys.base_prefix).resolve()
        env = {
            "HOME": inner_home,
            "USER": "worker",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "CODEX_HOME": inner_codex_home,
            "TMPDIR": str((work_dir / "_tmp").resolve()),
            "PATH": f"/var/tmp/_nx_py/bin:{opaque_bin}:/var/tmp/_nx_pkg/bin:/var/tmp/_nx_bwrap:/opt/oss-cad-suite/bin:/usr/local/bin:/usr/bin:/bin",
        }
        if extra_env:
            for k, v in extra_env.items():
                if k == "PATH":
                    # Preserve non-/home PATH entries (e.g. opaque_bin) alongside bwrap mounts
                    clean_parts = [p for p in v.split(os.pathsep) if p and not p.startswith("/home/")]
                    merged = [
                        "/var/tmp/_nx_py/bin",
                        str(opaque_bin),
                        "/var/tmp/_nx_pkg/bin",
                        "/var/tmp/_nx_bwrap",
                        *clean_parts,
                    ]
                    env["PATH"] = os.pathsep.join(dict.fromkeys(merged))
                else:
                    env[k] = v
        # IMPORTANT: NEVER pass `--ephemeral` so Codex persists rollout sessions & deep links!
        # Outer bwrap hides `/home`, `/mnt`, `/root`, and other `/tmp` dirs (100% read isolation);
        # inner Codex `-s workspace-write` blocks outbound network & writes outside `work_dir`.
        cmd = [
            str(Path(bwrap_bin).resolve()),
            "--ro-bind", "/", "/",
            "--dev", "/dev",
            "--proc", "/proc",
            "--tmpfs", "/home",
            "--tmpfs", "/mnt",
            "--tmpfs", "/root",
            "--tmpfs", "/tmp",
            "--tmpfs", "/var/tmp",
            "--bind", str(opaque_root), str(opaque_root),
            "--bind", str(opaque_home), inner_home,
            "--ro-bind", str(codex_pkg_root), "/var/tmp/_nx_pkg",
            "--ro-bind", str(Path(bwrap_bin).resolve()), "/var/tmp/_nx_bwrap/bwrap",
            "--ro-bind", str(py_root), "/var/tmp/_nx_py",
            "--chdir", str(work_dir),
            "--",
            "/var/tmp/_nx_pkg/bin/codex",
            "exec",
            "--json",
            "--skip-git-repo-check",
            "-s",
            "workspace-write",
            "-C",
            str(work_dir),
            prompt,
        ]
    else:
        env = {
            "HOME": str(opaque_home),
            "USER": os.environ.get("USER", "xudong"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "CODEX_HOME": str(opaque_codex_home),
            "TMPDIR": str((work_dir / "_tmp").resolve()),
            "PATH": "/opt/oss-cad-suite/bin:/home/xudong/.local/bin:/usr/local/bin:/usr/bin:/bin",
        }
        if extra_env:
            env.update(extra_env)

        # IMPORTANT: NEVER pass `--ephemeral` so Codex persists rollout sessions & deep links!
        # Use `-s workspace-write` (never `--dangerously-bypass-approvals-and-sandbox`) so agent
        # shell commands are strictly offline (zero outbound network / GitHub fetch) and cannot
        # write outside `work_dir`.
        cmd = [
            str(CODEX_BIN),
            "exec",
            "--json",
            "--skip-git-repo-check",
            "-s",
            "workspace-write",
            "-C",
            str(work_dir),
            prompt,
        ]

    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=str(work_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
        preexec_fn=make_child_preexec(oom_score_adj=500, start_new_session=True),
    )

    err_lines: list[str] = []

    def _drain_err() -> None:
        assert proc.stderr is not None
        for ln in proc.stderr:
            if len(err_lines) < 500:
                err_lines.append(ln)

    def _drain_out() -> None:
        assert proc.stdout is not None
        with traj_log.open("w", encoding="utf-8") as fh:
            for raw in proc.stdout:
                s = raw.strip()
                if not s:
                    continue
                ts = round(time.monotonic() - t0, 3)
                try:
                    obj = json.loads(s)
                except Exception:
                    obj = {"type": "raw", "text": s}
                obj["_t_s"] = ts
                fh.write(json.dumps(obj, ensure_ascii=False) + "\n")
                fh.flush()

    t_out = threading.Thread(target=_drain_out, daemon=True)
    t_err = threading.Thread(target=_drain_err, daemon=True)
    t_out.start()
    t_err.start()

    timed_out = False
    oom_killed = False
    deadline = t0 + max(10.0, float(timeout_s))
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            try:
                proc.wait(timeout=min(1.0, rem))
                break
            except subprocess.TimeoutExpired:
                if mem_limit_mb > 0 and _session_rss_mb(proc.pid) > mem_limit_mb:
                    oom_killed = True
                    break
        if timed_out or oom_killed:
            kill_session(proc.pid)
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        t_out.join(timeout=3.0)
        t_err.join(timeout=2.0)
    except BaseException:
        kill_session(proc.pid)
        raise

    stderr_log.write_text("".join(err_lines), encoding="utf-8")
    elapsed = round(time.monotonic() - t0, 3)
    rc = proc.returncode if proc.returncode is not None else -9

    # Persist ONLY `sessions/` (rollout-*.jsonl for deep links) from opaque_codex_home.
    # Never copy `codex_home/tmp/` (~900MB per worker!), `config.toml`, or sqlite WALs.
    if codex_home.exists():
        shutil.rmtree(codex_home, ignore_errors=True)
    src_sessions = opaque_codex_home / "sessions"
    if src_sessions.is_dir():
        shutil.copytree(src_sessions, codex_home / "sessions", dirs_exist_ok=True)
    shutil.rmtree(opaque_home, ignore_errors=True)

    thread_id = _extract_thread_id(traj_log, codex_home)
    codex_link = f"codex://threads/{thread_id}" if thread_id else None
    usage, last_msg = _parse_usage_and_last_message(traj_log, codex_home)

    return CodexRunResult(
        ok=(rc == 0 and not timed_out and not oom_killed),
        returncode=rc,
        timed_out=timed_out,
        oom_killed=oom_killed,
        elapsed_s=elapsed,
        thread_id=thread_id,
        codex_link=codex_link,
        last_message=last_msg,
        input_tokens=usage["input_tokens"],
        cached_input_tokens=usage["cached_input_tokens"],
        output_tokens=usage["output_tokens"],
        reasoning_output_tokens=usage["reasoning_output_tokens"],
        turns=usage["turns"],
        codex_home=str(codex_home),
        trajectory_log=str(traj_log),
    )


def publish_codex_sessions(out_root: str | Path, section_prefix: str = "NetX-LOCA") -> list[dict]:
    """Copy persisted rollouts into host `~/.codex/sessions`, register via `codex app-server`,
    and write clickable `codex://threads/<thread_id>` links to `sessions.md`.
    """
    out_root = Path(out_root).resolve()
    host_home = HOST_CODEX_DIR
    threads: dict[str, dict] = {}
    for p in sorted(out_root.rglob("rollout-*.jsonl")):
        m = _ROLLOUT_RE.fullmatch(p.name)
        if not m or "codex_home" not in p.relative_to(out_root).parts:
            continue
        tid = m.group(1)
        rel = p.relative_to(out_root)
        # Keep readable owner path before `codex_home`
        ch_idx = rel.parts.index("codex_home")
        owner = "/".join(rel.parts[:ch_idx])
        rec = threads.setdefault(tid, {"thread_id": tid, "owner": owner, "files": []})
        rec["files"].append(p)
    if not threads:
        return []

    def _host_dst(src: Path) -> Path:
        parts = src.name.split("-", 4)
        return host_home / "sessions" / parts[1] / parts[2] / parts[3][:2] / src.name

    def _sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    for th in threads.values():
        for src in th["files"]:
            dst = _host_dst(src)
            try:
                if dst.exists():
                    if _sha(dst) != _sha(src):
                        th["error"] = f"collision: {dst.name}"
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
            except OSError as exc:
                th["error"] = str(exc)

    # Best-effort register with local Codex App via `codex app-server`
    proc = None
    try:
        proc = subprocess.Popen(
            [str(CODEX_BIN), "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        req_id = 0

        def _send(msg: dict) -> None:
            assert proc is not None and proc.stdin is not None
            proc.stdin.write(json.dumps(msg) + "\n")
            proc.stdin.flush()

        def _call(method: str, params: dict) -> dict:
            nonlocal req_id
            req_id += 1
            _send({"jsonrpc": "2.0", "id": req_id, "method": method, "params": params})
            assert proc is not None and proc.stdout is not None
            for line in proc.stdout:
                msg = json.loads(line)
                if msg.get("id") == req_id:
                    if "error" in msg:
                        raise RuntimeError(f"{method}: {msg['error']}")
                    return msg.get("result") or {}
            raise RuntimeError(f"{method}: app-server closed")

        _call(
            "initialize",
            {"clientInfo": {"name": "netx-loca-sessions", "version": "1"}, "capabilities": {"experimentalApi": True}},
        )
        _send({"jsonrpc": "2.0", "method": "initialized"})
        sec_name = f"{section_prefix} {out_root.name}"
        sec_id = None
        for s in _call("threadSection/list", {}).get("data", []):
            if s.get("name") == sec_name:
                sec_id = s.get("id")
                break
        if sec_id is None:
            sec_id = _call("threadSection/create", {"name": sec_name})["section"]["id"]
        for th in threads.values():
            try:
                _call("thread/read", {"threadId": th["thread_id"]})
                _call("thread/name/set", {"threadId": th["thread_id"], "name": f"{section_prefix} {th['owner']}"})
                _call("thread/memoryMode/set", {"threadId": th["thread_id"], "mode": "disabled"})
                _call("thread/section/move", {"threadId": th["thread_id"], "sectionId": sec_id})
                th["registered"] = True
            except Exception as exc:
                th["registered"] = False
                th.setdefault("error", str(exc))
    except Exception:
        pass
    finally:
        if proc is not None:
            try:
                if proc.stdin:
                    proc.stdin.close()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    rows = []
    lines = [
        f"# Codex Sessions: {out_root.name}",
        "",
        "| Worker | Link | Thread ID | In Codex Home |",
        "|---|---|---|---|",
    ]
    for th in sorted(threads.values(), key=lambda x: x["owner"]):
        copied = all(_host_dst(p).is_file() and _sha(_host_dst(p)) == _sha(p) for p in th["files"])
        link = f"codex://threads/{th['thread_id']}"
        rows.append({"owner": th["owner"], "thread_id": th["thread_id"], "link": link, "in_codex_home": copied})
        lines.append(f"| {th['owner']} | [open]({link}) | `{th['thread_id']}` | {'yes' if copied else 'no'} |")
    (out_root / "sessions.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return rows
