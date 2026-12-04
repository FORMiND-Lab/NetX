"""Independent two-state RTL comparison, including reset-based temporal induction."""

from collections import Counter
import copy
import functools
import hashlib
import itertools
import json
import math
import os
from pathlib import Path
import re
import random
import shutil
import signal
import subprocess
import tempfile
import threading
import time

EDA = Path("/opt/oss-cad-suite/bin")
STATE = {"$dff", "$dffe", "$adff", "$adffe", "$sdff", "$sdffe", "$sdffce"}
LOG_BYTES = 1024**2


# Yosys SAT/ABC see bit-level circuits; Bitwuzla and Yices keep bit-vector terms.
WORD_ENGINES = {"smtbmc bitwuzla", "smtbmc yices"}
ENGINES = {"smtbmc z3", "abc pdr"} | WORD_ENGINES


class CutNotProved(Exception):
    pass


class UnsupportedDesign(ValueError):
    """A checker limitation cannot refute an otherwise synthesizable candidate."""


def write_log(path, output):
    data = (output or '').encode('utf-8', errors='replace')
    if len(data) > LOG_BYTES:
        marker = f'\n[log truncated: originally {len(data)} bytes; head and tail retained]\n'.encode()
        data = data[:65536] + marker + data[-(LOG_BYTES-65536-len(marker)):]
    Path(path).write_bytes(data)


class Cancelled(subprocess.TimeoutExpired):
    """Another lane already decided the check; this tool run was stopped early."""


def execute(argv, work, timeout, env=None, cancel=None):
    """The deadline owns the tool session, including separate solver groups.

    A set `cancel` event stops the session like a timeout and raises Cancelled.
    """
    from netx.application.toolchain import ensure_tool_path, extra_tool_dirs

    ensure_tool_path()
    env = dict(env or os.environ)
    extra = [d for d in [str(EDA), *extra_tool_dirs()] if Path(d).is_dir()]
    cur_parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    env["PATH"] = os.pathsep.join(list(dict.fromkeys(cur_parts + extra)))
    if argv and not Path(argv[0]).is_file():
        tool_name = Path(argv[0]).name
        env_key = {"yosys": "NETX_YOSYS", "yosys-abc": "NETX_ABC"}.get(tool_name)
        configured = env.get(env_key) if env_key else None
        resolved = (
            (configured if configured and Path(configured).is_file() else shutil.which(configured or tool_name, path=env["PATH"]))
            or shutil.which(tool_name, path=env["PATH"])
        )
        if resolved:
            argv = [resolved, *argv[1:]]
    process = subprocess.Popen(
        argv,
        cwd=work,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        start_new_session=not bool(os.environ.get("NETX_WORKER_GROUP")),
    )
    # Drain continuously, but retain only a bounded head and tail. communicate()
    # otherwise accumulates unlimited solver output before write_log can cap it.
    head, tail = bytearray(), bytearray()
    captured_bytes = 0
    head_limit = min(65536, LOG_BYTES // 4)
    tail_limit = LOG_BYTES - head_limit - 128

    def drain():
        nonlocal captured_bytes
        while data := process.stdout.read1(65536):
            captured_bytes += len(data)
            prefix = min(len(data), head_limit - len(head))
            head.extend(data[:prefix])
            tail.extend(data[prefix:])
            if len(tail) > tail_limit:
                del tail[:-tail_limit]

    def captured_output():
        marker = (f'\n[log truncated: originally {captured_bytes} bytes; head and tail retained]\n'.encode()
                  if captured_bytes > len(head) + len(tail) else b'')
        return (head + marker + tail).decode('utf-8', errors='replace')

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    deadline = time.monotonic() + max(0.01, timeout)
    poll = 0.2 if cancel is not None else 10
    try:
        while True:
            try:
                process.wait(timeout=max(.01, min(poll, deadline-time.monotonic())))
                reader.join(timeout=max(.01, min(poll, deadline-time.monotonic())))
                if not reader.is_alive():
                    break
                # Descendants may retain stdout after the launcher exits.
                raise subprocess.TimeoutExpired(argv, timeout)
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline or (cancel is not None and cancel.is_set()):
                    raise
    except subprocess.TimeoutExpired:
        # SBY creates a separate process group for each solver. Killing only
        # the launcher's group leaves those solvers orphaned after a timeout.
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            pass
        groups = {process.pid}
        for entry in (Path("/proc").iterdir() if Path("/proc").is_dir() else []):
            if entry.name.isdecimal():
                try:
                    pid = int(entry.name)
                    if os.getsid(pid) == process.pid:
                        groups.add(os.getpgid(pid))
                except ProcessLookupError:
                    pass
        for group in groups:
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.wait()
        reader.join(timeout=1)
        output = captured_output()
        if cancel is not None and cancel.is_set() and time.monotonic() < deadline:
            raise Cancelled(argv, timeout, output=output)
        raise subprocess.TimeoutExpired(argv, timeout, output=output)
    return subprocess.CompletedProcess(argv, process.returncode, captured_output())


def identifier(name):
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", name) else "\\" + name + " "


def ports(module):
    return {
        name: (p["direction"], len(p["bits"])) for name, p in module["ports"].items()
    }


def preserve_init_aliases(module):
    """Keep bit initializers when write_verilog chooses a different wire alias.

    In a flattened cell library the init attribute may live on cell.Q, while
    the emitted procedural register is a top-level bus. -noattr must not drop
    the actual initialization merely because those aliases differ.
    """
    initial = {}
    for wire in module["netnames"].values():
        for bit, value in zip(wire["bits"], reversed(wire.get("attributes", {}).get("init", ""))):
            if value in "01":
                if bit in initial and initial[bit] != value:
                    raise ValueError("conflicting initial values on aliases")
                initial[bit] = value
    for wire in module["netnames"].values():
        if any(bit in initial for bit in wire["bits"]):
            wire.setdefault("attributes", {})["init"] = "".join(initial.get(b, "x") for b in reversed(wire["bits"]))


def describe(module, top, reset_hint=None, allow_undef=False):
    """Resolve clock/reset aliases and simple inversion; never infer from names."""
    inputs = {
        p["bits"][0]: name
        for name, p in module["ports"].items()
        if p["direction"] == "input" and len(p["bits"]) == 1
    }
    inversions = {
        c["connections"]["Y"][0]: c["connections"]["A"][0]
        for c in module.get("cells", {}).values()
        if c["type"] in ("$not", "$logic_not")
        and len(c["connections"]["A"]) == len(c["connections"]["Y"]) == 1
    }

    def control(bits, polarity):
        if len(bits) != 1:
            raise ValueError("clock/reset must be one bit")
        bit, seen = bits[0], set()
        while bit not in inputs and bit in inversions and bit not in seen:
            seen.add(bit)
            bit, polarity = inversions[bit], 1 - polarity
        if bit not in inputs:
            raise ValueError("gated or internally generated clock/reset is unsupported")
        return inputs[bit], polarity

    clocks, resets, state_bits = set(), set(), 0
    for cell in module.get("cells", {}).values():
        kind, params, con = cell["type"], cell["parameters"], cell["connections"]
        if kind in STATE:
            clock = control(con["CLK"], int(params["CLK_POLARITY"], 2))
            if clock[1] != 1:
                raise ValueError("only a rising-edge clock is supported")
            clocks.add(clock[0])
            state_bits += len(con["Q"])
            for pin, reset_kind in (("ARST", "asynchronous"), ("SRST", "synchronous")):
                if pin in con and reset_hint is None:
                    name, active = control(con[pin], int(params[pin + "_POLARITY"], 2))
                    resets.add((name, active, reset_kind))
        elif any(
            x in kind.lower()
            for x in (
                "ff",
                "latch",
                "mem",
                "any",
                "all",
                "assert",
                "assume",
                "check",
                "cover",
            )
        ):
            raise UnsupportedDesign(f"unsupported storage or formal construct: {kind}")
        elif not kind.startswith("$"):
            raise ValueError(f"unresolved cell: {kind}")
    if len(clocks) > 1 or len(resets) > 1:
        raise ValueError("multiple clocks or reset conventions are unsupported")
    if clocks and reset_hint is not None:
        # A bit-mapped synchronous reset may no longer look like an SRST pin.
        # This names the public initialization input; it does not change either
        # circuit or assume that their internal registers have equal values.
        name, active = reset_hint["name"], reset_hint["active"]
        if name not in inputs.values() or active not in (0, 1):
            raise ValueError("invalid external reset hint")
        resets = {(name, active, "cycle-sampled external reset")}
    if clocks and not resets:
        raise ValueError("sequential recovery requires an identifiable reset")
    if any(p["direction"] not in ("input", "output") for p in module["ports"].values()):
        raise ValueError("inout ports are unsupported")
    if not allow_undef and (
        any(bit in ("x", "z") for wire in module["netnames"].values() for bit in wire["bits"])
        or any(bit in ("x", "z") for port in module["ports"].values() for bit in port["bits"])
        or any(bit in ("x", "z") for cell in module["cells"].values()
               for bits in cell["connections"].values() for bit in bits)
    ):
        raise UnsupportedDesign("explicit X/Z bits are outside the two-state scope")
    reset = next(iter(resets), None)
    return {
        "top": top,
        "ports": [
            {"name": n, "direction": d, "width": w}
            for n, (d, w) in ports(module).items()
        ],
        "clock": next(iter(clocks), None),
        "reset": dict(zip(("name", "active", "kind"), reset)) if reset else None,
        "state_bits": state_bits,
        "cells": dict(Counter(c["type"] for c in module["cells"].values())),
    }


@functools.lru_cache(maxsize=1)
def tool_identity():
    """Yosys version and this checker's source: either change invalidates a cached model."""
    version = subprocess.run([str(EDA / "yosys"), "-V"], capture_output=True, text=True).stdout.strip()
    return version + ":" + hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def normalize(path, work, name, *, top=None, cells=None, timeout=60, anonymize=False, reset_hint=None,
              allow_undef=False, cache=None):
    """Normalize one side into work/<name>.json and .v.

    With `cache`, a design normalized before under identical inputs, options,
    Yosys version and checker source is copied instead of recomputed; the
    reference side of every candidate check is the same and can take minutes.
    """
    path, work = Path(path).resolve(), Path(work).resolve()
    if path == work / (name + ".v"):
        raise ValueError("normalization must not overwrite an input")
    work.mkdir(parents=True, exist_ok=True)
    if cache is not None:
        key = hashlib.sha256(json.dumps([file_digest(path), cells and file_digest(cells), name, top, anonymize,
                                         reset_hint, allow_undef, tool_identity()]).encode()).hexdigest()
        entry = Path(cache) / key
        if (entry / "contract.json").is_file():
            for suffix in (".json", ".v"):
                shutil.copyfile(entry / (name + suffix), work / (name + suffix))
            cached = json.loads((entry / "contract.json").read_text())
            write_log(work / (name + ".log"), f"normalized model reused from cache {key}\n")
            return cached["contract"], work / (name + ".v"), cached["renames"]
        contract, model, renames = normalize(path, work, name, top=top, cells=cells, timeout=timeout,
                                             anonymize=anonymize, reset_hint=reset_hint, allow_undef=allow_undef)
        Path(cache).mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=key + ".", dir=cache))
        for suffix in (".json", ".v"):
            shutil.copyfile(work / (name + suffix), staging / (name + suffix))
        (staging / "contract.json").write_text(json.dumps({"contract": contract, "renames": renames}))
        try:
            os.rename(staging, entry)  # atomic; a concurrent writer may have won
        except OSError:
            shutil.rmtree(staging, ignore_errors=True)
        return contract, model, renames
    deadline = time.monotonic() + timeout
    remaining = lambda: max(0.01, deadline - time.monotonic())
    q = lambda p: json.dumps(str(p))
    script = "read_verilog +/simcells.v\n"
    if cells:
        script += f"read_verilog -sv {q(Path(cells).resolve())}\n"
    script += (
        f"read_verilog -sv {q(path)}\nhierarchy -check "
        + (f"-top {top}" if top else "-auto-top")
        + "\n"
    )
    # Behavioral candidates may express queues as writable arrays. Expand RAM
    # as well as ROM, preserving write priority and initialization in the state.
    # -keepdc: a flop without an initial value must not become a constant
    # because its D is; that would choose its initial value for one side of
    # the comparison instead of leaving it unspecified.
    script += "proc\nflatten\nmemory_map\nopt_clean\nopt_dff -keepdc\ndelete t:$scopeinfo\n"
    if allow_undef:
        # Non-power-of-two memories leave unused read-mux inputs undriven,
        # even when the RTL guards every out-of-range address. Represent
        # those holes as X so the existing export makes them arbitrary;
        # never choose zero for them or assume the address guard is valid.
        script += "opt_expr -keepdc -undriven\n"
    script += "check -assert\n"
    graph = work / (name + ".json")
    script += f"rename -top {name}\nwrite_json {q(graph)}\n"
    command = work / (name + ".ys")
    command.write_text(script)
    run = execute(
        [str(EDA / "yosys"), "-Q", "-T", "-s", str(command)], work, remaining()
    )
    write_log(work / (name + ".log"), run.stdout)
    if run.returncode:
        raise ValueError(run.stdout[-3000:])
    saved = json.loads(graph.read_text())
    module = saved["modules"][name]
    preserve_init_aliases(module)
    graph.write_text(json.dumps(saved))
    contract = describe(module, name, reset_hint=reset_hint, allow_undef=allow_undef)
    renames = {}
    export = f"read_json {q(graph)}\n"
    if allow_undef:
        # Every undefined combinational value is independently arbitrary.
        # A proof must establish output equality for ALL such choices.
        export += f"setundef -anyseq\nwrite_json {q(graph)}\n"
    if anonymize:
        export += f"cd {name}\n"
        counters = Counter()
        for p in contract["ports"]:
            old = p["name"]
            if old == contract["clock"]:
                new = "clk"
            elif contract["reset"] and old == contract["reset"]["name"]:
                new = "rst" if contract["reset"]["active"] else "rst_n"
            else:
                prefix = "i" if p["direction"] == "input" else "o"
                new = prefix + str(counters[prefix])
                counters[prefix] += 1
            renames[old] = new
        # Temporary names avoid port collisions. Yosys preserves escaped names,
        # widths and connections without textual netlist substitutions.
        for index, old in enumerate(renames):
            export += f"rename {identifier(old)} __netx_port_{index}\n"
        for index, new in enumerate(renames.values()):
            export += f"rename __netx_port_{index} {new}\n"
        export += "rename -hide w:* c:*\n"
        for p in contract["ports"]:
            p["name"] = renames[p["name"]]
        if contract["clock"]:
            contract["clock"] = renames[contract["clock"]]
            contract["reset"]["name"] = renames[contract["reset"]["name"]]
    export += f"write_verilog -noattr {q(work / (name + '.v'))}\n"
    export_command = work / (name + "-export.ys")
    export_command.write_text(export)
    run = execute(
        [str(EDA / "yosys"), "-Q", "-T", "-s", str(export_command)], work, remaining()
    )
    write_log(work / (name + "-export.log"), run.stdout)
    if run.returncode:
        raise ValueError(run.stdout[-3000:])
    return contract, work / (name + ".v"), renames


