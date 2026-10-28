"""Evaluation-only MCP surface: one immutable target and one case deadline."""
from __future__ import annotations
import os
import time
from mcp.server.fastmcp import FastMCP
from netx.application.service import Investigation

OVERLAY_OPS={'group','locate','replace','retract','inspect_ir','export_ir','verify_ir'}


def available(app,sid,policy):
    result=app.operations(sid)
    for operation in {'recover','solve','rectify_all'} | (OVERLAY_OPS if policy=='atomic' else set()):
        result.pop(operation,None)
    return result


def create_server(app,sid,deadline,policy):
    if policy not in ('atomic','mixed'):raise ValueError('unknown tool policy')
    server=FastMCP('netx-evaluation',instructions='One anonymous target. Candidate, observed and unknown are not equivalence proofs. Discover schemas first.')
    def remaining():
        left=deadline-time.time()
        if left<=0:raise ValueError('case wall-clock deadline reached')
        return left
    @server.tool()
    def operation_schemas()->dict:
        """Exact schemas allowed for this target and experiment policy."""
        remaining();return available(app,sid,policy)
    @server.tool()
    def invoke(operation:str,arguments:dict,timeout:float=30.0)->dict:
        """Execute one schema-validated operation and persist its evidence."""
        left=remaining()
        if operation not in available(app,sid,policy):raise ValueError('operation excluded by this experiment policy')
        if timeout<=0:raise ValueError('positive timeout required')
        return app.call({'session_id':sid,'operation':operation,'arguments':arguments,'timeout':min(timeout,left,1800)})
    @server.tool()
    def read_evidence(evidence_id:str,field:str|None=None,offset:int=0,limit:int=10000)->dict:
        """Read only evidence from the bound target, optionally paginated."""
        remaining()
        if app.ledger.evidence(evidence_id)['session_id']!=sid:raise ValueError('other sessions are unavailable')
        return app.evidence(evidence_id,field,offset,limit)
    return server


def main():
    app=Investigation(os.environ['NETX_EVAL_WORKSPACE'])
    create_server(app,os.environ['NETX_EVAL_SESSION'],float(os.environ['NETX_EVAL_DEADLINE']),
                  os.environ.get('NETX_EVAL_POLICY','mixed')).run()


if __name__=='__main__':main()
