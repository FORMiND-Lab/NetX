import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import pytest
from netx.api.session import Session
from netx.providers.rtl_artifact import check_artifact
from netx.verify.rtl_text import lower_text,validate_text
from netx.verify.artifact import verify_hybrid_public
from netx.circuit.verilog import parse_verilog_netlist
from netx.expr.ast import Var

ORIGINAL='module original(a,b,y,z);input a,b;output y,z;xor(y,a,b);and(z,a,b);endmodule'
RTL='module top(input a,b,output y,z);assign y=a^b;assign z=a&b;endmodule'


def test_real_mcp_text_proof_complete_interface_and_immutable_identity(tmp_path):
    from mcp import ClientSession,StdioServerParameters
    from mcp.client.stdio import stdio_client
    from netx.domain.identity import digest
    import os,sys
    source=tmp_path/'original.v';source.write_text(ORIGINAL)
    def value(reply):
        assert not reply.isError,str(reply.content)
        return reply.structuredContent or json.loads(reply.content[0].text)
    async def run():
        params=StdioServerParameters(command=sys.executable,args=['-m','netx.server.mcp'],env=dict(os.environ,NETX_WORKSPACE=str(tmp_path/'db')))
        async with stdio_client(params) as (reader,writer):
            async with ClientSession(reader,writer) as c:
                await c.initialize()
                opened=value(await c.call_tool('open_target',{'path':str(source)}));sid=opened['session_id']
                schema=value(await c.call_tool('operations',{'session_id':sid}))
                assert 'check_artifact' in schema and 'check_candidate' not in schema
                reply=await c.call_tool('invoke',{'session_id':sid,'operation':'check_artifact','arguments':{'verilog':RTL,'witnesses':{'y':'a^b'}},'timeout':30})
                assert not reply.isError;rec=value(reply)
                canonical=value(await c.call_tool('inspect_evidence',{'evidence_id':rec['evidence_id']}))
                assert digest({k:v for k,v in canonical.items() if k!='evidence_id'})==canonical['evidence_id']
                return canonical
    r=asyncio.run(run());q=r['result'];assert r['status']==q['artifact_status']=='proved'
    assert q['outputs_total']==q['proved_outputs']==2 and q['scope']=='combinational-all-original-outputs'
    assert q['artifact_proof']['artifact_sha256']==hashlib.sha256(RTL.encode()).hexdigest()
    assert q['original_source_sha256']==hashlib.sha256(ORIGINAL.encode()).hexdigest()
    assert {o['method'] for o in q['artifact_proof']['outputs']}=={'shared-expression-certificate','direct-output-miter'}


def test_wrong_witness_does_not_refute_correct_artifact_and_wrong_artifact_fails(tmp_path):
    source=tmp_path/'original.v';source.write_text(ORIGINAL);s=Session(str(source))
    # Both graphs disagree with this witness. Direct CEC must decide instead.
    r=check_artifact(s,RTL,{'y':'a'});assert r['status']=='proved'
    assert r['artifact_proof']['outputs'][0]['method']=='witness-fallback-output-miter'
    assert check_artifact(s,RTL.replace('a^b','a|b'),{'y':'a|b'})['status']=='refuted'
    assert check_artifact(s,RTL.replace('output y,z','output [1:0] y,z'))['status']=='refuted'
    with pytest.raises(ValueError,match='original output'):check_artifact(s,RTL,{'unknown':'a'})
    with pytest.raises(ValueError,match='primary inputs'):check_artifact(s,RTL,{'y':'old_word'})


def test_restored_overlay_or_corrupt_parser_graph_cannot_certify_source(tmp_path):
    source=tmp_path/'original.v';source.write_text(ORIGINAL);s=Session(str(source))
    before=dict(s.solved);s.solved['y']={'expr':Var('a'),'signed':[],'status':'verified'}
    s.entries['fake']={'expr':'a','status':'verified','bits':[0]}
    # A different same-interface base graph cannot replace raw-source semantics.
    s.base=parse_verilog_netlist(ORIGINAL.replace('xor(y,a,b)','or(y,a,b)'))
    assert check_artifact(s,RTL)['status']=='proved'
    assert check_artifact(s,RTL.replace('a^b','a|b'))['status']=='refuted'
    assert 'fake' in s.entries and 'y' in s.solved and before=={}
    s.focus_spec={'outputs':['y']};assert check_artifact(s,RTL)['status']=='unsupported'