def inspect(path, top=None, cells=None, timeout=60):
    with tempfile.TemporaryDirectory(prefix="netx-inspect-") as temp:
        return normalize(path, temp, "original", top=top, cells=cells, timeout=timeout)[
            0
        ]


def file_digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def cut_netlist(original, work, mapping=None, *, top=None, cells=None, timeout=60):
    """Cut only at primary inputs and register Q; no reachability assumptions.

    Mapping vectors are LSB-first. Every used boundary bit must be explicitly
    supplied. Yosys checks the resulting undriven/multiple-driven graph before
    it is accepted, including reset and enable logic in next-state outputs.
    """
    work = Path(work).resolve()
    start = time.monotonic()
    remaining = lambda: max(0.01, timeout - (time.monotonic() - start))
    contract, _, _ = normalize(
        original, work, "cut_source", top=top, cells=cells, timeout=remaining()
    )
    graph = json.loads((work / "cut_source.json").read_text())
    source = graph["modules"]["cut_source"]
    registers = {
        name: cell["connections"]["Q"]
        for name, cell in source["cells"].items()
        if cell["type"] in STATE
    }
    original_state = [bit for bits in registers.values() for bit in bits]
    if len(set(original_state)) != len(original_state) or any(
        not isinstance(b, int) for b in original_state
    ):
        raise ValueError("state cut requires distinct nonconstant register outputs")
    script = "read_json cut_source.json; dffunmap; write_json cut-unmapped.json"
    run = execute([str(EDA / "yosys"), "-Q", "-T", "-p", script], work, remaining())
    write_log(work / "cut-unmap.log", run.stdout)
    if run.returncode:
        raise ValueError(run.stdout[-2000:])
    graph = json.loads((work / "cut-unmapped.json").read_text())
    module = graph["modules"]["cut_source"]
    # JSON wire IDs may change when enable/reset muxes are introduced.
    # dffunmap preserves each register cell and its Q bit order; retain the
    # public state indices using that identity, not the old integer wire IDs.
    state = []
    for name, bits in registers.items():
        cell = module["cells"].get(name, {})
        current = cell.get("connections", {}).get("Q", [])
        if cell.get("type") not in ("$dff", "$adff") or len(current) != len(bits):
            raise ValueError("dffunmap changed register identity or width")
        state.extend(current)
    io_ports = module["ports"]
    next_bit = 1 + max(
        b for n in module["netnames"].values() for b in n["bits"] if isinstance(b, int)
    )
    transition, reset_values = {}, {}
    for name, cell in list(module["cells"].items()):
        if cell["type"] not in STATE:
            continue
        if cell["type"] not in ("$dff", "$adff"):
            raise ValueError("dffunmap did not normalize register enable/reset")
        con, par = cell["connections"], cell["parameters"]
        q, d = con["Q"], con["D"]
        if cell["type"] == "$adff":
            value = list(reversed(par["ARST_VALUE"]))
            if any(b not in "01" for b in value):
                raise ValueError("unknown reset bits are unsupported")
            reset_values.update(zip(q, value))
            out = list(range(next_bit, next_bit + len(q)))
            next_bit += len(q)
            active = int(par["ARST_POLARITY"], 2)
            module["cells"][name + "_reset"] = {
                "type": "$mux",
                "hide_name": 1,
                "attributes": {},
                "parameters": {"WIDTH": format(len(q), "032b")},
                "port_directions": {
                    "A": "input",
                    "B": "input",
                    "S": "input",
                    "Y": "output",
                },
                "connections": {
                    "A": d if active else value,
                    "B": value if active else d,
                    "S": con["ARST"],
                    "Y": out,
                },
            }
            d = out
        transition.update(zip(q, d))
        del module["cells"][name]
    boundary = {f"q:{i}": b for i, b in enumerate(state)}
    targets = {f"d:{i}": transition[b] for i, b in enumerate(state)}
    for name, port in io_ports.items():
        table, prefix = (
            (boundary, "i") if port["direction"] == "input" else (targets, "o")
        )
        table.update({f"{prefix}:{name}:{i}": b for i, b in enumerate(port["bits"])})
    if mapping is None:
        inputs = {
            name: [f"i:{name}:{i}" for i in range(len(p["bits"]))]
            for name, p in io_ports.items()
            if p["direction"] == "input"
        }
        outputs = {
            name: [f"o:{name}:{i}" for i in range(len(p["bits"]))]
            for name, p in io_ports.items()
            if p["direction"] == "output"
        }
        if state:
            if "cut_q" in inputs or "cut_d" in outputs:
                raise ValueError("reserved cut_q/cut_d port collision")
            inputs["cut_q"] = [f"q:{i}" for i in range(len(state))]
            outputs["cut_d"] = [f"d:{i}" for i in range(len(state))]
        mapping = {"inputs": inputs, "outputs": outputs}
    if set(mapping) != {"inputs", "outputs"} or not mapping["outputs"]:
        raise ValueError("mapping requires exactly inputs and nonempty outputs")
    selected, supplied = {}, []
    for key, direction, table in (
        ("inputs", "input", boundary),
        ("outputs", "output", targets),
    ):
        for name, refs in mapping[key].items():
            if (
                not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                or name in selected
                or not refs
            ):
                raise ValueError(
                    "cut port names must be unique identifiers with nonempty bit lists"
                )
            try:
                bits = [table[r] for r in refs]
            except (KeyError, TypeError) as exc:
                raise ValueError(
                    f"unknown or wrong-direction cut boundary: {exc}"
                ) from exc
            if direction == "input":
                if any(not isinstance(b, int) for b in bits):
                    raise ValueError("constant bits cannot be driven by cut inputs")
                supplied.extend(bits)
            selected[name] = {"direction": direction, "bits": bits}
    if len(set(supplied)) != len(supplied):
        raise ValueError("cut input mappings overlap")
    module["ports"] = selected
    module["netnames"] = {
        name: {"hide_name": 0, "bits": p["bits"], "attributes": {}}
        for name, p in selected.items()
    }
    (work / "cut-graph.json").write_text(json.dumps(graph))
    script = (
        "read_json cut-graph.json; hierarchy -top cut_source; opt_clean -purge; "
        "check -assert; rename -top cut; write_verilog -noattr cut.v"
    )
    run = execute([str(EDA / "yosys"), "-Q", "-T", "-p", script], work, remaining())
    write_log(work / "cut.log", run.stdout)
    if run.returncode:
        raise ValueError("incomplete or invalid cut boundary: " + run.stdout[-2000:])
    binding = {
        "source_sha256": file_digest(original),
        "mapping": mapping,
        "mapping_sha256": hashlib.sha256(
            json.dumps(mapping, sort_keys=True).encode()
        ).hexdigest(),
        "state": [
            {
                "index": i,
                "bit": original_state[i],
                "async_reset_value": reset_values.get(b),
            }
            for i, b in enumerate(state)
        ],
        "contract": contract,
        "scope": "all cut boundary values; no reachability or protocol assumptions",
    }
    (work / "cut.json").write_text(json.dumps(binding, indent=2))
    return {
        "status": "cut",
        "path": str(work / "cut.v"),
        "binding": str(work / "cut.json"),
        "state_bits": len(state),
        "ports": ports(module),
        "seconds": time.monotonic() - start,
    }


