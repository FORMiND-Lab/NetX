from mcp.server.fastmcp import FastMCP
from netx.application.service import Investigation
from netx.application.presentation import evidence_view


def create_server(workspace=None):
    app=Investigation(workspace)
    server=FastMCP('netx',instructions='Inspect operations after opening a target. Candidate and unknown results are never proofs. Every operation has immutable evidence. Use expected_revision to detect concurrent edits. Responses may omit repeated audit metadata; inspect_evidence with no field restores omitted metadata; large result fields may still require pagination.')

    @server.tool()
    def open_target(path:str,task:str='reverse',golden:str|None=None,old_spec:str|None=None,weights:str|None=None,seed:int=0)->dict:
        """Snapshot a reverse/ECO target and bind an explicit provider. ECO2021 needs old_spec and golden."""
        return evidence_view(app.open(dict(path=path,task=task,golden=golden,old_spec=old_spec,weights=weights,seed=seed)))

    @server.tool()
    def list_sessions()->list[dict]:
        """List durable investigations, including those created through CLI."""
        return app.ledger.sessions()

    @server.tool()
    def operations(session_id:str)->dict:
        """Discover exact operation JSON schemas for this target's provider."""
        return app.operations(session_id)

    @server.tool()
    def invoke(session_id:str,operation:str,arguments:dict,timeout:float=60.0,expected_revision:int|None=None)->dict:
        """Execute a validated symbolic operation with a hard deadline and atomic snapshot commit."""
        return evidence_view(app.call(dict(session_id=session_id,operation=operation,arguments=arguments,timeout=timeout,expected_revision=expected_revision)))

    @server.tool()
    def inspect_evidence(evidence_id:str,field:str|None=None,offset:int=0,limit:int=100000)->dict:
        """Read evidence, or page through one result field (e.g. candidate_verilog)."""
        return app.evidence(evidence_id,field,offset,limit)

    @server.tool()
    def list_evidence(session_id:str,offset:int=0,limit:int=20)->dict:
        """Page through chronological immutable evidence."""
        page=app.ledger.page(session_id,offset,limit)
        page['items']=[evidence_view(app.compact(r)) for r in page['items']]
        return page

    @server.tool()
    def list_unknowns(session_id:str)->list[dict]:
        """Unresolved-at-observation records; a later proof cannot rewrite an old timeout."""
        return app.ledger.unknowns(session_id)

    @server.tool()
    def export_evidence_bundle(session_id:str,path:str)->dict:
        """Export an auditable evidence bundle to a new explicit file."""
        return app.export(session_id,path)

    return server


def main():create_server().run()


if __name__=='__main__':main()