@pytest.mark.parametrize('text',[
    '`include "/etc/passwd"\nmodule top;endmodule',
    'module top;initial $readmemh("/etc/passwd",data);endmodule',
    'module top(input clk,output reg y);always @(posedge clk) y<=1;endmodule',
    "module top(input a,output y);assign y=1'bx;endmodule",
    'module top(input a,output y);wire missing;assign y=missing;endmodule',
    'module top(input a,output y);assign y=~y;endmodule',
    '(* blackbox *) module thing(input a,output y);endmodule module top(input a,output y);thing u(a,y);endmodule'])
def test_state_undefined_external_files_and_loops_are_never_lowered(text,tmp_path):
    with pytest.raises((ValueError,subprocess.SubprocessError,TimeoutError)):
        lower_text(text,tmp_path/'candidate.aig',5)


def test_lower_text_reuses_the_checked_design_and_one_scratch_file(tmp_path, monkeypatch):
    real_run = subprocess.run
    stages = []

    def inspect(command, *, cwd, **options):
        script = command[-1]
        if 'read_verilog' in script:
            stages.append('check')
            assert not list(cwd.glob('*.json'))
            assert 'write_json design.json' in script
        else:
            stages.append('map')
            assert script.startswith('read_json design.json;')
            assert 'write_json -compat-int design.json' in script
            assert list(cwd.glob('*.json')) == [cwd / 'design.json']
        result = real_run(command, cwd=cwd, **options)
        assert list(cwd.glob('*.json')) == [cwd / 'design.json']
        return result

    monkeypatch.setattr(subprocess, 'run', inspect)
    graph = lower_text(RTL, tmp_path / 'candidate.aig', 5)
    assert stages == ['check', 'map']
    assert [word.name for word in graph.out_words] == ['y', 'z']


@pytest.mark.parametrize('stage', ['elaborated', 'mapped'])
def test_lower_text_rejects_a_truncated_frontend_file(tmp_path, monkeypatch, stage):
    real_run = subprocess.run
    visited = []

    def truncate(command, *, cwd, **options):
        result = real_run(command, cwd=cwd, **options)
        current_stage = 'elaborated' if command[-1].startswith('read_verilog') else 'mapped'
        visited.append(current_stage)
        if current_stage == stage:
            (cwd / 'design.json').write_text('{"modules":')
        return result

    monkeypatch.setattr(subprocess, 'run', truncate)
    destination = tmp_path / 'candidate.aig'
    destination.write_bytes(b'existing artifact')
    with pytest.raises(ValueError, match=rf'invalid {stage} design.json.*bytes of scratch space free'):
        lower_text(RTL, destination, 5)
    assert visited == (['elaborated'] if stage == 'elaborated' else ['elaborated', 'mapped'])
    assert destination.read_bytes() == b'existing artifact'


def test_safe_system_casts_constants_and_unknown_frontend(tmp_path,monkeypatch):
    text='module top(input [1:0] a,output [2:0] y);assign y=$unsigned(a);endmodule'
    assert lower_text(text,tmp_path/'candidate.aig',5).out_words[0].width==3
    validate_text('// $readmemh and `include are comments\n'+text)
    from netx.verify import rtl_text
    def expired(*a,**k):raise subprocess.TimeoutExpired('yosys',1)
    monkeypatch.setattr(rtl_text,'lower_text',expired)
    original=parse_verilog_netlist('module top(a,y);input a;output y;buf(y,a);endmodule')
    r=verify_hybrid_public(original,'module top(input a,output y);assign y=a;endmodule',{},strict_source=True)
    assert r['status']=='unknown' and r['outputs']==[]


def test_zero_input_literal_and_uppercase_original_primitives(tmp_path):
    p=tmp_path/'source.v';p.write_text("module original(y);output y;BUF(y,1'b1);endmodule")
    s=Session(str(p));text="module top(output y);assign y=1'b1;endmodule"
    q=check_artifact(s,text);assert q['status']=='proved' and q['original_primitive_case_normalization']==['BUF']


def test_bound_original_can_exceed_candidate_text_cap(tmp_path):
    p=tmp_path/'large-original.v';p.write_text('// padding\n'*200_001+ORIGINAL)
    with pytest.raises(ValueError,match='2000000'):validate_text(p.read_text())
    assert check_artifact(Session(str(p)),RTL)['status']=='proved'


