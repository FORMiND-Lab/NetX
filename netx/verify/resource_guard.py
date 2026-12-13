"""Host-protective dynamic memory and storage guardrails for NetX workers and solvers.

Design principle:
  NEVER artificially throttle solvers or workers when the host has ample headroom.
  Only intervene when physical memory or filesystem free space approaches a critical
  host-stability reserve (to prevent OOM-killer SSH/host lockups or 100%-full disks),
  and always raise `oom_score_adj` on child/solver processes so the OS kernel kills
  runaway verification jobs before system daemons (`sshd`, MCP host, IDE).
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import resource
import shutil
import sys
from typing import Callable


_GIB = 1024 * 1024 * 1024
_MIB = 1024 * 1024


@dataclass(frozen=True)
class MemorySnapshot:
    total_bytes: int
    available_bytes: int
    reserve_bytes: int
    max_tree_rss_bytes: int


@dataclass(frozen=True)
class DiskSnapshot:
    total_bytes: int
    free_bytes: int
    reserve_bytes: int


def _env_float(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _read_proc_meminfo() -> tuple[int, int] | None:
    """Return `(total_bytes, available_bytes)` from `/proc/meminfo`, or None."""
    try:
        text = Path("/proc/meminfo").read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    total_kb: int | None = None
    avail_kb: int | None = None
    free_kb: int | None = None
    for line in text.splitlines():
        if line.startswith("MemTotal:"):
            parts = line.split()
            if len(parts) >= 2:
                total_kb = int(parts[1])
        elif line.startswith("MemAvailable:"):
            parts = line.split()
            if len(parts) >= 2:
                avail_kb = int(parts[1])
        elif line.startswith("MemFree:"):
            parts = line.split()
            if len(parts) >= 2:
                free_kb = int(parts[1])
    if total_kb is None:
        return None
    eff_avail_kb = avail_kb if avail_kb is not None else (free_kb or 0)
    return total_kb * 1024, eff_avail_kb * 1024


def _read_cgroup_memory() -> tuple[int, int] | None:
    """Return `(limit_bytes, available_bytes)` from cgroup v2 or v1 if memory-limited."""
    # cgroup v2
    try:
        max_raw = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        cur_raw = Path("/sys/fs/cgroup/memory.current").read_text().strip()
        if max_raw != "max":
            lim = int(max_raw)
            cur = int(cur_raw)
            if 0 < lim < (1 << 60):
                return lim, max(0, lim - cur)
    except (OSError, ValueError):
        pass
    # cgroup v1
    try:
        lim = int(Path("/sys/fs/cgroup/memory/memory.limit_in_bytes").read_text().strip())
        cur = int(Path("/sys/fs/cgroup/memory/memory.usage_in_bytes").read_text().strip())
        if 0 < lim < (1 << 60):
            return lim, max(0, lim - cur)
    except (OSError, ValueError):
        pass
    return None


def memory_snapshot() -> MemorySnapshot | None:
    """Inspect effective host/cgroup memory headroom and dynamic emergency thresholds."""
    host = _read_proc_meminfo()
    cg = _read_cgroup_memory()
    if host is None and cg is None:
        return None
    if host is not None and cg is not None:
        total = min(host[0], cg[0])
        avail = min(host[1], cg[1])
    elif host is not None:
        total, avail = host
    else:
        assert cg is not None
        total, avail = cg

    env_res_gb = _env_float("NETX_MEM_RESERVE_GB")
    if env_res_gb is not None:
        reserve = int(env_res_gb * _GIB)
    else:
        # Keep 5% of total (clamped to 4 GiB .. 16 GiB, never > 25% of tiny test VMs)
        reserve = min(int(total * 0.25), max(4 * _GIB, min(16 * _GIB, int(total * 0.05))))

    env_max_rss_gb = _env_float("NETX_MAX_WORKER_RSS_GB")
    if env_max_rss_gb is not None:
        max_tree_rss = int(env_max_rss_gb * _GIB)
    else:
        # Allow a single worker tree up to 70% of effective RAM (leaving >= reserve for host/siblings)
        max_tree_rss = max(2 * _GIB, min(int(total * 0.70), max(0, total - reserve)))

    return MemorySnapshot(
        total_bytes=total,
        available_bytes=avail,
        reserve_bytes=reserve,
        max_tree_rss_bytes=max_tree_rss,
    )


def disk_snapshot(path: Path | str) -> DiskSnapshot | None:
    """Inspect filesystem free space and emergency disk reserve for `path`."""
    try:
        target = Path(path)
        probe = target if target.exists() else target.parent
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        usage = shutil.disk_usage(probe)
    except OSError:
        return None
    env_res_gb = _env_float("NETX_DISK_RESERVE_GB")
    if env_res_gb is not None:
        reserve = int(env_res_gb * _GIB)
    else:
        # Keep 2% of filesystem (clamped to 4 GiB .. 20 GiB, never > 20% of tiny test filesystems)
        reserve = min(int(usage.total * 0.20), max(4 * _GIB, min(20 * _GIB, int(usage.total * 0.02))))
    return DiskSnapshot(total_bytes=usage.total, free_bytes=usage.free, reserve_bytes=reserve)


def max_call_tmp_bytes() -> int:
    """Maximum total bytes a single disposable worker call directory may grow to."""
    env_mb = _env_float("NETX_MAX_CALL_TMP_MB")
    if env_mb is not None:
        return max(64 * _MIB, int(env_mb * _MIB))
    return 2048 * _MIB  # 2 GiB default (normal 420k-gate calls use ~50-150 MiB)


def directory_bytes(root: Path | str, *, max_entries: int = 10_000) -> int:
    """Fast bounded sum of regular file sizes inside disposable directory `root`."""
    total = 0
    seen = 0
    stack = [str(root)]
    while stack and seen < max_entries:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    seen += 1
                    if seen >= max_entries:
                        break
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        pass
        except OSError:
            pass
    return total


def process_tree_rss_bytes(pid: int) -> int:
    """Total resident memory (RSS) in bytes of `pid` plus all live descendant processes."""
    try:
        import psutil
    except ImportError:
        return 0
    total = 0
    try:
        root = psutil.Process(pid)
        procs = [root] + root.children(recursive=True)
    except Exception:
        return 0
    for proc in procs:
        try:
            total += int(proc.memory_info().rss)
        except Exception:
            pass
    return total


def check_memory_guard(pid: int | None = None, *, extra_max_rss_bytes: int | None = None) -> str | None:
    """Return a non-empty reason string if host memory reserve or tree RSS limit is breached."""
    snap = memory_snapshot()
    if snap is not None and snap.available_bytes < snap.reserve_bytes:
        avail_gb = snap.available_bytes / _GIB
        res_gb = snap.reserve_bytes / _GIB
        return (
            f"host available memory ({avail_gb:.2f} GiB) dropped below safety reserve "
            f"({res_gb:.2f} GiB); stopped cleanly to protect host stability"
        )
    if pid is not None:
        rss = process_tree_rss_bytes(pid)
        limit = snap.max_tree_rss_bytes if snap is not None else None
        if extra_max_rss_bytes is not None:
            limit = extra_max_rss_bytes if limit is None else min(limit, extra_max_rss_bytes)
        if limit is not None and rss > limit:
            return (
                f"process tree RSS ({rss / _GIB:.2f} GiB) exceeded safety limit "
                f"({limit / _GIB:.2f} GiB); stopped cleanly to protect host stability"
            )
    return None


def check_storage_guard(
    path: Path | str,
    *,
    call_dir: Path | str | None = None,
    max_dir_bytes: int | None = None,
) -> str | None:
    """Return a non-empty reason string if filesystem free space or disposable dir limit is breached."""
    snap = disk_snapshot(path)
    if snap is not None and snap.free_bytes < snap.reserve_bytes:
        free_gb = snap.free_bytes / _GIB
        res_gb = snap.reserve_bytes / _GIB
        return (
            f"filesystem free space ({free_gb:.2f} GiB) dropped below safety reserve "
            f"({res_gb:.2f} GiB); stopped cleanly to protect host storage"
        )
    if call_dir is not None:
        cap = max_call_tmp_bytes() if max_dir_bytes is None else max_dir_bytes
        used = directory_bytes(call_dir)
        if used > cap:
            return (
                f"call scratch directory ({used / _MIB:.1f} MiB) exceeded safety limit "
                f"({cap / _MIB:.1f} MiB); stopped cleanly to protect host storage"
            )
    return None


def apply_oom_score_adj(score: int = 500) -> None:
    """Best-effort raise Linux OOM score adjustment of the current process (positive only)."""
    if sys.platform != "linux":
        return
    clamped = max(0, min(1000, int(score)))
    try:
        Path("/proc/self/oom_score_adj").write_text(str(clamped))
    except OSError:
        pass


def make_child_preexec(
    *,
    oom_score_adj: int = 500,
    max_file_bytes: int | None = None,
    start_new_session: bool = False,
) -> Callable[[], None]:
    """Build a safe subprocess `preexec_fn` that sets OOM score and optional per-file size cap.

    NOTE: Deliberately avoids `RLIMIT_AS` (virtual address space), which breaks Z3/NumPy/OpenBLAS
    on large-memory machines even when physical RSS is tiny. Physical RSS is enforced via
    `check_memory_guard` and Linux `oom_score_adj`.
    """
    def _preexec() -> None:
        if start_new_session:
            try:
                os.setsid()
            except OSError:
                pass
        apply_oom_score_adj(oom_score_adj)
        if max_file_bytes is not None and max_file_bytes > 0:
            try:
                soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
                target = int(max_file_bytes)
                if hard != resource.RLIM_INFINITY:
                    target = min(target, hard)
                resource.setrlimit(resource.RLIMIT_FSIZE, (target, target))
            except (OSError, ValueError):
                pass

    return _preexec


def apply_z3_memory_limit(z3_mod, *, max_mb_cap: int = 65536) -> int | None:
    """Configure Z3's internal `memory_max_size` (MB) dynamically from available headroom.

    Allows Z3 to use up to 50% of effective RAM (capped at `max_mb_cap`, default 64 GiB,
    and always leaving the host reserve untouched) so Z3 returns `unknown` cleanly instead
    of crashing the Python host process.
    """
    snap = memory_snapshot()
    if snap is None:
        return None
    avail_mb = max(0, (snap.available_bytes - snap.reserve_bytes) // _MIB)
    half_total_mb = int((snap.total_bytes * 0.50) // _MIB)
    # Always allow at least 2 GiB unless host is genuinely tiny, never exceed cap or 32-bit uint
    limit_mb = min(max_mb_cap, half_total_mb, max(2048, avail_mb))
    limit_mb = max(512, min(limit_mb, 262_144))
    try:
        z3_mod.set_param("memory_max_size", int(limit_mb))
        return int(limit_mb)
    except Exception:
        return None
