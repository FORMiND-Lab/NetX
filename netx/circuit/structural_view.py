"""Proved structural Verilog view of a combinational AIGER netlist.

Some proof backends read structural Verilog sources. An AIGER target can opt
into a primitive-gate Verilog view emitted from NetX's own parse. The view is
admitted only after ABC proves it equivalent to the original AIGER bytes with
inputs and outputs matched by symbol name (ABC cec default matching). Evidence then binds to the view; the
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
        original = 'original' + path.suffix
        (root / original).write_bytes(raw)
        (root / 'view.v').write_text(text)
        conversion = None
        if path.suffix == '.aag':
            # ABC reads binary AIGER only; Yosys's own reader converts the bytes.
            subprocess.run([YOSYS, '-Q', '-q', '-p', f'read_aiger -module_name top {original}; '
                            'write_aiger -symbols original.aig'],
                           cwd=root, check=True, capture_output=True, timeout=timeout)
            original, conversion = 'original.aig', 'Yosys read_aiger/write_aiger -symbols (ASCII to binary)'
        subprocess.run([YOSYS, '-Q', '-q', '-p', 'read_verilog view.v; hierarchy -check -top top; flatten; '
                        'aigmap; opt_clean; write_aiger -symbols view.aig'],
                       cwd=root, check=True, capture_output=True, timeout=timeout)
        # Name matching needs the same named inputs and outputs on both sides.
        signature = lambda n: sorted((w.name, w.width, w.is_input) for w in n.in_words + n.out_words)
        if signature(parse_aiger(str(root / 'view.aig'))) != signature(nl):
            raise ValueError('structural view changed the named interface')
        # ABC cec matches CIs/COs by name by default (-n would switch to order).
        done = subprocess.run([ABC, '-c', f'cec {original} view.aig'], cwd=root, capture_output=True,
                              text=True, timeout=timeout)
    verdict = (done.stdout + done.stderr).strip().splitlines()[-1:] or ['']
    if done.returncode != 0 or 'Networks are equivalent' not in verdict[0]:
        raise ValueError('structural view was not proved equivalent to the AIGER source: ' + verdict[0][:300])
    receipt = {'kind': 'aiger-structural-view', 'original_sha256': hashlib.sha256(raw).hexdigest(),
               'view_sha256': hashlib.sha256(text.encode()).hexdigest(),
               'bridge': 'ABC cec (inputs/outputs matched by symbol name)', 'verdict': verdict[0],
               'scope': 'all combinational outputs of the original AIGER', 'original_conversion': conversion}
    return text, receipt
