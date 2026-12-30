"""Move inspection and offline statements borrow their exact original authority."""
from contextlib import closing
from pathlib import Path
import os
import sqlite3
import tempfile
import unittest
import uuid
from unittest.mock import patch

from duplum import move_preflight, peer_bridge, peer_recovery, private_storage
from duplum.move_records import MoveInspectionOperations
from duplum.offline_records import OfflineOperations
from duplum.protection import HostProtectionOperation


class FixtureProtection(HostProtectionOperation):
    """A test-owned expression preserves the original statement fixture."""
    def __init__(self, expression='0'):
        self.expression = expression

    def classified_rows(self, db):
        query = ('SELECT id,CASE WHEN (' + self.expression + ')=0 THEN data END,('
                 + self.expression + ') FROM requests')
        return db.execute(query)


OPAQUE = b'opaque\x00-id'
GUARD = '(CASE WHEN data IS NULL THEN 2 ELSE 0 END)'
MOVE_CASES = (
 ('tables', (), ("SELECT name FROM sqlite_master WHERE type='table'",)),
 ('classified_payloads', (FixtureProtection(GUARD),), ('SELECT id,CASE WHEN (' + GUARD + ')=0 THEN data END,(' + GUARD + ') FROM requests',)),
 ('column_ids', ('peer_execution', 'request_id'), ('SELECT request_id FROM peer_execution',)),
 ('owner_admission_ids', (), ('SELECT id FROM owner_admissions',)),
 ('require_foreign_ids', (), ('SELECT id,class FROM foreign_ids LIMIT 0',)),
 ('execution_ids', (), ('SELECT request_id FROM peer_execution',)),
 ('inbox_open_counts', (), ("SELECT COUNT(p.request_id), COUNT(*) - COUNT(p.request_id) FROM peer_inbox_requests r LEFT JOIN peer_inbox_payloads p ON p.request_id=r.request_id WHERE r.state IN ('queued','claimed')",)),
 ('admission_conflict_ids', (), ('SELECT transport_id FROM peer_requests INTERSECT SELECT transport_id FROM shared_bridge_requests',)),
 ('put_back_inbox_entries', (), ("SELECT r.request_id,p.request_id IS NULL FROM peer_inbox_requests r LEFT JOIN peer_inbox_payloads p ON p.request_id=r.request_id WHERE r.state IN ('queued','claimed')",)),
 ('native_claim_results', (), ('SELECT id,result FROM antigravity_message_claims',)),
 ('notice_payloads', (), ('SELECT state,data FROM peer_reply_deliveries',)),
 ('put_back_notices', (), ('SELECT state,data,request_id,created,pruned FROM peer_reply_deliveries',)),
 ('begin_snapshot', (), ('BEGIN',)),
)
OFFLINE_CASES = (
 ('query_only', (), ('PRAGMA query_only=ON',)),
 ('execution_counts', (), ('SELECT execution,COUNT(*) FROM peer_execution GROUP BY execution',)),
 ('unresolved_agent_count', (), ("SELECT COUNT(DISTINCT agent) FROM peer_execution WHERE execution NOT IN ('completed','dropped','retired')",)),
 ('principal_ids', (), ('SELECT id FROM peer_principals ORDER BY created',)),
 ('credential_present', (OPAQUE,), ('SELECT 1 FROM shared_bridge_credentials WHERE id=?', (OPAQUE,))),
 ('revoke_credential', (OPAQUE,), ('UPDATE shared_bridge_credentials SET active=0 WHERE id=?', (OPAQUE,))),
 ('credential_list', (), ('SELECT id,active,created FROM shared_bridge_credentials ORDER BY created',)),
 ('recovery_ledger', (OPAQUE,), ('SELECT client_id,target,target_snapshot,payload_hash,transport_id,created,launched FROM shared_bridge_requests WHERE client_id=?', (OPAQUE,))),
 ('retained_payload', (OPAQUE,), ('SELECT 1 FROM requests WHERE id=?', (OPAQUE,))),
 ('recovery_enrollment', (OPAQUE,), ('SELECT agent,project,token_hash,grant_id FROM claude_mod_enrollments WHERE id=?', (OPAQUE,))),
 ('settle_execution', (OPAQUE, 'x:target', 17, 'completed', 'withheld', b'raw\x00evidence'), ('INSERT OR REPLACE INTO peer_execution VALUES (?,?,?,?,?,?)', (OPAQUE, 'x:target', 17, 'completed', 'withheld', b'raw\x00evidence'))),
 ('recovery_inventory', (137,), ('''SELECT s.client_id FROM shared_bridge_requests s
            LEFT JOIN requests r ON r.id=s.transport_id WHERE r.id IS NULL AND s.launched IS NOT NULL ORDER BY s.client_id LIMIT ?''', (137,))),
 ('begin_apply', (), ('BEGIN IMMEDIATE',)),
)


