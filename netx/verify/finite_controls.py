"""Bounded exhaustive control partitions with exact AIG-pair proof reuse.

All selected input values are visited. Each remaining data domain is proved
universally by CEC. Missing leaves, timeouts and non-equivalent backend reports
return no proof; they are not propagated as counterexamples to a legal domain.
"""
from __future__ import annotations
import hashlib
import itertools
import json
import math
from pathlib import Path
import subprocess
import tempfile
import time

from netx.expr import ast
from .cofactor import circuit, specialize
from .diagnostics import emit

MAX_CONTROL_BITS = 10
MAX_WORD_BITS = 5
MAX_LEAF_SECONDS = 30.0
MAX_CACHE_BYTES = 16 << 20
MAX_AIG_BYTES = 64 << 20
MIN_SECONDS_PER_CASE = 0.25



DIRECT_PROBE_SECONDS = 2.0


def _direct_probe(nl, po, expr, signed, budget, workdir):
    """Try the complete raw-input CEC before paying for many partitions.

    Only a timely universal proof is accepted. Unknown/error/cex are inconclusive
    here, since an unrestricted counterexample may be outside a caller's legal
    input domain. Preparation and cleanup share the same small probe deadline.
    """
    from .cec import _to_aig, _abc_cec, netlist_to_verilog
    started = time.monotonic()
    deadline = started + budget
    observation = emit('direct-control-probe', status='unknown', budget_seconds=budget,
                       proof_scope='all raw inputs, before finite control enumeration')

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('direct control probe deadline')
        return left

    try:
        with tempfile.TemporaryDirectory(prefix='netx-control-probe-', dir=workdir) as tmp:
            root = Path(tmp)
            va, vb, aa, ab = (root/n for n in ('original.v','candidate.v','probe-original.aig','probe-candidate.aig'))
            va.write_text(netlist_to_verilog(nl, [po], 'top'))
            vb.write_text(ast.expr_to_verilog('top', nl.in_words,
                                             {po.name:(expr,po.width,False)}, signed))
            _to_aig(str(va), str(aa), 'top', remaining())
            _to_aig(str(vb), str(ab), 'top', remaining())
            if max(aa.stat().st_size, ab.stat().st_size) > MAX_AIG_BYTES:
                raise ValueError('direct control probe AIG size limit')
            status, detail = _abc_cec(str(aa), str(ab), remaining())
            observation.update(backend_status=status, backend_detail=detail[-500:])
        remaining()  # Includes preparation, backend and temporary-file cleanup.
        if status == 'equiv':
            observation['status'] = 'equiv'
            return True
        return False
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        observation['reason'] = f'{type(exc).__name__}: {exc}'[:500]
        return False
    finally:
        observation['seconds'] = time.monotonic() - started


