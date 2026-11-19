"""Complete raw-input partitions, with exact BDD proofs of both actual words.

Control choice only changes cost. Every raw assignment to every selected bit
is mandatory and all unselected bits remain independent. No expression or
saved word-function fact is used. A local mismatch is not an artifact refutation.
"""
from __future__ import annotations
from itertools import product
import hashlib
import json
import math
import time
import numpy as np

from netx.circuit.netlist import Word
from netx.circuit.sim import simulate
from netx.poly.adders import _snapshot, view_digest
from .bdd_pair import prove_pair as prove_bdd
from .cofactor import circuit

_MAX_PROVED_VIEW_CACHE = 1024


def prove_pair(nl, timeout=30., *, max_control_bits=14, max_word_bits=9,
               leaf_seconds=20., max_nodes=500000, max_work=50000000,
               max_cache=250000, refinement_depth=0):
    """Prove the supplied actual pair only after complete timely coverage."""
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError('finite positive partition timeout required')
    if type(leaf_seconds) not in (int, float) or not math.isfinite(leaf_seconds) or leaf_seconds <= 0:
        raise ValueError('finite positive leaf timeout required')
    if type(max_control_bits) is not int or not 1 <= max_control_bits <= 14:
        raise ValueError('control domain must be bounded by 14 bits')
    if type(max_word_bits) is not int or not 1 <= max_word_bits <= 9:
        raise ValueError('partition words must be bounded by 9 bits')
    if type(refinement_depth) is not int or not 0 <= refinement_depth <= 3:
        raise ValueError('refinement depth must be0..3')
    started = time.monotonic()
    deadline = started + timeout
    r = {'status': 'unknown', 'method': 'exhaustive-actual-pair-bdd-partition',
         'complete': False, 'completed': 0, 'proved': 0, 'counterexample': None,
         'scope': 'Every selected raw assignment and every remaining independent bit of both complete local output words; no complete-artifact refutation from a free-cut mismatch.'}
    if refinement_depth:r['method']='exhaustive-actual-pair-refined-bdd-partition'
    r['refinement_depth']=refinement_depth
    chain = '0' * 64
    visited = bytearray()
    proved_views = {}
    try:
        n = _snapshot(nl)
        if len(n.out_words) != 2 or n.out_words[0].width != n.out_words[1].width:
            raise ValueError('requires two complete equal-width output words')
        if len(n.pis) > 256 or len(n.gates) > 20000:
            raise ValueError('partition input/graph bound')
        controls = []
        bits = 0
        for _, w in sorted(enumerate(n.in_words), key=lambda item: (item[1].width, item[0])):
            if w.width <= max_word_bits and bits + w.width <= max_control_bits:
                controls.append(w)
                bits += w.width
        if not controls:
            raise ValueError('no supported whole-word partition')
        planned = 1 << bits
        visited = bytearray(planned)
        r.update(view_digest=view_digest(n), planned=planned, control_bits=bits,
                 controls=[{'name': w.name, 'width': w.width} for w in controls],
                 leaf_seconds=leaf_seconds, max_nodes=max_nodes, max_work=max_work,
                 max_cache=max_cache, peak_nodes=0, total_work=0,
                 bdd_calls=0, identical_cofactors_reused=0)
        width = n.out_words[0].width
        for index, values in enumerate(product(*(range(1 << w.width) for w in controls))):
            leaf_start = time.monotonic()
            if leaf_start >= deadline:
                raise TimeoutError('shared complete-partition deadline')
            leaf_deadline = min(deadline, leaf_start + leaf_seconds)
            fixed = {w.name: v for w, v in zip(controls, values)}
            view, word = circuit(n, Word('paired_bits', list(n.pos), False), fixed)
            view.out_words = [Word('lhs', word.bits[:width], False),
                              Word('rhs', word.bits[width:], False)]
            view.pos = list(word.bits)
            view = _snapshot(view)
            cofactor_digest = view_digest(view)
            remaining = leaf_deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('cofactor preprocessing exceeded leaf deadline')
            first = proved_views.get(cofactor_digest)
            if first is not None:
                result = {'status': 'proved', 'method': 'identical-proved-cofactor',
                          'first_proved_index': first, 'view_digest': cofactor_digest,
                          'input_bits': len(view.pis), 'compared_output_bits': width}
            elif refinement_depth:
                from .bit_refine import prove_pair as refine_bdd
                result = refine_bdd(view, remaining, max_depth=refinement_depth,
                                   max_nodes=max_nodes, max_work=max_work, max_cache=max_cache)
            else:
                result = prove_bdd(view, remaining, max_nodes=max_nodes,
                                   max_work=max_work, max_cache=max_cache)
            r['bdd_calls'] += first is None
            r['completed'] += 1
            r['last_context'] = fixed
            r['last_leaf'] = result
            r['peak_nodes'] = max(r['peak_nodes'], result.get('peak_nodes', 0))
            r['total_work'] += result.get('work', 0)
            if visited[index]:
                raise ValueError('duplicate partition index')
            visited[index] = 1
            timely = time.monotonic() < leaf_deadline
            accepted = result['status'] == 'proved' and timely
            record = {'index': index, 'fixed': fixed, 'view_digest': cofactor_digest,
                      'leaf': result, 'accepted': accepted}
            chain = hashlib.sha256((chain + json.dumps(record, sort_keys=True,
                                       separators=(',', ':'))).encode()).hexdigest()
            if not accepted:
                r['reason'] = result.get('reason', 'unproved actual local cofactor') if timely else 'late local cofactor'
                if timely and result.get('counterexample') is not None:
                    values = {**result['counterexample'], **fixed}
                    assignment = {bit: np.array([(values[w.name] >> i) & 1], dtype=np.uint64)
                                  for w in n.in_words for i, bit in enumerate(w.bits)}
                    observed = simulate(n, assignment, 1)
                    outputs = [sum((int(observed[bit][0]) & 1) << i
                                   for i, bit in enumerate(w.bits)) for w in n.out_words]
                    if outputs[0] != outputs[1] and time.monotonic() < deadline:
                        r.update(status='refuted', counterexample=values,
                                 counterexample_outputs=outputs)
                    else:
                        r['reason'] = 'local counterexample did not replay timely on complete supplied graph'
                break
            if first is not None:
                r['identical_cofactors_reused'] += 1
            elif len(proved_views) < _MAX_PROVED_VIEW_CACHE:
                proved_views[cofactor_digest] = index
            r['proved'] += 1
        if (r['completed'] == r['proved'] == planned and all(visited)
                and time.monotonic() < deadline):
            r.update(status='proved', complete=True)
    except (ValueError, KeyError, TypeError, RecursionError, MemoryError, TimeoutError) as exc:
        r.update(status='unknown', complete=False, reason=type(exc).__name__ + ': ' + str(exc))
    if time.monotonic() >= deadline:
        r.update(status='unknown', complete=False, reason='late complete partition result')
    r.update(coverage_sha256=chain, visited_sha256=hashlib.sha256(visited).hexdigest(),
             seconds=time.monotonic() - started)
    return r
