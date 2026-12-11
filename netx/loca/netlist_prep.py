"""LOCA-faithful gate-level netlist preparation and anonymization.

Synthesizes Verilog or VHDL RTL into flattened, anonymized 2-input-gate
Verilog matching Section IV-B and Figure 2 of arXiv:2611.25324:
  - Single clock + known asynchronous reset values (no hidden DFFE/MUX cells)
  - Bit-blasted combinational logic using only 2-input AND/OR/XOR/inverted/NOT
  - All module, port, register, and wire names anonymized into opaque hashes
  - Formally verified equivalent to source RTL after 1 reset cycle
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
from pathlib import Path
import re
import tempfile

from .metrics import count_bool_operators
from .resources import resolve_tool, run_safe


@dataclass(frozen=True)
class PreparedNetlist:
    design_id: str
    netlist_path: str
    spec_path: str
    clock_port: str
    reset_port: str | None
    reset_active: int | None
    n_assigns: int
    n_bool: int
    n_ffs: int
    input_bits: int
    output_bits: int
    source_equiv_verified: bool
    source_equiv_engine: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _opaque_name(prefix: str, seed: str, used: set[str]) -> str:
    salt = 0
    while True:
        h = hashlib.sha256(f"{seed}:{salt}".encode("utf-8")).hexdigest()[:4]
        cand = f"{prefix}{h}"
        if cand not in used:
            used.add(cand)
            return cand
        salt += 1


def _detect_clk_rst_from_json(mod: dict, clock_hint: str | None = None, reset_hint: str | None = None) -> tuple[str, str | None, int | None]:
    """Detect single clock port and optional reset port + active polarity from Yosys JSON."""
    port_bits: dict[int, tuple[str, int]] = {}
    in_ports: dict[str, list] = {}
    for pname, pinfo in mod.get("ports", {}).items():
        if pinfo.get("direction") == "input":
            in_ports[pname] = pinfo["bits"]
            for idx, b in enumerate(pinfo["bits"]):
                if isinstance(b, int):
                    port_bits[b] = (pname, idx)

    # Track single-bit inverters to resolve inverted reset/clock inputs
    inv_src: dict[int, int] = {}
    for cell in mod.get("cells", {}).values():
        if cell["type"] == "$_NOT_":
            a = cell["connections"]["A"][0]
            y = cell["connections"]["Y"][0]
            if isinstance(a, int) and isinstance(y, int):
                inv_src[y] = a

    clk_votes: dict[str, int] = {}
    rst_votes: dict[tuple[str, int], int] = {}
    for cell in mod.get("cells", {}).values():
        ctype = cell["type"]
        if not ctype.startswith("$_DFF_"):
            continue
        c_bit = cell["connections"]["C"][0]
        if c_bit in port_bits:
            clk_votes[port_bits[c_bit][0]] = clk_votes.get(port_bits[c_bit][0], 0) + 1
        elif c_bit in inv_src and inv_src[c_bit] in port_bits:
            clk_votes[port_bits[inv_src[c_bit]][0]] = clk_votes.get(port_bits[inv_src[c_bit]][0], 0) + 1

        if "R" in cell["connections"]:
            r_bit = cell["connections"]["R"][0]
            # $_DFF_<clk><rst_pol><rst_val>_ -> index 7 is 'P' or 'N'
            pol = 1 if len(ctype) >= 9 and ctype[7] == "P" else 0
            if r_bit in port_bits:
                key = (port_bits[r_bit][0], pol)
                rst_votes[key] = rst_votes.get(key, 0) + 1
            elif r_bit in inv_src and inv_src[r_bit] in port_bits:
                key = (port_bits[inv_src[r_bit]][0], 1 - pol)
                rst_votes[key] = rst_votes.get(key, 0) + 1

    if clock_hint and clock_hint in in_ports:
        clk_port = clock_hint
    elif clk_votes:
        clk_port = max(clk_votes.items(), key=lambda kv: kv[1])[0]
    else:
        raise ValueError("Could not detect single clock input port from synthesized design")

    rst_port: str | None = None
    rst_active: int | None = None
    if rst_votes:
        (rst_port, rst_active) = max(rst_votes.items(), key=lambda kv: kv[1])[0]
    elif reset_hint and reset_hint in in_ports:
        rst_port = reset_hint
        rst_active = 1
        if "n" in reset_hint.lower() and not reset_hint.lower().startswith("rst_i"):
            rst_active = 0
    else:
        # Check for synchronous reset port name hint if no async reset pins exist
        for pname in in_ports:
            low = pname.lower()
            if low in ("rst", "reset", "rst_n", "reset_n", "rstn", "i_rst", "arst_i", "rst_i"):
                rst_port = pname
                rst_active = 0 if low.endswith(("n", "_n")) else 1
                break

    return clk_port, rst_port, rst_active


def _emit_anonymized_gate_verilog(
    mod: dict,
    *,
    design_seed: str,
    clk_port: str,
    rst_port: str | None,
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Emit a completely anonymized 2-input-gate Verilog netlist directly from Yosys JSON.

    Every port, register, and internal wire receives an opaque 4-hex identifier
    (`x<4hex>` for ports, `r<4hex>` for FFs, `w<4hex>` for wires), matching
    LOCA Figure 2 (`assign wfea = w14f & ~(we11);`).
    """
    used: set[str] = set()
    port_map: dict[str, str] = {}
    bit_to_expr: dict[int, str] = {}

    ports_meta: list[dict] = []
    # Preserve deterministic port ordering (sorted by original port name)
    for orig_p in sorted(mod.get("ports", {}).keys()):
        pinfo = mod["ports"][orig_p]
        direction = pinfo["direction"]
        bits = pinfo["bits"]
        width = len(bits)
        anon = _opaque_name("x", f"{design_seed}:port:{orig_p}", used)
        port_map[orig_p] = anon
        ports_meta.append({"orig": orig_p, "anon": anon, "direction": direction, "width": width, "bits": bits})
        if direction == "input":
            for i, b in enumerate(bits):
                if isinstance(b, int):
                    bit_to_expr[b] = anon if width == 1 else f"{anon}[{i}]"

    # Identify all FF cells and assign opaque register names `r<4hex>`
    ff_cells: list[dict] = []
    comb_cells: list[dict] = []
    for cname, cell in sorted(mod.get("cells", {}).items()):
        ctype = cell["type"]
        if ctype == "$scopeinfo":
            continue
        if ctype.startswith("$_DFF_"):
            ff_cells.append({"name": cname, "cell": cell})
        else:
            comb_cells.append({"name": cname, "cell": cell})

    reg_decls: list[str] = []
    ff_info: list[dict] = []
    for idx, entry in enumerate(ff_cells):
        cell = entry["cell"]
        q_bit = cell["connections"]["Q"][0]
        rname = _opaque_name("r", f"{design_seed}:ff:{idx}:{entry['name']}", used)
        if isinstance(q_bit, int):
            bit_to_expr[q_bit] = rname
        reg_decls.append(f"  reg {rname};")
        ff_info.append({"rname": rname, "cell": cell})

    # Assign opaque wire names `w<4hex>` to combinational cell outputs
    wire_decls: list[str] = []
    for idx, entry in enumerate(comb_cells):
        cell = entry["cell"]
        y_bit = cell["connections"]["Y"][0]
        if isinstance(y_bit, int) and y_bit not in bit_to_expr:
            wname = _opaque_name("w", f"{design_seed}:wire:{idx}:{entry['name']}", used)
            bit_to_expr[y_bit] = wname
            wire_decls.append(f"  wire {wname};")

    def expr_of(bit) -> str:
        if bit == "0":
            return "1'b0"
        if bit == "1":
            return "1'b1"
        if bit in ("x", "z"):
            return "1'b0"
        if bit in bit_to_expr:
            return bit_to_expr[bit]
        raise ValueError(f"Unmapped net bit id: {bit}")

    # Emit combinational 2-input gate assign statements in topological order
    assign_lines: list[str] = []
    for entry in comb_cells:
        cell = entry["cell"]
        ctype = cell["type"]
        c = cell["connections"]
        y = expr_of(c["Y"][0])
        if ctype == "$_BUF_":
            assign_lines.append(f"  assign {y} = {expr_of(c['A'][0])};")
        elif ctype == "$_NOT_":
            assign_lines.append(f"  assign {y} = ~({expr_of(c['A'][0])});")
        elif ctype == "$_AND_":
            assign_lines.append(f"  assign {y} = {expr_of(c['A'][0])} & {expr_of(c['B'][0])};")
        elif ctype == "$_NAND_":
            assign_lines.append(f"  assign {y} = ~({expr_of(c['A'][0])} & {expr_of(c['B'][0])});")
        elif ctype == "$_OR_":
            assign_lines.append(f"  assign {y} = {expr_of(c['A'][0])} | {expr_of(c['B'][0])};")
        elif ctype == "$_NOR_":
            assign_lines.append(f"  assign {y} = ~({expr_of(c['A'][0])} | {expr_of(c['B'][0])});")
        elif ctype == "$_XOR_":
            assign_lines.append(f"  assign {y} = {expr_of(c['A'][0])} ^ {expr_of(c['B'][0])};")
        elif ctype == "$_XNOR_":
            assign_lines.append(f"  assign {y} = ~({expr_of(c['A'][0])} ^ {expr_of(c['B'][0])});")
        elif ctype == "$_ANDNOT_":
            assign_lines.append(f"  assign {y} = {expr_of(c['A'][0])} & ~({expr_of(c['B'][0])});")
        elif ctype == "$_ORNOT_":
            assign_lines.append(f"  assign {y} = {expr_of(c['A'][0])} | ~({expr_of(c['B'][0])});")
        else:
            raise ValueError(f"Unsupported combinational gate in LOCA netlist: {ctype}")

    # Emit flip-flop always blocks
    ff_lines: list[str] = []
    for info in ff_info:
        rname = info["rname"]
        cell = info["cell"]
        ctype = cell["type"]
        c = cell["connections"]
        clk_e = expr_of(c["C"][0])
        d_e = expr_of(c["D"][0])
        if ctype == "$_DFF_P_":
            ff_lines.append(f"  always @(posedge {clk_e}) {rname} <= {d_e};")
        elif ctype == "$_DFF_N_":
            ff_lines.append(f"  always @(negedge {clk_e}) {rname} <= {d_e};")
        elif ctype in ("$_DFF_PP0_", "$_DFF_PP1_", "$_DFF_PN0_", "$_DFF_PN1_", "$_DFF_NP0_", "$_DFF_NP1_", "$_DFF_NN0_", "$_DFF_NN1_"):
            clk_edge = "posedge" if ctype[6] == "P" else "negedge"
            rst_edge = "posedge" if ctype[7] == "P" else "negedge"
            rst_val = ctype[8]
            rst_e = expr_of(c["R"][0])
            cond = rst_e if ctype[7] == "P" else f"!{rst_e}"
            ff_lines.append(
                f"  always @({clk_edge} {clk_e} or {rst_edge} {rst_e}) "
                f"if ({cond}) {rname} <= 1'b{rst_val}; else {rname} <= {d_e};"
            )
        else:
            raise ValueError(f"Unsupported FF cell in LOCA netlist: {ctype}")

    # Emit output port assignments
    out_assigns: list[str] = []
    for pm in ports_meta:
        if pm["direction"] != "output":
            continue
        anon = pm["anon"]
        bits = pm["bits"]
        if len(bits) == 1:
            out_assigns.append(f"  assign {anon} = {expr_of(bits[0])};")
        else:
            for i, b in enumerate(bits):
                out_assigns.append(f"  assign {anon}[{i}] = {expr_of(b)};")

    # Assemble module text
    top_name = "dut"
    port_list = ", ".join(pm["anon"] for pm in ports_meta)
    lines = [f"module {top_name}({port_list});"]
    for pm in ports_meta:
        rng = f"[{pm['width'] - 1}:0] " if pm["width"] > 1 else ""
        lines.append(f"  {pm['direction']} {rng}{pm['anon']};")
    lines.extend(wire_decls)
    lines.extend(reg_decls)
    lines.extend(assign_lines)
    lines.extend(ff_lines)
    lines.extend(out_assigns)
    lines.append("endmodule")

    anon_roles = {
        "clock_port": port_map[clk_port],
        "reset_port": port_map[rst_port] if rst_port and rst_port in port_map else None,
    }
    return "\n".join(lines) + "\n", port_map, anon_roles


