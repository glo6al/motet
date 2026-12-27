"""The startup diagnostic reads fixture records and never gates delivery."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_messaging as messaging


class Worker:
    def __init__(self):
        self.started = False

    def start(self):
        self.started = True

    def join(self, *args):
        pass

    def is_alive(self):
        return False


class ClassificationStartupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.sessions = self.root / 'sessions'
        self.sessions.mkdir(mode=0o700)
        self.state = self.root / 'state'
        self.store = messaging.MessagingStore(str(self.state), str(self.sessions))
        self.addCleanup(self.store.close)

    def receipt(self):
        return self.store.submit('x:' + str(uuid.uuid4()), 'A fictional unsent note.', str(uuid.uuid4()), {},
                                 failure={'reason': 'A fictional connection refusal.'})

    def insert(self, raw):
        ident = str(uuid.uuid4())
        with self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (ident, raw))

    def files(self):
        # Windows denies reads of the held lifetime lock; retain its presence in the snapshot.
        return {str(path.relative_to(self.state)): (None if path == self.state / 'officer-messages.lock'
                                                  else hashlib.sha256(path.read_bytes()).hexdigest())
                for path in self.state.rglob('*') if path.is_file()}

    def start(self):
        worker, output = Worker(), io.StringIO()
        with patch.object(self.store, 'probe', return_value=(True, '')), \
                patch.object(messaging.threading, 'Thread', return_value=worker), redirect_stdout(output):
            self.store.start()
        self.assertTrue(self.store.available)
        self.assertTrue(worker.started)
        return output.getvalue()

    def test_start_logs_exact_refusal_count_without_writing_records_or_leaking_content(self):
        self.receipt()
        self.insert('unreadable fictional text')
        self.insert(json.dumps({'unknown_fixture_field': 'Private fictional contents'}))
        self.insert('{"attachment_owner_version":1}')
        with self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,CAST(? AS TEXT))',
                                  (str(uuid.uuid4()), b'\xff'))
        before, statements = self.files(), []
        self.store.db.set_trace_callback(statements.append)
        output = self.start()
        self.store.db.set_trace_callback(None)
        self.assertEqual(output, 'Row classification: 3 refused.\n')
        self.assertEqual(self.files(), before)
        self.assertFalse(self.store.db.in_transaction)
        self.assertTrue(statements)
        self.assertTrue(all(sql.lstrip().upper().startswith('SELECT') for sql in statements), statements)

    def test_count_failure_never_changes_availability_or_worker_start(self):
        before = self.files()
        for error in (RuntimeError('Fictional private detail'), sqlite3.OperationalError('Fictional SQL error')):
            with self.subTest(error=type(error).__name__), \
                    patch.object(self.store, '_row_classification_count', side_effect=error):
                self.assertEqual(self.start(), 'Row classification: count could not be made.\n')
        self.assertEqual(self.files(), before)

    def test_missing_classifier_does_not_switch_messaging_off(self):
        import builtins
        original = builtins.__import__
        def unavailable(name, globals=None, locals=None, fromlist=(), level=0):
            if name == 'duplum' and 'row_classifier' in fromlist:
                raise ImportError('Fictional missing diagnostic module')
            return original(name, globals, locals, fromlist, level)
        with patch.object(builtins, '__import__', side_effect=unavailable):
            self.assertEqual(self.start(), 'Row classification: count could not be made.\n')

    def test_row_cap_does_not_classify_the_overflow_row_or_report_a_partial_number(self):
        for _ in range(4):
            self.receipt()
        from duplum import row_classifier
        before = self.files()
        with patch.object(messaging, 'CLASSIFICATION_ROW_LIMIT', 3), \
                patch.object(row_classifier, 'classify_row', wraps=row_classifier.classify_row) as classify:
            self.assertEqual(self.start(), 'Row classification: count incomplete.\n')
        self.assertEqual(classify.call_count, 3)
        self.assertEqual(self.files(), before)

    def test_exactly_1024_rows_is_complete_and_one_more_is_incomplete(self):
        self.assertEqual(messaging.CLASSIFICATION_ROW_LIMIT, 1024)
        with self.store.db:
            self.store.db.executemany('INSERT INTO requests VALUES (?,?)',
                                     ((str(uuid.uuid4()), 'Fictional unreadable row') for _ in range(1024)))
        before = self.files()
        self.assertEqual(self.start(), 'Row classification: 1024 refused.\n')
        self.assertEqual(self.files(), before)
        self.insert('One more fictional unreadable row')
        before = self.files()
        self.assertEqual(self.start(), 'Row classification: count incomplete.\n')
        self.assertEqual(self.files(), before)

    def test_null_request_id_does_not_scan_all_admission_metadata(self):
        with self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (NULL,?)', ('{}',))
        before = self.files()
        with patch.object(messaging.peer_lifecycle, 'metadata',
                          side_effect=AssertionError('A null ID must not request all admissions.')) as metadata:
            self.assertEqual(self.start(), 'Row classification: 1 refused.\n')
        metadata.assert_not_called()
        self.assertEqual(self.files(), before)

    def test_open_transaction_is_not_committed_or_rolled_back_by_the_count(self):
        self.store.db.execute('BEGIN')
        try:
            self.assertEqual(self.start(), 'Row classification: count could not be made.\n')
            self.assertTrue(self.store.db.in_transaction)
        finally:
            self.store.db.rollback()

    def test_count_closes_its_real_cursor_on_success_and_classification_failure(self):
        from duplum import row_classifier
        self.receipt()
        connection = self.store.db

        class Cursor:
            def __init__(self, real):
                self.real = real
                self.closed = False

            def fetchone(self):
                return self.real.fetchone()

            def close(self):
                self.closed = True
                self.real.close()

        class Connection:
            def __init__(self):
                self.cursors = []

            def __getattr__(self, name):
                return getattr(connection, name)

            def execute(self, sql, *args):
                real = connection.execute(sql, *args)
                if sql.startswith('SELECT id,CASE WHEN '):
                    cursor = Cursor(real)
                    self.cursors.append(cursor)
                    return cursor
                return real

        for fails in (False, True):
            with self.subTest(classification_fails=fails):
                proxy = Connection()
                try:
                    with patch.object(self.store, 'db', proxy):
                        if fails:
                            with patch.object(row_classifier, 'classify_row',
                                              side_effect=RuntimeError('Fictional classification failure')):
                                with self.assertRaises(RuntimeError):
                                    self.store._row_classification_count()
                        else:
                            self.assertEqual(self.store._row_classification_count(), 0)
                    self.assertEqual(len(proxy.cursors), 1)
                    self.assertTrue(proxy.cursors[0].closed)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        proxy.cursors[0].real.fetchone()
                finally:
                    for cursor in proxy.cursors:
                        cursor.real.close()

    def test_logging_failure_does_not_prevent_worker_start(self):
        with patch('builtins.print', side_effect=BrokenPipeError('Fictional closed log')):
            self.start()


if __name__ == '__main__':
    unittest.main()
