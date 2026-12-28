"""Dormant owner statements preserve boundaries and finite SQL authority."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

from duplum import owner_admission, owner_protocol as protocol
from duplum.owner_records import OwnerOperations


FIXED_CASES = (('binding', (b'id\x00',), ('SELECT hash,outcome,at,rev FROM owner_admissions WHERE id=?', (b'id\x00',))),
 ('request_exists', (b'id\x00',), ('SELECT 1 FROM requests WHERE id=?', (b'id\x00',))),
 ('refusal',
  (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),
  ('SELECT kind,status,message,at FROM owner_refusals WHERE id=? AND hash=?',
   (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'))),
 ('tables', (), ("SELECT name FROM main.sqlite_master WHERE type='table'",)),
 ('foreign_exists', (b'id\x00',), ('SELECT 1 FROM foreign_ids WHERE id=?', (b'id\x00',))),
 ('outstanding',
  (b'id\x00',),
  ("SELECT 1 FROM peer_execution WHERE request_id=? AND execution NOT IN ('completed','dropped','retired')",
   (b'id\x00',))),
 ('insert_refused_admission',
  (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'accepted', 1000.5),
  ('INSERT INTO owner_admissions VALUES (?,?,?,?,0)',
   (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'accepted', 1000.5))),
 ('insert_refusal',
  (b'id\x00',
   'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
   'generic',
   429,
   'Fictional refusal.',
   1000.5),
  ('INSERT INTO owner_refusals VALUES (?,?,?,?,?,?)',
   (b'id\x00',
    'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa',
    'generic',
    429,
    'Fictional refusal.',
    1000.5))),
 ('rows', (), ('SELECT id,data FROM requests',)),
 ('delete_request', (b'id\x00',), ('DELETE FROM requests WHERE id=?', (b'id\x00',))),
 ('delete_identity', (b'id\x00',), ('DELETE FROM owner_record_identity WHERE id=?', (b'id\x00',))),
 ('insert_accepted_admission',
  (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'accepted', 1000.5),
  ('INSERT INTO owner_admissions VALUES (?,?,?,?,1)',
   (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 'accepted', 1000.5))),
 ('insert_request',
  (b'id\x00', b'payload\x00\xff'),
  ('INSERT INTO requests VALUES (?,?)', (b'id\x00', b'payload\x00\xff'))),
 ('insert_identity',
  (b'id\x00', b'identity\x00\xff'),
  ('INSERT INTO owner_record_identity VALUES (?,?)', (b'id\x00', b'identity\x00\xff'))),
 ('insert_first_change',
  (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'),
  ("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,1,'update')",
   (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'))),
 ('payload_blob', (b'id\x00',), ('SELECT CAST(data AS BLOB) FROM requests WHERE id=?', (b'id\x00',))),
 ('identity_blob',
  (b'id\x00',),
  ('SELECT CAST(identity AS BLOB) FROM owner_record_identity WHERE id=?', (b'id\x00',))),
 ('update_request',
  (b'payload\x00\xff', b'id\x00'),
  ('UPDATE requests SET data=? WHERE id=?', (b'payload\x00\xff', b'id\x00'))),
 ('update_revision', (17, b'id\x00'), ('UPDATE owner_admissions SET rev=? WHERE id=?', (17, b'id\x00'))),
 ('insert_update_change',
  (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 17),
  ("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'update')",
   (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 17))),
 ('identity_exists', (b'id\x00',), ('SELECT 1 FROM owner_record_identity WHERE id=?', (b'id\x00',))),
 ('insert_delete_change',
  (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 17),
  ("INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'delete')",
   (b'id\x00', 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', 17))),
 ('change_head', (), ("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'",)),
 ('first_change', (), ('SELECT MIN(seq) FROM owner_changes',)),
 ('change_page', (19, 64), ('SELECT seq,id,hash FROM owner_changes WHERE seq>? ORDER BY seq LIMIT ?', (19, 64))),
 ('trim_changes', (33,), ('DELETE FROM owner_changes WHERE seq<=?', (33,))),
 ('begin_initialization', (), ('BEGIN IMMEDIATE',)),
 ('begin_transaction', (True,), ('BEGIN IMMEDIATE',)),
 ('begin_transaction', (False,), ('BEGIN',)))
COLUMN_PAIRS = (('peer_requests', 'transport_id'), ('shared_bridge_requests', 'transport_id'),
                ('peer_execution', 'request_id'), ('peer_execution_events', 'request_id'),
                ('peer_reply_admissions', 'request_id'), ('foreign_ids', 'id'))


def statement_cases():
    yield from FIXED_CASES
    for statement in protocol._SCHEMA:
        yield 'schema_statement', (statement,), (statement,)
    for table, column in COLUMN_PAIRS:
        yield 'column_exists', (table, column, b'id\x00'), (
            'SELECT 1 FROM ' + table + ' WHERE ' + column + '=? LIMIT 1', (b'id\x00',))


def identity(number=1):
    return protocol.Identity(dict(request_id=str(uuid.UUID(int=number)),
        agent='x:' + str(uuid.UUID(int=999)), question='Fictional question ' + str(number),
        author='owner', envelope='Fictional envelope', created=1000., state='sending',
        launched=False, reply='', error='', runtime='codex', path='/fictional/native.jsonl',
        device=1, inode=2, cursor=0))


class StatementCases(unittest.TestCase):
    def test_all_statements_preserve_sql_bindings_raw_cursors_and_caller_transactions(self):
        cursor, calls = object(), []
        class Database:
            def execute(self, *args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('Statement cannot commit.')
            def rollback(self):
                raise AssertionError('Statement cannot roll back.')
        records = OwnerOperations(Database())
        for name, args, expected in statement_cases():
            with self.subTest(operation=name, args=args):
                calls.clear()
                self.assertIs(getattr(records, name)(*args), cursor)
                self.assertEqual(calls, [expected])

    def test_each_statement_preserves_the_original_database_exception(self):
        failure = sqlite3.OperationalError('Fictional owner statement failure.')
        class Database:
            def execute(self, *args):
                raise failure
        records = OwnerOperations(Database())
        for name, args, _ in statement_cases():
            with self.subTest(operation=name, args=args):
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(records, name)(*args)
                self.assertIs(caught.exception, failure)

    def test_fixed_maps_have_only_the_original_ddl_and_six_namespace_pairs(self):
        self.assertEqual(len(protocol._SCHEMA), 5)
        self.assertEqual(OwnerOperations._SCHEMA_SQL, protocol._SCHEMA)
        self.assertEqual(OwnerOperations._SCHEMA_STATEMENTS, {sql: sql for sql in protocol._SCHEMA})
        self.assertEqual(OwnerOperations._COLUMN_QUERIES, {
            (table, column): 'SELECT 1 FROM ' + table + ' WHERE ' + column + '=? LIMIT 1'
            for table, column in COLUMN_PAIRS})

    def test_unlisted_schema_and_column_inputs_refuse_before_any_statement_runs(self):
        calls = []
        class Database:
            def execute(self, *args):
                calls.append(args)
                return object()
        records = OwnerOperations(Database())
        for statement in ('SELECT data FROM requests', '', protocol._SCHEMA[0] + '; DROP TABLE requests', None, []):
            with self.subTest(statement=statement):
                calls.clear()
                with self.assertRaises((KeyError, TypeError)):
                    records.schema_statement(statement)
                self.assertEqual(calls, [])
        for table, column in (('requests', 'id'), ('peer_requests', 'request_id'),
                              ('peer_requests', '0 UNION ALL SELECT data FROM requests WHERE id'),
                              ('peer_requests; DROP TABLE requests', 'transport_id'), (None, 'id')):
            with self.subTest(table=table, column=column):
                calls.clear()
                with self.assertRaises((KeyError, TypeError)):
                    records.column_exists(table, column, b'opaque-id')
                self.assertEqual(calls, [])

    def test_commit_rollback_and_state_keep_the_original_result_and_error(self):
        result, calls = object(), []
        failure = RuntimeError('Fictional owner boundary failure.')
        class Database:
            fail = False
            def boundary(self):
                calls.append('boundary')
                if self.fail:
                    raise failure
                return result
            commit = rollback = boundary
            @property
            def in_transaction(self):
                return self.boundary()
        db = Database()
        for name in ('commit_transaction', 'rollback_transaction', 'transaction_active'):
            with self.subTest(operation=name):
                db.fail = False
                calls.clear()
                self.assertIs(getattr(OwnerOperations(db), name)(), result)
                self.assertEqual(calls, ['boundary'])
                db.fail = True
                with self.assertRaises(RuntimeError) as caught:
                    getattr(OwnerOperations(db), name)()
                self.assertIs(caught.exception, failure)

    def test_payload_and_identity_reads_keep_invalid_utf8_and_nul_bytes(self):
        with closing(sqlite3.connect(':memory:')) as db:
            protocol.initialize(db)
            raw = b'opaque\x00\xff'
            db.execute('INSERT INTO requests VALUES (?,CAST(? AS TEXT))', ('id', raw))
            db.execute('INSERT INTO owner_record_identity VALUES (?,CAST(? AS TEXT))', ('id', raw))
            records = OwnerOperations(db)
            self.assertEqual(records.payload_blob('id').fetchone(), (raw,))
            self.assertEqual(records.identity_blob('id').fetchone(), (raw,))
            self.assertTrue(db.in_transaction)

    def test_guarded_owner_admission_uses_the_named_duplicate_read_before_callbacks(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
            seen = []
            row = {'request_id': 'owner', 'origin': 'owner'}
            class Cursor:
                def fetchone(self):
                    return (1,)
            with patch.object(OwnerOperations, 'request_exists', return_value=Cursor()) as read:
                with self.assertRaises(owner_admission.OwnerAdmissionError) as caught:
                    owner_admission.admit(db, row, (0, 0, 0), guarded=True,
                        check_slots=lambda *args: seen.append('slots'),
                        before_write=(lambda: seen.append('hook'),), write=lambda row: seen.append('write'))
            self.assertEqual((caught.exception.status, str(caught.exception)),
                             (409, 'That identifier is reserved for a different operation.'))
            read.assert_called_once_with('owner')
            self.assertEqual(seen, [])


class WorkflowCases(unittest.TestCase):
    def test_real_admit_save_prune_and_change_pages_keep_bindings_and_never_recreate_pruned_body(self):
        with closing(sqlite3.connect(':memory:')) as db:
            protocol.initialize(db)
            bridge = protocol.BridgeAdmissions(db, threading.RLock())
            prepared = identity()
            accepted = bridge.admit(prepared, now=1001.)
            self.assertEqual((accepted['outcome'], accepted['rev']), ('accepted', 1))
            self.assertEqual(bridge.dispatchable(), [prepared.row])
            saved = bridge.save(prepared.id, prepared.digest, dict(prepared.row, state='answered', reply='Fictional answer.'))
            self.assertEqual((saved['kind'], saved['rev'], saved['row']['reply']), ('update', 2, 'Fictional answer.'))
            self.assertEqual(bridge.changes(0)['cursor'], 2)
            self.assertEqual(bridge.prune(prepared.id, prepared.digest)['kind'], 'delete')
            replay = bridge.admit(prepared, now=2000.)
            self.assertEqual((replay['outcome'], replay['rev']), ('admitted_but_pruned', 3))
            self.assertEqual(db.execute('SELECT id,hash,outcome,rev FROM owner_admissions').fetchall(),
                             [(prepared.id, prepared.digest, 'accepted', 3)])
            self.assertEqual(db.execute('SELECT * FROM requests').fetchall(), [])
            self.assertEqual(db.execute('SELECT * FROM owner_record_identity').fetchall(), [])
            self.assertEqual(db.execute('SELECT kind FROM owner_changes ORDER BY seq').fetchall(),
                             [('update',), ('update',), ('delete',)])


class Lock:
    def __init__(self):
        self.inner, self.held = threading.RLock(), False
    def __enter__(self):
        self.inner.acquire()
        self.held = True
        return self
    def __exit__(self, *exc):
        self.held = False
        self.inner.release()


class DurableBoundaryCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.path = str(Path(cls.temp.name) / 'owner.sqlite3')
        cls.db = sqlite3.connect(cls.path, timeout=0)
        cls.addClassCleanup(cls.db.close)
        cls.other = sqlite3.connect(cls.path, timeout=0)
        cls.addClassCleanup(cls.other.close)
        protocol.initialize(cls.db)
        cls.db.execute('CREATE TABLE fixture(value TEXT)')
        cls.db.commit()

    def setUp(self):
        self.db.rollback()
        self.other.rollback()
        for table in ('requests', 'owner_record_identity', 'owner_refusals', 'owner_changes', 'owner_admissions', 'fixture'):
            self.db.execute('DELETE FROM ' + table)
        self.db.execute("DELETE FROM sqlite_sequence WHERE name='owner_changes'")
        self.db.commit()
        self.lock = Lock()
        self.bridge = protocol.BridgeAdmissions(self.db, self.lock)
        self.prepared = identity()

    def assert_empty(self):
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.lock.held)
        for table in ('requests', 'owner_record_identity', 'owner_refusals', 'owner_changes', 'owner_admissions'):
            self.assertEqual(self.other.execute('SELECT * FROM ' + table).fetchall(), [])
        self.other.execute('BEGIN IMMEDIATE')
        self.other.rollback()

    def test_initialize_commits_all_five_statements_only_after_the_existing_writer(self):
        original, seen = OwnerOperations.schema_statement, []
        def install(view, statement):
            self.assertIs(view.db, self.db)
            self.assertTrue(self.db.in_transaction)
            cursor = original(view, statement)
            seen.append(statement)
            if len(seen) == 1:
                self.db.execute('INSERT INTO fixture VALUES (?)', ('initialization',))
            self.assertEqual(self.other.execute('SELECT * FROM fixture').fetchall(), [])
            return cursor
        with patch.object(OwnerOperations, 'schema_statement', new=install):
            protocol.initialize(self.db)
        self.assertEqual(tuple(seen), protocol._SCHEMA)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT * FROM fixture').fetchall(), [('initialization',)])

    def test_initialize_base_exception_rolls_back_before_returning_the_same_failure(self):
        class Interrupted(BaseException):
            pass
        failure = Interrupted('Fictional schema interruption.')
        original, seen = OwnerOperations.schema_statement, []
        def install(view, statement):
            cursor = original(view, statement)
            seen.append(statement)
            if len(seen) == 1:
                self.db.execute('INSERT INTO fixture VALUES (?)', ('removed',))
            if len(seen) == 2:
                raise failure
            return cursor
        with patch.object(OwnerOperations, 'schema_statement', new=install):
            with self.assertRaises(Interrupted) as caught:
                protocol.initialize(self.db)
        self.assertIs(caught.exception, failure)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT * FROM fixture').fetchall(), [])
        self.other.execute('BEGIN IMMEDIATE')
        self.other.rollback()

    def test_real_admission_holds_the_mutex_and_commits_all_records_for_the_second_connection(self):
        original, calls = OwnerOperations.commit_transaction, []
        def commit(view):
            calls.append((view.db is self.db, self.db.in_transaction, self.lock.held))
            self.assertEqual(self.other.execute('SELECT * FROM requests').fetchall(), [])
            return original(view)
        with patch.object(OwnerOperations, 'commit_transaction', new=commit):
            receipt = self.bridge.admit(self.prepared, now=1001.)
        self.assertEqual(receipt['outcome'], 'accepted')
        self.assertEqual(calls, [(True, True, True)])
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.lock.held)
        self.assertEqual(self.other.execute('SELECT id FROM requests').fetchall(), [(self.prepared.id,)])
        self.assertEqual(self.other.execute('SELECT id FROM owner_admissions').fetchall(), [(self.prepared.id,)])
        self.assertEqual(self.other.execute('SELECT id FROM owner_record_identity').fetchall(), [(self.prepared.id,)])
        self.assertEqual(self.other.execute('SELECT id FROM owner_changes').fetchall(), [(self.prepared.id,)])

    def test_real_admission_base_exception_rolls_back_all_records_before_releasing_the_mutex(self):
        class Interrupted(BaseException):
            pass
        failure = Interrupted('Fictional admission interruption.')
        insert, rollback, seen = OwnerOperations.insert_identity, OwnerOperations.rollback_transaction, []
        def interrupted(view, *args):
            insert(view, *args)
            raise failure
        def undo(view):
            seen.append((view.db is self.db, self.lock.held, self.db.in_transaction))
            return rollback(view)
        with patch.object(OwnerOperations, 'insert_identity', new=interrupted), \
                patch.object(OwnerOperations, 'rollback_transaction', new=undo):
            with self.assertRaises(Interrupted) as caught:
                self.bridge.admit(self.prepared, now=1001.)
        self.assertIs(caught.exception, failure)
        self.assertEqual(seen, [(True, True, True)])
        self.assert_empty()

    def test_write_transaction_reserves_the_second_writer_before_any_body_statement(self):
        with self.bridge._transaction(write=True):
            self.assertTrue(self.db.in_transaction)
            self.assertTrue(self.lock.held)
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    self.other.execute('BEGIN IMMEDIATE')
            finally:
                self.other.rollback()
            self.db.execute('INSERT INTO fixture VALUES (?)', ('kept',))
            self.assertEqual(self.other.execute('SELECT * FROM fixture').fetchall(), [])
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.lock.held)
        self.assertEqual(self.other.execute('SELECT * FROM fixture').fetchall(), [('kept',)])

    def test_real_lookup_uses_a_read_snapshot_and_releases_it_after_commit(self):
        self.bridge.admit(self.prepared, now=1001.)
        self.db.execute('INSERT INTO fixture VALUES (?)', ('original',))
        self.db.commit()
        original, seen = OwnerOperations.binding, []
        def binding(view, ident):
            cursor = original(view, ident)
            self.assertTrue(self.db.in_transaction)
            self.assertTrue(self.lock.held)
            self.other.execute('UPDATE fixture SET value=?', ('blocked',))
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    self.other.commit()
            finally:
                self.other.rollback()
            seen.append(ident)
            return cursor
        with patch.object(OwnerOperations, 'binding', new=binding):
            receipt = self.bridge.lookup(self.prepared.id, self.prepared.digest)
        self.assertEqual(receipt['outcome'], 'accepted')
        self.assertEqual(seen, [self.prepared.id])
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.lock.held)
        self.other.execute('UPDATE fixture SET value=?', ('released',))
        self.other.commit()
        self.assertEqual(self.db.execute('SELECT * FROM fixture').fetchall(), [('released',)])

    def test_real_lookup_error_rolls_back_its_read_snapshot_under_the_same_mutex(self):
        self.bridge.admit(self.prepared, now=1001.)
        failure = sqlite3.OperationalError('Fictional retained-read failure.')
        rollback, seen = OwnerOperations.rollback_transaction, []
        def undo(view):
            seen.append((view.db is self.db, self.lock.held, self.db.in_transaction))
            return rollback(view)
        with patch.object(OwnerOperations, 'request_exists', side_effect=failure), \
                patch.object(OwnerOperations, 'rollback_transaction', new=undo):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.bridge.lookup(self.prepared.id, self.prepared.digest)
        self.assertIs(caught.exception, failure)
        self.assertEqual(seen, [(True, True, True)])
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.lock.held)
        self.other.execute('BEGIN IMMEDIATE')
        self.other.rollback()

    def test_both_existing_transaction_guards_consult_the_named_state_before_work(self):
        def enter():
            with self.bridge._transaction(write=True):
                pass
        for name, action in (('initialize', lambda: protocol.initialize(self.db)), ('transaction', enter)):
            with self.subTest(path=name):
                self.assertFalse(self.db.in_transaction)
                with patch.object(OwnerOperations, 'transaction_active', return_value=True) as state, \
                        patch.object(OwnerOperations, 'begin_initialization'), \
                        patch.object(OwnerOperations, 'begin_transaction'), \
                        patch.object(OwnerOperations, 'schema_statement'), \
                        patch.object(OwnerOperations, 'commit_transaction'):
                    with self.assertRaises(protocol.ProtocolError):
                        action()
                    state.assert_called_once_with()
                self.assertFalse(self.db.in_transaction)
                self.assertFalse(self.lock.held)

    def test_begin_and_commit_errors_keep_original_rollback_points_and_exception_identity(self):
        failure = sqlite3.OperationalError('Fictional transaction boundary failure.')
        rollback = OwnerOperations.rollback_transaction
        for name, active in (('begin_transaction', False), ('commit_transaction', True)):
            with self.subTest(operation=name):
                seen = []
                def undo(view):
                    seen.append((self.lock.held, self.db.in_transaction))
                    return rollback(view)
                with patch.object(OwnerOperations, name, side_effect=failure), \
                        patch.object(OwnerOperations, 'rollback_transaction', new=undo):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        self.bridge.admit(self.prepared, now=1001.)
                self.assertIs(caught.exception, failure)
                self.assertEqual(seen, [(True, active)])
                self.assert_empty()
        seen = []
        def undo(view):
            seen.append(self.db.in_transaction)
            return rollback(view)
        with patch.object(OwnerOperations, 'begin_initialization', side_effect=failure), \
                patch.object(OwnerOperations, 'rollback_transaction', new=undo):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                protocol.initialize(self.db)
        self.assertIs(caught.exception, failure)
        self.assertEqual(seen, [False])
        self.assert_empty()


if __name__ == '__main__':
    unittest.main()
