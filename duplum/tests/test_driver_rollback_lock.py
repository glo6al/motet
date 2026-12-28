"""A poll failure cannot roll back another writer's shared connection."""
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from duplum import alone_driver
from duplum.proof_records import ProofOperations


class DriverRollbackLockTests(unittest.TestCase):
    def test_poll_failure_waits_for_the_store_writer_before_rollback(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = temporary.name
        path = str(Path(folder) / 'records.sqlite3')
        db = sqlite3.connect(path, check_same_thread=False, timeout=0)
        observer = sqlite3.connect(path, timeout=0)
        self.addCleanup(db.close)
        self.addCleanup(observer.close)
        db.execute('CREATE TABLE requests(id TEXT PRIMARY KEY,data TEXT)')
        db.execute('CREATE TABLE effects(value TEXT)')
        row = dict(request_id='proof', state='unknown', launched=True, envelope='kept')
        db.execute('INSERT INTO requests VALUES (?,?)', ('proof', json.dumps(row)))
        db.commit()
        poll_entered, writer_ready = threading.Event(), threading.Event()
        release_writer, progress = threading.Event(), threading.Event()
        failures, rollback_ownership, reconciled = [], [], []

        class StoreLock:
            def __init__(self):
                self.inner = threading.RLock()
                self.owner, self.depth = None, 0
            def acquire(self, *args, **kwargs):
                if (threading.current_thread().name == 'fixture-driver'
                        and writer_ready.is_set() and not release_writer.is_set()):
                    progress.set()
                acquired = self.inner.acquire(*args, **kwargs)
                if acquired:
                    self.owner = threading.get_ident()
                    self.depth += 1
                return acquired
            def release(self):
                self.depth -= 1
                if not self.depth:
                    self.owner = None
                self.inner.release()
            def __enter__(self):
                self.acquire()
                return self
            def __exit__(self, *args):
                self.release()

        lock = StoreLock()
        reads = []
        def rows():
            reads.append(None)
            return [dict(row)] if len(reads) == 1 else []
        def poll(*args, **kwargs):
            poll_entered.set()
            if not writer_ready.wait(30):
                raise AssertionError('The fixture writer did not start.')
            raise sqlite3.OperationalError('Fictional poll failure.')
        ledger = SimpleNamespace(db=db, lock=lock, stop=threading.Event(),
            worker_failed=False, _rows=rows, _write_request=lambda *a, **k: None,
            peers=SimpleNamespace(reconcile=lambda current: reconciled.append(current)),
            codex=SimpleNamespace(_poll=poll))
        original = ProofOperations.driver_rollback
        def rollback(operations):
            rollback_ownership.append(lock.owner == threading.get_ident())
            result = original(operations)
            # In the broken variant signal after its destructive rollback.
            progress.set()
            return result
        def writing():
            try:
                with lock:
                    db.execute('INSERT INTO effects VALUES (?)', ('kept',))
                    writer_ready.set()
                    if not release_writer.wait(30):
                        raise AssertionError('The fixture writer was not released.')
                    db.commit()
            except BaseException as error:
                failures.append(error)
                writer_ready.set()
                progress.set()
        def driving():
            try:
                alone_driver.Driver(ledger).tick()
            except BaseException as error:
                failures.append(error)
                progress.set()
        driver = threading.Thread(target=driving, name='fixture-driver')
        writer = threading.Thread(target=writing, name='fixture-writer')
        with patch.object(alone_driver.private_storage, 'WIN', False), \
                patch.object(alone_driver.private_storage, 'folder_walk_available', return_value=True), \
                patch.object(ProofOperations, 'driver_rollback', new=rollback):
            try:
                driver.start()
                self.assertTrue(poll_entered.wait(30))
                writer.start()
                self.assertTrue(progress.wait(30))
            finally:
                release_writer.set()
                writer_ready.set()
                if writer.ident is not None:
                    writer.join(30)
                driver.join(30)
        self.assertFalse(driver.is_alive())
        self.assertFalse(writer.is_alive())
        self.assertEqual(failures, [])
        self.assertEqual(rollback_ownership, [True])
        self.assertEqual(observer.execute('SELECT value FROM effects').fetchall(), [('kept',)])
        self.assertEqual(reconciled, [[]])
        self.assertFalse(db.in_transaction)
        self.assertFalse(ledger.worker_failed)


if __name__ == '__main__':
    unittest.main()
