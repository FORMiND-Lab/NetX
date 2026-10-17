import json
import os
import subprocess
from pathlib import Path

import pytest

from benchmarks.dataset import DatasetError, build, preflight, validate_sample
from benchmarks.dataset.builder import _generate_dut, _parse_autotune


def recovery_recipe(tmp_path):
    data = json.loads(make_recipe(tmp_path).read_text())
    data["mode"] = "sequential-recovery"
    data.pop("arithmetic")
    data["recovery"] = {"family": "counter", "origin": "constructed", "axis": "state",
                        "variant": "control", "pair_kind": "functional_extension",
                        "abstraction": ["Express enabled addition and synchronous reset."]}
    data["formal"]["compare_outputs"] = ["result", "nonzero"]
    path = tmp_path / "recovery.json"
    path.write_text(json.dumps(data))
    return path


RECOVERY_RTL = """
module dut(input clk, rst, input [7:0] a, input enable, cancel,
           output reg [7:0] result, output nonzero);
  always @(posedge clk)
    if (rst) result <= 0;
    else if (cancel) result <= 0;
    else if (enable) result <= result + a;
  assign nonzero = |result;
endmodule
"""


def test_recovery_reads_sibling_include_directory(tmp_path):
    rtl=RECOVERY_RTL.replace('[7:0]','[`W-1:0]').replace('endmodule','always @(posedge clk) if(enable) $display("event");\nendmodule')
    source=make_source(tmp_path,'`include "width.vh"\n'+rtl)
    (source/'headers').mkdir();(source/'headers/width.vh').write_text('`define W 8\n')
    path=recovery_recipe(tmp_path);recipe=json.loads(path.read_text())
    recipe['source']['include_dirs']=['headers'];recipe['source']['files'].append('headers/width.vh')
    path.write_text(json.dumps(recipe))
    sample=build(path,source,tmp_path/'data')
    assert json.loads((sample/'evaluator/build.json').read_text())['status']=='qualified'


def test_whole_sequential_recovery_and_semantic_gate(tmp_path):
    from benchmarks.dataset.recovery import check_candidate, review_candidate
    source = make_source(tmp_path, RECOVERY_RTL)
    sample = build(recovery_recipe(tmp_path), source, tmp_path / "data")
    record = json.loads((sample / "evaluator/build.json").read_text())
    assert record["status"] == "qualified"
    graph = json.loads((sample / "evaluator/anonymous.json").read_text())["modules"]["original"]
    assert all(len(v["bits"]) == 1 for n, v in graph["netnames"].items() if n not in graph["ports"])
    netlist = (sample / "agent/netlist.v").read_text()
    assert "result" not in netlist and "dut" not in netlist and "always" not in netlist
    assert set(p.name for p in (sample / "agent").iterdir()) == {"netlist.v", "cells.v", "contract.json"}
    copied = tmp_path / "copied.sv"
    copied.write_text(netlist.replace("module original", "module recovered") + (sample / "agent/cells.v").read_text())
    copy_check = check_candidate(sample, copied, tmp_path / "copy-check", timeout=30)
    assert copy_check["formal"]["status"] == "equiv"
    assert copy_check["abstraction"]["status"] == "rejected"
    assert not copy_check["success"]
    with pytest.raises(DatasetError, match="nonstructural"):
        review_candidate(sample, tmp_path / "copy-check", ["not semantic"], "test")
    reference_check = check_candidate(sample, sample / "evaluator/reference.v", tmp_path / "reference-check", timeout=30)
    assert reference_check["formal"]["status"] == "equiv"
    assert reference_check["abstraction"]["status"] == "review_required"
    reviewed = review_candidate(sample, tmp_path / "reference-check", ["The clocked block contains an enabled byte addition and reset to zero."], "test")
    assert reviewed["success"]
    snapshot = tmp_path / "reference-check/candidate.sv"
    snapshot.write_text(snapshot.read_text() + "\n// edited\n")
    with pytest.raises(DatasetError, match="changed"):
        review_candidate(sample, tmp_path / "reference-check", ["stale"], "test")
    external = tmp_path / "external.sv"
    external.write_text('`include "/evaluator/reference.v"\n')
    rejected = check_candidate(sample, external, tmp_path / "external-check", timeout=5)
    assert rejected["formal"]["error_kind"] == "invalid_design"
    assert not (tmp_path / "external-check/formal").exists()


def test_behavioral_ram_matches_registers_and_rejects_reset_write_priority(tmp_path):
    from netx.verify.sequential import check_rtl
    original = tmp_path / 'original.sv'
    candidate = tmp_path / 'candidate.sv'
    original.write_text('''module original(input clk,rst,we,input [1:0] wa,ra,
input [3:0] d,output [3:0] q);
reg [3:0] m[0:3]; integer i;
always @(posedge clk) begin
  if (rst) for (i=0;i<4;i=i+1) m[i]<=0;
  else if (we) m[wa]<=d;
end
assign q=m[ra]; endmodule''')
    good = '''module recovered(input clk,rst,we,input [1:0] wa,ra,
input [3:0] d,output [3:0] q);
reg [3:0] a,b,c,e;
always @(posedge clk) begin
  if (rst) begin a<=0;b<=0;c<=0;e<=0;end
  else if (we) case(wa) 0:a<=d;1:b<=d;2:c<=d;3:e<=d;endcase
end
assign q=ra==0?a:ra==1?b:ra==2?c:e; endmodule'''
    candidate.write_text(good)
    for name, text, expected in [('valid', good, 'equiv'),
                                  ('priority', good.replace('else if (we)', 'if (we)'), 'different')]:
        candidate.write_text(text)
        result = check_rtl(original, candidate, tmp_path/name, original_top='original',
                           reset_hint={'name':'rst','active':1}, timeout=30)
        assert result['status'] == expected, result


def test_named_mapping_checks_mixed_reset_base_step_and_reset_transitions(tmp_path):
    import time
    from netx.verify.sequential import check_rtl, initialized_bijection
    original=tmp_path/'original.v';candidate=tmp_path/'candidate.v'
    body='''(input clk,rst,en,input [2:0] d,input [1:0] idx,output [2:0] q);
reg [2:0] payload=0;reg [2:0] control;
always @(posedge clk) if(en) payload<=d;
always @(posedge clk or posedge rst) if(rst) control<=0;else control<=payload;
assign q=idx<3 ? {2'b0,control[idx]} : 3'b0;endmodule'''
    original.write_text('module original'+body);candidate.write_text('module recovered'+body)
    start=time.monotonic()
    probe=tmp_path/'probe'
    initialized_bijection(original,candidate,probe,{},cells=None,clock='clk',
                          remaining=lambda:max(.01,30-(time.monotonic()-start)),reset_hint={'name':'rst','active':1})
    left=json.loads((probe/'left.json').read_text())['modules']['original']
    names={bit:f'{name}[{i}]' for name in ('payload','control') for i,bit in enumerate(left['netnames'][name]['bits'])}
    states=[c['connections']['Q'][0] for c in left['cells'].values() if c['type'].startswith('$_DFF_')]
    mapping={str(i):names[bit] for i,bit in enumerate(states)}
    for label,text,expected in [('good',body,'equiv'),('bad_reset',body.replace('control<=0','control<=7'),'different'),
                                ('bad_payload_init',body.replace('payload=0','payload=7'),'different'),
                                ('bad_step',body.replace('payload<=d','payload<=d^3'),'different')]:
        candidate.write_text('module recovered'+text)
        result=check_rtl(original,candidate,tmp_path/label,original_top='original',timeout=30,
                         reset_hint={'name':'rst','active':1},engine='abc pdr',named_state_map=mapping,allow_undef=True)
        assert result['status']==expected,result
        if label=='good':
            assert result['initialized_bijection']['base_kind']=='mixed_reset'
        else:
            assert result['state_hints']


