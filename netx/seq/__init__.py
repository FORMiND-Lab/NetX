"""NetX dedicated sequential netlist-to-RTL recovery toolkit (`netx.seq`).

Combines deterministic 0-token structural/algebraic analysis (DANA/WordRev
register grouping, LSB->MSB bit ordering, mux/enable/predicate/counter/shift
detection, and compact algebraic expression folding) with an adaptive
single-session warm Codex recovery workflow equipped with fast local cone
verification (`check-cone`), truth-table extraction (`table`), and operator
hotspot feedback (`verify`), escalating automatically to LOCA partitioned cone
recovery only when single-session recovery does not converge.
"""

from .analyze import SequentialDossier, analyze_sequential_netlist
from .pipeline import NetxSeqResult, run_netx_seq_pipeline
from .toolbox import render_toolbox_script

__all__ = [
    "NetxSeqResult",
    "SequentialDossier",
    "analyze_sequential_netlist",
    "render_toolbox_script",
    "run_netx_seq_pipeline",
]
