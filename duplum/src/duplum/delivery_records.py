"""Named delivery operations on the caller's existing connection and lock.

No opener, lock acquisition or independent commit is introduced. Schema statements
and savepoint boundaries run only where the caller already invoked them. Operations
borrow the caller's current serialization. Compatibility functions that only
receive a connection use a private borrowed view; they do not invent a lock.
Namespace keeps its existing lock region around its one indexed read.
"""


class DeliveryRecords:
    __slots__ = ('db', 'lock')

    def __init__(self, db, lock):
        self.db, self.lock = db, lock

    @classmethod
    def _borrowed(cls, db):
        """Preserve raw-connection helpers' caller-owned lock/transaction policy."""
        return cls(db, None)

    def admission_metadata(self, request_id=None):
        result = {}
        suffix, params = (' WHERE transport_id=?', (request_id,)) if request_id is not None else ('', ())
        for tid, target, created, launched in self.db.execute('SELECT transport_id,target,created,launched FROM shared_bridge_requests' + suffix, params):
            result[tid] = (target, created, launched, 2)
        for tid, runtime, native, created, launched in self.db.execute('''SELECT r.transport_id,p.runtime,p.session,r.created,r.launched
            FROM peer_requests r LEFT JOIN peer_principals p ON p.id=r.target''' + (' WHERE r.transport_id=?' if request_id is not None else ''), params):
            result.setdefault(tid, ((('c:' if runtime == 'claude' else 'x:') + native) if native else '', created, launched, 1))
        return result

    def other_admission(self, request_id, version):
        other = 'peer_requests' if version == 2 else 'shared_bridge_requests'
        return self.db.execute(f'SELECT 1 FROM {other} WHERE transport_id=?', (request_id,)).fetchone()

    def transport_metadata(self, *, transport_ids=None, since=None, agent_id=None, launched_since=None):
        """Union metadata without decoding payloads or scanning old tombstones.

    Callers use retained transport IDs, a recency cutoff or one native target.
    Malformed transport JSON cannot erase origin. Store callers hold its lock.
    """
        tables = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if transport_ids is not None:
            transport_ids = tuple(transport_ids)
            if not transport_ids:
                return {}
        result = {}
        for table, version in (('peer_requests', 1), ('shared_bridge_requests', 2)):
            if table not in tables:
                continue
            clauses, params = [], []
            if transport_ids is not None:
                clauses.append('r.transport_id IN (' + ','.join('?' for _ in transport_ids) + ')')
                params.extend(transport_ids)
            if since is not None:
                clauses.append('r.created > ?'); params.append(since)
            if launched_since is not None:
                clauses.append("(r.launched >= ? OR typeof(r.launched) NOT IN ('real','integer','null'))")
                params.append(launched_since)
            target_expr = "(CASE WHEN p.runtime='claude' THEN 'c:' ELSE 'x:' END)||p.session" if version == 1 else 'r.target'
            if agent_id is not None:
                if version == 1:
                    clauses.extend(('p.session=?', 'p.runtime=?'))
                    params.extend((agent_id[2:], 'claude' if agent_id.startswith('c:') else 'codex'))
                else:
                    clauses.append('r.target=?'); params.append(agent_id)
            query = 'SELECT r.transport_id,' + target_expr + ',r.created,r.launched FROM ' + table + ' r'
            if version == 1:
                query += ' LEFT JOIN peer_principals p ON p.id=r.target'
            if clauses:
                query += ' WHERE ' + ' AND '.join(clauses)
            for tid, target, created, launched in self.db.execute(query, params):
                result[tid] = dict(version=version, agent_id=target,
                                   native_id=target[2:] if isinstance(target, str) else None,
                                   created=created, launched_at=launched)
        return result

    def require_admission_reads(self):
        for table in ('peer_requests', 'shared_bridge_requests'):
            self.db.execute('SELECT transport_id FROM ' + table + ' LIMIT 0')

    def foreign_class(self, ident):
        row = self.db.execute('SELECT class FROM main.foreign_ids WHERE id=?', (ident,)).fetchone()
        return row[0] if row is not None else None

    def delivery_membership(self, ids):
        """Return delivery facts without deciding an ownership conflict.

        Host bodies, safeguards and provenance are not queried. An unavailable
        query propagates. A host ask may legitimately share a delivery ID;
        each caller retains its ownership policy.
        """
        from duplum import namespace
        tables = namespace._tables(self.db)
        columns = namespace.BRIDGE_COLUMNS + tuple(pair for pair in namespace.FUTURE_COLUMNS
                                                   if pair[0] in tables)
        values, out = tuple(ids), {}
        flags = ','.join(f'EXISTS (SELECT 1 FROM main.{table} AS found '
                         f'WHERE found.{column}=wanted.key)' for table, column in columns)
        for start in range(0, len(values), namespace.LOOKUP_BATCH):
            batch = values[start:start + namespace.LOOKUP_BATCH]
            parameters = tuple(value for number, ident in enumerate(batch) for value in (number, ident))
            query = ('WITH wanted(position,key) AS (VALUES ' + ','.join('(?,?)' for _ in batch)
                     + ') SELECT position,(SELECT class FROM main.foreign_ids WHERE id=wanted.key),'
                     + flags + ' FROM wanted ORDER BY position')
            for row in self.db.execute(query, parameters):
                out[batch[row[0]]] = {'class': row[1], 'tables': frozenset(
                    table for (table, _), present in zip(columns, row[2:]) if present)}
        return out

    def replace_request(self, ident, payload):
        """Run the caller-authorized plain upsert; return its exact cursor."""
        return self.db.execute('INSERT OR REPLACE INTO requests VALUES (?,?)', (ident, payload))

    def replace_changed_request(self, ident, payload):
        """Keep the ordinary proof's conditional upsert and change count."""
        return self.db.execute('''INSERT OR REPLACE INTO requests SELECT ?,?
                    WHERE NOT EXISTS (SELECT 1 FROM requests WHERE id=? AND data=?)''', (ident, payload, ident, payload))

    def replace_progress_evidence(self, updated, transport_id, agent, created, execution, capture, previous):
        """Run the exact optimistic update; the caller checks its cursor."""
        return self.db.execute('''UPDATE peer_execution SET evidence=? WHERE request_id=? AND agent=?
                           AND created=? AND execution=? AND capture=? AND evidence=?''',
                               (updated, transport_id, agent, created, execution, capture, previous))

    def progress_execution(self, transport_id):
        return self.db.execute('SELECT agent,created,execution,capture,evidence FROM peer_execution WHERE request_id=?',
                     (transport_id,)).fetchone()

    def progress_savepoint(self, point):
        return self.db.execute('SAVEPOINT ' + point)

    def progress_release(self, point):
        return self.db.execute('RELEASE SAVEPOINT ' + point)

    def progress_rollback(self, point):
        return self.db.execute('ROLLBACK TO SAVEPOINT ' + point)

    def codex_shared_client(self, tid):
        return self.db.execute('SELECT client_id FROM shared_bridge_requests WHERE transport_id=?', (tid,)).fetchone()

    def shared_envelope_key(self):
        return self.db.execute('SELECT ledger_key FROM shared_bridge_service WHERE singleton=1').fetchone()

    def codex_legacy_envelope(self, tid):
        return self.db.execute('SELECT sender,target,payload_hash FROM peer_requests WHERE transport_id=?', (tid,)).fetchone()

    def antigravity_claim_definition(self, table):
        return self.db.execute('SELECT type,sql FROM main.sqlite_master WHERE name=? COLLATE NOCASE', (table,)).fetchone()

    def antigravity_claim_shadow(self, table):
        return self.db.execute('SELECT 1 FROM temp.sqlite_master WHERE name=? COLLATE NOCASE OR tbl_name=? COLLATE NOCASE', (table, table)).fetchone()

    def antigravity_claim_triggers(self, table):
        return self.db.execute("SELECT 1 FROM main.sqlite_master WHERE type='trigger' AND tbl_name=? COLLATE NOCASE", (table,)).fetchone()

    def create_antigravity_claims(self):
        from duplum import antigravity_delivery
        return self.db.execute(antigravity_delivery.SCHEMA)

    def antigravity_peer_claim(self, request_id):
        return self.db.execute('SELECT credential_id,launched FROM shared_bridge_requests '
                            'WHERE transport_id=?', (request_id,)).fetchone()

    def antigravity_launch(self, now, request_id):
        return self.db.execute('UPDATE shared_bridge_requests SET launched=? WHERE transport_id=?', (now, request_id))

    def antigravity_insert_claim(self, request_id, token):
        return self.db.execute('INSERT INTO antigravity_message_claims VALUES (?,?,NULL)', (request_id, token))

    def antigravity_claim_result(self, request_id):
        return self.db.execute('SELECT token,result FROM antigravity_message_claims WHERE id=?', (request_id,)).fetchone()

    def antigravity_record_result(self, result, request_id):
        return self.db.execute('UPDATE antigravity_message_claims SET result=? WHERE id=?', (result, request_id))

    def inbox_schema(self):
        self.db.execute('''CREATE TABLE IF NOT EXISTS peer_inbox_requests (
        request_id TEXT PRIMARY KEY, inbox_id TEXT NOT NULL, inbox_revision TEXT NOT NULL,
        payload_hash TEXT NOT NULL, credential_id TEXT NOT NULL,
        created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL,
        state TEXT NOT NULL CHECK(state IN ('queued','claimed','replied','expired')),
        claimed_at INTEGER, claim_hash TEXT, answer_hash TEXT)''')
        self.db.execute('''CREATE TABLE IF NOT EXISTS peer_inbox_payloads (
        request_id TEXT PRIMARY KEY REFERENCES peer_inbox_requests(request_id), expires_at INTEGER NOT NULL,
        text TEXT NOT NULL, text_preview TEXT NOT NULL, declared_sender TEXT, answer TEXT)''')
        self.db.execute('CREATE INDEX IF NOT EXISTS peer_inbox_history ON peer_inbox_requests(created_at,request_id)')
        self.db.execute('CREATE INDEX IF NOT EXISTS peer_inbox_target ON peer_inbox_requests(inbox_id,created_at,request_id)')
        self.db.execute('''CREATE INDEX IF NOT EXISTS peer_inbox_open ON peer_inbox_requests(inbox_id,inbox_revision,created_at,request_id)
                  WHERE state IN ('queued','claimed')''')
        self.db.execute('CREATE INDEX IF NOT EXISTS peer_inbox_expiry ON peer_inbox_payloads(expires_at,request_id)')

    def cleanup_inbox(self, now, limit):
        ids = self.db.execute('''SELECT request_id FROM peer_inbox_payloads WHERE expires_at<=?
                        ORDER BY expires_at,request_id LIMIT ?''', (now, limit)).fetchall()
        self.db.executemany('DELETE FROM peer_inbox_payloads WHERE request_id=?', ids)
        self.db.executemany("UPDATE peer_inbox_requests SET state='expired' WHERE request_id=?", ids)
        return len(ids)

    def inbox_request_exists(self, request_id):
        return self.db.execute('SELECT 1 FROM peer_inbox_requests WHERE request_id=?', (request_id,)).fetchone()

    def inbox_recent_count(self, after):
        return self.db.execute('SELECT COUNT(*) FROM peer_inbox_requests WHERE created_at>?', (after,)).fetchone()[0]

    def inbox_load(self, request_id, now):
        from duplum import peer_inbox
        return self.db.execute(peer_inbox._SELECT + ',p.text,p.answer' + peer_inbox._JOIN + ' WHERE r.request_id=?', (now, request_id)).fetchone()

    def inbox_shared_client_exists(self, request_id):
        return self.db.execute('SELECT 1 FROM shared_bridge_requests WHERE client_id=?', (request_id,)).fetchone()

    def inbox_history_count(self):
        return self.db.execute('SELECT COUNT(*) FROM peer_inbox_requests').fetchone()[0]

    def inbox_open_count(self, inbox_id, now):
        return self.db.execute('''SELECT COUNT(*) FROM peer_inbox_requests
                    WHERE inbox_id=? AND expires_at>? AND state IN ('queued','claimed')''', (inbox_id, now)).fetchone()[0]

    def inbox_target_count(self, inbox_id, after):
        return self.db.execute('SELECT COUNT(*) FROM peer_inbox_requests WHERE inbox_id=? AND created_at>?', (inbox_id, after)).fetchone()[0]

    def inbox_insert_request(self, request_id, inbox_id, revision, payload_hash, credential_id, now, expires_at):
        return self.db.execute('''INSERT INTO peer_inbox_requests VALUES (?,?,?,?,?,?,?,'queued',NULL,NULL,NULL)''',
                        (request_id, inbox_id, revision, payload_hash, credential_id, now, expires_at))

    def inbox_insert_payload(self, request_id, expires_at, text, preview, sender):
        return self.db.execute('INSERT INTO peer_inbox_payloads VALUES (?,?,?,?,?,NULL)',
                        (request_id, expires_at, text, preview, sender))

    def inbox_claim_update(self, claimed_at, claim_hash, request_id):
        return self.db.execute("UPDATE peer_inbox_requests SET state='claimed',claimed_at=?,claim_hash=? WHERE request_id=?",
                                (claimed_at, claim_hash, request_id))

    def inbox_answer_payload(self, answer, request_id):
        return self.db.execute('UPDATE peer_inbox_payloads SET answer=? WHERE request_id=?', (answer, request_id))

    def inbox_reply_update(self, answer_hash, request_id):
        return self.db.execute("UPDATE peer_inbox_requests SET state='replied',answer_hash=? WHERE request_id=?", (answer_hash, request_id))

    def inbox_cursor(self, request_id):
        return self.db.execute('SELECT created_at,inbox_id,inbox_revision FROM peer_inbox_requests WHERE request_id=?',
                                    (request_id,)).fetchone()

    def inbox_page_rows(self, now, receiver_scope, cursor, prior, limit):
        from duplum import peer_inbox
        clauses, params = [], []
        if receiver_scope is not None:
            inbox_id, inbox_revision = receiver_scope
            clauses.extend(("r.state IN ('queued','claimed')", 'r.inbox_id=?', 'r.inbox_revision=?', 'r.expires_at>?'))
            params.extend((inbox_id, inbox_revision, now))
        if cursor is not None:
            clauses.append('(r.created_at < ? OR (r.created_at=? AND r.request_id<?))')
            params.extend((prior[0], prior[0], cursor))
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        return self.db.execute(peer_inbox._SELECT + peer_inbox._JOIN + where + ' ORDER BY r.created_at DESC,r.request_id DESC LIMIT ?',
                               (now, *params, limit)).fetchall()
