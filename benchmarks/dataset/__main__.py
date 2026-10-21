"""Command-line interface for the dataset builder."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .builder import (
    DatasetError,
    VerificationMismatch,
    build,
    preflight,
    validate_sample,
)
from .multiplier import MULTIPLIER_ARCHITECTURES


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        prog="python -m benchmarks.dataset",
        description="Build spec/bit-level-implementation formal datasets from local RTL.",
    )
    commands = result.add_subparsers(dest="command", required=True)
    check = commands.add_parser("preflight", help="check the local formal toolchain")
    check.add_argument("--json", action="store_true", help="emit machine-readable JSON")

    create = commands.add_parser("build", help="build one recipe")
    create.add_argument("recipe", type=Path)
    create.add_argument("--source-root", type=Path, required=True)
    create.add_argument("--impl-root", type=Path)
    create.add_argument("--output-root", type=Path, default=Path("data"))
    create.add_argument("--prepare-only", action="store_true")
    create.add_argument(
        "--multiplier-architecture",
        choices=sorted(MULTIPLIER_ARCHITECTURES),
        help=(
            "override arithmetic.multiplier_architecture "
            "(default: booth for backward compatibility)"
        ),
    )

    validate = commands.add_parser("validate", help="validate a materialized sample")
    validate.add_argument("sample", type=Path)
    candidate = commands.add_parser("check-recovery", help="compare candidate with reference RTL and screen abstraction")
    candidate.add_argument("sample", type=Path)
    candidate.add_argument("candidate", type=Path)
    candidate.add_argument("--output", type=Path, required=True)
    candidate.add_argument("--timeout", type=int, default=300)
    candidate.add_argument("--engine", default="smtbmc bitwuzla")
    candidate.add_argument("--screening", action="store_true", help="use the live screening verifier and independent semantic review")
    candidate.add_argument("--state-map", type=Path, help="candidate-proposed netlist-to-RTL register correspondence")
    netlist = commands.add_parser("netlist-input", help="anonymize a combinational gate-primitive netlist into a recovery sample")
    netlist.add_argument("netlist", type=Path)
    netlist.add_argument("--output", type=Path, required=True)
    netlist.add_argument("--seed", type=int, default=97173)
    qualify = commands.add_parser("qualify-recovery", help="prove a prepared recovery sample once")
    qualify.add_argument("sample", type=Path)
    qualify.add_argument("--timeout", type=int, default=1800)
    pilot = commands.add_parser("hard-pilot", help="prepare the frozen six-family sequential pilot")
    pilot.add_argument("--source-cache", type=Path, required=True)
    pilot.add_argument("--output-root", type=Path, required=True)
    pilot.add_argument("--families", nargs="+", choices=["ibex", "dma", "spi", "aes", "accumulator", "packet"])
    pilot.add_argument("--prepare-only", action="store_true")
    calibration = commands.add_parser("hard-calibration", help="build and qualify the fixed twelve-case hard-netlist calibration")
    calibration.add_argument("--source-cache", type=Path, required=True)
    calibration.add_argument("--output-root", type=Path, required=True)
    calibration.add_argument("--families", nargs="+", choices=["cvfpu", "cvfpu_narrow", "dfdiv", "idma", "corundum", "jpeg", "nw"])
    calibration.add_argument("--prepare-only", action="store_true")
    broad = commands.add_parser('hard-open', help='prepare pinned whole open-source blocks')
    broad.add_argument('--source-cache', type=Path, required=True)
    broad.add_argument('--output-root', type=Path, required=True)
    broad.add_argument('--families', nargs='+')
    broad.add_argument('--prepare-only', action='store_true')
    for command in (pilot, calibration, broad):
        command.set_defaults(prepare_only=True)
        command.add_argument('--prove-netlist', dest='prepare_only', action='store_false',
                             help='optionally prove reference RTL against the synthesized netlist')
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == 'hard-open':
            from .open_sources import CRYPTO, prepare_open
            rows = prepare_open(args.source_cache, args.output_root, args.families or CRYPTO,
                                prepare_only=args.prepare_only)
            return 0 if all(r['status'] in {'qualified', 'prepared'} for r in rows) else 2
        if args.command == "hard-calibration":
            from .hard_cases import CALIBRATION_FAMILIES, prepare_calibration
            rows = prepare_calibration(args.source_cache, args.output_root, args.families or CALIBRATION_FAMILIES,
                                       prepare_only=args.prepare_only)
            return 0 if all(r["status"] in {"prepared", "qualified"} for r in rows) else 2
        if args.command == "hard-pilot":
            from .hard_cases import FAMILIES, prepare_pilot
            rows = prepare_pilot(args.source_cache, args.output_root, args.families or FAMILIES,
                                 prepare_only=args.prepare_only)
            return 0 if all(r["status"] in {"prepared", "qualified"} for r in rows) else 2
        if args.command == "netlist-input":
            from .recovery import prepare_netlist_input
            print(prepare_netlist_input(args.netlist, args.output, seed=args.seed))
            return 0
        if args.command == "qualify-recovery":
            from .recovery import qualify_prepared
            report = qualify_prepared(args.sample.resolve(), timeout=args.timeout)
            print(json.dumps(report, indent=2))
            return 0 if report["status"] == "qualified" else 2
        if args.command == "preflight":
            report = preflight()
            if args.json:
                print(json.dumps(report, indent=2, sort_keys=True))
            else:
                for name, tool in report["tools"].items():
                    marker = "ok" if tool["available"] else "missing"
                    detail = tool["version"] or ""
                    print(f"{name:12} {marker:7} {detail}")
                if not report["ok"]:
                    print(report["requirements_hint"], file=sys.stderr)
            return 0 if report["ok"] else 1
        if args.command == "build":
            output = build(
                args.recipe,
                args.source_root,
                args.output_root,
                impl_root=args.impl_root,
                prepare_only=args.prepare_only,
                multiplier_architecture=args.multiplier_architecture,
            )
            print(output)
            if (output / "evaluator/build.json").exists() and not args.prepare_only:
                report = json.loads((output / "evaluator/build.json").read_text())
                return 0 if report["status"] == "qualified" else 2
            return 0
        if args.command == "check-recovery":
            from .recovery import check_candidate
            mapping = json.loads(args.state_map.read_text()) if args.state_map else None
            if args.screening:
                from exp.reference_check import screen_candidate
                report = screen_candidate(args.sample.resolve(),args.candidate.resolve(),args.output.resolve(),state_map=mapping)
            else:
                report = check_candidate(args.sample, args.candidate, args.output, timeout=args.timeout,
                                         engine=args.engine, named_state_map=mapping, against_reference=True)
            print(json.dumps(report, indent=2, sort_keys=True))
            return 0 if (report.get('success') if args.screening else report['formal']['status']=='equiv') else 2
        if (args.sample / "agent/contract.json").exists():
            from .recovery import validate_recovery
            report = validate_recovery(args.sample)
        else:
            report = validate_sample(args.sample)
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    except VerificationMismatch as exc:
        print(f"verification mismatch: {exc}", file=sys.stderr)
        return 2
    except DatasetError as exc:
        print(f"dataset error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
