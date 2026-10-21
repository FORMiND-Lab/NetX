"""Whole-design combinational and reset-based sequential recovery packages.

Only ``agent/`` is a recovery input. Everything else is evaluator-owned.
The existing temporal checker proves its auxiliary invariants, rather than
assuming that equal register names or simulation traces imply equivalence.
"""

from __future__ import annotations

from collections import Counter
import copy
import functools
import json
from pathlib import Path
import random
import re
import shutil
import subprocess
import tempfile
import time

from .builder import (
    DatasetError, PACKAGE_DIR, PRIMITIVE_COMBINATIONAL_CELLS,
    PRIMITIVE_SEQUENTIAL_CELLS, preflight, sha256, write_json, ys_quote,
)
from netx.verify.cec import _abc_cec
from netx.verify.sequential import STATE, check_rtl, execute, normalize, write_log


def yosys(directory: Path, name: str, script: str, timeout: float = 300) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    command = directory / (name + ".ys")
    command.write_text(script + "\n")
    try:
        result = execute(["yosys", "-Q", "-T", "-s", str(command)], directory, timeout)
    except subprocess.TimeoutExpired as exc:
        write_log(directory / (name + ".log"), exc.output)
        raise DatasetError(f"{name} timed out; see {directory}") from exc
    write_log(directory / (name + ".log"), result.stdout)
    if result.returncode:
        raise DatasetError(f"{name} failed: {result.stdout[-1800:]}")


