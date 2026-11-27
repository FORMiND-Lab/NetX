"""White-box timeout telemetry for LLM-guided combinational verification.

Directly synthesizes:
- Becker, Müller & Summers (TACAS'19): bottleneck classification + lifting IDs to RTL names/lines
- Mishchenko et al. (ICCAD'06) & Chen et al. (2025): cross-AIG sim-equivalence cut frontier + XOR density
- Heule et al. (HVC'12): eval_var(x)*eval_var(~x) BCP lookahead vs local CDCL conflict density
- Semenov et al. (2022): internal signal balance p_v ~ 0.5 for balanced cut/split selection

Strictly bounded (default <= 3.0s) and purely diagnostic — NEVER admits equivalence.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import numpy as np

from netx.circuit.aiger import parse_aiger
from netx.circuit.netlist import Gate, Netlist, Word
from netx.circuit.sim import pack_word_values, simulate
from .cache import load_cached_orig_telemetry, store_cached_orig_telemetry
from .cec import YOSYS, _abc_cec, _to_aig, netlist_to_verilog
from .kernel import compile_native_circuit, generate_multi_density_patterns


_ORIG_TEL_MEM_CACHE: dict[tuple, tuple] = {}
_DECL_BUS_RE = re.compile(r"\bwire\s+(?:signed\s+)?\[(\d+):(\d+)\]\s+([A-Za-z_]\w*)")
_SAFE_WIRE_SEL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$.]*(?:\[\d+\][A-Za-z0-9_$.]*)*$")
_CUT_AIG_CACHE_VER = "cut-aig-v2"


def _sim_netlist_fast(nl: Netlist, in_vals: dict[str, list[int]], n_lanes: int, extra_pos=()) -> dict[int, np.ndarray]:
    """Evaluate `nl` using compacted C++ NativeCircuit when available, else Python `simulate`."""
    nat = compile_native_circuit(nl)
    if nat is not None and not extra_pos:
        nc, live = nat
        pis_nl = [b for w in nl.in_words for b in w.bits]
        pi_vals: dict[int, np.ndarray] = {}
        for w in nl.in_words:
            pi_vals.update(pack_word_values(w, in_vals[w.name], n_lanes))
        if pis_nl:
            mat = np.ascontiguousarray(np.vstack([pi_vals[b] for b in pis_nl]), dtype=np.uint64)
        else:
            mat = np.zeros((0, n_lanes), dtype=np.uint64)
        res = nc.eval_numpy_2state([live[b] for b in pis_nl], mat)
        return {nid: res[cid] for nid, cid in live.items()}
    pi_vals = {}
    for w in nl.in_words:
        pi_vals.update(pack_word_values(w, in_vals[w.name], n_lanes))
    if extra_pos:
        nl = Netlist(nl.name, nl.n_nets, nl.net_names, nl.gates, nl.pis,
                     list(dict.fromkeys(list(nl.pos) + list(extra_pos))),
                     nl.in_words, nl.out_words, nl.const0, nl.const1)
    return simulate(nl, pi_vals, n_lanes)


def _orig_depths_array(nl: Netlist) -> np.ndarray:
    depths = np.zeros(nl.n_nets, dtype=np.int32)
    for g in nl.topo_gates():
        d = 0
        for i in g.ins:
            di = int(depths[i])
            if di > d:
                d = di
        depths[g.out] = d + 1
    return depths


def _get_orig_telemetry_bundle(
    orig: Netlist,
    *,
    orig_source_sha: str | None = None,
    legal: dict[str, list[int]] | None = None,
    n_patterns: int = 192,
    seed: int = 31415,
) -> tuple[np.ndarray, np.ndarray, int, list[dict[str, int]], dict[bytes, tuple[int, bool]]]:
    """Return cached `(depths_arr, sim_mat, n_pat, pats, orig_sig)` for `orig`."""
    legal_norm = tuple(sorted((k, tuple(v)) for k, v in (legal or {}).items()))
    fp = orig_source_sha or f"{orig.name}:{orig.n_nets}:{len(orig.gates)}:{len(orig.pis)}:{len(orig.pos)}"
    mem_key = (fp, orig.n_nets, len(orig.gates), n_patterns, seed, legal_norm)
    cached = _ORIG_TEL_MEM_CACHE.get(mem_key)
    if cached is not None:
        return cached

    pats = generate_multi_density_patterns(orig.in_words, legal=legal, n_random=n_patterns, seed=seed)
    n_pat = len(pats)
    n_lanes = (n_pat + 63) // 64
    tail_mask = np.uint64((1 << (n_pat % 64)) - 1) if (n_pat % 64) else np.uint64(0xFFFFFFFFFFFFFFFF)

    disk = load_cached_orig_telemetry(orig_source_sha, n_patterns, seed, legal) if orig_source_sha else None
    if disk is not None and disk[0].shape[0] == orig.n_nets and disk[1].shape == (orig.n_nets, n_lanes) and disk[2] == n_pat:
        depths_arr, sim_mat, _ = disk
    else:
        depths_arr = _orig_depths_array(orig)
        in_vals = {w.name: [p[w.name] for p in pats] for w in orig.in_words}
        v_orig = _sim_netlist_fast(orig, in_vals, n_lanes)
        sim_mat = np.zeros((orig.n_nets, n_lanes), dtype=np.uint64)
        for nid, arr in v_orig.items():
            if 0 <= nid < orig.n_nets:
                sim_mat[nid] = arr
        sim_mat[:, -1] &= tail_mask
        if orig_source_sha:
            store_cached_orig_telemetry(orig_source_sha, n_patterns, seed, legal, depths_arr, sim_mat, n_pat)

    # Build fast signature lookup table over all active original nets, inserting genuine
    # internal (non-PI, non-PO, non-const) gate outputs FIRST so internal matches are
    # never shadowed by PI/PO/constant aliases.
    orig_sig: dict[bytes, tuple[int, bool]] = {}
    all1 = np.uint64(0xFFFFFFFFFFFFFFFF)
    orig_excl = set(orig.pis) | set(orig.pos) | {
        c for c in (orig.const0, orig.const1) if c is not None
    }
    internal_nids = [g.out for g in orig.gates if g.out not in orig_excl]
    boundary_nids = sorted(orig_excl)
    for nid in internal_nids + boundary_nids:
        a = sim_mat[nid]
        pos_key = a.tobytes()
        if pos_key not in orig_sig:
            orig_sig[pos_key] = (nid, False)
        neg = a ^ all1
        neg[-1] &= tail_mask
        neg_key = neg.tobytes()
        if neg_key not in orig_sig:
            orig_sig[neg_key] = (nid, True)

    bundle = (depths_arr, sim_mat, n_pat, pats, orig_sig)
    if len(_ORIG_TEL_MEM_CACHE) >= 8:
        _ORIG_TEL_MEM_CACHE.pop(next(iter(_ORIG_TEL_MEM_CACHE)))
    _ORIG_TEL_MEM_CACHE[mem_key] = bundle
    return bundle


def _run_yosys_cancellable(
    cmd: list[str], cwd: Path, timeout: float, cancel_event=None
) -> tuple[int, str, str] | None:
    if cancel_event is None:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    if cancel_event.is_set() or timeout <= 0:
        return None
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        while proc.poll() is None:
            if cancel_event.is_set():
                proc.kill()
                proc.communicate()
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                proc.kill()
                proc.communicate()
                return None
            try:
                out, err = proc.communicate(timeout=min(0.05, rem))
                return proc.returncode, out, err
            except subprocess.TimeoutExpired:
                continue
        out, err = proc.communicate()
        return proc.returncode, out, err
    except Exception:
        proc.kill()
        proc.communicate()
        raise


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
) -> tuple[Netlist, dict[str, dict], dict[int, int]] | None:
    """Fast binary-AIGER named-wire elaboration via targeted Yosys `expose` + `FAST_ALU_MAP`.

    Avoids serializing/parsing hundreds of megabytes of ASCII JSON and avoids locking
    non-cut wires with `(* keep *)`. Caches the compact binary `.aig` on disk under
    `NETX_VERIFY_CACHE_DIR/cut_aig/` so repeated cut iterations reuse it in <1s.
    """
    if timeout <= 0.3 or (cancel_event is not None and cancel_event.is_set()):
        return None
    if not orig_out_names or not re.fullmatch(r"[A-Za-z_$][\w$]*", top):
        return None
    from .power import CONSTANT_POWER_MAP
    from .rtl_text import CONSTANT_SHR_BMUX_MAP, FAST_ALU_MAP

    started = time.monotonic()
    deadline = started + timeout

    safe_req: list[str] = []
    if keep_wires is not None:
        safe_req = [nm for nm in dict.fromkeys(keep_wires) if _SAFE_WIRE_SEL_RE.fullmatch(nm)]
        if len(safe_req) != len(dict.fromkeys(keep_wires)) or not safe_req:
            return None

    cache_dir = os.environ.get("NETX_VERIFY_CACHE_DIR")
    cache_file: Path | None = None
    if cache_dir:
        sig_key = ",".join(sorted(safe_req)) if keep_wires is not None else f"AUTO:{min_width}"
        ckey = hashlib.sha256(
            f"{_CUT_AIG_CACHE_VER}:{top}:{int(preserve_boundary)}:{sig_key}:".encode()
            + cand_verilog.encode()
        ).hexdigest()
        cache_file = Path(cache_dir) / "cut_aig" / f"{ckey}.aig"
        if cache_file.is_file():
            try:
                raw_nl = parse_aiger(str(cache_file))
                res = _extract_exposed_cut_netlist(
                    raw_nl, orig_out_names, set(safe_req) if keep_wires is not None else None
                )
                if res is not None:
                    return res
            except (OSError, ValueError):
                pass

    with tempfile.TemporaryDirectory(prefix="netx-cut-aig-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        (root / "power.v").write_text(CONSTANT_POWER_MAP)
        (root / "shr_bmux.v").write_text(CONSTANT_SHR_BMUX_MAP)
        (root / "fast_alu.v").write_text(FAST_ALU_MAP)

        chosen_flag = None
        target_names: list[str] = list(safe_req)
        if keep_wires is None:
            for flag in ("-sv -icells", "-icells"):
                rem = deadline - time.monotonic()
                if rem <= 0.3:
                    return None
                try:
                    res1 = _run_yosys_cancellable(
                        [YOSYS, "-Q", "-q", "-p",
                         f"read_verilog {flag} candidate.v; hierarchy -check -top {top}; "
                         "proc -norom; flatten -noscopeinfo; setattr -unset src; write_json w.json"],
                        root, min(rem, 15.0), cancel_event=cancel_event,
                    )
                except (OSError, ValueError, subprocess.SubprocessError):
                    break
                if res1 is None:
                    return None
                rc1, out1, err1 = res1
                if rc1 == 0 and (root / "w.json").is_file():
                    wmod = json.loads((root / "w.json").read_bytes()).get("modules", {}).get(top)
                    if wmod is not None:
                        ports = set(wmod.get("ports", {}))
                        target_names = [
                            nm for nm, info in wmod.get("netnames", {}).items()
                            if not info.get("hide_name")
                            and not nm.startswith("$")
                            and nm not in ports
                            and min_width <= len(info.get("bits", [])) <= 512
                            and _SAFE_WIRE_SEL_RE.fullmatch(nm)
                        ]
                        chosen_flag = flag
                        break
                if "syntax error" not in (err1 + out1) and "unexpected TOK_" not in (err1 + out1):
                    break
            if chosen_flag is None or len(target_names) < 2:
                return None

        if not target_names:
            return None
        keep_cmds = " ".join(f"w:{nm}" for nm in target_names)
        if preserve_boundary:
            lower_passes = (
                "wreduce; peepopt; opt_muxtree; opt_reduce; opt_clean -purge; "
                "techmap -autoproc -map power.v; techmap -map shr_bmux.v; opt_clean -purge; "
                "alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; techmap; opt_merge; opt_clean -purge; "
                "aigmap; opt_clean -purge; write_aiger -symbols out.aig"
            )
        else:
            lower_passes = (
                "wreduce; peepopt; opt_expr; opt_clean -purge; "
                "techmap -autoproc -map power.v; techmap -map shr_bmux.v; "
                "opt_expr; opt_clean -purge; alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; "
                "opt_expr; opt_clean -purge; techmap; opt_expr; opt_clean -purge; "
                "aigmap; opt_clean -purge; write_aiger -symbols out.aig"
            )
        flags_to_try = ("-sv -icells", "-icells") if keep_wires is not None else (chosen_flag,)
        for flag in flags_to_try:
            rem = deadline - time.monotonic()
            if rem <= 0.3:
                return None
            cmd2 = (
                f"read_verilog {flag} candidate.v; hierarchy -check -top {top}; proc -norom; flatten -noscopeinfo; "
                f"setattr -set keep 1 {keep_cmds}; expose {keep_cmds}; {lower_passes}"
            )
            try:
                res2 = _run_yosys_cancellable([YOSYS, "-Q", "-q", "-p", cmd2], root, rem, cancel_event=cancel_event)
            except (OSError, ValueError, subprocess.SubprocessError):
                break
            if res2 is None:
                return None
            rc2, out2, err2 = res2
            if rc2 == 0 and (root / "out.aig").is_file():
                try:
                    aig_bytes = (root / "out.aig").read_bytes()
                    raw_nl = parse_aiger(str(root / "out.aig"))
                    extracted = _extract_exposed_cut_netlist(
                        raw_nl, orig_out_names, set(safe_req) if keep_wires is not None else None
                    )
                    if extracted is not None:
                        if cache_file is not None:
                            try:
                                cache_file.parent.mkdir(parents=True, exist_ok=True)
                                tmp = cache_file.with_suffix(f".tmp.{os.getpid()}")
                                tmp.write_bytes(aig_bytes)
                                tmp.replace(cache_file)
                            except OSError:
                                pass
                        return extracted
                except (OSError, ValueError):
                    return None
            if "syntax error" not in (err2 + out2) and "unexpected TOK_" not in (err2 + out2):
                break
    return None


def elaborate_word_frontier_gates(
    cand_verilog: str,
    timeout: float,
    *,
    top: str = "top",
    min_width: int = 4,
    keep_wires: list[str] | None = None,
    cancel_event=None,
) -> dict | None:
    """Two-pass wire elaboration without opt_expr bypassing kept boundaries.

    If `keep_wires` is provided, keeps those explicit internal wire names (any width).
    Otherwise Pass 1 discovers non-hidden, non-port internal multi-bit wires (`width >= min_width`).
    Pass 2 sets `(* keep = 1 *)` on those wires and lowers to AIG gates via
    `wreduce; peepopt; opt_muxtree; opt_reduce; alumacc; fast_alu; techmap; aigmap; opt_merge; opt_clean`
    (deliberately omitting `opt_expr`, which folds past kept wire boundaries).
    """
    if timeout <= 0.5 or (cancel_event is not None and cancel_event.is_set()):
        return None
    from .power import CONSTANT_POWER_MAP
    from .rtl_text import CONSTANT_SHR_BMUX_MAP, FAST_ALU_MAP
    started = time.monotonic()
    deadline = started + timeout
    with tempfile.TemporaryDirectory(prefix="netx-wfront-elab-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        (root / "power.v").write_text(CONSTANT_POWER_MAP)
        (root / "shr_bmux.v").write_text(CONSTANT_SHR_BMUX_MAP)
        (root / "fast_alu.v").write_text(FAST_ALU_MAP)
        chosen_flag = None
        multi_names: list[str] = []
        if keep_wires:
            multi_names = [nm for nm in dict.fromkeys(keep_wires) if _SAFE_WIRE_SEL_RE.fullmatch(nm)]
            chosen_flag = "-sv -icells"
        else:
            for flag in ("-sv -icells", "-icells"):
                rem = deadline - time.monotonic()
                if rem <= 0.3:
                    return None
                try:
                    res = _run_yosys_cancellable(
                        [YOSYS, "-Q", "-q", "-p",
                         f"read_verilog {flag} candidate.v; hierarchy -check -top {top}; proc -norom; flatten -noscopeinfo; setattr -unset src; write_json w.json"],
                        root, min(rem, 15.0), cancel_event=cancel_event,
                    )
                except (OSError, ValueError, subprocess.SubprocessError):
                    break
                if res is None:
                    return None
                rc, out, err = res
                if rc == 0 and (root / "w.json").is_file():
                    wmod = json.loads((root / "w.json").read_bytes()).get("modules", {}).get(top)
                    if wmod is not None:
                        ports = set(wmod.get("ports", {}))
                        multi_names = [
                            nm for nm, info in wmod.get("netnames", {}).items()
                            if not info.get("hide_name")
                            and not nm.startswith("$")
                            and nm not in ports
                            and min_width <= len(info.get("bits", [])) <= 512
                        ]
                        chosen_flag = flag
                        break
                if "syntax error" not in (err + out) and "unexpected TOK_" not in (err + out):
                    break
            if chosen_flag is None or len(multi_names) < 2:
                return None
        rem = deadline - time.monotonic()
        if rem <= 0.5:
            return None
        safe_names = [nm for nm in multi_names if _SAFE_WIRE_SEL_RE.fullmatch(nm)]
        if not safe_names or (not keep_wires and len(safe_names) < 2):
            return None
        keep_cmds = " ".join(f"w:{nm}" for nm in safe_names)
        flags_to_try = ("-sv -icells", "-icells") if keep_wires else (chosen_flag,)
        for flag in flags_to_try:
            rem = deadline - time.monotonic()
            if rem <= 0.5:
                return None
            cmd2 = (
                f"read_verilog {flag} candidate.v; hierarchy -check -top {top}; proc -norom; flatten -noscopeinfo; "
                f"setattr -set keep 1 {keep_cmds}; "
                "wreduce; peepopt; opt_muxtree; opt_reduce; techmap -autoproc -map power.v; "
                "techmap -map shr_bmux.v; alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; techmap; "
                "aigmap; opt_merge; opt_clean -purge; setattr -unset src; write_json -compat-int out.json"
            )
            try:
                res2 = _run_yosys_cancellable([YOSYS, "-Q", "-q", "-p", cmd2], root, rem, cancel_event=cancel_event)
            except (OSError, ValueError, subprocess.SubprocessError):
                break
            if res2 is None:
                return None
            rc2, out2, err2 = res2
            if rc2 == 0 and (root / "out.json").is_file():
                data = json.loads((root / "out.json").read_bytes())
                return data.get("modules", {}).get(top)
            if "syntax error" not in (err2 + out2) and "unexpected TOK_" not in (err2 + out2):
                break
    return None


def elaborate_named_gates(cand_verilog: str, timeout: float, *, top: str = "top", keep_src: bool = True) -> dict | None:
    """Elaborate candidate RTL into single-bit primitive gates while preserving named wires & src lines."""
    if timeout <= 0.2:
        return None
    from .power import CONSTANT_POWER_MAP
    from .rtl_text import CONSTANT_SHR_BMUX_MAP, FAST_ALU_MAP
    with tempfile.TemporaryDirectory(prefix="netx-named-elab-") as td:
        root = Path(td)
        (root / "candidate.v").write_text(cand_verilog)
        (root / "power.v").write_text(CONSTANT_POWER_MAP)
        (root / "shr_bmux.v").write_text(CONSTANT_SHR_BMUX_MAP)
        (root / "fast_alu.v").write_text(FAST_ALU_MAP)
        unset_src = "" if keep_src else "setattr -unset src; "
        tail = (
            f"hierarchy -check -top {top}; proc -norom; flatten -noscopeinfo; "
            "setattr -set keep 1 w:* w:$* %d; "
            "wreduce; peepopt; opt_expr; opt_clean -purge; "
            "techmap -autoproc -map power.v; techmap -map shr_bmux.v; "
            "opt_expr; opt_clean -purge; alumacc t:$add t:$sub t:$neg t:$lt t:$le t:$gt t:$ge; techmap -map fast_alu.v; "
            "opt_expr; opt_clean -purge; techmap; opt_expr; opt_clean -purge; "
            f"aigmap; opt_clean -purge; {unset_src}write_json -compat-int named.json"
        )
        for flag in ("-sv -icells", "-icells"):
            try:
                r = subprocess.run(
                    [YOSYS, "-Q", "-q", "-p", f"read_verilog {flag} candidate.v; {tail}"],
                    cwd=root, capture_output=True, text=True, timeout=timeout,
                )
                if r.returncode == 0 and (root / "named.json").is_file():
                    data = json.loads((root / "named.json").read_bytes())
                    mod = data.get("modules", {}).get(top)
                    if mod is not None:
                        return mod
                if "syntax error" not in (r.stderr + r.stdout) and "unexpected TOK_" not in (r.stderr + r.stdout):
                    break
            except (OSError, ValueError, subprocess.SubprocessError):
                break
    return None


def _yosys_mod_to_netlist(mod: dict) -> tuple[Netlist, dict[str, dict]] | None:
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
            ns = nl.new_net(); nl.add_gate("not", ns, (s,))
            t0 = nl.new_net(); nl.add_gate("and", t0, (a, ns))
            t1 = nl.new_net(); nl.add_gate("and", t1, (b, s))
            if out_n not in pi_set and out_n not in driven:
                nl.add_gate("or" if ctype == "$_MUX_" else "nor", out_n, (t0, t1))
                driven.add(out_n)
        else:
            return None

    # Extract user-visible internal wires with source line numbers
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
    except Exception:
        return None
    return nl, named_wires


def _node_depths(nl: Netlist) -> dict[int, int]:
    depth = {b: 0 for b in nl.pis}
    for c in (nl.const0, nl.const1):
        if c is not None:
            depth[c] = 0
    for g in nl.topo_gates():
        depth[g.out] = 1 + max((depth.get(i, 0) for i in g.ins), default=0)
    return depth


def cross_aig_cut_frontier(
    orig: Netlist,
    cand_verilog: str,
    timeout: float = 2.0,
    *,
    legal: dict[str, list[int]] | None = None,
    n_patterns: int = 192,
    cand_lowered: Netlist | None = None,
    orig_source_sha: str | None = None,
) -> dict:
    """Compute cross-AIG simulation-equivalence frontier between original and candidate wires.

    Uses persistent/in-memory cached original simulation signatures & node depths so
    large netlists (400k+ gates) incur minimal telemetry overhead. If named elaboration
    exceeds budget on a huge candidate, falls back cleanly to lowered cross-AIG frontier
    matching on `cand_lowered` plus declared multi-bit bus names.
    """
    started = time.monotonic()
    deadline = started + timeout

    orig_depths_arr, _orig_sim_mat, n_pat, pats, orig_sig = _get_orig_telemetry_bundle(
        orig, orig_source_sha=orig_source_sha, legal=legal, n_patterns=n_patterns, seed=31415,
    )
    n_lanes = (n_pat + 63) // 64
    in_vals = {w.name: [p[w.name] for p in pats] for w in orig.in_words}
    tail_mask = np.uint64((1 << (n_pat % 64)) - 1) if (n_pat % 64) else np.uint64(0xFFFFFFFFFFFFFFFF)
    max_orig_depth = int(orig_depths_arr.max()) if orig_depths_arr.size else 1
    max_orig_depth = max(1, max_orig_depth)
    orig_pi_set = set(orig.pis)

    elab_budget = min(max(0.2, (deadline - time.monotonic()) * 0.65), 4.0)
    skip_named_elab = cand_lowered is not None and len(cand_lowered.gates) > 250000
    mod = None if skip_named_elab else elaborate_named_gates(cand_verilog, elab_budget)
    parsed = _yosys_mod_to_netlist(mod) if mod is not None else None

    if parsed is None or not parsed[1] or time.monotonic() >= deadline:
        # Large-netlist fallback: match genuine internal (non-PI, non-PO, non-const) gates
        # of `cand_lowered` directly against cached `orig_sig`!
        if cand_lowered is None:
            return {"available": False, "reason": "named elaboration unavailable"}
        v_cand_low = _sim_netlist_fast(cand_lowered, in_vals, n_lanes)
        all1 = np.uint64(0xFFFFFFFFFFFFFFFF)
        zero_vec = np.zeros(n_lanes, dtype=np.uint64)
        ones_vec = np.full(n_lanes, all1, dtype=np.uint64)
        ones_vec[-1] &= tail_mask
        triv_sigs: set[bytes] = {zero_vec.tobytes(), ones_vec.tobytes()}
        for pi_b in orig.pis:
            if 0 <= pi_b < _orig_sim_mat.shape[0]:
                pa = _orig_sim_mat[pi_b]
                triv_sigs.add(pa.tobytes())
                pna = pa ^ all1
                pna[-1] &= tail_mask
                triv_sigs.add(pna.tobytes())

        cand_excl = set(cand_lowered.pis) | set(cand_lowered.pos) | {
            c for c in (cand_lowered.const0, cand_lowered.const1) if c is not None
        }
        orig_excl = set(orig.pis) | set(orig.pos) | {
            c for c in (orig.const0, orig.const1) if c is not None
        }
        cand_internal_nids = [g.out for g in cand_lowered.gates if g.out not in cand_excl]
        orig_internal_nids = {g.out for g in orig.gates if g.out not in orig_excl}
        total_cand_internal = len(cand_internal_nids)
        total_orig_internal = len(orig_internal_nids)

        matched_internal = 0
        unique_orig_matched: set[int] = set()
        depth_hits: list[int] = []
        sample_orig_nets: list[str] = []
        for cid in cand_internal_nids:
            arr = v_cand_low.get(cid)
            if arr is None:
                continue
            a = arr.copy()
            a[-1] &= tail_mask
            key = a.tobytes()
            if key in triv_sigs:
                continue
            m = orig_sig.get(key)
            if m is not None:
                onid, inv = m
                if onid not in orig_excl:
                    matched_internal += 1
                    unique_orig_matched.add(onid)
                    d = int(orig_depths_arr[onid]) if 0 <= onid < len(orig_depths_arr) else 0
                    depth_hits.append(d)
                    if len(sample_orig_nets) < 12:
                        oname = orig.net_names.get(onid, f"netx_n{onid}")
                        sample_orig_nets.append(f"~{oname}" if inv else oname)

        decl_buses = [
            {"signal": nm, "width": abs(int(hi) - int(lo)) + 1, "verified_wire_match": False}
            for hi, lo, nm in _DECL_BUS_RE.findall(cand_verilog)
            if abs(int(hi) - int(lo)) + 1 >= 4
        ]
        cand_match_ratio = round(matched_internal / total_cand_internal, 4) if total_cand_internal else 0.0
        orig_match_ratio = round(len(unique_orig_matched) / total_orig_internal, 4) if total_orig_internal else 0.0
        max_hit_d = max(depth_hits, default=0)
        med_depth_ratio = round(float(np.median(depth_hits)) / max_orig_depth, 3) if depth_hits else 0.0
        p90_depth_ratio = round(float(np.percentile(depth_hits, 90)) / max_orig_depth, 3) if depth_hits else 0.0
        return {
            "available": True,
            "mode": "lowered-aig-frontier-fallback",
            "matched_internal_nets": matched_internal,
            "total_cand_internal_nets": total_cand_internal,
            "matched_internal_ratio": cand_match_ratio,
            "unique_matched_orig_internal_nets": len(unique_orig_matched),
            "total_orig_internal_nets": total_orig_internal,
            "orig_internal_match_ratio": orig_match_ratio,
            "matched_wire_ratio": cand_match_ratio,
            "max_matched_orig_depth": max_hit_d,
            "max_orig_depth": max_orig_depth,
            "median_matched_orig_depth_ratio": med_depth_ratio,
            "p90_matched_orig_depth_ratio": p90_depth_ratio,
            "declared_multi_bit_buses": decl_buses[:8],
            "suggested_cut_frontier": [],
            "sample_matched_orig_nets": sample_orig_nets,
            "seconds": round(time.monotonic() - started, 4),
        }

    cand_nl, named_wires = parsed
    all_named_bits = [b for info in named_wires.values() for b in info["bits"]]
    v_cand = _sim_netlist_fast(cand_nl, in_vals, n_lanes, all_named_bits)
    cand_depths = _node_depths(cand_nl)

    matched = []
    diverged = []
    cand_pi_set = set(cand_nl.pis)
    for wname, info in named_wires.items():
        bits = info["bits"]
        if all(b in cand_pi_set or b in (cand_nl.const0, cand_nl.const1) for b in bits):
            continue
        hits = 0
        orig_refs = []
        bal_sum = 0.0
        o_depth_max = 0
        non_pi_hits = 0
        for b in bits:
            if b not in v_cand:
                orig_refs.append(None)
                continue
            a = v_cand[b].copy()
            a[-1] &= tail_mask
            ones = sum(int(x).bit_count() for x in a)
            p1 = ones / max(1, n_pat)
            bal_sum += 1.0 - 2.0 * abs(p1 - 0.5)
            m = orig_sig.get(a.tobytes())
            if m is not None:
                hits += 1
                onid, inv = m
                if onid not in orig_pi_set:
                    non_pi_hits += 1
                d_o = int(orig_depths_arr[onid]) if 0 <= onid < len(orig_depths_arr) else 0
                o_depth_max = max(o_depth_max, d_o)
                oname = orig.net_names.get(onid, f"netx_n{onid}")
                orig_refs.append(f"~{oname}" if inv else oname)
            else:
                orig_refs.append(None)
        avg_bal = bal_sum / len(bits)
        c_depth = max((cand_depths.get(b, 0) for b in bits), default=0)
        entry = {
            "signal": wname,
            "width": len(bits),
            "line": info["line"],
            "matched_bits": hits,
            "match_ratio": round(hits / len(bits), 3),
            "balance": round(avg_bal, 3),
            "cand_depth": c_depth,
            "orig_depth": o_depth_max,
        }
        if hits * 4 >= len(bits) * 3 and non_pi_hits > 0:
            depth_frac = o_depth_max / max_orig_depth
            mid_score = 1.0 - abs(depth_frac - 0.5)
            match_bonus = (hits / len(bits)) * 0.2
            entry["leverage_score"] = round(avg_bal * 0.35 + mid_score * 0.35 + min(1.0, math.log2(len(bits) + 1) / 8.0) * 0.1 + match_bonus, 3)
            if len(orig_refs) <= 64:
                entry["original_nets_preview"] = orig_refs[:8]
            matched.append(entry)
        elif hits < len(bits):
            diverged.append(entry)

    matched.sort(key=lambda r: (-r["leverage_score"], -r["width"], r["signal"]))
    diverged.sort(key=lambda r: (r["cand_depth"], r["line"] or 10**9, r["signal"]))
    total_non_trivial = len(matched) + len(diverged)
    return {
        "available": True,
        "mode": "named-wire-frontier",
        "candidate_named_wires": total_non_trivial,
        "fully_matched_wires": len(matched),
        "matched_wire_ratio": round(len(matched) / total_non_trivial, 3) if total_non_trivial else 0.0,
        "suggested_cut_frontier": matched[:8],
        "divergence_frontier": diverged[:8],
        "seconds": round(time.monotonic() - started, 4),
    }


def compute_xor_density_score(nl: Netlist, out_bits: list[int]) -> dict:
    """Compute Chen et al. (2025) Eq. 2 XOR-chain density score on the TFI cone of `out_bits`.

    Detects 2-input XOR/XNOR patterns in AND2/NOT AIGs (as well as explicit xor/xnor gates),
    groups maximal connected XOR blocks BS, and returns:
      score_xor = log2(sum_{b in BS} 2^|b|) / max(1, |PI_cone|)
    """
    _, cone = nl.fanin_cone(out_bits)
    sup_pis = nl.support_pis(out_bits)
    n_pi = max(1, len(sup_pis))
    if not cone:
        return {"pi_support": len(sup_pis), "cone_gates": 0, "xor_blocks": 0, "max_xor_block": 0, "score_xor": 0.0}

    drv = {g.out: g for g in cone}
    alias: dict[int, tuple[int, bool]] = {}
    for b in nl.pis:
        alias[b] = (b, False)
    for c in (nl.const0, nl.const1):
        if c is not None:
            alias[c] = (c, False)
    for g in cone:
        if g.kind in ("buf", "not"):
            r, ph = alias.get(g.ins[0], (g.ins[0], False))
            alias[g.out] = (r, ph ^ (g.kind == "not"))
        else:
            alias[g.out] = (g.out, False)

    def strip(b: int) -> tuple[int, bool]:
        return alias.get(b, (b, False))

    xor_nodes: dict[int, tuple[int, int]] = {}
    for g in cone:
        if g.kind in ("xor", "xnor") and len(g.ins) == 2:
            a, _ = strip(g.ins[0])
            b, _ = strip(g.ins[1])
            xor_nodes[g.out] = (a, b)
        elif g.kind == "and" and len(g.ins) == 2:
            l0, i0 = strip(g.ins[0])
            l1, i1 = strip(g.ins[1])
            if i0 and i1 and l0 in drv and l1 in drv and drv[l0].kind == "and" and drv[l1].kind == "and":
                if len(drv[l0].ins) == 2 and len(drv[l1].ins) == 2:
                    a0, ia0 = strip(drv[l0].ins[0]); a1, ia1 = strip(drv[l0].ins[1])
                    b0, ib0 = strip(drv[l1].ins[0]); b1, ib1 = strip(drv[l1].ins[1])
                    if {a0, a1} == {b0, b1} and a0 != a1:
                        m0 = {a0: ia0, a1: ia1}; m1 = {b0: ib0, b1: ib1}
                        if m0[a0] != m1[a0] and m0[a1] != m1[a1]:
                            xor_nodes[g.out] = (a0, a1)

    if not xor_nodes:
        return {"pi_support": len(sup_pis), "cone_gates": len(cone), "xor_blocks": 0, "max_xor_block": 0, "score_xor": 0.0}

    # Connected components among XOR nodes
    adj: dict[int, set[int]] = {n: set() for n in xor_nodes}
    for n, (a, b) in xor_nodes.items():
        if a in xor_nodes:
            adj[n].add(a); adj[a].add(n)
        if b in xor_nodes:
            adj[n].add(b); adj[b].add(n)
    seen = set()
    block_sizes = []
    for n in xor_nodes:
        if n in seen:
            continue
        stk = [n]; seen.add(n); sz = 0
        while stk:
            u = stk.pop(); sz += 1
            for nb in adj[u]:
                if nb not in seen:
                    seen.add(nb); stk.append(nb)
        block_sizes.append(sz)

    # Numerically stable log2(sum(2^|b|))
    max_b = max(block_sizes)
    log_sum = max_b + math.log2(sum(2.0 ** (sz - max_b) for sz in block_sizes))
    score = log_sum / n_pi
    return {
        "pi_support": len(sup_pis),
        "cone_gates": len(cone),
        "xor_gates": len(xor_nodes),
        "xor_blocks": len(block_sizes),
        "max_xor_block": max_b,
        "score_xor": round(score, 4),
    }


def _large_cone_influence_probe(
    orig: Netlist,
    o_po: Word,
    bit_idx: int,
    o_cone: list[Gate],
    c_cone_len: int,
    timeout: float,
) -> dict:
    """Fast Boolean-influence splitter probe for >25k-gate cones where CNF lookahead is too large."""
    started = time.monotonic()
    deadline = started + timeout
    o_bit = o_po.bits[bit_idx]
    sup_o = orig.support_pis([o_bit])
    active_pis: list[tuple[int, str]] = []
    for w in orig.in_words:
        for i, b in enumerate(w.bits):
            if b in sup_o:
                active_pis.append((b, f"{w.name}[{i}]" if w.width > 1 else w.name))
    if not active_pis:
        return {"available": False, "reason": "no active PI bits in cliff cone"}

    # Build minimal cone netlist and compile to compacted C++ NativeCircuit
    cone_nl = Netlist(
        "cliff_cone", orig.n_nets, orig.net_names, o_cone,
        list(orig.pis), [o_bit], orig.in_words, [Word("b", [o_bit], False)],
        orig.const0, orig.const1,
    )
    nat = compile_native_circuit(cone_nl)
    if nat is None:
        return {"available": False, "reason": "native simulator unavailable for large-cone influence probe"}
    nc, live = nat
    if o_bit not in live:
        return {"available": False, "reason": "cliff bit missing from cone"}

    rng = np.random.default_rng(2026)
    pis_all = [b for w in orig.in_words for b in w.bits]
    compact_pis = [live[b] for b in pis_all]
    pi_row_idx = {b: idx for idx, b in enumerate(pis_all)}
    # 1 uint64 lane = 64 random patterns per column; pack base + up to 64 single-bit-flipped variants!
    probe_pis = active_pis[:64]
    n_cols = 1 + len(probe_pis)
    base_col = rng.integers(0, np.uint64(0xFFFFFFFFFFFFFFFF), size=(len(pis_all), 1), dtype=np.uint64)
    mat = np.repeat(base_col, n_cols, axis=1)
    for j, (b, _) in enumerate(probe_pis, start=1):
        mat[pi_row_idx[b], j] ^= np.uint64(0xFFFFFFFFFFFFFFFF)
    if time.monotonic() >= deadline:
        return {"available": False, "reason": "influence probe deadline"}
    res = nc.eval_numpy_2state(compact_pis, np.ascontiguousarray(mat, dtype=np.uint64))
    out_row = res[live[o_bit]]
    base_out = int(out_row[0])
    scores = []
    for j, (_, label) in enumerate(probe_pis, start=1):
        flips = (base_out ^ int(out_row[j])).bit_count()
        scores.append({
            "signal": label,
            "toggle_count_64": flips,
            "influence": round(flips / 64.0, 4),
        })
    scores.sort(key=lambda r: (-r["toggle_count_64"], r["signal"]))
    return {
        "available": True,
        "probe_mode": "large-cone-boolean-influence",
        "cliff_signal": f"{o_po.name}[{bit_idx}]" if o_po.width > 1 else o_po.name,
        "cliff_cone_gates": len(o_cone) + c_cone_len,
        "active_pi_bits": len(active_pis),
        "top_lookahead_splitters": scores[:6],
        "seconds": round(time.monotonic() - started, 4),
    }


def _lookahead_split_probe(orig: Netlist, cand: Netlist, po_name: str, bit_idx: int, timeout: float = 1.0) -> dict:
    """Heule et al. (HVC'12) eval_var(x)*eval_var(~x) BCP lookahead + brief CDCL probe on cliff bit."""
    started = time.monotonic()
    deadline = started + timeout
    o_po = next(w for w in orig.out_words if w.name == po_name)
    c_po = next(w for w in cand.out_words if w.name == po_name)
    o_bit = o_po.bits[bit_idx]
    c_bit = c_po.bits[bit_idx]
    _, o_cone = orig.fanin_cone([o_bit])
    _, c_cone = cand.fanin_cone([c_bit])
    if len(o_cone) + len(c_cone) > 25000:
        return _large_cone_influence_probe(orig, o_po, bit_idx, o_cone, len(c_cone), max(0.2, deadline - time.monotonic()))

    try:
        from pysat.solvers import Cadical195
    except Exception:
        return {"available": False, "reason": "pysat Cadical195 unavailable"}

    var_of: dict[tuple[str, int], int] = {}
    clauses: list[list[int]] = []
    nxt = 1

    def get_v(tag: str, nid: int) -> int:
        nonlocal nxt
        k = (tag, nid)
        v = var_of.get(k)
        if v is None:
            v = nxt; nxt += 1; var_of[k] = v
        return v

    # Share PI variables across orig and cand
    pi_names: dict[int, str] = {}
    cand_in = {w.name: w for w in cand.in_words}
    sup_o = orig.support_pis([o_bit])
    sup_c = cand.support_pis([c_bit])
    active_pi_vars: list[tuple[int, str]] = []
    for w in orig.in_words:
        cw = cand_in[w.name]
        for i, (bo, bc) in enumerate(zip(w.bits, cw.bits)):
            if bo in sup_o or bc in sup_c:
                v = get_v("pi", bo)
                var_of[("orig", bo)] = v
                var_of[("cand", bc)] = v
                label = f"{w.name}[{i}]" if w.width > 1 else w.name
                pi_names[v] = label
                active_pi_vars.append((v, label))

    def encode_cone(nl: Netlist, cone: list[Gate], tag: str) -> None:
        if nl.const0 is not None:
            clauses.append([-get_v(tag, nl.const0)])
        if nl.const1 is not None:
            clauses.append([get_v(tag, nl.const1)])
        for g in cone:
            y = get_v(tag, g.out)
            xs = [get_v(tag, i) for i in g.ins]
            k = g.kind
            if k == "buf":
                clauses.extend([[-xs[0], y], [xs[0], -y]])
            elif k == "not":
                clauses.extend([[-xs[0], -y], [xs[0], y]])
            elif k in ("and", "nand"):
                lit_y = -y if k == "nand" else y
                clauses.append([-x for x in xs] + [lit_y])
                for x in xs:
                    clauses.append([x, -lit_y])
            elif k in ("or", "nor"):
                lit_y = -y if k == "nor" else y
                clauses.append(list(xs) + [-lit_y])
                for x in xs:
                    clauses.append([-x, lit_y])
            elif k in ("xor", "xnor") and len(xs) == 2:
                a, b = xs
                lit_y = -y if k == "xnor" else y
                clauses.extend([[-a, -b, -lit_y], [a, b, -lit_y], [a, -b, lit_y], [-a, b, lit_y]])

    encode_cone(orig, o_cone, "orig")
    encode_cone(cand, c_cone, "cand")
    yo = get_v("orig", o_bit)
    yc = get_v("cand", c_bit)
    # Assert miter output yo != yc
    clauses.extend([[yo, yc], [-yo, -yc]])

    scores = []
    sat_status = "unknown"
    with Cadical195(bootstrap_with=clauses) as solver:
        # Lookahead BCP probe on up to 64 active PI bits (Heule'12 Sec 5.3: eval_var(x)*eval_var(~x))
        for v, label in active_pi_vars[:64]:
            if time.monotonic() >= deadline:
                break
            ok_p, prop_p = solver.propagate(assumptions=[v])
            ok_n, prop_n = solver.propagate(assumptions=[-v])
            lp = len(prop_p) if ok_p else 0
            ln = len(prop_n) if ok_n else 0
            failed_lit = (not ok_p) or (not ok_n)
            scores.append({
                "signal": label,
                "eval_var_pos": lp,
                "eval_var_neg": ln,
                "eval_var_product": lp * ln,
                "failed_literal": failed_lit,
            })
        # Brief conflict-bounded CDCL probe (2000 conflicts)
        if time.monotonic() < deadline:
            solver.conf_budget(2000)
            res = solver.solve_limited(expect_interrupt=True)
            sat_status = "unsat" if res is False else "sat" if res is True else "conflict-budget-hit"

    scores.sort(key=lambda r: (-int(r["failed_literal"]), -r["eval_var_product"], -(r["eval_var_pos"] + r["eval_var_neg"])))
    return {
        "available": True,
        "cliff_signal": f"{po_name}[{bit_idx}]" if o_po.width > 1 else po_name,
        "cliff_cone_gates": len(o_cone) + len(c_cone),
        "active_pi_bits": len(active_pi_vars),
        "cdcl_2k_probe": sat_status,
        "top_lookahead_splitters": scores[:6],
        "seconds": round(time.monotonic() - started, 4),
    }


def bit_cliff_sweep(
    orig: Netlist,
    cand: Netlist,
    po_name: str,
    timeout: float = 1.2,
    *,
    orig_depths: np.ndarray | None = None,
) -> dict:
    """Fast strided output-bit probe to locate the exact bit index where proving stalls."""
    started = time.monotonic()
    deadline = started + timeout
    o_po = next(w for w in orig.out_words if w.name == po_name)
    c_po = next(w for w in cand.out_words if w.name == po_name)
    w = o_po.width
    if w <= 1:
        return {"po": po_name, "width": w, "cliff_bit": 0, "proved_sample_bits": [], "stalled_sample_bits": [0]}

    # Probe up to 6 evenly spaced bits ordered by ascending logic depth (O(1) using cached depths!)
    from . import sca
    cand_indices = sorted({0, w - 1, w // 4, w // 2, (3 * w) // 4, min(w - 1, 7), max(0, w - 8)})
    if orig_depths is not None:
        sample_indices = sorted(
            cand_indices,
            key=lambda idx: (int(orig_depths[o_po.bits[idx]]) if 0 <= o_po.bits[idx] < len(orig_depths) else 10**9, idx),
        )[:6]
    else:
        sample_indices = sorted(
            cand_indices,
            key=lambda idx: (len(orig.fanin_cone([o_po.bits[idx]])[1]), idx),
        )[:6]
    proved_bits = []
    stalled_bits = []
    with tempfile.TemporaryDirectory(prefix="netx-cliff-") as td:
        root = Path(td)
        for idx in sample_indices:
            left = deadline - time.monotonic()
            if left <= 0.12:
                break
            ob = Word("bit", [o_po.bits[idx]], False)
            cb = Word("bit", [c_po.bits[idx]], False)
            if len(orig.fanin_cone(ob.bits)[1]) > 180000:
                stalled_bits.append(idx)
                continue
            try:
                oa, ca = root / f"o{idx}.aig", root / f"c{idx}.aig"
                sca.write_named_aig(orig, orig.in_words, [ob], oa)
                sca.write_named_aig(cand, cand.in_words, [cb], ca)
                st, _ = _abc_cec(str(oa), str(ca), max(0.1, min(0.35, deadline - time.monotonic())))
                if st == "equiv":
                    proved_bits.append(idx)
                else:
                    stalled_bits.append(idx)
            except Exception:
                stalled_bits.append(idx)
    cliff = min(stalled_bits) if stalled_bits else (w - 1)
    return {
        "po": po_name,
        "width": w,
        "proved_sample_bits": proved_bits,
        "stalled_sample_bits": stalled_bits,
        "cliff_bit": cliff,
        "seconds": round(time.monotonic() - started, 4),
    }


def collect_timeout_telemetry(
    orig: Netlist,
    cand: Netlist,
    cand_verilog: str,
    unproved_outputs: list[str],
    timeout: float = 3.0,
    *,
    legal: dict[str, list[int]] | None = None,
    cut_dependency_graph: dict | None = None,
    sca_diagnostic: dict | None = None,
    orig_source_sha: str | None = None,
) -> dict:
    """Bounded white-box diagnostic bundle returned automatically on timeout/unknown."""
    started = time.monotonic()
    deadline = started + max(0.5, min(timeout, 6.0))
    report: dict = {
        "schema": "netx.timeout-telemetry.v1",
        "unproved_outputs": list(unproved_outputs[:16]),
        "unproved_output_count": len(unproved_outputs),
    }
    if cut_dependency_graph is not None:
        report["cut_dependency_graph"] = cut_dependency_graph
    if sca_diagnostic is not None:
        report["sca_diagnostic"] = sca_diagnostic

    # Warm or reuse cached original simulation & depth bundle once (milliseconds on repeat calls!)
    orig_depths_arr, _, _, _, _ = _get_orig_telemetry_bundle(
        orig, orig_source_sha=orig_source_sha, legal=legal, n_patterns=192, seed=31415,
    )

    # 1. Cross-AIG simulation-equivalence cut frontier (Mishchenko'06 + Semenov'22 + large-netlist fallback)
    left = deadline - time.monotonic()
    if left > 0.4:
        frontier = cross_aig_cut_frontier(
            orig, cand_verilog, min(left * 0.65, 4.0),
            legal=legal, cand_lowered=cand, orig_source_sha=orig_source_sha,
        )
        report["cut_frontier"] = frontier
    else:
        frontier = {"available": False}

    # 2. Pick primary stalled output & locate bit cliff + XOR density + Lookahead/Influence splitters
    target_po = unproved_outputs[0] if unproved_outputs else orig.out_words[0].name
    o_po = next((w for w in orig.out_words if w.name == target_po), orig.out_words[0])
    xor_cache_key = ("xor", orig_source_sha or f"{orig.name}:{orig.n_nets}:{len(orig.gates)}", o_po.name)
    xor_info = _ORIG_TEL_MEM_CACHE.get(xor_cache_key)
    if xor_info is None:
        xor_info = compute_xor_density_score(orig, o_po.bits)
        cone_depth = max((int(orig_depths_arr[b]) for b in o_po.bits if 0 <= b < len(orig_depths_arr)), default=0)
        xor_info["cone_depth"] = cone_depth
        _ORIG_TEL_MEM_CACHE[xor_cache_key] = dict(xor_info)
    else:
        xor_info = dict(xor_info)
    report["cone_profile"] = {"po": o_po.name, "width": o_po.width, **xor_info}

    cliff_info = {"po": o_po.name, "width": o_po.width, "cliff_bit": o_po.width - 1}
    left = deadline - time.monotonic()
    if left > 0.45 and o_po.width > 1:
        cliff_info = bit_cliff_sweep(orig, cand, o_po.name, min(left * 0.45, 1.2), orig_depths=orig_depths_arr)
        report["bit_cliff"] = cliff_info

    lookahead = {"available": False}
    left = deadline - time.monotonic()
    if left > 0.3:
        lookahead = _lookahead_split_probe(orig, cand, o_po.name, cliff_info["cliff_bit"], min(left, 2.0))
        report["lookahead_probe"] = lookahead

    # 3. Synthesize crisp bottleneck classification & actionable LLM next-step recommendations
    recs = []
    is_fallback = frontier.get("mode") == "lowered-aig-frontier-fallback"
    match_ratio = (
        frontier.get("matched_internal_ratio", frontier.get("matched_wire_ratio", 0.0))
        if frontier.get("available") else 0.0
    )
    suggested_cuts = [r["signal"] for r in frontier.get("suggested_cut_frontier", [])[:5]]
    declared_buses = [r["signal"] for r in frontier.get("declared_multi_bit_buses", [])[:5]]
    top_split = lookahead.get("top_lookahead_splitters", [])[:3] if lookahead.get("available") else []

    if xor_info["score_xor"] > 0.15 and xor_info["pi_support"] > 24:
        bottleneck = "xor_parity_wall"
        recs.append("High XOR-chain density defeats raw SAT/CEC; do NOT retry monolithic CEC with a larger timeout.")
        if suggested_cuts:
            recs.append(f"Use strategy.cuts on wire-matched intermediate buses {suggested_cuts} (with optional `spec` for arithmetic SCA or `invariant` for state-recurrence bounds) so arithmetic sub-cones verify via SCA/Arisca and residual cones verify via CEC.")
        elif is_fallback and declared_buses:
            recs.append(f"Large-netlist fallback matched {int(match_ratio*100)}% of internal lowered gates (unverified declared multi-bit buses from source: {declared_buses}); test candidate intermediate buses via strategy.cuts (with optional `spec` or `invariant`).")
        else:
            recs.append("Expose explicit intermediate arithmetic/compressor wires (e.g. partial products, squarer sums, popcount bus) and pass them via strategy.cuts or witnesses.")
    elif frontier.get("available") and match_ratio >= 0.3 and (suggested_cuts or is_fallback):
        bottleneck = "deep_structural_chain"
        if is_fallback:
            bus_note = f" Source declares multi-bit buses {declared_buses} (not individually wire-matched in fallback mode)." if declared_buses else ""
            recs.append(f"Lowered AIG fallback matched {int(match_ratio*100)}% of internal candidate gates against original internal nets.{bus_note} Try strategy.cuts on intermediate buses (adding `invariant` predicates if free cuts admit unreachable counterexamples).")
        else:
            recs.append(f"Candidate shares strong internal correspondence ({int(match_ratio*100)}% of named wires matched). Pass strategy.cuts={suggested_cuts} (adding `invariant` predicates if free cuts admit unreachable counterexamples) to verify stage-by-stage with Assume-and-Continue.")
    elif top_split and (top_split[0].get("eval_var_product", 0) >= 256 or top_split[0].get("influence", 0.0) >= 0.35):
        bottleneck = "wide_control_fanout"
        split_names = [s["signal"] for s in top_split]
        recs.append(f"High splitter sensitivity on {split_names}; try batched strategy.split over the controlling word/bits.")
    elif frontier.get("available") and match_ratio < 0.2 and (
        frontier.get("candidate_named_wires", 0) >= 2
        or (is_fallback and frontier.get("total_cand_internal_nets", 0) >= 16)
    ):
        bottleneck = "structural_divergence"
        if is_fallback:
            recs.append(f"Low internal correspondence in lowered AIG fallback ({int(match_ratio*100)}% of internal gates matched); candidate is structurally rewritten. Consider strategy.bridge with a structurally closer intermediate RTL or algebraic cut.")
        else:
            divs = [r["signal"] for r in frontier.get("divergence_frontier", [])[:4]]
            recs.append(f"Low internal correspondence ({int(match_ratio*100)}%); candidate diverges structurally at {divs}. Consider strategy.bridge with a structurally closer intermediate RTL or algebraic cut.")
    else:
        bottleneck = "monolithic_complexity"
        recs.append("Break proof using strategy.cuts (intermediate named wires + optional `invariant`), batched strategy.split (control bits), or strategy.bridge (intermediate RTL).")

    if cut_dependency_graph and cut_dependency_graph.get("priority_queue"):
        top_cut = cut_dependency_graph["priority_queue"][0]
        recs.insert(0, f"Highest-leverage unproved cut (Brugger'26 Q_P gain +{top_cut['counterfactual_qp_gain']}): refine/subdivide cut '{top_cut['cut']}' first.")

    report["bottleneck_class"] = bottleneck
    report["recommendations"] = recs
    report["seconds"] = round(time.monotonic() - started, 4)
    return report
