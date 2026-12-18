"""NetX sequential netlist-to-RTL analysis, word-lifting, probing, and LCF proof kernel (`netx.seq`).

Combines deterministic 0-token structural/algebraic analysis (DANA/WordRev
register grouping, LSB->MSB bit ordering, mux/enable/predicate/counter/shift
detection, algebraic cone folding, and word-level pre-lifting) with an LCF-style
trusted sequential equivalence kernel (`SEQ_DIRECT_IND`, `SEQ_TRANS`, `SEQ_REFACTOR`)
and pure-Python white-box probes (`inspect_cone`, `check_cone_equiv`, `extract_cone_table`,
`run_sim_diff`, `run_step_diff`).
"""

from .analyze import SequentialDossier, analyze_sequential_netlist
from .bijection import BijectionOutcome, diagnose_step_bijection, try_bijection_inductive_proof
from .kernel import (
    GoldArtifacts,
    SeqCertificate,
    SeqProofResult,
    certify_control_refactor,
    prepare_gold_cache,
    prove_seq_direct,
    prove_seq_trans,
    prove_seq_with_chain,
)
from .probes import (
    check_cone_equiv,
    extract_cone_table,
    inspect_cone,
    run_sim_diff,
    run_step_diff,
)
from .wordlift import WordLiftResult, wordlift_netlist

__all__ = [
    "BijectionOutcome",
    "GoldArtifacts",
    "SeqCertificate",
    "SeqProofResult",
    "SequentialDossier",
    "WordLiftResult",
    "analyze_sequential_netlist",
    "certify_control_refactor",
    "check_cone_equiv",
    "diagnose_step_bijection",
    "extract_cone_table",
    "inspect_cone",
    "prepare_gold_cache",
    "prove_seq_direct",
    "prove_seq_trans",
    "prove_seq_with_chain",
    "run_sim_diff",
    "run_step_diff",
    "try_bijection_inductive_proof",
    "wordlift_netlist",
]
