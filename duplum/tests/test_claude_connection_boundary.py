"""The adapter borrows SQLite's existing connection context unchanged."""
import sqlite3
import threading
import unittest

from duplum.delivery_records import DeliveryRecords


class ConnectionBoundaryTests(unittest.TestCase):
    def test_context_is_the_same_object_and_has_no_entry_or_exit_work(self):
        events = []
        class Connection:
            def __enter__(self):
                events.append('enter')
                return self
            def __exit__(self, *exc):
                events.append(('exit', exc))
        connection = Connection()
        records = DeliveryRecords(connection, threading.RLock())
        context = records.claude_connection_context()
        self.assertIs(context, connection)
        self.assertEqual(events, [])
        with context as entered:
            self.assertIs(entered, connection)
            self.assertEqual(events, ['enter'])
        self.assertEqual(events, ['enter', ('exit', (None, None, None))])

    def test_existing_transaction_is_adopted_and_committed_without_a_new_begin(self):
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE example (value)')
            db.execute('INSERT INTO example VALUES (1)')
            trace = []
            db.set_trace_callback(trace.append)
            with DeliveryRecords._borrowed(db).claude_connection_context():
                self.assertTrue(db.in_transaction)
                db.execute('INSERT INTO example VALUES (2)')
            db.set_trace_callback(None)
            self.assertEqual(trace, ['INSERT INTO example VALUES (2)', 'COMMIT'])
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT value FROM example').fetchall(), [(1,), (2,)])

    def test_body_failure_rolls_back_the_callers_existing_transaction_and_keeps_the_exception(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE example (value)')
        db.execute('INSERT INTO example VALUES (1)')
        error = RuntimeError('Fictional body failure')
        with self.assertRaises(RuntimeError) as caught:
            with DeliveryRecords._borrowed(db).claude_connection_context():
                db.execute('INSERT INTO example VALUES (2)')
                raise error
        self.assertIs(caught.exception, error)
        self.assertFalse(db.in_transaction)
        self.assertEqual(db.execute('SELECT value FROM example').fetchall(), [])

    def test_a_read_only_context_does_not_start_a_transaction(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE example (value)')
        trace = []
        db.set_trace_callback(trace.append)
        with DeliveryRecords._borrowed(db).claude_connection_context():
            self.assertFalse(db.in_transaction)
            self.assertEqual(db.execute('SELECT value FROM example').fetchall(), [])
        db.set_trace_callback(None)
        self.assertEqual(trace, ['SELECT value FROM example'])

    def test_original_exit_failure_and_exception_chain_are_not_wrapped(self):
        body = ValueError('Fictional body failure')
        exit_error = OSError('Fictional exit failure')
        class Connection:
            def __enter__(self):
                return self
            def __exit__(self, kind, value, traceback):
                self.arguments = kind, value, traceback
                raise exit_error
        connection = Connection()
        with self.assertRaises(OSError) as caught:
            with DeliveryRecords._borrowed(connection).claude_connection_context():
                raise body
        self.assertIs(caught.exception, exit_error)
        self.assertIs(caught.exception.__context__, body)
        self.assertIs(connection.arguments[0], ValueError)
        self.assertIs(connection.arguments[1], body)
        self.assertIsNotNone(connection.arguments[2])


if __name__ == '__main__':
    unittest.main()
