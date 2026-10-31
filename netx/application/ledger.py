from __future__ import annotations
import json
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
        return rev, json.loads(data), state

    def create(self, session_id, data):
        with self.connect() as c:
            c.execute('INSERT INTO sessions VALUES (?,?,?,?,?)',
                      (session_id, 0, canonical(data), '{}', digest({})))

    def commit(self, session_id, revision, state, evidence):
        document = dict(evidence, session_id=session_id, revision=revision + 1, snapshot_digest=digest(state))
        key = digest(document)
        with self.connect() as c:
            c.execute('BEGIN IMMEDIATE')
            row = c.execute('SELECT revision FROM sessions WHERE id=?', (session_id,)).fetchone()
            if row is None or row[0] != revision:
                raise Conflict('session changed during this call; inspect latest revision and retry')
            c.execute('INSERT INTO evidence VALUES (?,?,?,?)', (key, session_id, revision + 1, canonical(document)))
            c.execute('UPDATE sessions SET revision=?,state=?,state_hash=? WHERE id=?',
                      (revision + 1, canonical(state), digest(state), session_id))
            result=document.get('result',{})
            semantic_key=result.get('proof_key')
            if (document['operation']=='check' and document['status']=='proved' and
                    result.get('status')=='equiv' and isinstance(semantic_key,str) and
                    len(semantic_key)==64 and all(c in '0123456789abcdef' for c in semantic_key)):
                c.execute('INSERT OR REPLACE INTO proved_checks VALUES (?,?,?,?)',
                          (session_id,semantic_key,key,revision+1))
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
        return [{'session_id': i, 'revision': r, 'task': json.loads(d)['task'],
                 'target_digest': json.loads(d)['target_digest']} for i, r, d in rows]
