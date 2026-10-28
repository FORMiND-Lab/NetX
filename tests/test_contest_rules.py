import pytest
from benchmarks.contest_rules import PROFILES,eco_patch_cost


def test_official_eco_examples():
    table4='''module top_eco(a,b,c,o1);
input a,b,c; output o1; wire a,b,c,n1,o1;
or eco_g2(o1,a,n1); and eco_g1(n1,b,c); endmodule'''
    table5='''module top_eco(o1,a,o1_in,a_in);
output o1,a; input o1_in,a_in; wire a,a_in,o1,o1_in;
or eco_g2(o1,o1_in,a_in); buf eco_g1(a,1'b1); endmodule'''
    assert eco_patch_cost(table4)['cost']==5
    assert eco_patch_cost(table5)['cost']==4
    assert PROFILES['reverse']['seconds']==28800 and PROFILES['eco2021']['seconds']==3600


def test_constants_count_once_and_escaped_names():
    text=r'''module top_eco(a, \o[0] , \o[1] );
input a; output \o[0] , \o[1] ;
and g0(\o[0] ,a,1'b1); and g1(\o[1] ,a,1'b1); endmodule'''
    result=eco_patch_cost(text)
    assert result['wire_count']==3 and result['constant_count']==1 and result['cost']==4
    with pytest.raises(ValueError):eco_patch_cost(text.replace("1'b1","1'bx"))
    with pytest.raises(ValueError):eco_patch_cost('module top_eco(a,y);input a;output y;assign y=a+b;endmodule')
