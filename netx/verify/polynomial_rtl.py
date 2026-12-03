"""Exact bounded polynomials of actual Yosys arithmetic word cells.

Constants use None; other keys are sets of independent (input name, bit) pairs.
Boolean idempotence is exact. A polynomial mismatch is not itself exposed as a
counterexample, and unsupported narrowing/widening is never approximated.
"""

from __future__ import annotations
from netx.verify import affine_rtl as affine
from netx.expr import ast
from netx.verify.power import CONSTANT_POWER_MAP
from netx.verify.cec import YOSYS
from netx.verify.rtl_text import WordClosureUnsupported, closed_word_module, lower_text, validate_text
from pathlib import Path
import json
import subprocess
import tempfile
import hashlib
import re
import time


class PolynomialRTL(affine._RTL):
    def __init__(self, module, widths, cap=200000):
        # Preserve the affine interpreter's strict validation for its cells.
        # Validate each additional cell's physical widths and directions here.
        additional = {
            n: c
            for n, c in module.get("cells", {}).items()
            if c["type"] in ("$shl", "$shr", "$sshr", "$and", "$mux")
        }
        ordinary = {n: c for n, c in module.get("cells", {}).items() if n not in additional}
        super().__init__(dict(module, cells=ordinary), widths)
        self.cells = dict(ordinary)
        for name, cell in additional.items():
            if cell["type"] == "$mux":
                width = self.parameter(cell, "WIDTH")
                expected = {"A": width, "B": width, "S": 1, "Y": width}
            else:
                expected = {port: self.parameter(cell, port + "_WIDTH") for port in ("A", "B", "Y")}
                if any(self.parameter(cell, p + "_SIGNED") not in (0, 1) for p in ("A", "B")):
                    raise affine.Unsupported("invalid shift/mask signedness")
            if cell["connections"].keys() != expected.keys() or cell["port_directions"].keys() != expected.keys():
                raise affine.Unsupported("unexpected arithmetic cell interface")
            for port, width in expected.items():
                direction = "output" if port == "Y" else "input"
                if (
                    width < 1
                    or len(cell["connections"][port]) != width
                    or cell["port_directions"][port] != direction
                ):
                    raise affine.Unsupported("invalid arithmetic cell width/direction")
            for index, bit in enumerate(cell["connections"]["Y"]):
                if type(bit) is not int or bit in self.inputs or bit in self.drivers:
                    raise affine.Unsupported("multiple/constant/PI output driver")
                self.drivers[bit] = (name, index)
            self.cells[name] = cell
        self.inputs = {n: frozenset({key}) for n, key in self.inputs.items()}
        self.cap = cap
        self.intervals = {}
        self.interval_stack = set()
        self.widened = {}

    def _raw_interval(self, bits, signed):
        bias = 0
        weights = {}
        for index, bit in enumerate(bits):
            weight = 1 << index
            if signed and index == len(bits) - 1:
                weight = -weight
            if bit == "1":
                bias += weight
            elif bit != "0":
                if bit not in self.inputs:
                    raise affine.Unsupported("cannot bound a slice of computed arithmetic")
                weights[bit] = weights.get(bit, 0) + weight
        return (bias + sum(min(0, weight) for weight in weights.values()),
                bias + sum(max(0, weight) for weight in weights.values()))

    @staticmethod
    def _fits(interval, width, signed):
        magnitude = 1 << (width - int(signed))
        return (-magnitude if signed else 0) <= interval[0] and interval[1] < magnitude

    def _operand_interval(self, bits, signed):
        driver = self.drivers.get(bits[0]) if bits else None
        if driver is not None and driver[1] == 0:
            name = driver[0]
            cell = self.cells[name]
            output = cell["connections"]["Y"]
            width = len(output)
            tail = bits[width:]
            if cell["type"] in ("$add", "$sub", "$mul") and list(bits[:width]) == output:
                sign_extension = signed and all(bit == output[-1] for bit in tail)
                zero_extension = all(bit == "0" for bit in tail)
                if sign_extension or zero_extension:
                    interval = self._binary_interval(name)
                    if self._fits(interval, width, sign_extension):
                        return interval
        return self._raw_interval(bits, signed)

    def _binary_interval(self, name):
        if name in self.intervals:
            return self.intervals[name]
        if name in self.interval_stack:
            raise affine.Unsupported("cycle in arithmetic interval")
        self.interval_stack.add(name)
        try:
            cell = self.cells[name]
            con = cell["connections"]
            signed = bool(self.parameter(cell, "A_SIGNED") and self.parameter(cell, "B_SIGNED"))
            a = self._operand_interval(con["A"], signed)
            b = self._operand_interval(con["B"], signed)
            result = _binary_bounds(cell["type"], a, b)
            self.intervals[name] = result
            return result
        finally:
            self.interval_stack.remove(name)

    def wire(self, bits, precision, signed=False):
        driver = self.drivers.get(bits[0]) if bits else None
        if driver is None or driver[1] != 0:
            return super().wire(bits, precision, signed)
        cell = self.cells[driver[0]]
        connections = cell["connections"]
        output = connections["Y"]
        width = len(output)
        kind = cell["type"]
        if kind not in ("$add", "$sub", "$mul") or width >= precision:
            return super().wire(bits, precision, signed)

        normalized = list(bits[:precision])
        normalized.extend([bits[-1] if signed else "0"] * (precision - len(normalized)))
        tail = normalized[width:]
        sign_extension = all(bit == output[-1] for bit in tail)
        if normalized[:width] != output or not (sign_extension or all(bit == "0" for bit in tail)):
            return super().wire(bits, precision, signed)

        # The source word's entire mathematical interval must fit before
        # its observed sign or zero extension can preserve the polynomial.
        if not self._fits(self._binary_interval(driver[0]), width, sign_extension):
            raise affine.Unsupported("arithmetic may wrap before widening")
        return self._widened_arithmetic(driver[0], precision)

    def word_before_shift(self, bits, shift):
        """Read the low polynomial of one cell whose exact slice is observed."""
        precision = len(bits) + shift
        if not bits or not 0 < shift <= 64 or precision > 128:
            return None
        driver = self.drivers.get(bits[0])
        if driver is None or driver[1] != shift:
            return None
        name, _ = driver
        cell = self.cells[name]
        out_bits = cell["connections"]["Y"]
        if out_bits[shift:precision] == list(bits):
            return self.cell(name, precision)
        # Support sign- or zero-extended high slices of a wider polynomial cell
        # (e.g. `$signed(product[21:7])` widened to 16 bits) when interval fits cleanly.
        avail = len(out_bits) - shift
        if 0 < avail < len(bits) and out_bits[shift:] == list(bits[:avail]):
            tail = bits[avail:]
            sign_ext = all(b == out_bits[-1] for b in tail)
            zero_ext = all(b == "0" for b in tail)
            if (sign_ext or zero_ext) and cell["type"] in ("$add", "$sub", "$mul"):
                try:
                    if self._fits(self._binary_interval(name), len(out_bits), sign_ext):
                        return self._widened_arithmetic(name, precision)
                except Exception:
                    return None
        return None

    def shifted_wire(self, bits):
        """Extract exact `(pre_poly, shift)` for `P >> k` or `(P >> k) ± Q` modulo `2^len(bits)`.

        Uses the exact modular identity `((P mod 2^(W+k)) >> k ± Q) mod 2^W == ((P ± (Q << k)) mod 2^(W+k)) >> k`,
        which holds unconditionally for every integer `P`, `Q`, and shift `k > 0`.
        """
        if not bits:
            return None
        driver = self.drivers.get(bits[0])
        if driver is None:
            return None
        if 0 < driver[1] <= 64:
            shift = driver[1]
            pre = self.word_before_shift(bits, shift)
            if pre is not None:
                return pre, shift
            return None
        if driver[1] != 0:
            return None
        name = driver[0]
        cell = self.cells[name]
        kind = cell["type"]
        if kind not in ("$add", "$sub"):
            return None
        out_bits = cell["connections"]["Y"]
        w = len(bits)
        if len(out_bits) < w or out_bits[:w] != list(bits):
            return None
        con = cell["connections"]
        signed = bool(self.parameter(cell, "A_SIGNED") and self.parameter(cell, "B_SIGNED"))
        # Lift `(A >> k) ± B` (and `B + (A >> k)` for `$add`; never `B - (A >> k)` due to borrow)
        pairs = [(con["A"], con["B"], 1 if kind == "$add" else -1)]
        if kind == "$add":
            pairs.append((con["B"], con["A"], 1))
        for sh_bits, add_bits, sign_b in pairs:
            if not sh_bits:
                continue
            d_sh = self.drivers.get(sh_bits[0])
            if d_sh is None or not 0 < d_sh[1] <= 64:
                continue
            shift = d_sh[1]
            precision = w + shift
            if precision > 128:
                continue
            # Match the width actually seen by the `$add`/`$sub` port (sign/zero extended to w)
            sh_ext = list(sh_bits[:w])
            if len(sh_ext) < w:
                sh_ext.extend([sh_bits[-1] if signed else "0"] * (w - len(sh_ext)))
            pre_a = self.word_before_shift(sh_ext, shift)
            if pre_a is None:
                continue
            try:
                poly_b = self.wire(add_bits, w, signed)
            except Exception:
                continue
            mod = 1 << precision
            shifted_b = affine._scale(poly_b, sign_b * (1 << shift), mod)
            combined = affine._add(pre_a, shifted_b, mod)
            if len(combined) <= self.cap:
                return combined, shift
        return None

    def _widened_arithmetic(self, name, precision):
        """Compute a widened result after the caller has established a range bound."""
        key = (name, precision)
        if key in self.widened:
            return self.widened[key]
        cell = self.cells[name]
        connections = cell["connections"]
        kind = cell["type"]
        signed_cell = bool(self.parameter(cell, "A_SIGNED") and self.parameter(cell, "B_SIGNED"))
        a = self.wire(connections["A"], precision, signed_cell)
        b = self.wire(connections["B"], precision, signed_cell)
        mod = 1 << precision
        if kind == "$mul":
            result = multiply(a, b, mod, self.cap)
        else:
            if kind == "$sub":
                b = affine._scale(b, -1, mod)
            result = affine._add(a, b, mod)
        if len(result) > self.cap:
            raise affine.Unsupported("term cap")
        self.widened[key] = result
        return result

    def cell(self, name, precision):
        key = (name, precision)
        if key in self.cache:
            return self.cache[key]
        if key in self.visiting:
            raise affine.Unsupported("cycle")
        self.visiting.add(key)
        cell = self.cells[name]
        kind = cell["type"]
        mod = 1 << precision
        con = cell["connections"]
        if len(con["Y"]) < precision:
            raise affine.Unsupported("insufficient arithmetic width")
        if kind in ("$shr", "$sshr"):
            if any(bit not in ("0", "1") for bit in con["B"]):
                raise affine.Unsupported("right-shift control must be constant")
            shift = int("".join(reversed(con["B"])), 2)
            signed = bool(self.parameter(cell, "A_SIGNED"))
            extent = max(len(con["A"]), len(con["Y"]))
            out = {}
            for i in range(precision):
                position = i + shift
                value = (
                    {}
                    if kind == "$shr" and position >= extent
                    else self.primary_bit(con["A"], position, signed)
                )
                out = affine._add(out, affine._scale(value, 1 << i, mod), mod)
            self.visiting.remove(key)
            self.cache[key] = out
            return out
        if kind == "$and":
            signed = bool(self.parameter(cell, "A_SIGNED")) and bool(
                self.parameter(cell, "B_SIGNED")
            )
            out = {}
            for i in range(precision):
                a = self.primary_bit(con["A"], i, signed)
                b = self.primary_bit(con["B"], i, signed)
                out = affine._add(
                    out, affine._scale(multiply(a, b, mod, self.cap), 1 << i, mod), mod
                )
            if len(out) > self.cap:
                raise affine.Unsupported("term cap")
            self.visiting.remove(key)
            self.cache[key] = out
            return out
        if kind == "$shl":
            # Verilog shifts interpret B as an unsigned bit vector even when
            # declared signed. Only A controls extension of the shifted value.
            a = self.wire(con["A"], precision, bool(self.parameter(cell, "A_SIGNED")))
            factor = self.shift_factor(con["B"], precision)
            out = multiply(a, factor, mod, self.cap)
            self.visiting.remove(key)
            self.cache[key] = out
            return out
        if kind == "$mux":
            # Yosys already extends A and B to the common physical width.
            # Lift only an exact Boolean bit, not a polynomial reduced modulo 2.
            select = self.primary_bit(con["S"], 0)
            low = self.wire(con["A"], precision)
            high = self.wire(con["B"], precision)
            delta = affine._add(high, affine._scale(low, -1, mod), mod)
            out = affine._add(low, multiply(select, delta, mod, self.cap), mod)
            if len(out) > self.cap:
                raise affine.Unsupported("term cap")
            self.visiting.remove(key)
            self.cache[key] = out
            return out
        signed = bool(self.parameter(cell, "A_SIGNED"))
        if "B" in con:
            signed &= bool(self.parameter(cell, "B_SIGNED"))
        a = self.wire(con["A"], precision, signed)
        if kind == "$pos":
            out = a
        elif kind == "$neg":
            out = affine._scale(a, -1, mod)
        elif kind == "$not":
            out = affine._add(affine._scale(a, -1, mod), affine._const(-1, mod), mod)
        else:
            b = self.wire(con["B"], precision, signed)
            if kind == "$add":
                out = affine._add(a, b, mod)
            elif kind == "$sub":
                out = affine._add(a, affine._scale(b, -1, mod), mod)
            elif kind == "$mul":
                out = multiply(a, b, mod, self.cap)
            else:
                raise affine.Unsupported("unsupported cell")
        if len(out) > self.cap:
            raise affine.Unsupported("term cap")
        self.visiting.remove(key)
        self.cache[key] = out
        return out

    def primary_bit(self, bits, position, signed=False):
        """One physical constant/PI bit; never guess a bit of arithmetic."""
        if position >= len(bits):
            bit = bits[-1] if signed else "0"
        else:
            bit = bits[position]
        if bit == "0":
            return {}
        if bit == "1":
            return {None: 1}
        if type(bit) is int and bit in self.inputs:
            return {self.inputs[bit]: 1}
        if type(bit) is int and bit in self.drivers:
            name, index = self.drivers[bit]
            value = self.cell(name, len(self.cells[name]["connections"]["Y"]))
            if not any(key is not None for key in value):
                return {None: 1} if (value.get(None, 0) >> index) & 1 else {}
        raise affine.Unsupported("bit view contains a computed/floating input")

    def shift_factor(self, bits, precision):
        """Exact 2**B modulo 2**precision for at most eight independent PI bits.

        Repeated/routed bits and arbitrary constant padding are respected.
        Computed, floating and four-state controls remain unsupported.
        """
        variables = []
        for bit in bits:
            if bit in ("0", "1"):
                continue
            if type(bit) is not int or bit not in self.inputs:
                raise affine.Unsupported("shift control is not a primary-input bit view")
            key = self.inputs[bit]
            if key not in variables:
                variables.append(key)
        if len(variables) > 8:
            raise affine.Unsupported("shift control support exceeds eight bits")
        values = []
        for mask in range(1 << len(variables)):
            assignment = {key: (mask >> i) & 1 for i, key in enumerate(variables)}
            shift = sum(
                (int(bit) if bit in ("0", "1") else assignment[self.inputs[bit]]) << i
                for i, bit in enumerate(bits)
            )
            values.append(0 if shift >= precision else 1 << shift)
        return _complete_table(variables, values, precision, self.cap)


