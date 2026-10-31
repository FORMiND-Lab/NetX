"""A located word must cut all sibling buffer/inverter fanouts."""
from netx.api.session import Session

SOURCE = """
module top(a,b,c,d,y);
 input a,b,c,d; output y;
 wire root,inv,copy1,copy2,x1,x2,x3,x4;
 xor g0(root,a,b);
 not g1(inv,root);
 not g2(copy1,inv);
 not g3(copy2,inv);
 and g4(x1,copy1,c);
 and g5(x2,copy1,d);
 and g6(x3,copy2,c);
 and g7(x4,copy2,d);
 or g8(y,x1,x2,x3,x4);
endmodule
"""


def session(tmp_path):
    p=tmp_path/'aliases.v';p.write_text(SOURCE)
    return Session(str(p))


def test_located_root_separates_sibling_fanouts_and_preserves_both_polarities(tmp_path):
    s=session(tmp_path);found=s.locate('a ^ b',1,patterns=128,limit=1)
    assert found['bits'][0]['matches'][0]['net'] in {'copy1','copy2'}
    assert found['direct']==['root']
    assert found['complement']==['inv']  # Not lost to the display limit.
    assert s.replace('sum_word',found['direct'],'a ^ b')['status']=='equiv'
    view=s._block(s._po('y'))
    assert {w.name for w in view.in_words}=={'sum_word','c','d'}
    assert s.replace('result',['y'],'sum_word & (c | d)')['status']=='equiv'


def test_locator_does_not_walk_back_through_an_existing_word(tmp_path):
    s=session(tmp_path)
    assert s.replace('existing',['root'],'a ^ b')['status']=='equiv'
    found=s.locate('existing',1,patterns=128)
    assert found['direct'][0] in {'copy1','copy2'}
    assert found['complement']==['inv']
    assert s.replace('copy_word',found['direct'],'existing')['status']=='equiv'


def test_locator_does_not_return_primary_inputs_as_replacement_targets(tmp_path):
    p=tmp_path/'pi.v';p.write_text('module top(a,y);input a;output y;wire inv;not g1(inv,a);not g2(y,inv);endmodule')
    s=Session(str(p));found=s.locate('a',1,patterns=128)
    assert found['direct']==['y'] and found['complement']==['inv']
    assert s.replace('word',found['direct'],'a')['status']=='equiv'
