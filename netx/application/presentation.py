"""Small Agent-facing views; the immutable ledger retains the complete record."""
import copy
import hashlib
import json
from collections import Counter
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


# Delivery-only projections. Do not elide arbitrary provider fields: in particular,
# top-level proof scopes, counterexamples, legal domains and quality stay inline.
PAGED_PATHS = (
    ('candidate_verilog',), ('patch_v',), ('patched_verilog',), ('implementation_with_patch',),
    ('patch_before_optimization',), ('input_optimization', 'attempts'),
    ('improvement', 'attempts'),
)
OPERATION_TRACE_PATHS = {
    'check_artifact': (('artifact_proof', 'outputs'),),
    'check_rewrite': (('artifact_proof', 'outputs'),),
    'prove_component_chunk': (('leaves',),),
    'recover_portfolio': (('outputs',), ('artifact_proof','outputs'), ('artifact_proof','components'),
                          ('portfolio','strategy_trials')),
    'constant_repair': (('history',),),
    'prove_eco_bound': (('samples',),),
    'propose_shared_material': (('history',), ('witnesses',)),
}


def field_text(value):
    """Canonical pagination text; offsets count Unicode characters, not bytes."""
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def result_field(result, field):
    """Resolve an exact legacy key or a strict RFC 6901 pointer into result."""
    if field in result:
        return result[field]
    if not field.startswith('/'):
        avail = sorted(result.keys())[:20] if isinstance(result, dict) else []
        hint = (
            f' (available keys: {avail}; use "/key/subkey" RFC 6901 pointer syntax for nested fields)'
            if avail else ''
        )
        raise ValueError(f'unknown result field: {field!r}{hint}')
    value = result
    for idx, part in enumerate(field[1:].split('/')):
        # Reject invalid escape sequences rather than ambiguously selecting data.
        i = 0
        while i < len(part):
            if part[i] == '~':
                if i + 1 == len(part) or part[i + 1] not in '01':
                    raise ValueError('invalid JSON pointer escape')
                i += 1
            i += 1
        key = part.replace('~1', '/').replace('~0', '~')
        if isinstance(value, dict) and key in value:
            value = value[key]
        elif isinstance(value, list) and key.isascii() and key.isdecimal() and (key == '0' or not key.startswith('0')) and int(key) < len(value):
            value = value[int(key)]
        else:
            prefix_hint = ''
            if idx == 0 and key == 'result':
                prefix_hint = ' (pointers are already rooted at record["result"]; omit the leading "/result" prefix)'
            if isinstance(value, dict):
                avail = sorted(value.keys())[:20]
                loc_hint = f' (available keys at segment {idx}: {avail})'
            elif isinstance(value, list):
                loc_hint = (
                    f' (expected integer index 0..{len(value) - 1} at segment {idx})'
                    if value else f' (empty list at segment {idx})'
                )
            else:
                loc_hint = f' (cannot descend into {type(value).__name__} at segment {idx})'
            raise ValueError(f'unknown result pointer: {field!r}{prefix_hint}{loc_hint}')
    return value


