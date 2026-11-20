import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

repo, lab = map(Path,sys.argv[1:])
original = ('module original(a,b,c,y,z);input a,b,c;output y,z;wire middle;'
            'xor(middle,a,b);xor(y,middle,c);and(z,a,b);endmodule')
candidate = ('module leaf(input u,v,output result);assign result=u^v;endmodule\n'
             'module top(input a,b,c,output y,z);wire t;leaf first(a,b,t);'
             'leaf second(t,c,y);assign z=a&b;endmodule')
proposal={'schema':'netx.decomposition.v1','entries':[
    {'name':'p','bits':['middle'],'expr':'a^b',
     'component':{'instance_path':['first'],'output':'result','inputs':{'a':'u','b':'v'}}},
    {'name':'q','bits':['y'],'expr':'p^c',
     'component':{'instance_path':['second'],'output':'result','inputs':{'p':'u','c':'v'}}}]}

def unpack(call):
    assert not call.isError, call.content
    return call.structuredContent or json.loads(call.content[0].text)

async def run():
    with TemporaryDirectory(prefix='netx-component-mcp-') as folder:
        root=Path(folder)
        source=root/'source.v'
        source.write_text(original)
        args=StdioServerParameters(command=str(repo/'installed/bin/netx-mcp'), cwd=folder,
                                   env=dict(os.environ,NETX_WORKSPACE=str(root/'ledger')))
        started=monotonic()
        async with stdio_client(args) as (reader,writer):
            async with ClientSession(reader,writer) as client:
                await client.initialize()
                opened=unpack(await client.call_tool('open_target',{'path':str(source)}))
                sid=opened['session_id']
                req={'verilog':candidate,'decomposition':proposal}
                chunk=unpack(await client.call_tool('invoke',{'session_id':sid, 'operation':'prove_component_chunk',
                   'arguments':dict(req,word='p',controls=['a'],start=0,count=2,budget_s=10),'timeout':15}))
                assert chunk['status']=='observed' and chunk['result']['status']=='proved'
                verified=unpack(await client.call_tool('invoke',{'session_id':sid,'operation':'check_artifact',
                   'arguments':dict(req,component_proofs=[chunk['evidence_id']],decomposition_backend='actual',
                                    arithmetic_timeout=0,abc_timeout=10),'timeout':15}))
        assert verified['status']=='proved'
        record=verified['result']
        proof=record['artifact_proof']
        assert record['original_source_sha256']==sha256(original.encode()).hexdigest()
        assert proof['artifact_sha256']==sha256(candidate.encode()).hexdigest()
        assert proof['composition']['status']=='equiv'
        assert proof['components'][0]['chunk_proofs']['complete']
        borrowed=proof['components'][1]['structural_reuse']
        assert borrowed['reference_word']=='p'
        print(json.dumps(dict(status='proved',source_sha256=record['original_source_sha256'],
            artifact_sha256=proof['artifact_sha256'],borrowed=borrowed,
            wiring=proof['composition']['status'],seconds=monotonic()-started)),flush=True)

asyncio.run(run())
