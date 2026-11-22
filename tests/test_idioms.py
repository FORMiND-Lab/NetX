"""General RTL idioms: hypothesis matching and complete proved artifacts."""
import random
import shutil
import subprocess

import pytest

from netx.regress.idioms import arbitration, library, lookup_table, matches, shifts, unary, vectors


def by_name(cands):
    return {c.name: c for c in cands}


def test_idiom_semantics_match_reference_definitions():
    u = by_name(unary('a', 8, 4))
    assert u['popcount'].evaluate({'a': 0b1011_0001}) == 4
    assert u['highest_set_index/empty=zero'].evaluate({'a': 0b0010_0100}) == 5
    assert u['lowest_set_index/empty=width'].evaluate({'a': 0}) == 8
    assert u['leading_zero_count'].evaluate({'a': 1}) == 7
    assert u['decode'].evaluate({'a': 5}) == 1 << 5
    assert u['bit_reverse'].evaluate({'a': 0b0000_0011}) == 0b1100_0000
    s = by_name(shifts('d', 8, 's', 3))
    assert s['rotate_left'].evaluate({'d': 0b1000_0001, 's': 1}) == 0b0000_0011
    assert s['rotate_right'].evaluate({'d': 0b1000_0001, 's': 1}) == 0b1100_0000
    assert s['shift_right_arith'].evaluate({'d': 0b1000_0000, 's': 2}) == 0b1110_0000
    rr = by_name(arbitration('req', 4, 'ptr'))['round_robin_grant']
    assert rr.evaluate({'req': 0b0101, 'ptr': 0b0010}) == 0b0100  # first request at/after pointer
    assert rr.evaluate({'req': 0b0001, 'ptr': 0b1000}) == 0b0001  # wraps around


def test_matching_finds_offsets_and_rejects_wrong_idioms():
    rng = random.Random(1)
    envs = vectors({'a': 4}, rng)
    decode = by_name(unary('a', 4, 8))['decode']
    high = [(1 << e['a']) >> 8 & 0xFF for e in envs]
    assert matches(decode, envs, high, 8) == [1]
    popcount = by_name(unary('a', 4, 8))['popcount']
    assert matches(popcount, envs, high, 8) == []


def test_lookup_table_indexes_first_word_least_significant():
    t = lookup_table([('x', 1), ('y', 1)], 2, [0, 1, 2, 3])
    assert [t.evaluate({'x': x, 'y': y}) for y in (0, 1) for x in (0, 1)] == [0, 1, 2, 3]


def test_library_covers_shifts_selection_and_arbitration():
    names = {c.name for c in library([('a', 8), ('b', 8), ('s', 3)], 8)}
    assert {'rotate_left', 'max/ties=first', 'argmin_signed/ties=last', 'mux', 'round_robin_grant',
            'isolate_lowest_set'} <= names


RTL = """
module top(input [7:0] data, input [2:0] amt, input [7:0] req, input [3:0] op,
           output [7:0] rot, output [2:0] hi, output any, output [2:0] tab);
  assign rot = (data << amt) | (data >> (8 - amt));
  reg [2:0] h; integer i;
  always @* begin h = 0; for (i = 0; i < 8; i = i + 1) if (req[i]) h = i; end
  assign hi = h;
  assign any = |req;
  assign tab = (op * 5 + 3) % 7;
endmodule
"""


@pytest.mark.skipif(shutil.which('yosys') is None, reason='yosys required')
def test_recover_idioms_proves_complete_artifact_on_synthesized_netlist(tmp_path):
    from netx.api.session import Session
    from netx.providers.idioms import recover_idioms
    (tmp_path / 'rtl.v').write_text(RTL)
    subprocess.run(['yosys', '-q', '-p', 'read_verilog rtl.v; synth -flatten -top top; aigmap; '
                    'write_aiger -symbols netlist.aig'], cwd=tmp_path, check=True)
    result = recover_idioms(Session(str(tmp_path / 'netlist.aig'), 0), abc_timeout=60, budget_s=300)
    assert result['status'] == result['artifact_status'] == 'proved'
    assert result['abstraction'] == 'complete' and result['residual_outputs'] == []
    found = {o: d['idiom'] for o, d in result['idiom_outputs'].items()}
    assert found['rot'] == 'rotate_left' and found['any'] == 'reduce|'
    assert found['hi'].startswith('highest_set_index') and found['tab'].startswith('lookup_table')


