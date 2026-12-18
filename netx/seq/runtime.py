"""Process-group, resource-guard, toolchain, and lightweight lexical helpers for `netx.seq`.

Unifies EDA binary lookup directly with `netx.application.toolchain` so private
`~/.netx/toolchain/bin` installs, `NETX_*` overrides, macOS Homebrew, and system
OSS CAD Suite binaries all work transparently without hardcoded host paths.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

from netx.application.toolchain import ensure_tool_path, extra_tool_dirs, toolchain_dir
from netx.verify.resource_guard import disk_snapshot, make_child_preexec, memory_snapshot

LOG_MAX_BYTES = 1024 * 1024  # 1 MiB bounded head+tail log capture

_TOOL_ENV_VARS: dict[str, str] = {
    "yosys": "NETX_YOSYS",
    "yosys-abc": "NETX_ABC",
    "bitwuzla": "NETX_BITWUZLA",
    "arisca": "NETX_ARISCA",
    "amulet": "NETX_AMULET",
    "rIC3": "NETX_RIC3",
    "iverilog": "NETX_IVERILOG",
    "vvp": "NETX_VVP",
    "sby": "NETX_SBY",
}

_COMMENT_AND_STR_RE = re.compile(
    r"//[^\n]*|/\*.*?\*/|\"(?:\\.|[^\"\\])*\"",
    re.DOTALL,
)
_ALL_OPS_RE = re.compile(
    r"<<<|>>>|===|!==|==|!=|<=|>=|<<|>>|&&|\|\||~&|~\||~\^|\^~|\*\*"
    r"|[&|^~+\-*/%<>!?:]"
)
_CASE_ITEM_RE = re.compile(
    r"^\s*(?:default|(?:[0-9]+'([bBoOdDhH])[0-9a-fA-FxXzZ_?]+|[0-9]+|[A-Za-z_][A-Za-z0-9_$]*)"
    r"(?:\s*,\s*(?:[0-9]+'[bBoOdDhH][0-9a-fA-FxXzZ_?]+|[0-9]+|[A-Za-z_][A-Za-z0-9_$]*))*)\s*:",
    re.MULTILINE,
)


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


@dataclass(frozen=True)
class OperatorMetrics:
    n_bool_char: int
    n_bool_bitwise: int
    n_all_ops: int
    n_ternary: int
    n_case_items: int
    n_nonblocking: int
    line_count: int

    def to_dict(self) -> dict:
        return asdict(self)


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
    min_free_ram_gb: float = 4.0,
    min_free_disk_gb: float = 2.0,
    path: str | Path = ".",
) -> dict[str, float]:
    """Verify host RAM and disk headroom before launching heavy solver work."""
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
    """Build an environment with NetX private toolchain and standard EDA dirs on PATH."""
    ensure_tool_path()
    env = dict(os.environ if base_env is None else base_env)
    tc_bin = toolchain_dir() / "bin"
    head = [str(tc_bin)] if tc_bin.is_dir() else []
    cur = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    extra = extra_tool_dirs()
    env["PATH"] = os.pathsep.join(list(dict.fromkeys(head + cur + extra)))
    env.setdefault("NETX_PYTHON", sys.executable)
    return env


def resolve_tool(name: str, env: dict[str, str] | None = None) -> str:
    """Resolve an EDA binary honoring `NETX_*` overrides, `~/.netx/toolchain/bin`, and PATH."""
    if Path(name).is_file():
        return name
    e = tool_env(env)
    env_var = _TOOL_ENV_VARS.get(name)
    if env_var:
        configured = e.get(env_var, "").strip()
        if configured:
            if Path(configured).is_file():
                return configured
            found_cfg = shutil.which(configured, path=e["PATH"])
            if found_cfg:
                return found_cfg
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
    time.sleep(0.2)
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
        try:
            cmd[0] = resolve_tool(cmd[0], env=run_env)
        except FileNotFoundError:
            resolved = shutil.which(cmd[0], path=run_env["PATH"])
            if resolved:
                cmd[0] = resolved

    t0 = time.monotonic()
    # Workaround Yosys 0.68 interactive `yosys-abc -s` pipe deadlock when $TMPDIR > ~30 chars.
    if len(run_env.get("TMPDIR", "")) > 24 and Path("/tmp").is_dir() and os.access("/tmp", os.W_OK):
        run_env["TMPDIR"] = "/tmp"
    proc = subprocess.Popen(
        cmd,
        cwd=str(work),
        env=run_env,
        stdin=subprocess.DEVNULL,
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


def strip_comments_and_strings(verilog: str) -> str:
    """Remove Verilog // comments, /* ... */ comments, and string literals."""
    def _repl(match: re.Match[str]) -> str:
        text = match.group(0)
        return "\n" * text.count("\n") if text.startswith("/*") else ""
    return _COMMENT_AND_STR_RE.sub(_repl, verilog)


def count_bool_operators(verilog: str) -> dict[str, int]:
    """Count lexical Boolean operators (&, |, ^, ~) after comment/string stripping."""
    cleaned = strip_comments_and_strings(verilog)
    c_and = cleaned.count("&")
    c_or = cleaned.count("|")
    c_xor = cleaned.count("^")
    c_not = cleaned.count("~")
    char_total = c_and + c_or + c_xor + c_not
    n_land = len(re.findall(r"&&", cleaned))
    n_lor = len(re.findall(r"\|\|", cleaned))
    bitwise_total = char_total - 2 * n_land - 2 * n_lor
    return {
        "char_total": char_total,
        "bitwise_total": bitwise_total,
        "and": c_and,
        "or": c_or,
        "xor": c_xor,
        "not": c_not,
        "logical_and": n_land,
        "logical_or": n_lor,
    }


def count_all_operators(verilog: str) -> OperatorMetrics:
    """Count lexical Boolean, total, ternary, case-item, and non-empty lines as tie-breakers."""
    cleaned = strip_comments_and_strings(verilog)
    b = count_bool_operators(verilog)
    tokens = _ALL_OPS_RE.findall(cleaned)
    n_ternary = tokens.count("?")
    n_nonblocking = tokens.count("<=")
    n_case_items = 0
    in_case = 0
    for ln in cleaned.splitlines():
        s = ln.strip()
        if re.match(r"^(?:unique\s+|priority\s+)?case[xz]?\b", s):
            in_case += 1
            continue
        if in_case > 0:
            if re.match(r"^endcase\b", s):
                in_case -= 1
                continue
            if _CASE_ITEM_RE.match(ln):
                n_case_items += 1
    n_colon = tokens.count(":")
    n_all_ops = len(tokens) - n_colon + n_case_items
    line_count = sum(1 for ln in cleaned.splitlines() if ln.strip())
    return OperatorMetrics(
        n_bool_char=b["char_total"],
        n_bool_bitwise=b["bitwise_total"],
        n_all_ops=n_all_ops,
        n_ternary=n_ternary,
        n_case_items=n_case_items,
        n_nonblocking=n_nonblocking,
        line_count=line_count,
    )


def rename_verilog_top_module(text: str, old_top: str, new_top: str) -> str:
    """Rename `module <old_top>` header directly in Verilog source without Yosys rewriting."""
    pat = re.compile(rf"(\bmodule\s+){re.escape(old_top)}(\b)")
    new_text, count = pat.subn(rf"\1{new_top}\2", text, count=1)
    if count != 1:
        raise ValueError(f"Could not find unique top module `{old_top}` to rename")
    return new_text
