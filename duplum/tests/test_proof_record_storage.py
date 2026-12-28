"""Proof reads and existing rollback points retain their caller's authority."""
from contextlib import contextmanager
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import alone, alone_driver, peer_bridge, peer_lifecycle, peer_progress, storage
from duplum.proof_records import ProofOperations


CASES = (
    ('rows', (), ('SELECT id,data FROM requests',)),
    ('payload', (b'opaque\x00id',), ('SELECT data FROM requests WHERE id=?', (b'opaque\x00id',))),
    ('payload_exists', (17,), ('SELECT 1 FROM requests WHERE id=?', (17,))),
)


class ProofPrimitiveTests(unittest.TestCase):
    def test_fixed_reads_preserve_sql_bindings_raw_cursor_and_database_errors(self):
        calls, cursor = [], object()
        failure = sqlite3.OperationalError('Fictional proof failure.')
        class Database:
            fail = False
            def execute(self, *args):
                calls.append(args)
                if self.fail:
                    raise failure
                return cursor
        db = Database()
        operations = ProofOperations(db)
        for method, args, expected in CASES:
            with self.subTest(method=method):
                calls.clear()
                db.fail = False
                self.assertIs(getattr(operations, method)(*args), cursor)
                self.assertEqual(calls, [expected])
                db.fail = True
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    getattr(operations, method)(*args)
                self.assertIs(caught.exception, failure)
                db.fail = False

    def test_rollback_returns_the_original_result_and_error(self):
        result, failure = object(), RuntimeError('Fictional rollback failure.')
        class Database:
            fail = False
            def rollback(self):
                if self.fail:
                    raise failure
                return result
        db = Database()
        self.assertIs(ProofOperations(db).driver_rollback(), result)
        db.fail = True
        with self.assertRaises(RuntimeError) as caught:
            ProofOperations(db).driver_rollback()
        self.assertIs(caught.exception, failure)

    def test_real_payloads_rows_and_existing_proof_validation_use_named_reads(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY,data TEXT)')
        row = dict(request_id='proof', origin='peer', runtime='codex', bridge_version=2, state='unknown')
        db.execute('INSERT INTO requests VALUES (?,?)', ('proof', json.dumps(row)))
        store = alone.AloneStore.__new__(alone.AloneStore)
        store.db, store.lock = db, threading.RLock()
        self.assertEqual(store._rows(), [row])
        self.assertEqual(alone._Reservation(store).payload('proof'), ('clear', (json.dumps(row),)))
        driver = alone_driver.Driver(store)
        self.assertTrue(driver._current(row))
        self.assertFalse(driver._current(dict(row, state='answered')))
        with patch.object(ProofOperations, 'payload', return_value=SimpleNamespace(fetchone=lambda: None)) as call:
            self.assertFalse(driver._current(row))
            call.assert_called_once_with('proof')
        marker = object()
        with patch.object(ProofOperations, 'payload', return_value=SimpleNamespace(fetchone=lambda: marker)) as call:
            self.assertEqual(alone._Reservation(store).payload('proof'), ('clear', marker))
            call.assert_called_once_with('proof')
        with patch.object(ProofOperations, 'rows', return_value=[('wrong', json.dumps(row))]):
            with self.assertRaises(alone.AloneError):
                store._rows()

    def test_proof_save_preserves_previous_read_then_terminal_presence_order(self):
        store = alone.AloneStore.__new__(alone.AloneStore)
        store.db = object()
        row = dict(request_id='proof', agent='x:chat', question='kept', codex_accepted_at=1)
        order = []
        def previous(ident):
            order.append(('payload', ident))
            return SimpleNamespace(fetchone=lambda: (json.dumps(row),))
        def retained(ident):
            order.append(('exists', ident))
            return SimpleNamespace(fetchone=lambda: None)
        with patch.object(ProofOperations, 'payload', side_effect=previous), \
                patch.object(ProofOperations, 'payload_exists', side_effect=retained), \
                patch.object(peer_lifecycle, 'project_terminal', return_value=True), \
                patch.object(peer_lifecycle, 'reconcile'), patch.object(peer_progress, 'ensure') as ensure:
            store._write_request(dict(row, codex_accepted_at=0))
        self.assertEqual(order, [('payload', 'proof'), ('exists', 'proof')])
        ensure.assert_not_called()

    def test_proof_start_uses_existing_secure_delete_operation_on_its_opened_connection(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY,data TEXT)')
        opened = SimpleNamespace(db=db, owner_fd=None, folder=None, close=lambda: None)
        seen = []
        def secure(operations):
            seen.append(operations.db)
        with patch.object(alone, '_canonical', return_value='fictional-state'), \
                patch.object(storage, 'open_checked', return_value=opened), \
                patch.object(storage.StorageOperations, 'secure_delete_on', new=secure), \
                patch.object(alone, '_ProofPeers'), patch.object(alone, '_ProofBridge'):
            store = alone.AloneStore('fictional-state', 'fictional-sessions')
            self.addCleanup(store.close)
        self.assertEqual(seen, [db])
        self.assertFalse(db.in_transaction)


class DriverRollbackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        path = Path(temporary.name) / 'proof.sqlite3'
        self.db = sqlite3.connect(path, timeout=0)
        self.other = sqlite3.connect(path, timeout=0)
        self.addCleanup(self.other.close)
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY,data TEXT)')
        self.db.execute('CREATE TABLE effects (id TEXT PRIMARY KEY)')
        self.db.commit()
        self.row = dict(request_id='proof', state='unknown', launched=True, envelope='kept')
        self.db.execute('INSERT INTO requests VALUES (?,?)', ('proof', json.dumps(self.row)))
        self.db.commit()
        self.ledger = SimpleNamespace(db=self.db, lock=threading.RLock(), stop=threading.Event(),
            _driver_started=False, worker_failed=False, available=True,
            _rows=lambda: [], _write_request=lambda *args, **kwargs: None,
            peers=SimpleNamespace(reconcile=lambda rows: None), codex=SimpleNamespace(_poll=lambda *args, **kwargs: []))
        self.driver = alone_driver.Driver(self.ledger)
        self.addCleanup(patch.stopall)
        patch.object(alone_driver.private_storage, 'WIN', False).start()
        patch.object(alone_driver.private_storage, 'folder_walk_available', return_value=True).start()

    def pending_failure(self, *args, **kwargs):
        self.db.execute('INSERT INTO effects VALUES (?)', ('pending',))
        raise sqlite3.OperationalError('Fictional driver failure.')

    def assert_released(self):
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.other.execute('SELECT * FROM effects').fetchall(), [])
        self.other.execute('INSERT INTO effects VALUES (?)', ('other',))
        self.other.commit()
        self.assertFalse(self.ledger.worker_failed)

    def test_initial_rows_error_rolls_back_the_original_connection(self):
        self.ledger._rows = self.pending_failure
        self.driver.tick()
        self.assert_released()

    def test_poll_error_rolls_back_before_reconciliation(self):
        calls = []
        def rows():
            calls.append(None)
            return [dict(self.row)] if len(calls) == 1 else []
        self.ledger._rows = rows
        self.ledger.codex._poll = self.pending_failure
        with patch.object(peer_bridge, 'transaction', new=self.borrowed_writer):
            self.driver.tick()
        self.assert_released()

    @staticmethod
    @contextmanager
    def borrowed_writer(db, lock):
        with lock:
            yield

    def test_save_error_keeps_the_existing_extra_rollback_after_the_writer(self):
        calls = []
        def rows():
            calls.append(None)
            return [dict(self.row, tracking_stopped=True)] if len(calls) == 1 else []
        current = dict(self.row, tracking_stopped=True)
        self.db.execute('UPDATE requests SET data=?', (json.dumps(current),))
        self.db.commit()
        self.ledger._rows, self.ledger._write_request = rows, self.pending_failure
        with patch.object(peer_bridge, 'transaction', new=self.borrowed_writer):
            self.driver.tick()
        self.assert_released()

    def test_reconciliation_error_keeps_the_existing_extra_rollback_after_the_writer(self):
        calls = []
        def rows():
            calls.append(None)
            if len(calls) == 1:
                return []
            return self.pending_failure()
        self.ledger._rows = rows
        with patch.object(peer_bridge, 'transaction', new=self.borrowed_writer):
            self.driver.tick()
        self.assert_released()

    def test_run_error_rolls_back_without_failing_the_worker(self):
        def tick():
            self.ledger.stop.set()
            self.pending_failure()
        self.driver.tick = tick
        self.driver.run()
        self.assert_released()


if __name__ == '__main__':
    unittest.main()
