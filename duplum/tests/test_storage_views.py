"""Passive ownership bindings use fixture objects and two disposable files."""
from dataclasses import FrozenInstanceError
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from duplum import alone, row_classifier, storage, storage_views
from duplum.delivery_records import DeliveryRecords


class NoWork:
    def __getattr__(self, name):
        raise AssertionError('A passive binding must not inspect or use its objects: ' + name)

    def __enter__(self):
        raise AssertionError('A passive binding must not take a lock.')

    def __exit__(self, *args):
        raise AssertionError('A passive binding must not release a lock.')


class StorageViewTests(unittest.TestCase):
    def test_shared_borrows_exact_objects_without_opening_locking_or_sql(self):
        db, lock = NoWork(), NoWork()
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('No open.')), \
                patch.object(threading, 'RLock', side_effect=AssertionError('No new lock.')), \
                patch('builtins.open', side_effect=AssertionError('No file work.')):
            views = storage_views.StorageViews.shared(db, lock)
        self.assertEqual(views.mode, 'shared')
        self.assertIs(views.bridge.db, db)
        self.assertIs(views.bridge.lock, lock)
        self.assertIs(views.host.db, db)
        self.assertIs(views.host.lock, lock)

    def test_split_real_files_keep_host_bytes_and_the_callers_commit_and_rollback(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(os.path.realpath(temporary))
            host = sqlite3.connect(str(root / 'host.sqlite3'))
            bridge = sqlite3.connect(str(root / 'bridge.sqlite3'))
            host_reader = bridge_reader = None
            try:
                for db, text in ((host, 'host sentinel'), (bridge, 'bridge sentinel')):
                    db.execute('CREATE TABLE requests (id TEXT PRIMARY KEY,data TEXT NOT NULL)')
                    db.execute('INSERT INTO requests VALUES (?,?)', ('kept', text))
                    db.commit()
                host_reader = sqlite3.connect(str(root / 'host.sqlite3'))
                bridge_reader = sqlite3.connect(str(root / 'bridge.sqlite3'))
                host_lock, bridge_lock = threading.RLock(), threading.RLock()
                views = storage_views.StorageViews.split(host, host_lock, bridge, bridge_lock)
                self.assertEqual(views.mode, 'split')
                self.assertIs(views.host.db, host)
                self.assertIs(views.host.lock, host_lock)
                self.assertIs(views.bridge.db, bridge)
                self.assertIs(views.bridge.lock, bridge_lock)
                self.assertIsNot(views.host.db, views.bridge.db)
                self.assertIsNot(views.host.lock, views.bridge.lock)
                host_trace, bridge_trace = [], []
                host.set_trace_callback(host_trace.append)
                bridge.set_trace_callback(bridge_trace.append)
                records = DeliveryRecords(views.bridge.db, views.bridge.lock)
                records.replace_request('kept', 'changed delivery')
                self.assertTrue(bridge.in_transaction)
                self.assertFalse(host.in_transaction)
                self.assertEqual(host_trace, [])
                self.assertEqual(bridge_trace, ['BEGIN ', "INSERT OR REPLACE INTO requests VALUES ('kept','changed delivery')"])
                self.assertEqual(bridge_reader.execute('SELECT data FROM requests WHERE id=?', ('kept',)).fetchone(),
                                 ('bridge sentinel',))
                bridge.commit()
                self.assertEqual(bridge_reader.execute('SELECT data FROM requests WHERE id=?', ('kept',)).fetchone(),
                                 ('changed delivery',))
                records.replace_request('kept', 'uncommitted delivery')
                bridge.rollback()
                self.assertEqual(bridge_reader.execute('SELECT data FROM requests WHERE id=?', ('kept',)).fetchone(),
                                 ('changed delivery',))
                self.assertEqual(host_reader.execute('SELECT data FROM requests WHERE id=?', ('kept',)).fetchone(),
                                 ('host sentinel',))
                self.assertEqual(host_trace, [])
            finally:
                for db in (bridge_reader, host_reader, bridge, host):
                    if db is not None:
                        db.close()

    def test_mode_is_explicit_and_never_guessed_from_bindings(self):
        host = storage_views.StorageView(NoWork(), NoWork())
        bridge = storage_views.StorageView(NoWork(), NoWork())
        class TextMode(str):
            pass
        for mode in (None, True, 0, '', 'auto', 'shared ', 'SPLIT', TextMode('split')):
            with self.subTest(mode=mode), self.assertRaises(ValueError):
                storage_views.StorageViews(mode, host, bridge)

    def test_shared_requires_connection_and_lock_identity_separately(self):
        db, lock = NoWork(), NoWork()
        first = storage_views.StorageView(db, lock)
        for other in (storage_views.StorageView(NoWork(), lock),
                      storage_views.StorageView(db, NoWork()),
                      storage_views.StorageView(NoWork(), NoWork())):
            with self.subTest(same_db=other.db is db, same_lock=other.lock is lock), self.assertRaises(ValueError):
                storage_views.StorageViews('shared', first, other)

    def test_split_refuses_either_shared_connection_or_shared_lock(self):
        db, lock, other_db, other_lock = NoWork(), NoWork(), NoWork(), NoWork()
        for host_db, host_lock, bridge_db, bridge_lock in (
                (db, lock, db, other_lock), (db, lock, other_db, lock), (db, lock, db, lock)):
            with self.subTest(same_db=host_db is bridge_db, same_lock=host_lock is bridge_lock), self.assertRaises(ValueError):
                storage_views.StorageViews.split(host_db, host_lock, bridge_db, bridge_lock)

    def test_each_role_requires_a_view_with_both_open_bindings(self):
        good = storage_views.StorageView(NoWork(), NoWork())
        for invalid in (None, object(), SimpleNamespace(db=NoWork(), lock=NoWork()),
                        storage_views.StorageView(None, NoWork()), storage_views.StorageView(NoWork(), None)):
            for role in ('host', 'bridge'):
                with self.subTest(role=role, invalid=type(invalid).__name__), self.assertRaises(ValueError):
                    storage_views.StorageViews('split', invalid if role == 'host' else good,
                                               invalid if role == 'bridge' else good)

    def test_bindings_and_ownership_maps_cannot_be_reassigned(self):
        views = storage_views.StorageViews.shared(NoWork(), NoWork())
        for target, name, value in ((views, 'mode', 'split'), (views, 'host', object()),
                                    (views, 'bridge', object()), (views.host, 'db', object()),
                                    (views.bridge, 'lock', object())):
            with self.subTest(name=name), self.assertRaises(FrozenInstanceError):
                setattr(target, name, value)
        for mapping, key in ((storage_views.ROW_OWNERS, 'peer'),
                             (storage_views.CONTAINER_OWNERS, 'public_projection')):
            with self.subTest(key=key), self.assertRaises(TypeError):
                mapping[key] = 'other'

    def test_ownership_reuses_the_table_map_and_names_every_nonrefused_row_class(self):
        self.assertIs(storage_views.TABLE_MAP, storage.TABLE_MAP)
        expected = {'attachment': 'host', 'legacy': 'host', 'unsent': 'host', 'peer': 'bridge',
                    'owner_codex': 'bridge', 'owner_claude': 'bridge', 'owner_antigravity': 'bridge'}
        self.assertEqual(set(expected), row_classifier.KINDS - {'refuse'})
        self.assertEqual(dict(storage_views.ROW_OWNERS), expected)
        for kind, owner in expected.items():
            with self.subTest(kind=kind):
                self.assertEqual(storage_views.row_owner(kind), owner)
        for kind in ('refuse', 'unknown', '', None):
            with self.subTest(kind=kind), self.assertRaises(KeyError):
                storage_views.row_owner(kind)
        self.assertEqual(storage_views.TABLE_MAP['requests'].owner, 'both')
        for name in ('asks', 'request_fulfillments', 'owner_copies'):
            self.assertEqual(storage_views.TABLE_MAP[name].owner, 'host')
        self.assertEqual(storage_views.TABLE_MAP['owner_admissions'].owner, 'bridge')

    def test_warning_ownership_is_by_container_without_rewriting_delivery_fields(self):
        expected = {'authoritative_delivery_payload': 'bridge', 'host_annotations': 'host',
                    'host_expiry': 'host', 'host_local_unknown': 'host',
                    'fulfilment_evidence': 'host', 'open_journal': 'host', 'public_projection': 'host'}
        self.assertEqual(dict(storage_views.CONTAINER_OWNERS), expected)
        self.assertNotIn('delivery_warning', storage_views.CONTAINER_OWNERS)
        stored = json.dumps({'delivery_warning': 'Stored delivery warning.'})
        copied = json.loads(stored)
        display = dict(copied, delivery_warning=copied['delivery_warning'] + '\nLocal display warning.')
        self.assertEqual(json.loads(stored), {'delivery_warning': 'Stored delivery warning.'})
        self.assertNotEqual(display, copied)
        self.assertEqual(storage_views.CONTAINER_OWNERS['authoritative_delivery_payload'], 'bridge')
        self.assertEqual(storage_views.CONTAINER_OWNERS['public_projection'], 'host')

    def test_alone_views_wait_for_open_and_follow_live_connection_and_lock(self):
        ledger = object.__new__(alone.AloneStore)
        ledger.db, ledger.lock = None, NoWork()
        with self.assertRaises(AttributeError):
            _ = ledger._storage_views
        first_db, first_lock = NoWork(), NoWork()
        ledger.db, ledger.lock = first_db, first_lock
        first = ledger._storage_views
        self.assertIs(first.host.db, first_db)
        self.assertIs(first.bridge.lock, first_lock)
        next_db, next_lock = NoWork(), NoWork()
        ledger.db, ledger.lock = next_db, next_lock
        next_views = ledger._storage_views
        self.assertIs(next_views.host.db, next_db)
        self.assertIs(next_views.bridge.lock, next_lock)
        self.assertIs(first.host.db, first_db)
        ledger.lock = None
        with self.assertRaises(AttributeError):
            _ = ledger._storage_views
        ledger.lock = next_lock
        ledger.db = None
        with self.assertRaises(AttributeError):
            _ = ledger._storage_views

    def test_proof_host_keeps_default_forwarding_absence_and_surface(self):
        db, lock, marker = NoWork(), NoWork(), object()
        store = SimpleNamespace(db=db, lock=lock, state_dir=marker)
        host = alone._Host(store)
        self.assertIs(host.db, db)
        self.assertIs(host.lock, lock)
        self.assertIs(host.state_dir, marker)
        self.assertEqual(host.steered_turns(), ())
        for name in ('available', '_storage_views', 'unknown'):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                getattr(host, name)
        with self.assertRaises(AttributeError):
            host.db = object()
        store.db = None
        self.assertIsNone(host.db)

    def test_proof_host_uses_only_explicit_live_bridge_view_without_io(self):
        class BoundStore:
            def __init__(self):
                self.db, self.lock, self.state_dir = NoWork(), NoWork(), object()
                self.views = storage_views.StorageViews.split(self.db, self.lock, NoWork(), NoWork())

            @property
            def _storage_views(self):
                return self.views

        store = BoundStore()
        host = alone._Host(store)
        with patch.object(sqlite3, 'connect', side_effect=AssertionError('No open.')), \
                patch.object(threading, 'RLock', side_effect=AssertionError('No new lock.')), \
                patch('builtins.open', side_effect=AssertionError('No file work.')):
            self.assertIs(host.db, store.views.bridge.db)
            self.assertIs(host.lock, store.views.bridge.lock)
            self.assertIs(host.state_dir, store.state_dir)
            next_db, next_lock = NoWork(), NoWork()
            store.views = storage_views.StorageViews.split(store.db, store.lock, next_db, next_lock)
            self.assertIs(host.db, next_db)
            self.assertIs(host.lock, next_lock)
        class BrokenStore(BoundStore):
            @property
            def _storage_views(self):
                raise RuntimeError('Binding unavailable.')
        with self.assertRaisesRegex(RuntimeError, 'Binding unavailable'):
            _ = alone._Host(BrokenStore()).db


if __name__ == '__main__':
    unittest.main()