def test_deterministic_storage_profile_preserves_explicit_initial_values(tmp_path):
    recipe=recovery_recipe(tmp_path);data=json.loads(recipe.read_text())
    data['recovery']['initial_state']='zero_uninitialized';recipe.write_text(json.dumps(data))
    rtl='''module dut(input clk,rst,input [7:0] a,input enable,cancel,
output reg [7:0] result,output nonzero);
reg [7:0] state=8'h5a;reg [7:0] payload;
always @(posedge clk) begin
 if(cancel) state<=state^a;
 if(enable) payload<=a;
 if(rst) result<=0;else result<=payload+state;
end
assign nonzero=|result;endmodule'''
    sample=build(recipe,make_source(tmp_path,rtl),tmp_path/'data')
    row=json.loads((sample/'evaluator/build.json').read_text())
    assert row['status']=='qualified' and row['initialized_state_bits']>0
    graph=json.loads((sample/'evaluator/source.json').read_text())['modules']['dut']
    assert graph['netnames']['state']['attributes']['init']=='01011010'
    assert graph['netnames']['payload']['attributes']['init']=='00000000'
    assert 'initial_state_policy' in json.loads((sample/'agent/contract.json').read_text())


def test_whole_combinational_recovery_and_width_mutation(tmp_path):
    from benchmarks.dataset.recovery import check_candidate
    path = recovery_recipe(tmp_path)
    recipe = json.loads(path.read_text())
    recipe["mode"] = "combinational-recovery"
    recipe["formal"].update(clock=None, reset=None)
    path.write_text(json.dumps(recipe))
    source = make_source(tmp_path, """
module dut(input [7:0] a, b, output [8:0] result, output nonzero);
assign result = {1'b0,a} + {1'b0,b};
assign nonzero = |result;
endmodule
""")
    sample = build(path, source, tmp_path / "data")
    assert json.loads((sample / "evaluator/build.json").read_text())["status"] == "qualified"
    assert json.loads((sample / "agent/contract.json").read_text())["clock"] is None
    copied = tmp_path / "copied.sv"
    copied.write_text((sample / "agent/netlist.v").read_text().replace("module original", "module recovered")
                      + (sample / "agent/cells.v").read_text())
    result = check_candidate(sample, copied, tmp_path / "copy-check", timeout=30)
    assert result["formal"]["status"] == "equiv"
    assert result["abstraction"]["status"] == "rejected"
    ports = json.loads((sample / "evaluator/mapping.json").read_text())["ports"]
    mutant = tmp_path / "mutant.sv"
    mutant.write_text(f"""module recovered(input [7:0] {ports['a']}, {ports['b']},
output [8:0] {ports['result']}, output {ports['nonzero']});
assign {ports['result']} = {{1'b0,{ports['a']}[6:0]}} + {{1'b0,{ports['b']}[6:0]}};
assign {ports['nonzero']} = |{ports['result']}; endmodule""")
    result = check_candidate(sample, mutant, tmp_path / "mutation", timeout=30)
    assert result["formal"]["status"] == "different"


@pytest.mark.parametrize("mutation", ["reset", "hold", "width", "priority"])
def test_sequential_recovery_finds_temporal_mutations(tmp_path, mutation):
    from benchmarks.dataset.recovery import check_candidate
    source = make_source(tmp_path, RECOVERY_RTL)
    sample = build(recovery_recipe(tmp_path), source, tmp_path / "data", prepare_only=True)
    ports = json.loads((sample / "evaluator/mapping.json").read_text())["ports"]
    text = RECOVERY_RTL.replace("module dut", "module recovered")
    if mutation == "reset":
        text = text.replace("result <= 0", "result <= 1")
    elif mutation == "hold":
        text = text.replace("else if (enable)", "else")
    elif mutation == "width":
        text = text.replace("result + a", "{1'b0,result[6:0]} + {1'b0,a[6:0]}")
    else:
        text = text.replace("else if (cancel) result <= 0;\n    else if (enable) result <= result + a;",
                            "else if (enable) result <= result + a;\n    else if (cancel) result <= 0;")
    import re
    text = re.sub(r"\b(" + "|".join(ports) + r")\b", lambda m: ports[m[0]], text)
    candidate = tmp_path / "mutant.sv"
    candidate.write_text(text)
    result = check_candidate(sample, candidate, tmp_path / "mutation", timeout=30)
    assert result["formal"]["status"] == "different"
    assert result["formal"]["counterexamples"]
    assert not result["success"]


@pytest.mark.parametrize("mutation", [None, "reset", "priority"])
def test_reference_check_proves_rewrites_and_refutes_mutations(tmp_path, mutation):
    import re
    from exp.reference_check import check
    source = make_source(tmp_path, RECOVERY_RTL)
    sample = build(recovery_recipe(tmp_path), source, tmp_path / "data", prepare_only=True)
    ports = json.loads((sample / "evaluator/mapping.json").read_text())["ports"]
    text = RECOVERY_RTL.replace("module dut", "module recovered").replace("result + a", "a + result")
    text = text.replace("assign nonzero = |result;", "assign nonzero = result != 8'd0;")
    if mutation == "reset":
        text = text.replace("if (rst) result <= 0", "if (rst) result <= 1")
    elif mutation == "priority":
        text = text.replace("else if (cancel) result <= 0;\n    else if (enable) result <= a + result;",
                            "else if (enable) result <= a + result;\n    else if (cancel) result <= 0;")
    text = re.sub(r"\b(" + "|".join(ports) + r")\b", lambda m: ports[m[0]], text)
    candidate = tmp_path / "candidate.sv"
    candidate.write_text(text)
    result = check(sample, candidate, timeout=60, counterexample=tmp_path / "cex.vcd")
    if mutation is None:
        # The prepared sample has no gold proof, so the verdict names its scope.
        assert result["status"] == "equiv_reference_only"
    else:
        assert result["status"] == "different" and (tmp_path / "cex.vcd").is_file()


def test_recovery_rejects_omitted_outputs_and_unknown_bits(tmp_path):
    source = make_source(tmp_path, RECOVERY_RTL)
    path = recovery_recipe(tmp_path)
    recipe = json.loads(path.read_text())
    recipe["formal"]["compare_outputs"] = ["result"]
    path.write_text(json.dumps(recipe))
    with pytest.raises(DatasetError, match="every output"):
        build(path, source, tmp_path / "data", prepare_only=True)
    source = make_source(tmp_path, RECOVERY_RTL.replace("result <= 0", "result <= 8'bx"), "xsource")
    recipe["id"] = "xfixture"
    recipe["formal"]["compare_outputs"] = ["result", "nonzero"]
    path.write_text(json.dumps(recipe))
    try:
        sample = build(path, source, tmp_path / "data")
    except DatasetError as exc:
        assert "X/Z" in str(exc)
    else:
        assert json.loads((sample / "evaluator/build.json").read_text())["status"] != "qualified"


def test_recovery_preserves_ff_initialization_in_simulation_and_proof(tmp_path):
    from benchmarks.dataset.recovery import check_candidate
    rtl = """
module dut(input clk, rst, input [7:0] a, input enable,
           output reg [7:0] result = 8'd7, output nonzero);
  always @(posedge clk) if (enable && !rst) result <= result + a;
  assign nonzero = |result;
endmodule
"""
    sample = build(recovery_recipe(tmp_path), make_source(tmp_path, rtl), tmp_path / "data")
    record = json.loads((sample / "evaluator/build.json").read_text())
    assert record["status"] == "qualified"
    assert ".INIT(" in (sample / "agent/netlist.v").read_text()
    assert "initial Q = INIT" in (sample / "agent/cells.v").read_text()
    evaluation = check_candidate(sample, sample / "evaluator/reference.v", tmp_path / "check-init", timeout=30)
    assert evaluation["formal"]["status"] == "equiv"


def test_recovery_preserves_initialization_across_partially_known_aliases(tmp_path):
    rtl = """module dut(input clk,rst,enable,input [2:0] a,
output reg [7:0] result=0,output reg [16:0] nonzero=0);
always @(posedge clk) if(enable && !rst) begin
  result <= a; nonzero <= {1'b1,12'b0,a,1'b0};
end
endmodule"""
    sample = build(recovery_recipe(tmp_path), make_source(tmp_path, rtl), tmp_path / "data")
    assert json.loads((sample / 'evaluator/build.json').read_text())['status'] == 'qualified'


