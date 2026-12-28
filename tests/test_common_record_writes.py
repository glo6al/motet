"""Common writes through real disposable host transactions and retry hooks."""
from contextlib import contextmanager, redirect_stderr
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging
import test_officer_routing as retry_fixture
import test_peer_progress as progress_fixture
from duplum import delivery_records, joint_records, peer_progress


def uid():
    return str(uuid.uuid4())


@contextmanager
def fixture(kind):
    if getattr(kind, '__unittest_skip__', False):
        raise unittest.SkipTest(kind.__unittest_skip_why__)
    value = kind(methodName='runTest')
    value.setUp()
    try:
        yield value
    finally:
        try:
            value.tearDown()
        finally:
            value.doCleanups()


class HostWriteCases(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        sessions = root / 'sessions'
        sessions.mkdir()
        self.store = messaging.MessagingStore(str(root / 'state'), str(sessions))
        self.addCleanup(self.store.close)

    def row(self, **changes):
        value = dict(request_id=uid(), agent='x:' + uid(), name='Fictional', question='Fictional question.',
                     state='failed', launched=False, created=time.time(), reply='', error='', author='owner')
        value.update(changes)
        return value

    def test_adapter_raw_put_reaches_the_named_upsert_and_returns_its_cursor(self):
        row, seen = self.row(), []
        original = delivery_records.DeliveryRecords.replace_request
        def write(view, ident, payload):
            self.assertIs(view.db, self.store.db)
            self.assertTrue(self.store.lock._is_owned())
            self.assertTrue(self.store.db.in_transaction)
            self.assertEqual((ident, payload), (row['request_id'], json.dumps(row)))
            cursor = original(view, ident, payload)
            seen.append(cursor)
            return cursor
        self.store.db.execute('BEGIN')
        with self.store.lock, patch.object(delivery_records.DeliveryRecords, 'replace_request', write):
            cursor = self.store.bridge_host.requests.put(row)
        self.assertEqual(len(seen), 1)
        self.assertIs(cursor, seen[0])
        self.assertEqual(cursor.rowcount, 1)
        self.assertTrue(self.store.db.in_transaction)
        self.store.db.rollback()
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone())

    def test_existing_requests_save_callback_stays_live(self):
        row, proof, result = self.row(), object(), object()
        with patch.object(self.store, '_save', return_value=result) as save:
            self.assertIs(self.store.bridge_host.requests.save(row, commit=False, ordinary_proof=proof), result)
        save.assert_called_once_with(row, commit=False, ordinary_proof=proof)

    def test_store_plain_and_proof_saves_reach_named_writes_without_changing_proof_cursors(self):
        row, seen = self.row(), []
        plain = delivery_records.DeliveryRecords.replace_request
        changed = delivery_records.DeliveryRecords.replace_changed_request
        def write(view, ident, payload):
            self.assertTrue(self.store.lock._is_owned())
            self.assertIs(view.db, self.store.db)
            self.assertTrue(self.store.db.in_transaction)
            cursor = plain(view, ident, payload)
            seen.append(('plain', cursor))
            return cursor
        def write_changed(view, ident, payload):
            self.assertTrue(self.store.lock._is_owned())
            self.assertIs(view.db, self.store.db)
            self.assertTrue(self.store.db.in_transaction)
            cursor = changed(view, ident, payload)
            seen.append(('proof', cursor))
            return cursor
        proof = type('Proof', (), {'eligible': True, 'record': lambda value, cursor: value.cursors.append(cursor)})()
        proof.cursors = []
        self.store.db.execute('BEGIN')
        with self.store.lock, patch.object(delivery_records.DeliveryRecords, 'replace_request', write), \
                patch.object(delivery_records.DeliveryRecords, 'replace_changed_request', write_changed):
            self.store._write_request(row, None)
            self.store._write_request(dict(row), proof)
            self.store._write_request(dict(row, error='Fictional changed outcome.'), proof)
        self.assertEqual([kind for kind, _ in seen], ['plain', 'proof', 'proof'])
        self.assertEqual([cursor.rowcount for cursor in proof.cursors], [0, 1])
        self.assertIs(proof.cursors[0], seen[1][1])
        self.assertIs(proof.cursors[1], seen[2][1])
        self.assertTrue(proof.eligible)
        self.assertTrue(self.store.db.in_transaction)
        self.store.db.rollback()
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone())

    def progress_row(self):
        current = progress_fixture.ProgressTests(methodName='runTest')
        current.db = self.store.db
        return current.admit(turn='fictional-bound-turn')[1]

    def test_progress_joint_read_keeps_the_dynamic_host_callback_under_the_old_lock(self):
        row, seen = dict(origin='peer', bridge_version=2, request_id=uid()), []
        original = joint_records.JointRecords.reserved
        def check(view, ident, host_check):
            self.assertIs(view.db, self.store.db)
            self.assertTrue(self.store.lock._is_owned())
            self.assertEqual(ident, row['request_id'])
            seen.append(ident)
            return original(view, ident, host_check)
        with patch.object(joint_records.JointRecords, 'reserved', check), \
                patch.object(self.store, '_attachment_reserved', return_value=True) as callback:
            self.assertFalse(peer_progress.ensure(self.store.bridge_host, row))
        self.assertEqual(seen, [row['request_id']])
        callback.assert_called_once_with(row['request_id'])

    def test_real_unavailable_namespace_preserves_evidence_reports_once_and_retries(self):
        row = self.progress_row()
        db = self.store.db
        before = db.execute('SELECT evidence FROM peer_execution WHERE request_id=?', (row['request_id'],)).fetchone()
        changed, output = db.total_changes, io.StringIO()
        def deny(action, table, column, database, source):
            if action == sqlite3.SQLITE_READ and table == 'foreign_ids':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        with patch.object(peer_progress, '_unavailable_count', 0):
            db.set_authorizer(deny)
            try:
                with redirect_stderr(output):
                    self.assertFalse(peer_progress.observe(self.store.bridge_host, row, 'started'))
            finally:
                db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
            self.assertEqual(db.total_changes, changed)
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT evidence FROM peer_execution WHERE request_id=?', (row['request_id'],)).fetchone(), before)
            self.assertEqual(peer_progress.unavailable_count(), 1)
            self.assertEqual(output.getvalue(), peer_progress.UNAVAILABLE_LINE % 1 + '\n')
            self.assertNotIn(row['request_id'], output.getvalue())
            self.assertTrue(peer_progress.observe(self.store.bridge_host, row, 'started'))
            self.assertIsNotNone(peer_progress.load(db, row['request_id'])['started_at'])
            self.assertEqual(peer_progress.unavailable_count(), 1)

    def test_namespace_transaction_loss_still_propagates_the_original_error_after_reporting(self):
        row, ident = self.progress_row(), uid()
        db = self.store.db
        error = sqlite3.OperationalError('Fictional caller transaction lost.')
        def abort(request_id):
            self.assertEqual(request_id, row['request_id'])
            db.rollback()
            raise error
        db.execute('BEGIN')
        db.execute('INSERT INTO asks VALUES (?,?,?,?)', (ident, 'Fictional uncommitted ask.', time.time(), None))
        with patch.object(peer_progress, '_unavailable_count', 0), \
                patch.object(self.store, '_attachment_reserved', abort), redirect_stderr(io.StringIO()):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                peer_progress.ensure(self.store.bridge_host, row)
            self.assertIs(caught.exception, error)
            self.assertEqual(peer_progress.unavailable_count(), 1)
        self.assertFalse(db.in_transaction)
        self.assertIsNone(db.execute('SELECT 1 FROM asks WHERE id=?', (ident,)).fetchone())


