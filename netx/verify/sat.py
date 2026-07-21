"""Backward-compat shim. The SAT engine now lives in netx.sat.engine as a
first-class symbolic-reasoning primitive (peer of symbolic regression / poly /
egraph), no longer tied to the verify layer."""
from ..sat.engine import Cnf, Tseitin, SatSolver  # noqa: F401
