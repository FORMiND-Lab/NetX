"""Bounded result-field reads for trusted benchmark clients of the NetX MCP API.

Transport projections are not new canonical evidence or new proofs. Immutable
bundle verification and acceptance policy remain the caller's responsibility.
"""
from __future__ import annotations
import hashlib
import json
import time
from netx.domain.patch_cost import eco_patch_cost


def _value(reply):
    if getattr(reply,'isError',False):raise ValueError('MCP evidence read failed')
    value=getattr(reply,'structuredContent',None)
    if value is None:
        try:value=json.loads(reply.content[0].text)
        except (AttributeError,IndexError,TypeError,ValueError) as exc:raise ValueError('malformed MCP evidence response') from exc
    if not isinstance(value,dict):raise ValueError('evidence response must be an object')
    return value


async def read_result_field(client,evidence_id,field,*,json_value=False,page_size=100000,
                            max_characters=1048576,read_tool='inspect_evidence',on_page=None):
    """Read one immutable result field, rejecting identity/range inconsistencies."""
    if type(page_size) is not int or not 1<=page_size<=100000:raise ValueError('page_size must be1..100000')
    if type(max_characters) is not int or max_characters<0:raise ValueError('nonnegative maximum required')
    offset=0;total=None;parts=[]
    while True:
        request={'evidence_id':evidence_id,'field':field,'offset':offset,'limit':page_size}
        started=time.monotonic();response=_value(await client.call_tool(read_tool,request))
        if on_page is not None:await on_page({'request':request,'response':response,'seconds':time.monotonic()-started})
        if response.get('evidence_id')!=evidence_id or response.get('field')!=field:raise ValueError('evidence field identity mismatch')
        size=response.get('total');chunk=response.get('text');next_offset=response.get('next_offset')
        if type(size) is not int or size<0 or size>max_characters or not isinstance(chunk,str):raise ValueError('invalid or oversized evidence field')
        if total is None:total=size
        if size!=total or len(chunk)>page_size or offset+len(chunk)>total:raise ValueError('inconsistent evidence field range')
        parts.append(chunk);end=offset+len(chunk)
        if next_offset is None:
            if end!=total:raise ValueError('truncated evidence field')
            break
        if type(next_offset) is not int or next_offset!=end or end<=offset or end>=total:raise ValueError('nonprogressing evidence field page')
        offset=end
    text=''.join(parts)
    return json.loads(text) if json_value else text


def _field(result,path):
    value=result
    for key in path.strip('/').split('/'):
        if not isinstance(value,dict) or value.get('omitted') is True or key not in value:return None
        value=value[key]
    if isinstance(value,dict) and value.get('omitted') is True:return None
    return value


async def materialize_eco_result(client,record,*,read_tool='inspect_evidence',on_page=None):
    """Restore only scoring/staging fields needed by ECO benchmark clients.

    Support-validation proofs never become artifact proofs. Whole-artifact
    records retain their original status, identity and scope. The result is an
    explicitly marked projection; verify the canonical bundle separately.
    """
    if not isinstance(record,dict) or not isinstance(record.get('result',{}),dict):raise ValueError('result record must be an object')
    result=record.get('result',{});eid=record.get('evidence_id');operation=record.get('operation')
    required=[]
    if record.get('status')=='candidate' and result.get('omitted') is True and 'ok' in result.get('keys',[]):required=[('/ok',True)]
    if record.get('status')=='proved' and operation in ('combine','solve'):
        required=[('/patch_v',False),('/patch_cost_audit/cost',True),
                  ('/artifact_application/status',False),('/artifact_application/raw_source/status',False),
                  ('/artifact_application/artifact_sha256',False),('/artifact_application/raw_source/artifact_sha256',False)]
    if not required:return record
    values={};read=[]
    for pointer,decode in required:
        value=_field(result,pointer)
        if value is None:
            if not isinstance(eid,str) or not eid:raise ValueError('retained result has no evidence ID')
            value=await read_result_field(client,eid,pointer,json_value=decode,read_tool=read_tool,on_page=on_page);read.append(pointer)
        values[pointer]=value
    restored={}
    for pointer,value in values.items():
        node=restored;keys=pointer.strip('/').split('/')
        for key in keys[:-1]:node=node.setdefault(key,{})
        node[keys[-1]]=value
    if '/patch_v' in values:
        text=values['/patch_v'];cost=values['/patch_cost_audit/cost']
        if not isinstance(text,str) or type(cost) is not int or eco_patch_cost(text)['cost']!=cost:raise ValueError('restored artifact cost mismatch')
        digest=hashlib.sha256(text.encode()).hexdigest()
        if any(values[p]!=digest for p in ['/artifact_application/artifact_sha256','/artifact_application/raw_source/artifact_sha256']):raise ValueError('restored artifact hash mismatch')
    if '/ok' in values and type(values['/ok']) is not bool:raise ValueError('candidate ok must be Boolean')
    if not read:return record
    return {**record,'result':restored,'_presentation':{'kind':'eco-benchmark-result-fields.v1',
            'canonical_evidence_id':eid,'fields_read':read,'other_result_fields_retained_in_ledger':True}}
