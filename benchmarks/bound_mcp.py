"""Evaluation-only MCP surface: one immutable target and one case deadline."""
from __future__ import annotations
import os
import time
from jsonschema import Draft202012Validator
from mcp.server.fastmcp import FastMCP
from netx.application.service import Investigation
from netx.application.presentation import present_evidence
from netx.application.registry import describe_operations

POLICIES=('atomic','mixed','arithmetic','guided-eco','reverse-portfolio','weighted-eco')
# Policies that expose one solve strategy (and only that one) to the Agent.
SOLVE_POLICIES={'guided-eco':'guided','weighted-eco':'sequential'}

OVERLAY_OPS={'group','locate','alias_candidates','replace','retract','inspect_ir','export_ir','verify_ir',
             'prove_component_chunk','propose_shifted_hierarchy'}


def available(app,sid,policy):
    if policy not in POLICIES:raise ValueError('unknown tool policy')
    result=app.operations(sid)
    blocked={'recover','recover_portfolio','solve','rectify_all'}
    if policy not in ('arithmetic','reverse-portfolio'):blocked.add('recover_arithmetic')
    if policy=='reverse-portfolio':blocked.remove('recover_portfolio')
    if policy in SOLVE_POLICIES and 'solve' in result:
        solve=result['solve']
        schema=solve['schema']
        strategy=schema['properties'].get('strategy', {})
        chosen=SOLVE_POLICIES[policy]
        if chosen in strategy.get('enum', ()):
            blocked.remove('solve')
            schema['required']=['strategy']
            schema['properties']['strategy']={'enum':[chosen]}
            schema['properties']['budget_s'].update(minimum=.001, maximum=1800.)
            solve['description']=({'guided':'Run bounded guided functional ECO and return the lowest-cost verified patch found. ',
                                   'sequential':'Patch every target one at a time, minimizing the weighted cost of the signals the patch reads, and check the whole design by CEC. '}[chosen]
                                  +'Export the selected evidence explicitly.')
    for operation in blocked | (OVERLAY_OPS if policy=='atomic' else set()):
        result.pop(operation,None)
    if policy=='atomic' and 'check_artifact' in result:
        result['check_artifact']['schema']['properties'].pop('decomposition',None)
        result['check_artifact']['schema']['properties'].pop('component_proofs',None)
        result['check_artifact']['description']='Check complete external RTL with optional PI-only witnesses; internal word/cut decomposition proofs require the mixed policy.'
    return result


def create_server(app,sid,deadline,policy,response_view='compact',batch_calls=False,artifact_directory=None):
    if policy not in POLICIES:raise ValueError('unknown tool policy')
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    server=FastMCP('netx-evaluation',instructions='One anonymous target. Candidate, observed and unknown are not equivalence proofs. Discover schemas first. Responses may omit repeated audit metadata; read_evidence with no field restores omitted metadata; large result fields may still require pagination. Retained-result-field references carry exact read_evidence arguments.')
    def remaining():
        left=deadline-time.time()
        if left<=0:raise ValueError('case wall-clock deadline reached')
        return left
    @server.tool()
    def operation_schemas(operation:str|None=None,summary:bool=False)->dict:
        """Discover allowed operations. Use summary=true for names and short descriptions, or operation for one exact JSON schema."""
        remaining();return describe_operations(available(app,sid,policy),operation,summary)
    @server.tool()
    def invoke(operation:str,arguments:dict,timeout:float=30.0)->dict:
        """Execute one schema-validated operation and persist its evidence."""
        left=remaining()
        allowed=available(app,sid,policy)
        if operation not in allowed:raise ValueError('operation excluded by this experiment policy')
        Draft202012Validator(allowed[operation]['schema']).validate(arguments)
        if timeout<=0:raise ValueError('positive timeout required')
        result=app.call({'session_id':sid,'operation':operation,'arguments':arguments,'timeout':min(timeout,left,1800)})
        return present_evidence(app,result,response_view,'read_evidence')
    if batch_calls:
        @server.tool()
        def invoke_batch(calls:list[dict],timeout:float=60.0)->dict:
            """Run 1–8 planned calls sequentially with separate evidence. Each item
            has operation, arguments and optional timeout. Stop at unknown,
            refuted or error; committed prefixes remain. No batch proof claim.
            """
            from netx.contracts.models import BatchCall
            left=remaining()
            spec=BatchCall.model_validate(dict(session_id=sid,calls=calls,timeout=timeout))
            allowed=available(app,sid,policy)
            if any(item.operation not in allowed for item in spec.calls):
                raise ValueError('operation excluded by this experiment policy')
            for item in spec.calls:Draft202012Validator(allowed[item.operation]['schema']).validate(item.arguments)
            request=spec.model_dump()
            request['timeout']=min(spec.timeout,left,1800)
            result=app.batch(request)
            result['records']=[present_evidence(app,r,response_view,'read_evidence') for r in result['records']]
            return result

    @server.tool()
    def read_evidence(evidence_id:str,field:str|None=None,offset:int=0,limit:int=10000)->dict:
        """Read bound-target evidence; field is an exact result key or /nested/JSON/pointer, with character pagination."""
        remaining()
        if app.ledger.evidence(evidence_id)['session_id']!=sid:raise ValueError('other sessions are unavailable')
        return app.evidence(evidence_id,field,offset,limit)
    if artifact_directory is not None:
        @server.tool()
        def export_artifact(evidence_id:str,artifact_sha256:str)->dict:
            """Explicitly save one selected recorded RTL plus compatible untrusted hints.
            Fixed candidate.v/patch.v under work/. Exact SHA; never best-of.
            Does not prove or grade the file. Only the final file is scored.
            """
            remaining()
            return app.export_artifact(sid,evidence_id,artifact_sha256,artifact_directory,
                                       deadline=deadline,include_decomposition=policy in ('mixed','arithmetic','reverse-portfolio'))

    return server


def main():
    app=Investigation(os.environ['NETX_EVAL_WORKSPACE'])
    create_server(app,os.environ['NETX_EVAL_SESSION'],float(os.environ['NETX_EVAL_DEADLINE']),
                  os.environ.get('NETX_EVAL_POLICY','mixed'),os.environ.get('NETX_EVAL_RESPONSE_VIEW','compact'),
                  os.environ.get('NETX_EVAL_BATCH_CALLS','0')=='1',os.environ.get('NETX_ARTIFACT_DIRECTORY')).run()


if __name__=='__main__':main()
