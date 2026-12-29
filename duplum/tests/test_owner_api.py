"""Owner record primitives work with Duplum alone and a declared storage view."""
from contextlib import closing, nullcontext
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
        self.store = SimpleNamespace(db=self.db, lock=threading.RLock(),
                                     reservation=SimpleNamespace(host_scope=nullcontext))

    def test_record_preserves_the_storage_snapshot_without_parsing_or_writing(self):
        ident = str(uuid.uuid4())
        self.db.execute('INSERT INTO requests VALUES (?,?)', (ident, 'fictional damaged text'))
        self.db.commit()

        def payload(request_id):
            with closing(self.db.execute('SELECT data FROM requests WHERE id=?', (request_id,))) as cursor:
                return 'clear', cursor.fetchone()

        self.store.reservation = SimpleNamespace(payload=payload, host_scope=nullcontext)
        before = self.db.total_changes
        self.assertEqual(owner_api.record(self.store, ident), ('clear', ('fictional damaged text',)))
        self.assertEqual(owner_api.record(self.store, str(uuid.uuid4())), ('clear', None))
        self.assertEqual(self.db.total_changes, before)
        self.assertFalse(self.db.in_transaction)

    def test_record_propagates_a_database_error_without_reinterpreting_it(self):
        self.store.reservation = SimpleNamespace(payload=lambda request_id: None, host_scope=nullcontext)
        error = sqlite3.OperationalError('fixture refusal')
        with patch.object(self.store.reservation, 'payload', side_effect=error):
            with self.assertRaises(sqlite3.OperationalError) as refused:
                owner_api.record(self.store, str(uuid.uuid4()))
        self.assertIs(refused.exception, error)

    def read_calls(self):
        ident = str(uuid.uuid4())
        self.store.reservation = SimpleNamespace(payload=lambda request_id: None, host_scope=nullcontext)
        mods = SimpleNamespace(setup_present=lambda: False)
        return (
            ('record', self.store.reservation, 'payload', lambda: owner_api.record(self.store, ident)),
            ('peer_ids', peer_bridge, 'transport_metadata', lambda: owner_api.peer_ids(self.store, (ident,))),
            ('launches', peer_bridge, 'transport_metadata', lambda: owner_api.launches(self.store, 'x:' + ident, 0)),
            ('waiting_items', owner_api, '_waiting', lambda: owner_api.waiting_items(self.store, 0)),
            ('claude_setup_present', mods, 'setup_present', lambda: owner_api.claude_setup_present(mods)),
        )

    def test_named_reads_preserve_every_non_missing_table_exception(self):
        for error in (sqlite3.OperationalError('database is locked'), sqlite3.DatabaseError('fixture fault'),
                      OSError('fixture fault'), ValueError('fixture fault'), TypeError('fixture fault'),
                      KeyError('fixture fault')):
            for name, target, attribute, call in self.read_calls():
                with self.subTest(read=name, error=type(error).__name__), \
                        patch.object(target, attribute, side_effect=error):
                    with self.assertRaises(type(error)) as refused:
                        call()
                    self.assertIs(refused.exception, error)

    def test_only_a_missing_table_becomes_read_unavailable(self):
        for name, target, attribute, call in self.read_calls():
            error = sqlite3.OperationalError('no such table: fictional_missing_table')
            with self.subTest(read=name), patch.object(target, attribute, side_effect=error):
                with self.assertRaises(owner_api.ReadUnavailable) as refused:
                    call()
                self.assertIs(refused.exception.__cause__, error)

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
