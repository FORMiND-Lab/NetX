"""Actual component semantics and all wiring must prove before composition."""
import copy
import re
from netx.api.session import Session
from netx.providers import mixed
from netx.verify.compositional import verify

SOURCE='''module top(a,b,c,y,z);
input a,b,c;output [2:0] y;output z;wire [1:0] sum;wire carry;
xor g0(sum[0],a,b);and g1(sum[1],a,b);
xor g2(y[0],sum[0],c);and g3(carry,sum[0],c);
xor g4(y[1],sum[1],carry);and g5(y[2],sum[1],carry);
or g6(z,a,c);endmodule'''


def prepared(tmp_path,group=False):
    source=re.sub(r'\ba\b','netx_a',SOURCE) if group else SOURCE
    p=tmp_path/'source.v';p.write_text(source);s=Session(str(p))
    if group:
        s.group('grp',['netx_a','b']);expr='(grp & 1) + (grp >> 1)'
    else:expr='a+b'
    assert s.replace('s_first',['sum[0]','sum[1]'],expr)['status']=='equiv'
    assert s.replace('a_result',['y[0]','y[1]','y[2]'],'s_first+c')['status']=='equiv'
    return s


def test_dependent_word_export_proves_actual_modules_and_residual_wiring(tmp_path):
    s=prepared(tmp_path);result=mixed.finalize_public(s)
    assert result['status']=='proved',result
    proof=result['artifact_proof']
    assert proof['method']=='actual-hierarchy-compositional-certificate'
    assert len(proof['original_replays'])==len(proof['components'])==2
    assert all(r['affine_attempt']['status']=='proved' for r in proof['components'])
    assert proof['composition']['observed_component_input_buses']==4
    assert proof['composition']['cut_input_bits']==5
    assert {r['po'] for r in proof['outputs']}=={'y','z'}


def test_wrong_component_input_is_not_hidden_by_free_output_abstraction(tmp_path):
    s=prepared(tmp_path);text=mixed.compose_public(s)
    assert '.c(c)' in text
    bad=text.replace('.c(c)','.c(a)',1);proof=verify(s,bad)
    assert proof['status']=='unknown',proof
    assert all(r['status']=='proved' for r in proof['components'])
    assert proof['composition']['status']=='cex'


def test_wrong_public_output_bit_order_and_residual_are_checked(tmp_path):
    s=prepared(tmp_path);text=mixed.compose_public(s)
    bad_order=text.replace(r'.y(\y )',r'.y({\y [0],\y [1],\y [2]})')
    bad_residual=text.replace(r'output \z ;',r'output \z ; wire wrong_z; assign \z = ~wrong_z;').replace(r'.z(\z )','.z(wrong_z)')
    for bad in [bad_order,bad_residual]:
        assert bad!=text
        proof=verify(s,bad)
        assert proof['status']=='unknown' and proof['composition']['status']=='cex',proof


def test_actual_component_body_is_not_trusted_from_its_name(tmp_path):
    s=prepared(tmp_path);text=mixed.compose_public(s)
    assert ' + ' in text
    proof=verify(s,text.replace(' + ',' - ',1))
    assert proof['status']=='unknown',proof
    assert proof['components'][0]['affine_attempt']['status']=='refuted'
    assert 'composition' not in proof


def test_forged_original_word_claim_is_reproved(tmp_path):
    s=prepared(tmp_path);text=mixed.compose_public(s);s.entries['s_first']['expr']='a-b'
    s.proof_links={'s_first':{'status':'proved'}}
    proof=verify(s,text)
    assert proof['status']=='unknown' and proof['original_replays'][0]['status']!='equiv'
    assert not proof['components']


def test_group_ports_and_reserved_public_names_preserve_all_bindings(tmp_path):
    s=prepared(tmp_path,group=True);proof=verify(s,mixed.compose_public(s))
    assert proof['status']=='proved',proof
    assert [r['module'] for r in proof['components']]==['netx_r1','netx_r2']
    assert proof['components'][0]['polynomial_attempt']['status']=='proved'


