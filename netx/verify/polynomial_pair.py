"""Compare typed arithmetic output polynomials of two closed source artifacts.

A computed Boolean bit gets a shared symbol only when its exact defining
polynomial and bit position match. Equality in the resulting polynomial
ring holds for every assignment to those symbols, including the actual bits.
"""
from __future__ import annotations

import subprocess
import time

from . import affine_rtl as affine
from .polynomial_rtl import PolynomialRTL, _checked_polynomial_module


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

    def primary_bit(self, bits, position, signed=False):
        bit = bits[position] if position < len(bits) else bits[-1] if signed else "0"
        driver = self.drivers.get(bit)
        if driver is None:
            return super().primary_bit([bit], 0)
        if driver not in self.bits:
            name, index = driver
            if index >= 128:
                raise affine.Unsupported('computed bit precision bound')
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
        if cell['type'] not in ('$add', '$sub', '$mul'):
            return None
        kept = 0
        for observed, produced in zip(bits, cell['connections']['Y']):
            if observed != produced:
                break
            kept += 1
        tail = bits[kept:]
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
        if not bits or not 0 < precision <= 128:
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
    if any(not 0 < w.width <= 128 for w in in_words + out_words):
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