def _complete_table(variables, values, precision, cap):
    """Integer Möbius transform of EVERY independent control assignment.

    This is exact interpolation on the complete Boolean cube, never sampled
    fitting. Coefficients live in Z/(2**precision), not GF(2).
    """
    mod = 1 << precision
    coefficients = list(values)
    for i in range(len(variables)):
        for mask in range(len(coefficients)):
            if mask & (1 << i):
                coefficients[mask] = (coefficients[mask] - coefficients[mask ^ (1 << i)]) % mod
    result = {}
    for mask, coefficient in enumerate(coefficients):
        if coefficient % mod:
            key = frozenset().union(*(v for i, v in enumerate(variables) if mask & (1 << i)))
            result[key or None] = coefficient % mod
    if len(result) > cap:
        raise affine.Unsupported("term cap")
    return result


def _spec_shift_factor(control, widths, precision, signed, cap):
    # Restrict controls to bit views; evaluating arbitrary huge integer powers
    # or recursive dynamic shifts during enumeration is deliberately excluded.
    allowed = (
        ast.Var,
        ast.Const,
        ast.Mod2k,
        ast.Slice,
        ast.Concat,
        ast.BitNot,
        ast.BitAnd,
        ast.BitOr,
        ast.BitXor,
    )
    pending = [control]
    while pending:
        current = pending.pop()
        if not isinstance(current, allowed):
            raise affine.Unsupported("unsupported dynamic shift control")
        if isinstance(current, ast.Mod2k) and not 1 <= current.k <= 4096:
            raise affine.Unsupported("invalid shift control cast")
        if isinstance(current, ast.Slice) and not 0 <= current.lo <= current.hi < 4096:
            raise affine.Unsupported("invalid shift control slice")
        if isinstance(current, ast.Concat) and any(not 1 <= w <= 4096 for _, w in current.parts):
            raise affine.Unsupported("invalid shift control concatenation")
        pending.extend(ast.children(current))
    names = sorted(ast.variables(control))
    if (
        any(n not in widths or not 1 <= widths[n] <= 8 for n in names)
        or sum(widths[n] for n in names) > 8
    ):
        raise affine.Unsupported("shift control support exceeds eight bits")
    variables = [frozenset({(n, i)}) for n in names for i in range(widths[n])]
    values = []
    for mask in range(1 << len(variables)):
        env = {}
        offset = 0
        for name in names:
            width = widths[name]
            value = (mask >> offset) & ((1 << width) - 1)
            env[name] = value - (1 << width) if name in signed and value >> (width - 1) else value
            offset += width
        shift = ast.evaluate(control, env)
        if shift < 0:
            raise affine.Unsupported("negative dynamic shift count")
        values.append(0 if shift >= precision else 1 << shift)
    return _complete_table(variables, values, precision, cap)


