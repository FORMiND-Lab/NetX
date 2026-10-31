"""Revisioned analyst questions. Registry decisions never admit circuit proofs."""
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator
from .identity import digest

Status = Literal['open', 'investigating', 'blocked', 'contradicted', 'resolved']


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Relationship(Strict):
    type: Literal['depends-on', 'related-to', 'contradicts']
    unknown_id: str = Field(pattern=r'^[a-f0-9]{64}$')


class Probe(Strict):
    operation: str = Field(min_length=1, max_length=128)
    rationale: str = Field(min_length=1, max_length=2000)


class Resolution(Strict):
    disposition: Literal['verified', 'withdrawn', 'out-of-scope']
    rationale: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str] = Field(default_factory=list, max_length=64)


class Details(Strict):
    severity: Literal['low', 'medium', 'high', 'critical'] = 'medium'
    supporting_evidence_ids: list[str] = Field(default_factory=list, max_length=64)
    contradicting_evidence_ids: list[str] = Field(default_factory=list, max_length=64)
    recommended_probes: list[Probe] = Field(default_factory=list, max_length=32)
    relationships: list[Relationship] = Field(default_factory=list, max_length=64)


class RecordUnknown(Details):
    question: str = Field(min_length=1, max_length=2000)
    domain: str = Field(min_length=1, max_length=100)
    anchor_evidence_id: str | None = Field(default=None, pattern=r'^[a-f0-9]{64}$')

    @field_validator('question', 'domain')
    @classmethod
    def normalize(cls, value):
        value = ' '.join(value.split())
        if not value:raise ValueError('question and domain cannot be blank')
        return value


class UpdateUnknown(Details):
    unknown_id: str = Field(pattern=r'^[a-f0-9]{64}$')
    expected_revision: int = Field(ge=1)
    status: Status
    resolution: Resolution | None = None


def identity(session_id, target_digest, value):
    return digest({'session_id':session_id, 'target_digest':target_digest,
                   **{n:value[n] for n in ('question','domain','anchor_evidence_id')}})


def body_for(session_id, target_digest, request, current=None):
    """Build a full replacement; callers guard the expected revision atomically."""
    if current is None:
        data = RecordUnknown.model_validate(request).model_dump()
        return dict(data, schema_version=1, session_id=session_id, target_digest=target_digest,
                    unknown_id=identity(session_id,target_digest,data), revision=1,
                    previous_revision_digest=None,
                    status='contradicted' if data['contradicting_evidence_ids'] else 'open', resolution=None)
    data = UpdateUnknown.model_validate(request).model_dump()
    data.pop('expected_revision');data.pop('unknown_id')
    return {**{n:current[n] for n in ('schema_version','session_id','target_digest','unknown_id',
                                     'question','domain','anchor_evidence_id')},
            **data, 'revision':current['revision']+1, 'previous_revision_digest':current['revision_digest']}


def _unique_ids(values):
    if len(values)!=len(set(values)) or any(not isinstance(v,str) or len(v)!=64 or
        any(c not in '0123456789abcdef' for c in v) for v in values):
        raise ValueError('expected unique evidence digests')


def qualifies(anchor, evidence):
    """Match a formal observation's exact claim; prose is never the proof key."""
    if (evidence['status']!='proved' or anchor['operation']!=evidence['operation'] or
        evidence['provider']['id']=='netx-unknown-registry' or
        anchor['provider']!=evidence['provider']):return False
    a,b=anchor.get('result',{}).get('proof_key'),evidence.get('result',{}).get('proof_key')
    if (anchor['operation']=='check' and isinstance(a,str) and len(a)==64 and
        all(c in '0123456789abcdef' for c in a)):
        return a==b and evidence.get('result',{}).get('status')=='equiv'
    return (anchor['arguments']==evidence['arguments'] and
            anchor['scope']['state_digest']==evidence['scope']['state_digest'])


