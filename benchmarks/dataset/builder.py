"""Build reproducible spec/implementation equivalence datasets from local RTL."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import resource
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Iterable

from .multiplier import (
    CUSTOM_MULTIPLIER_ARCHITECTURES,
    MULTIPLIER_ARCHITECTURES,
    generate_techmap,
    multiplier_configs,
)


SCHEMA_VERSION = 1
PACKAGE_DIR = Path(__file__).resolve().parent
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")
VERILOG_ID_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
WORD_ARITHMETIC_CELLS = {
    "$add",
    "$sub",
    "$mul",
    "$div",
    "$divfloor",
    "$mod",
    "$modfloor",
    "$pow",
    "$shl",
    "$shr",
    "$sshl",
    "$sshr",
    "$shift",
    "$shiftx",
}
SEQUENTIAL_CELL_RE = re.compile(
    r"(?:\$[a-z_]*dff|\$ff|\$[a-z_]*latch|\$sr|\$mem|"
    r"\$_[A-Z0-9_]*(?:DFF|LATCH)[A-Z0-9_]*_)",
    re.IGNORECASE,
)
CONTROL_CELL_RE = re.compile(
    r"(?:\$mux|\$pmux|\$bmux|\$demux|\$logic_|\$reduce_|\$eq|\$ne|\$lt|\$le|\$gt|\$ge)",
    re.IGNORECASE,
)
RESULT_STATES = {"PASS", "FAIL", "TIMEOUT", "NOT_RUN", "ERROR", "UNKNOWN"}
BTOR_SOLVERS = ("btormc", "pono", "rIC3")
PRIMITIVE_COMBINATIONAL_CELLS = {
    "BUF",
    "NOT",
    "AND2",
    "OR2",
    "NAND2",
    "NOR2",
    "XOR2",
    "XNOR2",
}
PRIMITIVE_SEQUENTIAL_CELLS = {
    "DFF_N",
    "DFF_P",
    "DFF_NN0",
    "DFF_NN1",
    "DFF_NP0",
    "DFF_NP1",
    "DFF_PN0",
    "DFF_PN1",
    "DFF_PP0",
    "DFF_PP1",
}
REQUIRED_ARTIFACTS = (
    "spec/model.v",
    "impl/model.v",
    "impl/netlist.v",
    "formal/dut.sv",
    "formal/dut.btor2",
    "formal/dut.aig",
)
SHARED_ARTIFACTS = {
    "primitive.lib": "primitive.lib",
    "primitive_cell.v": "primitive_cells.v",
}

# These passes operate only on the arithmetic modules selected below.  They
# deliberately reshape the word-level RTL before technology mapping while
# leaving the surrounding control modules untouched.
PRE_MULTIPLIER_OPTIMIZATION_PASSES = (
    "opt_expr -fine",
    "opt_muxtree",
    "opt_reduce",
    "share",
    "wreduce",
    "opt -nosdff -nodffe",
    "fsm -expand",
    "memory_map",
)

POST_MULTIPLIER_OPTIMIZATION_PASSES = (
    "alumacc",
    "opt -full",
    "opt_clean",
)

# A single resyn2-style ABC round deliberately chooses a structurally
# different implementation without restricting the result to an artificial
# NAND-only basis. Repeating the round tends to converge and can make the
# resulting equivalence problem easier after solver preprocessing.
ABC_LOGIC_REWRITE_SCRIPT = (
    "+strash;"
    "balance;"
    "rewrite;"
    "rewrite,-z;"
    "balance;"
    "refactor;"
    "refactor,-z;"
    "balance;"
    "rewrite,-z;"
    "balance;"
    "dc2;"
    "dch;"
    "map"
)


class DatasetError(RuntimeError):
    """A build or validation error with a user-actionable message."""


class VerificationMismatch(DatasetError):
    """Artifacts were retained, but the result conflicts with the recipe."""


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")


def ys_quote(value: str | Path) -> str:
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _safe_relative(value: str, field: str) -> Path:
    path = Path(value)
    if path.is_absolute() or ".." in path.parts or path == Path("."):
        raise DatasetError(f"{field} must be a safe relative path: {value!r}")
    return path


def _require_object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise DatasetError(f"{field} must be a JSON object")
    return value


def _require_list(value: Any, field: str) -> list[Any]:
    if not isinstance(value, list) or not value:
        raise DatasetError(f"{field} must be a non-empty JSON array")
    return value


def load_recipe(path: Path) -> dict[str, Any]:
    try:
        recipe = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise DatasetError(f"cannot read recipe {path}: {exc}") from exc
    if not isinstance(recipe, dict):
        raise DatasetError("recipe root must be a JSON object")
    if recipe.get("schema_version") != SCHEMA_VERSION:
        raise DatasetError(f"recipe schema_version must be {SCHEMA_VERSION}")
    sample_id = recipe.get("id")
    if not isinstance(sample_id, str) or not ID_RE.fullmatch(sample_id):
        raise DatasetError("recipe id must match [a-z0-9][a-z0-9_]*")

    project = _require_object(recipe.get("project"), "project")
    for field in ("name", "upstream_url"):
        if not isinstance(project.get(field), str) or not project[field]:
            raise DatasetError(f"project.{field} must be a non-empty string")

    source = _require_object(recipe.get("source"), "source")
    verilog_files = _require_list(source.get("verilog_files"), "source.verilog_files")
    files = _require_list(source.get("files"), "source.files")
    for index, value in enumerate(files):
        if not isinstance(value, str):
            raise DatasetError(f"source.files[{index}] must be a string")
        _safe_relative(value, f"source.files[{index}]")
    for value in verilog_files:
        if value not in files:
            raise DatasetError(f"Verilog source {value!r} is missing from source.files")
    for value in source.get("include_dirs", []):
        if not isinstance(value, str):
            raise DatasetError("source.include_dirs entries must be strings")
        _safe_relative(value, "source.include_dirs")
    defines = source.get("defines", [])
    if not isinstance(defines, list) or not all(
        isinstance(item, str) for item in defines
    ):
        raise DatasetError("source.defines must be an array of strings")
    top = source.get("top")
    if not isinstance(top, str) or not VERILOG_ID_RE.fullmatch(top):
        raise DatasetError("source.top must be a simple Verilog identifier")

    mode = recipe.get("mode", "arithmetic")
    if mode not in {"arithmetic", "sequential-recovery", "combinational-recovery"}:
        raise DatasetError("mode must be arithmetic, sequential-recovery or combinational-recovery")
    recovery_mode = mode.endswith("-recovery")
    arithmetic = _require_object(
        recipe.get("arithmetic", {"modules": [top], "sequential": True})
        if recovery_mode else recipe.get("arithmetic"),
        "arithmetic",
    )
    modules = _require_list(arithmetic.get("modules"), "arithmetic.modules")
    if not all(
        isinstance(item, str) and VERILOG_ID_RE.fullmatch(item) for item in modules
    ):
        raise DatasetError("arithmetic.modules must contain simple Verilog identifiers")
    if not isinstance(arithmetic.get("sequential", False), bool):
        raise DatasetError("arithmetic.sequential must be true or false")
    if not isinstance(arithmetic.get("include_submodules", False), bool):
        raise DatasetError("arithmetic.include_submodules must be true or false")
    if arithmetic.get("mapping", "primitive-v1") != "primitive-v1":
        raise DatasetError("arithmetic.mapping must be primitive-v1")
    multiplier_architecture = arithmetic.get("multiplier_architecture", "booth")
    if multiplier_architecture not in MULTIPLIER_ARCHITECTURES:
        choices = ", ".join(sorted(MULTIPLIER_ARCHITECTURES))
        raise DatasetError(
            f"arithmetic.multiplier_architecture must be one of: {choices}"
        )

    formal = _require_object(recipe.get("formal"), "formal")
    expected = formal.get("expected")
    if expected not in {"equivalent", "different", "unknown"}:
        raise DatasetError("formal.expected must be equivalent, different, or unknown")
    outputs = _require_list(formal.get("compare_outputs", ["*"] if recovery_mode else None), "formal.compare_outputs")
    if not all(
        isinstance(item, str) and (VERILOG_ID_RE.fullmatch(item) or (recovery_mode and item == "*")) for item in outputs
    ):
        raise DatasetError("formal.compare_outputs contains an invalid port name")
    clock = formal.get("clock")
    reset = formal.get("reset")
    if clock is not None and (
        not isinstance(clock, str) or not VERILOG_ID_RE.fullmatch(clock)
    ):
        raise DatasetError("formal.clock must be null or a simple port name")
    if reset is not None and (
        not isinstance(reset, str) or not VERILOG_ID_RE.fullmatch(reset)
    ):
        raise DatasetError("formal.reset must be null or a simple port name")
    if formal.get("reset_active", 1) not in (0, 1):
        raise DatasetError("formal.reset_active must be 0 or 1")
    if formal.get("undefined_policy", "preserve") not in {"preserve", "zero"}:
        raise DatasetError("formal.undefined_policy must be preserve or zero")
    alignment = formal.get("elastic_output_alignment")
    if alignment is not None:
        alignment = _require_object(
            alignment, "formal.elastic_output_alignment"
        )
        if clock is None or reset is None:
            raise DatasetError(
                "formal.elastic_output_alignment requires clock and reset"
            )
        for field in ("ready_input", "ready_output", "valid_output"):
            value = alignment.get(field)
            if not isinstance(value, str) or not VERILOG_ID_RE.fullmatch(value):
                raise DatasetError(
                    f"formal.elastic_output_alignment.{field} must be a simple port name"
                )
        data_outputs = _require_list(
            alignment.get("data_outputs"),
            "formal.elastic_output_alignment.data_outputs",
        )
        if not all(
            isinstance(item, str) and VERILOG_ID_RE.fullmatch(item)
            for item in data_outputs
        ):
            raise DatasetError(
                "formal.elastic_output_alignment.data_outputs contains an invalid port name"
            )
        aligned_outputs = {
            alignment["ready_output"],
            alignment["valid_output"],
            *data_outputs,
        }
        if set(outputs) != aligned_outputs or len(outputs) != len(aligned_outputs):
            raise DatasetError(
                "formal.compare_outputs must contain exactly the elastic alignment "
                "ready, valid, and data outputs"
            )
    for field, default in (
        ("proof_timeout_seconds", 300),
        ("btor_depth", 20),
        ("btor_timeout_seconds", 300),
    ):
        value = formal.get(field, default)
        if not isinstance(value, int) or value <= 0:
            raise DatasetError(f"formal.{field} must be a positive integer")
    return recipe


def _command_version(executable: str, arguments: list[str]) -> dict[str, Any]:
    path = shutil.which(executable)
    if path is None:
        return {"available": False, "path": None, "version": None}
    try:
        proc = subprocess.run(
            [executable, *arguments],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=10,
            check=False,
        )
        lines = proc.stdout.strip().splitlines()
        version = lines[0] if lines else f"exit {proc.returncode}"
    except (OSError, subprocess.TimeoutExpired) as exc:
        version = str(exc)
    return {"available": True, "path": path, "version": version}


def preflight() -> dict[str, Any]:
    tools = {
        "python": {
            "available": True,
            "path": sys.executable,
            "version": platform.python_version(),
        },
        "yosys": _command_version("yosys", ["-V"]),
        "yosys-abc": _command_version("yosys-abc", ["-h"]),
        "sby": _command_version("sby", ["--version"]),
        "btorsim": _command_version("btorsim", ["--help"]),
    }
    for solver in BTOR_SOLVERS:
        tools[solver] = _command_version(solver, ["--version"])
    missing_core = [
        name
        for name in ("yosys", "yosys-abc", "sby", "btorsim")
        if not tools[name]["available"]
    ]
    available_btor = [name for name in BTOR_SOLVERS if tools[name]["available"]]
    return {
        "ok": not missing_core and bool(available_btor),
        "oss_cad_suite_release": "2026-07-29",
        "tools": tools,
        "missing_core": missing_core,
        "available_btor_solvers": available_btor,
        "requirements_hint": (
            "Install and activate OSS CAD Suite 2026-07-29; see "
            "benchmarks/dataset/toolchain.lock.json"
        ),
    }


def _run(
    command: list[str],
    *,
    cwd: Path,
    log: Path,
    timeout: int,
    allow_nonzero: bool = False,
) -> dict[str, Any]:
    started = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=cwd,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
        output = proc.stdout
        timed_out = False
        returncode = proc.returncode
    except subprocess.TimeoutExpired as exc:
        raw = exc.stdout or ""
        output = raw.decode() if isinstance(raw, bytes) else raw
        output += f"\nTIMEOUT after {timeout} seconds\n"
        timed_out = True
        returncode = None
    elapsed = time.monotonic() - started
    output = _portable_log_text(output, cwd)
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text(output)
    result = {
        "command": command,
        "returncode": returncode,
        "timed_out": timed_out,
        "wall_seconds": round(elapsed, 6),
        "children_peak_rss_kb": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
    }
    if timed_out and not allow_nonzero:
        raise DatasetError(f"command timed out after {timeout}s; see {log}")
    if returncode and not allow_nonzero:
        raise DatasetError(f"command failed ({returncode}); see {log}")
    return result


def _portable_log_text(text: str, cwd: Path) -> str:
    text = text.replace(str(cwd.resolve()), ".")
    return re.sub(
        r"/[^ \n\t`'\"():]*/share/yosys/(simcells|techmap)\.v",
        r"+/\1.v",
        text,
    )


def _sanitize_log(path: Path, cwd: Path) -> None:
    if path.is_file():
        path.write_text(_portable_log_text(path.read_text(), cwd))


def _copy_sources(recipe: dict[str, Any], source_root: Path, destination: Path) -> None:
    if not source_root.is_dir():
        raise DatasetError(f"source root is not a directory: {source_root}")
    for value in recipe["source"]["files"]:
        relative = _safe_relative(value, "source.files")
        source = source_root / relative
        if not source.is_file():
            raise DatasetError(f"required source file does not exist: {source}")
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _ensure_shared_artifacts(output_root: Path) -> Path:
    library = output_root / "lib"
    library.mkdir(parents=True, exist_ok=True)
    for target_name, source_name in SHARED_ARTIFACTS.items():
        source = PACKAGE_DIR / "lib" / source_name
        target = library / target_name
        if target.exists():
            if not target.is_file() or sha256(target) != sha256(source):
                raise DatasetError(
                    f"shared artifact differs from the bundled version: {target}"
                )
            continue
        shutil.copyfile(source, target)
    return library


def _read_command(recipe: dict[str, Any], source_prefix: Path) -> str:
    source = recipe["source"]
    arguments = ["read_verilog", "-sv"]
    for include_dir in source.get("include_dirs", []):
        arguments.append("-I" + str(source_prefix / include_dir))
    for define in source.get("defines", []):
        if any(char.isspace() for char in define):
            raise DatasetError(f"source define must not contain whitespace: {define!r}")
        arguments.append("-D" + define)
    arguments.extend(
        ys_quote(source_prefix / relative) for relative in source["verilog_files"]
    )
    return " ".join(arguments)


def _yosys(
    sample: Path, script_name: str, lines: Iterable[str], timeout: int = 300
) -> dict[str, Any]:
    script = sample / "logs" / f"{script_name}.ys"
    script.write_text("\n".join(lines) + "\n")
    result = _run(
        ["yosys", "-ql", f"logs/{script_name}.log", f"logs/{script_name}.ys"],
        cwd=sample,
        log=sample / "logs" / f"{script_name}.driver.log",
        timeout=timeout,
    )
    _sanitize_log(sample / "logs" / f"{script_name}.log", sample)
    return result


def _load_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise DatasetError(f"cannot parse generated JSON {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise DatasetError(f"generated JSON is not an object: {path}")
    return value


def _module_cells(module: dict[str, Any]) -> Counter[str]:
    return Counter(
        cell.get("type", "<missing>")
        for cell in module.get("cells", {}).values()
        if isinstance(cell, dict)
    )


def _assert_structure(
    recipe: dict[str, Any],
    spec: dict[str, Any],
    impl_before: dict[str, Any],
    impl_after: dict[str, Any],
    same_source: bool,
    arithmetic_modules: list[str],
) -> dict[str, Any]:
    spec_modules = spec.get("modules", {})
    before_modules = impl_before.get("modules", {})
    after_modules = impl_after.get("modules", {})
    arithmetic_is_sequential = recipe["arithmetic"].get("sequential", False)
    sequential_cells: dict[str, list[str]] = {}
    for name in arithmetic_modules:
        if name not in spec_modules:
            raise DatasetError(f"arithmetic module was not elaborated: {name}")
        cell_types = _module_cells(spec_modules[name])
        sequential = sorted(
            kind for kind in cell_types if SEQUENTIAL_CELL_RE.search(kind)
        )
        sequential_cells[name] = sequential
        if sequential and not arithmetic_is_sequential:
            raise DatasetError(
                f"arithmetic module {name} contains state but recipe declares "
                f"sequential=false: {', '.join(sequential)}"
            )
    spec_arithmetic = Counter()
    impl_arithmetic = Counter()
    for name in arithmetic_modules:
        spec_arithmetic.update(_module_cells(spec_modules[name]))
        impl_arithmetic.update(_module_cells(after_modules[name]))
    word_spec = {
        name: count
        for name, count in spec_arithmetic.items()
        if name in WORD_ARITHMETIC_CELLS
    }
    word_impl = {
        name: count
        for name, count in impl_arithmetic.items()
        if name in WORD_ARITHMETIC_CELLS
    }
    if not word_spec:
        raise DatasetError(
            "selected arithmetic modules contain no word-level arithmetic cells"
        )
    if word_impl:
        raise DatasetError(
            f"impl arithmetic still contains word-level cells: {word_impl}"
        )
    illegal_impl = {
        name: count
        for name, count in impl_arithmetic.items()
        if name not in PRIMITIVE_COMBINATIONAL_CELLS
        and name not in PRIMITIVE_SEQUENTIAL_CELLS
        and name not in arithmetic_modules
    }
    if illegal_impl:
        raise DatasetError(
            "impl arithmetic contains cells outside the primitive library: "
            f"{illegal_impl}"
        )

    non_arithmetic = sorted(set(spec_modules) - set(arithmetic_modules))
    changed_control: list[str] = []
    if same_source:
        for name in non_arithmetic:
            if spec_modules.get(name) != before_modules.get(name):
                changed_control.append(name)
        if changed_control:
            raise DatasetError(
                "non-arithmetic modules changed before mapping: "
                + ", ".join(changed_control)
            )
    control_cells = Counter()
    for name in non_arithmetic:
        control_cells.update(_module_cells(spec_modules[name]))
    return {
        "requested_arithmetic_modules": recipe["arithmetic"]["modules"],
        "arithmetic_modules": arithmetic_modules,
        "arithmetic_sequential": arithmetic_is_sequential,
        "spec_arithmetic_sequential_cells": sequential_cells,
        "spec_arithmetic_cells": dict(sorted(spec_arithmetic.items())),
        "impl_arithmetic_cells": dict(sorted(impl_arithmetic.items())),
        "allowed_combinational_cells": sorted(PRIMITIVE_COMBINATIONAL_CELLS),
        "allowed_sequential_cells": sorted(PRIMITIVE_SEQUENTIAL_CELLS),
        "spec_word_arithmetic_cells": word_spec,
        "control_cells": dict(sorted(control_cells.items())),
        "control_cell_count": sum(control_cells.values()),
        "control_operators_present": any(
            CONTROL_CELL_RE.search(name) for name in control_cells
        ),
        "same_source_control_match": same_source and not changed_control,
    }


def _rename_lines(modules: Iterable[str], prefix: str) -> list[str]:
    names = sorted(modules)
    # Yosys' ``rename`` changes the module name but deliberately leaves cell
    # types untouched. Update hierarchy references first so the emitted model
    # remains self-contained after namespacing. These names come from Yosys'
    # own JSON and are already valid RTLIL tokens; quoting would preserve the
    # backslash in $paramod names as a literal extra backslash.
    return [
        *[f"chtype -map {name} {prefix}{name}" for name in names],
        *[f"rename {name} {prefix}{name}" for name in names],
    ]


def _resolve_arithmetic_modules(
    requested: Iterable[str], available: Iterable[str]
) -> set[str]:
    available_names = set(available)
    resolved: set[str] = set()
    for logical_name in requested:
        if logical_name in available_names:
            resolved.add(logical_name)
            continue
        matches = sorted(
            name
            for name in available_names
            if name.endswith("\\" + logical_name)
            or name.startswith("$paramod\\" + logical_name + "\\")
        )
        if not matches:
            raise DatasetError(
                f"arithmetic module is not reachable from the top: {logical_name}"
            )
        if len(matches) > 1:
            raise DatasetError(
                f"arithmetic module {logical_name} has multiple parameterized "
                "elaborations: " + ", ".join(matches)
            )
        resolved.add(matches[0])
    return resolved


def _include_module_descendants(roots: set[str], modules: dict[str, Any]) -> set[str]:
    selected = set(roots)
    pending = list(roots)
    while pending:
        module_name = pending.pop()
        for cell_type in _module_cells(modules[module_name]):
            if cell_type in modules and cell_type not in selected:
                selected.add(cell_type)
                pending.append(cell_type)
    return selected


def _multiplier_lowering_passes(
    architecture: str, custom_map: Path | None = None
) -> list[str]:
    if architecture == "array":
        return []
    if architecture == "booth":
        return ["booth"]
    if architecture == "booth-lowpower":
        return ["booth -lowpower"]
    if architecture in CUSTOM_MULTIPLIER_ARCHITECTURES:
        if custom_map is None:
            raise DatasetError(
                f"{architecture} multiplier lowering requires a generated techmap"
            )
        return [f"techmap -map {ys_quote(custom_map)}"]
    raise DatasetError(f"unknown multiplier architecture: {architecture}")


def _build_models(
    sample: Path,
    recipe: dict[str, Any],
    spec_prefix: Path,
    impl_prefix: Path,
    same_source: bool,
    shared_root: Path,
) -> tuple[dict[str, Any], dict[str, Any]]:
    top = recipe["source"]["top"]
    common_tail = [f"hierarchy -check -top {top}", "proc", "opt_clean"]
    if recipe["formal"].get("undefined_policy", "preserve") == "zero":
        common_tail.append("setundef -zero")
    common_tail.append("check")

    spec_json_path = sample / "reports" / "spec_structure.json"
    _yosys(
        sample,
        "spec",
        [
            _read_command(recipe, spec_prefix),
            *common_tail,
            f"write_json {ys_quote(spec_json_path.relative_to(sample))}",
        ],
    )
    spec_json = _load_json(spec_json_path)
    modules = set(spec_json.get("modules", {}))
    if top not in modules:
        raise DatasetError(f"top module was not elaborated: {top}")
    arithmetic = _resolve_arithmetic_modules(recipe["arithmetic"]["modules"], modules)
    if recipe["arithmetic"].get("include_submodules", False):
        arithmetic = _include_module_descendants(arithmetic, spec_json["modules"])

    spec_lines = [
        _read_command(recipe, spec_prefix),
        *common_tail,
        *_rename_lines(modules, "spec__"),
        "select *",
        "write_verilog -noattr spec/model.v",
    ]
    _yosys(sample, "write_spec_model", spec_lines)

    impl_before_path = sample / "reports" / "impl_before_mapping.json"
    multiplier_input_path = sample / "reports" / "impl_multiplier_input.json"
    impl_after_path = sample / "reports" / "impl_structure.json"
    primitive_lib = Path(os.path.relpath(shared_root / "primitive.lib", sample))
    multiplier_architecture = recipe["arithmetic"].get(
        "multiplier_architecture", "booth"
    )
    custom_map: Path | None = None
    multiplier_report: list[dict[str, Any]] = []

    if multiplier_architecture in CUSTOM_MULTIPLIER_ARCHITECTURES:
        inspect_lines = [
            _read_command(recipe, impl_prefix),
            *common_tail,
            f"write_json {ys_quote(impl_before_path.relative_to(sample))}",
            "select -clear",
            "select -none",
            *[f"select -add {name}" for name in sorted(arithmetic)],
            *PRE_MULTIPLIER_OPTIMIZATION_PASSES,
            f"write_json {ys_quote(multiplier_input_path.relative_to(sample))}",
        ]
        _yosys(sample, "inspect_impl_multipliers", inspect_lines)
        multiplier_input = _load_json(multiplier_input_path)
        try:
            configs = multiplier_configs(multiplier_input, sorted(arithmetic))
        except ValueError as exc:
            raise DatasetError(str(exc)) from exc
        if not configs:
            raise DatasetError(
                "selected arithmetic modules contain no $mul cells for "
                f"{multiplier_architecture} lowering"
            )
        try:
            techmap_text, multiplier_report = generate_techmap(
                configs, multiplier_architecture
            )
        except ValueError as exc:
            raise DatasetError(str(exc)) from exc
        custom_map = Path("logs/multiplier_map.v")
        (sample / custom_map).write_text(techmap_text)

    impl_lines = [
        _read_command(recipe, impl_prefix),
        *common_tail,
        *(
            []
            if custom_map is not None
            else [f"write_json {ys_quote(impl_before_path.relative_to(sample))}"]
        ),
        "select -clear",
        "select -none",
        *[f"select -add {name}" for name in sorted(arithmetic)],
        *PRE_MULTIPLIER_OPTIMIZATION_PASSES,
        *_multiplier_lowering_passes(multiplier_architecture, custom_map),
        *POST_MULTIPLIER_OPTIMIZATION_PASSES,
        "techmap",
        "opt -full",
        f"dfflibmap -liberty {ys_quote(primitive_lib)}",
        (
            f"abc -liberty {ys_quote(primitive_lib)} "
            f"-script {ys_quote(ABC_LOGIC_REWRITE_SCRIPT)}"
        ),
        "opt_clean",
        "select *",
        "check",
        f"write_json {ys_quote(impl_after_path.relative_to(sample))}",
        *_rename_lines(modules, "impl__"),
        "select -clear",
        "select -none",
        *[f"select -add impl__{name}" for name in sorted(modules - arithmetic)],
        "write_verilog -noattr -selected impl/model.v",
        "select -clear",
        "select -none",
        *[f"select -add impl__{name}" for name in sorted(arithmetic)],
        "write_verilog -noattr -noexpr -selected impl/netlist.v",
    ]
    _yosys(sample, "write_impl_model", impl_lines)
    impl_before = _load_json(impl_before_path)
    impl_after = _load_json(impl_after_path)
    structure = _assert_structure(
        recipe,
        spec_json,
        impl_before,
        impl_after,
        same_source,
        sorted(arithmetic),
    )
    write_json(
        sample / "impl" / "multiplier.json",
        {
            "architecture": multiplier_architecture,
            "generator": (
                "netx-structural-v1"
                if multiplier_architecture in CUSTOM_MULTIPLIER_ARCHITECTURES
                else "yosys"
            ),
            "configurations": multiplier_report,
        },
    )
    # The raw Yosys JSON is only an internal audit representation. In a large
    # IP it can dwarf every useful artifact and contains tool-install source
    # attributes, so retain the compact structural summary instead.
    for path in (
        spec_json_path,
        impl_before_path,
        multiplier_input_path,
        impl_after_path,
    ):
        if path.exists():
            path.unlink()
    return spec_json, structure


def _port_width(port: dict[str, Any]) -> int:
    bits = port.get("bits")
    if not isinstance(bits, list) or not bits:
        raise DatasetError("top port has no bits")
    return len(bits)


def _declaration(kind: str, name: str, width: int) -> str:
    dimension = "" if width == 1 else f"[{width - 1}:0] "
    return f"  {kind} wire {dimension}{name};"


def _generate_dut(
    sample: Path, recipe: dict[str, Any], design: dict[str, Any]
) -> dict[str, Any]:
    top = recipe["source"]["top"]
    module = design["modules"][top]
    ports = module.get("ports", {})
    if not isinstance(ports, dict) or not ports:
        raise DatasetError("top module has no ports")
    for name, port in ports.items():
        if not VERILOG_ID_RE.fullmatch(name):
            raise DatasetError(f"v1 requires simple top port names: {name!r}")
        if port.get("direction") not in {"input", "output"}:
            raise DatasetError(
                f"v1 does not support {port.get('direction')} port {name}"
            )

    formal = recipe["formal"]
    compare_outputs = formal["compare_outputs"]
    for name in compare_outputs:
        if name not in ports or ports[name].get("direction") != "output":
            raise DatasetError(f"compare output is not a top output port: {name}")
    for role in ("clock", "reset"):
        name = formal.get(role)
        if name is not None:
            if name not in ports or ports[name].get("direction") != "input":
                raise DatasetError(f"formal.{role} is not a top input port: {name}")
            if _port_width(ports[name]) != 1:
                raise DatasetError(f"formal.{role} must be one bit: {name}")
    if formal.get("clock") is None and formal.get("reset") is not None:
        raise DatasetError("formal.reset requires formal.clock")

    alignment = formal.get("elastic_output_alignment")
    if alignment is not None:
        ready_input = alignment["ready_input"]
        ready_output = alignment["ready_output"]
        valid_output = alignment["valid_output"]
        data_outputs = alignment["data_outputs"]
        for name in (ready_input,):
            if name not in ports or ports[name].get("direction") != "input":
                raise DatasetError(
                    "elastic alignment ready input is not a top input port: " + name
                )
            if _port_width(ports[name]) != 1:
                raise DatasetError(
                    "elastic alignment ready input must be one bit: " + name
                )
        for name in (ready_output, valid_output, *data_outputs):
            if name not in ports or ports[name].get("direction") != "output":
                raise DatasetError(
                    "elastic alignment signal is not a top output port: " + name
                )
        for name in (ready_output, valid_output):
            if _port_width(ports[name]) != 1:
                raise DatasetError(
                    "elastic alignment ready/valid outputs must be one bit: " + name
                )

    input_names = [name for name, port in ports.items() if port["direction"] == "input"]
    output_names = [
        name for name, port in ports.items() if port["direction"] == "output"
    ]
    header = ", ".join(input_names)
    lines = [f"module dut({header});"]
    for name in input_names:
        lines.append(_declaration("input", name, _port_width(ports[name])))
    for name in output_names:
        width = _port_width(ports[name])
        lines.append(
            _declaration("wire", f"spec_{name}", width).replace("wire wire", "wire")
        )
        lines.append(
            _declaration("wire", f"impl_{name}", width).replace("wire wire", "wire")
        )

    if alignment is not None:
        lines.append("  wire spec_align_ready;")
        lines.append("  reg spec_align_valid;")
        for name in alignment["data_outputs"]:
            width = _port_width(ports[name])
            dimension = "" if width == 1 else f"[{width - 1}:0] "
            lines.append(f"  reg {dimension}spec_align_{name};")

    def instance(
        prefix: str, label: str, input_overrides: dict[str, str] | None = None
    ) -> list[str]:
        input_overrides = input_overrides or {}
        connections = []
        for name, port in ports.items():
            signal = (
                input_overrides.get(name, name)
                if port["direction"] == "input"
                else f"{label}_{name}"
            )
            connections.append(f"    .{name}({signal})")
        return [
            f"  {prefix}{top} u_{label} (",
            ",\n".join(connections),
            "  );",
        ]

    spec_overrides = (
        {alignment["ready_input"]: "spec_align_ready"}
        if alignment is not None
        else {}
    )
    lines.extend(instance("spec__", "spec", spec_overrides))
    lines.extend(instance("impl__", "impl"))
    if alignment is not None:
        ready_input = alignment["ready_input"]
        ready_output = alignment["ready_output"]
        valid_output = alignment["valid_output"]
        data_outputs = alignment["data_outputs"]
        reset_active = formal.get("reset_active", 1)
        reset_edge = "posedge" if reset_active else "negedge"
        lines.extend(
            [
                f"  assign spec_align_ready = ~spec_align_valid | {ready_input};",
                (
                    f"  always @(posedge {formal['clock']}, {reset_edge} "
                    f"{formal['reset']})"
                ),
                f"    if ({formal['reset']} == 1'b{reset_active}) begin",
                "      spec_align_valid <= 1'b0;",
                *[
                    f"      spec_align_{name} <= {_port_width(ports[name])}'b0;"
                    for name in data_outputs
                ],
                "    end else if (spec_align_ready) begin",
                f"      spec_align_valid <= spec_{valid_output};",
                f"      if (spec_{valid_output}) begin",
                *[
                    f"        spec_align_{name} <= spec_{name};"
                    for name in data_outputs
                ],
                "      end",
                "    end",
            ]
        )

        def aligned_spec_signal(name: str) -> str:
            if name == ready_output:
                return f"spec_{name}"
            if name == valid_output:
                return "spec_align_valid"
            return f"spec_align_{name}"

        spec_concat = ", ".join(
            aligned_spec_signal(name) for name in compare_outputs
        )
    else:
        spec_concat = ", ".join(f"spec_{name}" for name in compare_outputs)
    impl_concat = ", ".join(f"impl_{name}" for name in compare_outputs)
    equality = f"{{{spec_concat}}} == {{{impl_concat}}}"
    clock = formal.get("clock")
    reset = formal.get("reset")
    if clock is None:
        lines.extend(["  always @* begin", f"    assert({equality});", "  end"])
    else:
        lines.extend(
            [
                "  reg f_past_valid;",
                "  initial f_past_valid = 1'b0;",
                f"  always @(posedge {clock}) begin",
                "    f_past_valid <= 1'b1;",
            ]
        )
        if reset is not None:
            lines.append(
                f"    if (!f_past_valid) assume({reset} == 1'b{formal.get('reset_active', 1)});"
            )
        lines.extend(
            [
                f"    if (f_past_valid) assert({equality});",
                "  end",
            ]
        )
    lines.append("endmodule")
    path = sample / "formal" / "dut.sv"
    path.write_text("\n".join(lines) + "\n")
    return {
        name: {
            "direction": port["direction"],
            "width": _port_width(port),
        }
        for name, port in ports.items()
    }


def _canonicalize_btor(path: Path) -> str:
    lines: list[str] = []
    previous = 0
    for raw in path.read_text().splitlines():
        line = raw.split(";", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        try:
            node_id = int(fields[0])
        except (IndexError, ValueError) as exc:
            raise DatasetError(f"invalid BTOR2 line: {raw!r}") from exc
        if node_id <= previous:
            raise DatasetError("BTOR2 node IDs are not strictly increasing")
        previous = node_id
        lines.append(line)
    if not lines:
        raise DatasetError("generated BTOR2 is empty")
    return "\n".join(lines) + "\n"


def btor_metrics(path: Path) -> dict[str, Any]:
    sorts: dict[str, int] = {}
    operations: Counter[str] = Counter()
    input_bits = 0
    state_bits = 0
    bad_count = 0
    node_count = 0
    for line in path.read_text().splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        node_count += 1
        node_id, operation = fields[0], fields[1]
        operations[operation] += 1
        if operation == "sort" and len(fields) >= 4 and fields[2] == "bitvec":
            sorts[node_id] = int(fields[3])
        elif operation in {"input", "state"} and len(fields) >= 3:
            width = sorts.get(fields[2], 0)
            if operation == "input":
                input_bits += width
            else:
                state_bits += width
        elif operation == "bad":
            bad_count += 1
    if bad_count == 0:
        raise DatasetError("BTOR2 contains no bad property")
    return {
        "file_bytes": path.stat().st_size,
        "sha256": sha256(path),
        "node_count": node_count,
        "input_bits": input_bits,
        "state_bits": state_bits,
        "bad_count": bad_count,
        "operations": dict(sorted(operations.items())),
    }


def _generate_btor(
    sample: Path, recipe: dict[str, Any], shared_root: Path
) -> dict[str, Any]:
    raw = sample / "formal" / "dut.raw.btor2"
    primitive_cells = Path(os.path.relpath(shared_root / "primitive_cell.v", sample))
    undefined_cleanup = (
        ["setundef -zero", "opt_clean"]
        if recipe["formal"].get("undefined_policy", "preserve") == "zero"
        else []
    )
    _yosys(
        sample,
        "write_btor",
        [
            "read_verilog +/simcells.v",
            f"read_verilog -formal -sv {ys_quote(primitive_cells)} spec/model.v impl/model.v impl/netlist.v formal/dut.sv",
            "hierarchy -check -top dut",
            "proc",
            "async2sync",
            "flatten",
            "opt",
            *undefined_cleanup,
            "chformal -lower",
            "dffunmap",
            "opt_clean",
            "check",
            "write_btor -s formal/dut.raw.btor2",
        ],
    )
    canonical = _canonicalize_btor(raw)
    target = sample / "formal" / "dut.btor2"
    target.write_text(canonical)
    raw.unlink()
    return btor_metrics(target)


def _generate_aig(
    sample: Path, recipe: dict[str, Any], shared_root: Path
) -> dict[str, Any]:
    target = sample / "formal" / "dut.aig"
    primitive_cells = Path(os.path.relpath(shared_root / "primitive_cell.v", sample))
    undefined_cleanup = [
        (
            "setundef -zero"
            if recipe["formal"].get("undefined_policy", "preserve") == "zero"
            else "setundef -anyseq"
        ),
        "opt_clean",
    ]
    _yosys(
        sample,
        "write_aig",
        [
            "read_verilog +/simcells.v",
            f"read_verilog -formal -sv {ys_quote(primitive_cells)} spec/model.v impl/model.v impl/netlist.v formal/dut.sv",
            "hierarchy -check -top dut",
            "proc",
            "async2sync",
            "flatten",
            "opt",
            "memory_map",
            *undefined_cleanup,
            "chformal -lower",
            "techmap",
            "opt -noff",
            "dffunmap",
            "techmap",
            "opt -noff",
            *undefined_cleanup,
            "aigmap",
            "opt_clean",
            "check",
            "write_aiger -symbols formal/dut.aig",
        ],
    )
    if not target.is_file() or target.stat().st_size == 0:
        raise DatasetError("Yosys did not produce formal/dut.aig")
    return {
        "file_bytes": target.stat().st_size,
        "sha256": sha256(target),
    }


def _sby_text(
    mode: str,
    timeout: int,
    depth: int | None = None,
    *,
    engines: list[str] | None = None,
    autotune: bool = True,
    primitive_cells_source: str = "../../../lib/primitive_cell.v",
    undefined_policy: str = "preserve",
    lower_formal: bool = False,
) -> str:
    options = [f"mode {mode}", f"timeout {timeout}", "expect pass,fail"]
    if depth is not None:
        options.append(f"depth {depth}")
    engines = engines or (["smtbmc"] if mode == "prove" else ["btor btormc"])
    lines = [
        "[options]",
        *options,
        "",
        "[engines]",
        *engines,
        "",
    ]
    if autotune:
        lines.extend(
            [
                "[autotune]",
                f"timeout {timeout}",
                "parallel auto",
                "",
            ]
        )
    script = [
        "[script]",
        "read_verilog +/simcells.v",
        "read_verilog -formal -sv primitive_cells.v spec_model.v impl_model.v netlist.v dut.sv",
        "prep -top dut",
    ]
    if lower_formal:
        script.append("chformal -lower")
    if undefined_policy == "zero":
        script.extend(["setundef -zero", "opt_clean"])
    lines.extend(
        [
            *script,
            "",
            "[files]",
            "spec_model.v ../spec/model.v",
            "impl_model.v ../impl/model.v",
            "netlist.v ../impl/netlist.v",
            f"primitive_cells.v {primitive_cells_source}",
            "dut.sv dut.sv",
            "",
        ]
    )
    return "\n".join(lines)


def _write_sby_files(
    sample: Path,
    recipe: dict[str, Any],
    btor_solvers: list[str],
    shared_root: Path,
) -> None:
    formal = recipe["formal"]
    undefined_policy = formal.get("undefined_policy", "preserve")
    proof_mode = "prove" if formal.get("clock") is not None else "bmc"
    proof_depth = None if proof_mode == "prove" else 1
    lower_formal = formal.get("clock") is None
    primitive_cells_source = os.path.relpath(
        shared_root / "primitive_cell.v", sample / "formal"
    )
    (sample / "formal" / "equivalence.sby").write_text(
        _sby_text(
            proof_mode,
            formal.get("proof_timeout_seconds", 300),
            proof_depth,
            undefined_policy=undefined_policy,
            lower_formal=lower_formal,
            primitive_cells_source=primitive_cells_source,
        )
    )
    candidates = btor_solvers or list(BTOR_SOLVERS)
    (sample / "formal" / "btor_benchmark.sby").write_text(
        _sby_text(
            "bmc",
            formal.get("btor_timeout_seconds", 300),
            formal.get("btor_depth", 20),
            engines=[f"btor {solver}" for solver in candidates],
            autotune=False,
            undefined_policy=undefined_policy,
            lower_formal=lower_formal,
            primitive_cells_source=primitive_cells_source,
        )
    )


def _parse_autotune(output: str) -> tuple[str, str | None]:
    matches = re.findall(
        r"#1:\s+engine_\d+:\s+(.+?)\s+\([^)]*status=(PASS|FAIL|TIMEOUT|UNKNOWN|ERROR)",
        output,
        flags=re.IGNORECASE,
    )
    if matches:
        engine, status = matches[-1]
        return status.upper(), engine.strip()
    summaries = re.findall(
        r"summary:\s+engine_\d+\s+\((.+?)\)\s+returned\s+"
        r"(PASS|FAIL|TIMEOUT|UNKNOWN|ERROR)",
        output,
        flags=re.IGNORECASE,
    )
    if summaries:
        engine, status = summaries[-1]
        return status.upper(), engine.strip()
    for status in ("PASS", "FAIL", "TIMEOUT", "UNKNOWN", "ERROR"):
        if re.search(rf"DONE \({status}(?:,|\))", output):
            return status, None
    return "UNKNOWN", None


def _replace_engine(config: str, engine: str) -> str:
    return re.sub(
        r"(?ms)^\[engines\]\n.*?(?=\n\[)",
        f"[engines]\n{engine}\n",
        config,
        count=1,
    )


def _run_formal(sample: Path, recipe: dict[str, Any]) -> dict[str, Any]:
    formal = recipe["formal"]
    proof_timeout = formal.get("proof_timeout_seconds", 300)
    proof = _run(
        [
            "sby",
            "--autotune",
            "-f",
            "-d",
            "../logs/proof_work",
            "equivalence.sby",
        ],
        cwd=sample / "formal",
        log=sample / "logs" / "proof_autotune.log",
        timeout=proof_timeout + 60,
        allow_nonzero=True,
    )
    if proof["timed_out"]:
        proof_status, proof_engine = "TIMEOUT", None
    else:
        proof_output = (sample / "logs" / "proof_autotune.log").read_text()
        proof_status, proof_engine = _parse_autotune(proof_output)
        if proof["returncode"] and proof_status == "UNKNOWN":
            proof_status = "ERROR"

    benchmark_timeout = formal.get("btor_timeout_seconds", 300)
    benchmark = _run(
        [
            "sby",
            "-f",
            "-d",
            "../logs/btor_selection_work",
            "btor_benchmark.sby",
        ],
        cwd=sample / "formal",
        log=sample / "logs" / "btor_selection.log",
        timeout=benchmark_timeout + 60,
        allow_nonzero=True,
    )
    isolated: dict[str, Any] | None = None
    if benchmark["timed_out"]:
        benchmark_status, benchmark_engine = "TIMEOUT", None
    else:
        benchmark_output = (sample / "logs" / "btor_selection.log").read_text()
        benchmark_status, benchmark_engine = _parse_autotune(benchmark_output)
        if benchmark["returncode"] and benchmark_status == "UNKNOWN":
            benchmark_status = "ERROR"
    if benchmark_engine and benchmark_engine.startswith("btor "):
        isolated_path = sample / "formal" / "btor_benchmark_selected.sby"
        isolated_path.write_text(
            _replace_engine(
                (sample / "formal" / "btor_benchmark.sby").read_text(),
                benchmark_engine,
            )
        )
        isolated = _run(
            [
                "sby",
                "-f",
                "-d",
                "../logs/btor_selected_work",
                "btor_benchmark_selected.sby",
            ],
            cwd=sample / "formal",
            log=sample / "logs" / "btor_selected.log",
            timeout=benchmark_timeout + 60,
            allow_nonzero=True,
        )
        if isolated["timed_out"]:
            benchmark_status = "TIMEOUT"
        else:
            selected_output = (sample / "logs" / "btor_selected.log").read_text()
            benchmark_status, _ = _parse_autotune(selected_output)
            if isolated["returncode"] and benchmark_status == "UNKNOWN":
                benchmark_status = "ERROR"

    return {
        "proof": {
            "status": proof_status,
            "engine": proof_engine,
            **proof,
        },
        "btor_benchmark": {
            "status": benchmark_status,
            "engine": benchmark_engine,
            "depth": formal.get("btor_depth", 20),
            "selection": benchmark,
            "isolated": isolated,
        },
    }


def _expected_matches(expected: str, status: str) -> bool:
    if expected == "unknown":
        return status in RESULT_STATES
    if expected == "equivalent":
        return status == "PASS"
    return status == "FAIL"


def build(
    recipe_path: Path,
    source_root: Path,
    output_root: Path,
    *,
    impl_root: Path | None = None,
    prepare_only: bool = False,
    multiplier_architecture: str | None = None,
) -> Path:
    recipe_path = recipe_path.resolve()
    source_root = source_root.resolve()
    impl_root = impl_root.resolve() if impl_root else source_root
    recipe = load_recipe(recipe_path)
    if recipe.get("mode", "").endswith("-recovery"):
        if impl_root != source_root or multiplier_architecture is not None:
            raise DatasetError("recovery mode uses its own frozen synthesis configuration")
        from .recovery import build_recovery

        return build_recovery(recipe, source_root, output_root, prepare_only=prepare_only)
    if multiplier_architecture is not None:
        if multiplier_architecture not in MULTIPLIER_ARCHITECTURES:
            choices = ", ".join(sorted(MULTIPLIER_ARCHITECTURES))
            raise DatasetError(f"multiplier architecture must be one of: {choices}")
        recipe["arithmetic"]["multiplier_architecture"] = multiplier_architecture
    output_root = output_root.resolve()
    circuit_class = "SEC" if recipe["formal"].get("clock") is not None else "LEC"
    for category in ("LEC", "SEC"):
        (output_root / category).mkdir(parents=True, exist_ok=True)
    sample = output_root / circuit_class / recipe["id"]
    if sample.exists():
        raise DatasetError(f"output already exists; refusing to overwrite: {sample}")

    flight = preflight()
    if (
        not flight["tools"]["yosys"]["available"]
        or not flight["tools"]["yosys-abc"]["available"]
    ):
        raise DatasetError("Yosys and yosys-abc are required even for --prepare-only")
    if not prepare_only and not flight["ok"]:
        raise DatasetError(
            "full build requirements are missing: "
            + ", ".join(flight["missing_core"] or ["BTOR solver"])
            + ". "
            + flight["requirements_hint"]
        )

    shared_root = _ensure_shared_artifacts(output_root)

    for directory in (
        "source/spec",
        "spec",
        "impl",
        "formal",
        "reports",
        "logs",
        "traces",
    ):
        (sample / directory).mkdir(parents=True, exist_ok=True)

    same_source = source_root == impl_root
    _copy_sources(recipe, source_root, sample / "source" / "spec")
    if same_source:
        impl_prefix = Path("source/spec")
    else:
        (sample / "source" / "impl").mkdir(parents=True, exist_ok=True)
        _copy_sources(recipe, impl_root, sample / "source" / "impl")
        impl_prefix = Path("source/impl")

    design, _structure = _build_models(
        sample,
        recipe,
        Path("source/spec"),
        impl_prefix,
        same_source,
        shared_root,
    )
    _generate_dut(sample, recipe, design)
    _generate_btor(sample, recipe, shared_root)
    _generate_aig(sample, recipe, shared_root)
    _write_sby_files(
        sample,
        recipe,
        flight["available_btor_solvers"],
        shared_root,
    )

    if prepare_only:
        formal_report = {
            "proof": {"status": "NOT_RUN", "engine": None},
            "btor_benchmark": {
                "status": "NOT_RUN",
                "engine": None,
                "depth": recipe["formal"].get("btor_depth", 20),
            },
        }
    else:
        formal_report = _run_formal(sample, recipe)
    metadata = {
        "source": recipe["project"]["upstream_url"],
        "module": recipe["source"]["top"],
        "ip": recipe["arithmetic"]["modules"],
    }
    write_json(sample / "meta.json", metadata)

    for transient in ("source", "reports", "logs", "traces"):
        shutil.rmtree(sample / transient)
    for sby_file in (sample / "formal").glob("*.sby"):
        sby_file.unlink()

    proof_status = formal_report["proof"]["status"]
    if not prepare_only and not _expected_matches(
        recipe["formal"]["expected"], proof_status
    ):
        raise VerificationMismatch(
            f"proof result {proof_status} does not match expected "
            f"{recipe['formal']['expected']}; artifacts retained in {sample}"
        )
    return sample


def validate_sample(sample: Path) -> dict[str, Any]:
    sample = sample.resolve()
    metadata_path = sample / "meta.json"
    if not metadata_path.is_file():
        raise DatasetError(f"missing metadata: {metadata_path}")
    metadata = _load_json(metadata_path)
    if set(metadata) != {"source", "module", "ip"}:
        raise DatasetError("meta.json must contain only source, module, and ip")
    if not isinstance(metadata["source"], str) or not metadata["source"]:
        raise DatasetError("meta.source must be a non-empty URL")
    if not isinstance(metadata["module"], str) or not metadata["module"]:
        raise DatasetError("meta.module must be a non-empty module name")
    if not isinstance(metadata["ip"], list) or not metadata["ip"]:
        raise DatasetError("meta.ip must be a non-empty array")
    if sample.parent.name not in {"LEC", "SEC"}:
        raise DatasetError("sample must be located under LEC or SEC")
    for relative in REQUIRED_ARTIFACTS:
        if not (sample / relative).is_file():
            raise DatasetError(f"missing required artifact: {relative}")
    for name, bundled_name in SHARED_ARTIFACTS.items():
        path = sample.parent.parent / "lib" / name
        if not path.is_file():
            raise DatasetError(f"missing shared artifact: lib/{name}")
        if sha256(path) != sha256(PACKAGE_DIR / "lib" / bundled_name):
            raise DatasetError(f"shared artifact hash mismatch: lib/{name}")
    metrics = btor_metrics(sample / "formal" / "dut.btor2")
    aig_header = (sample / "formal" / "dut.aig").read_bytes()[:4]
    if not aig_header.startswith((b"aig", b"aag")):
        raise DatasetError("formal/dut.aig is not an AIGER file")
    for generated in (
        sample / "spec" / "model.v",
        sample / "impl" / "model.v",
        sample / "impl" / "netlist.v",
        sample / "formal" / "dut.sv",
        sample / "formal" / "dut.btor2",
    ):
        text = generated.read_text()
        if "/tmp/" in text or str(sample) in text:
            raise DatasetError(
                f"generated artifact contains an absolute path: {generated}"
            )
    return {
        "id": sample.name,
        "class": sample.parent.name,
        "valid": True,
        "source": metadata["source"],
        "module": metadata["module"],
        "ip": metadata["ip"],
        "btor2": metrics,
    }
