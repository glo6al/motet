"""Lifecycle and notice statements keep their original storage contract."""
import json
import sqlite3
import unittest
from unittest.mock import patch
import uuid

from duplum import delivery_records, joint_records, peer_bridge, peer_lifecycle as life

STATEMENTS = (
('execution_create', (), 'CREATE TABLE IF NOT EXISTS peer_execution (\n        request_id TEXT PRIMARY KEY, agent TEXT NOT NULL, created REAL NOT NULL,\n        execution TEXT NOT NULL, capture TEXT NOT NULL, evidence TEXT NOT NULL)', None),
('execution_agent_index', (), 'CREATE INDEX IF NOT EXISTS peer_execution_agent ON peer_execution(agent,execution)', None),
('execution_active_index', (), "CREATE INDEX IF NOT EXISTS peer_execution_active_created ON peer_execution(created) WHERE execution NOT IN ('completed','dropped','retired')", None),
('execution_events_create', (), 'CREATE TABLE IF NOT EXISTS peer_execution_events (\n        event_id TEXT PRIMARY KEY, request_id TEXT NOT NULL, kind TEXT NOT NULL,\n        reason TEXT NOT NULL, received REAL NOT NULL, occurred REAL,\n        before_state TEXT NOT NULL, after_state TEXT NOT NULL, fingerprint TEXT NOT NULL)', None),
('execution_recent_releases', (), "SELECT request_id,agent,evidence FROM peer_execution WHERE execution='retired' ORDER BY created DESC LIMIT 512", None),
('execution_retire', (b'opaque\x00-\x01', b'opaque\x00-\x02'), "UPDATE peer_execution SET execution='retired',capture='withheld',evidence=? WHERE request_id=?", (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('execution_update_payload', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03'), 'UPDATE requests SET data=? WHERE id=? AND data IS NOT ?', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03')),
('execution_replace', ((b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08', b'opaque\x00-\t', b'opaque\x00-\n', b'opaque\x00-\x0b', b'opaque\x00-\x0c'),), 'INSERT OR REPLACE INTO peer_execution SELECT ?,?,?,?,?,?\n        WHERE NOT EXISTS (SELECT 1 FROM peer_execution\n            WHERE request_id=? AND agent=? AND created=? AND execution=? AND capture=? AND evidence=?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08', b'opaque\x00-\t', b'opaque\x00-\n', b'opaque\x00-\x0b', b'opaque\x00-\x0c')),
('execution_prune_events', (b'opaque\x00-\x01',), 'DELETE FROM peer_execution_events WHERE received<?', (b'opaque\x00-\x01',)),
('execution_insert_event', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08', b'opaque\x00-\t'), 'INSERT OR IGNORE INTO peer_execution_events VALUES (?,?,?,?,?,?,?,?,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03', b'opaque\x00-\x04', b'opaque\x00-\x05', b'opaque\x00-\x06', b'opaque\x00-\x07', b'opaque\x00-\x08', b'opaque\x00-\t')),
('execution_trim_events', (b'opaque\x00-\x01',), 'DELETE FROM peer_execution_events WHERE event_id IN\n        (SELECT event_id FROM peer_execution_events ORDER BY received DESC LIMIT -1 OFFSET ?)', (b'opaque\x00-\x01',)),
('execution_drop_active_index', (), 'DROP INDEX peer_execution_active_created', None),
('execution_active_index_definition', (), "SELECT sql FROM sqlite_master WHERE type='index' AND name='peer_execution_active_created'", None),
('execution_record', (b'opaque\x00-\x01',), 'SELECT agent,created,execution,capture,evidence FROM peer_execution WHERE request_id=?', (b'opaque\x00-\x01',)),
('execution_shared_identity', (b'opaque\x00-\x01',), 'SELECT target,created,launched FROM shared_bridge_requests WHERE transport_id=?', (b'opaque\x00-\x01',)),
('execution_legacy_identity', (b'opaque\x00-\x01',), 'SELECT transport_id FROM peer_requests WHERE transport_id=?', (b'opaque\x00-\x01',)),
('execution_payload', (b'opaque\x00-\x01',), 'SELECT data FROM requests WHERE id=?', (b'opaque\x00-\x01',)),
('execution_withhold', (b'opaque\x00-\x01',), "UPDATE peer_execution SET capture='withheld' WHERE request_id=?", (b'opaque\x00-\x01',)),
('execution_blockers', (b'opaque\x00-\x01',), "SELECT request_id,execution,created FROM peer_execution WHERE agent=? AND execution NOT IN ('completed','dropped','retired')", (b'opaque\x00-\x01',)),
('execution_first_blocker', (b'opaque\x00-\x01',), "SELECT request_id,execution FROM peer_execution WHERE agent=? AND execution NOT IN ('completed','dropped','retired') ORDER BY created LIMIT 1", (b'opaque\x00-\x01',)),
('execution_retired_exists', (), "SELECT 1 FROM peer_execution WHERE execution='retired' LIMIT 1", None),
('execution_recent_open_count', (b'opaque\x00-\x01',), "SELECT COUNT(*) FROM (SELECT 1 FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired') AND created>? LIMIT 4)", (b'opaque\x00-\x01',)),
('execution_open_evidence', (), "SELECT evidence FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired')", None),
('execution_count', (), 'SELECT COUNT(*) FROM peer_execution', None),
('reply_create_credentials', (), 'CREATE TABLE IF NOT EXISTS peer_reply_hook_credentials (\n                id TEXT PRIMARY KEY,secret TEXT NOT NULL,active INTEGER NOT NULL,providers TEXT NOT NULL,created REAL NOT NULL)', None),
('reply_create_nonces', (), 'CREATE TABLE IF NOT EXISTS peer_reply_nonces (\n                credential_id TEXT NOT NULL,nonce TEXT NOT NULL,created REAL NOT NULL,PRIMARY KEY(credential_id,nonce))', None),
('reply_create_deliveries', (), 'CREATE TABLE IF NOT EXISTS peer_reply_deliveries (\n                request_id TEXT PRIMARY KEY,notice_id TEXT NOT NULL UNIQUE,state TEXT NOT NULL,\n                created REAL NOT NULL,checked REAL NOT NULL,data TEXT NOT NULL,pruned INTEGER NOT NULL DEFAULT 0)', None),
('reply_create_live_index', (), 'CREATE INDEX IF NOT EXISTS peer_reply_live ON peer_reply_deliveries(state,checked,created)', None),
('reply_update', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03'), 'UPDATE peer_reply_deliveries SET state=?,data=? WHERE request_id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03')),
('reply_status_payloads', (), "SELECT data FROM peer_reply_deliveries WHERE state IN ('dispatching','queued','unknown','failed') ORDER BY created DESC LIMIT 256", None),
('reply_revoke_active_credentials', (), 'UPDATE peer_reply_hook_credentials SET active=0 WHERE active<>0', None),
('reply_expire_nonces', (b'opaque\x00-\x01',), 'DELETE FROM peer_reply_nonces WHERE created<?', (b'opaque\x00-\x01',)),
('reply_revoke_credential', (b'opaque\x00-\x01',), 'UPDATE peer_reply_hook_credentials SET active=0 WHERE id=?', (b'opaque\x00-\x01',)),
('reply_active_credential_exists', (), 'SELECT 1 FROM peer_reply_hook_credentials WHERE active<>0 LIMIT 1', None),
('reply_pending_payloads', (), "SELECT data FROM peer_reply_deliveries WHERE state IN ('waiting_reply','pending')", None),
('reply_dispatching_payloads', (), "SELECT data FROM peer_reply_deliveries WHERE state='dispatching'", None),
('reply_state_counts', (), 'SELECT state,COUNT(*) FROM peer_reply_deliveries GROUP BY state', None),
('reply_payload', (b'opaque\x00-\x01',), 'SELECT data FROM peer_reply_deliveries WHERE request_id=?', (b'opaque\x00-\x01',)),
('reply_insert_nonce', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03'), 'INSERT INTO peer_reply_nonces VALUES (?,?,?)', (b'opaque\x00-\x01', b'opaque\x00-\x02', b'opaque\x00-\x03')),
('reply_original_admission', (b'opaque\x00-\x01',), 'SELECT r.target,r.target_snapshot,r.created,r.credential_id,a.args_sha256\n            FROM shared_bridge_requests r JOIN peer_reply_admissions a ON a.request_id=r.client_id WHERE r.client_id=?', (b'opaque\x00-\x01',)),
('reply_notice_request', (b'opaque\x00-\x01',), 'SELECT request_id FROM peer_reply_deliveries WHERE notice_id=?', (b'opaque\x00-\x01',)),
('reply_mark_pruned', (b'opaque\x00-\x01',), 'UPDATE peer_reply_deliveries SET pruned=1 WHERE request_id=?', (b'opaque\x00-\x01',)),
('reply_nonce_count', (), 'SELECT COUNT(*) FROM peer_reply_nonces', None),
('reply_expired_payloads', (b'opaque\x00-\x01',), 'SELECT request_id,data FROM peer_reply_deliveries WHERE created<? AND pruned=0 LIMIT 32', (b'opaque\x00-\x01',)),
)


class StatementCases(unittest.TestCase):
    def test_every_lifecycle_and_notice_statement_keeps_sql_bindings_and_raw_cursor(self):
        calls,cursor = [],object()
        class Database:
            def execute(self,*args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('The caller owns commit.')
            def rollback(self):
                raise AssertionError('The caller owns rollback.')
        view = delivery_records.DeliveryRecords._borrowed(Database())
        for name,values,sql,params in STATEMENTS:
            with self.subTest(operation=name):
                calls.clear()
                self.assertIs(getattr(view,name)(*values),cursor)
                self.assertEqual(calls,[(sql,) if params is None else (sql,params)])

    def test_every_lifecycle_and_notice_statement_preserves_the_database_error(self):
        failure = sqlite3.OperationalError('Fictional storage failure.')
        class Database:
            def execute(self,*args):
                raise failure
        view = delivery_records.DeliveryRecords._borrowed(Database())
        for name,values,sql,params in STATEMENTS:
            with self.subTest(operation=name):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(view,name)(*values)
                self.assertIs(caught.exception,failure)

    def test_joint_protocol_scan_keeps_its_raw_cursor_error_and_no_transaction_work(self):
        cursor,calls = object(),[]
        class Database:
            def execute(self,*args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('No commit during a joint read.')
            def rollback(self):
                raise AssertionError('No rollback during a joint read.')
        view = joint_records.JointRecords(Database())
        self.assertIs(view.lifecycle_protocol_payloads(),cursor)
        self.assertEqual(calls,[('SELECT data FROM requests',)])
        failure = sqlite3.OperationalError('Fictional joint read failure.')
        with patch.object(Database,'execute',side_effect=failure):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                view.lifecycle_protocol_payloads()
        self.assertIs(caught.exception,failure)


class LifecycleCases(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.db.commit()
        self.now = 1_700_000_000.25
        clock = patch.object(life.time,'time',return_value=self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.tid,self.agent = str(uuid.uuid4()),'x:'+str(uuid.uuid4())
        self.created = self.now-10

    def admitted(self,launched=True):
        row = dict(request_id=self.tid,agent=self.agent,created=self.created,launched=launched,
                   state='queued' if launched else 'sending',origin='peer',runtime='codex',bridge_version=2,
                   question='Fictional request.',envelope='Fictional envelope.',reply='',error='')
        with self.db:
            self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                (str(uuid.uuid4()),self.agent,'{}','a'*64,self.tid,str(uuid.uuid4()),self.created,
                 self.created+1 if launched else None,'Fictional preview.'))
            self.db.execute('INSERT INTO requests VALUES (?,?)',(self.tid,json.dumps(row)))
            life.reconcile(self.db,row)
        return row

    def test_reconcile_is_idempotent_and_keeps_its_conditional_update_in_the_callers_transaction(self):
        row = self.admitted()
        initial = life.get(self.db,self.tid)
        changes = self.db.total_changes
        life.reconcile(self.db,row)
        self.assertEqual(self.db.total_changes,changes)
        self.assertEqual(life.get(self.db,self.tid),initial)
        self.assertEqual(initial['execution'],'submitted')
        self.db.rollback()
        self.db.execute('BEGIN')
        life.reconcile(self.db,dict(row,state='awaiting_reply',bound_turn='fictional-turn'))
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(life.get(self.db,self.tid)['execution'],'running')
        self.db.rollback()
        self.assertEqual(life.get(self.db,self.tid),initial)

    def test_real_retirement_releases_capacity_and_a_late_save_cannot_restore_the_reply(self):
        row = self.admitted()
        with self.db:
            result = life.retire(self.db,self.tid,life.RETIRE_REASON,expected_agent=self.agent)
        self.assertEqual((result['execution'],result['capture']),('retired','withheld'))
        self.assertEqual(life.blockers(self.db,self.agent),[])
        self.assertIsNone(life.capacity_error(self.db,self.agent,self.now,900))
        self.assertFalse(life.downgrade_ready(self.db))
        with self.db:
            late = dict(row,state='answered',settled=True,execution_outcome='completed',bound_turn='fictional-turn',reply='Fictional late reply.')
            self.db.execute('UPDATE requests SET data=? WHERE id=?',(json.dumps(late),self.tid))
            life.reconcile(self.db,late)
        saved = json.loads(self.db.execute('SELECT data FROM requests WHERE id=?',(self.tid,)).fetchone()[0])
        self.assertEqual((saved['state'],saved['reply']),('unknown',''))
        self.assertTrue(saved['tracking_stopped'])
        self.assertEqual(life.get(self.db,self.tid),result)
        self.assertEqual(life.recent_releases(self.db,self.now)[0]['transport_id'],self.tid)
        with self.db:
            self.assertEqual(life.retire(self.db,self.tid,life.RETIRE_REASON),result)

    def test_event_retention_boundary_duplicate_and_bounded_order_are_unchanged(self):
        self.db.execute('INSERT INTO peer_execution_events VALUES (?,?,?,?,?,?,?,?,?)',
            ('old',self.tid,'kind','reason',self.now-life.EVENT_RETENTION-.25,None,'before','after',''))
        self.db.execute('INSERT INTO peer_execution_events VALUES (?,?,?,?,?,?,?,?,?)',
            ('equal',self.tid,'kind','reason',self.now-life.EVENT_RETENTION,None,'before','after',''))
        life.record_event(self.db,self.tid,'kind','reason','before','after',event_id='fresh')
        self.assertEqual({row[0] for row in self.db.execute('SELECT event_id FROM peer_execution_events')},{'equal','fresh'})
        changes = self.db.total_changes
        life.record_event(self.db,self.tid,'kind','reason','before','after',event_id='fresh')
        self.assertEqual(self.db.total_changes,changes)
        with patch.object(life,'MAX_EVENTS',2),patch.object(life.time,'time',side_effect=[self.now+1,self.now+2]):
            life.record_event(self.db,self.tid,'kind','reason','before','after',event_id='later')
            life.record_event(self.db,self.tid,'kind','reason','before','after',event_id='latest')
        self.assertEqual({row[0] for row in self.db.execute('SELECT event_id FROM peer_execution_events')},{'later','latest'})

    def test_schema_replaces_only_the_older_active_index_and_keeps_the_new_definition(self):
        self.db.execute('DROP INDEX peer_execution_active_created')
        self.db.execute("CREATE INDEX peer_execution_active_created ON peer_execution(created) WHERE execution NOT IN ('completed','dropped')")
        life.schema(self.db)
        definition = self.db.execute("SELECT sql FROM sqlite_master WHERE name='peer_execution_active_created'").fetchone()[0]
        self.assertIn("'retired'",definition)
        statements = []
        self.db.set_trace_callback(statements.append)
        life.schema(self.db)
        self.db.set_trace_callback(None)
        self.assertFalse(any(sql.startswith('DROP INDEX') for sql in statements))

    def test_downgrade_scan_still_includes_host_only_rows_without_delivery_admission(self):
        owner = dict(request_id='fictional-owner-row',origin='owner',lifecycle_protocol=2,launched=True,settled=False)
        self.db.execute('INSERT INTO requests VALUES (?,?)',(owner['request_id'],json.dumps(owner)))
        self.assertFalse(life.downgrade_ready(self.db))
        self.assertEqual(life.metadata(self.db),{})
        owner['settled'] = True
        self.db.execute('UPDATE requests SET data=? WHERE id=?',(json.dumps(owner),owner['request_id']))
        self.assertTrue(life.downgrade_ready(self.db))

    def test_migration_keeps_the_host_read_permission_callback_before_any_payload_read(self):
        self.admitted(launched=False)
        raw = self.db.execute('SELECT data FROM requests WHERE id=?',(self.tid,)).fetchone()[0]
        seen = []
        with patch.object(delivery_records.DeliveryRecords,'execution_payload',side_effect=AssertionError('Forbidden payload read.')):
            life.migrate(self.db,peer_payload_readable=lambda ident:seen.append(ident) or False)
        self.assertEqual(seen,[self.tid])
        self.assertEqual(self.db.execute('SELECT data FROM requests WHERE id=?',(self.tid,)).fetchone()[0],raw)

    def test_old_metadata_and_get_replacements_still_reach_the_lifecycle_caller(self):
        self.admitted()
        seen = []
        original = life.get
        def read(db,ident):
            seen.append(ident)
            return original(db,ident)
        with patch.object(life,'get',read):
            self.assertFalse(life.is_terminal(self.db,self.tid))
        self.assertEqual(seen,[self.tid])
        with patch.object(life,'metadata',return_value={}) as metadata:
            life.migrate(self.db)
        metadata.assert_called_once_with(self.db)


if __name__ == '__main__':
    unittest.main()