class StatementCases(unittest.TestCase):
    def test_all_statements_keep_exact_sql_bindings_raw_cursors_and_no_transaction_ownership(self):
        calls, cursor = [], object()
        class Database:
            def execute(self, *args):
                calls.append(args)
                return cursor
            def commit(self):
                raise AssertionError('No statement may commit.')
            def rollback(self):
                raise AssertionError('No statement may roll back.')
        for kind, cases in ((MoveInspectionOperations, MOVE_CASES), (OfflineOperations, OFFLINE_CASES)):
            operations = kind(Database())
            for name, args, expected in cases:
                with self.subTest(kind=kind.__name__, operation=name):
                    calls.clear()
                    self.assertIs(getattr(operations, name)(*args), cursor)
                    self.assertEqual(calls, [expected])

    def test_all_statement_errors_keep_their_original_type_and_instance(self):
        failure = sqlite3.OperationalError('Fictional offline statement failure.')
        class Database:
            def execute(self, *args):
                raise failure
        for kind, cases in ((MoveInspectionOperations, MOVE_CASES), (OfflineOperations, OFFLINE_CASES)):
            operations = kind(Database())
            for name, args, _ in cases:
                with self.subTest(kind=kind.__name__, operation=name):
                    with self.assertRaises(sqlite3.OperationalError) as caught:
                        getattr(operations, name)(*args)
                    self.assertIs(caught.exception, failure)

    def test_backup_boundaries_keep_exact_source_target_result_and_error(self):
        target, result, calls = object(), object(), []
        failure = sqlite3.OperationalError('Fictional backup failure.')
        class Database:
            fail = False
            def backup(self, destination):
                calls.append(destination)
                if self.fail:
                    raise failure
                return result
        db = Database()
        operations = OfflineOperations(db)
        for name in ('preflight_snapshot', 'recovery_snapshot'):
            with self.subTest(operation=name):
                db.fail = False
                calls.clear()
                self.assertIs(getattr(operations, name)(target), result)
                self.assertEqual(calls, [target])
                db.fail = True
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(operations, name)(target)
                self.assertIs(caught.exception, failure)

    def test_settlement_boundaries_and_state_keep_the_exact_original_result_and_error(self):
        result, failure, calls = object(), RuntimeError('Fictional boundary failure.'), []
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
        for kind, name in ((MoveInspectionOperations, 'rollback_snapshot'),
                           (OfflineOperations, 'commit_apply'), (OfflineOperations, 'rollback_cleanup'),
                           (OfflineOperations, 'transaction_active')):
            with self.subTest(operation=name):
                db.fail = False
                calls.clear()
                self.assertIs(getattr(kind(db), name)(), result)
                self.assertEqual(calls, ['boundary'])
                db.fail = True
                with self.assertRaises(RuntimeError) as caught:
                    getattr(kind(db), name)()
                self.assertIs(caught.exception, failure)

    def test_real_prove_uses_one_fetched_key_and_refuses_missing_or_malformed_keys(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE shared_bridge_service(singleton INTEGER,ledger_key,policy TEXT)')
            calls, fetched = [], []
            class Cursor:
                def __init__(self, value):
                    self.value = value
                def fetchone(self):
                    fetched.append('fetchone')
                    return self.value.fetchone()
            class Database:
                def execute(self, *args):
                    calls.append(args)
                    return Cursor(db.execute(*args))
            connection, sources = Database(), object()
            roots = dict(codex_sessions='fictional-sessions', claude_projects='fictional-projects',
                         claude_store='fictional-receipts')
            for provider in ('codex', 'claude'):
                ledger = dict(target=('x:' if provider == 'codex' else 'c:') + '11111111-1111-4111-8111-111111111111',
                              transport_id='22222222-2222-4222-8222-222222222222', payload_hash='b'*64)
                for present, key in ((True, 'a'*64), (False, None), (True, None),
                                     (True, 'invalid'), (True, b'a'*64), (True, 17)):
                    with self.subTest(provider=provider, present=present, key=key):
                        db.execute('DELETE FROM shared_bridge_service')
                        if present:
                            db.execute('INSERT INTO shared_bridge_service VALUES (1,?,?)', (key, '{}'))
                        calls.clear(); fetched.clear()
                        failure, result = None, None
                        with patch.object(peer_recovery, 'load_ledger', return_value=ledger), \
                                patch.object(peer_recovery, 'codex_proof', return_value=({'provider': 'codex'}, {})) as codex, \
                                patch.object(peer_recovery, 'claude_proof', return_value=({'provider': 'claude'}, {})) as plugin:
                            try:
                                result = peer_recovery.prove(connection, 'client', roots, sources)
                            except BaseException as error:
                                failure = error
                            self.assertEqual(calls, [('SELECT ledger_key FROM shared_bridge_service WHERE singleton=1',)])
                            self.assertEqual(fetched, ['fetchone'])
                            if present and key == 'a'*64:
                                self.assertIsNone(failure, 'The existing key reader already returns its fetched row.')
                                self.assertIs(result[0], ledger)
                                self.assertTrue(result[1]['launched'])
                                self.assertEqual(result[1]['historical_completion']['provider'], provider)
                                if provider == 'codex':
                                    codex.assert_called_once_with(ledger, key, roots['codex_sessions'], sources)
                                    plugin.assert_not_called()
                                else:
                                    plugin.assert_called_once_with(connection, ledger, key, roots['claude_projects'], roots['claude_store'], sources)
                                    codex.assert_not_called()
                            else:
                                self.assertIsInstance(failure, peer_recovery.RecoveryError)
                                self.assertEqual(str(failure), 'Original ledger authentication key is unavailable.')
                                codex.assert_not_called(); plugin.assert_not_called()

    def test_classified_payload_scan_does_not_read_a_protected_body(self):
        with closing(sqlite3.connect(':memory:')) as db:
            db.execute('CREATE TABLE requests(id TEXT,data TEXT)')
            db.executemany('INSERT INTO requests VALUES (?,?)', [('clear', 'kept'), ('protected', 'private body')])
            seen = []
            def protected(ident):
                seen.append(ident)
                return 0 if ident == 'clear' else 1
            db.create_function('fixture_state', 1, protected)
            rows = MoveInspectionOperations(db).classified_payloads(FixtureProtection('fixture_state(id)')).fetchall()
            self.assertEqual(rows, [('clear', 'kept', 0), ('protected', None, 1)])
            self.assertEqual(seen, ['clear', 'clear', 'protected', 'protected'])


class DurableBoundaryCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.path = Path(cls.temp.name).resolve() / 'records.sqlite3'
        cls.db = sqlite3.connect(str(cls.path), timeout=0)
        cls.addClassCleanup(cls.db.close)
        cls.other = sqlite3.connect(str(cls.path), timeout=0)
        cls.addClassCleanup(cls.other.close)
        cls.db.execute('CREATE TABLE fixture(value TEXT)')
        cls.db.commit()

    def setUp(self):
        self.db.rollback()
        self.other.rollback()
        self.db.execute('DELETE FROM fixture')
        self.db.commit()

    def test_apply_begin_is_immediate_and_success_commits_on_the_same_connection(self):
        records = OfflineOperations(self.db)
        records.begin_apply()
        self.assertTrue(self.db.in_transaction)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                self.other.execute('BEGIN IMMEDIATE')
            self.db.execute('INSERT INTO fixture VALUES (?)', ('kept',))
            self.assertEqual(self.other.execute('SELECT value FROM fixture').fetchall(), [])
            self.assertIsNone(records.commit_apply())
        finally:
            self.db.rollback()
            self.other.rollback()
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT value FROM fixture').fetchall(), [('kept',)])

    def test_apply_rollback_preserves_body_exception_and_releases_the_second_writer(self):
        class Interrupted(BaseException):
            pass
        failure = Interrupted('Fictional interruption.')
        records = OfflineOperations(self.db)
        with self.assertRaises(Interrupted) as caught:
            records.begin_apply()
            try:
                self.db.execute('INSERT INTO fixture VALUES (?)', ('removed',))
                self.assertEqual(self.other.execute('SELECT value FROM fixture').fetchall(), [])
                raise failure
            finally:
                records.rollback_cleanup()
        self.assertIs(caught.exception, failure)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT value FROM fixture').fetchall(), [])
        self.other.execute('INSERT INTO fixture VALUES (?)', ('other',))
        self.other.commit()
        self.assertEqual(self.db.execute('SELECT value FROM fixture').fetchall(), [('other',)])

    def test_both_snapshot_copies_use_the_original_source_and_leave_it_uncommitted(self):
        self.db.execute('INSERT INTO fixture VALUES (?)', ('original',))
        self.db.commit()
        for name in ('preflight_snapshot', 'recovery_snapshot'):
            with self.subTest(operation=name), closing(sqlite3.connect(':memory:')) as target, \
                    closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as source:
                target.execute('CREATE TABLE fixture(value TEXT)')
                records = OfflineOperations(source)
                records.query_only()
                self.assertFalse(source.in_transaction)
                self.assertIsNone(getattr(records, name)(target))
                self.assertFalse(source.in_transaction)
                self.assertEqual(target.execute('SELECT value FROM fixture').fetchall(), [('original',)])
                self.assertEqual(self.other.execute('SELECT value FROM fixture').fetchall(), [('original',)])

    def test_quiet_entry_ends_its_read_snapshot_on_success_and_on_a_body_error(self):
        for failure in (None, sqlite3.OperationalError('Fictional scan failure.')):
            with self.subTest(failure=failure):
                self.db.execute('DELETE FROM fixture')
                self.db.execute('INSERT INTO fixture VALUES (?)', ('original',))
                self.db.commit()
                def scan(db, evidence, payload_sql, host_reader, *, collect_all=False):
                    self.assertFalse(collect_all)
                    self.assertIs(db, self.db)
                    self.assertTrue(db.in_transaction)
                    self.assertEqual(db.execute('SELECT value FROM fixture').fetchall(), [('original',)])
                    try:
                        self.other.execute('UPDATE fixture SET value=?', ('blocked',))
                        with self.assertRaises(sqlite3.OperationalError):
                            self.other.commit()
                    finally:
                        self.other.rollback()
                    if failure is not None:
                        raise failure
                    return move_preflight.QuietResult(True, ())
                with patch.object(move_preflight, '_valid', return_value=True), \
                        patch.object(move_preflight, '_scan', side_effect=scan):
                    result = move_preflight.quiet_check(self.db, object(), payload_sql=FixtureProtection())
                self.assertEqual(result, move_preflight.QuietResult(True, ()) if failure is None else
                                 move_preflight.QuietResult(False, (('could_not_read', 1),)))
                self.assertFalse(self.db.in_transaction)
                self.other.execute('UPDATE fixture SET value=?', ('released',))
                self.other.commit()
                self.assertEqual(self.db.execute('SELECT value FROM fixture').fetchall(), [('released',)])


@unittest.skipUnless(peer_recovery.recovery_available(),
                     'Recovery checks proof files with the existing no-link POSIX rules.')
class RecoveryEntryCases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.temp.cleanup)
        cls.state = Path(cls.temp.name).resolve() / 'state'
        private_storage.make_private_folder(str(cls.state))
        cls.path = cls.state / 'officer-messages.sqlite3'
        for path in (cls.path, cls.state / 'officer-messages.lock'):
            fd = private_storage.open_private_rw(str(path), True)
            os.close(fd)
        cls.observer = sqlite3.connect(str(cls.path), timeout=0)
        cls.addClassCleanup(cls.observer.close)
        peer_bridge.shared_schema(cls.observer)
        cls.observer.execute('CREATE TABLE fixture(value TEXT)')
        cls.observer.commit()

    def setUp(self):
        self.observer.rollback()
        for table in ('fixture', 'peer_execution', 'peer_execution_events'):
            self.observer.execute('DELETE FROM ' + table)
        self.observer.commit()
        self.cid, self.tid = str(uuid.uuid4()), str(uuid.uuid4())
        self.ledger = dict(client_id=self.cid, transport_id=self.tid, target='x:' + str(uuid.uuid4()),
                           created=1., snapshot={'provider': 'codex'})
        self.evidence = dict(launched=True, historical_completion=dict(version=1, provider='codex', proof_sha256='a'*64))

    def proof(self, db, client_id, roots, sources):
        self.assertEqual(client_id, self.cid)
        self.assertTrue(db.in_transaction)
        with self.assertRaises(sqlite3.OperationalError):
            self.observer.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO fixture VALUES (?)', ('pending',))
        self.assertEqual(self.observer.execute('SELECT value FROM fixture').fetchall(), [])
        return self.ledger, dict(self.evidence)

    def test_real_recovery_commits_only_after_settlement_and_releases_its_writer(self):
        with patch.object(peer_recovery, 'prove', side_effect=self.proof):
            result = peer_recovery.recover(str(self.state), [self.cid], apply=True)
        self.assertEqual(result['requests'][0]['status'], 'recovered')
        self.assertEqual(self.observer.execute('SELECT value FROM fixture').fetchall(), [('pending',)])
        self.assertEqual(self.observer.execute('SELECT execution,capture FROM peer_execution').fetchall(), [('completed', 'withheld')])
        self.observer.execute('BEGIN IMMEDIATE')
        self.observer.rollback()

    def test_real_recovery_finally_rolls_back_proof_errors_and_base_exceptions(self):
        class Interrupted(BaseException):
            pass
        for failure in (peer_recovery.RecoveryError('Fictional proof refusal.'), Interrupted('Fictional stop.')):
            with self.subTest(failure=type(failure).__name__):
                def interrupted(db, client_id, roots, sources):
                    self.proof(db, client_id, roots, sources)
                    raise failure
                cleanup, states = [], []
                rollback, active = OfflineOperations.rollback_cleanup, OfflineOperations.transaction_active
                def undo(view):
                    before = view.db.in_transaction
                    result = rollback(view)
                    cleanup.append((before, view.db.in_transaction))
                    return result
                def state(view):
                    result = active(view)
                    states.append(result)
                    return result
                with patch.object(peer_recovery, 'prove', side_effect=interrupted), \
                        patch.object(OfflineOperations, 'rollback_cleanup', new=undo), \
                        patch.object(OfflineOperations, 'transaction_active', new=state):
                    with self.assertRaises(type(failure)) as caught:
                        peer_recovery.recover(str(self.state), [self.cid], apply=True)
                    self.assertIs(caught.exception, failure)
                self.assertEqual(states, [True])
                self.assertEqual(cleanup, [(True, False)])
                self.assertEqual(self.observer.execute('SELECT value FROM fixture').fetchall(), [])
                self.assertEqual(self.observer.execute('SELECT request_id FROM peer_execution').fetchall(), [])
                self.observer.execute('BEGIN IMMEDIATE')
                self.observer.rollback()

    def test_real_recovery_commit_error_is_rolled_back_before_the_connection_closes(self):
        failure = sqlite3.OperationalError('Fictional apply commit failure.')
        with patch.object(peer_recovery, 'prove', side_effect=self.proof), \
                patch.object(OfflineOperations, 'commit_apply', side_effect=failure):
            with self.assertRaises(peer_recovery.RecoveryError) as caught:
                peer_recovery.recover(str(self.state), [self.cid], apply=True)
        self.assertEqual(str(caught.exception), 'Recovery could not safely read or lock its local evidence; nothing was applied.')
        self.assertEqual(self.observer.execute('SELECT value FROM fixture').fetchall(), [])
        self.assertEqual(self.observer.execute('SELECT request_id FROM peer_execution').fetchall(), [])
        self.observer.execute('BEGIN IMMEDIATE')
        self.observer.rollback()


if __name__ == '__main__':
    unittest.main()