def test_declared_legal_values_are_enforced_in_full_cec(tmp_path):
    from benchmarks.dataset.recovery import check_candidate
    path = recovery_recipe(tmp_path)
    recipe = json.loads(path.read_text())
    recipe['mode'] = 'combinational-recovery'
    recipe['formal'].update(clock=None, reset=None, input_constraints=[{'port': 'mode', 'values': [0, 1]}])
    path.write_text(json.dumps(recipe))
    rtl = """module dut(input [1:0] mode,input [7:0] a,b,output [7:0] result,output nonzero);
assign result=mode==0 ? a+b : mode==1 ? a-b : 8'bx;
assign nonzero=|result; endmodule"""
    sample = build(path, make_source(tmp_path, rtl), tmp_path / 'data')
    assert json.loads((sample / 'evaluator/build.json').read_text())['status'] == 'qualified'
    reference = sample / 'evaluator/reference.v'
    candidate = tmp_path / 'candidate.sv'
    candidate.write_text(reference.read_text().replace("8'hxx", "8'h00"))
    r = check_candidate(sample, candidate, tmp_path / 'check', timeout=30, allow_undef=True)
    assert r['formal']['status'] == 'equiv'
    from netx.verify.sequential import check_rtl
    r = check_rtl(sample/'agent/netlist.v', reference, tmp_path/'unconstrained',original_top='original',
                  cells=sample/'agent/cells.v',allow_undef=True,timeout=30)
    assert r['status'] == 'different'
    r = check_rtl(sample/'agent/netlist.v', reference, tmp_path/'strict-undef', original_top='original',
                  cells=sample/'agent/cells.v', allow_undef=False, timeout=30)
    assert r['status']=='error' and r['error_kind']=='unsupported_feature'


def test_initialized_bijection_requires_initial_and_complete_step_proofs(tmp_path):
    from exp.netx_view import make_view
    from benchmarks.dataset.recovery import check_candidate
    from netx.verify.sequential import initialized_bijection
    rtl = RECOVERY_RTL.replace('result, output', "result = 8'd7, output")
    sample = build(recovery_recipe(tmp_path), make_source(tmp_path, rtl), tmp_path/'data')
    make_view(sample/'agent/netlist.v', sample/'agent/cells.v', tmp_path/'view')
    graph = json.loads((tmp_path/'view/view.json').read_text())['modules']['original']
    port = json.loads((sample/'evaluator/mapping.json').read_text())['ports']['result']
    q = [c['connections']['Q'][0] for c in graph['cells'].values() if c['type']=='$_DFF_P_']
    mapping = {str(i):f"{port}[{graph['ports'][port]['bits'].index(b)}]" for i,b in enumerate(q)}
    ref = sample/'evaluator/reference.v'
    r = check_candidate(sample, ref, tmp_path/'checked', timeout=30, named_state_map=mapping)
    assert r['formal']['status']=='equiv'
    assert r['formal']['initialized_bijection']['status']=='equiv'
    assert r['formal']['initialized_bijection']['initial_one_bits']==3
    incomplete = dict(mapping); incomplete.pop('0')
    r = initialized_bijection(sample/'agent/netlist.v', ref, tmp_path/'incomplete', incomplete,
                              cells=sample/'agent/cells.v',clock='clk',remaining=lambda:30)
    assert r['status']=='unknown' and 'cover every' in r['reason']
    mutant = tmp_path/'mutant.sv'
    mutant.write_text(ref.read_text().replace(' + ', ' - '))
    r = check_candidate(sample, mutant, tmp_path/'mutated', timeout=30, named_state_map=mapping)
    assert r['formal']['status']=='different'
    assert r['formal']['initialized_bijection']['status']=='unknown'


def test_async_state_relation_checks_constant_closure_and_reset(tmp_path):
    from netx.verify.sequential import initialized_bijection
    original = tmp_path/'original.v'
    original.write_text('''module original(input clk,rst,d, output o);
reg q,x,y;
always @(posedge clk or posedge rst)
  if (rst) begin q<=1; x<=0; y<=0; end
  else begin q<=q^d^x; x<=y; y<=x & d; end
assign o=q^y;
endmodule
''')
    candidate = tmp_path/'candidate.v'
    good = '''module recovered(input clk,rst,d,output o);
reg q;
always @(posedge clk or posedge rst) if (rst) q<=1; else q<=q^d;
assign o=q;
endmodule
'''
    candidate.write_text(good)
    # Ask the normalizer for its state order; the map is only a proposed
    # relation, with reset and simultaneous x/y closure proved independently.
    probe = tmp_path/'probe'
    initialized_bijection(original, candidate, probe, {}, cells=None, clock='clk', remaining=lambda:30)
    module = json.loads((probe/'left.json').read_text())['modules']['original']
    q = module['netnames']['q']['bits'][0]
    states = [c['connections']['Q'][0] for c in module['cells'].values() if c['type'].startswith('$_DFF_')]
    assert len(states)==3
    mapping = {str(i):'q' if b==q else "1'b0" for i,b in enumerate(states)}
    result = initialized_bijection(original, candidate, tmp_path/'good', mapping,
                                  cells=None, clock='clk', remaining=lambda:30)
    assert result['status']=='equiv'
    assert result['constant_invariants']==2 and result['async_reset_one_bits']==1
    for name, text in [('reset',good.replace('q<=1','q<=0')),
                       ('polarity',good.replace('posedge rst','negedge rst').replace('if (rst)','if (!rst)')),
                       ('step',good.replace('q^d','q&d'))]:
        candidate.write_text(text)
        result = initialized_bijection(original,candidate,tmp_path/name,mapping,
                                      cells=None,clock='clk',remaining=lambda:30)
        assert result['status']=='unknown', name
    candidate.write_text(good)
    # A valid reset is insufficient: this mutation escapes the assumed zero
    # invariant after a legal input, so the step check must reject the map.
    original.write_text(original.read_text().replace('y<=x & d', 'y<=x ^ d'))
    result = initialized_bijection(original,candidate,tmp_path/'closure',mapping,
                                  cells=None,clock='clk',remaining=lambda:30)
    assert result['status']=='unknown'
    assert 'step proof' in result['reason']


def test_extra_candidate_state_requires_base_and_invariant_closure(tmp_path):
    from netx.verify.sequential import initialized_bijection
    original = tmp_path/'original.v'
    candidate = tmp_path/'candidate.v'
    original.write_text('''module original(input clk,d,output o);
reg q=0; always @(posedge clk) q<=d; assign o=q; endmodule''')
    good = '''module recovered(input clk,d,output o);
reg q=0,extra=0;
always @(posedge clk) begin q<=d;extra<=extra & d;end
assign o=q^extra; endmodule'''
    for name,text,expected in [('valid',good,'equiv'),
                               ('base',good.replace('extra=0','extra=1'),'unknown'),
                               ('closure',good.replace('extra & d','extra | d'),'unknown'),
                               ('uninitialized',good.replace('extra=0','extra'),'unknown')]:
        candidate.write_text(text)
        result=initialized_bijection(original,candidate,tmp_path/name,{'0':'q'},
                                     cells=None,clock='clk',remaining=lambda:30)
        assert result['status']==expected, result
        if expected=='equiv':
            assert result['candidate_constant_invariants']==1


    original.write_text('module original(input clk,en,d,output [3:0] o);reg q=0;always @(posedge clk) if(en)q<=d;assign o={4{q}};endmodule')
    for label, initial, expected in [('same', 0, 'equiv'), ('wrong_initial', 1, 'unknown')]:
        candidate.write_text(f'module recovered(input clk,en,d,output reg [3:0] o={initial});always @(posedge clk) if(en)o<={{4{{d}}}};endmodule')
        result=initialized_bijection(original,candidate,tmp_path/label,{'0':'o[0]'},
                                     cells=None,clock='clk',remaining=lambda:30)
        assert result['status']==expected,result


