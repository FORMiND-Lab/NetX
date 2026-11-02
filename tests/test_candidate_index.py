import copy,hashlib,json
from netx.application.presentation import result_field
from netx.application.service import Investigation


def sample():
    artifact="module top_eco(y);output y;buf(y,1'b0);endmodule\n"
    return {'evidence_id':'a'*64,'operation':'propose_care_joint','status':'candidate','result':{'method':'bounded finite library','scope':'Parsed candidates only; no raw-source or IR admission.','proof_admission':False,'reason':'search bounded','candidates':[{'patch_v':artifact,'artifact_sha256':hashlib.sha256(artifact.encode()).hexdigest(),'cost':1,'rewires':1,'status':'candidate','whole_artifact_proved':False}],'history':['retained audit trace'*10000]}}


def test_large_candidate_index_preserves_exact_selection_and_source_record():
    source=sample();before=copy.deepcopy(source);view=Investigation.compact(source)
    assert source==before and view['result']['omitted'] and view['status']=='candidate'
    result=view['result'];assert result['kind']=='netx.candidate-index.v1' and not result['proof_admission'] and result['scope']==source['result']['scope']
    row=result['candidate_index'][0];pointer=row['read_with']['arguments']['field']
    artifact=result_field(source['result'],pointer)
    assert hashlib.sha256(artifact.encode()).hexdigest()==row['artifact_sha256'] and not row['whole_artifact_proved']
    assert len(json.dumps(view))<4096 and 'history' in view['result']['keys']


def test_index_does_not_hide_proof_or_reinterpret_other_operation_shapes():
    for change in ['proved','other','bad_artifact']:
        source=sample()
        if change=='proved':source['result']['candidates'][0]['whole_artifact_proved']=True
        elif change=='other':source['operation']='check_artifact'
        else:source['result']['candidates'][0]['patch_v']+='changed'
        view=Investigation.compact(source)
        assert view['result']['omitted'] and 'candidate_index' not in view['result']


def test_small_results_keep_the_complete_existing_view():
    source=sample();source['result']['history']=[]
    assert Investigation.compact(source)==source


def test_pi_function_trace_uses_its_documented_lower_delivery_threshold():
    source=sample();source['result']['history']=['x'*40000]
    assert Investigation.compact(source)==source
    for operation in ('propose_pi_functions','propose_pi_sharing','propose_shared_material'):
        source['operation']=operation
        view=Investigation.compact(source)
        assert view['result']['omitted'] and view['result']['candidate_count']==1
        assert view['result']['candidate_index'][0]['artifact_sha256']==source['result']['candidates'][0]['artifact_sha256']
