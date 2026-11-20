"""Bounded, original-source exclusion of ECO repairs costing at most one."""
from __future__ import annotations

from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

from netx.eco.constant_repair import _values
from netx.eco.shared_material import _output_cut_masks
from netx.eco.shared_program import encode, selectors
from netx.sat.engine import Cnf, SatSolver, Tseitin
from netx.sat.equiv import _shared_pi, sample_differences
from netx.verify.raw_eco import raw_module, scalar_graph
from netx.verify.source_patch import _interface


def _exclude(g1, r2, named, samples, check):
    # One material unit covers one old driver or one Boolean constant.
    # Unary gates and arbitrary signed fanouts cost no further material.
    # The selector model includes every named site and rejects cycles.
    layout = Cnf()
    program = selectors(layout, g1, named, named, 1, 0, 1, check,
                        max_repairs=len(named))
    enc = Tseitin()
    names, original, reference = _shared_pi(enc, g1, r2)
    check_program = selectors(enc.cnf, g1, named, named, 1, 0, 1, check,
                              max_repairs=len(named))
    patched = encode(enc.cnf, check_program, original, g1, named, named, check)
    golden = enc.encode(r2, reference)
    outputs = {w.name: w for w in r2.out_words}
    differences = []
    for word in g1.out_words:
        for left, right in zip(word.bits, outputs[word.name].bits, strict=True):
            flag = enc.cnf.new_var()
            enc.cnf.gate_xor2(flag, patched[left], golden[right])
            differences.append(flag)
    enc.cnf.add(differences)
    with ExitStack() as cleanup:
        learner = SatSolver(layout)
        cleanup.callback(learner.close)
        checker = SatSolver(enc.cnf)
        cleanup.callback(checker.close)
        zero = learner.new_var()
        learner.set_const(zero, False)
        seen = set()
        cones = set()
        masks = _output_cut_masks(g1, named, check)

        def add_sample(sample):
            key = tuple(sorted(sample.items()))
            if key in seen:
                return False
            seen.add(key)
            samples.append(sample)
            inputs = {bit: -zero if sample[word.name] & (1 << lane) else zero
                      for word in g1.in_words for lane, bit in enumerate(word.bits)}
            fitted = encode(learner, program, inputs, g1, named, named, check)
            old, wanted = _values(g1, sample), _values(r2, sample)
            for word in g1.out_words:
                difference = old[word.name][0] ^ wanted[word.name][0]
                for lane, bit in enumerate(word.bits):
                    learner.set_const(fitted[bit], bool(wanted[word.name][0] & (1 << lane)))
                    if difference & (1 << lane) and masks[bit] not in cones:
                        mask = masks[bit]
                        cones.add(mask)
                        # An unchanged original output cone cannot change its value.
                        learner.add([program['selected'][n] for i, n in enumerate(named)
                                     if mask & (1 << i)])
            return True

        add_sample({word.name: 0 for word in g1.in_words})
        add_sample({word.name: (1 << word.width) - 1 for word in g1.in_words})
        for row in sample_differences(g1, r2, max_witnesses=16)['witnesses']:
            check()
            add_sample(row['inputs'])
        for _ in range(64):
            check()
            state = learner.solve(conflicts=12_000)
            check()
            if state is False:
                return True
            if state is None:
                continue
            settings = [var if learner.value(other) else -var
                        for var, other in zip(check_program['choices'], program['choices'], strict=True)]
            different = checker.solve(settings, conflicts=12_000)
            check()
            if different is not True:
                return False
            witness = {word.name: sum(int(checker.value(names[word.name, i])) << i
                                      for i in range(word.width))
                       for word in g1.in_words}
            if not add_sample(witness):
                return False
    return False


def prove(folder: Path, budget_s: float, deadline_monotonic: float):
    started = monotonic()
    deadline = min(started + budget_s, deadline_monotonic)
    samples = []
    report = {'status': 'unknown', 'excluded_max_cost': None,
              'method': 'raw-source-complete-unit-material-sat', 'samples': samples}

    def remaining():
        time = deadline - monotonic()
        if time <= 0:
            raise TimeoutError('unit-cost proof deadline')
        return time

    try:
        sources = {name: sha256((folder / name).read_bytes()).hexdigest()
                   for name in ('g1.v', 'r2.v')}
        report['source_sha256'] = sources
        with TemporaryDirectory(prefix='netx-eco-unit-bound-') as work:
            modules = {}
            for name in sources:
                scratch = Path(work) / name
                scratch.mkdir()
                modules[name], _ = raw_module(folder / name, scratch, remaining)
        left, right = modules['g1.v'], modules['r2.v']
        if _interface(left) != _interface(right):
            raise ValueError('raw G1/R2 interface mismatch')
        g1, named = scalar_graph(left)
        r2, _ = scalar_graph(right)
        if (not g1.in_words or not g1.out_words or not 1 <= len(named) <= 512
                or set(named) - (set(g1.pis) | set(g1.driver_map()))
                or max(len(g1.gates), len(r2.gates)) > 4096):
            raise ValueError('outside the bounded complete unit-cost audit')
        report['modeled_original_bits'] = len(named)
        excluded = _exclude(g1, r2, named, samples, remaining)
        if any(sha256((folder / name).read_bytes()).hexdigest() != digest
               for name, digest in sources.items()):
            raise ValueError('original inputs changed during the proof')
        remaining()
        if excluded:
            report.update(status='excluded', excluded_max_cost=1)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        report['reason'] = f'{type(error).__name__}: {error}'[:400]
    return dict(report, seconds=monotonic() - started)
