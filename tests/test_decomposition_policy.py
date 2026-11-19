import asyncio
import json
import time
import pytest
from netx.application.registry import operations
from benchmarks.bound_mcp import available,create_server


class App:
    def __init__(self):self.executed=[]
    def operations(self,sid):return operations('reverse')
    def call(self,request):
        self.executed.append(request);return {'status':'observed','result':{}}
    def batch(self,request):
        self.executed.append(request);return {'records':[],'completed':0}


def test_atomic_schema_hides_cut_proofs_without_mutating_production_or_mixed():
    app=App();a=available(app,'s','atomic');m=available(app,'s','mixed')
    assert 'decomposition' not in a['check_artifact']['schema']['properties']
    assert 'decomposition' in m['check_artifact']['schema']['properties']
    assert 'decomposition' in operations('reverse')['check_artifact']['schema']['properties']


def test_focused_discovery_respects_bound_policy():
    async def run():
        server=create_server(App(),'s',time.time()+60,'atomic','full')
        catalog,=await server.call_tool('operation_schemas',{'summary':True})
        focused,=await server.call_tool('operation_schemas',{'operation':'check_artifact'})
        catalog,focused=json.loads(catalog.text),json.loads(focused.text)
        assert 'recover' not in catalog and 'prove_component_chunk' not in catalog
        assert set(catalog['check_artifact'])=={'description'}
        assert 'decomposition' not in focused['check_artifact']['schema']['properties']
        with pytest.raises(Exception,match='unavailable for this target'):
            await server.call_tool('operation_schemas',{'operation':'recover'})
    asyncio.run(run())


def test_single_and_batch_policy_reject_hidden_argument_before_any_execution():
    proposal={'schema':'netx.decomposition.v1','entries':[{'name':'p','bits':['y'],'expr':'a',
        'component':{'instance_path':['part'],'output':'r','inputs':{'a':'d'}}}]}
    arguments={'verilog':'module top(input a,output y);assign y=a;endmodule','decomposition':proposal}
    async def run():
        app=App();atomic=create_server(app,'s',time.time()+60,'atomic','full',True)
        with pytest.raises(Exception,match='decomposition'):
            await atomic.call_tool('invoke',{'operation':'check_artifact','arguments':arguments})
        with pytest.raises(Exception,match='decomposition'):
            await atomic.call_tool('invoke_batch',{'calls':[{'operation':'overview'},
                {'operation':'check_artifact','arguments':arguments}]})
        assert not app.executed
        mixed=create_server(app,'s',time.time()+60,'mixed','full',True)
        await mixed.call_tool('invoke',{'operation':'check_artifact','arguments':arguments})
        await mixed.call_tool('invoke_batch',{'calls':[{'operation':'check_artifact','arguments':arguments}]})
        assert len(app.executed)==2
    asyncio.run(run())
