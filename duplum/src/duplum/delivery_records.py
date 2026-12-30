"""Named delivery operations on the caller's existing connection and lock.

No opener or lock acquisition is introduced. Shared boundaries return the original
connection unchanged. An explicitly selected split Claude boundary owns its D writer;
schema statements and savepoints retain their caller-owned placement. Operations
borrow the caller's current serialization. Compatibility functions that only
receive a connection use a private borrowed view; they do not invent a lock.
Namespace keeps its existing lock region around its one indexed read.
"""

from contextlib import contextmanager

from duplum.host import RequestStorageError, REQUEST_LAYOUT_UNAVAILABLE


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

    def retention_delete_request(self, ident):
        return self.db.execute('DELETE FROM requests WHERE id=?', (ident,))

    def retention_shared_before(self, before):
        return self.db.execute('''SELECT transport_id FROM shared_bridge_requests
            WHERE created < ? AND (preview<>'' OR EXISTS (
                SELECT 1 FROM requests WHERE requests.id=shared_bridge_requests.transport_id)
                OR EXISTS (SELECT 1 FROM peer_execution AS e
                    WHERE e.request_id=shared_bridge_requests.transport_id AND e.execution='running'
                        AND e.capture<>'captured' AND e.agent GLOB 'x:*'))''', (before,))

    def retention_legacy_ids(self):
        """Only retained physical version1 bodies need their own-age check."""
        return self.db.execute('''SELECT r.transport_id FROM peer_requests AS r
            INNER JOIN requests AS q ON q.id=r.transport_id''')

    def retention_request_ids(self, ids):
        """Read physical D presence; an unavailable read never means absent."""
        ids = tuple(ids)
        present = set()
        for start in range(0, len(ids), 64):
            batch = ids[start:start + 64]
            query = 'SELECT id FROM requests WHERE id IN (' + ','.join('?' for _ in batch) + ')'
            present.update(row[0] for row in self.db.execute(query, batch))
        return frozenset(present)

    def retention_clear_shared_preview(self, ident, before):
        return self.db.execute("UPDATE shared_bridge_requests SET preview='' WHERE transport_id=? AND created < ? AND preview<>''",
                               (ident, before))

    def retention_codex_missing(self, before):
        return self.db.execute('''SELECT e.request_id,e.agent,e.created,e.evidence
            FROM peer_execution AS e INDEXED BY peer_execution_active_created
            WHERE e.execution='running' AND e.capture<>'captured' AND e.agent GLOB 'x:*' AND e.created < ?
                AND e.execution NOT IN ('completed','dropped','retired')
                AND NOT EXISTS (SELECT 1 FROM requests WHERE id=e.request_id)''', (before,))

    def retention_hold_codex(self, evidence, ident):
        return self.db.execute("UPDATE peer_execution SET execution='uncertain',capture='withheld',evidence=? WHERE request_id=?",
                               (evidence, ident))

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
        # A damaged payload row with no request_id is left where it is and takes no slot.
        ids = self.db.execute('''SELECT request_id FROM peer_inbox_payloads WHERE expires_at<=? AND request_id IS NOT NULL
                        ORDER BY expires_at,request_id LIMIT ?''', (now, limit)).fetchall()
        self.db.executemany('DELETE FROM peer_inbox_payloads WHERE request_id=?', ids)
        self.db.executemany("UPDATE peer_inbox_requests SET state='expired' WHERE request_id=?", ids)
        # An open entry past its expiry with no payload row left is expired too, by
        # rowid, under its own bound. An entry that still has a payload row is never
        # taken here, whatever that payload's expiry says.
        gone = self.db.execute('''UPDATE peer_inbox_requests SET state='expired' WHERE rowid IN (
            SELECT r.rowid FROM peer_inbox_requests r WHERE r.state IN ('queued','claimed') AND r.expires_at<=?
            AND NOT EXISTS (SELECT 1 FROM peer_inbox_payloads p WHERE p.request_id=r.request_id)
            ORDER BY r.expires_at,r.rowid LIMIT ?)''', (now, limit)).rowcount
        # Either part reaching the bound means more may remain: the caller's drain goes on.
        return max(len(ids), gone)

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

    def claude_connection_context(self, mode='shared'):
        """Shared borrows the exact context; explicit split owns one D writer."""
        if mode == 'shared':
            return self.db
        if mode != 'split':
            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
        return self._claude_split_context()

    @contextmanager
    def _claude_split_context(self):
        # Refuse before entering SQLite's context: an existing writer belongs
        # to another caller and this boundary must not commit or undo it.
        if self.db.in_transaction:
            raise RequestStorageError(REQUEST_LAYOUT_UNAVAILABLE)
        try:
            self.db.execute('BEGIN IMMEDIATE')
            yield self.db
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def claude_readiness_enrollment_ids(self):
        return self.db.execute('SELECT id FROM claude_mod_enrollments WHERE active=1')

    def claude_delete_expired_pairs(self, now):
        return self.db.execute('DELETE FROM claude_mod_pairs WHERE expires<=?', (now,))

    def claude_delete_expired_setup_codes(self, now):
        return self.db.execute('DELETE FROM claude_mod_setup_codes WHERE expires<=?', (now,))

    def claude_delete_expired_reservations(self, before):
        return self.db.execute('DELETE FROM claude_mod_reservations WHERE created<=?', (before,))

    def claude_set_receipt_only(self, receipt_only, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET receipt_only=? WHERE id=?', (receipt_only, enrollment_id))

    def claude_revoke_grants(self):
        return self.db.execute('UPDATE claude_mod_grants SET active=0')

    def claude_revoke_derived_enrollments(self):
        return self.db.execute('UPDATE claude_mod_enrollments SET active=0,generation=NULL,last_seen=0 WHERE grant_id IS NOT NULL')

    def claude_delete_setup_codes(self):
        return self.db.execute('DELETE FROM claude_mod_setup_codes')

    def claude_insert_grant(self, grant_id, token_hash, created, peer_receive):
        return self.db.execute('INSERT INTO claude_mod_grants (id,token_hash,created,active,peer_receive) VALUES (?,?,?,1,?)', (grant_id, token_hash, created, peer_receive))

    def claude_store_decision(self, agent, latest_seq, opted_out, opted_out_seq):
        return self.db.execute('INSERT OR REPLACE INTO claude_mod_decisions (agent,latest_seq,opted_out,opted_out_seq) VALUES (?,?,?,?)', (agent, latest_seq, opted_out, opted_out_seq))

    def claude_set_issued(self, issued):
        return self.db.execute('UPDATE claude_mod_decision_counter SET issued=? WHERE id=1', (issued,))

    def claude_set_decision_seq(self, decision_seq, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET decision_seq=? WHERE id=?', (decision_seq, enrollment_id))

    def claude_deactivate_agent(self, agent):
        return self.db.execute('UPDATE claude_mod_enrollments SET active=0,generation=NULL WHERE agent=?', (agent,))

    def claude_insert_manual_enrollment(self, enrollment_id, token_hash, agent, project, generation, last_seen, decision_seq):
        return self.db.execute('INSERT INTO claude_mod_enrollments (id,token_hash,agent,project,generation,last_seen,active,decision_seq) VALUES (?,?,?,?,?,?,1,?)', (enrollment_id, token_hash, agent, project, generation, last_seen, decision_seq))

    def claude_delete_pair(self, code_hash):
        return self.db.execute('DELETE FROM claude_mod_pairs WHERE code_hash=?', (code_hash,))

    def claude_expire_generation(self, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET generation=NULL WHERE id=?', (enrollment_id,))

    def claude_delete_agent_pairs(self, agent):
        return self.db.execute('DELETE FROM claude_mod_pairs WHERE agent=?', (agent,))

    def claude_insert_pair(self, code_hash, agent, project, expires, decision_seq):
        return self.db.execute('INSERT INTO claude_mod_pairs (code_hash,agent,project,expires,decision_seq) VALUES (?,?,?,?,?)', (code_hash, agent, project, expires, decision_seq))

    def claude_insert_setup_code(self, code_hash, expires, peer_receive):
        return self.db.execute('INSERT INTO claude_mod_setup_codes (code_hash,expires,peer_receive) VALUES (?,?,?)', (code_hash, expires, peer_receive))

    def claude_insert_reservation(self, command_id, seq, created):
        return self.db.execute('INSERT INTO claude_mod_reservations (command_id,seq,created) VALUES (?,?,?)', (command_id, seq, created))

    def claude_trim_reservations(self, limit):
        return self.db.execute('DELETE FROM claude_mod_reservations WHERE command_id IN (SELECT command_id FROM claude_mod_reservations ORDER BY created DESC, seq DESC LIMIT -1 OFFSET ?)', (limit,))

    def claude_clear_connection(self, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0 WHERE id=?', (enrollment_id,))

    def claude_deactivate_enrollment(self, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET active=0,generation=NULL WHERE id=?', (enrollment_id,))

    def claude_insert_derived_enrollment(self, enrollment_id, token_hash, agent, project, generation, last_seen, grant_id, client_id, connection_seq, peer_protocol, reply_notice_protocol, lifecycle_protocol, peer_envelope_limit, release_protocol):
        return self.db.execute('INSERT INTO claude_mod_enrollments\n                (id,token_hash,agent,project,generation,last_seen,active,grant_id,client_id,connection_seq,peer_protocol,reply_notice_protocol,lifecycle_protocol,peer_envelope_limit,release_protocol)\n                VALUES (?,?,?,?,?,?,1,?,?,?,?,?,?,?,?)', (enrollment_id, token_hash, agent, project, generation, last_seen, grant_id, client_id, connection_seq, peer_protocol, reply_notice_protocol, lifecycle_protocol, peer_envelope_limit, release_protocol))

    def claude_peer_target(self, request_id):
        return self.db.execute('SELECT target FROM shared_bridge_requests WHERE transport_id=?', (request_id,))

    def claude_expired_connections(self, before):
        return self.db.execute('SELECT id FROM claude_mod_enrollments WHERE generation IS NOT NULL AND last_seen<?', (before,))

    def claude_enrollment(self, enrollment_id):
        return self.db.execute('SELECT id,agent,project,generation,last_seen,active,grant_id,client_id,connection_seq,peer_protocol,reply_notice_protocol,lifecycle_protocol,peer_envelope_limit,receipt_only,decision_seq,release_protocol FROM claude_mod_enrollments WHERE id=?', (enrollment_id,))

    def claude_active_derived_ids(self):
        return self.db.execute('SELECT id FROM claude_mod_enrollments WHERE active=1 AND grant_id IS NOT NULL')

    def claude_setup_code(self, code_hash):
        return self.db.execute('SELECT expires,peer_receive FROM claude_mod_setup_codes WHERE code_hash=?', (code_hash,))

    def claude_decision(self, agent):
        return self.db.execute('SELECT latest_seq,opted_out,opted_out_seq FROM claude_mod_decisions WHERE agent=?', (agent,))

    def claude_active_agent_enrollments(self, agent):
        return self.db.execute('SELECT id FROM claude_mod_enrollments WHERE agent=? AND active=1', (agent,))

    def claude_agent_by_token(self, token_hash):
        return self.db.execute('SELECT agent FROM claude_mod_enrollments WHERE active=1 AND token_hash=?', (token_hash,))

    def claude_registration_grant(self, token_hash):
        return self.db.execute('SELECT id,token_hash FROM claude_mod_grants WHERE active=1 AND token_hash=?', (token_hash,))

    def claude_update_registration(self, generation, client_id, connection_seq, last_seen, peer_protocol, reply_notice_protocol, lifecycle_protocol, peer_envelope_limit, release_protocol, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET generation=?,client_id=?,connection_seq=?,last_seen=?,peer_protocol=?,reply_notice_protocol=?,lifecycle_protocol=?,peer_envelope_limit=?,release_protocol=? WHERE id=?', (generation, client_id, connection_seq, last_seen, peer_protocol, reply_notice_protocol, lifecycle_protocol, peer_envelope_limit, release_protocol, enrollment_id))

    def claude_enrollment_by_token(self, token_hash):
        return self.db.execute('SELECT id,token_hash FROM claude_mod_enrollments WHERE active=1 AND token_hash=?', (token_hash,))

    def claude_pair(self, code_hash):
        return self.db.execute('SELECT agent,project,expires,decision_seq FROM claude_mod_pairs WHERE code_hash=?', (code_hash,))

    def claude_main_enrollment_id(self, agent):
        return self.db.execute('SELECT id FROM main.claude_mod_enrollments WHERE agent=? AND active=1', (agent,))

    def claude_main_grant_active(self, grant_id):
        return self.db.execute('SELECT 1 FROM main.claude_mod_grants WHERE id=? AND active=1', (grant_id,))

    def claude_reconnect(self, generation, last_seen, decision_seq, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET generation=?,last_seen=?,decision_seq=? WHERE id=?', (generation, last_seen, decision_seq, enrollment_id))

    def claude_setup_presence(self):
        return self.db.execute('SELECT 1 FROM claude_mod_grants WHERE active=1 UNION ALL SELECT 1 FROM claude_mod_enrollments WHERE active=1 LIMIT 1')

    def claude_active_grant_receive(self):
        return self.db.execute('SELECT peer_receive FROM claude_mod_grants WHERE active=1')

    def claude_connected_derived_ids(self):
        return self.db.execute('SELECT id FROM claude_mod_enrollments WHERE active=1 AND grant_id IS NOT NULL AND generation IS NOT NULL')

    def claude_issued(self):
        return self.db.execute('SELECT issued FROM claude_mod_decision_counter WHERE id=1')

    def claude_command_reservation(self, command_id):
        return self.db.execute('SELECT seq FROM claude_mod_reservations WHERE command_id=?', (command_id,))

    def claude_grant_by_token(self, token_hash):
        return self.db.execute('SELECT id FROM claude_mod_grants WHERE active=1 AND token_hash=?', (token_hash,))

    def claude_set_project(self, project, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET project=? WHERE id=?', (project, enrollment_id))

    def claude_grant_peer_receive(self, grant_id):
        return self.db.execute('SELECT peer_receive FROM claude_mod_grants WHERE id=? AND active=1', (grant_id,))

    def claude_active_enrollment_count(self):
        return self.db.execute('SELECT COUNT(*) FROM claude_mod_enrollments WHERE active=1')

    def claude_derived_project(self, agent):
        return self.db.execute('SELECT project FROM claude_mod_enrollments WHERE agent=? AND active=1 AND grant_id IS NOT NULL', (agent,))

    def claude_pair_count(self):
        return self.db.execute('SELECT COUNT(*) FROM claude_mod_pairs')

    def claude_setup_code_count(self):
        return self.db.execute('SELECT COUNT(*) FROM claude_mod_setup_codes')

    def claude_any_active_grant(self):
        return self.db.execute('SELECT 1 FROM claude_mod_grants WHERE active=1 LIMIT 1')

    def claude_recent_connected(self, before):
        return self.db.execute('SELECT 1 FROM claude_mod_enrollments WHERE active=1 AND generation IS NOT NULL AND receipt_only=0 AND last_seen>?', (before,))

    def claude_grant_active(self, grant_id):
        return self.db.execute('SELECT 1 FROM claude_mod_grants WHERE id=? AND active=1', (grant_id,))

    _CLAUDE_ENROLLMENT_ADDITIONS = {('grant_id', 'TEXT'): 'ALTER TABLE claude_mod_enrollments ADD COLUMN grant_id TEXT',
     ('client_id', 'TEXT'): 'ALTER TABLE claude_mod_enrollments ADD COLUMN client_id TEXT',
     ('connection_seq', 'INTEGER'): 'ALTER TABLE claude_mod_enrollments ADD COLUMN connection_seq '
                                    'INTEGER',
     ('peer_protocol', 'INTEGER NOT NULL DEFAULT 0'): 'ALTER TABLE claude_mod_enrollments ADD COLUMN '
                                                      'peer_protocol INTEGER NOT NULL DEFAULT 0',
     ('reply_notice_protocol', 'INTEGER NOT NULL DEFAULT 0'): 'ALTER TABLE claude_mod_enrollments ADD '
                                                              'COLUMN reply_notice_protocol INTEGER '
                                                              'NOT NULL DEFAULT 0',
     ('lifecycle_protocol', 'INTEGER NOT NULL DEFAULT 0'): 'ALTER TABLE claude_mod_enrollments ADD '
                                                           'COLUMN lifecycle_protocol INTEGER NOT NULL '
                                                           'DEFAULT 0',
     ('peer_envelope_limit', 'INTEGER NOT NULL DEFAULT 4000'): 'ALTER TABLE claude_mod_enrollments ADD '
                                                               'COLUMN peer_envelope_limit INTEGER NOT '
                                                               'NULL DEFAULT 4000',
     ('release_protocol', 'INTEGER NOT NULL DEFAULT 0'): 'ALTER TABLE claude_mod_enrollments ADD '
                                                         'COLUMN release_protocol INTEGER NOT NULL '
                                                         'DEFAULT 0',
     ('receipt_only', 'INTEGER NOT NULL DEFAULT 0'): 'ALTER TABLE claude_mod_enrollments ADD COLUMN '
                                                     'receipt_only INTEGER NOT NULL DEFAULT 0',
     ('decision_seq', 'INTEGER NOT NULL DEFAULT 0'): 'ALTER TABLE claude_mod_enrollments ADD COLUMN '
                                                     'decision_seq INTEGER NOT NULL DEFAULT 0'}

    _CLAUDE_SETUP_COLUMN_READS = {'claude_mod_setup_codes': 'PRAGMA table_info(claude_mod_setup_codes)',
     'claude_mod_grants': 'PRAGMA table_info(claude_mod_grants)'}

    _CLAUDE_RECEIVE_ADDITIONS = {'claude_mod_setup_codes': 'ALTER TABLE claude_mod_setup_codes ADD COLUMN peer_receive INTEGER NOT '
                               'NULL DEFAULT 0',
     'claude_mod_grants': 'ALTER TABLE claude_mod_grants ADD COLUMN peer_receive INTEGER NOT NULL '
                          'DEFAULT 0'}

    def claude_create_pairs(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS claude_mod_pairs (\n            code_hash TEXT PRIMARY KEY, agent TEXT NOT NULL, project TEXT NOT NULL, expires REAL NOT NULL)')

    def claude_create_enrollments(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS claude_mod_enrollments (\n            id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, agent TEXT NOT NULL,\n            project TEXT NOT NULL, generation TEXT, last_seen REAL NOT NULL, active INTEGER NOT NULL)')

    def claude_create_agent_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS claude_mod_agents ON claude_mod_enrollments(agent,active)')

    def claude_create_active_agent_index(self):
        return self.db.execute('CREATE UNIQUE INDEX IF NOT EXISTS claude_mod_active_agent ON claude_mod_enrollments(agent) WHERE active=1')

    def claude_create_decisions(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS claude_mod_decisions (\n            agent TEXT PRIMARY KEY, latest_seq INTEGER NOT NULL, opted_out INTEGER NOT NULL,\n            opted_out_seq INTEGER NOT NULL, issued_seq INTEGER NOT NULL DEFAULT 0)')

    def claude_create_counter(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS claude_mod_decision_counter (\n            id INTEGER PRIMARY KEY CHECK (id = 1), issued INTEGER NOT NULL)')

    def claude_create_reservations(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS claude_mod_reservations (\n            command_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, created REAL NOT NULL)')

    def claude_create_reservation_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS claude_mod_reservations_created ON claude_mod_reservations(created)')

    def claude_create_setup_codes(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS claude_mod_setup_codes (\n            code_hash TEXT PRIMARY KEY, expires REAL NOT NULL)')

    def claude_create_grants(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS claude_mod_grants (\n            id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL, active INTEGER NOT NULL)')

    def claude_reset_connections(self):
        return self.db.execute('UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0')

    def claude_heartbeat(self, last_seen, enrollment_id):
        return self.db.execute('UPDATE claude_mod_enrollments SET last_seen=? WHERE id=?', (last_seen, enrollment_id))

    def claude_add_issued_column(self):
        return self.db.execute('ALTER TABLE claude_mod_decisions ADD COLUMN issued_seq INTEGER NOT NULL DEFAULT 0')

    def claude_add_pair_decision_column(self):
        return self.db.execute('ALTER TABLE claude_mod_pairs ADD COLUMN decision_seq INTEGER NOT NULL DEFAULT 0')

    def claude_insert_counter(self, issued):
        return self.db.execute('INSERT INTO claude_mod_decision_counter (id,issued) VALUES (1,?)', (issued,))

    def claude_enrollment_columns(self):
        return self.db.execute('PRAGMA table_info(claude_mod_enrollments)')

    def claude_add_enrollment_column(self, name, kind):
        return self.db.execute(self._CLAUDE_ENROLLMENT_ADDITIONS[(name, kind)])

    def claude_add_receive_column(self, table):
        return self.db.execute(self._CLAUDE_RECEIVE_ADDITIONS[table])

    def claude_pending_evidence(self, evidence, request_id):
        return self.db.execute('UPDATE peer_execution SET evidence=? WHERE request_id=?', (evidence, request_id))

    def claude_decision_columns(self):
        return self.db.execute('PRAGMA table_info(claude_mod_decisions)')

    def claude_pair_columns(self):
        return self.db.execute('PRAGMA table_info(claude_mod_pairs)')

    def claude_counter_present(self):
        return self.db.execute('SELECT 1 FROM claude_mod_decision_counter')

    def claude_setup_columns(self, table):
        return self.db.execute(self._CLAUDE_SETUP_COLUMN_READS[table])

    def claude_launch_receipt(self, request_id):
        return self.db.execute('SELECT launched FROM shared_bridge_requests WHERE transport_id=?', (request_id,))

    def claude_completion_receipt(self, event_id):
        return self.db.execute('SELECT request_id,fingerprint FROM peer_execution_events WHERE event_id=?', (event_id,))

    def claude_max_decision_seq(self):
        return self.db.execute('SELECT COALESCE(MAX(MAX(issued_seq,latest_seq)),0) FROM claude_mod_decisions')

    def claude_max_pair_decision_seq(self):
        return self.db.execute('SELECT COALESCE(MAX(decision_seq),0) FROM claude_mod_pairs')

    def claude_startup_commit(self):
        return self.db.commit()

    _PEER_SHARED_PAGES = ('SELECT client_id FROM shared_bridge_requests  ORDER BY created DESC,client_id DESC LIMIT 51', 'SELECT client_id FROM shared_bridge_requests WHERE (created < ? OR (created = ? AND client_id < ?)) ORDER BY created DESC,client_id DESC LIMIT 51')

    def peer_create_payloads(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS requests (id TEXT PRIMARY KEY, data TEXT NOT NULL)')

    def peer_create_principals(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_principals (\n        id TEXT PRIMARY KEY, label TEXT NOT NULL, runtime TEXT NOT NULL,\n        session TEXT NOT NULL, project TEXT NOT NULL, binding TEXT NOT NULL,\n        identity TEXT NOT NULL, secret TEXT NOT NULL, active INTEGER NOT NULL,\n        receive INTEGER NOT NULL, created REAL NOT NULL)')

    def peer_create_ledger(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_requests (\n        sender TEXT NOT NULL, client_id TEXT NOT NULL, target TEXT NOT NULL,\n        payload_hash TEXT NOT NULL, transport_id TEXT NOT NULL UNIQUE,\n        created REAL NOT NULL, launched REAL,\n        PRIMARY KEY(sender,client_id))')

    def peer_create_nonces(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_nonces (sender TEXT NOT NULL, nonce TEXT NOT NULL, created REAL NOT NULL, PRIMARY KEY(sender,nonce))')

    def peer_create_target_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS peer_requests_target ON peer_requests(target,created)')

    def peer_create_created_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS peer_requests_created ON peer_requests(created)')

    def peer_create_session_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS peer_principals_session ON peer_principals(session,runtime)')

    def shared_create_service(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS shared_bridge_service (\n        singleton INTEGER PRIMARY KEY CHECK(singleton=1), ledger_key TEXT NOT NULL,\n        policy TEXT NOT NULL, created REAL NOT NULL)')

    def shared_create_credentials(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS shared_bridge_credentials (\n        id TEXT PRIMARY KEY, secret TEXT NOT NULL, active INTEGER NOT NULL, created REAL NOT NULL)')

    def shared_create_ledger(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS shared_bridge_requests (\n        client_id TEXT PRIMARY KEY, target TEXT NOT NULL, target_snapshot TEXT NOT NULL,\n        payload_hash TEXT NOT NULL, transport_id TEXT NOT NULL UNIQUE,\n        credential_id TEXT NOT NULL, created REAL NOT NULL, launched REAL, preview TEXT NOT NULL)')

    def peer_create_reply_admissions(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_reply_admissions (request_id TEXT PRIMARY KEY,args_sha256 TEXT NOT NULL)')

    def shared_create_target_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS shared_bridge_requests_target ON shared_bridge_requests(target,created)')

    def shared_create_created_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS shared_bridge_requests_created ON shared_bridge_requests(created)')

    def shared_create_nonces(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS shared_bridge_nonces (\n        credential_id TEXT NOT NULL, nonce TEXT NOT NULL, created REAL NOT NULL,\n        PRIMARY KEY(credential_id,nonce))')

    def shared_insert_credential(self, credential_id, secret, created):
        return self.db.execute('INSERT INTO shared_bridge_credentials VALUES (?,?,1,?)', (credential_id, secret, created))

    def peer_begin(self):
        return self.db.execute('BEGIN IMMEDIATE')

    def peer_insert_principal(self, endpoint_id, label, runtime, session, project, binding, identity, secret, active, receive, created):
        return self.db.execute('INSERT INTO peer_principals VALUES (?,?,?,?,?,?,?,?,?,?,?)', (endpoint_id, label, runtime, session, project, binding, identity, secret, active, receive, created))

    def shared_insert_service(self, ledger_key, policy, created):
        return self.db.execute('INSERT INTO shared_bridge_service VALUES (1,?,?,?)', (ledger_key, policy, created))

    def shared_set_launched(self, launched, transport_id):
        return self.db.execute('UPDATE shared_bridge_requests SET launched=? WHERE transport_id=?', (launched, transport_id))

    def peer_principal(self, endpoint_id):
        return self.db.execute('SELECT * FROM peer_principals WHERE id=?', (endpoint_id,))

    def peer_revoke_endpoint(self, endpoint_id):
        return self.db.execute('UPDATE peer_principals SET active=0,receive=0 WHERE id=?', (endpoint_id,))

    def peer_expire_nonces(self, before):
        return self.db.execute('DELETE FROM peer_nonces WHERE created < ?', (before,))

    def peer_insert_admission(self, sender, client_id, target, payload_hash, transport_id, created):
        return self.db.execute('INSERT INTO peer_requests VALUES (?,?,?,?,?,?,NULL)', (sender, client_id, target, payload_hash, transport_id, created))

    def insert_delivery_request(self, request_id, payload):
        return self.db.execute('INSERT INTO requests VALUES (?,?)', (request_id, payload))

    def peer_set_launched(self, launched, transport_id):
        return self.db.execute('UPDATE peer_requests SET launched=? WHERE transport_id=?', (launched, transport_id))

    def update_delivery_request(self, payload, request_id):
        return self.db.execute('UPDATE requests SET data=? WHERE id=?', (payload, request_id))

    def shared_credential(self, credential_id):
        return self.db.execute('SELECT secret,active FROM shared_bridge_credentials WHERE id=?', (credential_id,))

    def shared_expire_nonces(self, before):
        return self.db.execute('DELETE FROM shared_bridge_nonces WHERE created < ?', (before,))

    def shared_insert_admission(self, request_id, target, snapshot, payload_hash, transport_id, credential_id, created, preview):
        return self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,NULL,?)', (request_id, target, snapshot, payload_hash, transport_id, credential_id, created, preview))

    def peer_active_session(self, session):
        return self.db.execute('SELECT 1 FROM peer_principals WHERE session=? AND active=1', (session,))

    def peer_set_receiving(self, receive, endpoint_id):
        return self.db.execute('UPDATE peer_principals SET receive=? WHERE id=?', (receive, endpoint_id))

    def peer_insert_nonce(self, sender, nonce, created):
        return self.db.execute('INSERT INTO peer_nonces VALUES (?,?,?)', (sender, nonce, created))

    def peer_request_result(self, sender, client_id):
        return self.db.execute('SELECT target,transport_id,created FROM peer_requests WHERE sender=? AND client_id=?', (sender, client_id))

    def shared_service_present(self):
        return self.db.execute('SELECT 1 FROM shared_bridge_service WHERE singleton=1')

    def shared_update_policy(self, policy):
        return self.db.execute('UPDATE shared_bridge_service SET policy=? WHERE singleton=1', (policy,))

    def shared_insert_nonce(self, credential_id, nonce, created):
        return self.db.execute('INSERT INTO shared_bridge_nonces VALUES (?,?,?)', (credential_id, nonce, created))

    def shared_request_hash(self, request_id):
        return self.db.execute('SELECT payload_hash FROM shared_bridge_requests WHERE client_id=?', (request_id,))

    def shared_request_result(self, request_id):
        return self.db.execute('SELECT target,target_snapshot,transport_id,created,preview FROM shared_bridge_requests WHERE client_id=?', (request_id,))

    def shared_request_page(self, params):
        return self.db.execute(self._PEER_SHARED_PAGES[bool(params)], params)

    def shared_mod_claim(self, transport_id):
        return self.db.execute('SELECT target,credential_id,launched,target_snapshot,created FROM shared_bridge_requests WHERE transport_id=?', (transport_id,))

    def peer_visible_ids(self, project, sender):
        return self.db.execute('SELECT id FROM peer_principals WHERE active=1 AND project=? AND id<>? ORDER BY label LIMIT 100', (project, sender))

    def peer_request_hash(self, sender, client_id):
        return self.db.execute('SELECT payload_hash FROM peer_requests WHERE sender=? AND client_id=?', (sender, client_id))

    def peer_recent_requests(self, after):
        return self.db.execute('SELECT p.sender,p.target,p.created,r.data,p.transport_id FROM peer_requests p LEFT JOIN requests r ON p.transport_id=r.id WHERE p.created>?', (after,))

    def peer_launch_endpoints(self, transport_id):
        return self.db.execute('SELECT sender,target FROM peer_requests WHERE transport_id=?', (transport_id,))

    def shared_service_policy(self):
        return self.db.execute('SELECT policy FROM shared_bridge_service WHERE singleton=1')

    def shared_capacity_request(self, transport_id, target):
        return self.db.execute('SELECT client_id,target_snapshot,created FROM shared_bridge_requests\n                                             WHERE transport_id=? AND target=?', (transport_id, target))

    def shared_request_created(self, request_id):
        return self.db.execute('SELECT created FROM shared_bridge_requests WHERE client_id=?', (request_id,))

    def shared_launch_credential(self, transport_id):
        return self.db.execute('SELECT credential_id FROM shared_bridge_requests WHERE transport_id=?', (transport_id,))

    def peer_principal_count(self):
        return self.db.execute('SELECT COUNT(*) FROM peer_principals')

    def peer_sent_ids(self, sender):
        return self.db.execute('SELECT client_id FROM peer_requests WHERE sender=? ORDER BY created DESC LIMIT 100', (sender,))

    def peer_nonce_count(self):
        return self.db.execute('SELECT COUNT(*) FROM peer_nonces')

    def peer_ledger_count(self):
        return self.db.execute('SELECT COUNT(*) FROM peer_requests')

    def shared_nonce_count(self):
        return self.db.execute('SELECT COUNT(*) FROM shared_bridge_nonces')

    def shared_ledger_count(self):
        return self.db.execute('SELECT COUNT(*) FROM shared_bridge_requests')

    def peer_transaction_active(self):
        return self.db.in_transaction

    def peer_commit(self):
        return self.db.commit()

    def peer_rollback(self):
        return self.db.rollback()

    def execution_create(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_execution (\n        request_id TEXT PRIMARY KEY, agent TEXT NOT NULL, created REAL NOT NULL,\n        execution TEXT NOT NULL, capture TEXT NOT NULL, evidence TEXT NOT NULL)')

    def execution_agent_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS peer_execution_agent ON peer_execution(agent,execution)')

    def execution_active_index(self):
        return self.db.execute("CREATE INDEX IF NOT EXISTS peer_execution_active_created ON peer_execution(created) WHERE execution NOT IN ('completed','dropped','retired')")

    def execution_events_create(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_execution_events (\n        event_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, kind TEXT NOT NULL,\n        reason TEXT NOT NULL, received REAL NOT NULL, occurred REAL,\n        before_state TEXT NOT NULL, after_state TEXT NOT NULL, fingerprint TEXT NOT NULL)')

    def execution_recent_releases(self):
        return self.db.execute("SELECT request_id,agent,evidence FROM peer_execution WHERE execution='retired' ORDER BY created DESC LIMIT 512")

    def execution_retire(self, evidence, request_id):
        return self.db.execute("UPDATE peer_execution SET execution='retired',capture='withheld',evidence=? WHERE request_id=?", (evidence, request_id))

    def execution_update_payload(self, payload, request_id, previous):
        return self.db.execute('UPDATE requests SET data=? WHERE id=? AND data IS NOT ?', (payload, request_id, previous))

    def execution_replace(self, params):
        return self.db.execute('INSERT OR REPLACE INTO peer_execution SELECT ?,?,?,?,?,?\n        WHERE NOT EXISTS (SELECT 1 FROM peer_execution\n            WHERE request_id=? AND agent=? AND created=? AND execution=? AND capture=? AND evidence=?)', params)

    def execution_prune_events(self, before):
        return self.db.execute('DELETE FROM peer_execution_events WHERE received<?', (before,))

    def execution_insert_event(self, event_id, request_id, kind, reason, received, occurred, before, after, fingerprint):
        return self.db.execute('INSERT OR IGNORE INTO peer_execution_events VALUES (?,?,?,?,?,?,?,?,?)', (event_id, request_id, kind, reason, received, occurred, before, after, fingerprint))

    def execution_trim_events(self, limit):
        return self.db.execute('DELETE FROM peer_execution_events WHERE event_id IN\n        (SELECT event_id FROM peer_execution_events ORDER BY received DESC LIMIT -1 OFFSET ?)', (limit,))

    def execution_drop_active_index(self):
        return self.db.execute('DROP INDEX peer_execution_active_created')

    def execution_active_index_definition(self):
        return self.db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name='peer_execution_active_created'")

    def execution_record(self, request_id):
        return self.db.execute('SELECT agent,created,execution,capture,evidence FROM peer_execution WHERE request_id=?', (request_id,))

    def execution_shared_identity(self, transport_id):
        return self.db.execute('SELECT target,created,launched FROM shared_bridge_requests WHERE transport_id=?', (transport_id,))

    def execution_legacy_identity(self, transport_id):
        return self.db.execute('SELECT transport_id FROM peer_requests WHERE transport_id=?', (transport_id,))

    def execution_payload(self, request_id):
        return self.db.execute('SELECT data FROM requests WHERE id=?', (request_id,))

    def execution_withhold(self, request_id):
        return self.db.execute("UPDATE peer_execution SET capture='withheld' WHERE request_id=?", (request_id,))

    def execution_blockers(self, agent):
        return self.db.execute("SELECT request_id,execution,created FROM peer_execution WHERE agent=? AND execution NOT IN ('completed','dropped','retired')", (agent,))

    def execution_first_blocker(self, agent):
        return self.db.execute("SELECT request_id,execution FROM peer_execution WHERE agent=? AND execution NOT IN ('completed','dropped','retired') ORDER BY created LIMIT 1", (agent,))

    def execution_retired_exists(self):
        return self.db.execute("SELECT 1 FROM peer_execution WHERE execution='retired' LIMIT 1")

    def execution_recent_open_count(self, after):
        return self.db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired') AND created>? LIMIT 4)", (after,))

    def execution_open_evidence(self):
        return self.db.execute("SELECT evidence FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired')")

    def execution_count(self):
        return self.db.execute('SELECT COUNT(*) FROM peer_execution')

    def reply_create_credentials(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_reply_hook_credentials (\n                id TEXT PRIMARY KEY,secret TEXT NOT NULL,active INTEGER NOT NULL,providers TEXT NOT NULL,created REAL NOT NULL)')

    def reply_create_nonces(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_reply_nonces (\n                credential_id TEXT NOT NULL,nonce TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(credential_id,nonce))')

    def reply_create_deliveries(self):
        return self.db.execute('CREATE TABLE IF NOT EXISTS peer_reply_deliveries (\n                request_id TEXT PRIMARY KEY,notice_id TEXT NOT NULL UNIQUE,state TEXT NOT NULL,\n                created REAL NOT NULL,checked REAL NOT NULL,data TEXT NOT NULL,pruned INTEGER NOT NULL DEFAULT 0)')

    def reply_create_live_index(self):
        return self.db.execute('CREATE INDEX IF NOT EXISTS peer_reply_live ON peer_reply_deliveries(state,checked,created)')

    def reply_update(self, state, payload, request_id):
        return self.db.execute('UPDATE peer_reply_deliveries SET state=?,data=? WHERE request_id=?', (state, payload, request_id))

    def reply_status_payloads(self):
        return self.db.execute("SELECT data FROM peer_reply_deliveries WHERE state IN ('dispatching','queued','unknown','failed') ORDER BY created DESC LIMIT 256")

    def reply_revoke_active_credentials(self):
        return self.db.execute('UPDATE peer_reply_hook_credentials SET active=0 WHERE active<>0')

    def reply_expire_nonces(self, before):
        return self.db.execute('DELETE FROM peer_reply_nonces WHERE created<?', (before,))

    def reply_revoke_credential(self, credential_id):
        return self.db.execute('UPDATE peer_reply_hook_credentials SET active=0 WHERE id=?', (credential_id,))

    def reply_active_credential_exists(self):
        return self.db.execute('SELECT 1 FROM peer_reply_hook_credentials WHERE active<>0 LIMIT 1')

    def reply_pending_payloads(self):
        return self.db.execute("SELECT data FROM peer_reply_deliveries WHERE state IN ('waiting_reply','pending')")

    def reply_dispatching_payloads(self):
        return self.db.execute("SELECT data FROM peer_reply_deliveries WHERE state='dispatching'")

    def reply_state_counts(self):
        return self.db.execute('SELECT state,COUNT(*) FROM peer_reply_deliveries GROUP BY state')

    def reply_payload(self, request_id):
        return self.db.execute('SELECT data FROM peer_reply_deliveries WHERE request_id=?', (request_id,))

    def reply_insert_nonce(self, credential_id, nonce, created):
        return self.db.execute('INSERT INTO peer_reply_nonces VALUES (?,?,?)', (credential_id, nonce, created))

    def reply_original_admission(self, request_id):
        return self.db.execute('SELECT r.target,r.target_snapshot,r.created,r.credential_id,a.args_sha256\n            FROM shared_bridge_requests r JOIN peer_reply_admissions a ON a.request_id=r.client_id WHERE r.client_id=?', (request_id,))

    def reply_notice_request(self, notice_id):
        return self.db.execute('SELECT request_id FROM peer_reply_deliveries WHERE notice_id=?', (notice_id,))

    def reply_mark_pruned(self, request_id):
        return self.db.execute('UPDATE peer_reply_deliveries SET pruned=1 WHERE request_id=?', (request_id,))

    def reply_nonce_count(self):
        return self.db.execute('SELECT COUNT(*) FROM peer_reply_nonces')

    def reply_expired_payloads(self, before):
        return self.db.execute('SELECT request_id,data FROM peer_reply_deliveries WHERE created<? AND pruned=0 LIMIT 32', (before,))

    def reply_tick_context(self):
        return self.db

    def reply_tick_rollback(self):
        return self.db.rollback()
