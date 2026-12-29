"""R10-R12/P01 ordered entrances on fixture files, without independent commits."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import test_peer_progress as progress_fixture
import test_native_ordered_regions as locks
from duplum import owner_api, peer_bridge, peer_progress, owner_protocol, row_import, namespace
from duplum.storage_views import StorageViews
from host_protection import HostProtection


class AttemptLock(locks.RankedLock):
    attempt = None

    def current_thread_is_owned(self):
        return self._is_owned()

    def acquire(self, blocking=True, timeout=-1):
        if self.attempt is not None:
            self.attempt()
        return super().acquire(blocking, timeout)


class OwnerProgressOrderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(os.path.realpath(cls.temporary.name))
        sessions = cls.root / 'sessions'
        sessions.mkdir()
        cls.host = messaging.MessagingStore(str(cls.root / 'host'), str(sessions))
        cls.delivery = sqlite3.connect(str(cls.root / 'delivery.sqlite3'), check_same_thread=False)
        peer_bridge.schema(cls.delivery)
        peer_bridge.shared_schema(cls.delivery)
        cls.delivery.commit()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.delivery.close()
            cls.host.close()
        finally:
            cls.temporary.cleanup()

    @contextmanager
    def bound(self, split):
        events, held = [], {}
        h = AttemptLock('H' if split else 'L', 1, held, events)
        d = AttemptLock('D', 2, held, events) if split else h
        db = self.delivery if split else self.host.db
        if split and not db.execute("SELECT 1 FROM sqlite_master WHERE name='owner_admissions'").fetchone():
            owner_protocol.initialize(db)
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute(row_import.HISTORICAL_SQL)
                namespace.schema(db)
        for connection in (self.host.db, self.delivery):
            assert not connection.in_transaction, 'The progress fixture started with an unfinished transaction.'
            with connection:
                for table in ('requests', 'peer_execution_events', 'peer_execution', 'peer_reply_admissions',
                              'shared_bridge_requests', 'peer_requests'):
                    connection.execute('DELETE FROM ' + table)
        views = (StorageViews.split(self.host.db, h, db, d) if split else StorageViews.shared(db, h))
        builder = progress_fixture.ProgressTests('runTest')
        builder.db = db  # The unchanged real fixture builder writes this file.
        _, row = builder.admit(turn='fictional-turn')
        with patch.object(self.host, 'lock', h), \
                patch.object(type(self.host), '_storage_views', property(lambda store: views)):
            try:
                yield self.host.bridge_host, row, views, h, d, events
            finally:
                for connection in (self.host.db, self.delivery):
                    assert not connection.in_transaction, 'The progress fixture left an unfinished transaction.'

    def test_record_and_both_selection_parents_enter_host_before_protected_body(self):
        for split in (False, True):
            for name in ('record', 'held_acceptance', 'release_eligible'):
                with self.subTest(split=split, region=name), self.bound(split) as bound:
                    store, row, views, h, d, events = bound
                    real_payload, calls = self.host._peer_payload, []
                    def payload(ident):
                        self.assertTrue(h._is_owned())
                        self.assertTrue(d._is_owned())
                        calls.append(ident)
                        return real_payload(ident)
                    with patch.object(self.host, '_peer_payload', side_effect=payload):
                        result = getattr(owner_api, name)(store, row['request_id'])
                    self.assertEqual(calls, [row['request_id']])
                    if name == 'record':
                        self.assertEqual(result, ('clear', (json.dumps(row),)))
                    self.assertEqual(events[0], ('enter', 'H' if split else 'L'))
                    self.assertFalse(views.host.db.in_transaction or views.bridge.db.in_transaction)

    def test_shared_record_adds_no_entrance_acquisition(self):
        with self.bound(False) as (store, row, views, h, d, events):
            owner_api.record(store, row['request_id'])
            # Existing owner read lock plus the existing protected wrapper lock.
            self.assertEqual(events, [('enter', 'L'), ('enter', 'L'), ('exit', 'L'), ('exit', 'L')])

    def test_split_record_masks_marked_body_and_does_not_write(self):
        with self.bound(True) as (store, row, views, h, d, events):
            with views.bridge.db:
                views.bridge.db.execute('UPDATE requests SET data=? WHERE id=?',
                    ('{"attachment_owner_version":1,"question":"Fictional protected text"}', row['request_id']))
            before = views.host.db.total_changes, views.bridge.db.total_changes
            state, body = owner_api.record(store, row['request_id'])
            self.assertIn(state, ('conflict', 'uncertain'))
            self.assertIsNone(body)
            self.assertEqual((views.host.db.total_changes, views.bridge.db.total_changes), before)

    def test_early_progress_return_never_asks_for_a_scope_or_lock(self):
        class Untouched:
            def __getattr__(self, name):
                raise AssertionError('Early progress return touched ' + name)
        for row in ({'origin': 'owner'}, {'origin': 'peer', 'bridge_version': 1},
                    {'origin': 'peer', 'bridge_version': 2, 'request_id': 7}):
            self.assertFalse(peer_progress.ensure(Untouched(), row))

    def test_progress_guard_and_savepoint_run_with_both_locks_and_preserve_outer_rollback(self):
        for split in (False, True):
            with self.subTest(split=split), self.bound(split) as (store, row, views, h, d, events):
                real_guard, calls = self.host._attachment_reserved, []
                def guard(ident):
                    self.assertTrue(h._is_owned() and d._is_owned())
                    calls.append(ident)
                    return real_guard(ident)
                with patch.object(self.host, '_attachment_reserved', side_effect=guard):
                    self.assertTrue(peer_progress.ensure(store, row))
                self.assertEqual(calls, [row['request_id']])
                self.assertFalse(views.bridge.db.in_transaction)
                empty = peer_progress.load(views.bridge.db, row['request_id'])
                views.bridge.db.execute('BEGIN IMMEDIATE')
                with patch.object(self.host, '_peer_progress_clock', lambda: progress_fixture.CREATED + 5, create=True):
                    self.assertTrue(peer_progress.observe(store, row, 'started'))
                self.assertTrue(views.bridge.db.in_transaction)
                views.bridge.db.rollback()
                self.assertEqual(peer_progress.load(views.bridge.db, row['request_id']), empty)

    def test_progress_reserved_unavailable_and_lost_outer_transaction_keep_their_exact_outcomes(self):
        for kind in ('reserved', 'unavailable', 'lost_outer'):
            with self.subTest(kind=kind), self.bound(True) as (store, row, views, h, d, events):
                error = sqlite3.OperationalError('Fictional whole transaction abort.')
                def guard(ident):
                    self.assertTrue(h._is_owned() and d._is_owned())
                    if kind == 'reserved':
                        return True
                    if kind == 'lost_outer':
                        views.bridge.db.rollback()
                    raise error
                before = views.bridge.db.total_changes
                statements = []
                views.bridge.db.set_trace_callback(statements.append)
                try:
                    with patch.object(self.host, '_attachment_reserved', side_effect=guard):
                        if kind == 'lost_outer':
                            views.bridge.db.execute('BEGIN IMMEDIATE')
                            with self.assertRaises(sqlite3.OperationalError) as raised:
                                peer_progress.ensure(store, row)
                            self.assertIs(raised.exception, error)
                            self.assertFalse(views.bridge.db.in_transaction)
                        else:
                            self.assertFalse(peer_progress.ensure(store, row))
                    self.assertEqual(views.bridge.db.total_changes, before)
                    self.assertFalse(any(sql.startswith('SAVEPOINT') for sql in statements))
                finally:
                    views.bridge.db.set_trace_callback(None)

    def test_progress_failure_rolls_back_and_releases_only_its_named_savepoint(self):
        with self.bound(True) as (store, row, views, h, d, events):
            statements = []
            views.bridge.db.execute('BEGIN IMMEDIATE')
            views.bridge.db.set_trace_callback(statements.append)
            try:
                with patch.object(peer_progress, '_snapshot', side_effect=peer_progress.ProgressError('Fictional progress failure.')):
                    self.assertFalse(peer_progress.ensure(store, row))
                self.assertTrue(views.bridge.db.in_transaction)
                saves = [sql for sql in statements if sql.startswith('SAVEPOINT ')]
                self.assertEqual(len(saves), 1)
                point = saves[0].split(' ', 1)[1]
                self.assertEqual([sql for sql in statements if sql.startswith(('SAVEPOINT ', 'ROLLBACK ', 'RELEASE '))],
                    ['SAVEPOINT ' + point, 'ROLLBACK TO SAVEPOINT ' + point, 'RELEASE SAVEPOINT ' + point])
            finally:
                views.bridge.db.set_trace_callback(None)
                views.bridge.db.rollback()

    def test_unqualified_delivery_only_parent_is_not_repaired_late_by_either_helper(self):
        with self.bound(True) as (store, row, views, h, d, events):
            with d:
                with self.assertRaisesRegex(AssertionError, 'First host acquisition below delivery'):
                    owner_api.record(store, row['request_id'])
                with self.assertRaisesRegex(AssertionError, 'First host acquisition below delivery'):
                    peer_progress.ensure(store, row)
            self.assertFalse(views.host.db.in_transaction or views.bridge.db.in_transaction)

    def test_owned_record_parents_and_concurrent_point_read_do_not_form_the_reviewed_cycle(self):
        for name in ('record', 'held_acceptance', 'release_eligible'):
            with self.subTest(parent=name), self.bound(True) as (store, row, views, h, d, events):
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        protection = HostProtection(self.host, views)
                        real_payload = self.host._peer_payload
                        entered, attempted, release = threading.Event(), threading.Event(), threading.Event()
                        errors, results = [], []
                        target = [None]
                        def wait(event, label):
                            if not event.wait(3):
                                raise AssertionError('Bounded protected-read wait expired: ' + label)
                        def payload(ident):
                            self.assertTrue(h._is_owned() and d._is_owned())
                            entered.set()
                            wait(release, 'release first parent')
                            return real_payload(ident)
                        def attempt():
                            if threading.current_thread() is target[0] and not attempted.is_set():
                                got = h.inner.acquire(False)
                                if got:
                                    h.inner.release()
                                    raise AssertionError('The protected parent lost H before its body read.')
                                attempted.set()
                        def guarded(call):
                            try:
                                results.append(call())
                            except BaseException as error:
                                errors.append(error)
                                entered.set(); attempted.set(); release.set()
                        first = threading.Thread(target=lambda: guarded(lambda: getattr(owner_api, name)(store, row['request_id'])), daemon=True)
                        second = threading.Thread(target=lambda: guarded(lambda: protection.point(row['request_id'])), daemon=True)
                        target[0] = second
                        h.attempt = attempt
                        try:
                            with patch.object(self.host, '_peer_payload', side_effect=payload):
                                first.start()
                                wait(entered, 'first protected parent')
                                second.start()
                                wait(attempted, 'other point read attempted H')
                                release.set()
                                first.join(3); second.join(3)
                        finally:
                            release.set()
                            h.attempt = None
                            for thread in (first, second):
                                if thread.ident is not None:
                                    thread.join(3)
                        self.assertFalse(first.is_alive(), 'Protected parent did not stop.')
                        self.assertFalse(second.is_alive(), 'Concurrent point read did not stop.')
                        self.assertEqual(errors, [], repr(errors))
                        self.assertEqual(len(results), 2)


    def test_host_first_holder_can_take_delivery_while_each_owned_parent_waits_for_host(self):
        for name in ('record', 'held_acceptance', 'release_eligible', 'ensure'):
            with self.subTest(parent=name), self.bound(True) as (store, row, views, h, d, events):
                for iteration in range(20):
                    with self.subTest(iteration=iteration):
                        attempted, finished = threading.Event(), threading.Event()
                        errors, results, actor = [], [], [None]
                        def before_host():
                            if threading.current_thread() is actor[0] and not attempted.is_set():
                                attempted.set()
                                self.assertFalse(d._is_owned(),
                                    name + ' kept D before asking for its first H.')
                        def invoke():
                            try:
                                call = (lambda: peer_progress.ensure(store, row)) if name == 'ensure' else (
                                    lambda: getattr(owner_api, name)(store, row['request_id']))
                                results.append(call())
                            except BaseException as error:
                                errors.append(error)
                                attempted.set()
                            finally:
                                finished.set()
                        thread = threading.Thread(target=invoke, daemon=True)
                        actor[0] = thread
                        h.attempt = before_host
                        try:
                            with h:
                                thread.start()
                                self.assertTrue(attempted.wait(3),
                                    name + ' did not reach its bounded first-H wait.')
                                self.assertFalse(finished.is_set(),
                                    name + ' finished while the host-first holder still owned H.')
                                # The H holder next asks for D: the old cycle.
                                with d:
                                    self.assertTrue(h._is_owned() and d._is_owned())
                            thread.join(3)
                        finally:
                            h.attempt = None
                            if thread.ident is not None:
                                thread.join(3)
                        self.assertFalse(thread.is_alive(), name + ' did not stop after H was released.')
                        self.assertEqual(errors, [], repr(errors))
                        self.assertEqual(len(results), 1)
                        if name == 'record':
                            self.assertEqual(results[0], ('clear', (json.dumps(row),)))
                        elif name == 'ensure':
                            self.assertTrue(results[0])
                        self.assertFalse(views.host.db.in_transaction or views.bridge.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
