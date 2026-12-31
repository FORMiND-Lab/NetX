"""General-purpose gate-level structural provenance & hardware security audit subsystem.

Provides zero-name-loss original-gate provenance graphs, fast vectorized simulation,
0-token structural/functional anomaly & trigger-payload analyzers, and formal
subcircuit equivalence checking (ABC CEC / NetX SCA Arisca / Yosys SAT) without
modifying NetX's combinational/sequential reverse-engineering pipeline.
"""

from .graph import Gate, GateGraph, PortDecl, RegisterGroup, parse_gate_netlist
from .analyzers import build_audit_dossier
from .semantic import (
    DesignInterface,
    SemanticAuditManager,
    SemanticAuditSession,
    audit_verify_invariant,
    audit_verify_invariants_batch,
)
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
    "DesignInterface",
    "Gate",
    "GateGraph",
    "PortDecl",
    "RegisterGroup",
    "SemanticAuditManager",
    "SemanticAuditSession",
    "audit_batch_calls",
    "audit_cone_behavior",
    "audit_equiv_subcircuit",
    "audit_export_gates",
    "audit_trigger_witness",
    "audit_verify_invariant",
    "audit_verify_invariants_batch",
    "build_audit_dossier",
    "parse_gate_netlist",
]