def check_step(
    original, candidate, work, mapping=None, *, top=None, cells=None, timeout=60
):
    start = time.monotonic()
    work = Path(work).resolve()
    cut = cut_netlist(
        original, work / "cut", mapping, top=top, cells=cells, timeout=timeout
    )
    result = check_rtl(
        cut["path"],
        candidate,
        work / "sat",
        timeout=max(0.01, timeout - (time.monotonic() - start)),
    )
    binding = json.loads(Path(cut["binding"]).read_text())
    result.update(
        source_sha256=file_digest(original),
        candidate_sha256=file_digest(candidate),
        mapping_sha256=binding["mapping_sha256"],
        binding=cut["binding"],
        scope=binding["scope"],
        seconds=time.monotonic() - start,
    )
    (work / "result.json").write_text(json.dumps(result, indent=2))
    return result


def state_hints(work, contract, remaining, supplied=None):
    """Simulation proposes state equalities; SBY must prove every one of them.

    Hidden held state makes output equality alone non-inductive, even for two
    copies of the same circuit. Hints strengthen the induction assertion, never
    its assumptions. Non-unique sample signatures are not matched.
    """
    widths, graphs = {}, {}
    for side in ("gold", "gate"):
        graph = json.loads((work / (side + ".json")).read_text())
        module = graph["modules"][side]
        bits = [
            b
            for c in module["cells"].values()
            if c["type"] in STATE
            for b in c["connections"]["Q"]
        ]
        if not bits or "_netx_state" in module["ports"]:
            return [], None
        widths[side] = len(bits)
        graphs[side] = (graph, module, bits)
    # Without a supplied map, wide state is never paired; skip the exports.
    if supplied is None and max(widths.values()) > 256:
        return [], None
    for side, (graph, module, bits) in graphs.items():
        module["ports"]["_netx_state"] = {"direction": "output", "bits": bits}
        module["netnames"]["_netx_state"] = {
            "hide_name": 0,
            "bits": bits,
            "attributes": {},
        }
        preserve_init_aliases(module)
        path = work / (side + "-state.json")
        path.write_text(json.dumps(graph))
        script = (
            f"read_json {json.dumps(str(path))}; write_verilog -noattr {side}-state.v"
        )
        run = execute([str(EDA / "yosys"), "-Q", "-T", "-p", script], work, remaining())
        if run.returncode:
            return [], None
    if supplied is not None:
        pairs = supplied["pairs"]
        if not pairs or any(
            not isinstance(p, list)
            or len(p) != 2
            or any(
                type(v) is not int or v < 0 or v >= widths[s]
                for v, s in zip(p, ("gold", "gate"))
            )
            for p in pairs
        ):
            raise ValueError("invalid auxiliary state mapping")
        if len({p[0] for p in pairs}) != len(pairs) or len(
            {p[1] for p in pairs}
        ) != len(pairs):
            raise ValueError("auxiliary state mapping must not duplicate bits")
        return pairs, widths
    inputs = [p for p in contract["ports"] if p["direction"] == "input"]
    # Choose a concrete trace only for proposing equalities. This simulation
    # stub is never included in SBY: the proof retains independent $anyseq
    # choices and must establish every proposed relation for all of them.
    lines = ["module \\$anyseq #(parameter WIDTH=1)(output wire [WIDTH-1:0] Y); assign Y=0; endmodule",
             "module tb;"]
    lines += [f"reg [{p['width'] - 1}:0] {identifier(p['name'])};" for p in inputs]
    for side in ("gold", "gate"):
        lines += [f"wire [{widths[side] - 1}:0] {side}_state;"]
        con = [f".{identifier(p['name'])}({identifier(p['name'])})" for p in inputs]
        con += [f"._netx_state({side}_state)"]
        lines += [f"{side} {side}_dut(" + ", ".join(con) + ");"]
    lines += ["initial begin"]
    rng = random.Random(0)
    clock, reset = contract["clock"], contract["reset"]
    for cycle in range(1024):
        lines += [f"{identifier(clock)} = 0;"]
        for p in inputs:
            if p["name"] == clock:
                continue
            value = (
                (reset["active"] if cycle in (0, 64) else 1 - reset["active"])
                if p["name"] == reset["name"]
                else (
                    rng.choice(
                        (0, 1, (1 << p["width"]) - 1, rng.getrandbits(p["width"]))
                    )
                    if p["width"] <= 8
                    else rng.getrandbits(p["width"])
                )
            )
            lines += [f"{identifier(p['name'])} = {p['width']}'h{value:x};"]
        lines += [
            f"#5; {identifier(clock)} = 1; #5;",
            '$display("%b %b", gold_state, gate_state);',
        ]
    lines += ["$finish;", "end", "endmodule"]
    (work / "state-hints.sv").write_text("\n".join(lines) + "\n")
    build = execute(
        [
            str(EDA / "iverilog"),
            "-g2012",
            "-s",
            "tb",
            "-o",
            "state-hints.vvp",
            "gold-state.v",
            "gate-state.v",
            "state-hints.sv",
        ],
        work,
        remaining(),
    )
    if build.returncode:
        return [], None
    sim = execute([str(EDA / "vvp"), "state-hints.vvp"], work, remaining())
    write_log(work / "state-hints.log", sim.stdout)
    samples = [
        line.split()
        for line in sim.stdout.splitlines()
        if re.fullmatch("[01]+ [01]+", line)
    ]
    if len(samples) != 1024:
        return [], None
    signatures = {}
    for side_index, side in enumerate(("gold", "gate")):
        table = {}
        for bit in range(widths[side]):
            signature = "".join(row[side_index][-1 - bit] for row in samples)
            table.setdefault(signature, []).append(bit)
        signatures[side] = table
    pairs = [
        (left[0], signatures["gate"][signature][0])
        for signature, left in signatures["gold"].items()
        if len(left) == 1 and len(signatures["gate"].get(signature, [])) == 1
    ]
    return pairs, widths


CLOCK_PINS = {"$dff": {"CLK"}, "$dffe": {"CLK"}, "$adff": {"CLK"}, "$adffe": {"CLK"}, "$sdff": {"CLK"},
              "$sdffe": {"CLK"}, "$sdffce": {"CLK"}, "$dffsr": {"CLK"}, "$dffsre": {"CLK"}, "$aldff": {"CLK"},
              "$aldffe": {"CLK"}, "$mem_v2": {"RD_CLK", "WR_CLK"}, "$memrd": {"CLK"}, "$memrd_v2": {"CLK"},
              "$memwr": {"CLK"}, "$memwr_v2": {"CLK"}, "$print": {"TRG"}, "$check": {"TRG"}}


def clock_as_data(path, work, *, top, clock, cells=None, timeout=300):
    """Whether the clock reaches anything other than a flip-flop or memory clock pin.

    Logic that reads the clock value has no single cycle meaning: the formal
    model treats it as a free value per step while event-driven simulation
    races at the edge, so verdicts on such designs are not trustworthy.
    """
    work = Path(work)
    work.mkdir(parents=True, exist_ok=True)
    script = (("read_verilog -sv " + json.dumps(str(Path(cells).resolve())) + "\n" if cells else "")
              + f"read_verilog -sv {json.dumps(str(Path(path).resolve()))}\n"
              f"hierarchy -check -top {top}\nproc\nflatten\nopt_clean\nwrite_json clock.json\n")
    (work / "clock.ys").write_text(script)
    run = execute([str(EDA / "yosys"), "-Q", "-T", "-s", "clock.ys"], work, timeout)
    write_log(work / "clock.log", run.stdout)
    if run.returncode:
        raise ValueError(run.stdout[-3000:])
    module = json.loads((work / "clock.json").read_text())["modules"][top]
    bits = set(module["ports"][clock]["bits"])
    for cell in module["cells"].values():
        for pin, connected in cell["connections"].items():
            if bits & set(connected) and pin not in CLOCK_PINS.get(cell["type"], ()):
                return True
    return any(p["direction"] == "output" and bits & set(p["bits"]) for p in module["ports"].values())


COSIM_PROFILES = ("uniform", "held", "single-reset")


def stimulus(contract, cycles, seed, profile):
    """Per-cycle input values: reset in cycle 0, legal values for constrained ports."""
    clock = contract.get("clock")
    reset = contract.get("reset") or {}
    legal = {c["port"]: c["values"] for c in contract.get("input_constraints") or []}
    inputs = [p for p in contract["ports"] if p["direction"] == "input" and p["name"] != clock]
    rng = random.Random(f"{seed}:{profile}")
    held, rows = {}, []
    for cycle in range(cycles):
        row = []
        for p in inputs:
            width = p["width"]
            if reset and p["name"] == reset["name"]:
                active = cycle == 0 or (profile == "uniform" and rng.random() < 1 / 64)
                value = reset["active"] if active else 1 - reset["active"]
            elif p["name"] in legal:
                value = rng.choice(legal[p["name"]])
            elif profile == "held" and width <= 4 and held.get(p["name"], (0, 0))[0] > 0:
                count, value = held[p["name"]]
                held[p["name"]] = (count - 1, value)
            elif profile == "held":
                value = rng.choice((0, (1 << width) - 1, 1, rng.getrandbits(width)))
                if width <= 4:
                    held[p["name"]] = (rng.randrange(16), value)
            else:
                value = rng.getrandbits(width)
            row.append(value)
        rows.append(row)
    return inputs, rows


