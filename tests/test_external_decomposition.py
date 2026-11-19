import copy
import hashlib
import json
from pathlib import Path
import pytest
from netx.api.session import Session
from netx.providers.rtl_artifact import check_artifact
from netx.contracts.decomposition import validate
from netx.verify.decomposition import verify,Components
from netx.verify.rtl_text import lower_text

ORIGINAL='''module original(a,b,c,y,z);input a,b,c;output y,z;wire middle;
xor(middle,a,b);xor(y,middle,c);and(z,a,b);endmodule'''
RTL='''module leaf #(parameter W=1)(input [W-1:0] u,v,output [W-1:0] result);assign result=u^v;endmodule
module layer(input a,b,c,output y,z);wire t;leaf #(.W(1)) first(a,b,t);leaf #(.W(1)) second(t,c,y);assign z=a&b;endmodule
module top(input a,b,c,output y,z);layer outer(a,b,c,y,z);endmodule'''
PROPOSAL={'schema':'netx.decomposition.v1','entries':[
    {'name':'p','bits':['middle'],'expr':'a^b','component':{'instance_path':['outer','first'],'output':'result','inputs':{'a':'u','b':'v'}}},
    {'name':'q','bits':['y'],'expr':'p^c','component':{'instance_path':['outer','second'],'output':'result','inputs':{'p':'u','c':'v'}}}]}


def session(tmp_path,text=ORIGINAL):
    p=tmp_path/'original.v';p.write_text(text);return Session(str(p))


def test_shared_parameterized_modules_actual_paths_and_residual_outputs(tmp_path):
    s=session(tmp_path);before=copy.deepcopy(s.entries)
    result=check_artifact(s,RTL,decomposition=PROPOSAL);proof=result['artifact_proof']
    assert result['status']=='proved',result
    assert proof['method']=='external-decomposition-compositional-certificate'
    assert proof['original_bridge']['status']=='proved' and proof['compositional_attempt']['status']=='proved'
    assert len(proof['compositional_attempt']['components'])==len(proof['compositional_attempt']['original_replays'])==2
    assert len({b['module'] for b in proof['instance_bindings'].values()})==2
    assert proof['compositional_attempt']['composition']['observed_component_input_buses']==4
    assert [(o['po'],o['status']) for o in proof['outputs']]==[('y','proved'),('z','proved')]
    assert s.entries==before=={} and not s.words and not s.solved
    assert proof['artifact_sha256']==hashlib.sha256(RTL.encode()).hexdigest()


@pytest.mark.parametrize('alter',[
    lambda p:p['entries'][0].update(expr='a|b'),
    lambda p:p['entries'][1]['component'].update(inputs={'p':'v','c':'u'}),
    lambda p:p['entries'][1]['component'].update(instance_path=['outer','missing']),
    lambda p:p['entries'][0].update(bits=['z']),
    lambda p:p['entries'][1].update(expr='q^c')])
def test_bad_untrusted_cut_or_wiring_cannot_establish_certificate(tmp_path,alter):
    s=session(tmp_path);proposal=copy.deepcopy(PROPOSAL);alter(proposal)
    raw=lower_text(ORIGINAL,tmp_path/'source.aig',5,'original')
    result=verify(s,RTL,proposal,raw,5)
    assert result['status']=='unknown',result


def test_wrong_actual_component_or_residual_logic_is_rejected(tmp_path):
    s=session(tmp_path)
    wrong=RTL.replace('assign result=u^v','assign result=u|v')
    result=check_artifact(s,wrong,decomposition=PROPOSAL)
    assert result['status']=='refuted'
    assert result['artifact_proof']['decomposition_attempt']['status']=='unknown'
    wrong=RTL.replace('assign z=a&b','assign z=a|b')
    assert check_artifact(s,wrong,decomposition=PROPOSAL)['status']=='refuted'
    # Correct artifact with a bad hint can still be independently proved.
    proposal=copy.deepcopy(PROPOSAL);proposal['entries'][0]['expr']='a|b'
    r=check_artifact(s,RTL,decomposition=proposal)
    assert r['status']=='proved' and r['artifact_proof']['method']=='public-hybrid-output-certificates'


