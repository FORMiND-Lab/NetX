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

dir, repo = map(Path,sys.argv[1:])
source = repo/'benchmarks/iccad22/testcase/test09/top_primitive.v'
artifact = repo/'docs/framework/artifacts/iccad2022-a/test09.v'
witness = json.loads(artifact.with_suffix('.proof.json').read_bytes())

def data(response):
    if response.isError:
        raise ValueError(response.content)
    return response.structuredContent or json.loads(response.content[0].text)

async def main():
    with TemporaryDirectory(prefix='netx-shift-mcp-') as temp:
        t=monotonic()
        launch=StdioServerParameters(command=str(dir/'installed/bin/netx-mcp'),
                                    cwd=temp,env=dict(os.environ,NETX_WORKSPACE=temp))
        async with stdio_client(launch) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                opened=data(await client.call_tool('open_target',{'path':str(source)}))
                response=data(await client.call_tool('invoke',{'session_id':opened['session_id'],
                    'operation':'check_artifact','arguments':{'verilog':artifact.read_text(),
                        'witnesses':witness['outputs'],'arithmetic_timeout':0,
                        'abc_timeout':60}, 'timeout':90}))
        assert response['status']=='proved'
        payload=response['result']
        assert payload['original_source_sha256']==sha256(source.read_bytes()).hexdigest()
        assert payload['artifact_proof']['artifact_sha256']==witness['artifact_sha256']
        assert payload['proved_outputs']==payload['outputs_total']==1
        original, emitted=payload['artifact_proof']['outputs'][0]['checks']
        assert original['certificate']['residual']['status']=='proved'
        assert original['certificate']['original_bridge']['status']=='proved'
        assert emitted['method']=='typed-rtl-shifted-polynomial'
        print(json.dumps(dict(seconds=monotonic()-t, status=response['status'],
                             artifact_sha256=witness['artifact_sha256'],
                             source_sha256=payload['original_source_sha256'],
                             original=original, emitted=emitted)),flush=True)

asyncio.run(main())