def _ensure_known_async_reset(json_path: Path, top: str, reset_hint: str | None, reset_active: int | None) -> None:
    """Ensure every flip-flop in `json_path` has a known asynchronous reset value
    on the design's single reset port (matching LOCA Section IV-B: 'All designs
    use one clock and known asynchronous reset values').

    - `$adff` / `$adffe` already on the reset port are kept untouched.
    - `$sdff` / `$sdffe` / `$sdffce` whose SRST is the reset port keep their
      exact `SRST_VALUE` as `ARST_VALUE`.
    - Unreset `$dff` / `$dffe` cells receive async reset to `0` on the reset port.
    """
    data = json.loads(json_path.read_text(encoding="utf-8"))
    mod = data["modules"][top]

    # Locate reset port bit
    rst_port = reset_hint
    if not rst_port or rst_port not in mod["ports"]:
        for pname in mod["ports"]:
            if mod["ports"][pname]["direction"] == "input" and pname.lower() in (
                "rst", "reset", "rst_n", "reset_n", "rstn", "i_rst", "arst_i", "rst_i",
            ):
                rst_port = pname
                break
    if not rst_port or rst_port not in mod["ports"]:
        return
    rst_bit = mod["ports"][rst_port]["bits"][0]
    if not isinstance(rst_bit, int):
        return
    ract = 1 if reset_active is None else int(reset_active)
    pol_str = "1" if ract == 1 else "0"

    # Track inverted reset nets (e.g. $not / $logic_not of rst_bit)
    inv_bits: set[int] = set()
    for cell in mod.get("cells", {}).values():
        if cell["type"] in ("$not", "$logic_not", "$_NOT_"):
            a = cell["connections"].get("A", [])
            y = cell["connections"].get("Y", [])
            if len(a) == 1 and len(y) == 1 and a[0] == rst_bit and isinstance(y[0], int):
                inv_bits.add(y[0])

    # Allocate fresh bit IDs for any synthesized sync-reset muxes
    max_bit = 1
    for winfo in mod.get("netnames", {}).values():
        for b in winfo.get("bits", []):
            if isinstance(b, int) and b > max_bit:
                max_bit = b
    for cell in mod.get("cells", {}).values():
        for bits in cell.get("connections", {}).values():
            for b in bits:
                if isinstance(b, int) and b > max_bit:
                    max_bit = b

    def _new_bits(width: int) -> list[int]:
        nonlocal max_bit
        out = list(range(max_bit + 1, max_bit + 1 + width))
        max_bit += width
        return out

    new_cells: dict[str, dict] = {}
    mux_idx = 0

    def _add_mux(a_bits: list, b_bits: list, sel_bit, pol_is_one: bool) -> list[int]:
        nonlocal mux_idx
        mux_idx += 1
        out_bits = _new_bits(len(a_bits))
        new_cells[f"$loca_srst_mux_{mux_idx}"] = {
            "hide_name": 1,
            "type": "$mux",
            "parameters": {"WIDTH": format(len(a_bits), "032b")},
            "attributes": {},
            "port_directions": {"A": "input", "B": "input", "S": "input", "Y": "output"},
            "connections": {
                "A": a_bits if pol_is_one else b_bits,
                "B": b_bits if pol_is_one else a_bits,
                "S": [sel_bit],
                "Y": out_bits,
            },
        }
        return out_bits

    for cell in list(mod.get("cells", {}).values()):
        ct = cell["type"]
        params = cell.setdefault("parameters", {})
        conns = cell["connections"]
        pdirs = cell.setdefault("port_directions", {})
        w = len(conns.get("Q", []))
        if w <= 0:
            continue

        if ct == "$dff":
            cell["type"] = "$adff"
            params["ARST_POLARITY"] = pol_str
            params["ARST_VALUE"] = "0" * w
            conns["ARST"] = [rst_bit]
            pdirs["ARST"] = "input"
        elif ct == "$dffe":
            cell["type"] = "$adffe"
            params["ARST_POLARITY"] = pol_str
            params["ARST_VALUE"] = "0" * w
            conns["ARST"] = [rst_bit]
            pdirs["ARST"] = "input"
        elif ct in ("$sdff", "$sdffe", "$sdffce"):
            srst_b = conns.get("SRST", [None])[0]
            rval = params.pop("SRST_VALUE", "0" * w)
            srst_pol = params.pop("SRST_POLARITY", "1")
            conns.pop("SRST", None)
            pdirs.pop("SRST", None)
            if srst_b == rst_bit or srst_b in inv_bits:
                cell["type"] = "$adff" if ct == "$sdff" else "$adffe"
                params["ARST_POLARITY"] = pol_str
                params["ARST_VALUE"] = rval
                conns["ARST"] = [rst_bit]
                pdirs["ARST"] = "input"
            else:
                # Internal-signal synchronous reset: keep exact sync reset logic via $mux
                # and attach known async reset to 0 on external `rst_bit`.
                rval_bits = list(reversed(rval))
                srst_is_one = (str(srst_pol)[-1] == "1")
                if ct == "$sdff":
                    conns["D"] = _add_mux(conns["D"], rval_bits, srst_b, srst_is_one)
                    cell["type"] = "$adff"
                elif ct == "$sdffe":
                    en_b = conns.pop("EN")[0]
                    pdirs.pop("EN", None)
                    en_pol = params.pop("EN_POLARITY", "1")
                    d_en = _add_mux(conns["Q"], conns["D"], en_b, str(en_pol)[-1] == "1")
                    conns["D"] = _add_mux(d_en, rval_bits, srst_b, srst_is_one)
                    cell["type"] = "$adff"
                else:  # $sdffce
                    conns["D"] = _add_mux(conns["D"], rval_bits, srst_b, srst_is_one)
                    cell["type"] = "$adffe"
                params["ARST_POLARITY"] = pol_str
                params["ARST_VALUE"] = "0" * w
                conns["ARST"] = [rst_bit]
                pdirs["ARST"] = "input"

    mod["cells"].update(new_cells)
    json_path.write_text(json.dumps(data), encoding="utf-8")