def test_missing_bridge_and_stale_ir_labels_are_not_proofs(tmp_path,monkeypatch):
    import netx.verify.decomposition as adapter
    s=session(tmp_path);s.entries={'forged':{'expr':'0','bits':['y']}};s.proof_links={'forged':{'status':'proved'}}
    raw=lower_text(ORIGINAL,tmp_path/'source.aig',5,'original')
    monkeypatch.setattr(adapter,'original_bridge',lambda *a:{'status':'unknown','reason':'deadline'})
    r=verify(s,RTL,PROPOSAL,raw,5);assert r['status']=='unknown'
    assert 'compositional_attempt' not in r and s.proof_links['forged']['status']=='proved'


def test_schema_rejects_proof_labels_overlapping_paths_and_duplicate_words():
    for mutate in [
        lambda p:p['entries'][0].update(status='proved'),
        lambda p:p['entries'][1].update(name='p'),
        lambda p:p['entries'][1]['component'].update(instance_path=['outer']),
        lambda p:p['entries'][1]['component'].update(instance_path=['outer','first'])]:
        p=copy.deepcopy(PROPOSAL);mutate(p)
        with pytest.raises(Exception):validate(p)


def test_real_application_preserves_ir_and_evidence_scope(tmp_path):
    from netx.application.service import Investigation
    from netx.domain.identity import digest
    p=tmp_path/'source.v';p.write_text(ORIGINAL);app=Investigation(tmp_path/'db');opened=app.open({'path':str(p)});sid=opened['session_id'];before=app.ledger.get(sid)[2]
    r=app.call({'session_id':sid,'operation':'check_artifact','arguments':{'verilog':RTL,'decomposition':PROPOSAL},'timeout':30})
    assert r['status']=='proved',r
    record=app.ledger.evidence(r['evidence_id']);assert digest({k:v for k,v in record.items() if k!='evidence_id'})==r['evidence_id']
    assert record['result']['scope']=='combinational-all-original-outputs'
    assert app.ledger.get(sid)[2]==before


def test_grouped_inputs_parameter_override_and_same_common_grader(tmp_path):
    from benchmarks.agent_only import grade
    source='module original(a0,a1,y);input a0,a1;output [1:0] y;buf(y[0],a0);buf(y[1],a1);endmodule'
    text='''module copier #(parameter W=1)(input [W-1:0] d,output [W-1:0] result);assign result=d;endmodule
module top(input a0,a1,output [1:0] y);copier #(.W(2)) chosen({a1,a0},y);endmodule'''
    proposal={'schema':'netx.decomposition.v1','entries':[
        {'name':'packed','group':['a0','a1']},
        {'name':'result_word','bits':['y[0]','y[1]'],'expr':'packed',
         'component':{'instance_path':['chosen'],'output':'result','inputs':{'packed':'d'}}}]}
    case=tmp_path/'case';case.mkdir();(case/'top_primitive.v').write_text(source)
    anonymous=tmp_path/'anonymous';(anonymous/'work').mkdir(parents=True);out=tmp_path/'grade';out.mkdir()
    (anonymous/'work/candidate.v').write_text(text)
    (anonymous/'work/witnesses.json').write_text(json.dumps({'artifact_sha256':hashlib.sha256(text.encode()).hexdigest(),'decomposition':proposal}))
    result=grade('reverse',case,anonymous,out,mode='hybrid')
    assert result['status']=='proved',result
    assert result['proof']['method']=='external-decomposition-compositional-certificate'
    assert result['witnesses']['decomposition_entries']==2


def test_external_partition_schedule_replays_in_the_grader_session(tmp_path):
    import hashlib,json
    from benchmarks.agent_only import grade
    from test_actual_hierarchy import ORIGINAL,RTL,PROPOSAL
    case=tmp_path/'case';case.mkdir();(case/'top_primitive.v').write_text(ORIGINAL)
    anonymous=tmp_path/'anonymous';work=anonymous/'work';work.mkdir(parents=True)
    output=tmp_path/'grade';output.mkdir()
    sha=hashlib.sha256(RTL.encode()).hexdigest()
    (work/'candidate.v').write_text(RTL)
    (work/'witnesses.json').write_text(json.dumps({'artifact_sha256':sha,'decomposition':PROPOSAL}))
    plan={'artifact_sha256':sha,'components':[{'word':'p','controls':['a'],'contexts':2,'chunk_size':1}]}
    (work/'partition_plan.json').write_text(json.dumps(plan))
    result=grade('reverse',case,anonymous,output,timeout=5.,mode='partitioned')
    assert result['status']=='proved' and result['artifact_sha256']==sha
    assert result['partition_plan']['status']=='proved'
    assert len(result['partition_plan']['attempts'])==3
    proof=result['proof'];assert proof['original_bridge']['status']=='proved'
    assert proof['components'][0]['chunk_proofs']['proved']==2
    assert proof['composition']['status']=='equiv'

    plan['components'][0]['proof_id']='a'*64
    (work/'partition_plan.json').write_text(json.dumps(plan))
    other=tmp_path/'other';other.mkdir()
    fallback=grade('reverse',case,anonymous,other,timeout=5.,mode='partitioned')
    assert fallback['partition_plan']['status']=='ignored'
    assert fallback['status']=='proved'


