"""MCP presentation is smaller, with unchanged claims and recoverable audit data."""
import copy
import json
import time
import pytest
from netx.application.presentation import evidence_view
from netx.domain.identity import digest
from benchmarks.bound_mcp import create_server


@pytest.mark.parametrize('status',['candidate','unknown','refuted','proved','error'])
def test_presentation_preserves_claims_and_does_not_mutate_full_evidence(status):
    record={'evidence_id':'reference','status':status,'arguments':{'expr':'x+y'},
            'provider':{'id':'reverse','implementation':'code','tools':{'yosys':{'version':'a'*4096}}},
            'scope':{'semantic_model':'two-state','state_digest':'state'},
            'result':{'status':status,'counterexample':{'x':3},'legal_domain':{'x':[0,1]},'candidate_verilog':'module top;endmodule'},
            'seconds':2.0,'limitations':['local proof only']}
    original=copy.deepcopy(record);view=evidence_view(record)
    assert record==original and view['result']==record['result'] and view['scope']==record['scope']
    assert view['status']==status and view['limitations']==record['limitations']
    assert view['seconds']==2.0 and view['evidence_id']=='reference'
    assert view['_presentation']['provider_tools_digest']==digest(record['provider']['tools'])
    assert view['provider']=={'id':'reverse','implementation':'code'} and 'arguments' not in view
    assert len(json.dumps(view))<len(json.dumps(record))/2
    assert evidence_view(view)==view


def test_non_evidence_error_keeps_original_diagnostic():
    error={'error':'TimeoutError','reason':'worker deadline'}
    assert evidence_view(error)==error


def test_bound_full_and_compact_modes_have_same_operations_and_full_reader():
    import asyncio
    async def exercise():
        record={'evidence_id':'e','session_id':'s','status':'unknown','arguments':{'po':'y'},
                'provider':{'id':'reverse','implementation':'v','tools':{'abc':'hash'}},'scope':{'state_digest':'state'},
                'result':{'status':'presumed','reason':'timeout'}}
        class Ledger:
            def evidence(self,key):return record if key=='e' else dict(record,session_id='foreign')
        class App:
            ledger=Ledger()
            def operations(self,sid):return {'check':{'schema':{'type':'object','additionalProperties':False}}}
            def call(self,request):return copy.deepcopy(record)
            def evidence(self,*args):return copy.deepcopy(record)
        # The actual FastMCP registry methods serialize through the tool contract.
        app=App();full=create_server(app,'s',time.time()+60,'atomic','full');compact=create_server(app,'s',time.time()+60,'atomic','compact')
        assert await full.list_tools()==await compact.list_tools()
        f=await full.call_tool('invoke',{'operation':'check','arguments':{}})
        c=await compact.call_tool('invoke',{'operation':'check','arguments':{}})
        def payload(value):
            if isinstance(value,tuple):return value[1]
            return json.loads(value[0].text)
        f,c=payload(f),payload(c)
        assert f==record and c==evidence_view(record,'read_evidence')
        assert payload(await compact.call_tool('read_evidence',{'evidence_id':'e'}))==record
        with pytest.raises(Exception,match='other sessions'):
            await compact.call_tool('read_evidence',{'evidence_id':'foreign'})
    asyncio.run(exercise())
