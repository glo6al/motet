"""Passive storage bindings preserve the real host's existing shared routes."""
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import PropertyMock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from duplum.host import HOST_CALLS, HOST_MEMBERS
from duplum.storage_views import StorageViews


class CountingLock:
    """Record binding-time locking without depending on a platform lock probe."""
    def __init__(self, original):
        self.original, self.events = original, []

    def acquire(self, *args, **kwargs):
        self.events.append('acquire')
        return self.original.acquire(*args, **kwargs)

    def release(self):
        self.events.append('release')
        return self.original.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self.release()
        return False


class StorageViewHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(os.path.realpath(cls.temporary.name))
        cls.sessions = cls.root / 'sessions'
        cls.sessions.mkdir()
        try:
            cls.store = messaging.MessagingStore(str(cls.root / 'state'), str(cls.sessions))
        except BaseException:
            cls.temporary.cleanup()
            raise

    @classmethod
    def tearDownClass(cls):
        try:
            cls.store.close()
        finally:
            cls.temporary.cleanup()

    def test_default_views_and_proxy_borrow_without_sql_or_locking(self):
        store, host = self.store, self.store.bridge_host
        db, original_lock = store.db, store.lock
        counted = CountingLock(original_lock)
        factory = StorageViews.shared
        for active in (False, True):
            with self.subTest(active_transaction=active):
                if active:
                    db.execute('BEGIN IMMEDIATE')
                before = db.total_changes
                statements = []
                db.set_trace_callback(statements.append)
                try:
                    with patch.object(store, 'lock', counted), \
                            patch.object(StorageViews, 'shared', wraps=factory) as called:
                        views = store._storage_views
                        self.assertIs(views.host, views.bridge)
                        self.assertIs(views.host.db, db)
                        self.assertIs(views.host.lock, counted)
                        self.assertIs(host.db, db)
                        self.assertIs(host.lock, counted)
                        self.assertEqual(called.call_count, 3)
                        for args in called.call_args_list:
                            self.assertEqual(args.args, (db, counted))
                    self.assertEqual(statements, [])
                    self.assertEqual(counted.events, [])
                    self.assertEqual(db.total_changes, before)
                    self.assertEqual(db.in_transaction, active)
                finally:
                    db.set_trace_callback(None)
                    if db.in_transaction:
                        db.rollback()

    def test_real_start_never_binds_before_sqlite_has_opened(self):
        opened, bound = [], []
        connect, factory = sqlite3.connect, StorageViews.shared
        fresh = None

        def connected(*args, **kwargs):
            db = connect(*args, **kwargs)
            opened.append(db)
            return db

        def shared(db, lock):
            self.assertIsNotNone(db)
            self.assertTrue(any(db is candidate for candidate in opened))
            bound.append((db, lock))
            return factory(db, lock)

        try:
            with patch.object(sqlite3, 'connect', side_effect=connected), \
                    patch.object(StorageViews, 'shared', side_effect=shared):
                fresh = messaging.MessagingStore(str(self.root / 'startup-state'), str(self.sessions))
            self.assertTrue(bound)
            self.assertTrue(all(db is fresh.db and lock is fresh.lock for db, lock in bound))
        finally:
            if fresh is not None:
                fresh.close()

    def test_default_forwarding_stays_live_for_replacement_absence_and_none(self):
        store, host = self.store, self.store.bridge_host
        new_db, new_lock = object(), threading.RLock()
        for db, lock in ((new_db, new_lock), (None, new_lock), (new_db, None)):
            with self.subTest(db_is_none=db is None, lock_is_none=lock is None), \
                    patch.object(store, 'db', db), patch.object(store, 'lock', lock):
                self.assertIs(host.db, db)
                self.assertIs(host.lock, lock)
                if db is not None and lock is not None:
                    first, second = store._storage_views, store._storage_views
                    self.assertIs(first.host.db, db)
                    self.assertIs(first.bridge.lock, lock)
                    self.assertIs(second.host.db, db)
                    self.assertIs(second.bridge.lock, lock)
                else:
                    with self.assertRaises(AttributeError):
                        store._storage_views
        with patch.object(store, 'db', new_db):
            del store.db
            with self.assertRaises(AttributeError):
                host.db
            self.assertIs(host.lock, store.lock)
        with patch.object(store, 'lock', new_lock):
            del store.lock
            self.assertIs(host.db, store.db)
            with self.assertRaises(AttributeError):
                host.lock

    def test_default_binding_samples_each_value_once_during_close_interleaving(self):
        store = self.store
        original_db, original_lock = store.db, store.lock
        state, reads = {'db': original_db, 'lock': original_lock}, []

        def read_db():
            reads.append('db')
            return state['db']

        def read_lock():
            reads.append('lock')
            value = state['lock']
            state.update(db=None, lock=None)
            return value

        with patch.object(type(store), 'db', PropertyMock(side_effect=read_db), create=True) as db_read, \
                patch.object(type(store), 'lock', PropertyMock(side_effect=read_lock), create=True) as lock_read:
            views = store._storage_views
            self.assertIs(views.host.db, original_db)
            self.assertIs(views.bridge.lock, original_lock)
            self.assertEqual((db_read.call_count, lock_read.call_count), (1, 1))
        self.assertEqual(reads, ['db', 'lock'])
        self.assertEqual(state, {'db': None, 'lock': None})

    def test_proxy_does_not_treat_other_binding_failures_as_absence(self):
        failure = RuntimeError('Fictional binding unavailable.')

        def unavailable(instance):
            raise failure

        with patch.object(type(self.store), '_storage_views', property(unavailable)):
            for name in ('db', 'lock'):
                with self.subTest(name=name):
                    with self.assertRaises(RuntimeError) as refused:
                        getattr(self.store.bridge_host, name)
                    self.assertIs(refused.exception, failure)

    def test_explicit_passive_binding_selects_proxy_without_rebinding_host(self):
        store, host = self.store, self.store.bridge_host
        host_db, host_lock = store.db, store.lock
        bridge_db, bridge_lock = object(), threading.RLock()
        views = StorageViews.split(host_db, host_lock, bridge_db, bridge_lock)
        # Marker-only fixture: this proves forwarding, not a two-file crossing.
        with patch.object(type(store), '_storage_views', property(lambda instance: views)):
            self.assertIs(host.db, bridge_db)
            self.assertIs(host.lock, bridge_lock)
            self.assertIs(store.db, host_db)
            self.assertIs(store.lock, host_lock)
            self.assertEqual(views.mode, 'split')
        self.assertIs(host.db, host_db)
        self.assertIs(host.lock, host_lock)

    def test_private_binding_adds_no_host_member(self):
        host = self.store.bridge_host
        self.assertEqual(len(HOST_MEMBERS | HOST_CALLS), 14)
        self.assertNotIn('_storage_views', HOST_MEMBERS | HOST_CALLS)
        with self.assertRaises(AttributeError):
            host._storage_views
        self.assertEqual(set(name for name in ('db', 'lock') if name in HOST_MEMBERS), {'db', 'lock'})
        self.assertIsInstance(host.requests, messaging._Requests)
        self.assertIs(host.requests._Requests__store, self.store)
        self.assertIs(host.owner_pin, self.store.owner_pin)
        self.assertIsInstance(host.reservation, messaging._Reservation)
        self.assertIs(host.reservation._Reservation__store, self.store)

    def test_host_fulfilment_projection_never_mutates_delivery_bytes_or_row(self):
        store, db = self.store, self.store.db
        ident, control, native, enrollment = (str(uuid.uuid4()) for _ in range(4))
        agent = 'c:' + native
        row = store._queue_row(agent, {agent: {'name': 'Fictional chat'}}, ident,
                               'Fictional message.', 'Fictional chat', 100.0, (), 'owner',
                               transport={'runtime': 'claude', 'transport': 'claude_mod',
                                          'mod_enrollment': enrollment, 'mod_project': str(self.root)})
        row['delivery_warning'] = 'Stored delivery warning.'
        original, raw = copy.deepcopy(row), json.dumps(row)
        with store.lock, db:
            db.execute('INSERT INTO requests VALUES (?,?)', (ident, raw))
            db.execute('INSERT INTO request_fulfillments VALUES (?,?,?)', (ident, control, 101.0))
        before, statements = db.total_changes, []
        db.set_trace_callback(statements.append)
        try:
            with store.lock:
                result = store._public_request(row)
            self.assertEqual(result['fulfillment'], {'state': 'fulfilled', 'intent': 'pause',
                                                    'via': 'interrupt', 'control_request_id': control})
            self.assertEqual(result['delivery_warning'], 'Stored delivery warning.')
            self.assertNotIn('fulfillment', row)
            self.assertEqual(row, original)
            self.assertEqual(db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone(), (raw,))
            self.assertEqual(db.total_changes, before)
            self.assertFalse(db.in_transaction)
            self.assertFalse(any(sql.lstrip().split(None, 1)[0].upper() in
                                 {'INSERT', 'UPDATE', 'DELETE', 'REPLACE', 'BEGIN', 'COMMIT', 'ROLLBACK',
                                  'CREATE', 'DROP', 'ALTER'} for sql in statements))
        finally:
            db.set_trace_callback(None)
            with store.lock, db:
                db.execute('DELETE FROM request_fulfillments WHERE request_id=?', (ident,))
                db.execute('DELETE FROM requests WHERE id=?', (ident,))


if __name__ == '__main__':
    unittest.main()