def test_hierarchical_word_addition_preserves_carry_and_actual_cost(tmp_path):
    from netx.api.exprparse import parse_expr

    p=tmp_path/'adder.v';p.write_text('''module original(a,b,y);input [1:0] a,b;output [2:0] y;
wire c0,s1,c1,t;xor(y[0],a[0],b[0]);and(c0,a[0],b[0]);xor(s1,a[1],b[1]);xor(y[1],s1,c0);and(c1,a[1],b[1]);and(t,s1,c0);or(y[2],c1,t);endmodule''')
    text='''module carry(input [1:0] a,b,output [2:0] y);assign y=a+b;endmodule
module top(input [1:0] a,b,output [2:0] y);carry u(a,b,y);endmodule'''
    q=check_artifact(Session(str(p)),text,{'y':'a+b'});assert q['status']=='proved'
    assert q['rtl_cost_audit']['candidate_cost']==1 and q['rtl_cost_audit']['original_gate_count']==7
    assert q['quality_accepted'] is True
    assert check_artifact(Session(str(p)),text.replace('assign y=a+b','assign y=(a+b)&3'))['status']=='refuted'
    original=Session(str(p)).base
    witness={'y':parse_expr('(a+b)&7',{'a':2,'b':2})}
    proof=verify_hybrid_public(original,text,witness,strict_source=True)
    assert proof['status']=='proved'
    assert proof['outputs'][0]['checks'][1]['method']=='typed-rtl-polynomial'
    wrong=verify_hybrid_public(original,text.replace('assign y=a+b','assign y=(a+b)&3'),
                              witness,strict_source=True)
    assert wrong['status']=='refuted'


def test_shifted_witness_checks_the_actual_cell_and_output_slice(tmp_path):
    from netx.expr import ast
    from netx.verify.shifted import prove_canonical_shift

    candidate = """module top(input [3:0] a,b, input [2:0] c, output [4:0] y);
    wire signed [8:0] total = $signed(a) * $signed(b) + $signed(c);
    assign y = total[7:3];
    endmodule
    """
    a, b, c = (ast.Mod2k(ast.Var(name), width, True)
               for name, width in [('a', 4), ('b', 4), ('c', 3)])
    witnesses = {'y': ast.Shr(ast.Add(ast.Mul(a, b), c), 3)}
    original = lower_text(candidate, tmp_path/'original-shifted.aig', 10.)
    proof = verify_hybrid_public(original, candidate, witnesses, strict_source=True)
    assert proof['status'] == 'proved'
    assert proof['outputs'][0]['checks'][1]['method'] == 'typed-rtl-shifted-polynomial'

    word = original.out_words[0]
    linked = prove_canonical_shift(original, original, word, witnesses['y'], 10., tmp_path)
    assert linked['residual']['status'] == linked['original_bridge']['status'] == 'proved'
    different = lower_text(candidate.replace('total[7:3]', 'total[6:2]'), tmp_path/'different.aig', 10.)
    assert prove_canonical_shift(original, different, word, witnesses['y'], 10., tmp_path) is None

    for wrong in (candidate.replace('total[7:3]', 'total[6:2]'),
                  candidate.replace('+ $signed(c)', '- $signed(c)')):
        proof = verify_hybrid_public(original, wrong, witnesses, strict_source=True)
        assert proof['status'] == 'refuted'


def test_rewrite_polynomials_respect_shifted_computed_bits_and_wrapping(tmp_path):
    candidate = """module top(input [3:0] a,b, input signed [6:0] c, output [7:0] y,z);
    wire signed [4:0] delta = $signed({1'b0,a}) - $signed({1'b0,b});
    wire signed [11:0] product = delta * c;
    assign y = product >>> 3;
    assign z = a;
    endmodule
    """
    reference = candidate.replace(
        "wire signed [4:0] delta = $signed({1'b0,a}) - $signed({1'b0,b});",
        "wire signed [5:0] full = $signed({2'b0,a}) - $signed({2'b0,b});\n"
        "    wire signed [4:0] delta = full;",
    )
    original = lower_text(reference, tmp_path/'original.aig', 10.)
    exact=verify_hybrid_public(original, candidate, {}, strict_source=True, reference_rtl=reference)
    rows={row['po']:row for row in exact['outputs']}
    assert exact['status']=='proved'
    assert rows['y']['method']=='typed-rtl-polynomial-computed-bits' and rows['y']['computed_bit_symbols']>0
    truncated=candidate.replace('[4:0] delta','[3:0] delta')
    wrong=verify_hybrid_public(original, truncated, {}, strict_source=True, reference_rtl=reference)
    rows={row['po']:row for row in wrong['outputs']}
    assert wrong['status']=='refuted' and rows['y']['method']=='direct-output-miter'
    assert rows['z']['method']=='typed-rtl-polynomial-computed-bits'