def cosimulate(reference, candidate, work, *, contract, cycles=2000, seed=0, profile="uniform",
               reference_top="recovered", candidate_top="recovered", cells=None, timeout=300,
               normalized=False, cancel=None):
    """Two-state random co-simulation from reset; can refute, never prove.

    Source mode (the audit witness) flattens both designs and sets undefined
    initial values, parameters, constants and undriven nets to zero, which is
    the contract's initial-state policy; a difference on a don't-care output
    there still needs a formal replay. Normalized mode simulates the checker's
    own JSON graphs (`normalize` output, $anyseq already in place): $anyseq
    reads 0 and uninitialized state starts at 0, one concrete choice inside the
    formal semantics, so a difference there is a counterexample of the miter.

    Outputs are compared before every clock edge after the reset cycle, and
    only on bits that are 0/1 on both sides. Profiles: "uniform" redraws every
    input each cycle and pulses reset now and then; "held" keeps narrow
    controls for random runs and favors extreme values; "single-reset" asserts
    reset only in cycle 0. Build products are removed afterwards; the seed,
    profile and cycle count reproduce a run.
    """
    work = Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    remaining = lambda: max(0.01, timeout - (time.monotonic() - started))
    if contract.get("output_masks"):
        raise ValueError("output masks are not supported by co-simulation")
    for side, path, top in (("gold", reference, reference_top), ("gate", candidate, candidate_top)):
        if normalized:
            # The checker's JSON graph, not its Verilog: re-reading Yosys-written
            # Verilog and writing it again collides auto-generated names.
            script = (f"read_json {json.dumps(str(Path(path).resolve()))}\nhierarchy -top {top}\n"
                      "setundef -zero -init -params\n")
        else:
            # memory -nomap keeps arrays compact; Verilog export of raw $memrd
            # ports with logic enables is not supported.
            script = (("read_verilog -sv " + json.dumps(str(Path(cells).resolve())) + "\n" if cells else "")
                      + f"read_verilog -sv {json.dumps(str(Path(path).resolve()))}\n"
                      f"hierarchy -check -top {top}\nproc\nflatten\nmemory -nomap\nopt_clean\n"
                      "setundef -zero -undriven -init -params\n")
        # Inputs are often Yosys-written Verilog; a fresh prefix keeps new
        # auto-generated names from colliding with names already in the file.
        script += ((f"rename {top} {side}\n" if top != side else "")
                   + f"write_verilog -noattr -renameprefix netx_cosim {side}-sim.v\n")
        (work / f"{side}-sim.ys").write_text(script)
        run = execute([str(EDA / "yosys"), "-Q", "-T", "-s", f"{side}-sim.ys"], work, remaining(), cancel=cancel)
        write_log(work / f"{side}-sim.log", run.stdout)
        if run.returncode:
            raise ValueError(run.stdout[-3000:])
    clock = contract.get("clock")
    inputs, rows = stimulus(contract, cycles, seed, profile)
    outputs = [p for p in contract["ports"] if p["direction"] == "output"]
    total = sum(p["width"] for p in inputs) or 1
    # One hex word per cycle; the first input occupies the most significant bits.
    with (work / "stimulus.hex").open("w") as stream:
        for row in rows:
            word = 0
            for p, value in zip(inputs, row):
                word = (word << p["width"]) | value
            stream.write(f"{word:x}\n")
    name = lambda n: identifier(n)
    lines = ["module tb;", "integer i, cycle;", f"reg [{total - 1}:0] stimulus [0:{cycles - 1}];"]
    lines += [f"reg [{p['width'] - 1}:0] {name(p['name'])};" for p in inputs]
    lines += [f"reg {name(clock)};"] if clock else []
    for side in ("gold", "gate"):
        lines += [f"wire [{p['width'] - 1}:0] {side}_{p['name']};" for p in outputs]
        connections = [f".{name(p['name'])}({name(p['name'])})" for p in inputs]
        connections += [f".{name(clock)}({name(clock)})"] if clock else []
        connections += [f".{name(p['name'])}({side}_{p['name']})" for p in outputs]
        lines += [f"{side} {side}_dut(" + ", ".join(connections) + ");"]
    compare = []
    for p in outputs:
        g, c = f"gold_{p['name']}", f"gate_{p['name']}"
        compare += [f"for (i = 0; i < {p['width']}; i = i + 1) "
                    f"if (({g}[i] === 1'b0 || {g}[i] === 1'b1) && ({c}[i] === 1'b0 || {c}[i] === 1'b1) && {g}[i] !== {c}[i]) "
                    f"begin $display(\"MISMATCH %0d {p['name']} %0d\", cycle, i); $finish; end"]
    assign = ("{" + ", ".join(name(p["name"]) for p in inputs) + "} = stimulus[cycle];") if inputs else ""
    # A rerun with +dump records inputs and both sides' outputs as the counterexample.
    lines += ['initial if ($test$plusargs("dump")) begin $dumpfile("trace.vcd"); $dumpvars(1, tb); end']
    lines += ['initial begin', '$readmemh("stimulus.hex", stimulus);',
              f"for (cycle = 0; cycle < {cycles}; cycle = cycle + 1) begin"]
    lines += ([f"{name(clock)} = 0;", assign, "#5;", "if (cycle > 0) begin", *compare, "end", f"{name(clock)} = 1; #5;"]
              if clock else [assign, "#1;", *compare])
    lines += ["end", f"$display(\"DONE {cycles}\");", "$finish;", "end", "endmodule"]
    if normalized:
        lines += ["module \\$anyseq #(parameter WIDTH=1)(output wire [WIDTH-1:0] Y); assign Y = 0; endmodule"]
    (work / "cosim-tb.sv").write_text("\n".join(lines) + "\n")
    try:
        build = execute([str(EDA / "iverilog"), "-g2012", "-s", "tb", "-o", "cosim.vvp",
                         "gold-sim.v", "gate-sim.v", "cosim-tb.sv"], work, remaining(), cancel=cancel)
        write_log(work / "cosim-build.log", build.stdout)
        if build.returncode:
            raise ValueError(build.stdout[-3000:])
        sim = execute([str(EDA / "vvp"), "-n", "cosim.vvp"], work, remaining(), cancel=cancel)
        write_log(work / "cosim.log", sim.stdout)
        if "MISMATCH" in sim.stdout:
            execute([str(EDA / "vvp"), "-n", "cosim.vvp", "+dump"], work, remaining(), cancel=cancel)
    finally:
        for product in ("cosim.vvp", "gold-sim.v", "gate-sim.v", "stimulus.hex", "cosim-tb.sv"):
            (work / product).unlink(missing_ok=True)
    found = re.search(r"^MISMATCH (\d+) (\S+) (\d+)$", sim.stdout, re.M)
    result = {"profile": profile, "seed": seed, "cycles": cycles, "seconds": time.monotonic() - started}
    if found:
        trace = work / "trace.vcd"
        return result | {"status": "different", "cycle": int(found.group(1)), "port": found.group(2),
                         "bit": int(found.group(3)), "counterexamples": [str(trace)] if trace.is_file() else []}
    if f"DONE {cycles}" not in sim.stdout:
        raise ValueError("co-simulation did not complete: " + sim.stdout[-2000:])
    return result | {"status": "no_mismatch"}


SBY_STEP = re.compile(r"engine_\d+(?:\.basecase)?: .*Checking assertions in step (\d+)")


def bmc_progress(work):
    """How far the base cases of every SBY run in `work` got without a failure.

    A timeout leaves no verdict, so this is the only record of how much
    bounded checking an unproved candidate actually received.
    """
    runs = []
    for log in sorted(Path(work).glob("proof*-*/logfile.txt")):
        text = log.read_text(errors="replace")
        steps = [int(m.group(1)) for m in SBY_STEP.finditer(text)]
        passed = ("basecase: Status returned by engine for basecase: pass" in text
                  or "engine_0: Status returned by engine: pass" in text)
        phase = ("finished" if (log.parent / "status").exists() else
                 "induction" if passed else "basecase" if re.search(r"engine_0(\.basecase)?: starting", text) else "model")
        # A step is checked once the next one starts or the base case passes.
        checked = (max(steps) + 1) if passed else max(steps, default=0)
        runs.append({"run": log.parent.name, "phase": phase, "steps_checked": checked})
    return {"steps_checked": max((r["steps_checked"] for r in runs), default=0), "runs": runs}


class Falsification:
    """Refutation lanes that run beside the proof from its first second.

    Every lane checks the output-only miter: the BMC lane runs it directly and
    the co-simulation lane executes the same normalized models with one
    concrete choice of each $anyseq and uninitialized value. A difference from
    either is therefore a counterexample of the checked obligation; neither
    can prove equivalence. State hints never enter a lane.
    """

    def __init__(self):
        self.found = threading.Event()  # a lane refuted the candidate
        self.done = threading.Event()   # the check is decided; lanes stop
        self.results = {}
        self.threads = []

    def lane(self, name, function):
        def body():
            try:
                result = function()
            except Cancelled:
                result = {"status": "cancelled"}
            except subprocess.TimeoutExpired:
                result = {"status": "timeout"}
            except (OSError, ValueError, KeyError) as exc:
                result = {"status": "error", "reason": str(exc)[-500:]}
            self.results[name] = result
            if result.get("status") == "different":
                self.found.set()
                self.done.set()
        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        self.threads.append(thread)

    def finish(self):
        self.done.set()
        for thread in self.threads:
            thread.join()
        return self.results


def settle(result, status, lanes):
    """Fold lane outcomes into the proof verdict; a lane can only refute."""
    outcome = lanes.finish()
    result["falsification"] = outcome
    refuted = next((name for name, r in outcome.items() if r.get("status") == "different"), None)
    if refuted is None:
        return
    if status == "PASS":
        result.update(status="error", error_kind="checker_conflict",
                      reason=f"proof passed but the {refuted} lane found a difference")
        return
    result.update(status="different", reason=f"refuted by the {refuted} lane", timed_out=False,
                  refuted_by=refuted, counterexamples=outcome[refuted].get("counterexamples", []))


