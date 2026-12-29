"""Fact-only output and exact shared bulk reads through the real host policy."""
from contextlib import contextmanager
from dataclasses import fields
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import attachments_owner_guards as guards
import attachments_owner_marker as marker
import officer_messaging as messaging
from host_protection import HostIdFacts, HostProtection


class RecordingConnection:
    """Record call arguments while leaving actual SQL execution to SQLite."""
    def __init__(self, db):
        self.db, self.calls = db, []

    def execute(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.db.execute(*args, **kwargs)


class HostProtectionContractFollowups(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(cls.temporary.name))
        sessions = root / 'sessions'
        sessions.mkdir()
        try:
            cls.store = messaging.MessagingStore(str(root / 'host'), str(sessions))
        except BaseException:
            cls.temporary.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.store.close()
        finally:
            cls.temporary.cleanup()

    def setUp(self):
        self.db = self.store.db
        with self.store.lock, self.db:
            self.db.execute('DELETE FROM requests')

    def tearDown(self):
        if self.db.in_transaction:
            self.db.rollback()
        with self.store.lock, self.db:
            self.db.execute('DELETE FROM requests')

    @contextmanager
    def backend(self, kind):
        if kind == 'sql':
            if not marker.sqlite_marker_available(self.db):
                self.skipTest('sqlite_marker_available is false; the SQL marker profile is unavailable.')
            with patch.object(self.store, '_uninstalled_payload_state', marker.sqlite_payload_state):
                yield marker.sqlite_payload_state, 'sqlite'
        else:
            with patch.object(guards, 'sqlite_marker_available', return_value=False):
                selected = guards.bind_uninstalled_payload_state(self.db)
            with patch.object(self.store, '_uninstalled_payload_state', selected):
                yield selected, 'lexical'

    def test_real_fact_output_has_only_classifications_and_no_body(self):
        clear = '{"question":"Fictional private body"}'
        protected = '{"attachment_owner_version":1,"question":"Fictional protected body"}'
        with self.store.lock, self.db:
            self.db.executemany('INSERT INTO requests VALUES (?,?)',
                                [('fictional-clear', clear), ('fictional-protected', protected)])
        expected_fields = ('position', 'key', 'retained_link', 'retained_outcome',
                           'alias_present', 'verdict', 'backend')
        self.assertEqual(tuple(field.name for field in fields(HostIdFacts)), expected_fields)
        for kind in ('sql', 'fallback'):
            with self.subTest(profile=kind), self.backend(kind) as (_, backend):
                facts = HostProtection(self.store).classify_request_ids(
                    iter(('fictional-clear', 'fictional-protected', 'fictional-absent')))
                self.assertEqual(facts, (
                    HostIdFacts(0, 'fictional-clear', False, False, True, marker.CLEAR, backend),
                    HostIdFacts(1, 'fictional-protected', False, False, True, marker.MARKER, backend),
                    HostIdFacts(2, 'fictional-absent', False, False, False, marker.CLEAR, backend),
                ))
                for fact in facts:
                    self.assertIs(type(fact), HostIdFacts)
                    self.assertEqual(tuple(vars(fact)), expected_fields)
                    self.assertNotIn(clear, repr(fact))
                    self.assertNotIn(protected, repr(fact))
                self.assertFalse(self.db.in_transaction)

    def test_real_shared_bulk_statement_and_arguments_are_exact(self):
        with self.store.lock, self.db:
            self.db.executemany('INSERT INTO requests VALUES (?,?)',
                                [('fictional-clear', '{"message":"Fictional"}'),
                                 ('fictional-protected', '{"attachment_owner_version":1}')])
        for kind in ('sql', 'fallback'):
            with self.subTest(profile=kind), self.backend(kind) as (selected, _):
                expression = selected('requests.data')
                expected = ('SELECT id,CASE WHEN (' + expression + ')=0 THEN data END,('
                            + expression + ') FROM requests')
                observed = RecordingConnection(self.db)
                with patch.object(self.store, 'db', observed):
                    cursor = HostProtection(self.store).classified_rows(observed)
                    try:
                        self.assertEqual(cursor.fetchall(), [
                            ('fictional-clear', '{"message":"Fictional"}', marker.CLEAR),
                            ('fictional-protected', None, marker.MARKER),
                        ])
                    finally:
                        cursor.close()
                self.assertEqual(observed.calls, [((expected,), {})])
                self.assertFalse(self.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
