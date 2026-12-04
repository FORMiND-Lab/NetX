"""Shared Yosys elaboration frontends, process-group-safe command execution, and SIMD simulation.

Single source of truth for:
- Process-group-safe cancellable subprocess execution (`run_cancellable_cmd`).
- Combinational Yosys `proc` (`COMB_PROC`), techmap helpers (`write_yosys_maps`),
  and SystemVerilog -> IEEE 1364-2005 syntax fallback (`run_yosys_verilog_with_fallback`).
- Named-wire binary-AIGER cut elaboration (`elaborate_cut_aiger`), word-frontier
  boundary elaboration (`elaborate_word_frontier_gates`), named-gate JSON
  elaboration (`elaborate_named_gates`), and word-level JSON elaboration (`elaborate_word_json`).
- Shared 64-lane SIMD netlist simulation (`sim_netlist`).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Netlist, Word
from netx.circuit.sim import pack_word_values, simulate
from .cache import load_cached_aig, store_cached_aig
from .cec import YOSYS

# Exact Yosys `proc` sequence omitting `proc_rom` (so pure combinational `always @* case`
# LUTs remain combinational `$pmux` cells instead of `$mem_v2`). Keeping `proc_rmdead`
# lets Yosys remove unreachable implicit fallthroughs in exhaustive `2^W`-arm `case` blocks.
# All stateful/latch/memory passes (`proc_init`, `proc_arst`, `proc_dlatch`, `proc_dff`,
# `proc_memwr`) and `opt_expr -keepdc` remain intact so real state and real `'x'`/`'z'` fail closed.
COMB_PROC = (
    "proc_clean; proc_rmdead; proc_prune; proc_init; proc_arst; proc_mux; "
    "proc_dlatch; proc_dff; proc_memwr; proc_clean; opt_expr -keepdc"
)

_SAFE_WIRE_SEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$.]*(?:\[\d+\][A-Za-z0-9_$.]*)*$")
_CUT_AIG_CACHE_VER = "cut-aig-v5"
STAGE1_TERMINAL_STAGES = frozenset({"stage1-validate", "stage1-yosys", "stage1-top", "stage1-json"})


def _terminate_process_group(proc: subprocess.Popen) -> None:
    """Kill the entire process group started by `proc` and reap with bounded timeout."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=2.0)
    except (subprocess.TimeoutExpired, OSError):
        for stream in (proc.stdout, proc.stderr, proc.stdin):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        try:
            proc.wait(timeout=1.0)
        except (subprocess.TimeoutExpired, OSError):
            pass


