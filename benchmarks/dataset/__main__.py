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
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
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
            return 0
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