@pytest.mark.skipif(shutil.which('yosys') is None, reason='yosys required')
def test_yosys_internal_cell_netlists_are_read_and_recovered(tmp_path):
    from netx.api.session import Session
    from netx.providers.idioms import recover_idioms
    (tmp_path / 'rtl.v').write_text(RTL)
    # Internal gate cells include $_ANDNOT_/$_ORNOT_/$_MUX_ with named ports.
    subprocess.run(['yosys', '-q', '-p', 'read_verilog rtl.v; synth -flatten -top top; '
                    'abc -g AND,NAND,OR,NOR,XOR,XNOR,ANDNOT,ORNOT,MUX; opt_clean; '
                    'write_verilog -noattr -noexpr netlist.v'], cwd=tmp_path, check=True)
    text = (tmp_path / 'netlist.v').read_text()
    assert '$_MUX_' in text or '$_ANDNOT_' in text
    result = recover_idioms(Session(str(tmp_path / 'netlist.v'), 0), abc_timeout=60, budget_s=300)
    assert result['status'] == result['artifact_status'] == 'proved'
    assert result['abstraction'] == 'complete'


def test_reader_accepts_net_declaration_assignments():
    from netx.circuit.verilog import parse_verilog_netlist
    nl = parse_verilog_netlist("module top(a,y,z); input [1:0] a; output y; output z; wire n0 = a[0]; "
                               "wire [1:0] q = a; and g(y, n0, q[1]); assign z = 1'b0; endmodule")
    assert [w.name for w in nl.out_words] == ['y', 'z']


@pytest.mark.skipif(shutil.which('yosys') is None or shutil.which('yosys-abc') is None, reason='yosys/abc required')
def test_aiger_structural_view_is_proved_and_bound_to_the_source(tmp_path):
    import base64
    import hashlib
    import json
    from netx.application.service import Investigation
    (tmp_path / 'rtl.v').write_text(RTL)
    subprocess.run(['yosys', '-q', '-p', 'read_verilog rtl.v; synth -flatten -top top; aigmap; '
                    'write_aiger -symbols netlist.aig'], cwd=tmp_path, check=True)
    app = Investigation(tmp_path / 'ws')
    opened = app.open({'path': str(tmp_path / 'netlist.aig'), 'structural_view': True})
    _, target, _ = app.ledger.get(opened['session_id'])
    assert target['primary'] == 'netlist.v' and 'source.aig' in target['files']
    receipt = json.loads(base64.b64decode(target['files']['structural_view.json']))
    assert receipt['original_sha256'] == hashlib.sha256((tmp_path / 'netlist.aig').read_bytes()).hexdigest()
    assert receipt['view_sha256'] == hashlib.sha256(base64.b64decode(target['files']['netlist.v'])).hexdigest()
    assert 'equivalent' in receipt['verdict']
    with pytest.raises(ValueError):
        app.open({'path': str(tmp_path / 'rtl.v'), 'structural_view': True})


@pytest.mark.skipif(shutil.which('yosys') is None or shutil.which('yosys-abc') is None, reason='yosys/abc required')
def test_structural_view_bridge_matches_outputs_by_name_not_order(tmp_path):
    from netx.circuit.structural_view import aiger_structural_view
    # Output z = x & y is listed before a = ~x; Yosys emits ports alphabetically.
    (tmp_path / 'c.aag').write_text('aag 3 2 0 2 1\n2\n4\n6\n3\n6 2 4\ni0 x\ni1 y\no0 z\no1 a\n')
    text, receipt = aiger_structural_view(tmp_path / 'c.aag')
    assert 'equivalent' in receipt['verdict'] and 'module top' in text
