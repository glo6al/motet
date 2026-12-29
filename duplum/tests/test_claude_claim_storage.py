"""Startup, claim and receipt storage on disposable in-memory records."""
import importlib.util
from contextlib import nullcontext
import json
import os
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import claude_delivery as adapter
from duplum import delivery_records, peer_bridge, peer_lifecycle


def _sibling(stem):
    spec = importlib.util.spec_from_file_location('_claim_storage_' + stem, Path(__file__).with_name(stem + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fixtures = _sibling('test_claude_delivery')
Requests, Attachments = fixtures.Requests, fixtures.Attachments

# Original statements at this boundary, including the finite migration loop values.
STATEMENTS = (
('claude_create_pairs', (), 'CREATE TABLE IF NOT EXISTS claude_mod_pairs (\n            code_hash TEXT PRIMARY KEY, agent TEXT NOT NULL, project TEXT NOT NULL, expires REAL NOT NULL)', None),
('claude_create_enrollments', (), 'CREATE TABLE IF NOT EXISTS claude_mod_enrollments (\n            id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, agent TEXT NOT NULL,\n            project TEXT NOT NULL, generation TEXT, last_seen REAL NOT NULL, active INTEGER NOT NULL)', None),
('claude_create_agent_index', (), 'CREATE INDEX IF NOT EXISTS claude_mod_agents ON claude_mod_enrollments(agent,active)', None),
('claude_create_active_agent_index', (), 'CREATE UNIQUE INDEX IF NOT EXISTS claude_mod_active_agent ON claude_mod_enrollments(agent) WHERE active=1', None),
('claude_create_decisions', (), 'CREATE TABLE IF NOT EXISTS claude_mod_decisions (\n            agent TEXT PRIMARY KEY, latest_seq INTEGER NOT NULL, opted_out INTEGER NOT NULL,\n            opted_out_seq INTEGER NOT NULL, issued_seq INTEGER NOT NULL DEFAULT 0)', None),
('claude_create_counter', (), 'CREATE TABLE IF NOT EXISTS claude_mod_decision_counter (\n            id INTEGER PRIMARY KEY CHECK (id = 1), issued INTEGER NOT NULL)', None),
('claude_create_reservations', (), 'CREATE TABLE IF NOT EXISTS claude_mod_reservations (\n            command_id TEXT PRIMARY KEY, seq INTEGER NOT NULL, created REAL NOT NULL)', None),
('claude_create_reservation_index', (), 'CREATE INDEX IF NOT EXISTS claude_mod_reservations_created ON claude_mod_reservations(created)', None),
('claude_create_setup_codes', (), 'CREATE TABLE IF NOT EXISTS claude_mod_setup_codes (\n            code_hash TEXT PRIMARY KEY, expires REAL NOT NULL)', None),
('claude_create_grants', (), 'CREATE TABLE IF NOT EXISTS claude_mod_grants (\n            id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, created REAL NOT NULL, active INTEGER NOT NULL)', None),
('claude_reset_connections', (), 'UPDATE claude_mod_enrollments SET generation=NULL,last_seen=0', None),
('claude_heartbeat', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'UPDATE claude_mod_enrollments SET last_seen=? WHERE id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('claude_add_issued_column', (), 'ALTER TABLE claude_mod_decisions ADD COLUMN issued_seq INTEGER NOT NULL DEFAULT 0', None),
('claude_add_pair_decision_column', (), 'ALTER TABLE claude_mod_pairs ADD COLUMN decision_seq INTEGER NOT NULL DEFAULT 0', None),
('claude_insert_counter', (b'opaque\x00-\x01',), 'INSERT INTO claude_mod_decision_counter (id,issued) VALUES (1,?)', (b'opaque\x00-\x01',)),
('claude_enrollment_columns', (), 'PRAGMA table_info(claude_mod_enrollments)', None),
('claude_add_enrollment_column', ('grant_id', 'TEXT'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN grant_id TEXT', None),
('claude_add_enrollment_column', ('client_id', 'TEXT'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN client_id TEXT', None),
('claude_add_enrollment_column', ('connection_seq', 'INTEGER'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN connection_seq INTEGER', None),
('claude_add_enrollment_column', ('peer_protocol', 'INTEGER NOT NULL DEFAULT 0'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN peer_protocol INTEGER NOT NULL DEFAULT 0', None),
('claude_add_enrollment_column', ('reply_notice_protocol', 'INTEGER NOT NULL DEFAULT 0'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN reply_notice_protocol INTEGER NOT NULL DEFAULT 0', None),
('claude_add_enrollment_column', ('lifecycle_protocol', 'INTEGER NOT NULL DEFAULT 0'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN lifecycle_protocol INTEGER NOT NULL DEFAULT 0', None),
('claude_add_enrollment_column', ('peer_envelope_limit', 'INTEGER NOT NULL DEFAULT 4000'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN peer_envelope_limit INTEGER NOT NULL DEFAULT 4000', None),
('claude_add_enrollment_column', ('release_protocol', 'INTEGER NOT NULL DEFAULT 0'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN release_protocol INTEGER NOT NULL DEFAULT 0', None),
('claude_add_enrollment_column', ('receipt_only', 'INTEGER NOT NULL DEFAULT 0'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN receipt_only INTEGER NOT NULL DEFAULT 0', None),
('claude_add_enrollment_column', ('decision_seq', 'INTEGER NOT NULL DEFAULT 0'), 'ALTER TABLE claude_mod_enrollments ADD COLUMN decision_seq INTEGER NOT NULL DEFAULT 0', None),
('claude_add_receive_column', ('claude_mod_setup_codes',), 'ALTER TABLE claude_mod_setup_codes ADD COLUMN peer_receive INTEGER NOT NULL DEFAULT 0', None),
('claude_add_receive_column', ('claude_mod_grants',), 'ALTER TABLE claude_mod_grants ADD COLUMN peer_receive INTEGER NOT NULL DEFAULT 0', None),
('claude_pending_evidence', (b'opaque\x00-\x01', b'opaque\x00-\x02'), 'UPDATE peer_execution SET evidence=? WHERE request_id=?', (b'opaque\x00-\x01', b'opaque\x00-\x02')),
('claude_decision_columns', (), 'PRAGMA table_info(claude_mod_decisions)', None),
('claude_pair_columns', (), 'PRAGMA table_info(claude_mod_pairs)', None),
('claude_counter_present', (), 'SELECT 1 FROM claude_mod_decision_counter', None),
('claude_setup_columns', ('claude_mod_setup_codes',), 'PRAGMA table_info(claude_mod_setup_codes)', None),
('claude_setup_columns', ('claude_mod_grants',), 'PRAGMA table_info(claude_mod_grants)', None),
('claude_launch_receipt', (b'opaque\x00-\x01',), 'SELECT launched FROM shared_bridge_requests WHERE transport_id=?', (b'opaque\x00-\x01',)),
('claude_completion_receipt', (b'opaque\x00-\x01',), 'SELECT request_id,fingerprint FROM peer_execution_events WHERE event_id=?', (b'opaque\x00-\x01',)),
('claude_max_decision_seq', (), 'SELECT COALESCE(MAX(MAX(issued_seq,latest_seq)),0) FROM claude_mod_decisions', None),
('claude_max_pair_decision_seq', (), 'SELECT COALESCE(MAX(decision_seq),0) FROM claude_mod_pairs', None),
)


class StatementCases(unittest.TestCase):
    def test_named_statements_keep_exact_sql_bindings_and_raw_cursors(self):
        seen, cursor = [], object()
        class Connection:
            def execute(self, *args):
                seen.append(args)
                return cursor
            def commit(self):
                raise AssertionError('Only the final boundary commits.')
            def rollback(self):
                raise AssertionError('The caller owns rollback.')
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        for name, values, sql, bindings in STATEMENTS:
            with self.subTest(operation=name, values=values):
                seen.clear()
                self.assertIs(getattr(view, name)(*values), cursor)
                self.assertEqual(seen, [(sql,) if bindings is None else (sql, bindings)])

    def test_each_named_statement_preserves_the_database_error(self):
        failure = sqlite3.OperationalError('Fictional storage failure.')
        class Connection:
            def execute(self, *args):
                raise failure
            def commit(self):
                raise AssertionError('No commit on a statement failure.')
            def rollback(self):
                raise AssertionError('No rollback on a statement failure.')
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        for name, values, sql, bindings in STATEMENTS:
            with self.subTest(operation=name, values=values):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(view, name)(*values)
                self.assertIs(caught.exception, failure)

    def test_finite_migrations_refuse_other_names_kinds_and_tables_before_sql(self):
        calls = []
        class Connection:
            def execute(self, *args):
                calls.append(args)
        view = delivery_records.DeliveryRecords._borrowed(Connection())
        cases = (('claude_add_enrollment_column', ('fictional_column','TEXT')),
                 ('claude_add_enrollment_column', ('grant_id','INTEGER')),
                 ('claude_add_enrollment_column', ('grant_id; DROP TABLE requests','TEXT')),
                 ('claude_setup_columns', ('requests',)),
                 ('claude_setup_columns', ('claude_mod_grants) UNION SELECT data FROM requests',)),
                 ('claude_add_receive_column', ('requests',)),
                 ('claude_add_receive_column', ('claude_mod_grants ADD COLUMN other TEXT',)))
        for name, values in cases:
            with self.subTest(operation=name, values=values), self.assertRaises(KeyError):
                getattr(view, name)(*values)
        self.assertEqual(calls, [])

    def test_final_startup_boundary_only_calls_the_original_commit(self):
        value, calls = object(), []
        class Connection:
            def commit(self):
                calls.append('commit')
                return value
            def rollback(self):
                raise AssertionError('No automatic rollback.')
            def execute(self, *args):
                raise AssertionError('No transaction statement.')
        self.assertIs(delivery_records.DeliveryRecords._borrowed(Connection()).claude_startup_commit(), value)
        self.assertEqual(calls, ['commit'])
        failure = sqlite3.OperationalError('Fictional commit failure.')
        with patch.object(Connection, 'commit', side_effect=failure):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                delivery_records.DeliveryRecords._borrowed(Connection()).claude_startup_commit()
        self.assertIs(caught.exception, failure)

    def test_finite_migration_maps_have_exactly_the_original_literal_combinations(self):
        enrollment = {(values[0],values[1]):sql for name,values,sql,bindings in STATEMENTS
                      if name == 'claude_add_enrollment_column'}
        columns = {values[0]:sql for name,values,sql,bindings in STATEMENTS if name == 'claude_setup_columns'}
        additions = {values[0]:sql for name,values,sql,bindings in STATEMENTS if name == 'claude_add_receive_column'}
        self.assertEqual(delivery_records.DeliveryRecords._CLAUDE_ENROLLMENT_ADDITIONS, enrollment)
        self.assertEqual(delivery_records.DeliveryRecords._CLAUDE_SETUP_COLUMN_READS, columns)
        self.assertEqual(delivery_records.DeliveryRecords._CLAUDE_RECEIVE_ADDITIONS, additions)


class Connection(sqlite3.Connection):
    commit_failure = None
    def commit(self):
        if self.commit_failure is not None:
            raise self.commit_failure
        return super().commit()


class AdapterCases(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', factory=Connection)
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.db.commit()
        self.order = []
        self.requests = Requests(self.db, self.order)
        self.attachments = Attachments()
        self.host = SimpleNamespace(db=self.db, lock=threading.RLock(), requests=self.requests,
            attachments=self.attachments, worker_failed=False,
            owner_pin=SimpleNamespace(prepare=lambda row: True, check=lambda agent,revision: None),
            reservation=SimpleNamespace(reserved=lambda request_id: False, host_scope=nullcontext), _peer_progress_clock=None)
        self.mod = adapter.ClaudeMod(self.host)
        self.sid, self.eid, self.generation = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        self.agent = 'c:' + self.sid
        self.project = os.path.abspath('fictional-project')
        self.now = 1_700_000_000.25
        self.db.execute('INSERT INTO claude_mod_enrollments (id,token_hash,agent,project,generation,last_seen,active,lifecycle_protocol,release_protocol) VALUES (?,?,?,?,?,?,1,2,0)',
                        (self.eid,'fictional-token-hash',self.agent,self.project,self.generation,self.now))
        self.db.commit()
        self.entry = self.mod.get(self.eid)
        self.mod.bind_bridges(shared=None, peers=SimpleNamespace(owner_warning=lambda row: None), reply_delivery=None)
        self.clock = patch.object(adapter.time,'time',return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def owner(self, ident='owner-row', *, launched=False, state='sending', **extra):
        row = dict(request_id=ident, agent=self.agent, created=self.now-1, launched=launched, state=state,
            origin='owner', runtime='claude', transport=adapter.TRANSPORT, mod_enrollment=self.eid,
            mod_project=self.project, target_project=self.project, envelope='Fictional request.', reply='', error='')
        row.update(extra)
        self.requests.put(row)
        return row

    def event(self, row, kind, **extra):
        data = dict(generation=self.generation, native_id=self.sid, request_id=row['request_id'],
                    attempt_id=row['mod_attempt_id'], kind=kind)
        data.update(extra)
        with self.host.lock, self.db:
            return self.mod.event(self.entry,data)

    def claim(self, row):
        data = dict(generation=self.generation,native_id=self.sid,project=self.project,accept=True)
        item = dict(runtime='Claude',cwd=self.project)
        with self.host.lock,self.db:
            return self.mod.poll(self.entry,data,{self.agent:item},{})['claim']

    def test_startup_resets_connections_then_reconciles_saves_progress_and_commits_once(self):
        pending = self.owner('pending',launched=True,state='queued',mod_attempt_id=str(uuid.uuid4()))
        answered = self.owner('answered',launched=True,state='answered',reply='Fictional retained answer.')
        waiting = self.owner('waiting')
        self.db.commit()
        self.order.clear()
        real_reconcile, real_ensure = adapter.peer_lifecycle.reconcile, adapter.peer_progress.ensure
        real_commit = delivery_records.DeliveryRecords.claude_startup_commit
        real_reset = delivery_records.DeliveryRecords.claude_reset_connections
        def reset(view):
            self.order.append('reset')
            return real_reset(view)
        def reconcile(*args,**kwargs):
            self.order.append('reconcile')
            self.assertIsNone(self.db.execute('SELECT generation FROM claude_mod_enrollments WHERE id=?',
                                             (self.eid,)).fetchone()[0])
            self.assertFalse(kwargs['hold_observed'])
            return real_reconcile(*args,**kwargs)
        def ensure(*args,**kwargs):
            self.order.append('progress')
            return real_ensure(*args,**kwargs)
        def commit(view):
            self.order.append('commit')
            self.assertIs(view.db,self.db)
            self.assertTrue(self.db.in_transaction)
            self.assertIsNone(self.db.execute('SELECT generation FROM claude_mod_enrollments WHERE id=?',(self.eid,)).fetchone()[0])
            return real_commit(view)
        with patch.object(adapter.peer_lifecycle,'reconcile',reconcile), \
                patch.object(adapter.peer_progress,'ensure',ensure), \
                patch.object(delivery_records.DeliveryRecords,'claude_startup_commit',commit), \
                patch.object(delivery_records.DeliveryRecords,'claude_reset_connections',reset):
            self.mod = adapter.ClaudeMod(self.host)
        saved = {row['request_id']:row for row in self.requests.rows()}
        self.assertEqual(self.order,['reset','reconcile','put','progress','commit'])
        self.assertEqual(saved['pending']['state'],'unknown')
        self.assertEqual(saved['pending']['mod_attempt_id'],pending['mod_attempt_id'])
        self.assertEqual(saved['answered'],answered)
        self.assertEqual(saved['waiting'],waiting)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.mod.get(self.eid)['last_seen'],0)

    def test_startup_creates_indexes_in_order_after_all_enrollment_additions(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        peer_bridge.shared_schema(db)
        # These are the real original schemas; the adapter adds the later columns.
        view = delivery_records.DeliveryRecords._borrowed(db)
        view.claude_create_pairs()
        view.claude_create_enrollments()
        db.commit()
        trace = []
        db.set_trace_callback(trace.append)
        host = SimpleNamespace(**dict(vars(self.host), db=db, requests=Requests(db, [])))
        adapter.ClaudeMod(host)
        first = trace.index('CREATE INDEX IF NOT EXISTS claude_mod_agents ON claude_mod_enrollments(agent,active)')
        second = trace.index('CREATE UNIQUE INDEX IF NOT EXISTS claude_mod_active_agent ON claude_mod_enrollments(agent) WHERE active=1')
        additions = [i for i, sql in enumerate(trace)
                     if sql.startswith('ALTER TABLE claude_mod_enrollments ADD COLUMN ')]
        self.assertEqual(len(additions), 10)
        self.assertLess(max(additions), first)
        self.assertLess(first, second)

    def test_poll_heartbeat_precedes_noting_pending_receipts(self):
        entry = dict(self.entry, release_protocol=1)
        self.db.execute('UPDATE claude_mod_enrollments SET last_seen=0 WHERE id=?', (self.eid,))
        self.db.commit()
        order = []
        original_heartbeat = delivery_records.DeliveryRecords.claude_heartbeat
        original_note = self.mod.note_pending_receipts
        def heartbeat(view, *values):
            order.append('heartbeat')
            return original_heartbeat(view, *values)
        def note(current, pending):
            order.append('pending')
            self.assertEqual(self.db.execute('SELECT last_seen FROM claude_mod_enrollments WHERE id=?',
                                            (self.eid,)).fetchone(), (self.now,))
            return original_note(current, pending)
        data = dict(generation=self.generation, native_id=self.sid, project=self.project,
                    accept=False, pending_receipts=[])
        with patch.object(delivery_records.DeliveryRecords, 'claude_heartbeat', heartbeat), \
                patch.object(self.mod, 'note_pending_receipts', note), self.host.lock, self.db:
            self.mod.poll(entry, data, {}, {})
        self.assertEqual(order, ['heartbeat', 'pending'])

    def test_startup_commit_failure_propagates_without_rolling_back_or_hiding_the_write(self):
        self.owner('pending',launched=True,state='queued')
        self.db.commit()
        failure = sqlite3.OperationalError('Fictional final startup commit failure.')
        self.db.commit_failure = failure
        try:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                adapter.ClaudeMod(self.host)
        finally:
            self.db.commit_failure = None
        self.assertIs(caught.exception,failure)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.requests.rows()[0]['state'],'unknown')
        self.db.rollback()
        self.assertEqual(self.requests.rows()[0]['state'],'queued')
        self.assertEqual(self.db.execute('SELECT generation FROM claude_mod_enrollments WHERE id=?',(self.eid,)).fetchone()[0],self.generation)

    def test_real_poll_heartbeat_and_owner_claim_use_the_current_enrollment(self):
        row = self.owner()
        original = delivery_records.DeliveryRecords.claude_heartbeat
        seen = []
        def heartbeat(view,*values):
            seen.append(values)
            return original(view,*values)
        with patch.object(delivery_records.DeliveryRecords,'claude_heartbeat',heartbeat):
            claim = self.claim(row)
        self.assertEqual(seen,[(self.now,self.eid)])
        self.assertEqual(claim['request_id'],row['request_id'])
        self.assertEqual(claim['generation'],self.generation)
        saved = self.requests.rows()[0]
        self.assertTrue(saved['launched'])
        self.assertEqual(saved['state'],'queued')
        self.assertEqual(saved['mod_attempt_id'],claim['attempt_id'])
        self.assertEqual(self.db.execute('SELECT last_seen FROM claude_mod_enrollments WHERE id=?',(self.eid,)).fetchone(),(self.now,))
        self.assertIsNone(self.claim(row))

    def test_real_owner_completion_uses_the_receipt_lookup_and_replays_without_new_input(self):
        row = self.owner()
        claim = self.claim(row)
        row.update(mod_attempt_id=claim['attempt_id'])
        event_id,turn = str(uuid.uuid4()),'fictional-turn'
        self.assertEqual(self.event(row,'started',turn_id=turn)['state'],'awaiting_reply')
        completed = dict(turn_id=turn,outcome='answered',answer='WATCH_REPLY '+row['request_id']+'\nFictional reply.',
                         event_id=event_id,occurred_at=1234)
        original = delivery_records.DeliveryRecords.claude_completion_receipt
        seen = []
        def receipt(view,ident):
            seen.append(ident)
            return original(view,ident)
        with patch.object(delivery_records.DeliveryRecords,'claude_completion_receipt',receipt):
            first = self.event(row,'completed',**completed)
            after_first = self.requests.rows()
            replay = self.event(row,'completed',**completed)
        self.assertEqual(first,replay)
        self.assertEqual(first['state'],'answered')
        self.assertEqual(seen,[event_id,event_id])
        self.assertEqual(self.requests.rows(),after_first)
        self.assertEqual(after_first[0]['reply'],'Fictional reply.')
        with self.assertRaises(adapter.ReceiptError) as caught:
            self.event(row,'completed',**dict(completed,answer='WATCH_REPLY '+row['request_id']+'\nChanged reply.'))
        self.assertEqual(caught.exception.status,409)

    def peer(self):
        row = self.owner(str(uuid.uuid4()),launched=True,state='queued',origin='peer',bridge_version=2,
                         mod_attempt_id=str(uuid.uuid4()),mod_generation=self.generation,lifecycle_protocol=2,
                         question='Fictional peer request.')
        with self.db:
            self.db.execute('INSERT INTO shared_bridge_requests VALUES (?,?,?,?,?,?,?,?,?)',
                (str(uuid.uuid4()),self.agent,'{}','a'*64,row['request_id'],str(uuid.uuid4()),
                 row['created'],self.now-.5,'Fictional peer request.'))
            self.mod.put(row)
        return row

    def test_real_pending_receipt_extends_only_its_original_open_enrollment_once(self):
        row = self.peer()
        original = delivery_records.DeliveryRecords.claude_pending_evidence
        seen = []
        def update(view,*values):
            seen.append(values)
            return original(view,*values)
        before = peer_lifecycle.get(self.db,row['request_id'])
        self.assertIsNotNone(peer_lifecycle.release_clock(before['evidence']))
        with self.host.lock,self.db,patch.object(delivery_records.DeliveryRecords,'claude_pending_evidence',update):
            self.mod.note_pending_receipts(self.entry,[row['request_id'],'absent'])
            first = peer_lifecycle.get(self.db,row['request_id'])
            self.mod.note_pending_receipts(self.entry,[row['request_id']])
        self.assertEqual(len(seen),1)
        self.assertEqual(seen[0][1],row['request_id'])
        self.assertEqual(seen[0][0],json.dumps(first['evidence'],sort_keys=True))
        self.assertEqual(peer_lifecycle.get(self.db,row['request_id']),first)
        self.assertEqual(first['evidence']['release']['receipt_wait_until'],
                         before['evidence']['release']['deadline']+peer_lifecycle.RELEASE_WAIT)
        self.assertEqual(first['execution'],before['execution'])
        # A receipt for a different enrollment has no authority to change this evidence.
        with self.db:
            clean = dict(before['evidence'])
            self.db.execute('UPDATE peer_execution SET evidence=? WHERE request_id=?',
                            (json.dumps(clean),row['request_id']))
            self.mod.note_pending_receipts(dict(self.entry,id=str(uuid.uuid4())),[row['request_id']])
        self.assertEqual(peer_lifecycle.get(self.db,row['request_id'])['evidence'],before['evidence'])

    def test_real_peer_event_requires_the_original_launched_ledger_receipt(self):
        row = self.peer()
        original = delivery_records.DeliveryRecords.claude_launch_receipt
        seen = []
        def receipt(view,ident):
            seen.append(ident)
            return original(view,ident)
        with patch.object(delivery_records.DeliveryRecords,'claude_launch_receipt',receipt):
            self.assertEqual(self.event(row,'submitted')['state'],'queued')
            with self.db:
                self.db.execute('UPDATE shared_bridge_requests SET launched=NULL WHERE transport_id=?',(row['request_id'],))
            with self.assertRaises(adapter.ReceiptError) as caught:
                self.event(row,'submitted')
        self.assertEqual(caught.exception.status,409)
        self.assertEqual(str(caught.exception),'Claude peer claim has no original launch receipt.')
        self.assertEqual(seen,[row['request_id'],row['request_id']])
        self.assertEqual(self.requests.rows()[0]['state'],'queued')

    def test_old_poll_and_put_replacements_still_decide_the_production_call(self):
        data = dict(generation=self.generation,native_id=self.sid,project=self.project,accept=False)
        self.db.execute('UPDATE claude_mod_enrollments SET token_hash=? WHERE id=?',(adapter.digest('f'*64),self.eid))
        self.db.commit()
        marker = object()
        with patch.object(self.mod,'poll',return_value=marker) as poll:
            self.assertIs(self.mod.call('poll',data,'f'*64,agents={self.agent:dict(runtime='Claude',cwd=self.project)}),marker)
        self.assertEqual(poll.call_count,1)
        row = self.owner()
        writes = []
        real_put = self.mod.put
        def put(current,**kwargs):
            writes.append(dict(current))
            return real_put(current,**kwargs)
        with patch.object(self.mod,'put',put):
            self.assertIsNotNone(self.claim(row))
        self.assertEqual(len(writes),1)
        self.assertEqual(writes[0]['state'],'queued')

    def test_constructor_migrates_both_earlier_layouts_and_starts_above_every_old_ticket(self):
        for extended,expected in ((False,19),(True,37)):
            with self.subTest(extended=extended):
                db = sqlite3.connect(':memory:')
                try:
                    peer_bridge.shared_schema(db)
                    db.execute('CREATE TABLE claude_mod_pairs (code_hash TEXT PRIMARY KEY, agent TEXT NOT NULL, project TEXT NOT NULL, expires REAL NOT NULL'+(', decision_seq INTEGER NOT NULL DEFAULT 0' if extended else '')+')')
                    db.execute('CREATE TABLE claude_mod_enrollments (id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, agent TEXT NOT NULL, project TEXT NOT NULL, generation TEXT, last_seen REAL NOT NULL, active INTEGER NOT NULL)')
                    db.execute('CREATE TABLE claude_mod_decisions (agent TEXT PRIMARY KEY,latest_seq INTEGER NOT NULL,opted_out INTEGER NOT NULL,opted_out_seq INTEGER NOT NULL'+(',issued_seq INTEGER NOT NULL DEFAULT 0' if extended else '')+')')
                    db.execute('CREATE TABLE claude_mod_setup_codes (code_hash TEXT PRIMARY KEY,expires REAL NOT NULL)')
                    db.execute('CREATE TABLE claude_mod_grants (id TEXT PRIMARY KEY,token_hash TEXT NOT NULL UNIQUE,created REAL NOT NULL,active INTEGER NOT NULL)')
                    db.execute('INSERT INTO claude_mod_enrollments VALUES (?,?,?,?,?,?,1)',('kept','hash',self.agent,self.project,'old-generation',10))
                    db.execute('INSERT INTO claude_mod_pairs VALUES ('+','.join('?' for _ in range(5 if extended else 4))+')',
                               ('code',self.agent,self.project,self.now+100)+((37,) if extended else ()))
                    db.execute('INSERT INTO claude_mod_decisions VALUES ('+','.join('?' for _ in range(5 if extended else 4))+')',
                               (self.agent,19,1,17)+((29,) if extended else ()))
                    db.commit()
                    order = []
                    host = SimpleNamespace(db=db,lock=threading.RLock(),requests=Requests(db,order),attachments=Attachments(),worker_failed=False,
                                           reservation=SimpleNamespace(host_scope=nullcontext))
                    mod = adapter.ClaudeMod(host)
                    self.assertEqual(mod._issued(),expected)
                    self.assertEqual(mod._decision(self.agent),(19,True,17))
                    self.assertIsNone(mod.get('kept')['generation'])
                    self.assertEqual(mod.get('kept')['last_seen'],0)
                    fields = [record[1] for record in db.execute('PRAGMA table_info(claude_mod_enrollments)')]
                    self.assertEqual(fields,['id','token_hash','agent','project','generation','last_seen','active',
                        'grant_id','client_id','connection_seq','peer_protocol','reply_notice_protocol','lifecycle_protocol',
                        'peer_envelope_limit','release_protocol','receipt_only','decision_seq'])
                    self.assertIn('peer_receive',[record[1] for record in db.execute('PRAGMA table_info(claude_mod_grants)')])
                    self.assertIn('peer_receive',[record[1] for record in db.execute('PRAGMA table_info(claude_mod_setup_codes)')])
                    statements = []
                    db.set_trace_callback(statements.append)
                    reopened = adapter.ClaudeMod(host)
                    db.set_trace_callback(None)
                    self.assertEqual(reopened._issued(),expected)
                    self.assertFalse(any(sql.startswith('ALTER TABLE') for sql in statements))
                    self.assertFalse(db.in_transaction)
                finally:
                    db.close()


if __name__ == '__main__':
    unittest.main()
