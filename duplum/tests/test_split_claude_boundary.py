"""Selected Claude D boundaries on disposable files, without host imports."""
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from duplum import claude_delivery, peer_lifecycle, peer_progress

from duplum.delivery_records import DeliveryRecords
from duplum.host import RequestStorageError, REQUEST_LAYOUT_UNAVAILABLE


class AfterBegin(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        result = super().execute(sql, parameters)
        if sql == 'BEGIN IMMEDIATE':
            raise sqlite3.OperationalError('Fictional failure after SQLite reserved the writer.')
        return result


class SplitClaudeBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        path = Path(cls.temporary.name) / 'fictional-delivery.sqlite3'
        cls.db = sqlite3.connect(str(path), timeout=.05)
        cls.observer = sqlite3.connect(str(path), timeout=.05)
        with cls.db:
            cls.db.execute('CREATE TABLE boundary_rows (id INTEGER PRIMARY KEY, value TEXT NOT NULL)')
        cls.records = DeliveryRecords._borrowed(cls.db)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.observer.close()
            cls.db.close()
        finally:
            cls.temporary.cleanup()

    def setUp(self):
        self.assertFalse(self.db.in_transaction, 'Previous D boundary left a writer open.')
        self.assertFalse(self.observer.in_transaction, 'Previous observer left a writer open.')
        with self.db:
            self.db.execute('DELETE FROM boundary_rows')

    def tearDown(self):
        try:
            self.assertFalse(self.db.in_transaction, 'Selected D boundary did not settle its writer.')
            self.assertFalse(self.observer.in_transaction, 'Observer writer was not released.')
        finally:
            if self.db.in_transaction:
                self.db.rollback()
            if self.observer.in_transaction:
                self.observer.rollback()

    def observed(self):
        return self.observer.execute('SELECT id,value FROM boundary_rows ORDER BY id').fetchall()

    def test_default_and_explicit_shared_borrow_the_identical_original_connection(self):
        default = self.records.claude_connection_context()
        explicit = self.records.claude_connection_context('shared')
        self.assertIs(default, self.db)
        self.assertIs(explicit, self.db)
        self.assertFalse(self.db.in_transaction)
        for ident, boundary in enumerate((default, explicit), 1):
            with boundary as entered:
                self.assertIs(entered, self.db)
                self.db.execute('INSERT INTO boundary_rows VALUES (?,?)', (ident, 'fictional shared row'))
                self.assertEqual(self.observed(), [(n, 'fictional shared row') for n in range(1, ident)])
            self.assertEqual(self.observed(), [(n, 'fictional shared row') for n in range(1, ident + 1)])

    def test_split_reserves_an_immediate_writer_before_the_body(self):
        with self.records.claude_connection_context('split') as entered:
            self.assertIs(entered, self.db)
            self.assertTrue(self.db.in_transaction, 'Split must begin its writer before yielding.')
            # No D write has happened yet. A DEFERRED begin would allow this
            # second real connection to reserve the writer and fail the test.
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    self.observer.execute('BEGIN IMMEDIATE')
            finally:
                if self.observer.in_transaction:
                    self.observer.rollback()
            self.assertEqual(self.observed(), [])
        self.assertFalse(self.db.in_transaction)

    def test_split_success_is_visible_only_after_the_boundary_exits(self):
        with self.records.claude_connection_context('split'):
            self.db.execute('INSERT INTO boundary_rows VALUES (1,?)', ('fictional committed row',))
            self.assertEqual(self.observed(), [])
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.observed(), [(1, 'fictional committed row')])

    def test_split_exception_rolls_back_every_write_and_preserves_error_identity(self):
        failure = RuntimeError('fictional boundary failure')
        with self.assertRaises(RuntimeError) as raised:
            with self.records.claude_connection_context('split'):
                self.db.execute('INSERT INTO boundary_rows VALUES (1,?)', ('fictional first row',))
                self.db.execute('INSERT INTO boundary_rows VALUES (2,?)', ('fictional second row',))
                self.assertEqual(self.observed(), [])
                raise failure
        self.assertIs(raised.exception, failure)
        self.assertFalse(self.db.in_transaction)
        self.assertEqual(self.observed(), [])
        self.assertEqual(self.db.execute('SELECT id,value FROM boundary_rows').fetchall(), [])

    def test_split_refuses_an_existing_writer_without_adopting_or_settling_it(self):
        self.db.execute('BEGIN IMMEDIATE')
        self.db.execute('INSERT INTO boundary_rows VALUES (1,?)', ('fictional caller row',))
        changes = self.db.total_changes
        try:
            with self.assertRaises(RequestStorageError) as raised:
                with self.records.claude_connection_context('split'):
                    self.fail('Split adopted its caller writer.')
            self.assertEqual(str(raised.exception), REQUEST_LAYOUT_UNAVAILABLE)
            self.assertTrue(self.db.in_transaction, 'Refusal must leave the caller writer open.')
            self.assertEqual(self.db.total_changes, changes)
            self.assertEqual(self.observed(), [], 'Refusal committed its caller writer.')
            self.assertEqual(self.db.execute('SELECT id,value FROM boundary_rows').fetchall(),
                             [(1, 'fictional caller row')], 'Refusal rolled back its caller writer.')
        finally:
            # This test owns this deliberately open transaction, not the
            # boundary under test. All preservation assertions run first.
            self.db.rollback()
        self.assertEqual(self.observed(), [])

    def test_begin_failure_after_reservation_rolls_back_the_boundary(self):
        db = sqlite3.connect(':memory:', factory=AfterBegin)
        self.addCleanup(db.close)
        records = DeliveryRecords._borrowed(db)
        with self.assertRaisesRegex(sqlite3.OperationalError, 'after SQLite'):
            with records.claude_connection_context('split'):
                self.fail('A failed entry reached its participant.')
        self.assertFalse(db.in_transaction, 'A failed BEGIN left the bridge writer reserved.')

    def test_unknown_mode_has_the_fixed_refusal_and_starts_no_writer(self):
        before = self.db.total_changes
        for mode in ('unknown', '', None, True):
            with self.subTest(mode=mode), self.assertRaises(RequestStorageError) as raised:
                self.records.claude_connection_context(mode)
            self.assertEqual(str(raised.exception), REQUEST_LAYOUT_UNAVAILABLE)
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.db.total_changes, before)
            self.assertEqual(self.observed(), [])


