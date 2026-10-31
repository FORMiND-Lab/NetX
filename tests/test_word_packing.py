import pytest
from netx.api.session import Session
from netx.providers import mixed
from netx.verify.compositional import verify
from netx.verify.cec import miter_texts,netlist_to_verilog
from netx.circuit.netlist import Word

SOURCE='''module top(a,b,c,y,z);
input a,b,c;output [2:0] y;output z;wire [1:0] sum;wire carry;
xor g0(sum[0],a,b);and g1(sum[1],a,b);
xor g2(y[0],sum[0],c);and g3(carry,sum[0],c);
xor g4(y[1],sum[1],carry);and g5(y[2],sum[1],carry);
or g6(z,a,c);endmodule'''


@pytest.mark.parametrize('reserved',[False,True])
@pytest.mark.parametrize('reverse',[False,True])
def test_full_scalar_and_vector_outputs_have_no_packing_select_cost(tmp_path,reserved,reverse):
    import re
    z='netx_public_bits' if reserved else 'z'
    source=re.sub(r'\bz\b',z,SOURCE);p=tmp_path/'input.v';p.write_text(source);s=Session(str(p))
    if reverse:
        s.base.out_words.reverse();s.base.pos=[b for w in s.base.out_words for b in w.bits]
    assert s.replace('full_y',['y[0]','y[1]','y[2]'],'a+b+c')['status']=='equiv'
    assert s.replace('full_z',[z],'a|c')['status']=='equiv'
    result=mixed.finalize_public(s)
    assert result['status']=='proved' and result['residual_gates']==0,result
    cost=result['rtl_cost_audit']
    assert cost['candidate_cost']==4 and cost['candidate_cost_by_operator'].get('select',0)==0 and cost['candidate_cost_by_operator'].get('concat',0)==0,cost
    assert result['artifact_proof']['composition']['status']=='equiv'
    assert {r['po'] for r in result['artifact_proof']['outputs']}=={'y',z}


def test_packing_does_not_drop_retained_word_driver_cones(tmp_path):
    p=tmp_path/'input.v';p.write_text(SOURCE);s=Session(str(p))
    assert s.replace('partial_sum',['sum[0]','sum[1]'],'a+b')['status']=='equiv'
    assert s.replace('full_y',['y[0]','y[1]','y[2]'],'partial_sum+c')['status']=='equiv'
    assert s.replace('full_z',['z'],'a|c')['status']=='equiv'
    # full_y still reads an unselected word; residual gates must produce it.
    text=mixed.compose(s,names=['full_y','full_z'])
    packed=Word(mixed._packed_name(s),list(s.base.pos),False)
    original=netlist_to_verilog(s.base,[packed],'top')
    status,detail=miter_texts(original,text,s.base.in_words,packed,{},30,None)
    assert status=='equiv',detail


def test_wrong_bus_order_is_rejected_after_direct_output_packing(tmp_path):
    p=tmp_path/'input.v';p.write_text(SOURCE);s=Session(str(p))
    assert s.replace('full_y',['y[0]','y[1]','y[2]'],'a+b+c')['status']=='equiv'
    assert s.replace('full_z',['z'],'a|c')['status']=='equiv'
    text=mixed.compose_public(s);assert 'assign y = full_y;' in text
    proof=verify(s,text.replace('assign y = full_y;','assign y = full_z;'))
    assert proof['status']=='unknown' and proof['composition']['status']=='cex',proof
