import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from netx.application.service import Investigation
from netx.circuit.verilog import parse_verilog_netlist


def test_mcp_relocates_to_deep_cut_and_proves_export(tmp_path):
    template = '''
module top(a, b, c, d, e, y, z);
  input a, b, c, d, e;
  output y, z;
  wire x, p, q;
  buf (x, INPUT);
  xor (p, x, c);
  and (q, p, d);
  xor (y, q, e);
  buf (z, a);
endmodule
'''
    baseline_patch = '''
module top_eco(y, b, c, d, e);
  output y;
  input b,c,d,e;
  wire p,q;
  xor (p, b, c);
  and (q, p, d);
  xor (y, q, e);
endmodule
'''
    old, new = template.replace('INPUT', 'a'), template.replace('INPUT', 'b')
    for name, text in [('g1.v', old), ('r1.v', old), ('r2.v', new)]:
        (tmp_path / name).write_text(text)
    app = Investigation(tmp_path / 'workspace')
    opened = app.open({'task': 'eco2021', 'path': str(tmp_path / 'g1.v'),
                       'golden': str(tmp_path / 'r2.v'), 'old_spec': str(tmp_path / 'r1.v')})
    session = opened['session_id']
    for operation, args in [('propose_patch', {'verilog': baseline_patch}), ('combine', {'abc_timeout': 3.})]:
        result = app.call({'session_id': session, 'operation': operation, 'arguments': args, 'timeout': 20.})
    assert result['status'] == 'proved'
    initial = result['result']['patch_v']
    assert result['result']['patch_cost_audit']['cost'] == 7
    state = app.ledger.get(session)[2]
    arguments = {'evidence_id': result['evidence_id'], 'artifact_sha256': sha256(initial.encode()).hexdigest(),
                 'relocate_cuts': True, 'family': 'unary', 'local_resubstitution': False,
                 'budget_s': 12., 'abc_timeout': 3.}

    def value(reply):
        assert not reply.isError, reply
        return reply.structuredContent or json.loads(reply.content[0].text)

    async def run():
        params = StdioServerParameters(
            command=sys.executable, args=['-m', 'netx.server.mcp'],
            env=dict(os.environ, NETX_WORKSPACE=str(app.ledger.root),
                     PYTHONPATH=str(Path(__file__).parents[1])))
        async with stdio_client(params) as (reader, writer):
            async with ClientSession(reader, writer) as client:
                await client.initialize()
                ops = value(await client.call_tool('operations', {'session_id': session}))
                assert ops['improve_patch']['schema']['properties']['relocate_cuts']['default'] is False
                return value(await client.call_tool(
                    'invoke', {'session_id': session, 'operation': 'improve_patch',
                               'arguments': arguments, 'timeout': 20.}))

    result = asyncio.run(run())
    assert result['status'] == 'proved', result
    payload = result['result']
    assert payload['improvement']['selected_source'] == 'incumbent-relocate', payload
    assert payload['improvement']['selected_cost'] == 1
    assert [word.name for word in parse_verilog_netlist(payload['patch_v']).out_words] == ['x']
    final_hash = sha256(payload['patch_v'].encode()).hexdigest()
    proof = payload['artifact_application']
    assert proof['status'] == proof['raw_source']['status'] == 'proved'
    assert proof['artifact_sha256'] == proof['raw_source']['artifact_sha256'] == final_hash
    assert proof['raw_source']['source_sha256'] == {
        name: sha256((tmp_path / name).read_bytes()).hexdigest() for name in ('g1.v', 'r2.v')}
    assert app.ledger.get(session)[2] == state
    folder = tmp_path / 'export'
    folder.mkdir()
    app.export_artifact(session, result['evidence_id'], final_hash, folder)
    assert any(sha256(path.read_bytes()).hexdigest() == final_hash
               for path in folder.rglob('*.v'))
