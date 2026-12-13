"""Memory, storage, and process-group safety guards for LOCA runs.

Designed for 0-swap hosts where runaway EDA/formal solvers (yosys, abc, sby,
z3, bitwuzla, iverilog) or unbounded worker fan-out could cause host OOM.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time

from netx.verify.resource_guard import disk_snapshot, make_child_preexec, memory_snapshot

LOG_MAX_BYTES = 1024 * 1024  # 1 MiB bounded head+tail log capture
EDA_BIN_DIR = Path("/opt/oss-cad-suite/bin")


class ResourceGuardError(RuntimeError):
    """Raised when available RAM or disk drops below the safety floor."""


@dataclass(frozen=True)
class SafeRunResult:
    argv: list[str]
    returncode: int
    output: str
    elapsed_s: float
    timed_out: bool = False
    oom_killed: bool = False
    peak_rss_mb: float = 0.0


def available_ram_gb() -> float:
    """Return effective available RAM (GiB) honoring both /proc/meminfo and cgroups."""
    snap = memory_snapshot()
    if snap is not None:
        return snap.available_bytes / (1024.0 ** 3)
    return 0.0


def free_disk_gb(path: str | Path = ".") -> float:
    """Return free disk space in GiB for the filesystem containing `path`."""
    snap = disk_snapshot(Path(path).resolve())
    if snap is not None:
        return snap.free_bytes / (1024.0 ** 3)
    usage = shutil.disk_usage(str(Path(path).resolve()))
    return usage.free / (1024.0 ** 3)


def check_host_health(
    *,
    min_free_ram_gb: float = 16.0,
    min_free_disk_gb: float = 50.0,
    path: str | Path = ".",
) -> dict[str, float]:
    """Verify host RAM and disk headroom before launching work."""
    ram = available_ram_gb()
    disk = free_disk_gb(path)
    if ram > 0.0 and ram < min_free_ram_gb:
        raise ResourceGuardError(
            f"Available RAM {ram:.1f} GiB is below safety floor {min_free_ram_gb:.1f} GiB"
        )
    if disk < min_free_disk_gb:
        raise ResourceGuardError(
            f"Free disk {disk:.1f} GiB at {path} is below safety floor {min_free_disk_gb:.1f} GiB"
        )
    return {"available_ram_gb": round(ram, 2), "free_disk_gb": round(disk, 2)}


def tool_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Build a clean environment with OSS CAD Suite and NetX tool paths on PATH."""
    from netx.application.toolchain import extra_tool_dirs

    env = dict(os.environ if base_env is None else base_env)
    extra = [d for d in [str(EDA_BIN_DIR), *extra_tool_dirs()] if Path(d).is_dir()]
    cur = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    env["PATH"] = os.pathsep.join(list(dict.fromkeys(extra + cur)))
    return env


def resolve_tool(name: str, env: dict[str, str] | None = None) -> str:
    """Resolve an EDA binary (yosys, yosys-abc, sby, iverilog, vvp, etc.)."""
    if Path(name).is_file():
        return name
    e = tool_env(env)
    direct = EDA_BIN_DIR / name
    if direct.is_file():
        return str(direct)
    found = shutil.which(name, path=e["PATH"])
    if found:
        return found
    raise FileNotFoundError(f"Required EDA tool not found on PATH: {name}")


def _session_rss_mb(session_leader_pid: int) -> float:
    """Sum VmRSS (MiB) across all Linux processes in session `session_leader_pid`."""
    total_kb = 0
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return 0.0
    for entry in proc_root.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            pid = int(entry.name)
            if os.getsid(pid) != session_leader_pid:
                continue
            status = (entry / "status").read_text(encoding="utf-8", errors="ignore")
            for ln in status.splitlines():
                if ln.startswith("VmRSS:"):
                    total_kb += int(ln.split()[1])
                    break
        except (OSError, ValueError):
            continue
    return total_kb / 1024.0


def kill_session(session_leader_pid: int) -> None:
    """Terminate all process groups belonging to session `session_leader_pid`."""
    groups: set[int] = {session_leader_pid}
    proc_root = Path("/proc")
    if proc_root.is_dir():
        for entry in proc_root.iterdir():
            if not entry.name.isdecimal():
                continue
            try:
                pid = int(entry.name)
                if os.getsid(pid) == session_leader_pid:
                    groups.add(os.getpgid(pid))
            except OSError:
                continue
    for pgid in groups:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(0.25)
    for pgid in groups:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except OSError:
            pass


def run_safe(
    argv: list[str],
    *,
    cwd: str | Path,
    timeout: float,
    mem_limit_mb: float = 4096.0,
    env: dict[str, str] | None = None,
    poll_interval: float = 0.2,
    cancel: threading.Event | None = None,
    oom_score_adj: int = 500,
) -> SafeRunResult:
    """Run a subprocess in its own session with OOM score adj, timeout, cancel, RSS guard, and bounded logs."""
    work = Path(cwd).resolve()
    work.mkdir(parents=True, exist_ok=True)
    run_env = tool_env(env)
    cmd = list(argv)
    if cmd and not Path(cmd[0]).is_file():
        resolved = shutil.which(cmd[0], path=run_env["PATH"])
        if resolved:
            cmd[0] = resolved

    t0 = time.monotonic()
    proc = subprocess.Popen(
        cmd,
        cwd=str(work),
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        preexec_fn=make_child_preexec(oom_score_adj=oom_score_adj, start_new_session=True),
    )

    head = bytearray()
    tail = bytearray()
    captured = 0
    head_lim = min(65536, LOG_MAX_BYTES // 4)
    tail_lim = LOG_MAX_BYTES - head_lim - 128

    def _drain() -> None:
        nonlocal captured
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read1(65536)
            if not chunk:
                break
            captured += len(chunk)
            take = min(len(chunk), head_lim - len(head))
            if take > 0:
                head.extend(chunk[:take])
            rem = chunk[take:]
            if rem:
                tail.extend(rem)
                if len(tail) > tail_lim:
                    del tail[:-tail_lim]

    def _output() -> str:
        marker = (
            f"\n[log truncated: {captured} bytes total]\n".encode("utf-8")
            if captured > len(head) + len(tail)
            else b""
        )
        return (bytes(head) + marker + bytes(tail)).decode("utf-8", errors="replace")

    reader = threading.Thread(target=_drain, daemon=True)
    reader.start()

    deadline = t0 + max(0.1, float(timeout))
    timed_out = False
    oom_killed = False
    cancelled = False
    peak_rss = 0.0
    try:
        while True:
            if cancel is not None and cancel.is_set():
                cancelled = True
                break
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = True
                break
            try:
                proc.wait(timeout=min(poll_interval, rem))
                break
            except subprocess.TimeoutExpired:
                if mem_limit_mb > 0:
                    rss = _session_rss_mb(proc.pid)
                    if rss > peak_rss:
                        peak_rss = rss
                    if rss > mem_limit_mb:
                        oom_killed = True
                        break
        if timed_out or oom_killed or cancelled:
            kill_session(proc.pid)
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                except OSError:
                    pass
                proc.wait()
        reader.join(timeout=2.0)
    except BaseException:
        kill_session(proc.pid)
        raise

    rc = proc.returncode if proc.returncode is not None else -9
    return SafeRunResult(
        argv=cmd,
        returncode=rc,
        output=_output(),
        elapsed_s=round(time.monotonic() - t0, 3),
        timed_out=timed_out,
        oom_killed=oom_killed,
        peak_rss_mb=round(peak_rss, 1),
    )