def validate_body(body, evidence, heads):
    """Validate scoped links, resolution qualification, and dependency edges."""
    data = RecordUnknown.model_validate({n:body[n] for n in RecordUnknown.model_fields}).model_dump()
    mutable={n:body[n] for n in Details.model_fields}
    UpdateUnknown.model_validate(dict(mutable, unknown_id=body['unknown_id'],
        expected_revision=body['revision'],status=body['status'],resolution=body['resolution']))
    expected=set(RecordUnknown.model_fields)|{'schema_version','session_id','target_digest','unknown_id',
                                            'revision','previous_revision_digest','status','resolution'}
    if set(body)!=expected or body['schema_version']!=1 or type(body['revision']) is not int:
        raise ValueError('invalid unknown revision shape')
    if any(body[n]!=data[n] for n in data) or identity(body['session_id'],body['target_digest'],body)!=body['unknown_id']:
        raise ValueError('unknown identity or normalized fields changed')
    if (body['revision']==1)!=(body['previous_revision_digest'] is None):raise ValueError('invalid predecessor')
    supports=body['supporting_evidence_ids'];contradicts=body['contradicting_evidence_ids']
    _unique_ids(supports);_unique_ids(contradicts)
    if set(supports)&set(contradicts):raise ValueError('evidence cannot both support and contradict')
    if body['status']=='contradicted' and not contradicts:raise ValueError('contradicted requires evidence')
    resolution=body['resolution']
    if (body['status']=='resolved')!=(resolution is not None):raise ValueError('only resolved questions carry a resolution')
    ids=supports+contradicts
    if body['anchor_evidence_id']:ids.append(body['anchor_evidence_id'])
    if resolution:
        _unique_ids(resolution['evidence_ids']);ids+=resolution['evidence_ids']
    records={}
    for key in ids:
        record=evidence(key)
        if record['session_id']!=body['session_id'] or record['target_digest']!=body['target_digest']:
            raise ValueError('evidence belongs to a different session or target')
        records[key]=record
    if resolution and resolution['disposition']=='verified':
        anchor=records.get(body['anchor_evidence_id'])
        if contradicts or not anchor or not any(key in supports and qualifies(anchor,records[key]) for key in resolution['evidence_ids']):
            raise ValueError('verified resolution requires matching scoped proof and no retained contradiction')
    relations=body['relationships'];keys=[(r['type'],r['unknown_id']) for r in relations]
    if len(set(keys))!=len(keys):raise ValueError('duplicate unknown relationship')
    for _,key in keys:
        if key==body['unknown_id'] or key not in heads:raise ValueError('self or missing unknown relationship')
    pending=[key for kind,key in keys if kind=='depends-on'];seen=set()
    while pending:
        key=pending.pop()
        if key==body['unknown_id']:raise ValueError('unknown dependency cycle')
        if key in seen:continue
        seen.add(key)
        pending.extend(r['unknown_id'] for r in heads[key]['relationships'] if r['type']=='depends-on')


def validate_history(history, evidence):
    """Authenticate complete immutable chains and their mutation evidence."""
    heads={};all_ids={r['unknown_id'] for r in history}
    for revision in history:
        data={k:v for k,v in revision.items() if k!='revision_digest'}
        if digest(data)!=revision['revision_digest']:raise ValueError('unknown revision integrity failure')
        body={k:v for k,v in data.items() if k!='mutation_evidence_id'}
        prior=heads.get(body['unknown_id'])
        if body['revision']!=(prior['revision']+1 if prior else 1) or body['previous_revision_digest']!=(prior['revision_digest'] if prior else None):
            raise ValueError('unknown history gap or broken chain')
        if prior and any(body[n]!=prior[n] for n in ('question','domain','anchor_evidence_id','session_id','target_digest','unknown_id')):
            raise ValueError('unknown immutable identity changed')
        mutation=evidence(revision['mutation_evidence_id'])
        if (mutation['provider']['id']!='netx-unknown-registry' or mutation['status']!='observed' or
            mutation['operation']!=('record_unknown' if prior is None else 'update_unknown') or
            mutation['result']!={'unknown_revision_body':body,'proof_admission':False} or
            mutation['session_id']!=body['session_id'] or mutation['target_digest']!=body['target_digest']):
            raise ValueError('unknown mutation evidence mismatch')
        # References may point to questions created between revisions of this ID.
        for rel in body['relationships']:
            if rel['unknown_id'] not in all_ids:raise ValueError('missing related unknown')
        heads[body['unknown_id']]=revision
    current={}
    for revision in sorted(history,key=lambda r:evidence(r['mutation_evidence_id'])['revision']):
        body={k:v for k,v in revision.items() if k not in ('revision_digest','mutation_evidence_id')}
        validate_body(body,evidence,current)
        current[body['unknown_id']]=revision
    return heads