def prove(nl, po, expr, signed, timeout, workdir=None, *, probe=True):
    """Return a method only after complete, timely universal branch coverage."""
    used = ast.variables(expr)
    controls = [w for w in nl.in_words if w.name in used and w.width <= MAX_WORD_BITS]
    bits = sum(w.width for w in controls)
    flat = [b for w in nl.in_words for b in w.bits]
    valid_interface = (len({w.name for w in nl.in_words}) == len(nl.in_words)
                       and len(flat) == len(set(flat)) == len(nl.pis)
                       and set(flat) == set(nl.pis) and all(w.width > 0 for w in nl.in_words))
    if (not valid_interface or not 5 <= bits <= MAX_CONTROL_BITS
            or isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        emit('eligibility', stage='finite-control-partitions', status='unsupported',
             reason='requires distinct complete input words, 5..10 selected bits, and a finite positive budget',
             selected_bits=bits)
        return None
    count = 1 << bits
    threshold = count * MIN_SECONDS_PER_CASE
    if timeout < threshold:
        emit('eligibility', stage='finite-control-partitions', status='skipped',
             planned_cases=count, scheduling_threshold_seconds=threshold,
             reason='budget below the scheduling heuristic; this threshold is not a completion guarantee')
        return None
    from .cec import _to_aig, _abc_cec, netlist_to_verilog
    started = time.monotonic()
    deadline = started + timeout
    # The probe consumes this stage's budget; it never extends the deadline.
    if probe and _direct_probe(nl, po, expr, signed, min(DIRECT_PROBE_SECONDS, timeout / 10), workdir):
        if time.monotonic() < deadline:
            return 'abc'
        return None
    observation = emit('partition-coverage', stage='finite-control-partitions', status='unknown',
                       controls=[{'name':w.name,'width':w.width} for w in controls],
                       planned_cases=count, completed_cases=0, proved_cases=0,
                       cec_calls=0, exact_aig_cache_hits=0, budget_seconds=timeout,
                       cache_limit_bytes=MAX_CACHE_BYTES,
                       proof_scope='every selected raw input assignment; all remaining data inputs universal; no legal-input assumptions')
    proof_cache = {}
    candidate_cache = {}
    cache_bytes = 0
    chain = '0' * 64

    def remaining():
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('finite-control partition deadline')
        return left

    def aig_bytes(path):
        if path.stat().st_size > MAX_AIG_BYTES:
            raise ValueError('finite-control AIG size limit')
        return path.read_bytes()

    try:
        with tempfile.TemporaryDirectory(prefix='netx-finite-controls-', dir=workdir) as tmp:
            root = Path(tmp)
            va, vb, aa, ab = (root/n for n in ('original.v','candidate.v','original.aig','candidate.aig'))
            for index, values in enumerate(itertools.product(*(range(1 << w.width) for w in controls))):
                remaining()
                fixed = dict(zip((w.name for w in controls), values))
                interpreted = {w.name:v-(1 << w.width) if w.name in signed and w.width > 1 and v >> (w.width-1) else v
                               for w,v in zip(controls,values)}
                view, target = circuit(nl, po, fixed)
                leaf = specialize(expr, interpreted)
                candidate = ast.expr_to_verilog('top', view.in_words,
                                                {target.name:(leaf,target.width,False)}, signed-set(fixed))
                va.write_text(netlist_to_verilog(view,[target],'top'))
                vb.write_text(candidate)
                _to_aig(str(va),str(aa),'top',min(MAX_LEAF_SECONDS,remaining()))
                if candidate in candidate_cache:
                    b = candidate_cache[candidate]
                    ab.write_bytes(b)
                else:
                    _to_aig(str(vb),str(ab),'top',min(MAX_LEAF_SECONDS,remaining()))
                    b = aig_bytes(ab)
                    charge = len(candidate.encode()) + len(b)
                    if cache_bytes + charge <= MAX_CACHE_BYTES:
                        candidate_cache[candidate] = b
                        cache_bytes += charge
                a = aig_bytes(aa)
                pair = (hashlib.sha256(a).hexdigest(),hashlib.sha256(b).hexdigest())
                cached = proof_cache.get(pair)
                reused = None
                if cached is not None and cached[0] == a and cached[1] == b:
                    status, log, reused = 'equiv', '', cached[2]
                    observation['exact_aig_cache_hits'] += 1
                else:
                    observation['cec_calls'] += 1
                    status, log = _abc_cec(str(aa),str(ab),min(MAX_LEAF_SECONDS,remaining()))
                    if status == 'equiv' and cache_bytes + len(a) + len(b) <= MAX_CACHE_BYTES:
                        proof_cache[pair] = (a,b,index)
                        cache_bytes += len(a) + len(b)
                observation['completed_cases'] += 1
                record = {'index':index,'fixed':fixed,'aig_pair_sha256':pair,'status':status,'reused_case':reused}
                chain = hashlib.sha256((chain+json.dumps(record,sort_keys=True,separators=(',',':'))).encode()).hexdigest()
                observation.update(coverage_digest=chain, cache_bytes=cache_bytes)
                if status != 'equiv':
                    observation.update(reason='a branch was not proved', failed_case=fixed,
                                       backend_status=status, backend_detail=log[-500:])
                    return None
                observation['proved_cases'] += 1
                remaining()  # A late backend success is not admitted.
        remaining()  # Includes preprocessing, Python work and temporary-file cleanup.
        if observation['proved_cases'] != count:
            return None
        observation.update(status='equiv', complete_coverage=True)
        return (f'exhaustive-finite-controls({bits} bits, {count} cases; '
                f"{observation['cec_calls']} ABC checks, {observation['exact_aig_cache_hits']} exact AIG reuses)")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        observation.update(reason=f'{type(exc).__name__}: {exc}'[:500])
        return None
    finally:
        observation['seconds'] = time.monotonic() - started