def source_command(recipe: dict, root: Path) -> str:
    source = recipe["source"]
    frontend = source.get("frontend", "verilog")
    if frontend not in {"verilog", "slang"}:
        raise DatasetError("source.frontend must be verilog or slang")
    args = (["plugin -i slang\nread_slang", "--single-unit", "--unroll-limit", "200000", "--top", source["top"]]
            if frontend == "slang" else ["read_verilog", "-sv"])
    if frontend == "slang" and source.get("allow_use_before_declare"):
        args.append("--allow-use-before-declare")
    def quote(path):
        if frontend == "slang":
            if re.search(r"[\s;\"']", str(path)):
                raise DatasetError("slang source paths must not contain whitespace or script delimiters")
            return str(path)
        return ys_quote(path)
    for define in source.get("defines", []):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*(?:=[A-Za-z0-9_]+)?", define):
            raise DatasetError("invalid source define")
        args.append("-D" + define)
    for directory in source.get("include_dirs", []):
        include=str(root/directory)
        # Yosys keeps quotes inside a prefixed -I option literally. Its
        # frontend does not accept a separate quoted directory argument.
        if re.search(r"[\s;\"']",include):
            raise DatasetError('include paths must not contain whitespace or script delimiters')
        args.append('-I'+include)
    parameters = source.get("parameters", {})
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) or not (type(v) is int or
           (frontend == "slang" and isinstance(v, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*::[A-Za-z_][A-Za-z0-9_]*", v)))
           for k, v in parameters.items()):
        raise DatasetError("parameters must be integers or qualified enum members")
    if frontend == "slang":
        args += [f"-G{k}={v}" for k, v in parameters.items()]
    args += [quote(root / p) for p in source["verilog_files"]]
    command = " ".join(args)
    if parameters and frontend == "verilog":
        command += "\nchparam " + " ".join(f"-set {k} {v}" for k, v in parameters.items()) + " " + source["top"]
    return command


def anonymize(graph: dict, top: str, clock: str, reset: str, seed: int):
    """Rebuild scalar internal wires; do not leak RTL word grouping or attributes."""
    original = graph["modules"][top]
    initial = {}
    for wire in original["netnames"].values():
        if value := wire.get("attributes", {}).get("init"):
            for bit, init in zip(wire["bits"], reversed(value)):
                if init in "01" and isinstance(bit, int):
                    if bit in initial and initial[bit] != init:
                        raise DatasetError("conflicting initial values on mapped aliases")
                    initial[bit] = init
    mapping = {name: ("clk" if name == clock else "rst" if name == reset else f"p{i}")
               for i, name in enumerate(original["ports"])}
    module = {"attributes": {"top": "1"}, "ports": {}, "cells": {}, "netnames": {}}
    for name, port in original["ports"].items():
        public = mapping[name]
        module["ports"][public] = {"direction": port["direction"], "bits": port["bits"]}
        module["netnames"][public] = {"hide_name": 0, "bits": port["bits"], "attributes": {}}
        if any(b in initial for b in port["bits"]):
            module["netnames"][public]["attributes"]["init"] = "".join(initial.get(b, "x") for b in reversed(port["bits"]))
    rng = random.Random(seed)
    cells = list(original["cells"].items())
    rng.shuffle(cells)
    cell_map = {}
    for i, (old, c) in enumerate(cells):
        new = f"g{i}"
        cell_map[old] = new
        module["cells"][new] = {k: copy.deepcopy(c[k]) for k in
                                 ("type", "parameters", "port_directions", "connections")}
        module["cells"][new].update(hide_name=0, attributes={})
        if c["type"] in PRIMITIVE_SEQUENTIAL_CELLS:
            q = c["connections"]["Q"][0]
            if initial.get(q) in ("0", "1"):
                module["cells"][new]["parameters"]["INIT"] = initial[q]
    port_bits = {b for p in module["ports"].values() for b in p["bits"]}
    bits = sorted({b for c in cells for v in c[1]["connections"].values() for b in v
                   if isinstance(b, int) and b not in port_bits})
    rng.shuffle(bits)
    for i, b in enumerate(bits):
        module["netnames"][f"n{i}"] = {"hide_name": 0, "bits": [b], "attributes": {}}
        if b in initial:
            module["netnames"][f"n{i}"]["attributes"]["init"] = initial[b]
    result = {"creator": "NetX sequential recovery", "modules": {"original": module}}
    return result, {"ports": mapping, "cells": cell_map}


def graph_metrics(module: dict) -> dict:
    cells = module["cells"]
    counts = Counter(c["type"] for c in cells.values())
    sequential = [c for c in cells.values() if c["type"] in PRIMITIVE_SEQUENTIAL_CELLS]
    drivers = {b: name for name, cell in cells.items() for pin, direction in cell["port_directions"].items()
               if direction == "output" for b in cell["connections"][pin]}
    membership = Counter()
    for port in module["ports"].values():
        if port["direction"] != "output":
            continue
        pending, visited = list(port["bits"]), set()
        while pending:
            name = drivers.get(pending.pop())
            if name is None or name in visited or cells[name]["type"] in PRIMITIVE_SEQUENTIAL_CELLS:
                continue
            visited.add(name)
            pending += [b for pin, direction in cells[name]["port_directions"].items()
                        if direction == "input" for b in cells[name]["connections"][pin]]
        membership.update(visited)
    return {"cells": dict(counts), "gates": sum(counts.values()) - len(sequential),
            "state_bits": len(sequential),
            "output_cone_gates": len(membership), "shared_output_cone_gates": sum(n > 1 for n in membership.values()),
            "cone_scope": "Combinational cones grouped by external output port, stopping at FF Q; not inferred functional boundaries.",
            "input_bits": sum(len(p["bits"]) for p in module["ports"].values() if p["direction"] == "input"),
            "output_bits": sum(len(p["bits"]) for p in module["ports"].values() if p["direction"] == "output")}


def validate_contract(recipe: dict) -> None:
    f = recipe["formal"]
    sequential = recipe.get("mode", "sequential-recovery") == "sequential-recovery"
    if sequential and (not f.get("clock") or not f.get("reset")):
        raise DatasetError("sequential recovery requires explicit clock and reset")
    if not sequential and (f.get("clock") or f.get("reset")):
        raise DatasetError("combinational recovery must not declare clock/reset")
    if f.get("output_masks"):
        raise DatasetError("output masks require an implemented formal contract")
    for constraint in f.get("input_constraints", []):
        if (not isinstance(constraint, dict) or set(constraint) != {"port", "values"}
                or not isinstance(constraint['values'], list) or not constraint['values']
                or any(type(v) is not int or v < 0 for v in constraint['values'])):
            raise DatasetError("input constraints must enumerate legal unsigned port values")
    if f.get("undefined_policy", "preserve") != "preserve":
        raise DatasetError("recovery must not silently replace X/Z with zero")
    if f.get("elastic_output_alignment"):
        raise DatasetError("recovery compares the same cycles without latency alignment")
    r = recipe.get("recovery", {})
    for key in ("family", "origin", "axis", "variant", "pair_kind", "abstraction"):
        if not r.get(key):
            raise DatasetError(f"recovery.{key} is required")
    if r["origin"] not in {"real", "constructed"} or r["axis"] not in {"boundary", "control", "state"}:
        raise DatasetError("invalid recovery origin or axis")
    if r["pair_kind"] not in {"equivalent_implementation", "functional_extension", "independent_design"}:
        raise DatasetError("invalid pair_kind")
    if r.get("fsm_encoding", "none") not in {"none", "binary", "one-hot"}:
        raise DatasetError("invalid FSM encoding")
    if type(r.get("share", False)) is not bool:
        raise DatasetError("recovery.share must be boolean")
    if r.get('mapping', 'default') not in {'default', 'simple'}:
        raise DatasetError('recovery.mapping must be default or simple')
    if r.get('initial_state', 'source') not in {'source', 'zero_uninitialized'}:
        raise DatasetError('unsupported initial-state model')
    if not isinstance(r["abstraction"], list) or not all(isinstance(x, str) and x for x in r["abstraction"]):
        raise DatasetError("recovery.abstraction must be a nonempty list of semantic checks")


def cell_library() -> str:
    """The agent-visible ``cells.v`` models of the primitive.lib cells."""
    library = (PACKAGE_DIR / "lib/primitive_cells.v").read_text()
    # A wire's Yosys init attribute is not a portable simulation initializer.
    # Encode it in the FF model so both Icarus and the formal reader preserve it.
    library = re.sub(r"module (DFF_[A-Z0-9]+)\(", r"module \1 #(parameter INIT = 1'bx)(", library)
    return re.sub(r"(module DFF_[\s\S]*?output reg Q\);)", r"\1\n  initial Q = INIT;", library)


def recovery_contract(ports: dict, *, sequential: bool, reset_active=1, input_constraints=()) -> dict:
    """The agent-visible contract over the anonymized ports of module ``original``."""
    return {"schema": "netx.sequential-recovery.v1", "top": "original", "candidate_top": "recovered",
            "clock": "clk" if sequential else None,
            "reset": {"name": "rst", "active": reset_active} if sequential else None,
            "ports": [{"name": n, "direction": p["direction"], "width": len(p["bits"])} for n, p in ports.items()],
            "scope": ("All cycle-sampled outputs after an initial reset edge; repeated reset allowed." if sequential
                      else "All outputs for every two-state input assignment satisfying the declared input constraints."),
            "input_constraints": list(input_constraints), "output_masks": {},
            "success": "Complete equivalence AND behavioral functional abstraction. Gate transcription is not recovery."}


def build_recovery(recipe: dict, source_root: Path, output_root: Path, *, prepare_only=False) -> Path:
    validate_contract(recipe)
    sample = output_root.resolve() / recipe["id"]
    if sample.exists():
        raise DatasetError(f"output exists; refusing to overwrite {sample}")
    evaluator, agent = sample / "evaluator", sample / "agent"
    evaluator.mkdir(parents=True)
    agent.mkdir()
    started = time.monotonic()
    write_json(evaluator / "recipe.json", recipe)
    source = recipe["source"]
    f = recipe["formal"]
    r = recipe["recovery"]
    sequential = recipe.get("mode", "sequential-recovery") == "sequential-recovery"
    report = {"status": "building", "recipe": recipe["id"], "family": r["family"],
              "origin": r["origin"], "axis": r["axis"], "variant": r["variant"],
              "pair_kind": r["pair_kind"], "split": "development", "proof": {"status": "NOT_RUN"},
              "source_revision": recipe["project"].get("revision"), "files": {},
              "tools": preflight()["tools"], "seed": r.get("seed", 97173)}
    if r.get('hls_validation'):
        report['functional_test'] = r['hls_validation']
    project_root = PACKAGE_DIR.parents[1]
    report["git_revision"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=project_root, text=True).strip()
    report["tracked_changes"] = bool(subprocess.check_output(["git", "diff", "HEAD", "--name-only"], cwd=project_root, text=True).strip())
    try:
        for name in source["files"]:
            path = source_root / name
            if not path.is_file():
                raise DatasetError(f"missing source {name}")
            report["files"][name] = sha256(path)
        top = source["top"]
        # Legacy RTL often logs protocol errors with $display. The resulting
        # $print cell has no hardware output; the error/status logic stays.
        # Parameter derivation may rename the top to $paramod; restore its public recipe name.
        script = (source_command(recipe, source_root) + f"\nhierarchy -check -top {top}\nrename -top {top}\n"
                  "proc\nflatten\nopt -nosdff -nodffe\nmemory_share\nopt_mem\nmemory_map\nbmuxmap\ndemuxmap\nopt -nosdff -nodffe\nwrite_json elaborated.json\nwreduce\nbwmuxmap\nopt_clean -purge\ndelete t:$scopeinfo t:$print\ncheck -assert -nolatches\n"
                  "write_json source.json\nwrite_verilog -noattr reference.v\n")
        yosys(evaluator, "elaborate", script, r.get('elaboration_timeout_seconds', 300))
        source_graph = json.loads((evaluator / "source.json").read_text())
        raw = source_graph['modules'][top]
        # proc can create dead write-address/data temporaries with X resets
        # for an otherwise fully reset memory. Inspect retained state after
        # ordinary dead-code elimination, without filling any live X value.
        for c in raw["cells"].values():
            if any("x" in str(v).lower() or "z" in str(v).lower() for k, v in c.get("parameters", {}).items()
                   if k in {"ARST_VALUE", "SRST_VALUE", "INIT_VALUE"}):
                raise DatasetError("source contains explicit X/Z reset or initial values")
        if r.get('initial_state') == 'zero_uninitialized':
            # An explicit deterministic startup profile for register files and
            # payload storage. Preserve every defined upstream initial value.
            initial = {}
            for wire in raw['netnames'].values():
                for bit, value in zip(wire['bits'], reversed(wire.get('attributes',{}).get('init',''))):
                    if value in '01':
                        initial[bit] = value
            state = {b for c in raw['cells'].values() if c['type'] in STATE for b in c['connections']['Q']}
            report['initialized_state_bits'] = len(state-set(initial))
            for bit in state:
                initial.setdefault(bit, '0')
            for wire in raw['netnames'].values():
                if any(b in state for b in wire['bits']):
                    wire.setdefault('attributes',{})['init'] = ''.join(initial.get(b,'x') for b in reversed(wire['bits']))
            write_json(evaluator/'source.json', source_graph)
            report['initial_state_policy'] = 'zero_uninitialized'
        report["reference_operations"] = dict(Counter(c["type"] for c in raw["cells"].values()))
        outputs = {n for n, p in raw["ports"].items() if p["direction"] == "output"}
        if set(f.get("compare_outputs", ["*"])) not in (outputs, {"*"}):
            raise DatasetError("recovery must compare every output")
        f["compare_outputs"] = sorted(outputs)
        write_json(evaluator / "recipe.json", recipe)
        for role in ("clock", "reset"):
            if not sequential:
                continue
            p = raw["ports"].get(f[role], {})
            if p.get("direction") != "input" or len(p.get("bits", [])) != 1:
                raise DatasetError(f"invalid {role} port")
        report["reference_undefined_connections"] = sum(b in ("x", "z") for c in raw["cells"].values()
                                                       for v in c.get("connections", {}).values() for b in v)
        encoding = r.get("fsm_encoding", "none")
        passes = "opt -nosdff -nodffe\n"
        if encoding != "none":
            for name in r.get("fsm_registers", []):
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name) or name not in raw["netnames"]:
                    raise DatasetError("invalid declared FSM register")
                passes += f'setattr -set fsm_encoding "auto" w:{name}\n'
            passes += f"fsm -encoding {encoding}\n"
        if r.get("share", False):
            passes += "share -aggressive -limit 4\nopt_clean\n"
        abc_options = ''
        if r.get('mapping') == 'simple':
            # Keep large HLS divider networks out of ABC's expensive default
            # rewriting schedule. This still maps the whole DUT to real cells.
            (evaluator/'abc.script').write_text('strash; map\n')
            abc_options = '-script ' + ys_quote(evaluator/'abc.script') + ' '
        passes += ("techmap\nopt -fast\n"
                   f"dfflibmap -liberty {ys_quote(PACKAGE_DIR / 'lib/primitive.lib')}\n"
                   f"abc {abc_options}-liberty {ys_quote(PACKAGE_DIR / 'lib/primitive.lib')}\nopt_clean\n"
                   f"read_verilog -lib {ys_quote(PACKAGE_DIR / 'lib/primitive_cells.v')}\n"
                   "check -assert -nolatches\nwrite_json mapped.json\n")
        yosys(evaluator, "map", "read_json source.json\n" + passes, 600)
        mapped = json.loads((evaluator / "mapped.json").read_text())
        module = mapped["modules"][top]
        allowed = PRIMITIVE_COMBINATIONAL_CELLS | PRIMITIVE_SEQUENTIAL_CELLS
        if unexpected := {c["type"] for c in module["cells"].values()} - allowed:
            raise DatasetError(f"unmapped or unsupported cells: {sorted(unexpected)}")
        if any(b in ("x", "z") for c in module["cells"].values() for v in c.get("connections", {}).values() for b in v):
            raise DatasetError("mapped recovery input contains undefined values")
        metrics = graph_metrics(module)
        if sequential and not metrics["state_bits"]:
            raise DatasetError("sequential sample lost all state")
        if not sequential and metrics["state_bits"]:
            raise DatasetError("combinational sample contains state")
        clock_bit = module["ports"][f["clock"]]["bits"] if sequential else None
        reset_bit = module["ports"][f["reset"]]["bits"] if sequential else None
        for c in module["cells"].values():
            if c["type"] not in PRIMITIVE_SEQUENTIAL_CELLS:
                continue
            if c["connections"]["C"] != clock_bit or not c["type"].startswith("DFF_P"):
                raise DatasetError("only one direct rising-edge clock is supported")
            if "R" in c["connections"] and c["connections"]["R"] != reset_bit:
                raise DatasetError("internally generated or multiple asynchronous resets")
        anonymous, mapping = anonymize(mapped, top, f.get("clock"), f.get("reset"), report["seed"])
        write_json(evaluator / "anonymous.json", anonymous)
        write_json(evaluator / "mapping.json", mapping)
        yosys(evaluator, "export", "read_json anonymous.json\nwrite_verilog -noattr -noexpr ../agent/netlist.v")
        (agent / "cells.v").write_text(cell_library())
        # Keep the reference behavioral but rename only the external ports.
        rename = ["read_json source.json", f"cd {top}"]
        for i, old in enumerate(mapping["ports"]):
            rename.append(f"rename {old} __recovery_port_{i}")
        for i, new in enumerate(mapping["ports"].values()):
            rename.append(f"rename __recovery_port_{i} {new}")
        rename += ["rename -top recovered", "write_verilog -noattr reference.v"]
        yosys(evaluator, "reference", "\n".join(rename))
        contract = recovery_contract(anonymous["modules"]["original"]["ports"], sequential=sequential,
                                     reset_active=f.get("reset_active", 1),
                                     input_constraints=[{"port": mapping["ports"][c["port"]], "values": c["values"]}
                                                        for c in f.get("input_constraints", [])])
        if r.get('initial_state') == 'zero_uninitialized':
            contract['initial_state_policy'] = 'Previously unspecified storage starts at zero; defined source initial values are preserved.'
        if r.get('memory_model'):
            contract['memory_model']=r['memory_model']
        write_json(agent / "contract.json", contract)
        report.update(metrics=metrics, input_sha256=sha256(agent / "netlist.v"),
                      cells_sha256=sha256(agent / "cells.v"), contract_sha256=sha256(agent / "contract.json"),
                      reference_sha256=sha256(evaluator / "reference.v"))
        if not prepare_only:
            report["proof"] = qualify_reference(sample, timeout=f.get("proof_timeout_seconds", 1800))["formal"]
            if r.get("covers"):
                report["coverage"] = cover_recovery(sample)
            if r["origin"] == "constructed" and r["family"] in {"accumulator", "packet"}:
                from .hard_validation import exercise
                report["functional_test"] = exercise(r["family"], int(r["variant"] == "challenge"), evaluator / "functional")
        proof = report["proof"]
        report["status"] = ({"equiv": "qualified", "different": "reference_mismatch", "error": "proof_error"}
                            .get(proof["status"], "proof_timeout" if proof.get("timed_out") or "timeout" in str(proof.get("reason", "")).lower()
                                 else "prepared" if proof["status"] == "NOT_RUN" else "proof_unknown"))
        if report["status"] == "qualified" and (report.get("coverage", {}).get("status", "PASS") != "PASS"
                                                or report.get("functional_test", {}).get("status", "PASS") != "PASS"):
            report["status"] = "coverage_or_functional_test_failed"
    except subprocess.TimeoutExpired as exc:
        report.update(status="proof_timeout", proof={"status": "unknown", "reason": "TIMEOUT"})
        raise DatasetError(f"{recipe['id']}: preparation/qualification timed out") from exc
    except (DatasetError, ValueError, OSError, KeyError) as exc:
        report.update(status="build_error", reason=str(exc))
        raise DatasetError(f"{recipe['id']}: {exc}") from exc
    finally:
        report["seconds"] = time.monotonic() - started
        write_json(evaluator / "build.json", report)
    return sample


# Yosys fine gates of a techmapped gate-primitive netlist; the library cells
# have the same A, B, Y pins.
FINE_GATE_CELLS = {"$_AND_": "AND2", "$_OR_": "OR2", "$_XOR_": "XOR2", "$_XNOR_": "XNOR2",
                   "$_NOT_": "NOT", "$_BUF_": "BUF"}


def prepare_netlist_input(netlist: Path, output: Path, *, seed=97173) -> Path:
    """Anonymize one combinational gate-primitive netlist into a recovery sample.

    Internal net and cell names of published netlists can name the operators
    they came from, so only port directions and widths survive. The sample is
    staged in a temporary directory and appears at ``output`` only after ABC
    proves the prepared ``agent/`` netlist equivalent to the source.
    """
    netlist, output = netlist.resolve(), output.resolve()
    if output.exists():
        raise DatasetError(f"output exists; refusing to overwrite {output}")
    with tempfile.TemporaryDirectory(prefix="netx-netlist-input-") as directory:
        work = Path(directory)
        agent = work / "sample/agent"
        agent.mkdir(parents=True)
        # proc turns any behavioral flip-flop or latch into a cell rejected below.
        read = f"read_verilog {ys_quote(netlist)}\nhierarchy -auto-top\nproc\nflatten\n"
        yosys(work, "read", read + "techmap\nopt_clean\nwrite_json gates.json")
        graph = json.loads((work / "gates.json").read_text())
        top = next(name for name, module in graph["modules"].items() if module.get("attributes", {}).get("top"))
        cells = graph["modules"][top]["cells"].values()
        if unexpected := {c["type"] for c in cells} - FINE_GATE_CELLS.keys():
            raise DatasetError(f"only combinational gate primitives are supported; found {sorted(unexpected)}")
        for cell in cells:
            cell["type"] = FINE_GATE_CELLS[cell["type"]]
        anonymous, mapping = anonymize(graph, top, None, None, seed)
        write_json(work / "anonymous.json", anonymous)
        yosys(work, "export", f"read_json anonymous.json\nwrite_verilog -noattr -noexpr {ys_quote(agent / 'netlist.v')}")
        (agent / "cells.v").write_text(cell_library())
        write_json(agent / "contract.json", recovery_contract(anonymous["modules"]["original"]["ports"], sequential=False))
        # ABC matches the two AIGs by port name: rename the source ports through
        # temporaries so a source port already named like a public one is safe.
        rename = [f"rename {old} __recovery_port_{i}" for i, old in enumerate(mapping["ports"])]
        rename += [f"rename __recovery_port_{i} {new}" for i, new in enumerate(mapping["ports"].values())]
        started = time.monotonic()
        yosys(work, "aig", "\n".join([
            read + f"cd {top}", *rename, "cd ..", "techmap\naigmap\nwrite_aiger -symbols source.aig\ndesign -reset",
            f"read_verilog {ys_quote(agent / 'netlist.v')} {ys_quote(agent / 'cells.v')}",
            "hierarchy -top original\nflatten\ntechmap\naigmap\nwrite_aiger -symbols prepared.aig"]), 600)
        status, text = _abc_cec(str(work / "source.aig"), str(work / "prepared.aig"), 600)
        if status != "equiv":
            raise DatasetError(f"prepared netlist is not proved equivalent to {netlist} ({status}): {text[-1800:]}")
        write_json(work / "sample/evaluator/source.json",
                   {"source": str(netlist), "source_sha256": sha256(netlist), "seed": seed, "mapping": mapping,
                    "agent_sha256": {name: sha256(agent / name) for name in ("netlist.v", "cells.v", "contract.json")},
                    "cec": {"status": status, "method": "yosys-abc cec of source and prepared AIGs",
                            "seconds": time.monotonic() - started}})
        output.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(work / "sample", output)
    return output


def abstraction_screen(candidate: Path, work: Path, reset_hint=None, allow_undef=False, timeout=60, sequential=True) -> dict:
    """Reject structural copies; numerical features cannot certify semantics.

    A positive screen still requires an evaluator's evidence against the
    frozen family checklist. Elaborate before counting so generate loops and
    helper modules cannot conceal a scalar gate network.
    """
    try:
        contract, _, _ = normalize(candidate, work, "abstraction", top="recovered", reset_hint=reset_hint, allow_undef=allow_undef, timeout=timeout)
        graph = json.loads((work / "abstraction.json").read_text())["modules"]["abstraction"]
        kinds = Counter(c["type"] for c in graph["cells"].values())
        word = 0
        for c in graph["cells"].values():
            if c["type"] in {"$add", "$sub", "$mul", "$div", "$mod", "$lt", "$le", "$gt", "$ge", "$shl", "$shr", "$sshr", "$shiftx", "$pmux", "$mux"}:
                width = max((len(v) for p, v in c["connections"].items() if p not in {"S", "CLK", "ARST", "SRST"}), default=0)
                word += width > 1
        behavioral = bool(re.search(r"\balways(?:_ff|_comb)?\b", candidate.read_text()))
        stateful = behavioral and contract["state_bits"]
        status = "review_required" if word and (stateful if sequential else not contract["state_bits"]) else "rejected"
        return {"status": status, "word_operations": word, "cells": dict(kinds),
                "reason": "Semantic checklist review is required" if status == "review_required" else "No behavioral state and word/control abstraction detected"}
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return {"status": "unknown", "reason": str(exc)}


def cover_recovery(sample: Path, *, timeout=60, depth=64) -> dict:
    recipe = json.loads((sample / "evaluator/recipe.json").read_text())
    contract = json.loads((sample / "agent/contract.json").read_text())
    mapping = json.loads((sample / "evaluator/mapping.json").read_text())["ports"]
    expressions = [re.sub(r"\b[A-Za-z_][A-Za-z0-9_]*\b", lambda m: mapping.get(m[0], m[0]), x)
                   for x in recipe["recovery"].get("covers", [])]
    if not expressions:
        return {"status": "NOT_RUN", "reason": "no frozen cover targets"}
    directory = sample / "evaluator/coverage"
    directory.mkdir(parents=True, exist_ok=True)
    ports = contract["ports"]
    inputs = [p for p in ports if p["direction"] == "input"]
    lines = ["module witness(" + ",".join(p["name"] for p in inputs) + ");"]
    lines += [f"{'input' if p['direction'] == 'input' else 'wire'} [{p['width']-1}:0] {p['name']};" for p in ports]
    lines += ["recovered dut(" + ",".join(f".{p['name']}({p['name']})" for p in ports) + ");",
              "reg started = 0;", "always @(posedge clk) begin",
              f"if (!started) assume(rst == 1'b{contract['reset']['active']});", "if (started) begin"]
    lines += [f"cover ({expr});" for expr in expressions]
    lines += ["end", "started <= 1;", "end", "endmodule"]
    (directory / "witness.sv").write_text("\n".join(lines) + "\n")
    config = (f"[options]\nmode cover\ndepth {depth}\ntimeout {timeout}\n[engines]\nsmtbmc z3\n"
              "[script]\nread_verilog -formal -sv -icells reference.v witness.sv\n"
              "prep -top witness -flatten\nasync2sync\ndffunmap\nsetundef -anyseq\n"
              "[files]\nreference.v ../reference.v\nwitness.sv\n")
    (directory / "cover.sby").write_text(config)
    started = time.monotonic()
    try:
        result = execute(["sby", "-f", "-d", "proof", "cover.sby"], directory, timeout)
        write_log(directory / "cover.log", result.stdout)
        status = (directory / "proof/status").read_text().split()[0] if (directory / "proof/status").exists() else "ERROR"
    except subprocess.TimeoutExpired as exc:
        write_log(directory / "cover.log", exc.output)
        status = "TIMEOUT"
    report = {"status": status, "expressions": expressions, "depth": depth,
              "seconds": time.monotonic() - started,
              "witnesses": [str(p.relative_to(directory)) for p in sorted(directory.glob("proof/engine_*/trace*.vcd"))],
              "scope": "Existential traces from reset; not an equivalence proof or exhaustive state coverage."}
    write_json(directory / "result.json", report)
    return report


def check_candidate(sample: Path, candidate: Path, output: Path, *, timeout=600, state_map=None, allow_undef=True, engine="smtbmc z3", named_state_map=None, skip_rejected=False, against_reference=False) -> dict:
    from exp.storage import LOG_BYTES, verification_lock, prune_verification
    with verification_lock(output,wait=True):
        result=_check_candidate(sample,candidate,output,timeout=timeout,state_map=state_map,allow_undef=allow_undef,
                                engine=engine,named_state_map=named_state_map,skip_rejected=skip_rejected,
                                against_reference=against_reference)
    result['storage']={'removed_intermediate_bytes':prune_verification(output),'log_limit_bytes':LOG_BYTES}
    write_json(output/'result.json',result)
    return result


def _check_candidate(sample: Path, candidate: Path, output: Path, *, timeout=600, state_map=None, allow_undef=True, engine="smtbmc z3", named_state_map=None, skip_rejected=False, against_reference=False) -> dict:
    started = time.monotonic()
    if (sample / "evaluator/build.json").exists():
        validate_recovery(sample)
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    snapshot = output / "candidate.sv"
    if snapshot.exists():
        raise DatasetError("candidate evaluation output already exists")
    shutil.copyfile(candidate, snapshot)
    # Candidate parsing has no access to the reference hierarchy or its cells.
    contract = json.loads((sample / "agent/contract.json").read_text())
    text = re.sub(r"/\*.*?\*/|//[^\n]*", "", snapshot.read_text(), flags=re.S)
    external = re.search(r'`include\b|\$(?:readmem\w*|fopen|fread|fscanf|system)\b|\bimport\s+"DPI', text)
    if external:
        formal = {"status": "error", "error_kind": "invalid_design", "reason": "candidate must be standalone; external files and DPI are forbidden"}
        screen = {"status": "rejected", "reason": formal["reason"]}
    else:
        screen = abstraction_screen(snapshot, output / "abstraction", reset_hint=contract["reset"],
                                    allow_undef=allow_undef, timeout=min(60, timeout), sequential=contract["clock"] is not None)
        if skip_rejected and screen['status']=='rejected':
            formal = {'status':'not_run','reason':'candidate already fails functional abstraction'}
        elif against_reference:
            from exp.reference_check import check
            formal = check(sample, snapshot, timeout=max(.01, timeout - (time.monotonic() - started)),
                           engine=engine, counterexample=output / "counterexample.vcd",
                           candidate_map=named_state_map, failure_log=output / "verification.log")
        else:
            formal = check_rtl(sample / "agent/netlist.v", snapshot, output / "formal",
                               original_top="original", cells=sample / "agent/cells.v", timeout=max(.01, timeout - (time.monotonic() - started)),
                               reset_hint=contract["reset"], state_map=state_map, allow_undef=allow_undef, engine=engine,
                               input_constraints=contract.get("input_constraints"), named_state_map=named_state_map)
    result = {"candidate_sha256": sha256(snapshot), "input_sha256": sha256(sample / "agent/netlist.v"),
              "cells_sha256": sha256(sample / "agent/cells.v"), "contract_sha256": sha256(sample / "agent/contract.json"),
              "recipe_sha256": sha256(sample / "evaluator/recipe.json"),
              "verification_target": "reference_rtl" if against_reference else "netlist",
              "reference_sha256": sha256(sample / "evaluator/reference.v"),
              "seconds": time.monotonic() - started,
              "formal": formal, "abstraction": screen, "success": False,
              "status": "abstraction_review_required" if formal["status"] == "equiv" and screen["status"] == "review_required" else "not_accepted"}
    write_json(output / "result.json", result)
    return result


def qualify_reference(sample: Path, *, timeout=1800) -> dict:
    """Propose synthesis-derived register correspondences; prove, never assume them.

    This preparation aid is evaluator-only. Its proved state correspondence
    can also be used as a hint for reference-RTL candidate verification.
    """
    started = time.monotonic()
    evaluator = sample / "evaluator"
    reference = evaluator / "reference.v"
    contract = json.loads((sample / "agent/contract.json").read_text())
    if contract["clock"] is None:
        return check_candidate(sample, reference, evaluator / "gold-proof", timeout=timeout, allow_undef=True)
    relation = reference_state_relation(sample, timeout=min(600, timeout))
    if relation.get('status') == 'equiv':
        return {'formal': relation}
    proposed=evaluator/'gold-state-relation/named_state_map.json'
    if proposed.is_file() and (mapping:=json.loads(proposed.read_text())):
        # The general checker proves these assertions when mixed resets or
        # reachable-state invariants prevent the stronger arbitrary-state proof.
        return check_candidate(sample,reference,evaluator/'gold-proof',
                               timeout=max(.01,timeout-(time.monotonic()-started)),allow_undef=True,
                               named_state_map=mapping,engine='abc pdr')
    work = evaluator / "reference-correspondence"
    modules = []
    for name, path, top, cells in (("gold", sample / "agent/netlist.v", "original", sample / "agent/cells.v"),
                                    ("gate", reference, "recovered", None)):
        normalize(path, work, name, top=top, cells=cells, reset_hint=contract["reset"],
                  timeout=max(.01, timeout - (time.monotonic() - started)), allow_undef=True)
        modules.append(json.loads((work / (name + ".json")).read_text())["modules"][name])
    gold, gate = modules
    state_indices = [{b: i for i, b in enumerate(b for c in m["cells"].values() if c["type"] in STATE for b in c["connections"]["Q"])}
                     for m in modules]
    original = json.loads((evaluator / "anonymous.json").read_text())["modules"]["original"]
    mapped_graph = json.loads((evaluator / "mapped.json").read_text())["modules"]
    recipe = json.loads((evaluator / "recipe.json").read_text())
    mapped = mapped_graph[recipe["source"]["top"]]
    mapped_to_gold = {}
    for name, wire in original["netnames"].items():
        if name in gold["netnames"]:
            mapped_to_gold.update(zip(wire["bits"], gold["netnames"][name]["bits"]))
    pairs, seen_left, seen_right = [], set(), set()
    for name, wire in mapped["netnames"].items():
        other = gate["netnames"].get(name)
        if not other or len(other["bits"]) != len(wire["bits"]):
            continue
        for b, target in zip(wire["bits"], other["bits"]):
            left = state_indices[0].get(mapped_to_gold.get(b))
            right = state_indices[1].get(target)
            if left is not None and right is not None and left not in seen_left and right not in seen_right:
                pairs.append([left, right]); seen_left.add(left); seen_right.add(right)
    state_map = {"input_sha256": sha256(sample / "agent/netlist.v"), "candidate_sha256": sha256(reference), "pairs": pairs}
    write_json(evaluator / "reference-state-map.json", state_map)
    result = check_candidate(sample, reference, evaluator / "gold-proof",
                             timeout=max(.01, timeout - (time.monotonic() - started)),
                             state_map=state_map if pairs else None, allow_undef=True, engine="abc pdr")
    from exp.storage import prune_verification
    prune_verification(work)
    return result


def reference_state_relation(sample: Path, *, timeout=600, work=None):
    from exp.storage import verification_lock
    directory=Path(work) if work is not None else sample/'evaluator/gold-state-relation'
    with verification_lock(directory,wait=True):
        return _reference_state_relation(sample,timeout=timeout,work=directory)


def _reference_state_relation(sample: Path, *, timeout, work):
    """Use source aliases only to propose a fully checked reset/step relation."""
    from netx.verify.sequential import initialized_bijection
    start = time.monotonic()
    remaining = lambda: max(.01, timeout-(time.monotonic()-start))
    evaluator = sample/'evaluator'
    original, candidate = sample/'agent/netlist.v', evaluator/'reference.v'
    cells = sample/'agent/cells.v'
    contract = json.loads((sample/'agent/contract.json').read_text())
    recipe = json.loads((evaluator/'recipe.json').read_text())
    try:
        # This first call generates the exact graphs and stable state order.
        probe = initialized_bijection(original, candidate, work, {}, cells=cells,
                                      clock=contract['clock'], remaining=remaining, reset_hint=contract['reset'])
        if not (work/'left.json').exists() or not (work/'right.json').exists():
            return probe
        left = json.loads((work/'left.json').read_text())['modules']['original']
        right = json.loads((work/'right.json').read_text())['modules']['recovered']
        right_state={c['connections']['Q'][0] for c in right['cells'].values()
                     if c['type'].startswith('$_DFF_')}
        anonymous = json.loads((evaluator/'anonymous.json').read_text())['modules']['original']
        mapped = json.loads((evaluator/'mapped.json').read_text())['modules'][recipe['source']['top']]
        public = json.loads((evaluator/'mapping.json').read_text())['ports']
        bit_map = {}
        for name, wire in anonymous['netnames'].items():
            if name in left['netnames']:
                bit_map.update(zip(wire['bits'], left['netnames'][name]['bits']))
        proposals = {}
        for name, wire in mapped['netnames'].items():
            target = public.get(name, name)
            other = right['netnames'].get(target)
            if not other or len(other['bits']) != len(wire['bits']):
                continue
            for index, bit in enumerate(wire['bits']):
                if isinstance(bit, int) and bit in bit_map:
                    value = other['bits'][index]
                    if value in ('0', '1'):
                        proposals.setdefault(bit_map[bit], {})[value] = "1'b"+value
                    # A combinational alias can share a synthesized state wire
                    # without being a candidate register. Do not let it replace
                    # a usable state alias in the proposed correspondence.
                    elif value in right_state:
                        proposals.setdefault(bit_map[bit], {})[value] = target if len(wire['bits']) == 1 else f'{target}[{index}]'
        states = [c['connections']['Q'][0] for c in left['cells'].values() if c['type'].startswith('$_DFF_')]
        mapping = {}
        for i, bit in enumerate(states):
            if bit not in proposals:
                continue
            # Synthesis can merge registers whose equality needs induction.
            # Retain all source state aliases; the checker proves their base
            # and next-state relation rather than trusting synthesis names.
            values = proposals[bit]
            names = [name for value,name in values.items() if value in right_state]
            if not names:
                names = list(values.values())
            mapping[str(i)] = names[0] if len(names) == 1 else names
        write_json(work/'named_state_map.json',mapping)
        result = initialized_bijection(original, candidate, work, mapping, cells=cells,
                                       clock=contract['clock'], remaining=remaining, reset_hint=contract['reset'])
    except subprocess.TimeoutExpired as exc:
        write_log(work/'timeout.log', exc.output)
        result = {'status':'unknown', 'timed_out':True, 'reason':'source state-relation timeout'}
    result['seconds'] = time.monotonic()-start
    write_json(work/'result.json', result)
    return result


def review_candidate(sample: Path, evaluation: Path, evidence: list[str], reviewer: str) -> dict:
    """Explicit, candidate-bound semantic adjudication; never infer from scores."""
    result = json.loads((evaluation / "result.json").read_text())
    if (result["candidate_sha256"] != sha256(evaluation / "candidate.sv") or
            result["input_sha256"] != sha256(sample / "agent/netlist.v")):
        raise DatasetError("candidate or recovery input changed after checking")
    for key, name in (("cells_sha256", "agent/cells.v"), ("contract_sha256", "agent/contract.json"),
                      ("recipe_sha256", "evaluator/recipe.json")):
        if result[key] != sha256(sample / name):
            raise DatasetError("semantic contract changed after checking")
    checklist = json.loads((sample / "evaluator/recipe.json").read_text())["recovery"]["abstraction"]
    if result.get("verification_target") == "reference_rtl" and result.get("reference_sha256") != sha256(sample / "evaluator/reference.v"):
        raise DatasetError("reference RTL changed after checking")
    if result["formal"]["status"] != "equiv" or result["abstraction"]["status"] != "review_required":
        raise DatasetError("only proved, nonstructural candidates can pass semantic review")
    if not reviewer.strip() or len(evidence) != len(checklist) or not all(x.strip() for x in evidence):
        raise DatasetError("one concrete source explanation is required for each frozen semantic criterion")
    result.update(success=True, status="accepted", review={"reviewer": reviewer, "checks": checklist, "evidence": evidence,
                                                          "candidate_sha256": result["candidate_sha256"]})
    write_json(evaluation / "result.json", result)
    return result


def validate_recovery(sample: Path) -> dict:
    record = json.loads((sample / "evaluator/build.json").read_text())
    for key, name in (("input_sha256", "agent/netlist.v"), ("cells_sha256", "agent/cells.v"),
                      ("contract_sha256", "agent/contract.json"), ("reference_sha256", "evaluator/reference.v")):
        if key not in record or record[key] != sha256(sample / name):
            raise DatasetError(f"missing or changed recovery artifact: {name}")
    return {"valid": True, "id": sample.name, "status": record["status"], "proof": record["proof"]}


def recovery_input(sample: Path) -> dict:
    """Require a built, tested input; a netlist proof is optional in this screen."""
    validate_recovery(sample)
    record = json.loads((sample / "evaluator/build.json").read_text())
    if record["status"] not in {"prepared", "qualified", "proof_timeout", "proof_error"}:
        raise DatasetError("input preparation failed: " + record["status"])
    recipe = json.loads((sample / "evaluator/recipe.json").read_text())
    if (recipe["recovery"].get("require_functional_test")
            and record.get("functional_test", {}).get("status") != "PASS"):
        raise DatasetError("independent functional tests must pass before recovery")
    if reference_clock_as_data(sample):
        raise DatasetError("reference RTL uses the clock as data; its cycle semantics are ambiguous")
    return record


@functools.lru_cache(maxsize=None)
def _clock_as_data(reference: Path, digest: str, clock: str) -> bool:
    from netx.verify.sequential import clock_as_data
    with tempfile.TemporaryDirectory(prefix="netx-clock-") as directory:
        return clock_as_data(reference, Path(directory), top="recovered", clock=clock)


def reference_clock_as_data(sample: Path) -> bool:
    """Excluded from evaluation: verdicts depend on how the clock value is modeled."""
    clock = json.loads((sample / "agent/contract.json").read_text()).get("clock")
    reference = sample / "evaluator/reference.v"
    return bool(clock) and _clock_as_data(reference.resolve(), sha256(reference), clock)


def qualify_prepared(sample: Path, *, timeout=1800) -> dict:
    started = time.monotonic()
    record = json.loads((sample / "evaluator/build.json").read_text())
    if record["status"] != "prepared" or record["proof"]["status"] != "NOT_RUN":
        raise DatasetError("qualification has already been attempted; retain its evidence")
    validate_recovery(sample)
    try:
        proof = qualify_reference(sample, timeout=timeout)['formal']
    except subprocess.TimeoutExpired:
        proof = {'status':'unknown','reason':'timeout during gold preparation','timed_out':True}
    except (OSError, DatasetError, ValueError) as exc:
        proof = {'status':'error','error_kind':'tool_error','reason':str(exc)}
    finally:
        from exp.storage import prune_verification
        prune_verification(sample/'evaluator/reference-correspondence')
        prune_verification(sample/'evaluator/gold-proof')
    proof['qualification_seconds'] = time.monotonic()-started
    record.update(proof=proof, status={"equiv": "qualified", "different": "reference_mismatch", "error": "proof_error"}
                  .get(proof["status"], "proof_timeout" if proof.get("timed_out") or "timeout" in str(proof.get("reason", "")).lower() else "proof_unknown"))
    recipe = json.loads((sample / "evaluator/recipe.json").read_text())
    r = recipe["recovery"]
    if r.get("covers"):
        record["coverage"] = cover_recovery(sample)
    if r["origin"] == "constructed" and r["family"] in {"accumulator", "packet"}:
        from .hard_validation import exercise
        record["functional_test"] = exercise(r["family"], int(r["variant"] == "challenge"), sample / "evaluator/functional")
    if record["status"] == "qualified" and (record.get("coverage", {}).get("status", "PASS") != "PASS"
                                           or record.get("functional_test", {}).get("status", "PASS") != "PASS"):
        record["status"] = "coverage_or_functional_test_failed"
    write_json(sample / "evaluator/build.json", record)
    return record