def cosim_lane(work, gold_graph, gate_graph, contract, remaining, cancel, cycles=4000):
    """Co-simulate the normalized models with fresh seeds until the deadline.

    Profiles rotate per run; the first difference wins. Differences in
    sequential designs can need a full transaction of thousands of cycles, so
    the lane keeps sampling instead of stopping after a fixed few runs.
    """
    runs = []
    for index in itertools.count():
        if cancel.is_set() or remaining() < 1:
            break
        profile = COSIM_PROFILES[index % len(COSIM_PROFILES)]
        try:
            run = cosimulate(gold_graph, gate_graph, work / f"cosim-{index}", contract=contract, cycles=cycles,
                             seed=11 + index, profile=profile, reference_top="gold", candidate_top="gate",
                             timeout=remaining(), normalized=True, cancel=cancel)
        except subprocess.TimeoutExpired:
            # The deadline or another lane's verdict; earlier runs still count.
            break
        runs.append(run)
        if run["status"] == "different":
            return run | {"cycles_checked": sum(r["cycles"] for r in runs[:-1]) + run["cycle"], "runs": len(runs)}
    return {"status": "no_mismatch", "cycles_checked": sum(r["cycles"] for r in runs), "runs": len(runs)}


def bmc_lane(work, config, remaining, cancel):
    """Output-only bounded model checking as deep as the deadline allows."""
    options = re.sub(r"(?m)^mode prove$", "mode bmc", config)
    options = re.sub(r"(?m)^depth \d+$", "depth 100000", options)
    options = re.sub(r"(?m)^timeout \d+$", f"timeout {max(1, math.ceil(remaining()))}", options)
    (work / "proof-bmc.sby").write_text(options)
    try:
        run = execute([str(EDA / "sby"), "-f", "-d", str(work / "proof-bmc"), str(work / "proof-bmc.sby")],
                      work, remaining(), cancel=cancel)
        write_log(work / "proof-bmc.log", run.stdout)
    except subprocess.TimeoutExpired as exc:
        write_log(work / "proof-bmc.log", exc.output)
    status_file = work / "proof-bmc/status"
    status = status_file.read_text().split()[0] if status_file.exists() else "UNKNOWN"
    steps = next((r["steps_checked"] for r in bmc_progress(work)["runs"] if r["run"] == "proof-bmc"), 0)
    return {"status": "different" if status == "FAIL" else "no_mismatch", "steps_checked": steps,
            "counterexamples": [str(p) for p in sorted((work / "proof-bmc").rglob("trace.vcd"))] if status == "FAIL" else []}


def prove(work, config, remaining, prefix, cancel=None):
    """Search for a short complete induction proof within one shared deadline.

    Depth is a search parameter, not the scope of a successful prove result.
    Starting at the maximum needlessly repeats wide datapath checks in the base
    case even when a two-step induction already establishes all-cycle equality.
    """
    for depth in (2, 4, 8, 16, 32):
        proof_dir = work / f"{prefix}-{depth}"
        options = re.sub(r"(?m)^depth \d+$", f"depth {depth}", config)
        options = re.sub(
            r"(?m)^timeout \d+$", f"timeout {max(1, math.ceil(remaining()))}", options
        )
        path = work / f"{prefix}.sby"
        path.write_text(options)
        try:
            run = execute(
                [str(EDA / "sby"), "-f", "-d", str(proof_dir), str(path)],
                work,
                remaining(),
                cancel=cancel,
            )
            write_log(work / f"{prefix}-{depth}.log", run.stdout)
        except subprocess.TimeoutExpired as exc:
            write_log(work / f"{prefix}-{depth}.log", exc.output)
            return ("CANCELLED" if isinstance(exc, Cancelled) else "TIMEOUT"), proof_dir, depth
        status_file = proof_dir / "status"
        status = status_file.read_text().split()[0] if status_file.exists() else "ERROR"
        if status != "UNKNOWN":
            break
    return status, proof_dir, depth


def synchronous_relation_base(models, right_bits, candidate_constants, work, reset, remaining):
    """Check the relation after reset from independent pre-reset states."""
    states = [[c['connections']['Q'][0] for c in model[1]] for model in models]
    for side, (original, registers, initial) in enumerate(models):
        module = copy.deepcopy(original)
        reset_port = module['ports'].get(reset['name'], {})
        if reset_port.get('direction') != 'input' or len(reset_port.get('bits', [])) != 1:
            return False
        constants = dict(initial)
        constants[reset_port['bits'][0]] = str(reset['active'])
        next_bits = {c['connections']['Q'][0]:c['connections']['D'][0] for c in registers}
        module['cells'] = {n:c for n,c in module['cells'].items() if c['type']!='$_DFF_P_'}
        for c in module['cells'].values():
            for pin, bits in c['connections'].items():
                c['connections'][pin] = [constants.get(b,b) for b in bits]
        module['ports'] = {n:p for n,p in module['ports'].items() if p['direction']=='input'}
        used = [b for c in original['cells'].values() for bs in c['connections'].values() for b in bs if isinstance(b,int)]
        fresh = max(used)+1
        for i, bits in enumerate(states):
            name = f'_proof_before_{i}'
            if name in module['ports']:
                return False
            vector = bits if side == i else list(range(fresh, fresh+len(bits)))
            fresh += len(bits)
            module['ports'][name] = {'direction':'input','bits':vector}
        if side == 0:
            after = [next_bits[b] for b in states[0]] + list(candidate_constants.values())
        else:
            after = [next_bits[b] if isinstance(b,int) else b for b in right_bits]
            after += [next_bits[b] for b in candidate_constants]
        module['ports']['_proof_after'] = {'direction':'output','bits':[constants.get(b,b) for b in after]}
        module['netnames'] = {n:{'hide_name':0,'attributes':{},'bits':p['bits']} for n,p in module['ports'].items()}
        (work/f'base-{side}.json').write_text(json.dumps({'modules':{f'base_{side}':module}}))
    script = ('read_json base-0.json\nread_json base-1.json\n'
              'miter -equiv -flatten base_0 base_1 base\nhierarchy -top base\n'
              'setundef -anyseq\ntechmap\nopt -full\ntechmap\nopt_clean\nabc -g AND\nopt_clean\n'
              'sat -prove trigger 0 -show-inputs -dump_json base-cex.json base\n')
    (work/'base.ys').write_text(script)
    result = execute([str(EDA/'yosys'), '-Q','-T','-s','base.ys'],work,remaining())
    write_log(work/'base.log',result.stdout)
    return result.returncode == 0 and 'SAT proof finished - no model found: SUCCESS!' in result.stdout


STEP_STATES = ('$_DFF_P_', '$_DFF_PN0_', '$_DFF_PN1_', '$_DFF_PP0_', '$_DFF_PP1_')
STEP_CELLS = set(STEP_STATES) | {'$_NOT_', '$_AND_', '$_OR_', '$_XOR_', '$_XNOR_', '$_MUX_'}


def step_model(path, work, name, *, top, cells=None, remaining):
    """Bit-level step graph of one side; its state order indexes named_state_map.json.

    Bit-level enables are extracted before equivalent replicated state is
    merged, so the state list is the one a state correspondence must cover.
    -keepdc keeps uninitialized flops whose D is constant, as normalize does.
    """
    script = (f'read_verilog -sv {json.dumps(str(Path(cells).resolve()))}\n' if cells else '')
    script += (f'read_verilog -sv {json.dumps(str(Path(path).resolve()))}\nhierarchy -check -top {top}\n'
               'proc\nflatten\nmemory_map\nopt -nosdff -nodffe -keepdc\ndffunmap\ntechmap\nopt_dff -keepdc\nopt_merge\ndffunmap\nopt_clean\n'
               f'delete t:$scopeinfo\ncheck -assert -nolatches\nwrite_json {name}.json\n')
    (work / (name + '.ys')).write_text(script)
    run = execute([str(EDA/'yosys'), '-Q', '-T', '-s', name + '.ys'], work, remaining())
    write_log(work / (name + '.log'), run.stdout)
    if run.returncode:
        raise ValueError('step normalization failed: ' + run.stdout[-2000:])
    module = json.loads((work/(name+'.json')).read_text())['modules'][top]
    return module, [c for c in module['cells'].values() if c['type'] in STEP_STATES]