def _binary_bounds(kind, a, b):
    if kind == "$add":
        return a[0] + b[0], a[1] + b[1]
    if kind == "$sub":
        return a[0] - b[1], a[1] - b[0]
    endpoints = [x * y for x in a for y in b]
    return min(endpoints), max(endpoints)


def multiply(a, b, mod, cap):
    if len(a) * len(b) > 4000000:
        raise affine.Unsupported("product work cap")
    out = {}
    for ka, ca in a.items():
        for kb, cb in b.items():
            key = kb if ka is None else ka if kb is None else ka | kb
            c = (out.get(key, 0) + ca * cb) % mod
            if c:
                out[key] = c
            elif key in out:
                del out[key]
            if len(out) > cap:
                raise affine.Unsupported("term cap")
    return out


def specification(e, widths, precision, signed, cap=200000):
    mod = 1 << precision

    # Keep the native one-bit 0/1 interpretation used by signed_env/emission.
    signed = {n for n in signed if widths.get(n, 0) > 1}

    def input_view(name, offset=0, mask=-1):
        native = widths[name]
        out = {}
        for i in range(precision):
            if not (mask >> i) & 1:
                continue
            bit = i + offset
            if bit >= native:
                if name not in signed:
                    continue
                bit = native - 1
            key = frozenset({(name, bit)})
            out[key] = (out.get(key, 0) + (1 << i)) % mod
            if not out[key]:
                del out[key]
        return out

    def rec(e):
        value = inner(e)
        if len(value) > cap:
            raise affine.Unsupported("term cap")
        return value

    def inner(e):
        if isinstance(e, ast.Shr) and isinstance(e.a, ast.Var):
            if type(e.k) is not int or not 0 <= e.k <= 4096:
                raise affine.Unsupported("invalid input-view right shift")
            return input_view(e.a.name, offset=e.k)
        if isinstance(e, ast.BitAnd):
            a, b = e.a, e.b
            if isinstance(a, ast.Const):
                a, b = b, a
            if isinstance(a, ast.Var) and isinstance(b, ast.Const):
                return input_view(a.name, mask=b.val)
        if isinstance(e, ast.Ite) and isinstance(e.c, ast.Var) and widths[e.c.name] == 1:
            # A one-bit raw input is exactly 0/1 in the current view.
            low = rec(e.f)
            difference = affine._add(rec(e.t), affine._scale(low, -1, mod), mod)
            return affine._add(low, multiply(rec(e.c), difference, mod, cap), mod)
        if isinstance(e, ast.Add):
            return affine._add(rec(e.a), rec(e.b), mod)
        if isinstance(e, ast.Sub):
            return affine._add(rec(e.a), affine._scale(rec(e.b), -1, mod), mod)
        if isinstance(e, ast.Neg):
            return affine._scale(rec(e.a), -1, mod)
        if isinstance(e, ast.BitNot):
            return affine._add(affine._scale(rec(e.a), -1, mod), affine._const(-1, mod), mod)
        if isinstance(e, ast.Mul):
            return multiply(rec(e.a), rec(e.b), mod, cap)
        if isinstance(e, ast.Pow):
            if isinstance(e.k, bool) or not isinstance(e.k, int) or not 0 <= e.k <= 4096:
                raise affine.Unsupported("constant power exponent outside 0..4096")
            value = {None: 1}
            base = rec(e.a)
            exponent = e.k
            while exponent:
                if exponent & 1:
                    value = multiply(value, base, mod, cap)
                exponent >>= 1
                if exponent:
                    base = multiply(base, base, mod, cap)
            return value

        if isinstance(e, ast.Mod2k) and e.k >= precision:
            return rec(e.a)
        if isinstance(e, ast.Shl):
            if isinstance(e.b, ast.Const):
                if e.b.val < 0:
                    raise affine.Unsupported("negative shift count")
                return {} if e.b.val >= precision else affine._scale(rec(e.a), 1 << e.b.val, mod)
            factor = _spec_shift_factor(e.b, widths, precision, signed, cap)
            return multiply(rec(e.a), factor, mod, cap)
        linear = affine._spec(e, widths, precision, signed)
        return {None if k is None else frozenset({k}): v for k, v in linear.items()}

    out = rec(e)
    if len(out) > cap:
        raise affine.Unsupported("term cap")
    return out


