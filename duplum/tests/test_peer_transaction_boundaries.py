"""The peer transaction owns its original writer reservation and both endings."""
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from duplum import delivery_records, peer_bridge as bridge


class Connection(sqlite3.Connection):
    commit_failure = None
    rollback_failure = None
    def commit(self):
        if self.commit_failure is not None:
            raise self.commit_failure
        return super().commit()
    def rollback(self):
        if self.rollback_failure is not None:
            raise self.rollback_failure
        return super().rollback()


class Lock:
    def __init__(self):
        self.inner,self.events,self.held = threading.RLock(),[],False
    def acquire(self):
        self.inner.acquire()
        self.held = True
        self.events.append('acquire')
    def release(self):
        self.events.append('release')
        self.held = False
        self.inner.release()


class PeerTransactionCases(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = str(Path(self.temp.name)/'records.sqlite3')
        self.db = sqlite3.connect(self.path,timeout=0,factory=Connection)
        self.addCleanup(self.db.close)
        self.other = sqlite3.connect(self.path,timeout=0)
        self.addCleanup(self.other.close)
        self.db.execute('CREATE TABLE fixture (value TEXT)')
        self.db.commit()
        self.lock = Lock()

    def values(self):
        return self.other.execute('SELECT value FROM fixture ORDER BY value').fetchall()

    def test_success_commits_only_after_the_body_and_is_visible_to_another_connection(self):
        with bridge.transaction(self.db,self.lock):
            self.assertTrue(self.lock.held)
            self.assertTrue(self.db.in_transaction)
            self.db.execute('INSERT INTO fixture VALUES (?)',('kept',))
            self.assertEqual(self.values(),[])
        self.assertEqual(self.values(),[('kept',)])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.lock.events,['acquire','release'])

    def test_base_exception_rolls_back_before_unlock_and_the_next_transaction_can_commit(self):
        class Stop(BaseException):
            pass
        failure = Stop('Fictional interruption.')
        rollback = delivery_records.DeliveryRecords.peer_rollback
        seen = []
        def observed(view):
            seen.append(self.lock.held)
            return rollback(view)
        with patch.object(delivery_records.DeliveryRecords,'peer_rollback',observed):
            with self.assertRaises(Stop) as caught:
                with bridge.transaction(self.db,self.lock):
                    self.db.execute('INSERT INTO fixture VALUES (?)',('removed',))
                    raise failure
        self.assertIs(caught.exception,failure)
        self.assertEqual(seen,[True])
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.lock.held)
        self.assertEqual(self.values(),[])
        with bridge.transaction(self.db,self.lock):
            self.db.execute('INSERT INTO fixture VALUES (?)',('next',))
        self.assertEqual(self.values(),[('next',)])

    def test_begin_is_immediate_even_before_the_first_body_write(self):
        with bridge.transaction(self.db,self.lock):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.other.execute('BEGIN IMMEDIATE')
            self.assertIn('locked',str(caught.exception))
        self.assertFalse(self.db.in_transaction)
        self.assertFalse(self.lock.held)

    def test_existing_transaction_refusal_preserves_its_rows_and_does_not_begin_or_end_it(self):
        self.db.execute('BEGIN')
        self.db.execute('INSERT INTO fixture VALUES (?)',('outer',))
        statements = []
        self.db.set_trace_callback(statements.append)
        caught = None
        try:
            try:
                with bridge.transaction(self.db,self.lock):
                    self.fail('An existing caller transaction cannot be adopted.')
            except BaseException as error:
                caught = error
        finally:
            self.db.set_trace_callback(None)
        self.assertIsInstance(caught,RuntimeError)
        self.assertEqual(str(caught),'Unexpected existing peer transaction')
        self.assertEqual(statements,[])
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.values(),[])
        self.assertEqual(self.db.execute('SELECT value FROM fixture').fetchall(),[('outer',)])
        self.assertEqual(self.lock.events,['acquire','release'])
        self.db.rollback()

    def test_commit_failure_rolls_back_the_same_transaction_and_preserves_the_error(self):
        failure = sqlite3.OperationalError('Fictional commit failure.')
        self.db.commit_failure = failure
        try:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                with bridge.transaction(self.db,self.lock):
                    self.db.execute('INSERT INTO fixture VALUES (?)',('removed',))
        finally:
            self.db.commit_failure = None
        self.assertIs(caught.exception,failure)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.values(),[])
        self.assertFalse(self.lock.held)

    def test_begin_failure_releases_the_lock_without_rolling_back_an_unstarted_transaction(self):
        failure = sqlite3.OperationalError('Fictional begin failure.')
        calls = []
        class Database:
            in_transaction = False
            def execute(self,sql):
                calls.append(sql)
                raise failure
            def commit(self):
                calls.append('commit')
            def rollback(self):
                calls.append('rollback')
        with self.assertRaises(sqlite3.OperationalError) as caught:
            with bridge.transaction(Database(),self.lock):
                self.fail('The body cannot run after BEGIN failed.')
        self.assertIs(caught.exception,failure)
        self.assertEqual(calls,['BEGIN IMMEDIATE'])
        self.assertEqual(self.lock.events,['acquire','release'])
        self.assertFalse(self.lock.held)

    def test_rollback_failure_keeps_the_original_replacement_error_and_unlocks(self):
        failure = sqlite3.OperationalError('Fictional rollback failure.')
        self.db.rollback_failure = failure
        try:
            with self.assertRaises(sqlite3.OperationalError) as caught:
                with bridge.transaction(self.db,self.lock):
                    self.db.execute('INSERT INTO fixture VALUES (?)',('uncommitted',))
                    raise ValueError('Fictional body failure.')
        finally:
            self.db.rollback_failure = None
        self.assertIs(caught.exception,failure)
        self.assertFalse(self.lock.held)
        self.assertTrue(self.db.in_transaction)
        self.assertEqual(self.values(),[])
        self.db.rollback()

    def test_named_boundaries_and_state_read_preserve_raw_results_without_extra_work(self):
        active,commit,rollback,cursor = object(),object(),object(),object()
        calls = []
        class Database:
            in_transaction = active
            def execute(self,sql):
                calls.append(sql)
                return cursor
            def commit(self):
                calls.append('commit')
                return commit
            def rollback(self):
                calls.append('rollback')
                return rollback
        view = delivery_records.DeliveryRecords._borrowed(Database())
        self.assertIs(view.peer_transaction_active(),active)
        self.assertEqual(calls,[])
        self.assertIs(view.peer_begin(),cursor)
        self.assertIs(view.peer_commit(),commit)
        self.assertIs(view.peer_rollback(),rollback)
        self.assertEqual(calls,['BEGIN IMMEDIATE','commit','rollback'])

    def test_each_named_boundary_and_state_read_preserves_its_original_error(self):
        failure = sqlite3.OperationalError('Fictional primitive failure.')
        class Database:
            @property
            def in_transaction(self):
                raise failure
            def execute(self,sql):
                raise failure
            def commit(self):
                raise failure
            def rollback(self):
                raise failure
        view = delivery_records.DeliveryRecords._borrowed(Database())
        for name in ('peer_begin','peer_commit','peer_rollback','peer_transaction_active'):
            with self.subTest(operation=name):
                caught = None
                try:
                    getattr(view,name)()
                except BaseException as error:
                    caught = error
                self.assertIs(caught,failure)


if __name__ == '__main__':
    unittest.main()