class RetryWriteCases(unittest.TestCase):
    def test_real_retry_hook_and_named_insert_roll_back_together_before_and_after_write(self):
        for stage in ('before', 'after'):
            with self.subTest(stage=stage), fixture(retry_fixture.FollowupRetryTests) as current:
                source_id, question = current.refused()
                db = current.store.db
                original = db.execute('SELECT decision FROM asks WHERE id=?', (source_id,)).fetchone()[0]
                replaced = delivery_records.DeliveryRecords.replace_request
                seen = []
                def fail(view, ident, payload):
                    self.assertIs(view.db, db)
                    self.assertTrue(current.store.lock._is_owned())
                    self.assertTrue(db.in_transaction)
                    source = json.loads(db.execute('SELECT decision FROM asks WHERE id=?', (source_id,)).fetchone()[0])
                    self.assertEqual(source['unsent']['state'], 'retried')
                    self.assertEqual(source['unsent']['retried_by'], ident)
                    if stage == 'after':
                        replaced(view, ident, payload)
                        self.assertIsNotNone(db.execute('SELECT 1 FROM requests WHERE id=?', (ident,)).fetchone())
                    seen.append(ident)
                    raise OSError('Fictional common insert failure.')
                with patch.object(delivery_records.DeliveryRecords, 'replace_request', fail):
                    failed = current.retry()
                self.assertIn('error', failed)
                self.assertEqual(len(seen), 1)
                self.assertFalse(db.in_transaction)
                self.assertEqual(current.store._rows(), [])
                self.assertEqual(db.execute('SELECT decision FROM asks WHERE id=?', (source_id,)).fetchone()[0], original)
                result = current.retry()
                self.assertEqual((result['messages'][0]['agent'], result['messages'][0]['question']), (current.aid, question))
                self.assertEqual(len(current.store._rows()), 1)


if __name__ == '__main__':
    unittest.main()