def initialized_bijection(original, candidate, work, mapping, *, cells, clock, remaining, reset_hint=None, step_seconds=20):
    """Prove a state correspondence from initialization or common async reset.

    The supplied names only propose a bijection. Both graphs are regenerated,
    every state/clock/base bit is checked, and all outputs and next-state bits
    are proved for arbitrary retained state and inputs. Eliminated constant
    states and replicated candidate states also have their reset/base values and
    inductive closure proved. A mapping value may list a representative name
    followed by candidate state names proposed equal to it. A failed step
    check is inconclusive for reset-based equivalence, never a refutation.
    """
    work.mkdir(parents=True, exist_ok=True)
    models = []
    for name, path, top, library in [('left', original, 'original', cells), ('right', candidate, 'recovered', None)]:
        try:
            module, states = step_model(path, work, name, top=top, cells=library, remaining=remaining)
        except ValueError:
            return {'status': 'unknown', 'reason': 'step normalization failed'}
        if any(b in ('x', 'z') for p in module['ports'].values() for b in p['bits']):
            return {'status': 'unknown', 'reason': 'undefined primary port requires the general checker'}
        if any(c['type'] not in STEP_CELLS for c in module['cells'].values()):
            return {'status': 'unknown', 'reason': 'step graph contains unsupported logic'}
        if not states or any(c['connections']['C'] != module['ports'][clock]['bits'] for c in states):
            return {'status': 'unknown', 'reason': 'state clocks do not match the public rising-edge clock'}
        initial = {}
        for wire in module['netnames'].values():
            for bit, value in zip(wire['bits'], reversed(wire.get('attributes', {}).get('init', ''))):
                if value in '01':
                    if bit in initial and initial[bit] != value:
                        return {'status': 'unknown', 'reason': 'conflicting initial state'}
                    initial[bit] = value
        models.append((module, states, initial))
    left, right = models
    if ports(left[0]) != ports(right[0]):
        return {'status': 'unknown', 'reason': 'step interfaces differ'}
    n = len(left[1])
    if set(mapping) != {str(i) for i in range(n)}:
        return {'status': 'unknown', 'reason': 'bijection does not cover every original state bit'}
    def resolve_state(name):
        index = 0
        if not isinstance(name, str):
            raise ValueError('invalid state name')
        if name in ("1'b0", "1'b1"):
            return name[-1]
        if name not in right[0]['netnames']:
            match = re.fullmatch(r'(.*)\[(\d+)\]', name)
            if not match:
                raise ValueError('unresolved state name')
            name, index = match[1], int(match[2])
        bits = right[0]['netnames'].get(name, {}).get('bits', [])
        if index >= len(bits):
            raise ValueError('unresolved state bit')
        return bits[index]

    right_bits, alias_pairs = [], []
    try:
        for i in range(n):
            names = mapping[str(i)]
            names = names if isinstance(names, list) else [names]
            if not names:
                raise ValueError('empty state correspondence')
            bits = [resolve_state(name) for name in names]
            right_bits.append(bits[0])
            alias_pairs.extend((b, bits[0]) for b in bits[1:] if b != bits[0])
    except ValueError as exc:
        return {'status': 'unknown', 'reason': str(exc)}
    left_bits = [c['connections']['Q'][0] for c in left[1]]
    retained = [i for i,b in enumerate(right_bits) if isinstance(b,int)]
    representatives, left_aliases = {}, {}
    for i in retained:
        bit = right_bits[i]
        if bit in representatives:
            left_aliases[left_bits[i]] = left_bits[representatives[bit]]
        else:
            representatives[bit] = i
    retained = list(representatives.values())
    right_variables = list(representatives)
    candidate_states = {c['connections']['Q'][0] for c in right[1]}
    if not set(right_variables) <= candidate_states:
        return {'status': 'unknown', 'reason': 'candidate state mapping is not a bijection of retained state'}
    extra_candidate_states = sorted(candidate_states - set(right_variables))
    candidate_aliases = {}
    for bit, representative in alias_pairs:
        if (bit not in extra_candidate_states or representative not in right_variables
                or candidate_aliases.get(bit, representative) != representative):
            return {'status':'unknown', 'reason':'invalid replicated candidate state relation'}
        candidate_aliases[bit] = representative
    base_kind = 'initial'
    if all(c['type'] != '$_DFF_P_' for m in models for c in m[1]):
        profiles = set()
        for module, states, base in models:
            inputs = {tuple(p['bits']):name for name,p in module['ports'].items() if p['direction']=='input'}
            for c in states:
                reset_port = inputs.get(tuple(c['connections']['R']))
                if reset_port is None:
                    return {'status':'unknown','reason':'async reset is not a direct public port'}
                profiles.add((reset_port, c['type'][-3]))
                base[c['connections']['Q'][0]] = c['type'][-2]
        if len(profiles) != 1:
            return {'status':'unknown','reason':'async reset conventions differ'}
        base_kind = 'async_reset'
    elif any(c['type'] != '$_DFF_P_' for m in models for c in m[1]):
        # A reset must itself preserve the proposed relation. For mixed
        # payload/control storage, match every asynchronous reset transition;
        # the unreset payload needs a defined, matching initial value. This
        # permits the same arbitrary-state step proof without assuming that
        # reset clears payload or fixing reset inactive during that proof.
        reset_profiles=[]
        conventions=set()
        for module,states,base in models:
            inputs={tuple(p['bits']):name for name,p in module['ports'].items() if p['direction']=='input'}
            profiles={}
            for c in states:
                q=c['connections']['Q'][0]
                if c['type']=='$_DFF_P_':
                    profiles[q]=None
                    continue
                port=inputs.get(tuple(c['connections']['R']))
                if port is None:
                    return {'status':'unknown','reason':'async reset is not a direct public port'}
                polarity,value=c['type'][-3:-1]
                profiles[q]=(port,polarity,value)
                conventions.add((port,polarity))
                base[q]=value
            reset_profiles.append(profiles)
        if len(conventions)!=1:
            return {'status':'unknown','reason':'async reset conventions differ'}
        for a,b in zip(left_bits,right_bits):
            profile=reset_profiles[0][a]
            if isinstance(b,int):
                if profile!=reset_profiles[1][b]:
                    return {'status':'unknown','reason':'mapped asynchronous reset transitions differ'}
            elif profile is not None and profile[2]!=b:
                return {'status':'unknown','reason':'constant state has a different asynchronous reset value'}
        base_kind='mixed_reset'
    initial_relation = all(a in left[2] and (right[2].get(b) if isinstance(b,int) else b) == left[2][a]
                           for a,b in zip(left_bits,right_bits))
    if (not initial_relation or any(b not in right[2] for b in extra_candidate_states)):
        if not reset_hint or reset_hint.get('active') not in (0,1) or any(c['type']!='$_DFF_P_' for m in models for c in m[1]):
            return {'status': 'unknown', 'reason': 'initial/reset state relation not established'}
        base_kind = 'synchronous_reset'
    if candidate_aliases:
        if base_kind == 'synchronous_reset':
            return {'status':'unknown', 'reason':'replicated state requires a known initial or asynchronous reset base'}
        by_q = {c['connections']['Q'][0]:c for c in right[1]}
        for bit, representative in candidate_aliases.items():
            a, b = by_q[bit], by_q[representative]
            if (right[2].get(bit) not in ('0','1') or right[2][bit] != right[2].get(representative)
                    or a['type'] != b['type'] or a['connections'].get('R') != b['connections'].get('R')):
                return {'status':'unknown', 'reason':'replicated candidate state base/reset transitions differ'}
    # Extra candidate registers may be initialized constant payload bits that
    # synthesis removed from the input. Propose their base values as invariants,
    # but prove EVERY corresponding next-state bit remains constant below.
    candidate_constants = {b: right[2].get(b,'0') for b in extra_candidate_states if b not in candidate_aliases}
    if base_kind == 'synchronous_reset' and not synchronous_relation_base(models,right_bits,candidate_constants,work,reset_hint,remaining):
        return {'status':'unknown','reason':'complete synchronous reset relation was not proved'}
    (work/'named_state_map.json').write_text(json.dumps(mapping))
    undefined_counts = [sum(b in ('x','z') for c in m[0]['cells'].values() for v in c['connections'].values() for b in v)
                        for m in models]
    undefined_offset = 0
    for name, (module, states, initial), ordered in [('left', left, [left_bits[i] for i in retained]), ('right', right, right_variables)]:
        # Techmapping indexed reads can introduce unreachable don't-care bits.
        # Give EVERY occurrence its own universally quantified input, so neither
        # zero-filling nor correlation between the two designs can hide a defect.
        count = sum(undefined_counts)
        if count:
            if '_proof_undef' in module['ports']:
                return {'status':'unknown', 'reason':'reserved proof port collision'}
            used = [b for c in module['cells'].values() for v in c['connections'].values() for b in v]
            used += [b for p in module['ports'].values() for b in p['bits']]
            used += [b for w in module['netnames'].values() for b in w['bits']]
            base = 1 + max(b for b in used if isinstance(b,int))
            choices = list(range(base, base+count))
            module['ports']['_proof_undef'] = {'direction':'input','bits':choices}
            for c in module['cells'].values():
                for vector in c['connections'].values():
                    for i,b in enumerate(vector):
                        if b in ('x','z'):
                            vector[i] = choices[undefined_offset]
                            undefined_offset += 1
        next_bits = {c['connections']['Q'][0]: c['connections']['D'][0] for c in states}
        module['cells'] = {k:c for k,c in module['cells'].items() if c["type"] not in STEP_STATES}
        constants = ({**{left_bits[i]:b for i,b in enumerate(right_bits) if not isinstance(b,int)}, **left_aliases}
                     if name=='left' else {**candidate_constants, **candidate_aliases})
        for c in module['cells'].values():
            for pin,vector in c['connections'].items():
                c['connections'][pin] = [constants.get(b,b) for b in vector]
        for p in module['ports'].values():
            p['bits'] = [constants.get(b,b) for b in p['bits']]
        if name=='left':
            next_vector = [constants.get(next_bits[b],next_bits[b]) for b in left_bits]
            # Appending both sides' next values proves every proposed equality
            # is inductive, including replicas that do not drive an output.
            representatives = {b:i for i,b in enumerate(right_bits) if isinstance(b,int)}
            next_vector += [next_vector[representatives[candidate_aliases[b]]] if b in candidate_aliases
                            else candidate_constants[b] for b in extra_candidate_states]
        else:
            next_vector = [constants.get(next_bits[b],next_bits[b]) if isinstance(b,int) else b for b in right_bits]
            next_vector += [constants.get(next_bits[b],next_bits[b]) for b in extra_candidate_states]
        for port, direction, bits in [('_proof_state', 'input', ordered), ('_proof_next', 'output', next_vector)]:
            if port in module['ports'] or port in module['netnames']:
                return {'status': 'unknown', 'reason': 'reserved proof port collision'}
            module['ports'][port] = {'direction':direction, 'bits':bits}
            module['netnames'][port] = {'hide_name':0, 'bits':bits, 'attributes':{}}
        for wire in module['netnames'].values():
            wire.get('attributes', {}).pop('init', None)
        # Names have served their only purpose (resolving the proposed map).
        # Retaining constant-X aliases would reintroduce unbound expressions.
        module['netnames'] = {p:{'hide_name':0,'bits':v['bits'],'attributes':{}} for p,v in module['ports'].items()}
        (work/(name+'-step.json')).write_text(json.dumps({'modules':{name:module}}))
    # ABC's named-I/O CEC quickly disproves overly strong arbitrary-state
    # relations and leaves the remaining budget for reachable-state SEC.
    # Each side has the same ordered public proof ports; every X occurrence
    # was already replaced by a distinct shared-interface input above.
    # opt -full may form word muxes; lower those before exporting to ABC.
    script=''
    for side in ('left','right'):
        script += (f'read_json {side}-step.json\ntechmap\nopt -full\ntechmap\nopt_clean\nabc -g AND\nopt_clean\n'
                   f'write_blif {side}-step.blif\ndesign -reset\n')
    (work/'step.ys').write_text(script)
    run = execute([str(EDA/'yosys'), '-Q', '-T', '-s', 'step.ys'], work, remaining())
    write_log(work/'step.log', run.stdout)
    if run.returncode:
        return {'status':'unknown','reason':'step CEC preparation failed'}
    try:
        cec = execute([str(EDA/'yosys-abc'), '-c',
                       f'cec -T {max(1,min(step_seconds,math.ceil(remaining())))} left-step.blif right-step.blif'],
                      work,min(step_seconds+5,remaining()))
        write_log(work/'cec.log',cec.stdout)
        passed = cec.returncode == 0 and 'Networks are equivalent' in cec.stdout
    except subprocess.TimeoutExpired as exc:
        # ABC's -T is approximate; enforce a wall deadline and fall through
        # to full SEC instead of spending that budget on a state proposal.
        write_log(work/'cec.log',exc.output)
        passed=False
    return {'status':'equiv' if passed else 'unknown', 'state_bits':n,
            'retained_state_bits':len(retained), 'constant_invariants':sum(not isinstance(b,int) for b in right_bits),
            'equal_invariants':len(left_aliases), 'base_kind':base_kind,
            'candidate_constant_invariants':len(candidate_constants),
            'candidate_equal_invariants':len(candidate_aliases),
            'undefined_choice_bits':sum(undefined_counts), 'step_engine':'ABC CEC with named inputs and outputs',
            f'{base_kind}{"_known_initial" if base_kind == "synchronous_reset" else ""}_zero_bits':sum(left[2].get(b)=='0' for b in left_bits),
            f'{base_kind}{"_known_initial" if base_kind == "synchronous_reset" else ""}_one_bits':sum(left[2].get(b)=='1' for b in left_bits),
            'scope':'All outputs and next states with a checked initialization/reset relation and closed constant/equality invariants; implies full sequential equivalence after reset.',
            'reason':'base relation and complete step functions proved equal' if passed else 'bijection step proof inconclusive'}


