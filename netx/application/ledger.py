from __future__ import annotations
import json

from netx.contracts.models import canonical_task
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from netx.domain.identity import canonical, digest


class Conflict(ValueError):
    pass


class Ledger:
    """Atomic session revisions and content-addressed immutable evidence.

    SQL values are always bound; records never deserialize executable objects.
    A snapshot hash binds it to the evidence that admitted the revision.
    """
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'investigations.sqlite3'
        # Switching an empty database to WAL can race before busy_timeout helps.
        deadline = time.monotonic() + 30
        while True:
            try:
                with self.connect() as c:
                    c.execute('PRAGMA journal_mode=WAL')
                break
            except sqlite3.OperationalError as exc:
                if 'locked' not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        with self.connect() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS sessions (
                    id TEXT PRIMARY KEY, revision INTEGER NOT NULL, data TEXT NOT NULL,
                    state TEXT NOT NULL, state_hash TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS evidence (
                    id TEXT PRIMARY KEY, session_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    document TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS proved_checks (
                    session_id TEXT NOT NULL, semantic_key TEXT NOT NULL,
                    evidence_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    PRIMARY KEY(session_id, semantic_key));
                CREATE TABLE IF NOT EXISTS unknowns (
                    evidence_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, question TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS unknown_revisions (
                    session_id TEXT NOT NULL, unknown_id TEXT NOT NULL, revision INTEGER NOT NULL,
                    document TEXT NOT NULL, PRIMARY KEY(session_id,unknown_id,revision));
            ''')

    @contextmanager
    def connect(self):
        connection = sqlite3.connect(self.db, timeout=30)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    def get(self, session_id):
        with self.connect() as c:
            row = c.execute('SELECT revision,data,state,state_hash FROM sessions WHERE id=?', (session_id,)).fetchone()
        if row is None:
            raise ValueError('unknown session_id')
        rev, data, state, state_hash = row
        state = json.loads(state)
        if digest(state) != state_hash:
            raise ValueError('session snapshot integrity failure')
        data = json.loads(data)
        if 'task' in data:
            data['task'] = canonical_task(data['task'])
        return rev, data, state

    def create(self, session_id, data):
        with self.connect() as c:
            c.execute('INSERT INTO sessions VALUES (?,?,?,?,?)',
                      (session_id, 0, canonical(data), '{}', digest({})))

    def commit(self, session_id, revision, state, evidence, *, allow_readonly_rebase=False, base_state_hash=None):
        state_hash = digest(state)
        with self.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT revision, state_hash FROM sessions WHERE id=?', (session_id,)).fetchone()
            if row is None:
                raise Conflict('session changed during this call; inspect latest revision and retry')
            cur_rev, cur_hash = row
            if cur_rev != revision:
                expected_hash = base_state_hash if base_state_hash is not None else state_hash
                if not (allow_readonly_rebase and cur_hash == expected_hash):
                    raise Conflict('session changed during this call; inspect latest revision and retry')
            commit_rev = cur_rev + 1
            document = dict(evidence, session_id=session_id, revision=commit_rev, snapshot_digest=state_hash)
            key = digest(document)
            c.execute('INSERT INTO evidence VALUES (?,?,?,?)', (key, session_id, commit_rev, canonical(document)))
            c.execute('UPDATE sessions SET revision=?,state=?,state_hash=? WHERE id=?',
                      (commit_rev, canonical(state), state_hash, session_id))
            result=document.get('result',{})
            semantic_key=result.get('proof_key')
            if (document['operation']=='check' and document['status']=='proved' and
                    result.get('status')=='equiv' and isinstance(semantic_key,str) and
                    len(semantic_key)==64 and all(c in '0123456789abcdef' for c in semantic_key)):
                c.execute('INSERT OR REPLACE INTO proved_checks VALUES (?,?,?,?)',
                          (session_id,semantic_key,key,commit_rev))
            if document['status'] in ('unknown', 'error', 'unsupported', 'candidate'):
                c.execute('INSERT INTO unknowns VALUES (?,?,?)',
                          (key, session_id, document.get('reason') or f"Unresolved: {document['operation']}"))
        return dict(document, evidence_id=key)

    def evidence(self, key):
        with self.connect() as c:
            row = c.execute('SELECT document FROM evidence WHERE id=?', (key,)).fetchone()
        if row is None:
            raise ValueError('unknown evidence_id')
        doc = json.loads(row[0])
        if digest(doc) != key:
            raise ValueError('evidence integrity failure')
        return dict(doc, evidence_id=key)

    def proved_checks(self, session_id, limit=64):
        """The index is only a lookup hint; immutable evidence is authoritative."""
        if not 1 <= limit <= 64:raise ValueError('proof lookup limit must be 1..64')
        with self.connect() as c:
            rows=c.execute('SELECT semantic_key,evidence_id,revision FROM proved_checks WHERE session_id=? ORDER BY revision DESC LIMIT ?',
                           (session_id,limit)).fetchall()
        proofs=[]
        for semantic_key,key,revision in rows:
            doc=self.evidence(key);result=doc.get('result',{})
            if (doc.get('session_id')!=session_id or doc.get('revision')!=revision or
                    doc.get('operation')!='check' or doc.get('status')!='proved' or
                    result.get('status')!='equiv' or result.get('proof_key')!=semantic_key):
                raise ValueError('proof index integrity failure')
            proofs.append(doc)
        return proofs

    def page(self, session_id, offset=0, limit=50):
        if offset < 0 or not 1 <= limit <= 200:
            raise ValueError('offset >= 0 and 1 <= limit <= 200 required')
        self.get(session_id)
        with self.connect() as c:
            total = c.execute('SELECT count(*) FROM evidence WHERE session_id=?', (session_id,)).fetchone()[0]
            ids = c.execute('SELECT id FROM evidence WHERE session_id=? ORDER BY revision LIMIT ? OFFSET ?',
                            (session_id, limit, offset)).fetchall()
        return {'items': [self.evidence(i[0]) for i in ids], 'total': total,
                'next_offset': offset + limit if offset + limit < total else None}

    def unknowns(self, session_id):
        self.get(session_id)
        with self.connect() as c:
            rows = c.execute('SELECT evidence_id,question FROM unknowns WHERE session_id=?', (session_id,)).fetchall()
        # Historical unknowns remain historical; a later proof never rewrites an earlier timeout.
        return [{'evidence_id': k, 'question': q, 'status': 'unresolved-at-observation'} for k, q in rows]

    def sessions(self):
        with self.connect() as c:
            rows = c.execute('SELECT id,revision,data FROM sessions ORDER BY rowid').fetchall()
        return [{'session_id': i, 'revision': r, 'task': canonical_task(json.loads(d)['task']),
                 'target_digest': json.loads(d)['target_digest']} for i, r, d in rows]


    def _registry(self, c, session_id):
        """Read one consistent graph and authenticate every referenced record."""
        from netx.domain.unknowns import validate_history
        rows=c.execute('SELECT unknown_id,revision,document FROM unknown_revisions WHERE session_id=? ORDER BY unknown_id,revision',
                       (session_id,)).fetchall()
        history=[];cache={}
        def evidence(key):
            if key not in cache:
                row=c.execute('SELECT document FROM evidence WHERE id=?',(key,)).fetchone()
                if row is None:raise ValueError('unknown evidence reference')
                doc=json.loads(row[0])
                if digest(doc)!=key:raise ValueError('evidence integrity failure')
                cache[key]=dict(doc,evidence_id=key)
            return cache[key]
        for key,revision,raw in rows:
            doc=json.loads(raw)
            if doc['unknown_id']!=key or doc['revision']!=revision or doc['session_id']!=session_id:
                raise ValueError('unknown index integrity failure')
            history.append(doc)
        return history,validate_history(history,evidence),evidence

    def unknown_registry(self, session_id, status=None, offset=0, limit=50, history=False):
        from netx.domain.unknowns import Status
        from typing import get_args
        if status is not None and status not in get_args(Status):raise ValueError('invalid unknown status')
        if type(offset) is not int or type(limit) is not int or offset<0 or not 1<=limit<=200:
            raise ValueError('offset >= 0 and 1 <= limit <= 200 required')
        with self.connect() as c:
            c.execute('BEGIN')
            if c.execute('SELECT 1 FROM sessions WHERE id=?',(session_id,)).fetchone() is None:raise ValueError('unknown session_id')
            revisions,heads,_=self._registry(c,session_id)
            rows=revisions if history else [heads[k] for k in sorted(heads)]
            rows=[r for r in rows if status is None or r['status']==status]
            return {'items':rows[offset:offset+limit],'total':len(rows),
                    'next_offset':offset+limit if offset+limit<len(rows) else None,
                    'proof_admission':False}

    def mutate_unknown(self, session_id, request, update, metadata, expected_session_revision=None):
        from netx.domain.unknowns import RecordUnknown,UpdateUnknown,body_for,validate_body
        if expected_session_revision is not None and (type(expected_session_revision) is not int or expected_session_revision<0):
            raise ValueError('expected_session_revision must be a nonnegative integer')
        request=(UpdateUnknown if update else RecordUnknown).model_validate(request).model_dump()
        with self.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row=c.execute('SELECT revision,data,state,state_hash FROM sessions WHERE id=?',(session_id,)).fetchone()
            if row is None:raise ValueError('unknown session_id')
            revision,target,state,state_hash=row;target=json.loads(target);state=json.loads(state)
            if digest(state)!=state_hash or digest(target['files'])!=target['target_digest']:raise ValueError('session integrity failure')
            if expected_session_revision is not None and expected_session_revision!=revision:raise Conflict('session changed during unknown update')
            history,heads,evidence=self._registry(c,session_id)
            current=heads.get(request['unknown_id']) if update else None
            if update and (current is None or current['revision']!=request['expected_revision']):raise Conflict('unknown revision changed or missing')
            body=body_for(session_id,target['target_digest'],request,current)
            if not update and body['unknown_id'] in heads:raise Conflict('unknown already exists')
            if len(history)>=10000:raise ValueError('unknown registry revision limit reached')
            validate_body(body,evidence,heads)
            document=dict(metadata,operation='update_unknown' if update else 'record_unknown',arguments=request,
                result={'unknown_revision_body':body,'proof_admission':False},status='observed',reason=None,
                session_id=session_id,revision=revision+1,target_digest=target['target_digest'],snapshot_digest=state_hash,
                scope={'task':target['task'],'input_revision':revision,'state_digest':state_hash,
                       'semantic_model':'analyst question registry; no proof admission'})
            key=digest(document);value=dict(body,mutation_evidence_id=key);value['revision_digest']=digest(value)
            c.execute('INSERT INTO evidence VALUES (?,?,?,?)',(key,session_id,revision+1,canonical(document)))
            c.execute('INSERT INTO unknown_revisions VALUES (?,?,?,?)',(session_id,value['unknown_id'],value['revision'],canonical(value)))
            c.execute('UPDATE sessions SET revision=? WHERE id=?',(revision+1,session_id))
            return {'unknown':value,'evidence':dict(document,evidence_id=key),'proof_admission':False}

    def bundle(self, session_id):
        """Export evidence and registry history from one SQLite read snapshot."""
        with self.connect() as c:
            c.execute('BEGIN')
            row=c.execute('SELECT revision,data,state,state_hash FROM sessions WHERE id=?',(session_id,)).fetchone()
            if row is None:raise ValueError('unknown session_id')
            revision,target,state,state_hash=row;target=json.loads(target)
            if digest(json.loads(state))!=state_hash or digest(target['files'])!=target['target_digest']:
                raise ValueError('session integrity failure')
            history,_,evidence=self._registry(c,session_id)
            ids=c.execute('SELECT id,revision FROM evidence WHERE session_id=? ORDER BY revision',(session_id,)).fetchall()
            if [r for _,r in ids]!=list(range(1,revision+1)):raise ValueError('session evidence history gap')
            records=[evidence(key) for key,_ in ids]
            if any(r['session_id']!=session_id or r['target_digest']!=target['target_digest'] for r in records):
                raise ValueError('evidence belongs to a different session or target')
            unknowns=[{'evidence_id':r['evidence_id'],'question':r.get('reason') or f"Unresolved: {r['operation']}",
                       'status':'unresolved-at-observation'} for r in records if r['status'] in ('unknown','error','unsupported','candidate')]
            return {'schema_version':1,'session_id':session_id,'revision':revision,
                    'target_digest':target['target_digest'],'records':records,'unknowns':unknowns,'unknown_registry':history}