class SplitPutTests(unittest.TestCase):
    def test_split_put_delegates_once_and_never_runs_the_shared_lifecycle_or_progress(self):
        calls = []
        row = {'fictional': 'participant input'}
        service = object.__new__(claude_delivery.ClaudeMod)
        service.db = None  # The split call contract must never use this field.
        requests = SimpleNamespace(mode='split')
        service.store = SimpleNamespace(requests=requests)
        with patch.object(peer_lifecycle, 'reconcile', side_effect=AssertionError('Shared lifecycle ran in split put.')), \
                patch.object(peer_progress, 'ensure', side_effect=AssertionError('Shared progress ran in split put.')):
            for result in ('saved', 'pruned', 'unchanged'):
                def write_in(value, **kwargs):
                    calls.append((value, kwargs))
                    return result
                requests.write_in = write_in
                self.assertEqual(service.put(row, hold_observed=True), result)
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(value is row and kwargs == {'hold_observed': True} for value, kwargs in calls))
        self.assertEqual(row, {'fictional': 'participant input'})

    def test_split_put_refuses_every_nonaccepted_participant_outcome(self):
        service = object.__new__(claude_delivery.ClaudeMod)
        service.db = None  # The split call contract must never use this field.
        requests = SimpleNamespace(mode='split')
        service.store = SimpleNamespace(requests=requests)
        for result in ('refused', 'not_saved', None, False, 'unlisted'):
            with self.subTest(outcome=result):
                calls = []
                def write_in(value, **kwargs):
                    calls.append(value)
                    return result
                requests.write_in = write_in
                with self.assertRaises(RequestStorageError) as refusal:
                    service.put({'fictional': 'input'})
                self.assertEqual(str(refusal.exception), REQUEST_LAYOUT_UNAVAILABLE)
                self.assertEqual(calls, [{'fictional': 'input'}])


if __name__ == '__main__':
    unittest.main()
