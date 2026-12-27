"""Command line for independent certification, also available via netx tcb."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import resource
import signal
import sys

from . import read_file, run
from .plan import MAX_HEADER


def arguments(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("describe", "prove", "check"):
        cmd = commands.add_parser(action)
        cmd.add_argument("original", type=Path)
        cmd.add_argument("candidate", type=Path)
        if action != "describe":
            cmd.add_argument("certificate", type=Path)
        if action == "prove":
            hints = cmd.add_mutually_exclusive_group()
            hints.add_argument("--plan", type=Path, help="JSON proof steps")
            hints.add_argument("--direct", action="store_true", help="one whole-circuit miter")
        cmd.add_argument("--top", default="top")
        cmd.add_argument("--candidate-top", default="top")
        cmd.add_argument("--timeout", type=float, default=60)


def execute(args: argparse.Namespace) -> int:
    def stop(signum: int, frame: object) -> None:
        raise KeyboardInterrupt

    def expired(signum: int, frame: object) -> None:
        raise TimeoutError("certification deadline")

    old_limit = resource.getrlimit(resource.RLIMIT_AS)
    previous = signal.signal(signal.SIGTERM, stop)
    old_alarm = signal.signal(signal.SIGALRM, expired)
    try:
        if old_limit[0] == resource.RLIM_INFINITY or old_limit[0] > 4 << 30:
            resource.setrlimit(resource.RLIMIT_AS, (4 << 30, old_limit[1]))
        if 0 < args.timeout < 1e9:
            signal.setitimer(signal.ITIMER_REAL, args.timeout + 0.5)
        plan = None
        if getattr(args, "plan", None) is not None:
            plan = json.loads(read_file(args.plan, MAX_HEADER))
            if type(plan) is not list:
                raise ValueError("expected a list of steps")
        result = run(
            args.action,
            args.original,
            args.candidate,
            getattr(args, "certificate", None),
            top=args.top,
            candidate_top=args.candidate_top,
            timeout=args.timeout,
            plan=plan,
            direct=getattr(args, "direct", False),
        )
    except (ValueError, OSError, RecursionError, MemoryError) as exc:
        result = dict(status="unknown", reason=str(exc))
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_alarm)
        signal.signal(signal.SIGTERM, previous)
        resource.setrlimit(resource.RLIMIT_AS, old_limit)
    print(json.dumps(result))
    return 0 if result["status"] in ("proved", "described") else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    arguments(parser)
    sys.exit(execute(parser.parse_args()))