def test_synchronous_relation_proves_reset_from_independent_unknown_state(tmp_path):
    from netx.verify.sequential import initialized_bijection
    original=tmp_path/'original.v';candidate=tmp_path/'candidate.v'
    original.write_text('module original(input clk,rst,d,output reg q);always @(posedge clk) if(rst) q<=0;else q<=q^d;endmodule')
    good='module recovered(input clk,rst,d,output reg q);reg extra;always @(posedge clk) if(rst) begin q<=0;extra<=0;end else begin q<=q^d^extra;extra<=extra&d;end endmodule'
    for name,text,expected in [('valid',good,'equiv'),('reset',good.replace('q<=0','q<=1'),'unknown'),
                               ('update',good.replace('extra&d','extra|d'),'unknown')]:
        candidate.write_text(text)
        result=initialized_bijection(original,candidate,tmp_path/name,{'0':'q'},cells=None,clock='clk',
                                     reset_hint={'name':'rst','active':1},remaining=lambda:30)
        assert result['status']==expected,result
        if expected=='equiv':assert result['base_kind']=='synchronous_reset'


def test_replicated_candidate_state_relation_checks_base_reset_and_closure(tmp_path):
    from netx.verify.sequential import initialized_bijection
    original = tmp_path/'original.v'
    candidate = tmp_path/'candidate.v'
    original.write_text('module original(input clk,d,output [1:0] o);reg q=0;'
                        'always @(posedge clk) q<=q^d;assign o={q,q};endmodule')
    good = ('module recovered(input clk,d,output [1:0] o);reg q=0,extra=0;'
            'always @(posedge clk) begin q<=q^d;extra<=extra^d;end assign o={extra,q};endmodule')
    for name, text, mapping, expected in [
        ('equal', good, {'0':['q','extra']}, 'equiv'),
        ('constant_guess', good, {'0':'q'}, 'unknown'),
        ('wrong_initial', good.replace('extra=0','extra=1'), {'0':['q','extra']}, 'unknown'),
        ('unknown_initial', good.replace('extra=0','extra'), {'0':['q','extra']}, 'unknown'),
        ('wrong_step', good.replace('extra^d','extra|d'), {'0':['q','extra']}, 'unknown'),
        ('nonstate_alias', good, {'0':['q','d']}, 'unknown'),
    ]:
        candidate.write_text(text)
        result = initialized_bijection(original,candidate,tmp_path/name,mapping,
                                       cells=None,clock='clk',remaining=lambda:30)
        assert result['status']==expected,result
        if expected=='equiv':assert result['candidate_equal_invariants']==1
    original.write_text('module original(input clk,rst,d,output [1:0] o);reg q;'
                        'always @(posedge clk or posedge rst) if(rst)q<=0;else q<=q^d;assign o={q,q};endmodule')
    good = ('module recovered(input clk,rst,d,output [1:0] o);reg q,extra;'
            'always @(posedge clk or posedge rst) if(rst) begin q<=0;extra<=0;end '
            'else begin q<=q^d;extra<=extra^d;end assign o={extra,q};endmodule')
    for name,text,expected in [('async_equal',good,'equiv'),
                               ('wrong_reset',good.replace('extra<=0','extra<=1'),'unknown')]:
        candidate.write_text(text)
        result = initialized_bijection(original,candidate,tmp_path/name,{'0':['q','extra']},
                                       cells=None,clock='clk',remaining=lambda:30)
        assert result['status']==expected,result
    # Normalization can merge replicas on either side. Swapping the two
    # designs must still prove every original next-state bit, including a
    # replica that diverges only after a later input.
    candidate.write_text(original.read_text().replace('module original','module recovered'))
    for name,text,expected in [('original_replicas',good,'equiv'),
                               ('original_reset',good.replace('extra<=0','extra<=1'),'unknown'),
                               ('original_closure',good.replace('extra^d','extra|d'),'unknown')]:
        original.write_text(text.replace('module recovered','module original'))
        result = initialized_bijection(original,candidate,tmp_path/name,{'0':'q','1':'q'},
                                       cells=None,clock='clk',remaining=lambda:30)
        assert result['status']==expected,result
        if expected=='equiv':assert result['equal_invariants']==1


@pytest.mark.parametrize("family,variant", [("accumulator", 0), ("accumulator", 1), ("packet", 0), ("packet", 1)])
def test_constructed_transaction_oracles(family, variant, tmp_path):
    from benchmarks.dataset.hard_validation import exercise
    report = exercise(family, variant, tmp_path / "exercise")
    assert report["status"] == "PASS", report
    assert report["events"]["cancel_active"] > 0
    assert report["events"]["backpressure"] > 0
    if family == "accumulator" and variant:
        cycle = report["first_witness_cycle"]["threshold_exit"]
        # The witness must show an actual valid result, not only an input
        # transaction whose planned length would permit early completion.
        rows = (tmp_path / "exercise/simulation.log").read_text().splitlines()
        assert int(rows[cycle].split()[2], 16) == 1


@pytest.mark.parametrize('netx', [False, True])
def test_recovery_episode_hides_host_labels_and_log_paths(tmp_path, monkeypatch, netx):
    from exp import recovery
    sample = build(recovery_recipe(tmp_path), make_source(tmp_path, RECOVERY_RTL), tmp_path / "data")
    home = tmp_path / "config"
    home.mkdir()
    (home / "config.toml").write_text('model_provider="mock"\n[model_providers.mock]\nwire_api="responses"\nbase_url="http://127.0.0.1:9/v1"\n')
    monkeypatch.setenv("CODEX_HOME", str(home))
    original = recovery.isolated_command
    stages = []
    def inspected_command(work, state, relay, argv):
        stages.append(work.parent)
        code = ("from pathlib import Path;import os; "
                "data=Path('/proc/self/mountinfo').read_text(); "
                "data+=os.readlink('/proc/1/fd/1'); "
                "assert 'PRIVATE_CASE' not in data; "
                "assert not Path('/home/xudong/ws/prj/NetX/benchmarks').exists(); "
                "import subprocess,shutil,importlib.util; "
                "print('opaque paths and piped stdout verified')")
        if netx:
            code += (";p=subprocess.run(['netx','ops'],capture_output=True,text=True);assert p.returncode==0,p.stderr; "
                     "Path('/tools/netx/probe.txt').write_text('editable')")
        else:
            code += (";assert shutil.which('netx') is None;assert importlib.util.find_spec('netx') is None; "
                     "assert not Path('/runtime/netx_view.py').exists();assert not Path('/tools').exists(); "
                     "assert Path('/runtime/formal.py').exists();assert Path('/python-runtime').exists(); "
                     "Path('/work/own_analysis.py').write_text('print(42)'); "
                     "Path('/work/candidate.sv').write_text(Path('/work/netlist.v').read_text().replace('module original','module recovered')+Path('/work/cells.v').read_text()); "
                     "p=subprocess.run(['python3','/runtime/check.py','candidate.sv','online-check'],capture_output=True,text=True);assert p.returncode==0,p.stderr; "
                     "assert Path('online-check/result.json').exists();assert Path('online-check/gold.ys').exists(); "
                     "assert not Path('online-check/gold.json').exists();assert not Path('online-check/gate.v').exists(); "
                     "assert Path('/work/candidate.sv').is_file()")
        return original(work, state, relay, ["/usr/bin/python3", "-c", code])
    monkeypatch.setattr(recovery, "isolated_command", inspected_command)
    result = recovery.episode(sample, tmp_path / "PRIVATE_CASE", seconds=10, netx=netx)
    assert result["exit_code"] == 0
    assert result["model_calls"] == 0
    assert result["inputs_unchanged"]
    assert all(not path.exists() for path in stages)
    assert "opaque paths" in (tmp_path / "PRIVATE_CASE/events.jsonl").read_text()


