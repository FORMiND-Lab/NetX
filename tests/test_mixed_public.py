from pathlib import Path
from netx.application.service import Investigation
from netx.circuit.verilog import parse_verilog_netlist


def test_partial_overlay_exports_original_ports_and_proves_all_outputs(tmp_path):
    path=tmp_path/'mixed.v';path.write_text('''module top(netx_a,b,y,z);
input [1:0] netx_a,b;output [1:0] y;output z;
xor g0(y[0],netx_a[0],b[0]);xor g1(y[1],netx_a[1],b[1]);
and g2(z,netx_a[0],b[1]);endmodule''')
    app=Investigation(tmp_path/'db');sid=app.open({'path':str(path)})['session_id']
    def call(op,args):return app.call({'session_id':sid,'operation':op,'arguments':args,'timeout':30.0})
    assert call('finalize',{})['status']=='unknown'
    # Preserve the original external identifier netx_a rather than its
    # internally encoded name.
    replacement=call('replace',{'name':'word_y','bits':['y[0]','y[1]'],'expr':'netx_a ^ b'})
    assert replacement['status']=='proved',replacement
    result=call('finalize',{})
    assert result['status']=='proved',result
    r=result['result'];assert r['representation']=='mixed-bit-word' and r['residual_gates']==1
    assert r['word_replacements']==1 and r['proved_outputs']==2
    assert r['rtl_cost_audit']['status']=='measured' and r['quality_accepted'] is False
    assert r['rtl_cost_audit']['candidate_sha256']==r['artifact_proof']['artifact_sha256']
    assert '\\netx_a ' in r['candidate_verilog'] and '\\z ' in r['candidate_verilog']
    assert call('finalize',{'mode':'expressions'})['status']=='unknown'


def test_actual_public_wrapper_is_checked_and_reserved_names_are_safe(tmp_path,monkeypatch):
    from netx.api.session import Session
    from netx.providers import mixed
    path=tmp_path/'reserved.v';path.write_text('''module top(netx_all,b,y,z);
input [1:0] netx_all,b;output [1:0] y;output z;
xor g0(y[0],netx_all[0],b[0]);xor g1(y[1],netx_all[1],b[1]);
and g2(z,netx_all[0],b[1]);endmodule''')
    session=Session(str(path))
    assert session.replace('word_y',['y[0]','y[1]'],'netx_all ^ b')['status']=='equiv'
    assert mixed.finalize_public(session)['status']=='proved'
    real=mixed.compose_public
    monkeypatch.setattr(mixed,'compose_public',lambda s:real(s).replace('netx_public_bits[1:0]','netx_public_bits[2:1]'))
    assert mixed.finalize_public(session)['status']=='refuted'


def test_bad_witness_cannot_refute_equal_artifacts(tmp_path):
    from netx.verify.artifact import verify_hybrid_public
    from netx.expr import ast
    text="module top(a,b,y);input a,b;output y;xor g(y,a,b);endmodule"
    original=parse_verilog_netlist(text)
    proof=verify_hybrid_public(original,text,{'y':ast.Const(0)})
    assert proof['status']=='proved',proof
    assert proof['outputs'][0]['method']=='witness-fallback-output-miter'
    assert all(row['status']=='refuted' for row in proof['outputs'][0]['checks'])


def test_word_certificate_and_residual_gate_certificate_are_both_required(tmp_path):
    from netx.api.session import Session
    from netx.providers import mixed
    path=tmp_path/'certs.v';path.write_text("module top(a,b,y,z);input [1:0] a,b;output [1:0] y;output z;xor g(y[0],a[0],b[0]);xor h(y[1],a[1],b[1]);and k(z,a[0],b[1]);endmodule")
    session=Session(str(path));assert session.replace('word_y',['y[0]','y[1]'],'a ^ b')['status']=='equiv'
    result=mixed.finalize_public(session)
    assert result['status']=='proved',result
    methods={row['po']:row['method'] for row in result['artifact_proof']['outputs']}
    assert methods=={'y':'compositional-certificate','z':'compositional-certificate'}
    proof=result['artifact_proof']
    assert len(proof['original_replays'])==len(proof['components'])==1
    assert proof['composition']['status']=='equiv'
    assert proof['composition']['observed_component_input_buses']==2
