"""Compare typed arithmetic output polynomials of two closed source artifacts.

A computed Boolean bit gets a shared symbol only when its exact defining
polynomial and bit position match. Equality in the resulting polynomial
ring holds for every assignment to those symbols, including the actual bits.
"""
from __future__ import annotations

import subprocess
import time

from . import affine_rtl as affine
from .polynomial_rtl import PolynomialRTL, _binary_bounds, _checked_polynomial_module

_ARITHMETIC = {'$add', '$sub', '$mul'}
_MAX_PRECISION = 128


class _ComputedBits:
    def __init__(self):
        self.symbols = {}
        self.terms = 0

    def symbol(self, index, polynomial):
        key = index, frozenset(polynomial.items())
        existing = self.symbols.get(key)
        if existing is not None:
            return existing
        self.terms += len(polynomial)
        if len(self.symbols) >= 2048 or self.terms > 200_000:
            raise affine.Unsupported('computed bit registry bound')
        new = len(self.symbols)
        self.symbols[key] = new
        return new


class _PairedRTL(PolynomialRTL):
    def __init__(self, module, widths, computed, deadline):
        super().__init__(module, widths, cap=20_000)
        self.computed = computed
        self.deadline = deadline
        self.bits = {}
        self.signed_bounds = {}

    def _signed_arithmetic_bounds(self, name):
        """Bound the signed interpretation of this physical modular result."""
        if name in self.signed_bounds:
            return self.signed_bounds[name]
        if time.monotonic() >= self.deadline:
            raise TimeoutError('closed RTL polynomial pair deadline')
        cell = self.cells[name]
        ports = cell['connections']
        width = len(ports['Y'])
        signed = all(self.parameter(cell, port + '_SIGNED') for port in ('A', 'B'))
        bounds = []
        # At the result width, reinterpreting either effective operand as
        # signed preserves its residue and hence the result of +, - or *.
        for port in ('A', 'B'):
            bits = list(ports[port][:width])
            if not bits:
                raise affine.Unsupported('empty arithmetic operand')
            bits.extend([bits[-1] if signed else "0"] * (width - len(bits)))
            bounds.append(self._signed_view_bounds(bits))
        interval = _binary_bounds(cell['type'], *bounds)
        if not self._fits(interval, width, True):
            magnitude = 1 << (width - 1)
            interval = -magnitude, magnitude - 1
        self.signed_bounds[name] = interval
        return interval

    def _signed_view_bounds(self, bits):
        driver = self.drivers.get(bits[0])
        if driver is not None:
            name, offset = driver
            cell = self.cells[name]
            output = cell['connections']['Y']
            if cell['type'] in _ARITHMETIC and len(output) <= _MAX_PRECISION:
                kept, tail = self._prefix(bits, output[offset:])
                lo, hi = self._signed_arithmetic_bounds(name)
                shifted = lo >> offset, hi >> offset
                # A contiguous slice is the quotient modulo its kept width.
                # Recover the integer quotient only when the observed sign or
                # zero extension can represent that entire range.
                if all(bit == bits[kept - 1] for bit in tail) and self._fits(shifted, kept, True):
                    return shifted
                if tail and all(bit == "0" for bit in tail) and self._fits(shifted, kept, False):
                    return shifted

        # Treat arbitrary Boolean nets as independent for this bound, keeping
        # the exact coefficient of each repeated physical bit.
        bias = 0
        weights = {}
        for i, bit in enumerate(bits):
            weight = (-1 if i == len(bits) - 1 else 1) << i
            if bit == "1":
                bias += weight
            elif bit != "0":
                weights[bit] = weights.get(bit, 0) + weight
        return (bias + sum(min(weight, 0) for weight in weights.values()),
                bias + sum(max(weight, 0) for weight in weights.values()))

    @staticmethod
    def _prefix(bits, output):
        kept = 0
        for observed, produced in zip(bits, output):
            if observed != produced:
                break
            kept += 1
        return kept, bits[kept:]

    def primary_bit(self, bits, position, signed=False):
        bit = bits[position] if position < len(bits) else bits[-1] if signed else "0"
        driver = self.drivers.get(bit)
        if driver is None:
            return super().primary_bit([bit], 0)
        if driver not in self.bits:
            name, index = driver
            if index >= _MAX_PRECISION:
                raise affine.Unsupported('computed bit precision bound')
            cell = self.cells[name]
            if cell['type'] in _ARITHMETIC and len(cell['connections']['Y']) <= _MAX_PRECISION:
                lo, hi = self._signed_arithmetic_bounds(name)
                if lo >= 0 and index >= hi.bit_length():
                    return {}
                if hi < 0 and index >= (~lo).bit_length():
                    return {None: 1}
                sign_bit = max(max(hi, 0).bit_length(), max(~lo, 0).bit_length())
                index = min(index, sign_bit)
            polynomial = self.cell(name, index + 1)
            if affine._constant(polynomial):
                self.bits[driver] = {None: 1} if polynomial.get(None, 0) >> index & 1 else {}
            else:
                symbol = self.computed.symbol(index, polynomial)
                self.bits[driver] = {frozenset({symbol}): 1}
        return self.bits[driver]

    def _extend_prefix(self, bits, precision):
        driver = self.drivers.get(bits[0])
        if driver is None or driver[1] != 0:
            return None
        name = driver[0]
        cell = self.cells[name]
        if cell['type'] not in _ARITHMETIC:
            return None
        kept, tail = self._prefix(bits, cell['connections']['Y'])
        if not tail:
            return None
        sign_extension = all(bit == bits[kept - 1] for bit in tail)
        if not sign_extension and any(bit != "0" for bit in tail):
            return None
        try:
            interval = self._binary_interval(name)
        except affine.Unsupported:
            return None
        if self._fits(interval, kept, sign_extension):
            return self._widened_arithmetic(name, precision)
        return None

    def wire(self, bits, precision, signed=False):
        if time.monotonic() >= self.deadline:
            raise TimeoutError('closed RTL polynomial pair deadline')
        if not bits or not 0 < precision <= _MAX_PRECISION:
            raise affine.Unsupported('closed RTL polynomial pair width')
        normalized = list(bits[:precision])
        normalized.extend([bits[-1] if signed else "0"] * (precision - len(normalized)))
        widened = self._extend_prefix(normalized, precision)
        if widened is not None:
            return widened
        mod = 1 << precision
        form = {}
        for i, bit in enumerate(normalized):
            driver = self.drivers.get(bit)
            if driver is not None and driver[1] == 0:
                name = driver[0]
                if normalized[i:] == self.cells[name]['connections']['Y'][:precision - i]:
                    return affine._add(form, affine._scale(self.cell(name, precision - i), 1 << i, mod), mod)
            bit_form = self.primary_bit(normalized, i)
            form = affine._add(form, affine._scale(bit_form, 1 << i, mod), mod)
        return form


def matching_outputs(reference, candidate, in_words, out_words, timeout):
    """Return matching output certificates after the caller's closed RTL checks."""
    deadline = time.monotonic() + timeout
    widths = {w.name: w.width for w in in_words}
    if any(not 0 < w.width <= _MAX_PRECISION for w in in_words + out_words):
        return {}
    computed = _ComputedBits()
    forms = []
    try:
        for text in (reference, candidate):
            left = deadline - time.monotonic()
            if left <= 0:
                return {}
            module = _checked_polynomial_module(text, in_words, out_words, left)
            if len(module['cells']) > 1024:
                return {}
            normal = _PairedRTL(module, widths, computed, deadline)
            forms.append({w.name: normal.wire(module['ports'][w.name]['bits'], w.width) for w in out_words})
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError):
        return {}
    if time.monotonic() >= deadline:
        return {}
    old, new = forms
    return {w.name: {'terms': len(old[w.name]), 'computed_bit_symbols': len(computed.symbols)}
            for w in out_words if old[w.name] == new[w.name]}
