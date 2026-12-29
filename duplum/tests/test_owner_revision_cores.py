"""Transaction-local owner revisions keep the original wrapper trace and authority."""
import json
import importlib.util
import sys
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from duplum import owner_protocol as protocol

_fixture_path = Path(__file__).with_name('test_owner_protocol.py')
_fixture_spec = importlib.util.spec_from_file_location('_revision_core_fixtures', _fixture_path)
_fixtures = importlib.util.module_from_spec(_fixture_spec)
sys.modules[_fixture_spec.name] = _fixtures
_fixture_spec.loader.exec_module(_fixtures)
prepared = _fixtures.prepared


BINDING = 'SELECT hash,outcome,at,rev FROM owner_admissions WHERE id=?'
EXISTS = 'SELECT 1 FROM requests WHERE id=?'
IDENTITY = 'SELECT CAST(identity AS BLOB) FROM owner_record_identity WHERE id=?'
PAYLOAD = 'SELECT CAST(data AS BLOB) FROM requests WHERE id=?'
UPDATE = 'UPDATE requests SET data=? WHERE id=?'
REVISION = 'UPDATE owner_admissions SET rev=? WHERE id=?'
UPDATE_CHANGE = "INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'update')"
DELETE_CHANGE = "INSERT INTO owner_changes(id,hash,rev,kind) VALUES (?,?,?,'delete')"
TABLES = ('requests', 'owner_admissions', 'owner_refusals', 'owner_record_identity', 'owner_changes')


def encoded(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)


class CoreConnection(sqlite3.Connection):
    failure_sql = None
    failure = None

    def execute(self, statement, parameters=()):
        self.events.append((statement, tuple(parameters)))
        if self.failure_sql == statement:
            raise self.failure
        return super().execute(statement, parameters)

    def commit(self):
        self.events.append(('COMMIT', ()))
        return super().commit()

    def rollback(self):
        self.events.append(('ROLLBACK', ()))
        return super().rollback()


class RevisionCoreTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.path = Path(cls.temporary.name) / 'delivery.sqlite3'
        cls.conn = sqlite3.connect(str(cls.path), factory=CoreConnection)
        cls.conn.events = []
        protocol.initialize(cls.conn)
        cls.other = sqlite3.connect(str(cls.path), timeout=0.05)
        cls.bridge = protocol.BridgeAdmissions(cls.conn, threading.RLock())

    @classmethod
    def tearDownClass(cls):
        cls.other.close()
        cls.conn.close()
        cls.temporary.cleanup()

    def setUp(self):
        self.conn.failure_sql = self.conn.failure = None
        self.conn.rollback()
        for table in TABLES:
            self.conn.execute('DELETE FROM ' + table)
        self.conn.execute("DELETE FROM sqlite_sequence WHERE name='owner_changes'")
        self.conn.commit()
        self.identity = protocol.Identity(prepared())
        self.bridge.admit(self.identity, now=1001)
        self.conn.events.clear()

    def tearDown(self):
        self.conn.failure_sql = self.conn.failure = None
        self.conn.rollback()

    def snapshot(self, connection):
        return {table: connection.execute('SELECT * FROM ' + table + ' ORDER BY 1').fetchall()
                for table in TABLES}

    def advanced(self):
        return dict(self.identity.row, state='queued', launched=True, cursor=42,
                    path='/fictional/continuation.jsonl')

    def test_save_and_prune_wrappers_keep_original_statement_parameter_order(self):
        ident, digest = self.identity.id, self.identity.digest
        row = self.advanced()
        result = self.bridge.save(ident, digest, row)
        self.assertEqual(self.conn.events, [
            ('BEGIN IMMEDIATE', ()), (BINDING, (ident,)), (EXISTS, (ident,)),
            (IDENTITY, (ident,)), (UPDATE, (encoded(row), ident)),
            (REVISION, (2, ident)), (UPDATE_CHANGE, (ident, digest, 2)),
            (BINDING, (ident,)), (PAYLOAD, (ident,)), (IDENTITY, (ident,)),
            ('COMMIT', ()),
        ])
        self.assertEqual(result, dict(request_id=ident, hash=digest, rev=2, kind='update', row=row))
        self.conn.events.clear()
        deleted = self.bridge.prune(ident, digest)
        self.assertEqual(self.conn.events, [
            ('BEGIN IMMEDIATE', ()), (BINDING, (ident,)), (EXISTS, (ident,)),
            ('SELECT 1 FROM owner_record_identity WHERE id=?', (ident,)),
            ('DELETE FROM requests WHERE id=?', (ident,)),
            ('DELETE FROM owner_record_identity WHERE id=?', (ident,)),
            (REVISION, (3, ident)), (DELETE_CHANGE, (ident, digest, 3)),
            (BINDING, (ident,)), (PAYLOAD, (ident,)), ('COMMIT', ()),
        ])
        self.assertEqual(deleted, dict(request_id=ident, hash=digest, rev=3, kind='delete', row=None))
        self.conn.events.clear()
        self.assertEqual(self.bridge.prune(ident, digest), deleted)
        self.assertEqual(self.conn.events, [
            ('BEGIN IMMEDIATE', ()), (BINDING, (ident,)), (EXISTS, (ident,)),
            ('SELECT 1 FROM owner_record_identity WHERE id=?', (ident,)),
            (BINDING, (ident,)), (PAYLOAD, (ident,)), ('COMMIT', ()),
        ])

    def test_save_participates_until_the_callers_commit_and_rollback(self):
        before = self.snapshot(self.other)
        self.conn.execute('BEGIN IMMEDIATE')
        self.conn.events.clear()
        row = self.advanced()
        result = protocol.save_in(self.conn, self.identity.id, self.identity.digest, row, now=1002)
        self.assertEqual(result['row'], row)
        self.assertEqual(result['rev'], 2)
        self.assertTrue(self.conn.in_transaction, 'save_in committed its caller transaction.')
        self.assertFalse(any(sql in ('BEGIN', 'BEGIN IMMEDIATE', 'COMMIT', 'ROLLBACK')
                             for sql, _ in self.conn.events))
        self.assertEqual(self.snapshot(self.other), before)
        self.conn.commit()
        committed = self.snapshot(self.other)
        self.assertNotEqual(committed, before)
        self.assertEqual(committed['requests'], [(self.identity.id, encoded(row))])
        self.conn.execute('BEGIN IMMEDIATE')
        protocol.save_in(self.conn, self.identity.id, self.identity.digest, dict(row, state='answered'))
        self.assertTrue(self.conn.in_transaction)
        self.conn.rollback()
        self.assertEqual(self.snapshot(self.other), committed)

    def test_prune_participates_until_the_callers_commit_and_rollback(self):
        before = self.snapshot(self.other)
        self.conn.execute('BEGIN IMMEDIATE')
        self.conn.events.clear()
        result = protocol.prune_in(self.conn, self.identity.id, self.identity.digest, now=1002)
        self.assertEqual(result['kind'], 'delete')
        self.assertTrue(self.conn.in_transaction, 'prune_in committed its caller transaction.')
        self.assertFalse(any(sql in ('BEGIN', 'BEGIN IMMEDIATE', 'COMMIT', 'ROLLBACK')
                             for sql, _ in self.conn.events))
        self.assertEqual(self.snapshot(self.other), before)
        self.conn.rollback()
        self.assertEqual(self.snapshot(self.other), before)
        self.conn.execute('BEGIN IMMEDIATE')
        protocol.prune_in(self.conn, self.identity.id, self.identity.digest)
        self.conn.commit()
        self.assertEqual(self.other.execute('SELECT * FROM requests').fetchall(), [])
        self.assertEqual(self.other.execute('SELECT rev FROM owner_admissions').fetchall(), [(2,)])
        self.assertEqual(self.other.execute('SELECT rev,kind FROM owner_changes ORDER BY seq').fetchall(),
                         [(1, 'update'), (2, 'delete')])

    def test_both_cores_require_a_writer_before_any_statement(self):
        for call in (lambda: protocol.save_in(self.conn, self.identity.id, self.identity.digest, self.identity.row),
                     lambda: protocol.prune_in(self.conn, self.identity.id, self.identity.digest)):
            with self.subTest(core=call):
                self.conn.events.clear()
                with self.assertRaises(protocol.WriterRequired):
                    call()
                self.assertEqual(self.conn.events, [])
                self.assertFalse(self.conn.in_transaction)

    def test_expected_digest_uses_the_retained_pin_and_allows_cursor_path_progress(self):
        ident, digest = self.identity.id, self.identity.digest
        row = self.advanced()
        self.assertNotEqual(protocol.Identity(row).digest, digest)
        self.conn.execute('BEGIN IMMEDIATE')
        saved = protocol.save_in(self.conn, ident, digest, row)
        self.assertEqual(saved['row'], row)
        self.assertEqual(saved['hash'], digest)
        for changed in (dict(question='Changed immutable words'), dict(origin='peer'),
                        dict(runtime='claude'), dict(author='motet'), dict(created=1001.0)):
            with self.subTest(changed=changed):
                self.conn.events.clear()
                with self.assertRaises(protocol.RecordError):
                    protocol.save_in(self.conn, ident, digest, dict(row, **changed))
                self.assertFalse(any(sql.startswith(('INSERT', 'UPDATE', 'DELETE')) for sql, _ in self.conn.events))
        self.conn.events.clear()
        with self.assertRaisesRegex(protocol.ProtocolError, 'original accepted'):
            protocol.save_in(self.conn, ident, '0' * 64, row)
        self.assertEqual(self.conn.events, [(BINDING, (ident,))])
        self.conn.rollback()
        tampered = self.identity.dump()
        tampered['body']['transport_pin']['cursor'] = 99
        self.conn.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (encoded(tampered), ident))
        self.conn.commit()
        self.conn.execute('BEGIN IMMEDIATE')
        with self.assertRaisesRegex(protocol.RecordError, 'immutable owner identity is unavailable'):
            protocol.save_in(self.conn, ident, digest, row)
        self.conn.rollback()

    def test_wrapper_error_precedence_stays_before_or_inside_its_original_writer(self):
        ident, digest = self.identity.id, self.identity.digest
        for call in (lambda: self.bridge.save('bad-id', digest, self.identity.row),
                     lambda: self.bridge.prune('bad-id', digest),
                     lambda: self.bridge.save(ident, digest, dict(self.identity.row, extra=float('nan')))):
            self.conn.events.clear()
            with self.assertRaises(protocol.ProtocolError):
                call()
            self.assertEqual(self.conn.events, [])
        self.conn.events.clear()
        with self.assertRaisesRegex(protocol.ProtocolError, 'original accepted'):
            self.bridge.save(ident, '0' * 64, dict(self.identity.row, state='invalid'))
        self.assertEqual(self.conn.events, [('BEGIN IMMEDIATE', ()), (BINDING, (ident,)), ('ROLLBACK', ())])
        self.conn.execute('DELETE FROM requests WHERE id=?', (ident,))
        self.conn.commit()
        self.conn.events.clear()
        with self.assertRaisesRegex(protocol.ProtocolError, 'pruned owner record'):
            self.bridge.save(ident, digest, dict(self.identity.row, state='invalid'))
        self.assertEqual(self.conn.events,
                         [('BEGIN IMMEDIATE', ()), (BINDING, (ident,)), (EXISTS, (ident,)), ('ROLLBACK', ())])

    def test_each_wrapper_sql_fault_keeps_the_exception_and_rolls_back_its_whole_unit(self):
        before = self.snapshot(self.other)
        for operation, statements in (
                ('save', (BINDING, EXISTS, IDENTITY, UPDATE, REVISION, UPDATE_CHANGE, PAYLOAD)),
                ('prune', (BINDING, EXISTS, 'SELECT 1 FROM owner_record_identity WHERE id=?',
                           'DELETE FROM requests WHERE id=?', 'DELETE FROM owner_record_identity WHERE id=?',
                           REVISION, DELETE_CHANGE, PAYLOAD))):
            for statement in statements:
                with self.subTest(operation=operation, statement=statement):
                    failure = sqlite3.OperationalError('Fictional revision interruption.')
                    self.conn.failure_sql, self.conn.failure = statement, failure
                    self.conn.events.clear()
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        if operation == 'save':
                            self.bridge.save(self.identity.id, self.identity.digest, self.advanced())
                        else:
                            self.bridge.prune(self.identity.id, self.identity.digest)
                    self.assertIs(caught.exception, failure)
                    self.conn.failure_sql = self.conn.failure = None
                    self.assertFalse(self.conn.in_transaction)
                    self.assertEqual(self.conn.events[-1], ('ROLLBACK', ()))
                    self.assertEqual(self.snapshot(self.other), before)

    def test_core_sql_failure_never_rolls_back_the_callers_other_work(self):
        self.conn.execute('CREATE TABLE fixture (value INTEGER)')
        self.conn.commit()
        self.addCleanup(lambda: self.conn.execute('DROP TABLE IF EXISTS fixture'))
        self.conn.execute('BEGIN IMMEDIATE')
        self.conn.execute('INSERT INTO fixture VALUES (1)')
        failure = sqlite3.OperationalError('Fictional revision interruption.')
        self.conn.failure_sql, self.conn.failure = UPDATE_CHANGE, failure
        self.conn.events.clear()
        with self.assertRaises(sqlite3.OperationalError) as caught:
            protocol.save_in(self.conn, self.identity.id, self.identity.digest, self.advanced())
        self.assertIs(caught.exception, failure)
        self.assertTrue(self.conn.in_transaction)
        self.conn.failure_sql = self.conn.failure = None
        self.assertEqual(self.conn.execute('SELECT value FROM fixture').fetchall(), [(1,)])
        self.assertFalse(any(sql == 'ROLLBACK' for sql, _ in self.conn.events))
        self.conn.rollback()
        self.assertEqual(self.other.execute('SELECT value FROM fixture').fetchall(), [])

    def test_prune_changes_revision_when_either_body_or_identity_companion_remains(self):
        for body, companion in ((True, False), (False, True), (False, False)):
            with self.subTest(body=body, companion=companion):
                self.conn.execute('BEGIN IMMEDIATE')
                try:
                    if not body:
                        self.conn.execute('DELETE FROM requests WHERE id=?', (self.identity.id,))
                    if not companion:
                        self.conn.execute('DELETE FROM owner_record_identity WHERE id=?', (self.identity.id,))
                    result = protocol.prune_in(self.conn, self.identity.id, self.identity.digest)
                    self.assertEqual(result['rev'], 2 if body or companion else 1)
                    self.assertEqual(self.conn.execute('SELECT COUNT(*) FROM owner_changes').fetchone(),
                                     (2 if body or companion else 1,))
                finally:
                    self.conn.rollback()

    def test_save_updates_the_existing_body_without_an_insert_attempt(self):
        self.conn.execute("CREATE TRIGGER fixture_no_insert BEFORE INSERT ON requests BEGIN "
                          "SELECT RAISE(ABORT,'Fictional unexpected insertion.'); END")
        self.conn.commit()
        self.addCleanup(lambda: self.conn.execute('DROP TRIGGER IF EXISTS fixture_no_insert'))
        result = self.bridge.save(self.identity.id, self.identity.digest, self.advanced())
        self.assertEqual(result['rev'], 2)
        self.assertEqual(result['row'], self.advanced())


if __name__ == '__main__':
    unittest.main()
