"""Symbolic-computer-algebra (SCA) proofs of arithmetic netlist blocks.

SAT and SMT engines cannot prove a hand-built multiplier equal to ``a*b``
beyond small widths. SCA tools can: they reduce the gate polynomials of an
AIG backwards against an arithmetic specification. A *cut* names, in the
netlist, operand words (LSB first) and an output word together with a
specification in Arisca syntax over those operands in order, e.g.::

    {"operands": [["n3", "n4"], ["n7", "n9"]], "output": ["n120", ...],
     "spec": "[2]*[2]", "signed": false}

``prove_cut`` extracts exactly the cone between the operands and the output
and proves it. ``substitute_cuts`` replaces every proven cone by the word-level
operator, so the remaining equivalence check sees the same operator as the
candidate RTL. Replacing a block by a function it was proven equal to keeps
the netlist's behavior, so the remaining check is sound. A cut that is not
proven only means the proposed decomposition is unsupported; it says nothing
about the candidate RTL.

Backends are external binaries found through ``NETX_ARISCA``/``NETX_AMULET``
or ``PATH``. Tested revisions: Arisca ba259cd574a38e1770acd5edca18f4658183bb03
(single heuristic worker by default; set NETX_ARISCA_MODE=portfolio only for
explicitly parallel experiments) and
AMulet 2.2 cff5957454c84a223b766b40fd493d753a8d6c76 (full-width n x n products
only; it recognizes only some partial-product generators and can run until the
deadline otherwise). SCA success depends on the mapped structure: on
ABC-mapped multipliers Arisca proved some widths in under a second and timed
out on others, so an unproven cut is common and is never evidence against the
RTL.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

from .sequential import EDA, execute, write_log
from .diagnostics import emit

ARISCA_REVISION = "ba259cd574a38e1770acd5edca18f4658183bb03"
AMULET_REVISION = "cff5957454c84a223b766b40fd493d753a8d6c76"

# Two-input gate semantics after Yosys ``techmap`` of the primitive library.
GATES = {
    "$_AND_": "{A} & {B}", "$_OR_": "{A} | {B}", "$_XOR_": "{A} ^ {B}",
    "$_XNOR_": "~({A} ^ {B})", "$_NAND_": "~({A} & {B})", "$_NOR_": "~({A} | {B})",
    "$_ANDNOT_": "{A} & ~{B}", "$_ORNOT_": "{A} | ~{B}", "$_NOT_": "~{A}",
    "$_BUF_": "{A}", "$_MUX_": "{S} ? {B} : {A}",
}
SPEC = re.compile(r"\s*(\[\d+\]|[-+*()])")


def binary(name):
    path = os.environ.get("NETX_" + name.upper()) or shutil.which(name)
    return Path(path) if path else None


def spec_operands(spec):
    """Operand widths of a substitutable spec (implicit offsets, no '=')."""
    tokens, position = [], 0
    while position < len(spec.rstrip()):
        match = SPEC.match(spec, position)
        if not match:
            raise ValueError(f"unsupported arithmetic spec near {spec[position:]!r}")
        tokens.append(match.group(1))
        position = match.end()
    return [int(t[1:-1]) for t in tokens if t.startswith("[")], tokens


def load_netlist(netlist, cells, top, work, timeout):
    """Flattened single-bit gate graph whose public wire names are preserved."""
    q = lambda p: json.dumps(str(Path(p).resolve()))
    script = (f"read_verilog -sv {q(cells)}\n" if cells else "") + (
        f"read_verilog -sv {q(netlist)}\nhierarchy -check -top {top}\n"
        "proc\nflatten\ntechmap\nopt_clean\nwrite_json netlist.json\n")
    (work / "netlist.ys").write_text(script)
    run = execute([str(EDA / "yosys"), "-Q", "-T", "-s", "netlist.ys"], work, timeout)
    write_log(work / "netlist.log", run.stdout)
    if run.returncode:
        raise ValueError("cannot read netlist: " + run.stdout[-1500:])
    return json.loads((work / "netlist.json").read_text())["modules"][top]


def bits_of(module, names):
    bits = []
    for name in names:
        match = re.fullmatch(r"(.+)\[(\d+)\]", name)
        base, index = (match.group(1), int(match.group(2))) if match else (name, 0)
        wire = module["netnames"].get(base)
        if wire is None or index >= len(wire["bits"]) or (not match and len(wire["bits"]) != 1):
            raise ValueError(f"unknown netlist bit {name!r}")
        bits.append(wire["bits"][index])
    return bits


def cut_cone(module, operands, output):
    """Gates between operand bits and output bits; every leaf must be an operand."""
    drivers = {}
    for cell in module["cells"].values():
        if cell["type"] in GATES:
            drivers[cell["connections"]["Y"][0]] = cell
    leaves = {b for word in operands for b in word}
    cone, stack, seen = [], list(output), set()
    while stack:
        bit = stack.pop()
        if bit in seen or bit in leaves or bit in ("0", "1"):
            continue
        seen.add(bit)
        cell = drivers.get(bit)
        if cell is None:
            raise ValueError(f"cut is not closed: output depends on non-operand signal bit {bit}")
        cone.append(cell)
        stack += [cell["connections"][p][0] for p in "ABS" if p in cell["connections"]]
    return cone


def cone_verilog(name, operands, output, cone):
    net = lambda b: f"1'b{b}" if b in ("0", "1") else f"w{b}"
    ports = [f"input [{len(w) - 1}:0] x{i}" for i, w in enumerate(operands)]
    lines = [f"module {name}(" + ", ".join(ports + [f"output [{len(output) - 1}:0] y"]) + ");"]
    declared = {b for b in [*(b for w in operands for b in w), *(c["connections"]["Y"][0] for c in cone)]}
    lines += [f"  wire w{b};" for b in sorted(declared, key=str)]
    for i, word in enumerate(operands):
        lines += [f"  assign w{b} = x{i}[{j}];" for j, b in enumerate(word)]
    for cell in cone:
        c = {p: net(v[0]) for p, v in cell["connections"].items()}
        lines.append(f"  assign {c['Y']} = " + GATES[cell["type"]].format(**c) + ";")
    lines += [f"  assign y[{j}] = {net(b)};" for j, b in enumerate(output)]
    return "\n".join(lines + ["endmodule"]) + "\n"


def run_backend(argv, work, timeout, log, env=None):
    try:
        run = execute(argv, work, timeout, env=env)
        output = run.stdout
        if run.returncode:
            write_log(work / log, output)
            return None, f"exit {run.returncode}: {output[-500:]}"
    except subprocess.TimeoutExpired as exc:
        output = exc.output or ""
        if isinstance(output, bytes):
            output = output.decode(errors="replace")
        write_log(work / log, output)
        return None, "timeout"
    write_log(work / log, output)
    return output, ""


def prove_aig(aig, spec, signed, work, timeout, backend="auto"):
    """Prove an AIG (inputs = operands in order, LSB first) against ``spec``,
    any Arisca spec; AMulet is tried only for ``[n]*[n]``."""
    start = time.monotonic()
    remaining = lambda: max(0.01, timeout - (time.monotonic() - start))
    attempts = []
    product = re.fullmatch(r"\[(\d+)\]\*\[(\d+)\]", spec.replace(" ", ""))
    order = {"auto": ["arisca", "amulet"], "arisca": ["arisca"], "amulet": ["amulet"]}[backend]
    for name in order:
        attempt_started = time.monotonic()
        budget = None
        def remember(row):
            row.update(seconds=time.monotonic() - attempt_started, budget_seconds=budget)
            attempts.append(row)
            # A backend "different" report is diagnostic, not a replayed CEX.
            emit('backend', **row)
        tool = binary(name)
        if tool is None:
            remember({"backend": name, "status": "unavailable"})
            continue
        if name == "arisca":
            mode = os.environ.get("NETX_ARISCA_MODE", "single")
            if mode not in ("single", "portfolio"):
                raise ValueError("NETX_ARISCA_MODE must be single or portfolio")
            options = ["--portfolio"] if mode == "portfolio" else ["-m", "heuristic", "--cone-expansion", "none", "--delay", "--flip"]
            argv = [str(tool), str(aig), *options, "--spec", spec] + (["--signed"] if signed else [])
            budget = remaining() if backend != "auto" else remaining() / 2
            output, reason = run_backend(argv, work, budget, "arisca.log",
                                         env=dict(os.environ, RUST_LOG="info"))
            status = ("equiv" if output and "Verification success" in output
                      else "different" if output and "Verification failed" in output else "unknown")
            residue = re.search(r"Residue polynomial: (.*)", output or "")
            remember({"backend": name, "revision": ARISCA_REVISION, "status": status,
                             "mode": mode, "reason": reason or (residue.group(1)[:500] if residue else output[-300:] if status == "unknown" else "")})
        else:
            # AMulet assumes an n x n multiplier with a full 2n-bit product.
            if not product or product.group(1) != product.group(2):
                remember({"backend": name, "status": "unsupported", "reason": "AMulet checks n x n products only"})
                continue
            argv = [str(tool), "-verify", str(aig), "-no-counter-examples"] + (["-signed"] if signed else [])
            budget = remaining()
            output, reason = run_backend(argv, work, budget, "amulet.log")
            status = ("different" if output and "INCORRECT" in output
                      else "equiv" if output and "CORRECT MULTIPLIER" in output else "unknown")
            remember({"backend": name, "revision": AMULET_REVISION, "status": status, "reason": reason})
        if attempts[-1]["status"] in ("equiv", "different"):
            break
    final = next((a for a in attempts if a["status"] in ("equiv", "different")), None)
    return {"status": final["status"] if final else "unknown", "backend": final["backend"] if final else None,
            "attempts": attempts, "seconds": time.monotonic() - start}


def prove_cut(module, cut, work, timeout, index=0):
    """Extract one cut's cone to AIGER and prove it; returns a result record."""
    start = time.monotonic()
    record = {"spec": cut["spec"], "signed": bool(cut.get("signed")), "status": "error"}
    try:
        widths, _ = spec_operands(cut["spec"])
        operands = [bits_of(module, word) for word in cut["operands"]]
        output = bits_of(module, cut["output"])
        if widths != [len(w) for w in operands]:
            raise ValueError("spec operand widths do not match the cut operands")
        cone = cut_cone(module, operands, output)
        work.mkdir(parents=True, exist_ok=True)
        (work / "cut.v").write_text(cone_verilog("cut", operands, output, cone))
        run = execute([str(EDA / "yosys"), "-Q", "-T", "-p",
                       "read_verilog cut.v; hierarchy -top cut; proc; opt_clean; aigmap; "
                       "write_aiger -map cut.map cut.aig"], work, max(1, timeout))
        write_log(work / "aig.log", run.stdout)
        if run.returncode:
            raise ValueError("cannot export cut AIG: " + run.stdout[-1000:])
        # Arisca and AMulet read operand bits in AIGER input order.
        expected = [("x" + str(i), j) for i, w in enumerate(operands) for j in range(len(w))]
        mapped = [(f[3], int(f[2])) for f in (l.split() for l in (work / "cut.map").read_text().splitlines()) if f[0] == "input"]
        if mapped != expected:
            raise ValueError("unexpected AIGER input order")
        record.update(gates=len(cone), **prove_aig(work / "cut.aig", cut["spec"], record["signed"], work,
                                                   max(0.01, timeout - (time.monotonic() - start)),
                                                   cut.get("backend", "auto")))
    except (ValueError, KeyError, TypeError) as exc:
        record["reason"] = str(exc)
    record["seconds"] = time.monotonic() - start
    return record


