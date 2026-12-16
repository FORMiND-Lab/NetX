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
from .kernel import (
    GoldArtifacts,
    SeqCertificate,
    SeqProofResult,
    certify_control_refactor,
    prepare_gold_cache,
    prove_seq_direct,
    prove_seq_trans,
)
from .pipeline import NetxSeqResult, run_netx_seq_pipeline
from .toolbox import render_toolbox_script
from .wordlift import WordLiftResult, wordlift_netlist

__all__ = [
    "GoldArtifacts",
    "NetxSeqResult",
    "SeqCertificate",
    "SeqProofResult",
    "SequentialDossier",
    "WordLiftResult",
    "analyze_sequential_netlist",
    "certify_control_refactor",
    "prepare_gold_cache",
    "prove_seq_direct",
    "prove_seq_trans",
    "render_toolbox_script",
    "run_netx_seq_pipeline",
    "wordlift_netlist",
]
