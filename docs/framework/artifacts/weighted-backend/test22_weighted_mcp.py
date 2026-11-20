"""Recover PA-30 test22 using the installed MCP server and the original input alone."""

import asyncio
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from netx.domain.identity import digest


binary, target, work, reference = map(Path, sys.argv[1:])
assert len(os.sched_getaffinity(0)) == 1
expected = json.loads(reference.read_bytes())
row = next(r for r in expected['reverse']['cases'] if r['case'] == 'test22')
source_sha = sha256(target.read_bytes()).hexdigest()
assert source_sha == row['source_sha256']


def contents(result):
    assert not result.isError, result.content
    return result.structuredContent or json.loads(result.content[0].text)


async def experiment():
    params = StdioServerParameters(command=str(binary), cwd=str(work),
        env=dict(os.environ, NETX_WORKSPACE=str(work / 'ledger'), NETX_RESPONSE_VIEW='full',
                 NETX_ARTIFACT_DIRECTORY=str(work)))
    started = monotonic()
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            opened = contents(await client.call_tool('open_target', {'path': str(target)}))
            assert opened['status'] == 'observed'
            sid = opened['session_id']
            request = {'session_id': sid, 'operation': 'recover_arithmetic',
                       'arguments': {'polynomial_backend': 'weighted', 'budget_s': 342.},
                       'timeout': 360.}
            invoke_started = monotonic()
            reply = contents(await client.call_tool('invoke', request))
            invoke_seconds = monotonic() - invoke_started
            identity = reply['evidence_id']
            record = contents(await client.call_tool('inspect_evidence', {'evidence_id': identity}))
            assert record['evidence_id'] == identity
            payload = record['result']
            proof = payload['artifact_proof']
            assert record['status'] == payload['artifact_status'] == proof['status'] == 'proved'
            assert (payload['original_source_sha256'] == proof['original_source_sha256']
                    == source_sha)
            assert proof['original_bridge']['status'] == 'proved'
            actual = payload['candidate_verilog']
            artifact_sha = sha256(actual.encode()).hexdigest()
            assert artifact_sha == proof['artifact_sha256'] == row['artifact_sha256']
            assert payload['rtl_cost_audit']['candidate_cost'] == row['cost']
            assert payload['outputs_total'] == payload['proved_outputs'] == 1
            export = contents(await client.call_tool('export_artifact', {
                'session_id': sid, 'evidence_id': identity, 'artifact_sha256': artifact_sha}))
            assert (work / 'candidate.v').read_text() == actual
            assert export['source_status'] == 'proved'
    report = {'status': 'proved', 'evidence_id': identity, 'source_sha256': source_sha,
              'artifact_sha256': artifact_sha, 'cost': row['cost'], 'all_public_outputs': 1,
              'canonical_proof': digest(proof['outputs']), 'source_bridge': proof['original_bridge']['status'],
              'source_recovery': proof['source_recovery'], 'worker_seconds': record['seconds'],
              'mcp_invocation_seconds': invoke_seconds, 'total_seconds': monotonic() - started}
    (work / 'report.json').write_text(json.dumps(report, indent=2) + '\n')
    print(json.dumps({key: val for key, val in report.items() if key!='source_recovery'}), flush=True)


asyncio.run(experiment())