def operator_module(name, widths, out_width, spec, signed):
    _, tokens = spec_operands(spec)
    terms, k = [], 0
    for token in tokens:
        if token.startswith("["):
            terms.append(f"$signed(x{k})" if signed else f"x{k}")
            k += 1
        else:
            terms.append(token)
    ports = [f"input [{w - 1}:0] x{i}" for i, w in enumerate(widths)]
    # The output width sizes the expression, so results are modulo 2^out_width.
    return (f"module {name}(" + ", ".join(ports + [f"output [{out_width - 1}:0] y"]) + ");\n"
            f"  assign y = {' '.join(terms)};\nendmodule\n")


def substitute_cuts(netlist, work, cuts, *, top, cells, timeout):
    """Prove all cuts, then write ``substituted.v`` (top ``original``)."""
    start = time.monotonic()
    remaining = lambda: max(0.01, timeout - (time.monotonic() - start))
    work = Path(work).resolve()
    work.mkdir(parents=True, exist_ok=True)
    module = load_netlist(netlist, cells, top, work, remaining())
    records = [prove_cut(module, cut, work / f"cut-{i}", remaining() / (len(cuts) - i), i)
               for i, cut in enumerate(cuts)]
    if any(r["status"] != "equiv" for r in records):
        return None, records
    next_bit = 1 + max(b for w in module["netnames"].values() for b in w["bits"] if isinstance(b, int))
    definitions = []
    for i, cut in enumerate(cuts):
        operands = [bits_of(module, word) for word in cut["operands"]]
        output = bits_of(module, cut["output"])
        for cell in module["cells"].values():
            if cell["type"] in GATES and cell["connections"]["Y"][0] in output:
                cell["connections"]["Y"] = [next_bit]  # the old driver becomes dead logic
                next_bit += 1
        connections = {f"x{k}": w for k, w in enumerate(operands)} | {"y": output}
        module["cells"][f"netx_cut_{i}"] = {
            "hide_name": 0, "type": f"netx_cut_{i}", "parameters": {}, "attributes": {},
            "port_directions": {p: "output" if p == "y" else "input" for p in connections},
            "connections": connections}
        definitions.append(operator_module(f"netx_cut_{i}", [len(w) for w in operands], len(output),
                                           cut["spec"], bool(cut.get("signed"))))
    (work / "substituted.json").write_text(json.dumps({"modules": {top: module}}))
    (work / "operators.v").write_text("".join(definitions))
    run = execute([str(EDA / "yosys"), "-Q", "-T", "-p",
                   f"read_verilog operators.v; read_json substituted.json; hierarchy -check -top {top}; "
                   f"flatten; opt_clean; rename -top original; write_verilog -noattr substituted.v"],
                  work, remaining())
    write_log(work / "substitute.log", run.stdout)
    if run.returncode:
        raise ValueError("cannot write substituted netlist: " + run.stdout[-1500:])
    return work / "substituted.v", records
