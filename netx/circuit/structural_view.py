"""Proved structural Verilog view of a combinational AIGER netlist.

Some proof backends read structural Verilog sources. An AIGER target can opt
into a primitive-gate Verilog view emitted from NetX's own parse. The view is
admitted only after ABC proves it equivalent to the original AIGER bytes with
inputs and outputs matched by symbol name. Evidence then binds to the view; the
receipt binds the view to the original.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import subprocess
import tempfile

from netx.circuit.aiger import parse_aiger
from netx.verify.cec import ABC, YOSYS, netlist_to_verilog


def aiger_structural_view(path, word_spec=None, timeout=300.0):
    path = Path(path)
    raw = path.read_bytes()
    nl = parse_aiger(str(path), word_spec)
    text = netlist_to_verilog(nl, nl.out_words, 'top')
    with tempfile.TemporaryDirectory(prefix='netx-structural-view-') as directory:
        root = Path(directory)
        (root / 'original.aig').write_bytes(raw)
        (root / 'view.v').write_text(text)
        subprocess.run([YOSYS, '-Q', '-q', '-p', 'read_verilog view.v; hierarchy -check -top top; flatten; '
                        'aigmap; opt_clean; write_aiger -symbols view.aig'],
                       cwd=root, check=True, capture_output=True, timeout=timeout)
        done = subprocess.run([ABC, '-c', 'cec -n original.aig view.aig'], cwd=root, capture_output=True,
                              text=True, timeout=timeout)
    verdict = (done.stdout + done.stderr).strip().splitlines()[-1:] or ['']
    if done.returncode != 0 or 'Networks are equivalent' not in verdict[0]:
        raise ValueError('structural view was not proved equivalent to the AIGER source: ' + verdict[0][:300])
    receipt = {'kind': 'aiger-structural-view', 'original_sha256': hashlib.sha256(raw).hexdigest(),
               'view_sha256': hashlib.sha256(text.encode()).hexdigest(),
               'bridge': 'ABC cec -n (inputs/outputs matched by symbol name)', 'verdict': verdict[0],
               'scope': 'all combinational outputs of the original AIGER'}
    return text, receipt
