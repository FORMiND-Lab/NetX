"""netx.sat.structural_match: SAT-verified structural equivalence matching
between two netlists sharing primary inputs (used by ECO's frontier-copy
structural rectification, and generalizable to resubstitution / technology
mapping / logic-sharing detection)."""
from __future__ import annotations

from netx.circuit.netlist import Netlist, Word
from netx.sat.structural_match import verified_matches


def _net(name, pi_names):
    nl = Netlist(name=name)
    bits = [nl.new_net(n) for n in pi_names]
    nl.pis = list(bits)
    nl.in_words = [Word(n, [b], True) for n, b in zip(pi_names, bits)]
    return nl, dict(zip(pi_names, bits))


def test_direct_and_inverted_matches_are_found():
    a, apis = _net("a", ["x", "y"])
    o1 = a.new_net("o1")
    a.add_gate("and", o1, (apis["x"], apis["y"]))
    a.out_words = [Word("o1", [o1], False)]
    a.pos = [o1]

    b, bpis = _net("b", ["x", "y"])
    same = b.new_net("same")           # identical AND
    b.add_gate("and", same, (bpis["x"], bpis["y"]))
    inv = b.new_net("inv")             # NAND = complement of the same AND
    b.add_gate("nand", inv, (bpis["x"], bpis["y"]))
    other = b.new_net("other")         # a genuinely different function (OR)
    b.add_gate("or", other, (bpis["x"], bpis["y"]))
    b.out_words = [Word("same", [same], False), Word("inv", [inv], False),
                   Word("other", [other], False)]
    b.pos = [same, inv, other]

    m = verified_matches(a, b, lanes=8)
    assert m[same] == (o1, False)
    assert m[inv] == (o1, True)
    assert other not in m               # OR != AND on both x,y -> no match


def test_forced_net_changes_the_comparison():
    """Baselining a's target net to a constant changes what counts as a
    match -- the SAT-verify step re-encodes `forced`, it isn't a post-hoc
    filter on the unconstrained netlist."""
    a, apis = _net("a", ["x"])
    t = a.new_net("t")                  # an "undriven" net (no gate drives it)
    o = a.new_net("o")
    a.add_gate("buf", o, (t,))
    a.out_words = [Word("o", [o], False)]
    a.pos = [o]

    b, bpis = _net("b", ["x"])
    const0_like = b.new_net("const0_like")
    b.add_gate("xor", const0_like, (bpis["x"], bpis["x"]))   # always 0
    b.out_words = [Word("const0_like", [const0_like], False)]
    b.pos = [const0_like]

    # `t` has no driving gate at all (a true ECO "undriven target"): without
    # forcing it, `o = buf(t)` has no defined value and can't match anything.
    # Forcing t=0 makes o constant-0, matching const0_like (up to which of
    # the two constant-0 signals -- t itself, or o -- simulation happens to
    # key the signature to first; either is a correct witness).
    m = verified_matches(a, b, lanes=8, forced_a={t: False})
    assert const0_like in m and m[const0_like][1] is False
    assert m[const0_like][0] in (t, o)

    # forcing t=1 instead: o is constant-1, so const0_like (always 0) still
    # matches -- but now only as the COMPLEMENT of o, not equal to it. The
    # inversion flag flipping with the forced value (rather than staying
    # fixed) shows the SAT step is re-encoding `forced`, not just replaying
    # the first simulation's proposal.
    m2 = verified_matches(a, b, lanes=8, forced_a={t: True})
    assert m2[const0_like][1] is True
