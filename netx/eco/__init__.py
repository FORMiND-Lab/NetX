"""Functional ECO (Engineering Change Order) on gate-level netlists.

Same NetX machinery as word-level function extraction, retargeted: instead of
"find a minimal expression over the input words that matches a PO", the ECO
task is "find a minimal patch function over the implementation's existing
signals that, spliced at a target net, makes the patched implementation
equivalent to the golden spec".  The three ingredients are exactly the
kernel's observe / abstract / verify:

  * observe  — bit-parallel simulation of both netlists (netx.circuit.sim),
               with a net *forced* to a candidate value to read the
               rectification function (Session.rectify);
  * abstract — synthesize the smallest patch over existing signals that
               realizes that function on its care set (Session.synthesize);
  * verify   — CEC the patched implementation against the golden spec.

Reference: ICCAD 2021 CAD Contest Problem A, "Functional ECO with Behavioral
Change Guidance" (the RTL guidance is a future hook for target/candidate
selection; this PoC localizes from the netlists).
"""

from .session import EcoSession, Patch

__all__ = ["EcoSession", "Patch"]
