"""Single entry point for maintained experiments."""

import argparse
from pathlib import Path

from .recovery import MODEL, isolation_preflight, run
from benchmarks.dataset.builder import DatasetError


def main():
    parser = argparse.ArgumentParser(prog="python -m exp")
    commands = parser.add_subparsers(dest="command", required=True)
    preflight = commands.add_parser("preflight", help="test isolation without model requests")
    preflight.add_argument("--output", type=Path, required=True)
    report = commands.add_parser("report", help="summarize retained pilot evidence")
    report.add_argument("run", type=Path)
    clean = commands.add_parser('clean', help='prune completed verification intermediates and bound retained logs')
    clean.add_argument('run', type=Path)
    results = commands.add_parser('hard-results', help='write the compact recovery time/cost table')
    results.add_argument('run', type=Path)
    publish = commands.add_parser("publish-hard", help="export a proved, empirically hard case")
    publish.add_argument("sample", type=Path)
    publish.add_argument("episode", type=Path)
    publish.add_argument("--destination", type=Path, default=Path("data/benchmarks/hard"))
    recovery = commands.add_parser("recover", help="isolated whole-DUT recovery")
    recovery.add_argument("samples", nargs="+", type=Path)
    recovery.add_argument("--output", required=True, type=Path)
    recovery.add_argument("--model", default=MODEL)
    recovery.add_argument("--workers", type=int, default=1)
    recovery.add_argument("--seconds", type=int, default=1800)
    recovery.add_argument("--final-seconds", type=int, default=1800)
    recovery.add_argument("--service-attempts", type=int, default=3)
    tool_mode = recovery.add_mutually_exclusive_group()
    tool_mode.add_argument("--generic-tools", dest="netx", action="store_false", help="hard-screen baseline (default)")
    tool_mode.add_argument("--netx-tools", dest="netx", action="store_true", help="NetX diagnostic; cannot establish hard-screen difficulty")
    recovery.set_defaults(netx=False)
    args = parser.parse_args()
    if args.command == 'hard-results':
        from .hard import write_results
        print(write_results(args.run.resolve()))
        return
    if args.command == 'clean':
        import json
        from .storage import clean_completed
        print(json.dumps(clean_completed(args.run.resolve()),indent=2))
        return
    if args.command == "publish-hard":
        from .hard import publish
        print(publish(args.sample.resolve(), args.episode.resolve(), args.destination.resolve()))
        return
    if args.command == "report":
        from .report import write_report
        print(write_report(args.run.resolve()))
        return
    if args.command == "preflight":
        raise SystemExit(0 if isolation_preflight(args.output)["ok"] else 2)
    if args.workers < 1 or args.seconds < 1 or args.service_attempts < 1:
        parser.error("workers, seconds and service-attempts must be positive")
    try:
        run([p.resolve() for p in args.samples], args.output.resolve(), model=args.model,
            workers=args.workers, seconds=args.seconds, netx=args.netx, final_seconds=args.final_seconds,
            service_attempts=args.service_attempts)
    except DatasetError as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
