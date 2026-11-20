"""Check the signed-copy ECO material bound with original primary-input donors."""

from __future__ import annotations

import argparse
from hashlib import sha256
from itertools import combinations
import json
from pathlib import Path
from time import monotonic

from pysat.solvers import Cadical195, Glucose4

from benchmarks.eco_cut_cap import load_originals
from benchmarks.eco_unit_lower_bound import _one_donor, _validate_sample, build_query, encode
from benchmarks.public_artifacts import FRAMEWORK
from netx.circuit.sim import sim_words
from netx.sat.engine import Cnf
from netx.verify.raw_eco import gate_lanes, port_bits, scalar_graph
from netx.verify.source_patch import _interface


SOLVERS = {solver.__name__: solver for solver in (Cadical195, Glucose4)}
PUBLISHED = FRAMEWORK / "eco-test09-witnesses-278.json"


def _query(g1, r2, samples, primary):
    lanes, bits, named = gate_lanes(g1)
    input_ports = port_bits(g1, "input")
    output_ports = port_bits(g1, "output")
    if _interface(g1) != _interface(r2):
        raise ValueError("raw G1/R2 interface mismatch")
    for sample in samples:
        _validate_sample(sample, input_ports)
    goal, _ = scalar_graph(r2)
    expected = sim_words(goal, {name: [row[name] for row in samples] for name in input_ports})

    cnf = Cnf()
    zero = cnf.new_var()
    cnf.set_const(zero, False)
    materials = [*sorted(primary), "0"]
    donors = [_one_donor(cnf, sorted(primary)) for _ in range(min(3, len(materials)))]
    for choices in donors:
        cnf.set_const(choices["1"], False)
    # Old PI values are independent of all repairs. Sort the selected roots.
    # Unused slots can select spare distinct materials and have no fanout.
    for first, second in zip(donors, donors[1:]):
        for index, earlier in enumerate(materials):
            for later in materials[:index + 1]:
                cnf.add([-first[earlier], -second[later]])
    taps = {bit: [cnf.new_var() for _ in range(2 * len(donors))] for bit in named}
    for choices in taps.values():
        for left, right in combinations(choices, 2):
            cnf.add([-left, -right])
    for index, sample in enumerate(samples):
        old = {bit: cnf.new_var() for bit in bits if bit not in primary}
        old.update({"0": zero, "1": -zero})
        old.update({bit: -zero if sample[name] >> i & 1 else zero
                    for name, pins in input_ports.items() for i, bit in enumerate(pins)})
        roots = []
        for choices in donors:
            root = cnf.new_var()
            roots.extend((root, -root))
            for donor in materials:
                cnf.add([-choices[donor], root if old[donor] == -zero else -root])
        live = dict(old)
        for bit, choices in taps.items():
            after = live[bit] = cnf.new_var()
            before = old[bit]
            cnf.add([*choices, -after, before])
            cnf.add([*choices, after, -before])
            for flag, value in zip(choices, roots, strict=True):
                cnf.add([-flag, -after, value])
                cnf.add([-flag, after, -value])
        encode(cnf, lanes, old, live)
        for name, pins in output_ports.items():
            for i, bit in enumerate(pins):
                cnf.set_const(live[bit], bool(expected[name][index] >> i & 1))
    return cnf, len(named)


def _general_query(g1, r2, samples, primary):
    def only_primary_material(cnf, donors, _taps, _table):
        for choices in donors:
            for bit, selector in choices.items():
                if type(bit) is int and bit not in primary:
                    cnf.set_const(selector, False)

    return build_query(g1, r2, samples, 3, family="unary", root_constraints=only_primary_material)


def load_test09_samples(receipt_path):
    """Bind the distinct saved assignments to the original test09 inputs."""
    receipt_bytes = receipt_path.read_bytes()
    receipt = json.loads(receipt_bytes)
    if receipt["case"] != "test09" or receipt["schema"] != "netx.eco-counterexamples.v1":
        raise ValueError("expected the original-source test09 counterexample receipt")
    _, sources, raw = load_originals(receipt["case"])
    if receipt["source_sha256"] != sources:
        raise ValueError("receipt does not bind the original G1 and R2")
    samples = list(receipt["initial_samples"])
    samples.extend(witness["inputs"] for row in receipt["candidates"] for witness in row["counterexamples"])
    if not samples or len({tuple(sorted(sample.items())) for sample in samples}) != len(samples):
        raise ValueError("expected distinct original-input assignments")
    return sources, raw, samples, sha256(receipt_bytes).hexdigest()


def check(receipt_path, solvers, encoding):
    sources, raw, samples, receipt_sha = load_test09_samples(receipt_path)
    primary = {bit for pins in port_bits(raw["g1.v"], "input").values() for bit in pins}

    build = _query if encoding == "direct" else _general_query
    cnf, named = build(raw["g1.v"], raw["r2.v"], samples, primary)
    digest = sha256(f"p cnf {cnf.nvars} {len(cnf.clauses)}\n".encode())
    for clause in cnf.clauses:
        digest.update((" ".join(map(str, clause)) + " 0\n").encode())
    results = {}
    for name in solvers:
        start = monotonic()
        with SOLVERS[name](bootstrap_with=cnf.clauses) as solver:
            satisfiable = solver.solve()
        results[name] = {"satisfiable": satisfiable, "seconds": monotonic() - start}
    return {
        "case": "test09",
        "source_sha256": sources,
        "witness_receipt_sha256": receipt_sha,
        "scope": "at most three signed-copy roots from original primary-input bits or literals",
        "primary_input_bits": len(primary),
        "named_repair_sites": named,
        "sample_count": len(samples),
        "encoding": encoding,
        "variables": cnf.nvars,
        "clauses": len(cnf.clauses),
        "dimacs_sha256": digest.hexdigest(),
        "solvers": results,
        "status": "excluded" if all(row["satisfiable"] is False for row in results.values()) else "open",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", type=Path, default=PUBLISHED)
    parser.add_argument("--solver", choices=SOLVERS, action="append")
    parser.add_argument("--encoding", choices=("direct", "general"), default="direct")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    result = check(args.receipt, args.solver or SOLVERS, args.encoding)
    encoded = json.dumps(result, indent=2) + "\n"
    if args.out:
        args.out.write_text(encoded)
    print(encoded, end="")


if __name__ == "__main__":
    main()
