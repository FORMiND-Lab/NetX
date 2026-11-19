"""Native global BDD check of the complete difference between two bit words."""
from hashlib import sha256
from pathlib import Path
import subprocess
import tempfile
import time

from netx.circuit.netlist import Word
from netx.poly.adders import _snapshot, view_digest
from netx.verify.bdd_pair import variable_order
from netx.verify.cec import ABC, YOSYS
from netx.verify.sca import write_aag


_NODE_LIMIT = 600_000


def prove_pair(pair, timeout):
    """Accept only a complete one-output miter collapsed to literal zero."""
    start = time.monotonic()
    deadline = start + timeout
    report = {'status': 'unknown', 'complete': False, 'method': 'exact-actual-pair-abc-cudd',
              'source_view_digest': view_digest(pair), 'input_bits': len(pair.pis),
              'compared_output_bits': None, 'bdd_node_limit': _NODE_LIMIT}

    def run(cmd, root):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError('native BDD deadline')
        checked = subprocess.run(cmd, cwd=root, capture_output=True, timeout=left, check=True)
        return (checked.stdout + checked.stderr).decode(errors='replace')

    try:
        left, right = pair.out_words
        if not left.width or left.width != right.width:
            raise ValueError('requires two complete equal-width outputs')
        ordered = variable_order(pair, 'control-first-output-support')
        if len(ordered) != len(pair.pis) or set(ordered) != set(pair.pis):
            raise ValueError('native BDD order must cover the independent inputs')
        miter = _snapshot(pair)
        differences = []
        for a, b in zip(left.bits, right.bits, strict=True):
            bit = miter.new_net()
            miter.add_gate('xor', bit, (a, b))
            differences.append(bit)
        mismatch = miter.new_net()
        miter.add_gate('or', mismatch, tuple(differences))
        output = Word('difference', [mismatch], False)
        miter.out_words = [output]
        miter.pos = output.bits
        with tempfile.TemporaryDirectory(prefix='netx-native-bdd-') as work:
            root = Path(work)
            write_aag(miter, [Word('ordered', ordered, True)], output, 0, root / 'miter.aag')
            run([YOSYS, '-q', '-p', 'read_aiger miter.aag; write_aiger miter.aig'], root)
            binary = (root / 'miter.aig').read_bytes()
            command = f'read_aiger miter.aig; collapse -B {_NODE_LIMIT} -r; strash; write_aiger result.aig'
            detail = run([ABC, '-c', command], root)
            collapsed = (root / 'result.aig').read_bytes()
            header, literal, *_ = collapsed.split(b'\n', 2)
            inputs = len(ordered)
            if header.split() != [b'aig', str(inputs).encode(), str(inputs).encode(), b'0', b'1', b'0'] or literal != b'0':
                raise ValueError('native BDD miter did not collapse to zero')
            if time.monotonic() >= deadline:
                raise TimeoutError('late native BDD result')
            report.update(status='proved', complete=True, compared_output_bits=left.width,
                          variable_order=ordered, miter_aig_sha256=sha256(binary).hexdigest(),
                          collapsed_aig_sha256=sha256(collapsed).hexdigest(), detail=detail[-500:])
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as error:
        report['reason'] = f'{type(error).__name__}: {error}'[:800]
    return dict(report, seconds=time.monotonic()-start)