@pytest.mark.parametrize('mode', ['equiv', 'wrong-final', 'wrong-reference'])
def test_external_grader_replays_reference_before_scoring_final_bytes(tmp_path, mode):
    from benchmarks.agent_only import grade

    case = tmp_path/'case'
    case.mkdir()
    (case/'top_primitive.v').write_text(ORIGINAL)
    anonymous = tmp_path/'anonymous'
    work = anonymous/'work'
    work.mkdir(parents=True)
    output = tmp_path/'grade'
    output.mkdir()
    reference = RTL.replace('z=a&b', 'z=a|b') if mode == 'wrong-reference' else RTL
    final = 'module top(input a,b,c,output y,z);assign y=a^b^c;assign z=a&b;endmodule'
    if mode == 'wrong-final':
        final = final.replace('z=a&b', 'z=a|b')
    reference_sha = hashlib.sha256(reference.encode()).hexdigest()
    final_sha = hashlib.sha256(final.encode()).hexdigest()
    (work/'candidate.v').write_text(final)
    (work/'reference.v').write_text(reference)
    (work/'reference_witnesses.json').write_text(json.dumps({
        'artifact_sha256': reference_sha, 'decomposition': PROPOSAL,
    }))
    (work/'reference_partition_plan.json').write_text(json.dumps({
        'artifact_sha256': reference_sha,
        'components': [{'word': 'p', 'controls': ['a'], 'contexts': 2, 'chunk_size': 1}],
    }))

    result = grade('reverse', case, anonymous, output, timeout=5., mode='partitioned')
    replay = result['rewrite_reference']
    assert replay['artifact_sha256'] == reference_sha
    assert result['artifact_sha256'] == final_sha
    if mode == 'wrong-final':
        assert result['status'] == replay['status'] == 'refuted'
        assert result['evidence_id'] == replay['rewrite_evidence_id']
    elif mode == 'wrong-reference':
        assert replay['status'] == 'refuted' and 'rewrite_evidence_id' not in replay
        assert result['status'] == 'proved'
        assert result['proof']['method'] != 'transitive-source-rtl-equivalence'
    else:
        assert result['status'] == replay['status'] == 'proved'
        assert replay['partition_plan']['status'] == 'proved'
        assert len(replay['partition_plan']['attempts']) == 3
        assert result['proof']['method'] == 'transitive-source-rtl-equivalence'
        assert result['proof']['baseline']['evidence_id'] == replay['evidence_id']
        assert result['proof']['artifact_sha256'] == final_sha
        assert result['cost_audit']['candidate_sha256'] == final_sha
        assert result['cost_audit']['cost'] == 3


def test_native_export_is_untrusted_and_can_recheck_actual_artifact(tmp_path):
    from netx.providers.mixed import compose_public,verification_hints
    s=session(tmp_path);assert s.replace('p',['middle'],'a^b')['status']=='equiv'
    assert s.replace('q',['y'],'p^c')['status']=='equiv'
    text=compose_public(s);hints=verification_hints(s,text)
    assert hints['artifact_sha256']==hashlib.sha256(text.encode()).hexdigest()
    fresh=session(tmp_path);result=check_artifact(fresh,text,decomposition=hints['decomposition'])
    assert result['status']=='proved' and not fresh.entries
    assert result['artifact_proof']['method']=='external-decomposition-compositional-certificate'


def test_source_bridge_rejects_mismatched_interfaces(tmp_path):
    from netx.verify.decomposition import original_bridge
    from netx.circuit.verilog import parse_verilog_netlist
    a=parse_verilog_netlist(ORIGINAL);b=parse_verilog_netlist(ORIGINAL.replace('input a,b,c','input a,b,c,other'))
    with pytest.raises(ValueError,match='interface'):original_bridge(a,b,tmp_path,1)
