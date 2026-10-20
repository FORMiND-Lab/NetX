"""Single entry point for maintained experiments."""

import argparse
from pathlib import Path

from .recovery import MODEL, isolation_preflight, run
from .hard import HARD_SECONDS
from benchmarks.dataset.builder import DatasetError


def main():
    parser = argparse.ArgumentParser(prog="python -m exp")
    commands = parser.add_subparsers(dest="command", required=True)
    preflight = commands.add_parser("preflight", help="test isolation without model requests")
    preflight.add_argument("--output", type=Path, required=True)
    preflight.add_argument("--netx-mcp", dest="netx", action="store_true", help="also start the NetX MCP server in the sandbox")
    report = commands.add_parser("report", help="summarize retained pilot evidence")
    report.add_argument("run", type=Path)
    screen = commands.add_parser("screen", help="evaluator-only live screen (formal + abstraction review) of one candidate")
    screen.add_argument("sample", type=Path)
    screen.add_argument("candidate", type=Path)
    screen.add_argument("--output", type=Path, required=True)
    screen.add_argument("--state-map", type=Path, help="model-proposed netlist->candidate named_state_map.json")
    audit = commands.add_parser("screen-audit", help="mutation audit of the live formal screen; no model calls")
    audit.add_argument("sources", nargs="+", type=Path, help="earlier runs whose screened candidates are the bases")
    audit.add_argument("--output", type=Path, required=True)
    audit.add_argument("--mutate-samples", nargs="+", default=[], help="also mutate no-counterexample passes of these samples")
    audit.add_argument("--mutants", type=int, default=6)
    audit.add_argument("--seed", type=int, default=0)
    audit.add_argument("--cycles", type=int, default=2000, help="co-simulation cycles per witness profile")
    audit.add_argument("--workers", type=int, default=48)
    gold = commands.add_parser("gold-check", help="evaluator-only screen of a sample's netlist against its reference RTL")
    gold.add_argument("samples", nargs="+", type=Path)
    gold.add_argument("--timeout", type=float, default=300)
    sessions = commands.add_parser("sessions", help="list retained Codex sessions; --register adds them to the Codex App")
    sessions.add_argument("run", type=Path)
    sessions.add_argument("--register", action="store_true", help="copy into the host Codex home and index via app-server")
    clean = commands.add_parser('clean', help='prune completed verification intermediates and bound retained logs')
    clean.add_argument('run', type=Path)
    results = commands.add_parser('hard-results', help='write the compact recovery time/cost table')
    results.add_argument('run', type=Path)
    results.add_argument('--prune-invalid', action='store_true', help='withdraw hard exports whose recorded runs are excluded')
    publish = commands.add_parser("publish-hard", help="export a proved, empirically hard case")
    publish.add_argument("sample", type=Path)
    publish.add_argument("episode", type=Path)
    publish.add_argument("--destination", type=Path, default=Path("data/benchmarks/hard"))
    reference = commands.add_parser("reference-check", help="evaluator-only check of candidates against the reference RTL")
    reference.add_argument("target", type=Path, help="a sample directory with CANDIDATE, or a run directory")
    reference.add_argument("candidate", type=Path, nargs="?")
    reference.add_argument("--timeout", type=float, default=300)
    reference.add_argument("--engine", default="smtbmc bitwuzla")
    reference.add_argument("--workers", type=int, default=4)
    reference.add_argument("--circuits", nargs="+", help="restrict a run check to these circuits")
    reference.add_argument("--state-map", type=Path, help="model-proposed netlist->candidate named_state_map.json")
    recovery = commands.add_parser("recover", help="isolated whole-DUT recovery")
    recovery.add_argument("samples", nargs="+", type=Path)
    recovery.add_argument("--output", required=True, type=Path)
    recovery.add_argument("--model", default=MODEL)
    recovery.add_argument("--workers", type=int, default=1)
    recovery.add_argument("--seconds", type=int, default=HARD_SECONDS, help="host-only recovery cutoff; never disclosed to the model")
    recovery.add_argument("--final-seconds", type=int, choices=[300], default=300, help="each live reference-RTL check gets 300 seconds")
    recovery.add_argument("--service-attempts", type=int, default=3)
    recovery.add_argument("--publish-hard", action="store_true", help="publish qualifying cases after each completed flow")
    tool_mode = recovery.add_mutually_exclusive_group()
    tool_mode.add_argument("--generic-tools", dest="netx", action="store_false", help="hard-screen baseline (default)")
    tool_mode.add_argument("--netx-mcp", dest="netx", action="store_true", help="generic tools plus the NetX MCP server; cannot establish hard-screen difficulty")
    recovery.set_defaults(netx=False)
    args = parser.parse_args()
    if args.command == "reference-check":
        import json
        from .reference_check import check, check_run
        if args.candidate:
            print(json.dumps(check(args.target.resolve(), args.candidate.resolve(), timeout=args.timeout, engine=args.engine,
                                   candidate_map=args.state_map), indent=2))
        else:
            print(check_run(args.target.resolve(), timeout=args.timeout, engine=args.engine, workers=args.workers,
                            circuits=args.circuits))
        return
    if args.command == 'hard-results':
        from .hard import write_results
        print(write_results(args.run.resolve(), prune_invalid=args.prune_invalid))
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
    if args.command == "screen":
        import json
        from .reference_check import screen_candidate
        if args.output.exists():
            parser.exit(2, f"screen output exists: {args.output}\n")
        state_map = json.loads(args.state_map.read_text()) if args.state_map else None
        result = screen_candidate(args.sample.resolve(), args.candidate.resolve(), args.output.resolve(), state_map=state_map)
        from .sessions import publish
        publish(args.output.resolve())
        print(json.dumps({k: result[k] for k in ('status', 'screening_verdict', 'success')} |
                         {'formal': result['formal'].get('status'), 'abstraction': result['abstraction'].get('status')}))
        return
    if args.command == "screen-audit":
        import json
        from .audit import audit
        if args.output.exists():
            parser.exit(2, f"audit output exists: {args.output}\n")
        print(json.dumps(audit([s.resolve() for s in args.sources], args.output.resolve(), mutate_samples=set(args.mutate_samples),
                               count=args.mutants, seed=args.seed, cycles=args.cycles, workers=args.workers), indent=2))
        return
    if args.command == "gold-check":
        import json
        from .reference_check import gold_check
        for sample in args.samples:
            result = gold_check(sample.resolve(), timeout=args.timeout)
            print(json.dumps({"sample": sample.name, **{k: result.get(k) for k in ("status", "reason", "seconds", "timed_out")},
                              "attempts": result.get("attempts")}))
        return
    if args.command == "sessions":
        import json
        from .sessions import sessions
        for row in sessions(args.run.resolve(), register_threads=args.register):
            print(json.dumps(row))
        return
    if args.command == "preflight":
        raise SystemExit(0 if isolation_preflight(args.output, netx=args.netx)["ok"] else 2)
    if args.workers < 1 or args.seconds < 1 or args.final_seconds < 1 or not 1 <= args.service_attempts <= 3:
        parser.error("workers, seconds and final-seconds must be positive; service-attempts must be 1..3")
    try:
        run([p.resolve() for p in args.samples], args.output.resolve(), model=args.model,
            workers=args.workers, seconds=args.seconds, netx=args.netx, final_seconds=args.final_seconds,
            service_attempts=args.service_attempts, publish_hard=args.publish_hard)
    except DatasetError as exc:
        parser.exit(2, str(exc) + "\n")


if __name__ == "__main__":
    main()
