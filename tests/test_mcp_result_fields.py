import asyncio,hashlib,json
from types import SimpleNamespace
import pytest
from benchmarks.mcp_results import read_result_field,materialize_eco_result
from netx.domain.patch_cost import eco_patch_cost


class Pages:
    def __init__(self,fields,alter=None):self.fields=fields;self.calls=[];self.alter=alter
    async def call_tool(self,name,args):
        self.calls.append((name,args));text=self.fields[args['field']];offset=args['offset'];limit=args['limit'];r={'evidence_id':args['evidence_id'],'field':args['field'],'text':text[offset:offset+limit],'total':len(text),'next_offset':offset+limit if offset+limit<len(text) else None}
        if self.alter:self.alter(r,len(self.calls))
        return SimpleNamespace(isError=False,structuredContent=r)


def test_paged_unicode_field_and_record_identity_are_preserved():
    text='module '+'字'*100003;client=Pages({'/patch_v':text})
    result=asyncio.run(read_result_field(client,'e1','/patch_v'));assert result==text and len(client.calls)==2
    assert all(args['evidence_id']=='e1' for _,args in client.calls)


@pytest.mark.parametrize('alter',[
    lambda r,n:r.update(evidence_id='other'),lambda r,n:r.update(field='/wrong'),
    lambda r,n:r.update(next_offset=0),lambda r,n:r.update(total=r['total']+1) if n==2 else None,
    lambda r,n:r.update(next_offset=None)])
def test_changed_identity_or_broken_pages_are_rejected(alter):
    client=Pages({'/x':'abcdef'},alter)
    with pytest.raises(ValueError):asyncio.run(read_result_field(client,'e1','/x',page_size=2))


def test_oversized_field_is_rejected_before_accumulation():
    with pytest.raises(ValueError):asyncio.run(read_result_field(Pages({'/x':'abc'}),'e1','/x',max_characters=2))


def artifact_fields(text):
    h=hashlib.sha256(text.encode()).hexdigest()
    return {'/patch_v':text,'/patch_cost_audit/cost':json.dumps(eco_patch_cost(text)['cost']),
            '/artifact_application/status':'proved','/artifact_application/raw_source/status':'proved',
            '/artifact_application/artifact_sha256':h,'/artifact_application/raw_source/artifact_sha256':h}


def test_omitted_artifact_is_restored_without_changing_evidence_or_proof_status():
    text="module top_eco(x);output x;buf(x,1'b1);endmodule";record={'evidence_id':'e1','operation':'solve','status':'proved','scope':{'task':'eco2021'},'result':{'omitted':True,'bytes':200000,'keys':['patch_v','patch_cost_audit','artifact_application']}}
    restored=asyncio.run(materialize_eco_result(Pages(artifact_fields(text)),record))
    assert restored['evidence_id']==record['evidence_id'] and restored['scope']==record['scope'] and restored['status']=='proved'
    assert restored['result']['patch_v']==text and restored['result']['patch_cost_audit']['cost']==1
    assert restored['_presentation']['canonical_evidence_id']=='e1' and record['result']['omitted'] is True
    fields=artifact_fields(text);fields['/artifact_application/raw_source/artifact_sha256']='0'*64
    with pytest.raises(ValueError,match='hash mismatch'):asyncio.run(materialize_eco_result(Pages(fields),record))
    fields=artifact_fields(text);fields['/patch_cost_audit/cost']='99'
    with pytest.raises(ValueError,match='cost mismatch'):asyncio.run(materialize_eco_result(Pages(fields),record))


def test_support_proof_is_never_materialized_as_an_artifact_and_candidate_stays_candidate():
    support={'evidence_id':'e1','operation':'joint_validate','status':'proved','result':{'omitted':True}}
    client=Pages({});assert asyncio.run(materialize_eco_result(client,support)) is support and not client.calls
    candidate={'evidence_id':'e2','operation':'search_patch','status':'candidate','result':{'omitted':True,'keys':['ok','history']}}
    restored=asyncio.run(materialize_eco_result(Pages({'/ok':'true'}),candidate));assert restored['status']=='candidate' and restored['result']['ok'] is True