def test_rewrite_polynomials_canonicalize_signed_slices_before_multiplication(tmp_path):
    header = """module top(input signed [2:0] a,b, input signed [3:0] c,
        input signed [1:0] d, input [2:0] weight, output [5:0] y);
    """
    tail = """wire [9:0] weighted = tap * weight;
        assign y = weighted[9:4];
    endmodule
    """
    reference = header + """
        wire signed [6:0] product = (a - b) * c;
        wire signed [6:0] narrow = (product >>> 2) + d;
        wire [6:0] tap = narrow;
    """ + tail
    candidate = header + """
        wire [8:0] product = ({{6{a[2]}},a} - {{6{b[2]}},b}) * {{5{c[3]}},c};
        wire signed [6:0] wide = product[8:2] + {{5{d[1]}},d};
        wire [6:0] tap = wide;
    """ + tail
    original = lower_text(reference, tmp_path/'reference.aig', 10.)
    match = verify_hybrid_public(original, candidate, {}, strict_source=True, reference_rtl=reference)
    assert match['status'] == 'proved'
    assert match['outputs'][0]['method'] == 'typed-rtl-polynomial-computed-bits'
    wrapped = candidate.replace('wire signed [6:0] wide', 'wire signed [3:0] wide')
    wrong = verify_hybrid_public(original, wrapped, {}, strict_source=True, reference_rtl=reference)
    assert wrong['status'] == 'refuted' and wrong['outputs'][0]['method'] == 'direct-output-miter'


def test_lower_text_allows_clean_verilog_function_and_rejects_x_in_function(tmp_path):
    orig = tmp_path / 'pop3.v'
    orig.write_text(
        'module top(a, y); input [2:0] a; output [1:0] y;\n'
        '  wire s01, c01, c02, c12, k;\n'
        '  xor(s01, a[0], a[1]); xor(y[0], s01, a[2]);\n'
        '  and(c01, a[0], a[1]); and(c02, a[0], a[2]); and(c12, a[1], a[2]);\n'
        '  or(k, c01, c02); or(y[1], k, c12);\n'
        'endmodule\n'
    )
    clean_func = (
        'module top(input [2:0] a, output [1:0] y);\n'
        '  function automatic [1:0] pop3(input [2:0] v);\n'
        '    integer i;\n'
        '    reg [1:0] acc;\n'
        '    begin\n'
        '      acc = 2\'d0;\n'
        '      for (i = 0; i < 3; i = i + 1)\n'
        '        acc = acc + {1\'b0, v[i]};\n'
        '      pop3 = acc;\n'
        '    end\n'
        '  endfunction\n'
        '  assign y = pop3(a);\n'
        'endmodule\n'
    )
    lowered = lower_text(clean_func, tmp_path / 'clean_func.aig', 10.0)
    assert lowered.out_words[0].width == 2
    proved = check_artifact(Session(str(orig)), clean_func)
    assert proved['status'] == 'proved', proved

    # Incomplete branch / explicit 4-state inside function or unused normal wire must still fail closed.
    bad_cases = [
        (
            'module top(input [3:0] a, output [2:0] y);\n'
            '  function automatic [2:0] bad_f(input [3:0] v);\n'
            '    begin\n'
            '      if (v[0]) bad_f = v[2:0];\n'
            '    end\n'
            '  endfunction\n'
            '  assign y = bad_f(a);\n'
            'endmodule\n'
        ),
        (
            'module top(input [3:0] a, output [2:0] y);\n'
            '  function automatic [2:0] bad_z(input [3:0] v);\n'
            '    reg [2:0] t;\n'
            '    begin\n'
            '      t = 3\'bz;\n'
            '      bad_z = v[2:0];\n'
            '    end\n'
            '  endfunction\n'
            '  assign y = bad_z(a);\n'
            'endmodule\n'
        ),
        (
            'module top(input [3:0] a, output [2:0] y);\n'
            '  wire [2:0] unused_x = 3\'bx;\n'
            '  assign y = a[2:0];\n'
            'endmodule\n'
        ),
    ]
    for idx, bad_rtl in enumerate(bad_cases):
        with pytest.raises(ValueError, match='four-state or undefined RTL values are unsupported'):
            lower_text(bad_rtl, tmp_path / f'bad_func_{idx}.aig', 10.0)