def run_cancellable_cmd(
    cmd: list[str],
    *,
    cwd: Path | str | None = None,
    timeout: float,
    cancel_event=None,
) -> tuple[str, int | None, str, str]:
    """Run `cmd` in its own process group with cooperative cancellation and bounded teardown.

    Returns `(outcome, returncode, stdout, stderr)` where `outcome` is one of:
      - `"ok"`: process exited within timeout (`returncode` is set)
      - `"cancelled"`: `cancel_event` fired before exit
      - `"timeout"`: exceeded `timeout` seconds
    """
    if cancel_event is not None and cancel_event.is_set():
        return "cancelled", None, "", ""
    if timeout <= 0:
        return "timeout", None, "", ""

    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(
        cmd,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        if cancel_event is None:
            try:
                out, err = proc.communicate(timeout=timeout)
                return "ok", proc.returncode, out, err
            except subprocess.TimeoutExpired:
                _terminate_process_group(proc)
                return "timeout", None, "", ""

        while True:
            if cancel_event.is_set():
                _terminate_process_group(proc)
                return "cancelled", None, "", ""
            rem = deadline - time.monotonic()
            if rem <= 0:
                _terminate_process_group(proc)
                return "timeout", None, "", ""
            try:
                out, err = proc.communicate(timeout=min(0.05, rem))
                return "ok", proc.returncode, out, err
            except subprocess.TimeoutExpired:
                continue
    except BaseException:
        _terminate_process_group(proc)
        raise


def write_yosys_maps(root: Path) -> None:
    """Write NetX's sound bit-exact Yosys techmap files into scratch directory `root`."""
    from .power import CONSTANT_POWER_MAP
    from .rtl_text import CONSTANT_SHR_BMUX_MAP, FAST_ALU_MAP

    (root / "power.v").write_text(CONSTANT_POWER_MAP)
    (root / "shr_bmux.v").write_text(CONSTANT_SHR_BMUX_MAP)
    (root / "fast_alu.v").write_text(FAST_ALU_MAP)


def is_sv_syntax_error(text: str) -> bool:
    return "syntax error" in text or "unexpected TOK_" in text


def run_yosys_verilog_with_fallback(
    script_builder,
    cwd: Path,
    timeout: float,
    *,
    flags: tuple[str, ...] = ("-sv -icells", "-icells"),
    cancel_event=None,
) -> tuple[str | None, int | None, str, str]:
    """Run Yosys trying SystemVerilog first, falling back to V2005 only on syntax errors.

    Returns `(chosen_flag, returncode, stdout, stderr)`. `chosen_flag` is `None` on
    timeout, cancellation, or unrecoverable failure.
    """
    deadline = time.monotonic() + timeout
    last_rc: int | None = None
    last_out = ""
    last_err = ""
    for flag in flags:
        rem = deadline - time.monotonic()
        if rem <= 0.05:
            return None, None, "", "timeout"
        script = script_builder(flag)
        try:
            outcome, rc, out, err = run_cancellable_cmd(
                [YOSYS, "-Q", "-q", "-p", script],
                cwd=cwd,
                timeout=rem,
                cancel_event=cancel_event,
            )
        except OSError as exc:
            return None, None, "", str(exc)
        if outcome != "ok":
            return None, None, out, outcome
        last_rc, last_out, last_err = rc, out, err
        if rc == 0:
            return flag, rc, out, err
        if not is_sv_syntax_error(err + out):
            break
    return None, last_rc, last_out, last_err


def sim_netlist(
    nl: Netlist,
    in_vals: dict[str, list[int]],
    n_lanes: int,
    extra_pos=(),
    *,
    prefer_native: bool = True,
) -> dict[int, np.ndarray]:
    """Evaluate `nl` over packed 64-lane input values, using C++ NativeCircuit when available."""
    target_nl = nl
    if extra_pos:
        target_nl = Netlist(
            nl.name, nl.n_nets, nl.net_names, nl.gates, nl.pis,
            list(dict.fromkeys(list(nl.pos) + list(extra_pos))),
            nl.in_words, nl.out_words, nl.const0, nl.const1,
        )
    if prefer_native:
        from .kernel import compile_native_circuit

        nat = compile_native_circuit(target_nl)
        if nat is not None:
            nc, live = nat
            pis_nl = [b for w in target_nl.in_words for b in w.bits]
            pi_vals: dict[int, np.ndarray] = {}
            for w in target_nl.in_words:
                pi_vals.update(pack_word_values(w, in_vals[w.name], n_lanes))
            if pis_nl:
                mat = np.ascontiguousarray(np.vstack([pi_vals[b] for b in pis_nl]), dtype=np.uint64)
            else:
                mat = np.zeros((0, n_lanes), dtype=np.uint64)
            res = nc.eval_numpy_2state([live[b] for b in pis_nl], mat)
            return {nid: res[cid] for nid, cid in live.items()}

    pi_vals = {}
    for w in target_nl.in_words:
        pi_vals.update(pack_word_values(w, in_vals[w.name], n_lanes))
    return simulate(target_nl, pi_vals, n_lanes)


def yosys_mod_to_netlist(mod: dict) -> tuple[Netlist, dict[str, dict]] | None:
    """Build a simulatable Netlist from Yosys aigmap JSON + user-named wire table."""
    nl = Netlist(name="cand_named")
    bit_map: dict[int | str, int] = {}

    def get_net(b) -> int:
        if b == "0":
            return nl.get_const(0)
        if b == "1":
            return nl.get_const(1)
        if not isinstance(b, int):
            raise ValueError(f"non-2-state bit {b!r}")
        if b not in bit_map:
            bit_map[b] = nl.new_net(f"y_{b}")
        return bit_map[b]

    for pname, pinfo in mod.get("ports", {}).items():
        bits = [get_net(b) for b in pinfo["bits"]]
        is_in = pinfo["direction"] == "input"
        w = Word(pname, bits, is_in)
        if is_in:
            nl.in_words.append(w)
            nl.pis.extend(bits)
        else:
            nl.out_words.append(w)
            nl.pos.extend(bits)

    pi_set = set(nl.pis)
    driven: set[int] = set()
    cell_kind = {
        "$_AND_": "and", "$_NAND_": "nand", "$_OR_": "or", "$_NOR_": "nor",
        "$_XOR_": "xor", "$_XNOR_": "xnor", "$_NOT_": "not", "$_BUF_": "buf",
    }
    for cell in mod.get("cells", {}).values():
        ctype = cell["type"]
        con = cell["connections"]
        if ctype in cell_kind:
            out_n = get_net(con["Y"][0])
            ins = tuple(get_net(con[p][0]) for p in ("A", "B") if p in con)
            if out_n not in pi_set and out_n not in driven:
                nl.add_gate(cell_kind[ctype], out_n, ins)
                driven.add(out_n)
        elif ctype == "$_ANDNOT_":
            out_n = get_net(con["Y"][0])
            a, b = get_net(con["A"][0]), get_net(con["B"][0])
            nb = nl.new_net()
            nl.add_gate("not", nb, (b,))
            if out_n not in pi_set and out_n not in driven:
                nl.add_gate("and", out_n, (a, nb))
                driven.add(out_n)
        elif ctype == "$_ORNOT_":
            out_n = get_net(con["Y"][0])
            a, b = get_net(con["A"][0]), get_net(con["B"][0])
            nb = nl.new_net()
            nl.add_gate("not", nb, (b,))
            if out_n not in pi_set and out_n not in driven:
                nl.add_gate("or", out_n, (a, nb))
                driven.add(out_n)
        elif ctype in ("$_MUX_", "$_NMUX_"):
            out_n = get_net(con["Y"][0])
            a, b, s = get_net(con["A"][0]), get_net(con["B"][0]), get_net(con["S"][0])
            ns = nl.new_net()
            nl.add_gate("not", ns, (s,))
            t0 = nl.new_net()
            nl.add_gate("and", t0, (a, ns))
            t1 = nl.new_net()
            nl.add_gate("and", t1, (b, s))
            if out_n not in pi_set and out_n not in driven:
                nl.add_gate("or" if ctype == "$_MUX_" else "nor", out_n, (t0, t1))
                driven.add(out_n)
        else:
            return None

    port_names = set(mod.get("ports", {}))
    named_wires: dict[str, dict] = {}
    known = pi_set | driven | {c for c in (nl.const0, nl.const1) if c is not None}
    for wname, winfo in mod.get("netnames", {}).items():
        if winfo.get("hide_name", 0) or wname in port_names or wname.startswith("$"):
            continue
        raw_bits = winfo.get("bits", [])
        if not raw_bits or len(raw_bits) > 512:
            continue
        try:
            mapped = [get_net(b) for b in raw_bits]
        except ValueError:
            continue
        if not all(b in known for b in mapped):
            continue
        src = winfo.get("attributes", {}).get("src", "")
        line_m = re.search(r":(\d+)\.", src)
        named_wires[wname] = {
            "bits": mapped,
            "width": len(mapped),
            "line": int(line_m.group(1)) if line_m else None,
            "src": src[:120],
        }
    try:
        nl.topo_gates()
    except ValueError:
        return None
    return nl, named_wires


_yosys_mod_to_netlist = yosys_mod_to_netlist


def _extract_exposed_cut_netlist(
    raw_nl: Netlist,
    orig_out_names: set[str],
    requested_names: set[str] | None = None,
) -> tuple[Netlist, dict[str, dict], dict[int, int]] | None:
    """Split binary-AIGER exposed internal wire outputs from real public POs.

    Unwraps synthetic AIGER PO `buf` wrappers to recover exact internal net IDs
    and records inverted-literal tap mappings (`not(internal_gate) -> internal_gate`)
    so downstream free-cut views cut both polarities cleanly without aliasing PIs.
    """
    drv = raw_nl.driver_map()
    pi_set = set(raw_nl.pis)
    const_set = {c for c in (raw_nl.const0, raw_nl.const1) if c is not None}

    real_out_words: list[Word] = []
    named_wires: dict[str, dict] = {}
    cand_tap_map: dict[int, int] = {}

    def _unwrap_bits(bits: list[int]) -> list[int]:
        out_bits: list[int] = []
        for b in bits:
            g = drv.get(b)
            u = g.ins[0] if (g is not None and g.kind == "buf") else b
            out_bits.append(u)
            gu = drv.get(u)
            if gu is not None and gu.kind == "not":
                base = gu.ins[0]
                if base not in pi_set and base not in const_set:
                    cand_tap_map[u] = base
        return out_bits

    for w in raw_nl.out_words:
        if w.name in orig_out_names:
            real_out_words.append(w)
            if requested_names and w.name in requested_names:
                ubits = _unwrap_bits(w.bits)
                named_wires[w.name] = {"bits": ubits, "width": len(ubits), "line": None, "src": ""}
        else:
            ubits = _unwrap_bits(w.bits)
            named_wires[w.name] = {"bits": ubits, "width": len(ubits), "line": None, "src": ""}

    if not real_out_words or len(real_out_words) != len(orig_out_names):
        return None
    real_pos = [b for w in real_out_words for b in w.bits]
    cand_nl = Netlist(
        "cand_cut_aig", raw_nl.n_nets, dict(raw_nl.net_names), list(raw_nl.gates),
        list(raw_nl.pis), real_pos, list(raw_nl.in_words), real_out_words,
        raw_nl.const0, raw_nl.const1,
    )
    return cand_nl, named_wires, cand_tap_map


def _elaborate_sanitized_stage1(
    root: Path,
    top: str,
    timeout: float,
    *,
    keep_src: bool = False,
    flags: tuple[str, ...] = ("-sv -icells", "-icells"),
    cancel_event=None,
    diag: dict | None = None,
) -> tuple[str, dict, Path] | None:
    """Run Stage-1 Yosys elaboration with the exact same 2-state check and dead `$pmux`/`$mux`
    sanitization as `rtl_text.lower_text`.

    Never uses `setundef`; real `'x'`/`'z'`, latches, state cells, and driver conflicts fail
    closed and populate `diag` when provided.
    """
    from .rtl_text import _COMB_PROC, _COMBINATIONAL, _PRIMITIVES, _binary, _check_connectivity

    if timeout <= 0.2 or (cancel_event is not None and cancel_event.is_set()):
        if diag is not None:
            diag["stage"] = "stage1"
            diag["error"] = "elaboration budget exhausted or cancelled"
        return None
    unset_src = "" if keep_src else "setattr -unset src; "
    stage1_json = root / "stage1.json"
    flag_hit, rc, out, err = run_yosys_verilog_with_fallback(
        lambda fl: (
            f"read_verilog {fl} candidate.v; hierarchy -check -top {top}; "
            f"{_COMB_PROC}; flatten -noscopeinfo; {unset_src}write_json stage1.json"
        ),
        root,
        timeout,
        flags=flags,
        cancel_event=cancel_event,
    )
    if flag_hit is None or not stage1_json.is_file():
        if diag is not None:
            diag["stage"] = "stage1-yosys"
            detail = (err or out or "yosys elaboration failed").strip().replace("\n", " | ")[-400:]
            diag["error"] = f"rc={rc}: {detail}" if rc is not None else detail
        return None
    try:
        design = json.loads(stage1_json.read_bytes())
    except (OSError, ValueError) as exc:
        if diag is not None:
            diag["stage"] = "stage1-json"
            diag["error"] = f"invalid stage1 JSON: {exc}"
        return None
    try:
        mutated = _binary(
            design,
            _COMBINATIONAL | _PRIMITIVES,
            stage="elaborated",
            check_netnames=True,
            sanitize_dead_pmux_a=True,
        )
        _check_connectivity(design, stage="elaborated")
    except ValueError as exc:
        if diag is not None:
            diag["stage"] = "stage1-validate"
            diag["error"] = str(exc)
        return None
    mod = design.get("modules", {}).get(top)
    if mod is None:
        if diag is not None:
            diag["stage"] = "stage1-top"
            diag["error"] = f"top module {top!r} missing after elaboration"
        return None
    if mutated:
        try:
            stage1_json.write_text(json.dumps(design))
        except OSError as exc:
            if diag is not None:
                diag["stage"] = "stage1-write"
                diag["error"] = str(exc)
            return None
    return flag_hit, mod, stage1_json


def _run_yosys_stage2(
    script: str,
    cwd: Path,
    timeout: float,
    *,
    cancel_event=None,
    diag: dict | None = None,
) -> bool:
    """Execute Stage-2 lowering starting from validated `stage1.json`."""
    if timeout <= 0.1 or (cancel_event is not None and cancel_event.is_set()):
        if diag is not None:
            diag["stage"] = "stage2-yosys"
            diag["error"] = "stage2 budget exhausted or cancelled"
        return False
    try:
        outcome, rc, out, err = run_cancellable_cmd(
            [YOSYS, "-Q", "-q", "-p", script],
            cwd=cwd,
            timeout=timeout,
            cancel_event=cancel_event,
        )
    except OSError as exc:
        if diag is not None:
            diag["stage"] = "stage2-yosys"
            diag["error"] = str(exc)
        return False
    if outcome != "ok" or rc != 0:
        if diag is not None:
            diag["stage"] = "stage2-yosys"
            detail = (err or out or outcome).strip().replace("\n", " | ")[-400:]
            diag["error"] = f"rc={rc}: {detail}" if rc is not None else detail
        return False
    return True


def elaborate_cut_aiger(
    cand_verilog: str,
    timeout: float,
    *,
    orig_out_names: set[str],
    top: str = "top",
    keep_wires: list[str] | None = None,
    min_width: int = 4,
    preserve_boundary: bool = False,
    cancel_event=None,
    diag: dict | None = None,
) -> tuple[Netlist, dict[str, dict], dict[int, int]] | None:
    """Fast binary-AIGER named-wire elaboration via Stage-1 validation + targeted Yosys `expose`.

    Caches the compact binary `.aig` on disk through `cache.load_cached_aig` /
    `store_cached_aig` (tool-stamped, SHA-256 verified, UUID atomic writes).
    """
    if timeout <= 0.3 or (cancel_event is not None and cancel_event.is_set()):
        return None
    if not orig_out_names or not re.fullmatch(r"[A-Za-z_$][\w$]*", top):
        return None

    started = time.monotonic()
    deadline = started + timeout

    safe_req: list[str] = []
    if keep_wires is not None:
        safe_req = [nm for nm in dict.fromkeys(keep_wires) if _SAFE_WIRE_SEL_RE.fullmatch(nm)]
        if len(safe_req) != len(dict.fromkeys(keep_wires)) or not safe_req:
            return None

    sig_key = ",".join(sorted(safe_req)) if keep_wires is not None else f"AUTO:{min_width}"
    cache_payload = {
        "ver": _CUT_AIG_CACHE_VER,
        "top": top,
        "preserve_boundary": bool(preserve_boundary),
        "sig_key": sig_key,
        "rtl_sha256": hashlib.sha256(cand_verilog.encode()).hexdigest(),
    }

    with tempfile.TemporaryDirectory(prefix="netx-cut-aig-") as td:
        root = Path(td)
        cached_aig = root / "cached.aig"
        if load_cached_aig("cut_aig", cache_payload, cached_aig):
            try:
                raw_nl = parse_aiger(str(cached_aig))
                res = _extract_exposed_cut_netlist(
                    raw_nl, orig_out_names, set(safe_req) if keep_wires is not None else None
                )
                if res is not None:
                    return res
            except (OSError, ValueError):
                pass

        (root / "candidate.v").write_text(cand_verilog)
        write_yosys_maps(root)

        rem = deadline - time.monotonic()
        stage1 = _elaborate_sanitized_stage1(
            root, top, rem, keep_src=False, cancel_event=cancel_event, diag=diag,
        )
        if stage1 is None:
            return None
        _chosen_flag, wmod, _stage1_path = stage1

        target_names: list[str] = list(safe_req)
        if keep_wires is None:
            ports = set(wmod.get("ports", {}))
            target_names = [
                nm for nm, info in wmod.get("netnames", {}).items()
                if not info.get("hide_name")
                and not nm.startswith("$")
                and nm not in ports
                and min_width <= len(info.get("bits", [])) <= 512
                and _SAFE_WIRE_SEL_RE.fullmatch(nm)
            ]
            if len(target_names) < 2:
                return None

        if not target_names:
            return None
        keep_cmds = " ".join(f"w:{nm}" for nm in target_names)
        if preserve_boundary:
            lower_passes = (
                "wreduce; peepopt; opt_muxtree; opt_reduce; opt_clean -purge; "
                "techmap -autoproc -map power.v; techmap -map shr_bmux.v; opt_clean -purge; "
                "alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; "
                "techmap; opt_merge; opt_clean -purge; aigmap; opt_clean -purge; write_aiger -symbols out.aig"
            )
        else:
            lower_passes = (
                "wreduce; peepopt; opt_expr; opt_clean -purge; "
                "techmap -autoproc -map power.v; techmap -map shr_bmux.v; "
                "opt_expr; opt_clean -purge; alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; "
                "techmap -map fast_alu.v; opt_expr; opt_clean -purge; techmap; opt_expr; opt_clean -purge; "
                "aigmap; opt_clean -purge; write_aiger -symbols out.aig"
            )

        rem = deadline - time.monotonic()
        if rem <= 0.3:
            if diag is not None:
                diag["stage"] = "stage2-yosys"
                diag["error"] = "timeout"
            return None
        ok2 = _run_yosys_stage2(
            f"read_json stage1.json; setattr -set keep 1 {keep_cmds}; expose {keep_cmds}; {lower_passes}",
            root,
            rem,
            cancel_event=cancel_event,
            diag=diag,
        )
        if ok2 and (root / "out.aig").is_file():
            try:
                aig_bytes = (root / "out.aig").read_bytes()
                raw_nl = parse_aiger(str(root / "out.aig"))
                extracted = _extract_exposed_cut_netlist(
                    raw_nl, orig_out_names, set(safe_req) if keep_wires is not None else None
                )
                if extracted is not None:
                    store_cached_aig("cut_aig", cache_payload, aig_bytes, {"top": top, "sig_key": sig_key})
                    return extracted
            except (OSError, ValueError) as exc:
                if diag is not None:
                    diag["stage"] = "stage2-parse"
                    diag["error"] = str(exc)
                return None
    return None


def elaborate_word_frontier_gates(
    cand_verilog: str,
    timeout: float,
    *,
    top: str = "top",
    min_width: int = 4,
    keep_wires: list[str] | None = None,
    cancel_event=None,
    diag: dict | None = None,
) -> dict | None:
    """Two-stage wire elaboration without `opt_expr` bypassing kept boundaries."""
    if timeout <= 0.5 or (cancel_event is not None and cancel_event.is_set()):
        return None
    started = time.monotonic()
    deadline = started + timeout
    with tempfile.TemporaryDirectory(prefix="netx-wfront-elab-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        write_yosys_maps(root)
        rem = deadline - time.monotonic()
        stage1 = _elaborate_sanitized_stage1(
            root, top, rem, keep_src=False, cancel_event=cancel_event, diag=diag,
        )
        if stage1 is None:
            return None
        _chosen_flag, wmod, _stage1_path = stage1

        multi_names: list[str] = []
        if keep_wires:
            multi_names = [nm for nm in dict.fromkeys(keep_wires) if _SAFE_WIRE_SEL_RE.fullmatch(nm)]
        else:
            ports = set(wmod.get("ports", {}))
            multi_names = [
                nm for nm, info in wmod.get("netnames", {}).items()
                if not info.get("hide_name")
                and not nm.startswith("$")
                and nm not in ports
                and min_width <= len(info.get("bits", [])) <= 512
            ]
            if len(multi_names) < 2:
                return None

        rem = deadline - time.monotonic()
        if rem <= 0.5:
            if diag is not None:
                diag["stage"] = "stage2-yosys"
                diag["error"] = "timeout"
            return None
        safe_names = [nm for nm in multi_names if _SAFE_WIRE_SEL_RE.fullmatch(nm)]
        if not safe_names or (not keep_wires and len(safe_names) < 2):
            return None
        keep_cmds = " ".join(f"w:{nm}" for nm in safe_names)
        ok2 = _run_yosys_stage2(
            f"read_json stage1.json; setattr -set keep 1 {keep_cmds}; "
            "wreduce; peepopt; opt_muxtree; opt_reduce; techmap -autoproc -map power.v; "
            "techmap -map shr_bmux.v; alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; "
            "techmap -map fast_alu.v; techmap; aigmap; opt_merge; opt_clean -purge; "
            "setattr -unset src; write_json -compat-int out.json",
            root,
            rem,
            cancel_event=cancel_event,
            diag=diag,
        )
        if ok2 and (root / "out.json").is_file():
            try:
                return json.loads((root / "out.json").read_bytes()).get("modules", {}).get(top)
            except (OSError, ValueError) as exc:
                if diag is not None:
                    diag["stage"] = "stage2-json"
                    diag["error"] = str(exc)
                return None
    return None


def elaborate_named_gates(
    cand_verilog: str,
    timeout: float,
    *,
    top: str = "top",
    keep_src: bool = True,
    cancel_event=None,
    diag: dict | None = None,
) -> dict | None:
    """Elaborate candidate RTL into single-bit primitive gates while preserving named wires & src lines."""
    if timeout <= 0.2 or (cancel_event is not None and cancel_event.is_set()):
        return None
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="netx-named-elab-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        write_yosys_maps(root)
        rem = deadline - time.monotonic()
        stage1 = _elaborate_sanitized_stage1(
            root, top, rem, keep_src=keep_src, cancel_event=cancel_event, diag=diag,
        )
        if stage1 is None:
            return None
        rem = deadline - time.monotonic()
        if rem <= 0.2:
            if diag is not None:
                diag["stage"] = "stage2-yosys"
                diag["error"] = "timeout"
            return None
        unset_src = "" if keep_src else "setattr -unset src; "
        ok2 = _run_yosys_stage2(
            "read_json stage1.json; setattr -set keep 1 w:* w:$* %d; "
            "wreduce; peepopt; opt_expr; opt_clean -purge; "
            "techmap -autoproc -map power.v; techmap -map shr_bmux.v; "
            "opt_expr; opt_clean -purge; alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; "
            "techmap -map fast_alu.v; opt_expr; opt_clean -purge; techmap; opt_expr; opt_clean -purge; "
            f"aigmap; opt_clean -purge; {unset_src}write_json -compat-int named.json",
            root,
            rem,
            cancel_event=cancel_event,
            diag=diag,
        )
        if ok2 and (root / "named.json").is_file():
            try:
                return json.loads((root / "named.json").read_bytes()).get("modules", {}).get(top)
            except (OSError, ValueError) as exc:
                if diag is not None:
                    diag["stage"] = "stage2-json"
                    diag["error"] = str(exc)
                return None
    return None


def elaborate_word_json(
    cand_verilog: str,
    timeout: float,
    *,
    top: str = "top",
    keep_wires: list[str] | None = None,
    cancel_event=None,
    diag: dict | None = None,
) -> dict | None:
    """Fast word-level Yosys JSON elaboration (no techmap/aigmap) for PolynomialRTL cut checks."""
    if timeout <= 0.2 or (cancel_event is not None and cancel_event.is_set()):
        return None
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="netx-word-cut-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        rem = deadline - time.monotonic()
        stage1 = _elaborate_sanitized_stage1(
            root, top, rem, keep_src=False, cancel_event=cancel_event, diag=diag,
        )
        if stage1 is None:
            return None
        rem = deadline - time.monotonic()
        if rem <= 0.15:
            if diag is not None:
                diag["stage"] = "stage2-yosys"
                diag["error"] = "timeout"
            return None
        keep_cmds = ""
        if keep_wires:
            safe_wires = [w for w in dict.fromkeys(keep_wires) if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", str(w))]
            if safe_wires:
                keep_cmds = "".join(f"setattr -set keep 1 w:{w}; " for w in safe_wires)
        # Do NOT pass `-purge` to `opt_clean`: `-purge` drops aliased public wire names
        # (e.g. `assign out1 = wide_sum;`), breaking PolynomialRTL lookup on cut signals.
        ok2 = _run_yosys_stage2(
            f"read_json stage1.json; {keep_cmds}opt_expr; opt_clean; write_json word.json",
            root,
            rem,
            cancel_event=cancel_event,
            diag=diag,
        )
        if ok2 and (root / "word.json").is_file():
            try:
                return json.loads((root / "word.json").read_bytes()).get("modules", {}).get(top)
            except (OSError, ValueError) as exc:
                if diag is not None:
                    diag["stage"] = "stage2-json"
                    diag["error"] = str(exc)
                return None
    return None