def test_hard_publication_uses_earliest_submission_and_excludes_unknown(tmp_path, monkeypatch):
    from exp.recovery import Submissions
    from exp.hard import decision, publish
    from benchmarks.dataset.builder import sha256, write_json
    from benchmarks.dataset.recovery import check_candidate, review_candidate
    sample = build(recovery_recipe(tmp_path), make_source(tmp_path, RECOVERY_RTL), tmp_path / "data")
    episode = tmp_path / "episode"
    episode.mkdir()
    row = {"model": "gpt-6-astra", "effort": "high", "tools": "generic", "budget_seconds": 1800,
           "inputs_unchanged": True, "usage_complete": True, "model_calls": 4,
           "termination": "completed", "recovery_seconds": 4000,
           "input_hashes": {n: sha256(sample / "agent" / n) for n in ("netlist.v", "cells.v", "contract.json")}}
    now = [1700.]
    monkeypatch.setattr("exp.recovery.time.monotonic", lambda: now[0])
    submissions = Submissions(episode, row, 0)
    candidate = (sample / "evaluator/reference.v").read_text()
    early = submissions.capture(candidate)
    now[0] = 4000
    assert submissions.capture(candidate)["submitted_seconds"] == 1700
    assert decision(sample, episode)["status"] == "unresolved"
    evaluation = episode / "evaluation" / early["sha256"]
    check_candidate(sample, sample / "evaluator/reference.v", evaluation, timeout=30)
    review_candidate(sample, evaluation, ["Enabled byte addition and reset in the clocked block."], "test")
    assert decision(sample, episode)["status"] == "easy"
    with pytest.raises(DatasetError, match="not publishable"):
        publish(sample, episode, tmp_path / "hard")
    # The deadline ends recovery; a new late submission is not accepted.
    assert 'error' in submissions.capture(candidate+'\n// late version')
    # No complete submission by the deadline is sufficient. Independent
    # verification wall time cannot turn an early accepted result into hard.
    row['candidates']=[]
    row['recovery_seconds']=1800
    row['termination']='recovery_timeout'
    row['usage_complete']=False
    row['service_healthy']=True  # The host cancelled the last stream at deadline.
    write_json(episode / "episode.json", row)
    assert decision(sample, episode)["status"] == "hard"
    target = publish(sample, episode, tmp_path / "hard")
    assert set(p.name for p in target.iterdir()) == {"netlist.v", "rtl.v"}
    assert (tmp_path / "hard/sources.csv").read_text().splitlines()[0] == "circuit,dataset,module"
    with pytest.raises(DatasetError, match="duplicate"):
        publish(sample, episode, tmp_path / "hard")
    row["termination"] = "provider_http_503"
    write_json(episode / "episode.json", row)
    assert decision(sample, episode)["status"] == "excluded"
    row['termination']='recovery_timeout'
    row['tools']='netx'
    write_json(episode/'episode.json',row)
    assert decision(sample,episode)['status']=='excluded'
    row.update(tools='generic',budget_seconds=3600)
    write_json(episode/'episode.json',row)
    assert decision(sample,episode)['status']=='excluded'


def test_source_rtl_cost_retains_widths_and_expands_static_loops():
    from exp.rtl_cost import source_cost
    assert source_cost('module m(input [7:0] a,b,output [7:0] q);assign q=a&b;endmodule')['cost']==8
    assert source_cost('module m(input [7:0] a,output [7:0] q);assign q=~~a;endmodule')['cost']==16
    assert source_cost('module m(input [7:0] a,b,output [7:0] q);assign q=later;wire [7:0] later=a&b;endmodule')['cost']==8
    assert source_cost('module m(input [7:0] a,output [31:0] q);assign q={4{a}};endmodule')['cost']==4
    text='module m(input [3:0] a,b,output reg [3:0] q);integer i;always @* for(i=0;i<4;i=i+1) q[i]=a[i]&b[i];endmodule'
    assert source_cost(text)['cost']==16  # Per bit: three selects and one AND.


def test_service_retry_continues_with_fresh_attempt_and_other_designs(tmp_path, monkeypatch):
    from exp import recovery
    monkeypatch.setattr(recovery, 'isolation_preflight', lambda _: {'ok':True})
    monkeypatch.setattr(recovery.time, 'sleep', lambda _: None)
    calls=[]
    def episode(sample, output, **kwargs):
        calls.append((sample.name,output))
        termination='provider_http_503' if len(calls)==1 else 'completed'
        return {'termination':termination,'service_healthy':termination=='completed','evaluation':{'status':'test'}}
    monkeypatch.setattr(recovery,'episode',episode)
    rows=recovery.run([tmp_path/'first',tmp_path/'second'],tmp_path/'out',service_attempts=3)
    assert [r['termination'] for r in rows]==['completed','completed']
    assert [n for n,_ in calls]==['first','first','second']
    assert calls[1][1]==tmp_path/'out/retry-2/first'


