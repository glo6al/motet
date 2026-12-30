"""Explicit split request writers on disposable real H/D files.

One pooled store pair and observer serve the ordinary boundary cases. At most
one helper thread is started, solely to prove a thread-local marker grants no
authority to another thread; it performs no SQLite operation. Every join and
SQLite busy wait is bounded. No process, provider, server or live state is used.
"""
from contextlib import ExitStack, closing, contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import attachments_owner_guards as guards
import test_antigravity_ordered_regions as antigravity_fixture
import test_split_request_storage as request_fixture
import test_split_retention as retention_fixture
from test_owner_intents import fixture as native_fixture, native_supported
from host_protection import HostProtection
from duplum import owner_protocol, peer_bridge, row_import
from duplum.host import RequestStorageError, REQUEST_LAYOUT_UNAVAILABLE
from duplum.owner_records import OwnerOperations
from duplum.split_requests import SplitNotReady
from duplum.storage_views import StorageViews


def snapshot(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


@contextmanager
def selected(store, views, entry=None):
    original = type(store)._storage_views
    with ExitStack() as stack:
        stack.enter_context(patch.object(type(store), '_storage_views', property(
            lambda current: views if current is store else original.__get__(current, type(current)))))
        stack.enter_context(patch.object(store, '_split_requests_entry', entry))
        stack.enter_context(patch.object(store, '_split_request_writer', None, create=True))
        yield


class SplitRequestWriterTests(unittest.TestCase):
    prepared_owner = retention_fixture.SplitRetentionTests.prepared_owner
    owner = retention_fixture.SplitRetentionTests.owner

    @classmethod
    def setUpClass(cls):
        retention_fixture.SplitRetentionTests.setUpClass.__func__(cls)
        cls.other_store = messaging.MessagingStore(str(cls.root / 'other-host'), str(cls.root / 'sessions'))

    @classmethod
    def tearDownClass(cls):
        try:
            cls.other_store.close()
        finally:
            retention_fixture.SplitRetentionTests.tearDownClass.__func__(cls)

    def setUp(self):
        retention_fixture.SplitRetentionTests.setUp(self)
        self.bindings = ExitStack()
        self.bindings.enter_context(selected(self.store, self.views, self.entry))
        self.observer = self.bindings.enter_context(closing(sqlite3.connect(str(self.delivery_path), timeout=.02)))
        self.host_before = snapshot(self.store.db)

    def tearDown(self):
        try:
            self.assertFalse(self.observer.in_transaction, 'The observer retained a read transaction.')
            self.assertFalse(getattr(self.store._split_request_writer, 'active', False),
                             'The split writer leaked its thread marker.')
        finally:
            if self.observer.in_transaction:
                self.observer.rollback()
            self.bindings.close()
            retention_fixture.SplitRetentionTests.tearDown(self)

    def observed(self, ident):
        body = self.observer.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()
        binding = self.observer.execute('SELECT rev FROM owner_admissions WHERE id=?', (ident,)).fetchone()
        changes = self.observer.execute('SELECT seq,rev,kind FROM owner_changes WHERE id=? ORDER BY seq',
                                        (ident,)).fetchall()
        return (None if body is None else json.loads(body[0]), binding, changes)

    def idle(self):
        self.assertFalse(self.store.db.in_transaction, 'The split request writer opened H.')
        self.assertFalse(self.delivery.in_transaction, 'The split request writer did not settle D.')
        self.assertEqual(snapshot(self.store.db), self.host_before, 'The split request writer changed H.')

    def change(self, row, suffix='updated'):
        return dict(copy.deepcopy(row), state='answered', launched=True, reply='A fictional ' + suffix + ' answer.')

    def test_split_writer_reserves_d_before_yield_and_commits_only_on_exit(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        with patch.object(self.store, '_history_outcome',
                          side_effect=AssertionError('A participant save invoked the history callback.')), \
                self.store.bridge_host.requests.writer() as proof:
            self.assertIsNone(proof)
            self.assertTrue(self.h._is_owned() and self.d._is_owned(), 'The writer lacks ordered H/D ownership.')
            self.assertFalse(self.store.db.in_transaction)
            self.assertTrue(self.delivery.in_transaction, 'The writer did not BEGIN before its body.')
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    self.observer.execute('BEGIN IMMEDIATE')
            finally:
                if self.observer.in_transaction:
                    self.observer.rollback()
            changed = self.change(row)
            self.assertEqual(self.store.bridge_host.requests.save(changed, commit=False), 'saved')
            self.assertEqual(self.observed(identity.id), before, 'The participant committed before writer exit.')
        after = self.observed(identity.id)
        self.assertEqual(after[0], changed)
        self.assertEqual(after[1], (before[1][0] + 1,))
        self.assertEqual(len(after[2]), len(before[2]) + 1)
        self.idle()

    def test_body_error_rolls_back_the_real_participant_and_clears_its_marker(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        failure = RuntimeError('Fictional writer body failure.')
        with self.assertRaises(RuntimeError) as caught:
            with self.store.bridge_host.requests.writer():
                self.store.bridge_host.requests.save(self.change(row), commit=False)
                raise failure
        self.assertIs(caught.exception, failure)
        self.assertEqual(self.observed(identity.id), before)
        with self.assertRaises(SplitNotReady):
            self.store._save(self.change(row), commit=False)
        with self.store.bridge_host.requests.writer():
            self.store.bridge_host.requests.save(self.change(row), commit=False)
        self.assertEqual(self.observed(identity.id)[0], self.change(row))
        self.idle()

    def test_begin_error_after_reservation_rolls_back_and_never_sets_a_live_marker(self):
        begin = OwnerOperations.begin_transaction
        failure = sqlite3.OperationalError('Fictional failure after the real BEGIN.')
        def interrupted(operations, write):
            result = begin(operations, write)
            if operations.db is self.delivery:
                raise failure
            return result
        with patch.object(OwnerOperations, 'begin_transaction', interrupted):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                with self.store.bridge_host.requests.writer():
                    self.fail('An interrupted BEGIN reached the writer body.')
        self.assertIs(caught.exception, failure)
        self.assertFalse(getattr(self.store._split_request_writer, 'active', False))
        self.idle()

    def test_existing_h_or_d_writer_is_preserved_without_begin_commit_or_rollback(self):
        for side in ('H', 'D'):
            with self.subTest(side=side):
                db = self.store.db if side == 'H' else self.delivery
                row = self.prepared_owner()
                with self.h, self.d:
                    db.execute('BEGIN IMMEDIATE')
                    db.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], json.dumps(row)))
                    before = snapshot(db)
                    statements = []
                    self.delivery.set_trace_callback(statements.append)
                    try:
                        with ExitStack() as scopes:
                            if side == 'H':
                                def forbidden_guard_read():
                                    self.fail('The writer read the host guard inside a foreign H transaction.')
                                guard = SimpleNamespace(**{name: forbidden_guard_read for name in
                                    ('require_unshadowed', 'require_schema', 'require_neutral')})
                                scopes.enter_context(patch.object(self.store, '_attachment_guard', guard))
                            with self.assertRaises(RequestStorageError) as caught:
                                with self.store.bridge_host.requests.writer():
                                    self.fail('The writer adopted a foreign ' + side + ' transaction.')
                        self.assertEqual(str(caught.exception), REQUEST_LAYOUT_UNAVAILABLE)
                        self.assertEqual(statements, [], 'The refused entry touched D before rejecting the caller writer.')
                        self.assertEqual(snapshot(db), before, 'Refusal changed or settled another caller writer.')
                        if side == 'D':
                            self.assertIsNone(self.observer.execute('SELECT id FROM requests WHERE id=?',
                                                                   (row['request_id'],)).fetchone())
                    finally:
                        self.delivery.set_trace_callback(None)
                        db.rollback()
        # SQLite total_changes includes the fixture's rolled-back H insert.
        # Exactly that one setup write, and no writer-under-test H write, is allowed.
        self.assertEqual(self.store.db.total_changes, self.host_before[1] + 1)
        self.host_before = self.host_before[0], self.host_before[1] + 1, False
        self.idle()

    def test_d_only_entry_refuses_before_a_first_h_acquisition(self):
        with self.d:
            with self.assertRaises(RequestStorageError):
                with self.store.bridge_host.requests.writer():
                    self.fail('A D-only caller entered the split writer.')
        self.idle()

    def test_guard_that_opens_h_is_refused_before_any_d_transaction(self):
        def opens_h():
            self.store.db.execute('BEGIN IMMEDIATE')
        guard = SimpleNamespace(require_unshadowed=lambda: None, require_schema=lambda: None,
                                require_neutral=opens_h)
        statements = []
        self.delivery.set_trace_callback(statements.append)
        try:
            with patch.object(self.store, '_attachment_guard', guard):
                with self.assertRaises(RequestStorageError):
                    with self.store.bridge_host.requests.writer():
                        self.fail('The guard opened H but the writer still began D.')
            self.assertTrue(self.store.db.in_transaction, 'The writer settled the guard-owned H transaction.')
            self.assertEqual(statements, [], 'The writer began D after a guard opened H.')
        finally:
            self.delivery.set_trace_callback(None)
            self.store.db.rollback()
        self.idle()

    def test_nested_writer_refusal_preserves_the_outer_transaction_and_marker(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        with self.store.bridge_host.requests.writer():
            self.store.bridge_host.requests.save(self.change(row, 'first'), commit=False)
            with self.assertRaises(RequestStorageError):
                with self.store.bridge_host.requests.writer():
                    self.fail('A nested writer adopted the outer transaction.')
            self.assertTrue(self.delivery.in_transaction)
            self.assertTrue(self.store._split_request_writer.active)
            self.assertEqual(self.observed(identity.id), before)
            final = self.change(row, 'second')
            self.store.bridge_host.requests.save(final, commit=False)
        self.assertEqual(self.observed(identity.id)[0], final)
        self.idle()

    def test_commit_false_requires_this_stores_marker_not_merely_owned_locks_and_d_writer(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        with self.h, self.d:
            self.delivery.execute('BEGIN IMMEDIATE')
            try:
                with self.assertRaises(SplitNotReady):
                    self.store._save(self.change(row), commit=False)
                self.assertTrue(self.delivery.in_transaction)
                self.assertEqual(self.observed(identity.id), before)
            finally:
                self.delivery.rollback()
        with self.assertRaises(SplitNotReady):
            self.store._save(self.change(row), commit=False)
        with self.store.bridge_host.requests.writer():
            # Another real store has no active marker even while this one does.
            other = self.other_store
            other_views = StorageViews.split(other.db, other.lock, self.delivery, self.d)
            original = type(self.store)._storage_views
            with patch.object(type(self.store), '_storage_views', property(
                    lambda current: other_views if current is other else original.__get__(current, type(current)))):
                with self.assertRaises(SplitNotReady):
                    other._save(self.change(row), commit=False)
                self.assertIsNone(other._split_request_writer)
                self.assertFalse(other.db.in_transaction)
            calls, failures = [], []
            def other_thread():
                try:
                    self.store._save(self.change(row), commit=False)
                except SplitNotReady:
                    calls.append('refused')
                except BaseException as error:
                    failures.append(error)
            thread = threading.Thread(target=other_thread, daemon=True)
            self.addCleanup(thread.join, 2)
            thread.start(); thread.join(1)
            self.assertFalse(thread.is_alive(), 'The inactive thread entered a blocking storage path.')
            if failures:
                raise failures[0]
            self.assertEqual(calls, ['refused'])
            self.assertEqual(self.observed(identity.id), before)
        self.idle()

    def test_real_reader_refused_commit_rolls_back_then_a_fresh_writer_succeeds(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        self.observer.execute('BEGIN')
        self.observer.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone()
        try:
            with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'):
                with self.store.bridge_host.requests.writer():
                    self.store.bridge_host.requests.save(self.change(row), commit=False)
            self.assertFalse(self.delivery.in_transaction, 'A refused COMMIT left the D writer open.')
            self.assertFalse(self.store._split_request_writer.active)
        finally:
            self.observer.rollback()
        self.assertEqual(self.observed(identity.id), before, 'The refused COMMIT retained partial participant writes.')
        with self.store.bridge_host.requests.writer():
            changed = self.change(row)
            self.store.bridge_host.requests.save(changed, commit=False)
        self.assertEqual(self.observed(identity.id)[0], changed)
        self.idle()

    def test_lost_commit_answer_preserves_one_saved_revision_and_clears_the_marker(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        changed = self.change(row)
        commit = OwnerOperations.commit_transaction
        failure = sqlite3.OperationalError('Fictional lost D commit answer.')
        def lost(operations):
            commit(operations)
            if operations.db is self.delivery:
                raise failure
        with patch.object(OwnerOperations, 'commit_transaction', lost):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                with self.store.bridge_host.requests.writer():
                    self.store.bridge_host.requests.save(changed, commit=False)
        self.assertIs(caught.exception, failure)
        after = self.observed(identity.id)
        self.assertEqual(after[0], changed)
        self.assertEqual(after[1], (before[1][0] + 1,))
        self.assertFalse(self.store._split_request_writer.active)
        with self.store.bridge_host.requests.writer():
            self.store.bridge_host.requests.save(changed, commit=False)
        self.assertEqual(self.observed(identity.id), after, 'Retry revised an already committed identical row.')
        self.idle()

    def test_every_non_saved_participant_outcome_undoes_earlier_real_writes(self):
        original = self.entry.write_in
        for outcome in ('refused', 'not_saved', 'pruned', 'unchanged', None, 'unlisted'):
            with self.subTest(outcome=outcome):
                identity, row = self.owner()
                before = self.observed(identity.id)
                calls = []
                def result(value, **kwargs):
                    calls.append(value)
                    return original(value, **kwargs) if len(calls) == 1 else outcome
                with patch.object(self.entry, 'write_in', result), self.assertRaises(RequestStorageError):
                    with self.store.bridge_host.requests.writer():
                        self.store.bridge_host.requests.save(self.change(row), commit=False)
                        self.store.bridge_host.requests.save(self.change(row, 'later'), commit=False)
                self.assertEqual(len(calls), 2)
                self.assertEqual(self.observed(identity.id), before)
        self.idle()

    def test_participant_save_rejects_admission_callbacks_without_calling_them(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        calls = []
        with self.assertRaises(SplitNotReady):
            with self.store.bridge_host.requests.writer():
                self.store._save(self.change(row), commit=False, admission=lambda: calls.append(True))
        self.assertEqual(calls, [])
        self.assertEqual(self.observed(identity.id), before)
        self.idle()

    def test_participant_unavailable_has_the_fixed_error_and_rolls_back_earlier_writes(self):
        identity, row = self.owner()
        before = self.observed(identity.id)
        original = self.entry.write_in
        calls = []
        def unavailable(value, **kwargs):
            calls.append(value)
            if len(calls) == 2:
                raise SplitNotReady()
            return original(value, **kwargs)
        with patch.object(self.entry, 'write_in', unavailable):
            with self.assertRaises(RequestStorageError) as caught:
                with self.store.bridge_host.requests.writer():
                    self.store.bridge_host.requests.save(self.change(row), commit=False)
                    self.store.bridge_host.requests.save(self.change(row, 'later'), commit=False)
        self.assertEqual(str(caught.exception), REQUEST_LAYOUT_UNAVAILABLE)
        self.assertTrue(caught.exception.__suppress_context__)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.observed(identity.id), before)
        self.idle()


class SplitNativeRequestWriterTests(unittest.TestCase):
    @unittest.skipUnless(native_supported(), 'Native attachment markers are unavailable.')
    def test_real_native_guard_checks_are_read_only_and_each_rejection_precedes_d_begin(self):
        with native_fixture(guarded=True) as f:
            peer_bridge.shared_schema(f.bridge_db); f.bridge_db.commit()
            with f.bridge_db:
                f.bridge_db.execute('CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL,class TEXT NOT NULL)')
                f.bridge_db.execute(row_import.HISTORICAL_SQL)
            f.bridge.lock = request_fixture.BoundedRankedLock('D-native-writer', 2)
            views = StorageViews.split(f.store.db, f.store.lock, f.bridge_db, f.bridge.lock)
            row = f.row(); identity = owner_protocol.Identity(row)
            f.bridge.admit(identity, now=f.now)
            guard = f.store._attachment_guard
            self.assertIs(f.native.guard, guard)
            calls = []
            with selected(f.store, views), ExitStack() as stack:
                for name in ('require_unshadowed', 'require_schema', 'require_neutral'):
                    original = getattr(guard, name)
                    def checked(*args, _name=name, _original=original, **kwargs):
                        self.assertFalse(f.store.db.in_transaction, 'A guard check ran inside H writer.')
                        calls.append(_name)
                        return _original(*args, **kwargs)
                    stack.enter_context(patch.object(guard, name, checked))
                stack.enter_context(patch.object(f.native, 'ordinary_writer',
                    side_effect=AssertionError('Split opened the native H writer.')))
                before = snapshot(f.store.db)
                with f.store.bridge_host.requests.writer() as proof:
                    self.assertIsNone(proof)
                    self.assertFalse(f.store.db.in_transaction)
                    self.assertTrue(f.bridge_db.in_transaction)
                    f.store.bridge_host.requests.save(dict(row, state='answered', launched=True, reply='A fictional native result.'),
                                                     commit=False)
                self.assertEqual(snapshot(f.store.db), before)
                for damaged in ('shadow', 'schema', 'permit'):
                    with self.subTest(damaged=damaged):
                        # Prime the real schema cache before changing only the
                        # permit, so require_schema cannot mask a missing
                        # explicit require_neutral call in the writer.
                        guard.require_schema(); guard.require_neutral()
                        trigger = None
                        if damaged == 'shadow':
                            f.store.db.execute('CREATE TEMP TABLE owner_attachment_links (fictional INTEGER)')
                        elif damaged == 'schema':
                            trigger = next(item for item in f.store.db.execute(
                                "SELECT name,sql FROM sqlite_master WHERE type='trigger'")
                                if item[0].startswith(guards.TRIGGER_PREFIX))
                            f.store.db.execute('DROP TRIGGER "' + trigger[0].replace('"', '""') + '"')
                        else:
                            with f.store.db:
                                f.store.db.execute('UPDATE owner_attachment_payload_permit SET verb=\'I\' WHERE slot=1')
                        before = f.store.db.total_changes, f.store.db.in_transaction
                        statements = []; f.bridge_db.set_trace_callback(statements.append)
                        try:
                            with self.assertRaises(RequestStorageError):
                                with f.store.bridge_host.requests.writer():
                                    self.fail('A damaged real host guard yielded the D writer.')
                            self.assertEqual(statements, [], 'Guard rejection reached a D statement.')
                            self.assertEqual((f.store.db.total_changes, f.store.db.in_transaction), before)
                            self.assertFalse(f.bridge_db.in_transaction)
                        finally:
                            f.bridge_db.set_trace_callback(None)
                            if damaged == 'shadow':
                                f.store.db.execute('DROP TABLE temp.owner_attachment_links')
                            elif damaged == 'schema':
                                f.store.db.execute(trigger[1])
                            else:
                                with f.store.db:
                                    f.store.db.execute('UPDATE owner_attachment_payload_permit SET verb=\'-\' WHERE slot=1')
                self.assertEqual(calls[:3], ['require_unshadowed', 'require_schema', 'require_neutral'])
                self.assertFalse(f.store.db.in_transaction or f.bridge_db.in_transaction)


class SplitAntigravityExpiryWriterTests(unittest.TestCase):
    def test_real_poll_expiry_after_its_initial_tick_joins_the_one_d_writer(self):
        with antigravity_fixture.antigravity_fixture(True, 'AG03') as f:
            path = next(item[2] for item in f.db.execute('PRAGMA database_list') if item[1] == 'main')
            with closing(sqlite3.connect(path, timeout=.02)) as observer:
                before = json.loads(observer.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()[0])
                host_before = snapshot(f.store.db)
                real_tick, real_write = f.service.tick, f.store._split_requests.write_in
                ticks, saves = [], []
                def tick():
                    real_tick()
                    ticks.append(True)
                    self.assertEqual(json.loads(f.db.execute('SELECT data FROM requests WHERE id=?',
                                                            (f.ident,)).fetchone()[0]), before)
                    f.case.now = before['created'] + 901
                    f.case.age_log()
                def write(value, **kwargs):
                    self.assertFalse(f.store.db.in_transaction)
                    self.assertTrue(f.db.in_transaction, 'Expiry save escaped the request writer.')
                    self.assertEqual(json.loads(observer.execute('SELECT data FROM requests WHERE id=?',
                                                                (f.ident,)).fetchone()[0]), before)
                    result = real_write(value, **kwargs)
                    saves.append(result)
                    self.assertEqual(json.loads(observer.execute('SELECT data FROM requests WHERE id=?',
                                                                (f.ident,)).fetchone()[0]), before)
                    return result
                with patch.object(f.service, 'tick', tick), patch.object(f.store._split_requests, 'write_in', write):
                    self.assertIsNone(f.service.poll(), 'An expired request received a handout.')
                self.assertEqual(ticks, [True])
                self.assertEqual(saves, ['saved'], 'The in-writer expiry save was not reached exactly once.')
                saved = json.loads(observer.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()[0])
                self.assertEqual((saved['state'], saved['launched'], saved['execution_outcome']),
                                 ('failed', False, 'dropped'))
                self.assertEqual(saved['error'], 'The message expired before delivery.')
                self.assertEqual(observer.execute('SELECT id FROM antigravity_message_claims WHERE id=?',
                                                  (f.ident,)).fetchall(), [])
                self.assertEqual(snapshot(f.store.db), host_before)
                self.assertFalse(f.store.db.in_transaction or f.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
