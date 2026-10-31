"""Small Agent-facing views; the immutable ledger retains the complete record."""
from netx.domain.identity import digest


def evidence_view(record, read_tool='inspect_evidence'):
    """Omit repeated audit metadata, never operation results or proof scope.

    evidence_id identifies the full ledger document, not the digest of this
    presentation. The named reader restores omitted metadata; large results
    retain the existing field-pagination contract.
    """
    if 'evidence_id' not in record or '_presentation' in record:return record
    result=dict(record);omitted=[];meta={'kind':'netx.audit-view.v1','read_full_record_with':read_tool}
    if 'arguments' in result:
        del result['arguments'];omitted.append('arguments')
    if 'provider' in result and 'tools' in result['provider']:
        provider=dict(result['provider']);meta['provider_tools_digest']=digest(provider.pop('tools'))
        result['provider']=provider;omitted.append('provider.tools')
    meta['omitted_metadata']=omitted;result['_presentation']=meta
    return result
