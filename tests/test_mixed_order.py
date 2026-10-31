"""Word dependency order survives canonical JSON persistence."""
import json
import pytest
from netx.api.session import Session,OpError
from netx.domain.identity import canonical
from netx.providers.reverse import snapshot,restore
from netx.providers.mixed import output_witnesses,compose_public
from netx.expr.ast import evaluate


def prepared(tmp_path):
    path=tmp_path/'order.v'
    path.write_text('module top(a,b,c,y);input a,b,c;output y;wire x;xor g(x,a,b);and h(y,x,c);endmodule')
    s=Session(str(path))
    assert s.replace('z_first',['x'],'a ^ b')['status']=='equiv'
    assert s.replace('a_second',['y'],'z_first & c')['status']=='equiv'
    return path,s


def test_canonical_state_roundtrip_preserves_nonlexical_word_order(tmp_path):
    path,s=prepared(tmp_path);state=json.loads(canonical(snapshot(s)))
    assert list(state['entries'])==['a_second','z_first']
    restored=restore(path,0,state)
    assert list(restored.entries)==['z_first','a_second']
    assert compose_public(restored)==compose_public(s)
    for a in (0,1):
        for b in (0,1):
            for c in (0,1):assert evaluate(output_witnesses(restored)['y'],dict(a=a,b=b,c=c))==((a^b)&c)


def test_legacy_snapshot_recovers_dependency_order_without_forward_reference(tmp_path):
    path,s=prepared(tmp_path);state=json.loads(canonical(snapshot(s)));del state['entry_order']
    assert list(restore(path,0,state).entries)==['z_first','a_second']


def test_malformed_or_cyclic_persisted_word_orders_fail_closed(tmp_path):
    path,s=prepared(tmp_path);state=snapshot(s);state['entry_order']=['z_first','z_first']
    with pytest.raises(OpError,match='entry order'):restore(path,0,state)
    state['entry_order']=['a_second','z_first']
    with pytest.raises(OpError,match='forward dependencies'):restore(path,0,state)
    del state['entry_order'];state['entries']['z_first']['expr']='a_second'
    with pytest.raises(OpError,match='cyclic'):restore(path,0,state)
