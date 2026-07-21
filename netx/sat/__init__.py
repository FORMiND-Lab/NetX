"""netx.sat — SAT as a first-class NetX symbolic-reasoning infrastructure.

SAT is a symbolic decision procedure over a Boolean encoding of a netlist, so it
sits alongside NetX's other symbolic engines as a peer, not under any one task:

    netx.sat        SAT / CNF               (this package)
    netx.regress    symbolic regression
    netx.poly       polynomial rewriting
    netx.expr       e-graph extraction (egglog + ILP)

What it provides, all task-neutral:

    engine   Cnf, Tseitin (netlist→CNF), SatSolver (incremental CaDiCaL/z3)
    equiv    combinational equivalence & differing-output/bit localisation
    learn    resynthesis: support validation, minimum/greedy support search,
             exact function synthesis — "is T a function of S, and which?"
             (Resynthesizer, one target) and its joint generalisation to
             several simultaneous, interdependent targets over one SHARED
             support (JointResynthesizer) — "are T1..Tk jointly a function
             of S, and which functions?"

Task layers (functional ECO in netx.eco, word-level extraction in netx.flow)
*compose* these primitives by supplying a CareModel (or JointCareModel); the
agent layer drives either the primitives or the task interfaces.
"""

from .engine import Cnf, Tseitin, SatSolver
from .equiv import differing_bits, differing_outputs, equivalent
from .learn import (Resynthesizer, CareModel, Instance,
                    JointResynthesizer, JointCareModel, JointInstance)

__all__ = ["Cnf", "Tseitin", "SatSolver", "differing_bits", "differing_outputs",
           "equivalent", "Resynthesizer", "CareModel", "Instance",
           "JointResynthesizer", "JointCareModel", "JointInstance"]
