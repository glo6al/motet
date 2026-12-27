"""Owner record primitives work with Duplum alone and a declared storage view."""
from contextlib import closing
import sqlite3
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from duplum import owner_api, peer_bridge


class OwnerAPITests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        peer_bridge.shared_schema(self.db)
        self.store = SimpleNamespace(db=self.db, lock=threading.RLock())

    def test_record_preserves_the_storage_snapshot_without_parsing_or_writing(self):
        ident = str(uuid.uuid4())
        self.db.execute('INSERT INTO requests VALUES (?,?)', (ident, 'fictional damaged text'))
        self.db.commit()

        def payload(request_id):
            with closing(self.db.execute('SELECT data FROM requests WHERE id=?', (request_id,))) as cursor:
                return 'clear', cursor.fetchone()

        self.store.reservation = SimpleNamespace(payload=payload)
        before = self.db.total_changes
        self.assertEqual(owner_api.record(self.store, ident), ('clear', ('fictional damaged text',)))
        self.assertEqual(owner_api.record(self.store, str(uuid.uuid4())), ('clear', None))
        self.assertEqual(self.db.total_changes, before)
        self.assertFalse(self.db.in_transaction)

    def test_record_reports_an_unavailable_storage_read_instead_of_absence(self):
        self.store.reservation = SimpleNamespace(payload=lambda request_id: None)
        with patch.object(self.store.reservation, 'payload', side_effect=sqlite3.OperationalError('fixture refusal')):
            with self.assertRaises(owner_api.ReadUnavailable):
                owner_api.record(self.store, str(uuid.uuid4()))

    def test_empty_admission_reads_and_hold_policy_need_no_host_module(self):
        ident = str(uuid.uuid4())
        self.assertEqual(owner_api.peer_ids(self.store, (ident,)), {})
        self.assertEqual(owner_api.launches(self.store, 'x:' + ident, 0), {})
        self.assertIsNone(owner_api.held_acceptance(self.store, ident))
        self.assertFalse(owner_api.release_eligible(self.store, ident))

    def test_missing_admission_is_an_exact_admin_refusal(self):
        with self.assertRaises(peer_bridge.PeerError) as refused:
            owner_api.inspect(self.store, {'transport_id': str(uuid.uuid4())})
        self.assertEqual((refused.exception.status, str(refused.exception)),
                         (404, 'Transport request not found.'))


if __name__ == '__main__':
    unittest.main()
