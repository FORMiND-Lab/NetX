"""LOCA (LOgic Cone Attack) verified netlist-to-RTL recovery baseline.

Implements the 3-stage methodology of Efe et al., "Verified Netlist-to-RTL
Recovery with LLM Agents" (arXiv:2611.25324):
  - Stage A (`cones.py`): deterministic structural register grouping and
    register-group logic cone extraction (>600-gate carry-preserving splits).
  - Stage B (`pipeline.py` + `codex_runner.py` + `verify.py`): parallel per-cone
    LLM rewriting in isolated sandboxes with formal equivalence checking (CEC
    with reachable-state SEC fallback) and counterexample retries.
  - Stage C (`pipeline.py` + `verify.py` + `metrics.py`): hierarchical assembly,
    iterative module merging (up to 8 rounds), cleanup, minimum-operator
    candidate selection, whole-design formal SEC, and independent co-simulation.
"""

from .metrics import (
    LIFT_THRESHOLD_PCT,
    CompressionMetrics,
    OperatorMetrics,
    compare_candidate_rank,
    compute_compression,
    count_all_operators,
    count_bool_operators,
)
from .resources import ResourceGuardError, check_host_health, run_safe

__all__ = [
    "CompressionMetrics",
    "LIFT_THRESHOLD_PCT",
    "OperatorMetrics",
    "ResourceGuardError",
    "check_host_health",
    "compare_candidate_rank",
    "compute_compression",
    "count_all_operators",
    "count_bool_operators",
    "run_safe",
]
