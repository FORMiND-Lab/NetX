"""Serial, bounded execution for the Linux certification worker."""

from __future__ import annotations

import math
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import time

import psutil


def health(path: Path) -> None:
    if psutil.virtual_memory().available < 16 << 30:
        raise RuntimeError("less than 16 GiB of available memory")
    if shutil.disk_usage(path).free < 50 << 30:
        raise RuntimeError("less than 50 GiB of free storage")


def _stop(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        if sig == signal.SIGTERM:
            time.sleep(0.1)
    proc.wait(timeout=2)


class Budget:
    def __init__(self, seconds: float):
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("timeout must be finite and positive")
        self.deadline = time.monotonic() + seconds

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("certification deadline")
        return left

    def run(self, args: list[str], cwd: Path, *, codes: tuple[int, ...] = (0,)) -> tuple[int, bytes]:
        health(cwd)
        limit = self.remaining()
        env = dict(
            os.environ,
            YOSYS_MAX_THREADS="1",
            LEAN_NUM_THREADS="1",
            OMP_NUM_THREADS="1",
            OPENBLAS_NUM_THREADS="1",
            TMPDIR=str(cwd),
            NETX_VERIFY_CACHE_DIR="",
        )
        name = Path(args[0]).name
        command = ["prlimit", f"--as={4 << 30}", f"--fsize={256 << 20}", "--core=0", "--", *args]
        with (cwd / "stdout.log").open("wb+") as out, (cwd / "stderr.log").open("wb+") as err:
            proc = subprocess.Popen(
                command,
                cwd=cwd,
                start_new_session=True,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
            )
            try:
                # Avoid the exponential polling delay of Popen.wait on small leaves.
                if hasattr(os, "pidfd_open"):
                    fd = os.pidfd_open(proc.pid)
                    try:
                        if not select.select([fd], [], [], limit)[0]:
                            raise subprocess.TimeoutExpired(args, limit)
                    finally:
                        os.close(fd)
                code = proc.wait(timeout=self.remaining())
                if code not in codes:
                    err.seek(max(0, err.tell() - 1500))
                    raise RuntimeError(f"{name} exited {code}: {err.read().decode(errors='replace')}")
                self.remaining()
                if out.tell() > 8 << 20:
                    raise RuntimeError(f"{name} produced excessive output")
                out.seek(0)
                return code, out.read()
            except subprocess.TimeoutExpired as exc:
                _stop(proc)
                raise TimeoutError(f"{name} deadline") from exc
            except BaseException:
                _stop(proc)
                raise