def from_native(poly, in_words):
    names = {b: (w.name, i) for w in in_words for i, b in enumerate(w.bits)}
    if len(names) != sum(w.width for w in in_words):
        raise affine.Unsupported("aliased input namespace")
    mod = 1 << poly.mod_bits
    return {frozenset(names[n] for n in k) if k else None: v % mod for k, v in poly.t.items()}


def _lower_polynomial_module(text, timeout):
    # Keep arithmetic word cells while mapping only the already verified
    # constant nonnegative power primitive. Dynamic/negative powers stay
    # unsupported. Fixed relative names avoid caller path/script injection.
    with tempfile.TemporaryDirectory(prefix="netx-polynomial-rtl-") as directory:
        root = Path(directory)
        (root / "actual.v").write_text(text)
        (root / "power.v").write_text(CONSTANT_POWER_MAP)
        tail = (
            "hierarchy -check -top top; proc; flatten -noscopeinfo; "
            "opt_expr; opt_clean; techmap -autoproc -map power.v; opt_expr; opt_clean; "
            "check -assert; scc -expect 0; write_json actual.json"
        )
        last = None
        for flag in ("-sv", ""):
            r = subprocess.run(
                [YOSYS, "-Q", "-q", "-p", f"read_verilog {flag} actual.v; {tail}"],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            last = r
            if r.returncode == 0 and (root / "actual.json").is_file():
                return json.loads((root / "actual.json").read_text())["modules"]["top"]
            err = (r.stderr or "") + (r.stdout or "")
            if "syntax error" not in err and "unexpected TOK_" not in err:
                break
        raise subprocess.CalledProcessError(last.returncode, last.args, last.stdout, last.stderr)


def _check_ports(rtl, in_words, out_words):
    expected = {w.name: ("input", w.width) for w in in_words} | {
        w.name: ("output", w.width) for w in out_words
    }
    if {n: (p["direction"], len(p["bits"])) for n, p in rtl["ports"].items()} != expected:
        raise affine.Unsupported("actual arithmetic artifact interface mismatch")
    if any(p.get("offset", 0) != 0 or p.get("upto", 0) != 0 for p in rtl["ports"].values()):
        raise affine.Unsupported("noncanonical public range")


def _checked_polynomial_module(text, in_words, out_words, timeout):
    rtl = _lower_polynomial_module(text, timeout)
    _check_ports(rtl, in_words, out_words)
    return rtl


def actual_outputs(text, in_words, out_words, timeout, cap=200000):
    """Normalize every actual top output; caller separately guards closed RTL."""
    rtl = _checked_polynomial_module(text, in_words, out_words, timeout)
    return _outputs(rtl, in_words, out_words, cap)


def _outputs(rtl, in_words, out_words, cap):
    widths = {w.name: w.width for w in in_words}
    normal = PolynomialRTL(rtl, widths, cap)
    return {w.name: normal.wire(rtl["ports"][w.name]["bits"], w.width) for w in out_words}, len(
        rtl["cells"]
    )


def closed_actual_outputs(text, in_words, out_words, timeout, cap=200000):
    """Check closed RTL and interpret its actual output polynomials."""
    deadline = time.monotonic() + timeout
    validate_text(text)

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("closed arithmetic artifact deadline")
        return left

    try:
        rtl = closed_word_module(text, remaining())
        _check_ports(rtl, in_words, out_words)
        return _outputs(rtl, in_words, out_words, cap)
    except (affine.Unsupported, WordClosureUnsupported, subprocess.CalledProcessError):
        # Word optimization can remove otherwise unsupported intermediate
        # forms. Preserve the mapped proof path for those artifacts.
        with tempfile.TemporaryDirectory(prefix="netx-checked-arithmetic-") as directory:
            lower_text(text, Path(directory) / "actual.aig", remaining())
        return actual_outputs(text, in_words, out_words, remaining(), cap)


def prove_component(
    text,
    module,
    output,
    width,
    widths,
    expr,
    signed_inputs=None,
    timeout=30.0,
    *,
    frontend=None,
    cap=200000,
):
    """Normalize an actual component, without trusting its authored expression.

    Original semantics and complete hierarchy wiring remain separate obligations.
    Unsupported shapes and coefficient differences remain unknown, not a made-up
    linear counterexample applied to a nonlinear polynomial.
    """
    report = {
        "status": "unknown",
        "method": "independent-yosys-polynomial-word-certificate",
        "artifact_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "module": module,
        "output": output,
        "width": width,
    }
    try:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*", module):
            raise affine.Unsupported("unsupported module identifier")
        if (
            type(width) is not int
            or not 0 < width <= 4096
            or any(type(w) is not int or not 0 < w <= 4096 for w in widths.values())
        ):
            raise affine.Unsupported("unsupported precision")
        marked = set(signed_inputs or [])
        if marked - widths.keys() or ast.variables(expr) - widths.keys():
            raise affine.Unsupported("unknown specification input")
        from netx.verify.scoped_polynomial import _guard_polynomial

        expected = specification(_guard_polynomial(expr, widths), widths, width, marked, cap)
        if frontend is not None and frontend.artifact_sha256 != report["artifact_sha256"]:
            raise affine.Unsupported("component frontend artifact identity mismatch")
        rtl = (
            frontend.module(text, module, timeout)
            if frontend is not None
            else affine._lower_module(text, module, timeout)
        )
        expected_ports = {n: ("input", w) for n, w in widths.items()} | {output: ("output", width)}
        if (
            output in widths
            or {n: (p["direction"], len(p["bits"])) for n, p in rtl["ports"].items()}
            != expected_ports
        ):
            raise affine.Unsupported("actual module interface mismatch")
        if any(int(rtl.get("attributes", {}).get(n, "0"), 2) for n in ("blackbox", "whitebox")):
            raise affine.Unsupported("opaque module")
        actual = PolynomialRTL(rtl, widths, cap).wire(rtl["ports"][output]["bits"], width)
        report.update(
            input_bits=sum(widths.values()),
            normalized_terms=len(actual),
            rtl_cells=len(rtl.get("cells", {})),
        )
        if actual != expected:
            raise affine.Unsupported("coefficient mismatch; no counterexample inferred")
        canonical = sorted((sorted(k) if k else [], v) for k, v in actual.items())
        from netx.domain.identity import digest

        report.update(status="proved", polynomial_digest=digest(canonical))
    except (
        KeyError,
        ValueError,
        TypeError,
        RecursionError,
        subprocess.SubprocessError,
        OSError,
    ) as exc:
        report["reason"] = (type(exc).__name__ + ": " + str(exc))[:1500]
    return report