def prepare_loca_netlist(
    *,
    design_id: str,
    sources: list[Path],
    top: str,
    out_dir: Path,
    language: str = "verilog",
    clock_hint: str | None = None,
    reset_hint: str | None = None,
    reset_active_override: int | None = None,
    abc_gates: str = "AND,OR,XOR,ANDNOT,ORNOT",
    verify_against_source: bool = True,
    verify_timeout: float = 120.0,
) -> PreparedNetlist:
    """Synthesize, bit-blast, anonymize, and verify a LOCA benchmark netlist."""
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    yosys = resolve_tool("yosys")

    with tempfile.TemporaryDirectory(prefix="loca-prep-") as td:
        tdir = Path(td)
        if language == "vhdl":
            src_args = " ".join(str(Path(s).resolve()) for s in sources)
            read_cmd = f"ghdl --std=93 --ieee=synopsys -fexplicit {src_args} -e {top};"
            yosys_argv = [yosys, "-m", "ghdl", "-q", "-p"]
        else:
            read_parts = [f"read_verilog -sv {Path(s).resolve()};" for s in sources]
            read_cmd = " ".join(read_parts)
            yosys_argv = [yosys, "-q", "-p"]

        # 1. Elaborate source RTL and normalize so all FFs have known async reset values
        #    and all explicit 2-state don't-care constants (`x`) are resolved consistently.
        elab_script = f"{read_cmd} hierarchy -check -top {top}; proc; flatten; opt; opt_dff; setundef -zero; write_json raw.json"
        r_elab = run_safe([*yosys_argv, elab_script], cwd=tdir, timeout=120.0, mem_limit_mb=4096.0)
        if r_elab.returncode != 0:
            raise RuntimeError(f"Failed to elaborate source RTL for {design_id}:\n{r_elab.output[-1500:]}")

        _ensure_known_async_reset(tdir / "raw.json", top, reset_hint, reset_active_override)

        r_ref = run_safe(
            [yosys, "-q", "-p", "read_json raw.json; opt_clean; write_verilog -noattr ref_rtl.v"],
            cwd=tdir, timeout=60.0, mem_limit_mb=4096.0,
        )
        if r_ref.returncode != 0:
            raise RuntimeError(f"Failed to emit ref RTL for {design_id}:\n{r_ref.output[-1500:]}")

        # 2. Synthesize from normalized RTL, expand DFFE/SDFF into explicit gates, bit-blast to 2-input gates
        synth_script = (
            "read_json raw.json; "
            f"synth -top {top} -flatten; "
            "opt; "
            "dfflegalize -cell $_DFF_P_ 01 -cell $_DFF_N_ 01 "
            "-cell $_DFF_PP0_ 01 -cell $_DFF_PP1_ 01 "
            "-cell $_DFF_PN0_ 01 -cell $_DFF_PN1_ 01; "
            "techmap; "
            "opt -nodffe -nosdff; "
            f"abc -g {abc_gates}; "
            "opt_clean; "
            "write_json gate.json"
        )
        r_syn = run_safe([yosys, "-q", "-p", synth_script], cwd=tdir, timeout=180.0, mem_limit_mb=4096.0)
        if r_syn.returncode != 0:
            raise RuntimeError(f"Failed to synthesize {design_id}:\n{r_syn.output[-1500:]}")

        data = json.loads((tdir / "gate.json").read_text(encoding="utf-8"))
        mod = data["modules"][top]
        clk_port, rst_port, rst_active = _detect_clk_rst_from_json(mod, clock_hint, reset_hint)
        if reset_active_override is not None:
            rst_active = reset_active_override

        anon_v, port_map, anon_roles = _emit_anonymized_gate_verilog(
            mod,
            design_seed=design_id,
            clk_port=clk_port,
            rst_port=rst_port,
        )
        netlist_path = out_dir / "netlist.v"
        netlist_path.write_text(anon_v, encoding="utf-8")

        # Count metrics
        b_counts = count_bool_operators(anon_v)
        n_assigns = sum(1 for ln in anon_v.splitlines() if ln.strip().startswith("assign "))
        n_ffs = sum(1 for ln in anon_v.splitlines() if ln.strip().startswith("always @"))
        in_bits = sum(len(p["bits"]) for p in mod["ports"].values() if p["direction"] == "input")
        out_bits = sum(len(p["bits"]) for p in mod["ports"].values() if p["direction"] == "output")

        # 3. Formal equivalence check between anonymized netlist and source RTL (after 1 reset cycle)
        src_verified = False
        src_engine: str | None = None
        if verify_against_source and anon_roles["reset_port"] is not None:
            # Build a thin port-renaming wrapper around ref_rtl.v matching anonymized ports
            rev_conns = ", ".join(f".{orig}({anon})" for orig, anon in sorted(port_map.items()))
            port_decls = []
            for orig_p in sorted(mod["ports"].keys()):
                pinfo = mod["ports"][orig_p]
                w = len(pinfo["bits"])
                rng = f"[{w - 1}:0] " if w > 1 else ""
                port_decls.append(f"  {pinfo['direction']} {rng}{port_map[orig_p]};")
            plist = ", ".join(port_map[p] for p in sorted(mod["ports"].keys()))
            wrapper = (
                (tdir / "ref_rtl.v").read_text(encoding="utf-8")
                + f"\nmodule dut_ref({plist});\n"
                + "\n".join(port_decls)
                + f"\n  {top} u_ref({rev_conns});\nendmodule\n"
            )
            ref_wrap_path = tdir / "ref_wrapped.v"
            ref_wrap_path.write_text(wrapper, encoding="utf-8")

            from .verify import verify_seq_equiv

            vr = verify_seq_equiv(
                gold_verilog=ref_wrap_path,
                cand_verilog=netlist_path,
                gold_top="dut_ref",
                cand_top="dut",
                clock_port=anon_roles["clock_port"],
                reset_port=anon_roles["reset_port"],
                reset_active=int(rst_active if rst_active is not None else 1),
                timeout=verify_timeout,
                run_cosim=True,
                run_crosscheck=False,
            )
            src_verified = vr.status == "equiv"
            src_engine = vr.engine
            if not src_verified:
                raise RuntimeError(
                    f"Prepared netlist failed 1-reset-cycle equivalence vs source for {design_id}: "
                    f"status={vr.status}, detail={vr.detail}"
                )

        spec = {
            "schema": "netx.loca-benchmark.v1",
            "design_id": design_id,
            "top": "dut",
            "clock_port": anon_roles["clock_port"],
            "reset_port": anon_roles["reset_port"],
            "reset_active": rst_active,
            "n_assigns": n_assigns,
            "n_bool": b_counts["char_total"],
            "n_ffs": n_ffs,
            "input_bits": in_bits,
            "output_bits": out_bits,
            "ports": [
                {
                    "name": port_map[p],
                    "direction": mod["ports"][p]["direction"],
                    "width": len(mod["ports"][p]["bits"]),
                }
                for p in sorted(mod["ports"].keys())
            ],
            "source_equiv_verified": src_verified,
            "source_equiv_engine": src_engine,
        }
        spec_path = out_dir / "spec.json"
        spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")

        # Keep private port_map in a separate evaluator-only file (NEVER exposed to agents!)
        eval_dir = out_dir / "_evaluator"
        eval_dir.mkdir(exist_ok=True)
        (eval_dir / "port_map.json").write_text(json.dumps(port_map, indent=2) + "\n", encoding="utf-8")
        (eval_dir / "ref_rtl.v").write_text((tdir / "ref_rtl.v").read_text(encoding="utf-8"), encoding="utf-8")

        return PreparedNetlist(
            design_id=design_id,
            netlist_path=str(netlist_path),
            spec_path=str(spec_path),
            clock_port=anon_roles["clock_port"],
            reset_port=anon_roles["reset_port"],
            reset_active=rst_active,
            n_assigns=n_assigns,
            n_bool=b_counts["char_total"],
            n_ffs=n_ffs,
            input_bits=in_bits,
            output_bits=out_bits,
            source_equiv_verified=src_verified,
            source_equiv_engine=src_engine,
        )