def named_state_hints(work, mapping):
    """Translate a proposed bit map into assertions for the general SEC engine.

    Use this when initialization, reset-transition matching, or the stronger
    arbitrary-state proof is inconclusive. These pairs are assertions, never
    assumptions.
    """
    left=json.loads((work/'bijection/left.json').read_text())['modules']['original']
    gold=json.loads((work/'gold.json').read_text())['modules']['gold']
    gate=json.loads((work/'gate.json').read_text())['modules']['gate']
    indices=[{b:i for i,b in enumerate(b for c in m['cells'].values() if c['type'] in STATE
                                    for b in c['connections']['Q'])} for m in (gold,gate)]
    aliases={}
    for name,wire in left['netnames'].items():
        other=gold['netnames'].get(name)
        if other and len(wire['bits'])==len(other['bits']):
            aliases.update(zip(wire['bits'],other['bits']))
    states=[c['connections']['Q'][0] for c in left['cells'].values() if c['type'].startswith('$_DFF_')]
    pairs=[]
    for i,bit in enumerate(states):
        name=mapping.get(str(i));index=0
        if isinstance(name,list):
            name = name[0] if name else None
        if not isinstance(name,str):continue
        if name not in gate['netnames']:
            match=re.fullmatch(r'(.*)\[(\d+)\]',name)
            if not match:continue
            name,index=match[1],int(match[2])
        bits=gate['netnames'].get(name,{}).get('bits',[])
        a=indices[0].get(aliases.get(bit))
        b=indices[1].get(bits[index]) if index<len(bits) else None
        if a is not None and b is not None:pairs.append([a,b])
    return pairs


def state_bit(module, name):
    """Bit of a named signal (``name`` or ``name[i]``) in a normalized module."""
    wire = module["netnames"].get(name)
    if wire and len(wire["bits"]) == 1:
        return wire["bits"][0]
    match = re.fullmatch(r"(.*)\[(\d+)\]", name)
    if match and match[1] in module["netnames"]:
        bits = module["netnames"][match[1]]["bits"]
        return bits[int(match[2])] if int(match[2]) < len(bits) else None
    return None


def name_pair_hints(work, name_pairs):
    """Proposed (original name, candidate name) state pairs as assertion indices."""
    gold = json.loads((work / "gold.json").read_text())["modules"]["gold"]
    gate = json.loads((work / "gate.json").read_text())["modules"]["gate"]
    indices = [{b: i for i, b in enumerate(b for c in m["cells"].values() if c["type"] in STATE
                                           for b in c["connections"]["Q"])} for m in (gold, gate)]
    pairs = []
    for left, right in name_pairs:
        a = indices[0].get(state_bit(gold, left))
        b = indices[1].get(state_bit(gate, right))
        if a is not None and b is not None:
            pairs.append([a, b])
    return pairs


