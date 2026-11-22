from mcp.server.fastmcp import FastMCP
from netx.application.service import Investigation
from netx.application.presentation import present_evidence
from netx.domain.unknowns import RecordUnknown, UpdateUnknown, Status


def create_server(workspace=None,response_view='compact',artifact_directory=None):
    if response_view not in ('full','compact','focused'):raise ValueError('unknown response view')
    app=Investigation(workspace)
    def view(record):return present_evidence(app,record,response_view)
    server=FastMCP('netx',instructions='Inspect operations after opening a target. Candidate and unknown results are never proofs. Every operation has immutable evidence. Use expected_revision to detect concurrent edits. Responses may omit repeated audit metadata; inspect_evidence with no field restores omitted metadata; large result fields may still require pagination. Retained-result-field references carry exact inspect_evidence arguments.')

    @server.tool()
    def open_target(path:str,task:str='reverse',golden:str|None=None,old_spec:str|None=None,weights:str|None=None,seed:int=0,structural_view:bool=False)->dict:
        """Snapshot a reverse/ECO target and bind an explicit provider. Functional ECO (task='eco') needs old_spec and golden; 'eco-weighted' needs golden and optional weights. structural_view=true analyzes an AIGER target through a primitive-gate Verilog view proved equivalent to it."""
        return view(app.open(dict(path=path,task=task,golden=golden,old_spec=old_spec,weights=weights,seed=seed,structural_view=structural_view)))

    @server.tool()
    def list_sessions()->list[dict]:
        """List durable investigations, including those created through CLI."""
        return app.ledger.sessions()

    @server.tool()
    def operations(session_id:str,operation:str|None=None,summary:bool=False)->dict:
        """Discover this target's operations. Use summary=true for names and short descriptions, or operation for one exact JSON schema."""
        return app.operations(session_id,operation,summary)

    @server.tool()
    def invoke(session_id:str,operation:str,arguments:dict,timeout:float=60.0,expected_revision:int|None=None)->dict:
        """Execute a validated symbolic operation with a hard deadline and atomic snapshot commit."""
        return view(app.call(dict(session_id=session_id,operation=operation,arguments=arguments,timeout=timeout,expected_revision=expected_revision)))

    @server.tool()
    def invoke_batch(session_id:str,calls:list[dict],timeout:float=60.0,expected_revision:int|None=None)->dict:
        """Run 1–8 already planned calls in order. Items: operation, arguments, optional timeout.
        Stop on unknown/refuted/error; committed prefixes remain. Each item has
        its own evidence, not a batch proof. No dynamic references or branching.
        """
        result=app.batch(dict(session_id=session_id,calls=calls,timeout=timeout,expected_revision=expected_revision))
        result['records']=[view(r) for r in result['records']]
        return result

    @server.tool()
    def inspect_evidence(evidence_id:str,field:str|None=None,offset:int=0,limit:int=100000)->dict:
        """Read evidence; field is an exact result key or /nested/JSON/pointer, paged in characters."""
        return app.evidence(evidence_id,field,offset,limit)

    @server.tool()
    def list_evidence(session_id:str,offset:int=0,limit:int=20)->dict:
        """Page through chronological immutable evidence."""
        page=app.ledger.page(session_id,offset,limit)
        page['items']=[view(app.compact(r)) for r in page['items']]
        return page

    @server.tool()
    def list_unknowns(session_id:str)->list[dict]:
        """Unresolved-at-observation records; a later proof cannot rewrite an old timeout."""
        return app.ledger.unknowns(session_id)

    @server.tool()
    def record_unknown(session_id:str,question:RecordUnknown,expected_session_revision:int|None=None)->dict:
        """Record a scoped analyst question with immutable history; never a circuit proof.
        question: question, domain, optional anchor_evidence_id, severity,
        supporting_evidence_ids, contradicting_evidence_ids, recommended_probes
        [{operation,rationale}], relationships [{type,unknown_id}].
        """
        return app.record_unknown(session_id,question.model_dump(),expected_session_revision)

    @server.tool()
    def update_unknown(session_id:str,update:UpdateUnknown,expected_session_revision:int|None=None)->dict:
        """Replace a question's mutable details with expected_revision and unknown_id.
        status: open/investigating/blocked/contradicted/resolved. Resolved needs
        resolution {disposition: verified/withdrawn/out-of-scope, rationale,
        evidence_ids}. Verified needs a supporting proof matching the immutable
        anchor's operation and semantic scope; prose alone cannot resolve it.
        Supply all desired mutable fields; omitted collections become empty.
        """
        return app.update_unknown(session_id,update.model_dump(),expected_session_revision)

    @server.tool()
    def list_unknown_registry(session_id:str,status:Status|None=None,offset:int=0,limit:int=50,history:bool=False)->dict:
        """Page current analyst questions or complete immutable revisions.
        list_unknowns separately preserves historical operation failures.
        """
        return app.ledger.unknown_registry(session_id,status,offset,limit,history)

    @server.tool()
    def export_evidence_bundle(session_id:str,path:str)->dict:
        """Export an auditable evidence bundle to a new explicit file."""
        return app.export(session_id,path)

    if artifact_directory is not None:
        @server.tool()
        def export_artifact(session_id:str,evidence_id:str,artifact_sha256:str)->dict:
            """Save explicitly selected recorded RTL and untrusted hints to the host-configured directory.
            Fixed task filenames; exact SHA required. Copies bytes, never grants
            a proof or chooses the best result. Existing regular slots replaced.
            """
            return app.export_artifact(session_id,evidence_id,artifact_sha256,artifact_directory)

    return server


def main():
    import os
    create_server(response_view=os.environ.get('NETX_RESPONSE_VIEW','compact'),artifact_directory=os.environ.get('NETX_ARTIFACT_DIRECTORY')).run()


if __name__=='__main__':main()
