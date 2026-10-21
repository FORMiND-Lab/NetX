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
    forward_controls = commands.add_parser("forward-controls", help="forward-replacement controls on the fixture; no model")
    forward_controls.add_argument("--output", type=Path, required=True)
    forward_tools = commands.add_parser("forward-tools", help="forward replacements by the fitters alone; no model")
    forward_tools.add_argument("sample", type=Path)
    forward_tools.add_argument("--output", type=Path, required=True)
    forward_tools.add_argument("--seconds", type=int, default=1200, help="total fitting budget")
    forward_recover = commands.add_parser("forward-recover", help="LLM forward replacement with NetX MCP from a fold.json")
    forward_recover.add_argument("sample", type=Path)
    forward_recover.add_argument("--start", type=Path, required=True, help="fold.json to continue from")
    forward_recover.add_argument("--output", type=Path, required=True)
    forward_recover.add_argument("--model", default=MODEL)
    forward_recover.add_argument("--seconds", type=int, default=1800, help="host-only cutoff; never disclosed to the model")
    forward_verify = commands.add_parser("forward-verify", help="R1 replay, R2 composed-design CEC and coverage of a fold.json")
    forward_verify.add_argument("netlist", type=Path)
    forward_verify.add_argument("fold", type=Path)
    forward_verify.add_argument("--output", type=Path, required=True)
    forward_verify.add_argument("--tool", type=Path, help="the tool pass's fold.json, to attribute entries")
    forward_verify.add_argument("--episode", type=Path, help="episode directory whose replace calls are summarized")
    forward_verify.add_argument("--tamper", help="negative control: complement this replacement's expression first")
    forward_recheck = commands.add_parser("forward-recheck", help="retry an episode's refused replace calls as replace is now")
    forward_recheck.add_argument("netlist", type=Path)
    forward_recheck.add_argument("start", type=Path, help="the fold.json the episode started from")
    forward_recheck.add_argument("episode", type=Path)
    forward_recheck.add_argument("--output", type=Path, required=True)
    forward_run = commands.add_parser("forward-run", help="tool pass, LLM recovery, verification and tamper control of samples")
    forward_run.add_argument("samples", nargs="+", type=Path)
    forward_run.add_argument("--output", type=Path, required=True)
    forward_run.add_argument("--seconds", type=int, default=1800, help="host-only LLM cutoff; never disclosed to the model")
    forward_run.add_argument("--tool-seconds", type=int, default=600)
    forward_results = commands.add_parser("forward-results", help="rewrite results.json/.md of a forward-run output")
    forward_results.add_argument("run", type=Path)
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
    if args.command.startswith("forward-"):
        import json
        from . import forward
        if args.command == "forward-results":
            print(json.dumps(forward.results(args.run.resolve()), indent=1))
            return
        if args.output.exists():
            parser.exit(2, f"output exists: {args.output}\n")
        if args.command == "forward-run":
            print(json.dumps(forward.run([s.resolve() for s in args.samples], args.output.resolve(), seconds=args.seconds,
                                         tool_seconds=args.tool_seconds), indent=1))
        elif args.command == "forward-controls":
            print(json.dumps(forward.controls(args.output.resolve())))
        elif args.command == "forward-tools":
            print(json.dumps(forward.tool_pass(args.sample.resolve() / "agent/netlist.v", args.output.resolve(),
                                               total_seconds=args.seconds)))
        elif args.command == "forward-recheck":
            args.output.mkdir(parents=True)
            result = forward.recheck(args.netlist.resolve(), args.start.resolve(), args.episode.resolve())
            (args.output / "recheck.json").write_text(json.dumps(result, indent=1) + "\n")
            print(json.dumps([{k: r.get(k) for k in ("word", "status", "context", "skipped")} for r in result["calls"]]))
        elif args.command == "forward-recover":
            row = forward.recover(args.sample.resolve(), args.start.resolve(), args.output.resolve(),
                                  seconds=args.seconds, model=args.model)
            print(json.dumps({k: row.get(k) for k in ("termination", "seconds", "input_tokens", "output_tokens")}))
        else:
            args.output.mkdir(parents=True)
            fold = args.fold.resolve()
            if args.tamper:
                spec = forward.tampered(json.loads(fold.read_text()), args.tamper)
                fold = args.output.resolve() / "tampered-fold.json"
                fold.write_text(json.dumps(spec, indent=1) + "\n")
            result = forward.verify(args.netlist.resolve(), fold, tool_fold=args.tool and args.tool.resolve(),
                                    episode=args.episode and args.episode.resolve())
            (args.output / "verify.json").write_text(json.dumps(result, indent=1) + "\n")
            print(json.dumps({k: result[k] for k in ("r1", "r2", "verdict", "operator_words")} |
                             {"hidden": result["coverage"]["hidden"]}))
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