def test_failed_local_certificate_can_fall_back_to_full_actual_output_check(tmp_path,monkeypatch):
    s=prepared(tmp_path)
    from netx.verify import compositional
    monkeypatch.setattr(compositional,'verify',lambda *a,**k:{'status':'unknown','reason':'deliberately unsupported'})
    result=mixed.finalize_public(s)
    assert result['status']=='proved',result
    assert result['artifact_proof']['compositional_attempt']['status']=='unknown'


def test_later_group_does_not_erase_earlier_component_raw_input_bindings(tmp_path):
    p=tmp_path/'later-group.v';p.write_text(SOURCE);s=Session(str(p))
    assert s.replace('s_first',['sum[0]','sum[1]'],'a+b')['status']=='equiv'
    s.group('later_group',['a','b'])
    assert s.replace('a_result',['y[0]','y[1]','y[2]'],'s_first+c')['status']=='equiv'
    proof=verify(s,mixed.compose_public(s))
    assert proof['status']=='proved',proof
    assert [r['module'] for r in proof['components']]==['netx_r0','netx_r2']


def test_public_range_direction_is_not_silently_reinterpreted(tmp_path):
    s=prepared(tmp_path);text=mixed.compose_public(s)
    before=r'output [2:0] \y ';after=r'output [0:2] \y '
    assert before in text
    proof=verify(s,text.replace(before,after))
    assert proof['status']=='unknown' and 'port range' in proof['reason'],proof


def independent_products(tmp_path):
    p=tmp_path/'products.v';p.write_text("""module top(a,b,c,d,y,z);
input a,b,c,d;output y,z;wire p,q;
and g0(p,a,b);and g1(q,c,d);xor g2(y,p,q);and g3(z,p,c);endmodule""")
    s=Session(str(p))
    assert s.replace('product_ab',['p'],'a*b')['status']=='equiv'
    assert s.replace('product_cd',['q'],'c*d')['status']=='equiv'
    return s


def test_independent_nonlinear_components_prove_without_flattened_output_miter(tmp_path,monkeypatch):
    from netx.verify import artifact
    s=independent_products(tmp_path)
    def unavailable(*args,**kwargs):
        raise AssertionError('full gate comparison must not be needed after complete composition')
    monkeypatch.setattr(artifact,'verify_hybrid_public',unavailable)
    result=mixed.finalize_public(s);proof=result['artifact_proof']
    assert result['status']=='proved',result
    assert result['residual_gates']==2 and result['proved_outputs']==2
    assert proof['method']=='actual-hierarchy-compositional-certificate'
    assert len(proof['original_replays'])==len(proof['components'])==2
    assert all(r['status']=='equiv' for r in proof['original_replays'])
    assert all(r['affine_attempt']['status']=='unknown' and r['polynomial_attempt']['status']=='proved' for r in proof['components'])
    assert proof['composition']['observed_component_input_buses']==4
    assert {r['po'] for r in proof['outputs']}=={'y','z'}


def test_independent_component_failure_is_retained_before_full_fallback(tmp_path,monkeypatch):
    from netx.verify import compositional
    s=independent_products(tmp_path)
    monkeypatch.setattr(compositional,'verify',lambda *args,**kwargs:{'status':'unknown','reason':'bounded component check unavailable'})
    result=mixed.finalize_public(s)
    assert result['status']=='proved',result
    assert result['artifact_proof']['compositional_attempt']['status']=='unknown'
    assert all(r['method']=='direct-output-miter' for r in result['artifact_proof']['outputs'])


def test_independent_nonlinear_component_corruption_cannot_pass_composition(tmp_path):
    s=independent_products(tmp_path);text=mixed.compose_public(s)
    assert ' * ' in text
    proof=verify(s,text.replace(' * ',' + ',1))
    assert proof['status']=='unknown' and 'composition' not in proof,proof
    assert proof['components'][0]['status']=='unknown'
    assert proof['components'][0]['fallback']['status']=='cex'
