"""General-purpose gate-level structural provenance & hardware security audit subsystem.

Provides zero-name-loss original-gate provenance graphs, fast vectorized simulation,
0-token structural/functional anomaly & trigger-payload analyzers, and formal
subcircuit equivalence checking (ABC CEC / NetX SCA Arisca / Yosys SAT) without
modifying NetX's combinational/sequential reverse-engineering pipeline.
"""

from .graph import Gate, GateGraph, PortDecl, RegisterGroup, parse_gate_netlist
from .analyzers import build_audit_dossier
from .verify import (
    AuditManager,
    AuditSession,
    audit_batch_calls,
    audit_cone_behavior,
    audit_equiv_subcircuit,
    audit_export_gates,
    audit_trigger_witness,
)

__all__ = [
    "AuditManager",
    "AuditSession",
    "Gate",
    "GateGraph",
    "PortDecl",
    "RegisterGroup",
    "audit_batch_calls",
    "audit_cone_behavior",
    "audit_equiv_subcircuit",
    "audit_export_gates",
    "audit_trigger_witness",
    "build_audit_dossier",
    "parse_gate_netlist",
]