def check_rtl(
    original,
    candidate,
    work,
    *,
    original_top=None,
    candidate_top="recovered",
    cells=None,
    timeout=60,
    state_map=None,
    reset_hint=None,
    allow_undef=True,
    engine="smtbmc z3",
    input_constraints=None,
    named_state_map=None,
    arith_cuts=None,
    name_pairs=None,
    original_cache=None,
    bijection_seconds=20,
):
    work = Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    remaining = lambda: max(0.01, timeout - (time.monotonic() - start))
    result = {"status": "error", "proof_started": False, "phases": {}}
    lanes = None
    def phase(name):
        # Records where the shared deadline went; an error names its stage.
        result["stage"] = name
        result["phases"][name] = round(time.monotonic() - start, 3)
    try:
        if engine not in ENGINES:
            raise ValueError("unsupported sequential proof engine")
        if state_map is not None and (
            state_map.get("input_sha256") != file_digest(original)
            or state_map.get("candidate_sha256") != file_digest(candidate)
        ):
            raise ValueError(
                "auxiliary state mapping belongs to different or edited inputs"
            )
        if arith_cuts:
            from .arith import substitute_cuts
            original, records = substitute_cuts(original, work / "arith", arith_cuts, top=original_top,
                                                cells=cells, timeout=remaining())
            result["arith_cuts"] = records
            if original is None:
                # A false or unproven cut only rejects the proposed decomposition.
                raise CutNotProved("arithmetic cut not proved")
            original_top, cells = "original", None
        phase("normalize-gold")
        gold, gold_path, _ = normalize(
            original, work, "gold", top=original_top, cells=cells, timeout=remaining(), reset_hint=reset_hint,
            allow_undef=allow_undef, cache=original_cache
        )
        phase("normalize-gate")
        gate, gate_path, _ = normalize(
            candidate, work, "gate", top=candidate_top, timeout=remaining(), reset_hint=reset_hint, allow_undef=allow_undef
        )
        interface = lambda c: {
            p["name"]: (p["direction"], p["width"]) for p in c["ports"]
        }
        if interface(gold) != interface(gate):
            raise ValueError("candidate ports do not exactly match the input interface")
        legal = []
        input_ports = {p['name']: p['width'] for p in gold['ports'] if p['direction'] == 'input'}
        for constraint in input_constraints or []:
            name, values = constraint.get('port'), constraint.get('values')
            if (set(constraint) != {'port', 'values'} or name not in input_ports
                    or not isinstance(values, list) or not values
                    or any(type(v) is not int or not 0 <= v < 2**input_ports[name] for v in values)):
                raise ValueError('constraints must enumerate legal unsigned values of an input port')
            legal.append('(' + ' || '.join(f'{identifier(name)} == {input_ports[name]}\'d{v}' for v in values) + ')')
        result['input_constraints'] = input_constraints or []
        if gate["clock"] is not None and gold["clock"] != gate["clock"]:
            raise ValueError(
                "candidate must preserve the original clock and stateful interface"
            )
        result.update(original_cells=gold["cells"], candidate_cells=gate["cells"])
        if named_state_map is not None and gold['clock']:
            phase("bijection")
            result['initialized_bijection'] = initialized_bijection(original, candidate, work/'bijection', named_state_map,
                                                                   cells=cells, clock=gold['clock'], remaining=remaining,
                                                                   reset_hint=reset_hint, step_seconds=bijection_seconds)
            if result['initialized_bijection']['status'] == 'equiv':
                result.update(status='equiv', seconds=time.monotonic()-start, scope=result['initialized_bijection']['scope'])
                (work/'result.json').write_text(json.dumps(result, indent=2))
                return result
            if state_map is None and all((work/p).is_file() for p in ('bijection/left.json','gold.json','gate.json')):
                pairs=named_state_hints(work,named_state_map)
                if pairs:
                    state_map={'pairs':pairs}
        if name_pairs and state_map is None and gold["clock"]:
            # Proposed correspondences become assertions, never assumptions.
            pairs = name_pair_hints(work, name_pairs)
            if pairs:
                state_map = {"pairs": pairs}
        if gold["clock"] is None and engine not in WORD_ENGINES and legal:
            inputs = [p for p in gold['ports'] if p['direction'] == 'input']
            lines = ['module constrained(' + ','.join(identifier(p['name']) for p in inputs) + ',trigger);']
            lines += [f"input [{p['width']-1}:0] {identifier(p['name'])};" for p in inputs]
            lines += ['output trigger; wire raw_trigger;', 'miter dut(' + ','.join(f".{identifier('in_'+p['name'])}({identifier(p['name'])})" for p in inputs) + ',.trigger(raw_trigger));',
                      'assign trigger = raw_trigger && (' + ' && '.join(legal) + ');', 'endmodule']
            (work / 'constrained.sv').write_text('\n'.join(lines) + '\n')
        if gold["clock"] is None and engine in WORD_ENGINES:
            # Word-level SMT keeps $add/$mul terms, so identical operators on
            # both sides are shared instead of bit-blasted into separate CNF.
            inputs = [p for p in gold['ports'] if p['direction'] == 'input']
            outputs = [p for p in gold['ports'] if p['direction'] == 'output']
            decl = lambda p: f"[{p['width'] - 1}:0] {identifier(p['name'])}"
            text = ["module miter(" + ", ".join(identifier(p["name"]) for p in inputs) + ");"]
            text += ["input " + decl(p) + ";" for p in inputs]
            for side in ("gold", "gate"):
                text += [f"wire [{p['width'] - 1}:0] {side}_out_{i};" for i, p in enumerate(outputs)]
                connections = [f".{identifier(p['name'])}({identifier(p['name'])})" for p in inputs]
                connections += [f".{identifier(p['name'])}({side}_out_{i})" for i, p in enumerate(outputs)]
                text += [f"{side} {side}_dut(" + ", ".join(connections) + ");"]
            text += ['always @* assume(' + expr + ');' for expr in legal]
            text += ["always @* assert(" + " && ".join(f"(gold_out_{i} == gate_out_{i})" for i in range(len(outputs))) + ");",
                     "endmodule"]
            (work / "miter.sv").write_text("\n".join(text) + "\n")
            config = ("[options]\nmode prove\ndepth 2\n" + f"timeout {max(1, math.ceil(remaining()))}\n"
                      f"[engines]\n{engine}\n[script]\nread_verilog -formal -sv -icells gold.v gate.v miter.sv\n"
                      "prep -top miter -flatten\n[files]\ngold.v\ngate.v\nmiter.sv\n")
            phase("proof")
            result["proof_started"] = True
            lanes = Falsification()
            contract = {"ports": gold["ports"], "clock": None, "reset": None, "input_constraints": input_constraints}
            lanes.lane("cosim", lambda: cosim_lane(work, work / "gold.json", work / "gate.json", contract, remaining, lanes.done))
            status, proof_dir, _ = prove(work, config, remaining, "proof", cancel=lanes.found)
            result["bmc"] = bmc_progress(work)
            result.update(status={"PASS": "equiv", "FAIL": "different"}.get(status, "unknown"), reason=status,
                          engine=engine, timed_out=status == "TIMEOUT", proof_directory=str(proof_dir),
                          scope="all outputs for every allowed input",
                          counterexamples=[str(p) for p in sorted(proof_dir.rglob("trace.vcd"))] if status == "FAIL" else [])
            settle(result, status, lanes)
        elif gold["clock"] is None:
            selected = 'constrained' if legal else 'miter'
            script = (
                f"read_verilog -formal -sv -icells {json.dumps(str(gold_path))} {json.dumps(str(gate_path))}\n"
                "proc; flatten; opt_clean\nmiter -equiv -flatten gold gate miter\n"
                + ("read_verilog -formal -sv constrained.sv\n" if legal else "")
                + f"hierarchy -top {selected}\nproc\nflatten\nopt_clean\n"
                + f"sat -set-assumes -prove trigger 0 -show-inputs -show-outputs -dump_json cex.json {selected}\n"
            )
            (work / "check.ys").write_text(script)
            phase("proof")
            result["proof_started"] = True
            run = execute([str(EDA / "yosys"), "-s", "check.ys"], work, remaining())
            write_log(work / "yosys.log", run.stdout)
            if run.returncode:
                raise ValueError(run.stdout[-2000:])
            if "SAT proof finished - no model found: SUCCESS!" in run.stdout:
                result["status"] = "equiv"
            elif "SAT proof finished - model found: FAIL!" in run.stdout:
                result["status"] = "different"
                result["counterexample"] = str(work / "cex.json")
            else:
                result.update(status="unknown", reason="no complete SAT result")
        else:
            phase("hints")
            hints, state_widths = (
                state_hints(work, gold, remaining, state_map)
                if state_map is not None
                else state_hints(work, gold, remaining)
            )
            result["state_hints"] = hints
            inputs = [p for p in gold["ports"] if p["direction"] == "input"]
            outputs = [p for p in gold["ports"] if p["direction"] == "output"]
            decl = lambda p: f"[{p['width'] - 1}:0] {identifier(p['name'])}"
            text = [
                "module miter("
                + ", ".join(identifier(p["name"]) for p in inputs)
                + ");"
            ]
            text += ["input " + decl(p) + ";" for p in inputs]
            for side in ("gold", "gate"):
                text += [
                    f"wire [{p['width'] - 1}:0] {side}_out_{i};"
                    for i, p in enumerate(outputs)
                ]
                connections = [
                    f".{identifier(p['name'])}({identifier(p['name'])})" for p in inputs
                ]
                connections += [
                    f".{identifier(p['name'])}({side}_out_{i})"
                    for i, p in enumerate(outputs)
                ]
                if hints:
                    text += [f"wire [{state_widths[side] - 1}:0] {side}_state;"]
                    connections += [f"._netx_state({side}_state)"]
                text += [f"{side} {side}_dut(" + ", ".join(connections) + ");"]
            equality = " && ".join(
                f"(gold_out_{i} == gate_out_{i})" for i in range(len(outputs))
            )
            reset = gold["reset"]
            text += ['always @* assume(' + expr + ');' for expr in legal]
            # Only the monitor is initialized. The designs must acquire matching
            # behavior through reset, with no assumed internal-state mapping.
            text += [
                "reg started = 0;",
                f"always @(posedge {identifier(gold['clock'])}) begin",
                f"  if (!started) assume({identifier(reset['name'])} == 1'b{reset['active']});",
                f"  if (started) assert({equality});",
                "  started <= 1;",
                "end",
                "endmodule",
            ]
            if hints:
                text[-2:-2] = [
                    f"  if (started) assert(gold_state[{a}] == gate_state[{b}]);"
                    for a, b in hints
                ]
            (work / "miter.sv").write_text("\n".join(text) + "\n")
            config = (
                "[options]\nmode prove\ndepth 32\n"
                + f"timeout {max(1, math.ceil(remaining()))}\n"
                f"[engines]\n{engine}\n[script]\nread_verilog -formal -sv -icells gold.v gate.v miter.sv\n"
                "prep -top miter -flatten\nasync2sync\ndffunmap\n"
                # Indexed reads can introduce don't-cares during techmapping.
                # Quantify them before ABC's AIG export instead of zero-filling.
                + ("techmap\nsetundef -anyseq\nopt_clean\n" if engine == 'abc pdr' else "")
                + "[files]\n"
                + (
                    "gold.v gold-state.v\ngate.v gate-state.v\n"
                    if hints
                    else "gold.v\ngate.v\n"
                )
                + "miter.sv\n"
            )
            # A false auxiliary equality is not a functional defect, so only the
            # output-only miter may refute; the lanes check it from the start.
            plain = [line for line in text if "assert(gold_state[" not in line]
            (work / "miter-output.sv").write_text("\n".join(plain) + "\n")
            output_config = config.replace("\nmiter.sv\n", "\nmiter.sv miter-output.sv\n") if hints else config
            phase("proof")
            result["proof_started"] = True
            lanes = Falsification()
            contract = {"ports": gold["ports"], "clock": gold["clock"], "reset": gold["reset"],
                        "input_constraints": input_constraints}
            lanes.lane("cosim", lambda: cosim_lane(work, work / "gold.json", work / "gate.json", contract, remaining, lanes.done))
            lanes.lane("bmc", lambda: bmc_lane(work, output_config, remaining, lanes.done))
            status, proof_dir, depth = prove(work, config, remaining, "proof", cancel=lanes.found)
            output_only = not hints
            result["state_hint_status"] = status if hints else None
            if hints and status not in ("PASS", "CANCELLED") and remaining() > 1:
                phase("proof-output")
                status, proof_dir, depth = prove(
                    work, output_config, remaining, "proof-output", cancel=lanes.found
                )
                output_only = True
            result["proof_directory"] = str(proof_dir)
            result["induction_depth"] = depth
            result["bmc"] = bmc_progress(work)
            result["engine"] = engine
            result["timed_out"] = status == "TIMEOUT"
            result["status"] = {
                "PASS": "equiv",
                "FAIL": "different",
                "UNKNOWN": "unknown",
                "TIMEOUT": "unknown",
            }.get(status, "error")
            if hints and status != "PASS" and not output_only:
                result["status"] = "unknown"
                result["reason"] = (
                    "auxiliary proof incomplete; no output-only refutation established"
                )
            else:
                result["reason"] = status
            result["scope"] = (
                "all cycle-sampled outputs after initial reset; repeated resets allowed"
            )
            result["counterexamples"] = (
                [str(p) for p in sorted(proof_dir.rglob("trace.vcd"))]
                if result["status"] == "different"
                else []
            )
            settle(result, status, lanes)
    except subprocess.TimeoutExpired as exc:
        write_log(work / "timeout.log", exc.output)
        result.update(status="unknown", reason="timeout", timed_out=True)
    except OSError as exc:
        result.update(status="error", reason=str(exc), error_kind="tool_error")
    except CutNotProved as exc:
        result.update(status="unknown", reason=str(exc))
    except UnsupportedDesign as exc:
        result.update(status="error", reason=str(exc), error_kind="unsupported_feature")
    except (ValueError, KeyError) as exc:
        result.update(status="error", reason=str(exc), error_kind="invalid_design")
    if lanes is not None and "falsification" not in result:
        result["falsification"] = lanes.finish()
    result["seconds"] = time.monotonic() - start
    (work / "result.json").write_text(json.dumps(result, indent=2))
    return result


SCREEN_ENGINES = ("smtbmc bitwuzla", "smtbmc yices", "abc pdr")


def screen_rtl(original, candidate, *, contract, timeout=300, original_top="original", cells=None,
               engines=SCREEN_ENGINES, name_pairs=None, named_state_map=None, original_cache=None,
               bijection_seconds=20, counterexample=None, failure_log=None):
    """One live screen shared by the evaluator and the agent-side checker.

    Engines run in order inside one deadline and the next one starts only
    after a non-timeout unknown. Each attempt keeps its strength fields; the
    first counterexample trace and the deciding log can be copied out.
    """
    started = time.monotonic()
    attempted, trace_path, formal = [], "", None
    with tempfile.TemporaryDirectory(prefix="netx-screen-") as directory:
        for selected in engines:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                break
            work = Path(directory) / str(len(attempted))
            formal = check_rtl(original, candidate, work, original_top=original_top, cells=cells, timeout=remaining,
                               reset_hint=contract.get("reset"), allow_undef=True, engine=selected,
                               input_constraints=contract.get("input_constraints"), name_pairs=name_pairs,
                               named_state_map=named_state_map, original_cache=original_cache,
                               bijection_seconds=bijection_seconds)
            # Strength of an unproved verdict: where the deadline went, how many
            # base-case steps and simulated cycles found no difference.
            attempted.append({"engine": selected, "status": formal["status"], "seconds": formal["seconds"],
                              "proof_started": formal.get("proof_started", False),
                              **{k: formal[k] for k in ("stage", "phases", "bmc", "induction_depth", "state_hint_status",
                                                        "falsification", "refuted_by") if k in formal},
                              "state_hints": len(formal.get("state_hints") or [])})
            traces = formal.get("counterexamples") or ([formal["counterexample"]] if formal.get("counterexample") else [])
            if counterexample and formal["status"] == "different" and traces:
                target = Path(counterexample).with_suffix(Path(traces[0]).suffix)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(traces[0], target)
                trace_path = str(target)
            if failure_log and formal["status"] != "equiv":
                # Keep the deciding log: the final proof run, else the log of the
                # stage that failed or timed out (not the alphabetically last one).
                proof = Path(formal.get("proof_directory", work))
                stage = {"normalize-gold": "gold", "normalize-gate": "gate"}.get(formal.get("stage"))
                named = [work / n for n in ("timeout.log", f"{stage}-export.log", f"{stage}.log")] if stage else []
                found = next((p for p in named if p.is_file()), None)
                logs = sorted(proof.glob("**/logfile.txt")) or ([found] if found else sorted(work.glob("*.log")))
                if logs:
                    Path(failure_log).parent.mkdir(parents=True, exist_ok=True)
                    write_log(failure_log, logs[-1].read_text(errors="replace"))
            if formal["status"] != "unknown" or formal.get("timed_out"):
                break
    if not attempted:
        return {"status": "error", "reason": "no verification time available", "seconds": time.monotonic() - started,
                "proof_started": False, "error_kind": "not_started", "timed_out": False}
    return {"status": formal["status"], "reason": str(formal.get("reason", "")),
            "seconds": time.monotonic() - started, "error_kind": formal.get("error_kind"),
            "timed_out": formal.get("timed_out", False), "proof_started": any(a["proof_started"] for a in attempted),
            "engine": attempted[-1]["engine"], "attempts": attempted, "counterexample": trace_path,
            "scope": formal.get("scope")}
