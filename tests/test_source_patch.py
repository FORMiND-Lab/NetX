"""Raw-source checks must preserve rectification cuts before alias folding."""
from netx.verify.source_patch import verify,_resolve


def case(tmp_path,original,golden,patch):
    g1,r2=tmp_path/'g1.v',tmp_path/'r2.v';g1.write_text(original);r2.write_text(golden)
    return verify(g1,r2,patch,10)


def test_primary_input_and_old_driver_follow_official_all_fanout_semantics(tmp_path):
    original='module top(a,b,c,y);input a,b,c;output y;and g(y,a,b,c);endmodule'
    golden='module top(a,b,c,y);input a,b,c;output y;wire n;and g(n,b,c);or h(y,a,n);endmodule'
    patch="module top_eco(y,a,y_in,a_in);output y,a;input y_in,a_in;or g(y,y_in,a_in);buf h(a,1'b1);endmodule"
    result=case(tmp_path,original,golden,patch)
    assert result['status']=='proved',result


def test_assignment_chain_preserves_internal_target_and_downstream_fanout(tmp_path):
    original='module top(a,y,z,q);input a;output y,z,q;wire t,u;assign t=a;assign u=t;buf g(y,u);buf h(z,t);buf i(q,a);endmodule'
    golden='module top(a,y,z,q);input a;output y,z,q;not g(y,a);not h(z,a);buf i(q,a);endmodule'
    patch='module top_eco(t,a);output t;input a;not g(t,a);endmodule'
    result=case(tmp_path,original,golden,patch)
    assert result['status']=='proved',result
    wrong=patch.replace('not g','buf g')
    assert case(tmp_path,original,golden,wrong)['status']=='refuted'


def test_vector_bit_assignment_is_a_separate_rectification_point(tmp_path):
    original='module top(a,y,q);input [1:0] a;output [1:0] y;output q;assign y[0]=a[0];assign y[1]=a[1];buf g(q,a[0]);endmodule'
    golden='module top(a,y,q);input [1:0] a;output [1:0] y;output q;not n(y[0],a[0]);buf b(y[1],a[1]);buf g(q,a[0]);endmodule'
    patch=r'module top_eco(\y[0] ,\a[0] );output \y[0] ;input \a[0] ;not n(\y[0] ,\a[0] );endmodule'
    result=case(tmp_path,original,golden,patch)
    assert result['status']=='proved',result


def test_unknown_ports_cycles_and_floating_outputs_do_not_prove(tmp_path):
    original='module top(a,y);input a;output y;buf g(y,a);endmodule'
    for patch in ('module top_eco(y,missing);output y;input missing;buf g(y,missing);endmodule',
                  'module top_eco(y);output y;not g(y,y);endmodule',
                  'module top_eco(y);output y;endmodule'):
        assert case(tmp_path,original,original,patch)['status']!='proved'


def test_vector_index_resolution_includes_offset_and_ascending_ranges():
    module={'netnames':{'a':{'bits':[2,3,4],'offset':5},'b':{'bits':[5,6,7],'offset':5,'upto':1}}}
    assert _resolve(module,'a[5]')==2 and _resolve(module,'a[7]')==4
    assert _resolve(module,'b[5]')==7 and _resolve(module,'b[7]')==5


def test_constant_assignment_remains_an_individual_cut_point(tmp_path):
    original="module top(a,y,z);input a;output y,z;wire c;assign c=1'b0;or g(y,c,a);buf h(z,a);endmodule"
    golden="module top(a,y,z);input a;output y,z;buf g(y,1'b1);buf h(z,a);endmodule"
    patch="module top_eco(c);output c;assign c=1'b1;endmodule"
    result=case(tmp_path,original,golden,patch)
    assert result['status']=='proved',result


def test_raw_interface_and_four_state_values_are_not_accepted(tmp_path):
    original='module top(a,y);input a;output y;buf g(y,a);endmodule'
    patch='module top_eco(y,a);output y;input a;buf g(y,a);endmodule'
    for golden in ("module top(a,y,z);input a;output y,z;buf g(y,a);buf h(z,a);endmodule",
                   "module top(a,y);input a;output y;assign y=1'bx;endmodule"):
        assert case(tmp_path,original,golden,patch)['status']!='proved'


def test_published_uppercase_variable_arity_primitives_have_explicit_models(tmp_path):
    original='module top(a,b,c,y);input a,b,c;output y;\nAND g(y,a,b,c);\nendmodule'
    golden='module top(a,b,c,y);input a,b,c;output y;wire n;\nAND g(n,b,c);\nOR h(y,a,n);\nendmodule'
    patch='module top_eco(a,b,c,y);input a,b,c;output y;wire n;and g(n,b,c);or h(y,a,n);endmodule'
    result=case(tmp_path,original,golden,patch)
    assert result['status']=='proved',result
    assert result['primitive_keyword_normalizations']=={'g1.v':['AND'],'r2.v':['AND','OR']}