def test_netx_diagnostic_view_preserves_step_logic(tmp_path):
    from exp.netx_view import make_view
    from netx.api.session import Session
    root = tmp_path / "input"
    root.mkdir()
    (root / "cells.v").write_text("module DFF(input C,D, output reg Q); always @(posedge C) Q<=D; endmodule")
    (root / "netlist.v").write_text("""module original(input clk,rst,en,a,output q);
wire d = rst ? 1'b0 : en ? q ^ a : q;
DFF ff(.C(clk),.D(d),.Q(q)); endmodule""")
    view = make_view(root / "netlist.v", root / "cells.v", tmp_path / "view")
    assert Session(str(view)).overview()["gates"] > 0
    # Prove the emitted step cone against an independently written next-state function.
    wrapper = tmp_path / "check.v"
    wrapper.write_text("""module check(input clk,rst,en,a,q0,output ok);
wire q,d0; diagnostic d(.*);
assign ok=(q==q0) && (d0==(rst ? 1'b0 : en ? q0^a : q0)); endmodule""")
    script = f"read_verilog -sv {view} {wrapper}; prep -top check -flatten; sat -verify -prove ok 1 -show-inputs"
    result = subprocess.run(["yosys", "-Q", "-p", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_pilot_report_excludes_infrastructure_and_uses_final_review(tmp_path):
    from exp.report import write_report
    from benchmarks.dataset.builder import write_json
    for name in ("accepted", "provider_error", "invalid"):
        write_json(tmp_path / "dataset" / name / "evaluator/build.json",
                   {"family": name, "origin": "constructed", "axis": "state",
                    "status": "qualified", "input_sha256": name})
        output = tmp_path / "recovery/round1" / name
        write_json(output / "episode.json",
                   {"inputs_unchanged": True, "termination": "provider_http_503" if name == "provider_error" else "completed",
                    "protocol_valid": name != "invalid", "recovery_seconds": 1,
                    "input_tokens": 10, "output_tokens": 2, "usage_complete": name != "provider_error",
                    "evaluation": {"success": False}})
        # Even a saved success must not override protocol/provider exclusion.
        write_json(output / "evaluation/result.json", {"success": True, "formal": {"status": "equiv"}})
    for directory in ("invalid-protocol/earlier", "transport-idle-probe"):
        write_json(tmp_path / "recovery" / directory / "episode.json",
                   {"termination": "completed", "recovery_seconds": 1, "usage_complete": True,
                    "input_tokens": 10, "output_tokens": 2})
    text = write_report(tmp_path).read_text()
    assert "已结束尝试 **3** 次" in text
    assert "可用于恢复结果分析 **1** 次" in text
    assert "抽象审核接受 **1** 次" in text
    assert "1 次协议无效尝试、1 次传输探测" in text
    assert "recovery/invalid-protocol/earlier/episode.json" in text
    assert "recovery/transport-idle-probe/episode.json" in text
    assert "（不完整）" in text
    retry = tmp_path / "recovery/round2/provider_error"
    write_json(retry / "episode.json", {"inputs_unchanged": True, "termination": "completed",
               "started_utc": "2026-10-15T12:00:00Z", "recovery_seconds": 2, "usage_complete": True,
               "input_tokens": 20, "output_tokens": 4})
    write_json(retry / "evaluation/result.json", {"success": True, "formal": {"status": "equiv"}})
    text = write_report(tmp_path).read_text()
    assert "已结束尝试 **4** 次" in text and "可用于恢复结果分析 **2** 次" in text
    assert "基础设施错误 **1** 次" in text and "抽象审核接受 **2** 次" in text
    assert "recovery/round2/provider_error/episode.json" in text
    assert "recovery/round1/provider_error/episode.json" in text


def test_formal_timeout_stops_solver_in_separate_process_group(tmp_path):
    import signal
    import sys
    import time
    from netx.verify.sequential import execute

    # Model SBY's solver layout, including a child that ignores graceful exit.
    child = ("import os,signal,time;from pathlib import Path;"
             "os.setpgrp();signal.signal(signal.SIGTERM,signal.SIG_IGN);"
             "Path('solver.pid').write_text(str(os.getpid()));time.sleep(30)")
    parent = ("import subprocess,sys,time;"
              f"subprocess.Popen([sys.executable,'-c',{child!r}],stdout=subprocess.DEVNULL);"
              "print('solver started',flush=True);time.sleep(30)")
    try:
        with pytest.raises(subprocess.TimeoutExpired) as error:
            execute([sys.executable, "-c", parent], tmp_path, 1)
        assert "solver started" in error.value.output
        pid = int((tmp_path / "solver.pid").read_text())
        for _ in range(100):
            stat = Path(f"/proc/{pid}/stat")
            try:
                state = stat.read_text().split(")", 1)[1].split()[0]
            except (FileNotFoundError, ProcessLookupError):
                break
            if state == "Z":
                break
            time.sleep(.01)
        else:
            pytest.fail("solver remained alive after tool deadline")
    finally:
        if (tmp_path / "solver.pid").exists():
            try:
                os.kill(int((tmp_path / "solver.pid").read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_verification_storage_keeps_evidence_and_skips_active_cases(tmp_path, monkeypatch):
    from exp.storage import LOG_BYTES, clean_completed, compact_log, prune_verification, verification_lock
    from netx.verify import sequential
    work=tmp_path/'finished'
    (work/'proof-2/model').mkdir(parents=True)
    (work/'proof-2/model/design.il').write_text('regenerable model')
    (work/'proof-2/logfile.txt').write_text('START\n' + 'x' * LOG_BYTES + '\nPASS\n')
    (work/'proof-2/trace.vcd').write_text('counterexample')
    for name in ('candidate.sv','result.json','named_state_map.json','proof.sby'):
        (work/name).write_text('retained evidence')
    (work/'gold.json').write_text('regenerable normalization')
    relation=work/'relation'; relation.mkdir()
    for name in ('left.ys','right.ys','left.json','right.json','left-step.json','right-step.json'):
        (relation/name).write_text('state-relation intermediate')
    log=work/'solver.log';log.write_text('START\n'+'x'*2048+'\nPASS\n')
    compact_log(log,512)
    assert log.stat().st_size<=512 and log.read_text().startswith('START') and log.read_text().endswith('PASS\n')
    with verification_lock(work,wait=True):
        assert prune_verification(work)==0
        assert (work/'gold.json').is_file()
    prune_verification(work)
    assert not (work/'gold.json').exists() and not (work/'proof-2/model').exists()
    assert {p.name for p in relation.iterdir()}=={'left.ys','right.ys'}
    assert (work/'proof-2/trace.vcd').read_text()=='counterexample'
    assert (work/'proof-2/logfile.txt').stat().st_size <= LOG_BYTES
    assert (work/'proof-2/logfile.txt').read_text().endswith('PASS\n')
    assert all((work/n).exists() for n in ('candidate.sv','result.json','named_state_map.json','proof.sby'))
    live=tmp_path/'run/dataset/live/evaluator'
    live.mkdir(parents=True)
    (live/'build.json').write_text('{"status":"prepared"}')
    (live/'elaborated.json').write_text('active input')
    clean_completed(tmp_path/'run')
    assert (live/'elaborated.json').read_text()=='active input'
    moving=tmp_path/'run/preparation-errors/moving/build.json'
    moving.parent.mkdir(parents=True);moving.write_text('{"status":"qualified"}')
    read_text=Path.read_text
    def moved_record(path, *args, **kwargs):
        if path==moving:
            moving.unlink()
            raise FileNotFoundError(path)
        return read_text(path,*args,**kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path,'read_text',moved_record)
        clean_completed(tmp_path/'run')
    assert (live/'elaborated.json').read_text()=='active input'
    monkeypatch.setattr(sequential,'WORK_BYTES',1)
    with pytest.raises(OSError,match='workspace exceeded'):
        sequential.execute(['python3','-c','import time;time.sleep(30)'],work,.2)


def test_solver_output_is_bounded_during_capture_and_retains_timeout_evidence(tmp_path, monkeypatch):
    import subprocess
    import sys
    from netx.verify import sequential
    monkeypatch.setattr(sequential, 'LOG_BYTES', 1024)
    command = "import sys; print('START', flush=True); sys.stdout.write('x'*1000000); print('END', flush=True)"
    run = sequential.execute([sys.executable, '-c', command], tmp_path, 5)
    assert run.returncode == 0 and len(run.stdout.encode()) <= 1024
    assert run.stdout.startswith('START\n') and run.stdout.endswith('END\n')
    assert '[log truncated:' in run.stdout
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        sequential.execute([sys.executable, '-c', command + '; import time; time.sleep(30)'], tmp_path, .5)
    assert len(caught.value.output.encode()) <= 1024
    assert caught.value.output.startswith('START\n') and caught.value.output.endswith('END\n')


def test_gold_resource_failure_is_terminal_and_not_a_difficulty_result(tmp_path, monkeypatch):
    from benchmarks.dataset import recovery
    sample=build(recovery_recipe(tmp_path),make_source(tmp_path,RECOVERY_RTL),tmp_path/'data',prepare_only=True)
    def limited(*args,**kwargs):
        raise OSError('verification workspace exceeded 8 GiB')
    monkeypatch.setattr(recovery,'qualify_reference',limited)
    row=recovery.qualify_prepared(sample)
    assert row['status']=='proof_error' and row['proof']['error_kind']=='tool_error'
    assert (sample/'agent/netlist.v').exists() and (sample/'evaluator/reference.v').exists()
    with pytest.raises(DatasetError,match='already been attempted'):
        recovery.qualify_prepared(sample)


@pytest.mark.parametrize("mode,hits,status", [("recover", 2, 200), ("exhaust", 3, 503),
                                              ("cooldown", 1, 503), ("partial", 1, 200), ("deadline", 1, 200),
                                              ('rate_limit',1,200)])
def test_recovery_proxy_bounded_retries_and_error_evidence(tmp_path, monkeypatch, mode, hits, status):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import httpx
    from exp.model_proxy import BudgetProxy
    config = tmp_path / "config"
    config.mkdir()
    (config / "config.toml").write_text('model_provider="mock"\n[model_providers.mock]\nwire_api="responses"\nbase_url="http://127.0.0.1:9/v1"\n')
    monkeypatch.setenv("CODEX_HOME", str(config))
    received = []

    class Backend(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            received.append((self.headers.get("session-id"), self.rfile.read(int(self.headers["Content-Length"]))))
            failed = mode in {"exhaust", "cooldown"} or (mode == "recover" and len(received) == 1)
            self.send_response(503 if failed else 200)
            self.send_header("Content-Type", "application/json" if failed else "text/event-stream")
            if mode == "cooldown":
                self.send_header("Retry-After", "61")
            self.end_headers()
            if failed:
                self.wfile.write(b'{"error":"busy; Bearer test-secret"}')
            elif mode=='rate_limit':
                self.wfile.write(b'data: {"type":"error","error":{"code":"rate_limit_exceeded","message":"token rate limit"}}\n\n')
            elif mode in {"partial", "deadline"}:
                if mode == 'deadline':
                    proxy.deadline_reached.set()
                    proxy.cancelled.set()
                self.wfile.write(b'data: {"type":"response.created"}\n\n')
            else:
                event = {"type": "response.completed", "response": {"status": "completed", "model": "mock",
                         "usage": {"input_tokens": 10, "output_tokens": 3}}}
                self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    proxy = BudgetProxy(tmp_path / "requests.jsonl", output_tokens=None, retries=2, trust_env=False)
    proxy.endpoint = f"http://127.0.0.1:{server.server_port}/responses"
    proxy._auth_headers = lambda: {"Authorization": "Bearer test-secret"}
    try:
        response = httpx.post(proxy.url + "/responses", json={"model": "mock"}, headers={"session-id": "session"}, timeout=10)
        assert response.status_code == status
        assert len(received) == hits and all(item == received[0] for item in received)
        text = (tmp_path / "requests.jsonl").read_text()
        assert "test-secret" not in text
        row = json.loads(text)
        assert row["upstream_attempts"] == hits
        assert not proxy.usage()["usage_complete"]
        if mode == 'deadline':
            assert row['interrupted_at_recovery_deadline']
            assert proxy.usage()['service_healthy']
            assert not proxy.stop.is_set()
        elif mode == "recover":
            assert not proxy.stop.is_set()
            assert proxy.usage()["output_tokens"] == 3
            assert row["upstream_errors"][0]["body"].endswith('[redacted]"}')
        else:
            assert proxy.stop.is_set()
            expected = 'provider_rate_limit' if mode=='rate_limit' else 'transport_error' if mode=='partial' else 'provider_http_503'
            assert proxy.stop_reason == expected
        if mode != 'deadline':
            assert not proxy.usage()['service_healthy']
    finally:
        proxy.close()
        server.shutdown(); server.server_close()


SEQUENTIAL_FIXTURE = """
module arithmetic(input [7:0] a, b, output [15:0] product);
  assign product = a * b;
endmodule

module dut(input clk, rst, input [7:0] a, b, input select_product,
           output reg [15:0] result, output nonzero);
  wire [15:0] product;
  arithmetic u_arithmetic(.a(a), .b(b), .product(product));
  always @(posedge clk)
    if (rst)
      result <= 16'h0000;
    else
      result <= select_product ? product : {8'h00, a};
  assign nonzero = |result;
endmodule
"""


def make_source(
    tmp_path: Path, rtl: str = SEQUENTIAL_FIXTURE, name: str = "source"
) -> Path:
    root = tmp_path / name
    root.mkdir()
    (root / "design.v").write_text(rtl)
    (root / "LICENSE").write_text("Test fixture; MIT.\n")
    return root


def make_recipe(tmp_path: Path, sample_id: str = "fixture") -> Path:
    recipe = {
        "schema_version": 1,
        "id": sample_id,
        "project": {
            "name": "test fixture",
            "upstream_url": "https://example.invalid/fixture",
        },
        "source": {
            "top": "dut",
            "verilog_files": ["design.v"],
            "files": ["design.v", "LICENSE"],
            "include_dirs": [],
            "defines": [],
        },
        "arithmetic": {
            "modules": ["arithmetic"],
            "sequential": False,
        },
        "formal": {
            "clock": "clk",
            "reset": "rst",
            "reset_active": 1,
            "compare_outputs": ["result", "nonzero"],
            "expected": "equivalent",
            "proof_timeout_seconds": 30,
            "btor_depth": 5,
            "btor_timeout_seconds": 30,
        },
    }
    path = tmp_path / f"{sample_id}.json"
    path.write_text(json.dumps(recipe))
    return path


def test_prepare_only_builds_partial_sequential_sample(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    recipe = make_recipe(tmp_path)
    sample = build(
        recipe,
        source,
        tmp_path / "data",
        prepare_only=True,
    )

    spec = (sample / "spec/model.v").read_text()
    control = (sample / "impl/model.v").read_text()
    gates = (sample / "impl/netlist.v").read_text()
    dut = (sample / "formal/dut.sv").read_text()
    btor = (sample / "formal/dut.btor2").read_text()
    aig = (sample / "formal/dut.aig").read_bytes()
    metadata = json.loads((sample / "meta.json").read_text())
    dataset_root = sample.parents[1]

    assert sample == tmp_path / "data/SEC/fixture"
    assert (dataset_root / "LEC").is_dir()
    assert (dataset_root / "SEC").is_dir()
    assert " * " in spec
    assert "\\$mul" not in gates
    assert any(gate in gates for gate in ("NAND2", "NOR2", "AND2", "XOR2"))
    assert not (sample / "impl/primitive.lib").exists()
    assert not (sample / "impl/primitive_cell.v").exists()
    assert (dataset_root / "lib/primitive.lib").is_file()
    assert (dataset_root / "lib/primitive_cell.v").is_file()
    library = (dataset_root / "lib/primitive.lib").read_text()
    assert "cell(DFF_PP0)" in library
    assert "cell(ZERO)" not in library
    assert "cell(ONE)" not in library
    assert "module ZERO" not in (dataset_root / "lib/primitive_cell.v").read_text()
    assert metadata == {
        "source": "https://example.invalid/fixture",
        "module": "dut",
        "ip": ["arithmetic"],
    }
    assert "module impl__dut" in control
    assert "always @(posedge clk)" in control
    assert "module impl__arithmetic" not in control
    assert dut.startswith("module dut(")
    assert "assume(rst == 1'b1)" in dut
    assert "if (f_past_valid) assert" in dut
    assert any(" state " in f" {line} " for line in btor.splitlines())
    assert any(" next " in f" {line} " for line in btor.splitlines())
    assert any(" bad " in f" {line} " for line in btor.splitlines())
    assert aig.startswith((b"aig", b"aag"))
    assert sorted(path.name for path in (sample / "formal").iterdir()) == [
        "dut.aig",
        "dut.btor2",
        "dut.sv",
    ]
    for transient in ("source", "reports", "logs", "traces"):
        assert not (sample / transient).exists()

    validation = validate_sample(sample)
    assert validation["valid"] is True
    assert validation["module"] == "dut"
    assert validation["ip"] == ["arithmetic"]
    for path in sample.rglob("*"):
        if path.is_file() and path.suffix != ".aig":
            assert str(tmp_path) not in path.read_text()


def test_supports_combinational_top(tmp_path: Path) -> None:
    rtl = """
module arithmetic(input [3:0] a, b, output [7:0] product);
  assign product = a * b;
endmodule
module dut(input [3:0] a, b, input select_product,
           output [7:0] result, output nonzero);
  wire [7:0] product;
  arithmetic u_arithmetic(a, b, product);
  assign result = select_product ? product : {4'h0, a};
  assign nonzero = |result;
endmodule
"""
    source = make_source(tmp_path, rtl)
    recipe = json.loads(make_recipe(tmp_path, "combinational").read_text())
    recipe["formal"]["clock"] = None
    recipe["formal"]["reset"] = None
    recipe_path = tmp_path / "combinational.json"
    recipe_path.write_text(json.dumps(recipe))
    sample = build(recipe_path, source, tmp_path / "data", prepare_only=True)
    assert sample == tmp_path / "data/LEC/combinational"
    dut = (sample / "formal/dut.sv").read_text()
    assert "always @*" in dut
    assert "f_past_valid" not in dut
    metadata = json.loads((sample / "meta.json").read_text())
    assert set(metadata) == {"source", "module", "ip"}


@pytest.mark.parametrize("architecture", ["wallace", "dadda"])
def test_structural_multiplier_architectures(tmp_path: Path, architecture: str) -> None:
    rtl = """
module arithmetic(input signed [4:0] a, input [3:0] b,
                  output signed [9:0] product);
  assign product = a * b;
endmodule
module dut(input signed [4:0] a, input [3:0] b,
           output signed [9:0] product);
  arithmetic u_arithmetic(a, b, product);
endmodule
"""
    source = make_source(tmp_path, rtl)
    sample_id = f"structural_{architecture}"
    recipe_data = json.loads(make_recipe(tmp_path, sample_id).read_text())
    recipe_data["formal"].update(
        {
            "clock": None,
            "reset": None,
            "compare_outputs": ["product"],
        }
    )
    recipe_data["arithmetic"]["multiplier_architecture"] = architecture
    recipe = tmp_path / f"{sample_id}.json"
    recipe.write_text(json.dumps(recipe_data))

    sample = build(recipe, source, tmp_path / "data", prepare_only=True)
    gates = (sample / "impl/netlist.v").read_text()
    multiplier = json.loads((sample / "impl/multiplier.json").read_text())

    assert "\\$mul" not in gates
    assert multiplier["architecture"] == architecture
    assert multiplier["generator"] == "netx-structural-v1"
    assert multiplier["configurations"]
    assert multiplier["configurations"][0]["partial_products"] == 20
    if architecture == "wallace":
        assert multiplier["configurations"][0]["half_adders"] == 0
    else:
        assert multiplier["configurations"][0]["half_adders"] > 0

    primitive = sample.parents[1] / "lib" / "primitive_cell.v"
    proof = subprocess.run(
        [
            "yosys",
            "-Q",
            "-p",
            (
                f"read_verilog -formal -sv {primitive} "
                "spec/model.v impl/model.v impl/netlist.v formal/dut.sv; "
                "prep -top dut; flatten; chformal -lower; opt_clean; "
                "sat -verify -prove-asserts"
            ),
        ],
        cwd=sample,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )
    assert proof.returncode == 0, proof.stdout


def test_stateful_arithmetic_requires_explicit_contract(tmp_path: Path) -> None:
    rtl = """
module arithmetic(input clk, input [7:0] a, b, output reg [15:0] product);
  always @(posedge clk) product <= a * b;
endmodule
module dut(input clk, rst, input [7:0] a, b, input select_product,
           output [15:0] result, output nonzero);
  arithmetic u_arithmetic(clk, a, b, result);
  assign nonzero = |result;
endmodule
"""
    source = make_source(tmp_path, rtl)
    recipe = make_recipe(tmp_path, "stateful_arithmetic")
    with pytest.raises(DatasetError, match="contains state.*sequential=false"):
        build(recipe, source, tmp_path / "data", prepare_only=True)

    recipe_data = json.loads(recipe.read_text())
    recipe_data["id"] = "stateful_arithmetic_allowed"
    recipe_data["arithmetic"]["sequential"] = True
    allowed = tmp_path / "stateful_arithmetic_allowed.json"
    allowed.write_text(json.dumps(recipe_data))
    sample = build(allowed, source, tmp_path / "data", prepare_only=True)
    gates = (sample / "impl/netlist.v").read_text()
    assert "\\$mul" not in gates
    assert "DFF_P " in gates
    assert "$_SDFF_" not in gates
    assert "$_DFF_" not in gates


def test_parameterized_arithmetic_can_include_submodules(tmp_path: Path) -> None:
    rtl = """
module helper #(parameter W = 4)
  (input [W-1:0] a, b, output [W:0] sum);
  assign sum = a + b;
endmodule
module arithmetic #(parameter W = 4)
  (input [W-1:0] a, b, output [2*W-1:0] result);
  wire [W:0] sum;
  helper #(.W(W)) i_helper(a, b, sum);
  assign result = (a * b) + sum;
endmodule
module dut(input clk, rst, input [3:0] a, b, input select_product,
           output [7:0] result, output nonzero);
  arithmetic #(.W(4)) i_arithmetic(a, b, result);
  assign nonzero = |result;
endmodule
"""
    source = make_source(tmp_path, rtl)
    recipe_data = json.loads(
        make_recipe(tmp_path, "parameterized_hierarchy").read_text()
    )
    recipe_data["arithmetic"]["include_submodules"] = True
    recipe = tmp_path / "parameterized_hierarchy.json"
    recipe.write_text(json.dumps(recipe_data))

    sample = build(recipe, source, tmp_path / "data", prepare_only=True)
    gates = (sample / "impl/netlist.v").read_text()
    metadata = json.loads((sample / "meta.json").read_text())

    assert gates.count("module ") == 2
    assert "\\$mul" not in gates
    assert "\\$add" not in gates
    assert metadata["ip"] == ["arithmetic"]


def test_rejects_missing_source_entry(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    recipe_path = make_recipe(tmp_path, "bad_source_entry")
    recipe = json.loads(recipe_path.read_text())
    recipe["source"]["verilog_files"] = ["missing.v"]
    recipe_path.write_text(json.dumps(recipe))
    with pytest.raises(DatasetError, match="missing from source.files"):
        build(recipe_path, source, tmp_path / "data", prepare_only=True)


def test_refuses_to_overwrite_existing_sample(tmp_path: Path) -> None:
    source = make_source(tmp_path)
    recipe = make_recipe(tmp_path, "no_overwrite")
    build(recipe, source, tmp_path / "data", prepare_only=True)
    unrelated = tmp_path / "data" / "unrelated"
    unrelated.mkdir()
    marker = unrelated / "keep"
    marker.write_text("keep")
    with pytest.raises(DatasetError, match="refusing to overwrite"):
        build(recipe, source, tmp_path / "data", prepare_only=True)
    assert marker.read_text() == "keep"


def test_modified_impl_root_builds_with_minimal_metadata(tmp_path: Path) -> None:
    spec_source = make_source(tmp_path, name="spec_source")
    impl_rtl = SEQUENTIAL_FIXTURE.replace(
        "select_product ? product : {8'h00, a}",
        "select_product ? product : {8'h00, b}",
    )
    impl_source = make_source(tmp_path, impl_rtl, name="impl_source")
    recipe = make_recipe(tmp_path, "modified_control")
    sample = build(
        recipe,
        spec_source,
        tmp_path / "data",
        impl_root=impl_source,
        prepare_only=True,
    )
    metadata = json.loads((sample / "meta.json").read_text())
    assert metadata == {
        "source": "https://example.invalid/fixture",
        "module": "dut",
        "ip": ["arithmetic"],
    }


def test_elastic_output_alignment_delays_spec_only(tmp_path: Path) -> None:
    sample = tmp_path / "sample"
    (sample / "formal").mkdir(parents=True)
    design = {
        "modules": {
            "pipe": {
                "ports": {
                    "clk": {"direction": "input", "bits": [1]},
                    "rst_n": {"direction": "input", "bits": [2]},
                    "out_ready": {"direction": "input", "bits": [3]},
                    "in_valid": {"direction": "input", "bits": [4]},
                    "in_data": {"direction": "input", "bits": list(range(5, 13))},
                    "in_ready": {"direction": "output", "bits": [13]},
                    "out_valid": {"direction": "output", "bits": [14]},
                    "out_data": {
                        "direction": "output",
                        "bits": list(range(15, 23)),
                    },
                }
            }
        }
    }
    recipe = {
        "source": {"top": "pipe"},
        "formal": {
            "clock": "clk",
            "reset": "rst_n",
            "reset_active": 0,
            "compare_outputs": ["in_ready", "out_data", "out_valid"],
            "elastic_output_alignment": {
                "ready_input": "out_ready",
                "ready_output": "in_ready",
                "valid_output": "out_valid",
                "data_outputs": ["out_data"],
            },
        },
    }

    _generate_dut(sample, recipe, design)
    dut = (sample / "formal/dut.sv").read_text()

    assert ".out_ready(spec_align_ready)" in dut
    assert ".out_ready(out_ready)" in dut
    assert "assign spec_align_ready = ~spec_align_valid | out_ready;" in dut
    assert "spec_align_valid <= spec_out_valid;" in dut
    assert "spec_align_out_data <= spec_out_data;" in dut
    assert (
        "assert({spec_in_ready, spec_align_out_data, spec_align_valid} == "
        "{impl_in_ready, impl_out_data, impl_out_valid});"
    ) in dut


def test_full_build_requires_sby_and_btor_solver(tmp_path: Path) -> None:
    flight = preflight()
    if flight["ok"]:
        pytest.skip("full OSS CAD Suite toolchain is installed")
    source = make_source(tmp_path)
    recipe = make_recipe(tmp_path, "missing_formal_tools")
    with pytest.raises(DatasetError, match="full build requirements are missing"):
        build(recipe, source, tmp_path / "data")


def test_sby_internal_timeout_is_reported_as_timeout() -> None:
    status, engine = _parse_autotune(
        "SBY summary: engine_0 (btor btormc) did not return a status\n"
        "SBY DONE (TIMEOUT, rc=8)\n"
    )
    assert status == "TIMEOUT"
    assert engine is None


def test_sby_lowercase_engine_status_records_selected_engine() -> None:
    status, engine = _parse_autotune(
        "SBY summary: engine_1 (btor pono) returned pass\nSBY DONE (PASS, rc=0)\n"
    )
    assert status == "PASS"
    assert engine == "btor pono"


def test_or1200_integration_when_source_is_supplied(tmp_path: Path) -> None:
    root_value = os.environ.get("OR1200_ROOT")
    if not root_value:
        pytest.skip("set OR1200_ROOT to run the offline OR1200 integration test")
    if not preflight()["ok"]:
        pytest.skip("full OSS CAD Suite toolchain is required")
    recipe = Path("benchmarks/dataset/recipes/or1200_mult_mac.json")
    sample = build(recipe, Path(root_value), tmp_path / "data")
    report = validate_sample(sample)
    assert report["valid"] is True
    assert report["btor2"]["bad_count"] >= 1
