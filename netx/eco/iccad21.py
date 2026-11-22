"""Compatibility name for :mod:`netx.eco.functional`.

The functional ECO engine is not specific to one contest; it repairs an
implementation so it matches a new specification, given the old one.
"""
import sys

from netx.eco import functional as _functional

sys.modules[__name__] = _functional