def candidate_index(record):
    """Bounded decision metadata for large, explicitly unadmitted proposals.

    This is a delivery index into immutable evidence, never a proof or staging
    action. Other operation/proof result shapes keep the existing omission view.
    """
    allowed={'propose_shared_material','propose_pi_sharing','propose_pi_functions','propose_word_rewire','propose_control_phase','propose_care_joint','propose_cut_joint','propose_npn_joint','propose_npn'}
    result=record.get('result',{});eid=record.get('evidence_id')
    if not isinstance(eid,str) or len(eid)!=64 or any(c not in '0123456789abcdef' for c in eid):return None
    if not isinstance(result,dict):return None
    if record.get('operation') not in allowed or result.get('proof_admission') is not False:return None
    candidates=result.get('candidates')
    if not isinstance(candidates,list) or len(candidates)>16:return None
    if any(not isinstance(result.get(k),str) or len(result[k])>8192 for k in ('method','scope')):return None
    index=[]
    for i,candidate in enumerate(candidates):
        if not isinstance(candidate,dict) or candidate.get('status')!='candidate' or candidate.get('whole_artifact_proved') is not False:return None
        field='patch_v' if 'patch_v' in candidate else 'candidate_verilog'
        artifact=candidate.get(field);h=candidate.get('artifact_sha256')
        if not isinstance(artifact,str) or hashlib.sha256(artifact.encode()).hexdigest()!=h:return None
        row={'index':i,'status':'candidate','whole_artifact_proved':False,'cost':candidate.get('cost'),'artifact_sha256':h,'artifact_characters':len(artifact),'read_with':{'tool':'inspect_evidence','arguments':{'evidence_id':record['evidence_id'],'field':f'/candidates/{i}/{field}','offset':0,'limit':4096}}}
        if 'rewires' in candidate:row['rewires']=candidate['rewires']
        index.append(row)
    view={'kind':'netx.candidate-index.v1','candidate_count':len(index),'candidate_index':index,'method':result['method'],'scope':result['scope'],'proof_admission':False,'reason':result.get('reason'),'hint':'Select an exact candidate index and read its artifact by pointer; explicit stage and complete graph/raw-source proof remain required.'}
    return view if len(json.dumps(view))<=32000 else None


def focused_view(record, read_tool='inspect_evidence'):
    """Keep decisions inline and link long artifacts/optimization traces to evidence.

    This is a delivery view, not a canonical proof. No field of the source record
    changes; consumers must resolve the parent evidence before using it as a proof.
    """
    view = copy.deepcopy(evidence_view(record, read_tool))
    if 'evidence_id' not in view:
        return view
    meta = view['_presentation']
    if meta.get('kind') == 'netx.focused-view.v1':
        return view
    paged_fields = []
    for path in PAGED_PATHS + OPERATION_TRACE_PATHS.get(record.get('operation'), ()):
        parent = view.get('result', {})
        for key in path[:-1]:
            parent = parent.get(key, {}) if isinstance(parent, dict) else {}
        if not isinstance(parent, dict) or path[-1] not in parent:
            continue
        value = parent[path[-1]]
        if not isinstance(value, (str, list)):
            continue
        text = field_text(value)
        if len(text) <= 4096:
            continue
        pointer = '/' + '/'.join(k.replace('~', '~0').replace('/', '~1') for k in path)
        reference = {'kind': 'retained-result-field', 'omitted': True,
                     'evidence_id': record['evidence_id'], 'field': pointer,
                     'characters': len(text), 'text_sha256': hashlib.sha256(text.encode()).hexdigest(),
                     'encoding': 'utf-8', 'serialization': 'text' if isinstance(value, str) else 'json-sort-keys',
                     'read_with': {'tool': read_tool, 'arguments': {'evidence_id': record['evidence_id'],
                                   'field': pointer, 'offset': 0, 'limit': 4096}}}
        if isinstance(value, list):
            reference['items'] = len(value)
            counts = Counter()
            def count_statuses(item):
                if isinstance(item, dict):
                    for key, child in item.items():
                        if key == 'status' and isinstance(child, str): counts[child] += 1
                        else: count_statuses(child)
                elif isinstance(item, list):
                    for child in item: count_statuses(child)
            count_statuses(value)
            reference['nested_status_counts'] = dict(sorted(counts.items()))
            reference['scope'] = 'retained trace; counts are descriptive only'
        parent[path[-1]] = reference
        paged_fields.append(pointer)
    if paged_fields:
        meta.update(kind='netx.focused-view.v1', parent_evidence_id=record['evidence_id'],
                    paged_fields=paged_fields, retention='complete-record')
    return view


def present_evidence(app, record, mode='compact', read_tool='inspect_evidence'):
    if mode == 'full': return record
    if mode == 'compact': return evidence_view(record, read_tool)
    if mode != 'focused': raise ValueError('unknown response view')
    # Application calls already cap very large results. Recover the authenticated
    # source before projecting so a long optimization trace cannot hide its cost.
    if record.get('result', {}).get('omitted') is True and 'evidence_id' in record:
        record = app.ledger.evidence(record['evidence_id'])
    return app.compact(focused_view(record, read_tool))
