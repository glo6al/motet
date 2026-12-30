"""Dormant request ownership on two real fixture files; no provider is started."""
from contextlib import closing, contextmanager
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from host_protection import HostProtection
from attachments_owner_transport import OrdinaryChanges
from duplum import owner_protocol, peer_bridge, peer_lifecycle, peer_progress, row_import
from duplum.namespace import Namespace
from duplum.storage_views import StorageViews
from duplum.split_requests import SplitRequestStore, SplitNotReady
from split_fixture_support import split_partition, committed_row, admit_fixture_owner_row, progress_entry_probe
from test_owner_intents import fixture as intent_fixture, native_supported
import test_peer_progress as progress_fixture

NOW = 2_000_000_000.0


def uid():
    return str(uuid.uuid4())


class BoundedRankedLock:
    """Track recursive rank portably; a bad order or long wait fails by name."""
    thread_state = threading.local()
    def __init__(self, name, rank):
        self.name, self.rank, self.raw = name, rank, threading.RLock()
        self.depth = {}
        self.events = []
    def acquire(self, blocking=True, timeout=-1):
        ident = threading.get_ident()
        held = getattr(self.thread_state, 'held', [])
        if not self.depth.get(ident) and any(lock.rank > self.rank for lock in held):
            raise AssertionError('Split request lock order must be H before D.')
        result = self.raw.acquire(False) if not blocking else self.raw.acquire(True, 2 if timeout < 0 else min(timeout, 2))
        if not result:
            if blocking:
                raise AssertionError('Bounded split request lock wait expired: ' + self.name)
            return False
        self.depth[ident] = self.depth.get(ident, 0) + 1
        self.thread_state.held = [*held, self]
        self.events.append(('enter', self.name))
        return True
    def release(self):
        ident = threading.get_ident()
        held = getattr(self.thread_state, 'held', [])
        if not held or held[-1] is not self:
            raise AssertionError('Split request locks must unwind in reverse order.')
        self.thread_state.held = held[:-1]
        self.depth[ident] -= 1
        self.events.append(('exit', self.name))
        self.raw.release()
    def _is_owned(self):
        return self.depth.get(threading.get_ident(), 0) > 0
    def __enter__(self):
        self.acquire()
        return self
    def __exit__(self, *args):
        self.release()


class SplitRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(os.path.realpath(cls.temporary.name))
        sessions = cls.root / 'sessions'; sessions.mkdir()
        cls.store = messaging.MessagingStore(str(cls.root / 'host'), str(sessions))
        cls.delivery_path = cls.root / 'delivery.sqlite3'
        cls.delivery = sqlite3.connect(str(cls.delivery_path), timeout=.05, check_same_thread=False)
        # The production store built every old bridge schema. This copied
        # fixture remains dormant and its request rows are reset per test.
        cls.store.db.backup(cls.delivery)
        owner_protocol.initialize(cls.delivery)
        with cls.delivery:
            cls.delivery.execute(row_import.HISTORICAL_SQL)

    @classmethod
    def tearDownClass(cls):
        try:
            cls.delivery.close()
            cls.store.close()
        finally:
            cls.temporary.cleanup()

    def setUp(self):
        self.original_lock = self.store.lock
        self.h, self.d = BoundedRankedLock('H', 1), BoundedRankedLock('D', 2)
        self.store.lock = self.h
        self.views = StorageViews.split(self.store.db, self.h, self.delivery, self.d)
        self.protection = HostProtection(self.store, self.views)
        self.entry = SplitRequestStore(self.views, self.protection)
        self.f = SimpleNamespace(views=self.views, now=NOW, entry=self.entry)
        for db in (self.store.db, self.delivery):
            self.assertFalse(db.in_transaction, 'Previous fixture left a transaction.')
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            with db:
                for name in ('requests', 'owner_admissions', 'owner_refusals', 'owner_record_identity',
                             'owner_changes', 'owner_historical_bindings', 'shared_bridge_requests',
                             'peer_requests', 'peer_execution_events', 'peer_execution',
                             'peer_reply_admissions', 'foreign_ids'):
                    if name in tables:
                        db.execute('DELETE FROM ' + name)

    def tearDown(self):
        try:
            self.assertFalse(self.store.db.in_transaction, 'Dormant request fixture left H in a transaction.')
            self.assertFalse(self.delivery.in_transaction, 'Dormant request fixture left D in a transaction.')
        finally:
            if self.store.db.in_transaction: self.store.db.rollback()
            if self.delivery.in_transaction: self.delivery.rollback()
            self.store.lock = self.original_lock
            self.store.db.set_trace_callback(None)
            self.delivery.set_trace_callback(None)

    def owner_row(self, *, state='sending'):
        ident, agent = uid(), 'x:' + uid()
        agents = {agent: dict(runtime='Codex', name='Fictional parser', cwd=str(self.root))}
        row = self.store._queue_row(agent, agents, ident, 'Describe the fictional parser.',
            'Fictional parser', NOW, [], 'owner', transport=dict(runtime='codex',
            path=str(self.root / 'fictional-transcript.jsonl'), device=1, inode=2, cursor=0))
        row['state'] = state
        return row

    def admit_owner(self):
        row = self.owner_row()
        identity = admit_fixture_owner_row(self.f, row)
        return identity, row

    def peer_row(self):
        builder = progress_fixture.ProgressTests('runTest')
        builder.db = self.delivery
        _, row = builder.admit(runtime='codex', turn='fictional-turn')
        return row

    def host_row(self):
        # The actual ordinary refusal writer builds the never-sent shape.
        ident, agent = uid(), 'x:' + uid()
        agents = {agent: dict(runtime='Codex', name='Fictional parser', cwd=str(self.root))}
        with patch('time.time', return_value=NOW):
            self.store.submit(agent, 'A fictional unsent question.', ident, agents,
                author='motet', failure=dict(name='Fictional parser', reason='Fictional refusal.'))
        return json.loads(self.store.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])

    def test_constructor_is_split_only_and_touches_no_schema_or_transaction(self):
        before = tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())
        self.assertIsInstance(self.entry, SplitRequestStore)
        with self.assertRaises((SplitNotReady, ValueError)):
            SplitRequestStore(StorageViews.shared(self.store.db, self.h), self.protection)
        self.assertEqual((tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())), before)

    def test_owner_provenance_is_not_mutable_origin_and_unknown_has_no_fallback(self):
        row = self.peer_row()
        changed = dict(row, origin='owner')
        self.assertEqual(self.entry.owner(row['request_id'], changed), 'bridge-peer')
        unknown = self.owner_row()
        self.assertEqual(self.entry.owner(unknown['request_id'], unknown), 'refuse')
        with self.h, self.d, self.delivery:
            self.delivery.execute('BEGIN IMMEDIATE')
            self.assertEqual(self.entry.write_in(unknown), 'refused')
        self.assertIsNone(self.delivery.execute('SELECT 1 FROM requests WHERE id=?', (unknown['request_id'],)).fetchone())

    def test_real_host_facts_keep_unsent_on_h_and_owner_rows_on_d(self):
        host = self.host_row(); identity, row = self.admit_owner()
        self.assertEqual(self.entry.owner(host['request_id'], host), 'host')
        self.assertEqual(self.entry.owner(identity.id, row), 'bridge-owner')
        found = {item['request_id']: item for item in self.entry.rows()}
        self.assertEqual(found, {host['request_id']: host, identity.id: row})
        self.assertFalse(self.store.db.in_transaction or self.delivery.in_transaction)

    def test_both_files_are_a_conflict_and_unreadable_rows_are_not_absent(self):
        identity, row = self.admit_owner()
        with self.h, self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (identity.id, json.dumps(row)))
        with self.assertRaises(SplitNotReady): self.entry.rows()
        self.assertEqual(self.entry.save(row), 'refused')
        with self.h, self.store.db:
            self.store.db.execute('DELETE FROM requests')
        with self.d, self.delivery:
            self.delivery.execute('UPDATE requests SET data=? WHERE id=?', ('{', identity.id))
        with self.assertRaises(SplitNotReady): self.entry.rows()

    def test_nonblocking_rows_returns_false_when_either_lock_is_busy(self):
        for lock in (self.h, self.d):
            with self.subTest(lock=lock.name):
                held, release, ended = threading.Event(), threading.Event(), threading.Event()
                error = []
                def hold():
                    try:
                        with lock:
                            held.set()
                            if not release.wait(2): raise AssertionError('Fixture lock release was not delivered.')
                    except BaseException as caught: error.append(caught)
                    finally: ended.set()
                thread = threading.Thread(target=hold, daemon=True); thread.start()
                try:
                    self.assertTrue(held.wait(1), 'Fixture lock was not held.')
                    self.assertIs(self.entry.rows(nonblocking=True), False)
                finally:
                    release.set(); thread.join(2)
                self.assertTrue(ended.is_set(), 'Nonblocking lock fixture did not finish.')
                if error: raise error[0]

    def test_public_paths_reject_a_parent_holding_only_d_before_h(self):
        identity, row = self.admit_owner()
        operations = (lambda: self.entry.owner(identity.id, row), self.entry.rows,
                      lambda: self.entry.save(row))
        for operation in operations:
            with self.subTest(operation=operation), self.d:
                with self.assertRaisesRegex(AssertionError, 'H before D'):
                    operation()
        before = tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())
        changes = self.store.db.total_changes, self.delivery.total_changes
        transactions = self.store.db.in_transaction, self.delivery.in_transaction
        with self.d, self.assertRaises(SplitNotReady) as refusal:
            self.entry.write_in(row)
        self.assertEqual(refusal.exception.status, 503)
        self.assertEqual(str(refusal.exception), str(SplitNotReady()))
        self.assertEqual((tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())), before)
        self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), changes)
        self.assertEqual((self.store.db.in_transaction, self.delivery.in_transaction), transactions)

    def test_a_missing_d_namespace_read_is_unavailable_not_absence(self):
        _, row = self.admit_owner()
        declaration = self.delivery.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='foreign_ids'").fetchone()[0]
        with self.d, self.delivery:
            self.delivery.execute('DROP TABLE foreign_ids')
        try:
            with self.assertRaises(SplitNotReady): self.entry.save(row)
            self.assertFalse(self.delivery.in_transaction)
        finally:
            with self.d, self.delivery:
                self.delivery.execute(declaration)

    def test_write_in_requires_outer_d_transaction_and_never_commits_it(self):
        identity, row = self.admit_owner(); updated = dict(row, state='queued', launched=True)
        with self.assertRaises(SplitNotReady): self.entry.write_in(updated)
        with closing(sqlite3.connect(str(self.delivery_path), timeout=.05)) as other:
            before = other.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone()
            with self.h, self.d:
                self.delivery.execute('BEGIN IMMEDIATE')
                try:
                    self.assertEqual(self.entry.write_in(updated), 'saved')
                    self.assertTrue(self.delivery.in_transaction, 'write_in ended its caller transaction.')
                    self.assertEqual(other.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone(), before)
                    self.delivery.rollback()
                finally:
                    if self.delivery.in_transaction: self.delivery.rollback()
            self.assertEqual(other.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone(), before)

    def test_save_owns_commit_and_revision_is_visible_with_body(self):
        identity, row = self.admit_owner(); updated = dict(row, state='answered', reply='A fictional answer.')
        self.assertEqual(self.entry.save(updated), 'saved')
        self.assertFalse(self.delivery.in_transaction, 'save did not finish its D transaction.')
        self.assertEqual(committed_row(self.f, identity.id), updated)
        with closing(sqlite3.connect(str(self.delivery_path), timeout=.05)) as other:
            self.assertEqual(other.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (2,))
            self.assertEqual(other.execute('SELECT rev,kind FROM owner_changes WHERE id=? ORDER BY seq DESC LIMIT 1', (identity.id,)).fetchone(), (2, 'update'))

    def test_save_rolls_back_payload_and_revision_together_on_a_storage_fault(self):
        identity, row = self.admit_owner()
        with patch('duplum.owner_records.OwnerOperations.insert_update_change', side_effect=sqlite3.OperationalError('Fictional change failure.')):
            with self.assertRaises(sqlite3.OperationalError):
                self.entry.save(dict(row, state='answered', reply='A fictional answer.'))
        self.assertEqual(committed_row(self.f, identity.id), row)
        self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (1,))
        self.assertFalse(self.delivery.in_transaction)

    def test_h_transaction_refuses_before_any_d_begin(self):
        _, row = self.admit_owner(); statements = []
        self.delivery.set_trace_callback(statements.append)
        with self.h:
            self.store.db.execute('BEGIN IMMEDIATE')
            try:
                with self.assertRaises(SplitNotReady): self.entry.save(row)
                self.assertFalse(self.delivery.in_transaction)
                self.assertFalse(any(sql.startswith('BEGIN') for sql in statements), 'D began inside H writer.')
            finally: self.store.db.rollback()

    @unittest.skipUnless(native_supported(), 'Native attachment markers are unavailable.')
    def test_real_native_ordinary_writer_refuses_without_opening_d(self):
        with intent_fixture(guarded=True) as f:
            peer_bridge.shared_schema(f.bridge_db); f.bridge_db.commit()
            with f.bridge_db:
                f.bridge_db.execute('CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL,class TEXT NOT NULL)')
                f.bridge_db.execute(row_import.HISTORICAL_SQL)
            # This helper's original rank lock has context methods only; the
            # new nonblocking API needs the fixture's portable acquire/release.
            f.bridge.lock = BoundedRankedLock('D-native', 2)
            views = StorageViews.split(f.store.db, f.store.lock, f.bridge_db, f.bridge.lock)
            entry = SplitRequestStore(views, HostProtection(f.store, views))
            row = f.row(); identity = owner_protocol.Identity(row)
            f.bridge.admit(identity, now=f.now)
            statements = []; f.bridge_db.set_trace_callback(statements.append)
            try:
                with f.native.ordinary_writer():
                    with self.assertRaises(SplitNotReady): entry.save(row)
                    self.assertFalse(f.bridge_db.in_transaction)
                    self.assertFalse(any(sql.startswith('BEGIN') for sql in statements), 'D began inside the real native H writer.')
            finally: f.bridge_db.set_trace_callback(None)

    def test_historical_save_preserves_original_text_and_never_revises(self):
        row = self.owner_row(state='answered'); row.update(launched=True, reply='An old fictional answer.')
        raw = json.dumps(row, sort_keys=True, indent=2) + '\n'
        binding = row_import.HistoricalBinding(row['request_id'], raw)
        with self.d, self.delivery:
            self.delivery.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], raw))
            self.delivery.execute('INSERT INTO owner_historical_bindings VALUES (?,?)', (row['request_id'], json.dumps(binding.dump())))
        before = self.delivery.total_changes
        self.assertEqual(self.entry.owner(row['request_id'], row), 'bridge-historical')
        self.assertEqual(self.entry.save(copy.deepcopy(row)), 'unchanged')
        self.assertEqual(self.delivery.total_changes, before)
        self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (row['request_id'],)).fetchone(), (raw,))
        self.assertEqual(self.delivery.execute('SELECT count(*) FROM owner_changes').fetchone(), (0,))
        self.assertEqual(self.entry.save(dict(row, reply='Changed fictional answer.')), 'not_saved')
        self.assertEqual(self.entry.save(dict(row, **{'extra': 'fictional'}) | {1: 'fictional'}), 'not_saved')
        self.assertEqual(self.delivery.total_changes, before)
        self.assertEqual(self.entry.save(copy.deepcopy(row)), 'unchanged')
        self.assertEqual(self.delivery.total_changes, before)
        self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (row['request_id'],)).fetchone(), (raw,))
        self.assertEqual(self.delivery.execute('SELECT count(*) FROM owner_changes').fetchone(), (0,))

    def test_pruned_owner_returns_pruned_and_cannot_recreate_content(self):
        identity, row = self.admit_owner()
        owner_protocol.BridgeAdmissions(self.delivery, self.d).prune(identity.id, identity.digest)
        before = self.delivery.total_changes
        self.assertEqual(self.entry.save(dict(row, state='answered', reply='A detached fictional reply.')), 'pruned')
        self.assertIsNone(committed_row(self.f, identity.id))
        self.assertEqual(self.delivery.total_changes, before)

    def test_d_only_foreign_id_blocks_even_when_host_namespace_is_empty(self):
        identity, row = self.admit_owner()
        self.assertIsNone(Namespace(self.store.db, self.h).foreign_class(identity.id))
        # Deliberately colliding retained-D facts: the split boundary must
        # detect this before the body writer, even when H has no such ID.
        with self.d, self.delivery:
            self.delivery.execute('INSERT INTO foreign_ids VALUES (?,?)', (identity.id, 'attachment'))
        before = self.delivery.total_changes
        self.assertEqual(self.entry.save(dict(row, state='queued', launched=True)), 'refused')
        self.assertEqual(self.delivery.total_changes, before)
        self.assertEqual(committed_row(self.f, identity.id), row)

    def test_peer_body_lifecycle_and_progress_share_the_outer_writer(self):
        row = self.peer_row(); updated = dict(row, state='awaiting_reply')
        with progress_entry_probe(self.f) as calls, patch('time.time', return_value=NOW):
            self.assertEqual(self.entry.save(updated, observations=('checked',)), 'saved')
        self.assertTrue(calls, 'Split peer write never reached the real progress entry.')
        self.assertTrue(all(ident == row['request_id'] for ident, _ in calls))
        self.assertEqual(committed_row(self.f, row['request_id']), updated)
        execution = peer_lifecycle.get(self.delivery, row['request_id'])
        self.assertEqual(execution['execution'], 'running')
        self.assertEqual(peer_progress.load(self.delivery, row['request_id'])['last_checked_at'], NOW)
        self.assertEqual(self.delivery.execute('SELECT count(*) FROM owner_changes').fetchone(), (0,))

    def _assert_peer_save_refuses_damage(self, field, value):
        row = self.peer_row()
        before = tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())
        changes = self.store.db.total_changes, self.delivery.total_changes
        self.assertEqual(self.entry.save(dict(row, **{field: value})), 'refused')
        self.assertEqual((tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())), before)
        self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), changes)
        self.assertEqual(self.entry.rows(), [row])
        # The refusal leaves the retained row usable by its next valid save.
        updated = dict(row, state='awaiting_reply')
        self.assertEqual(self.entry.save(updated), 'saved')
        self.assertEqual(self.entry.rows(), [updated])

    def test_peer_save_refuses_origin_that_disagrees_with_admission(self):
        self._assert_peer_save_refuses_damage('origin', 'owner')

    def test_peer_save_refuses_created_that_disagrees_with_admission(self):
        self._assert_peer_save_refuses_damage('created', progress_fixture.CREATED + 1)

    def test_peer_save_refuses_version_that_disagrees_with_admission(self):
        self._assert_peer_save_refuses_damage('bridge_version', 1)

    def test_final_peer_classifier_refusal_rolls_back_lifecycle_and_body(self):
        row = self.peer_row()
        before = tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())
        changes = self.delivery.total_changes
        real_reconcile = peer_lifecycle.reconcile
        def reconcile_then_damage(db, value, **kwargs):
            real_reconcile(db, value, **kwargs)
            value['origin'] = 'owner'
        updated = dict(row, state='answered', reply='A fictional completed answer.')
        with patch.object(peer_lifecycle, 'reconcile', side_effect=reconcile_then_damage):
            with self.assertRaises(SplitNotReady):
                self.entry.save(updated)
        self.assertGreater(self.delivery.total_changes, changes,
                           'Final validation must be tested after actual lifecycle writes.')
        self.assertEqual((tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())), before)
        self.assertEqual(self.entry.rows(), [row])

    @unittest.skipUnless(native_supported(), 'Native attachment markers are unavailable.')
    def test_real_h_writer_counts_host_work_and_excludes_a_d_save(self):
        # Real ordinary refusal shape, built outside the guarded writer. The
        # guarded host below owns this copy; the owner delivery lives only on D.
        host_row = self.host_row()
        with intent_fixture(guarded=True) as f:
            peer_bridge.shared_schema(f.bridge_db)
            f.bridge_db.commit()
            with f.bridge_db:
                f.bridge_db.execute('CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL,class TEXT NOT NULL)')
                f.bridge_db.execute(row_import.HISTORICAL_SQL)
            f.bridge.lock = BoundedRankedLock('D-counter', 2)
            views = StorageViews.split(f.store.db, f.store.lock, f.bridge_db, f.bridge.lock)
            entry = SplitRequestStore(views, HostProtection(f.store, views))
            row = f.row()
            identity = owner_protocol.Identity(row)
            f.bridge.admit(identity, now=f.now)
            before_h = f.store.db.total_changes
            before_d = f.bridge_db.total_changes
            statements = []
            f.bridge_db.set_trace_callback(statements.append)
            try:
                with f.native.ordinary_writer() as proof:
                    self.assertIsInstance(proof, OrdinaryChanges)
                    f.store._write_request(host_row, proof)
                    self.assertEqual(proof.changes, 1, 'The proof was not wired to a real H write.')
                    counted = proof.changes
                    with self.assertRaises(SplitNotReady):
                        entry.save(dict(row, state='queued', launched=True))
                    self.assertEqual(proof.changes, counted)
                    self.assertEqual(f.bridge_db.total_changes, before_d)
                    self.assertFalse(f.bridge_db.in_transaction)
                    self.assertFalse(any(sql.startswith('BEGIN') for sql in statements), 'D began inside the counted H writer.')
                    self.assertTrue(proof.eligible)
            finally:
                f.bridge_db.set_trace_callback(None)
            self.assertEqual(f.store.db.total_changes - before_h, proof.changes)
            self.assertEqual(json.loads(f.store.db.execute('SELECT data FROM requests WHERE id=?', (host_row['request_id'],)).fetchone()[0]), host_row)
            self.assertFalse(f.store.db.in_transaction)
            # Positive save follows H's commit. A successful D save inside the
            # writer would contradict the binding no-overlap precondition.
            after_h = f.store.db.total_changes
            self.assertEqual(entry.save(dict(row, state='queued', launched=True)), 'saved')
            self.assertGreater(f.bridge_db.total_changes, before_d)
            self.assertEqual(f.store.db.total_changes, after_h)
            self.assertEqual(proof.changes, 1)
            self.assertFalse(f.store.db.in_transaction or f.bridge_db.in_transaction)

    def test_fixture_partition_and_commit_reader_use_the_owners_file(self):
        host = self.host_row(); identity, row = self.admit_owner()
        with self.h, self.d:
            owner_text = self.delivery.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone()[0]
            host_text = self.store.db.execute('SELECT data FROM requests WHERE id=?', (host['request_id'],)).fetchone()[0]
        with self.h, self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (identity.id, owner_text))
        with self.d, self.delivery:
            self.delivery.execute('INSERT INTO requests VALUES (?,?)', (host['request_id'], host_text))
        with self.h, self.d:
            split_partition(self.store.db, self.delivery)
        self.assertIsNone(self.store.db.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone())
        self.assertIsNone(self.delivery.execute('SELECT data FROM requests WHERE id=?', (host['request_id'],)).fetchone())
        self.assertEqual(committed_row(self.f, identity.id), row)
        self.assertEqual(committed_row(self.f, host['request_id']), host)

    def test_constructor_and_nonblocking_inputs_are_exact_capabilities(self):
        from duplum.protection import HostProtectionOperation
        class ViewsSubclass(StorageViews):
            pass
        class Typed(HostProtectionOperation):
            def __init__(self, views):
                self.views = views
            def classify_request_ids(self, ids):
                return ()
        class Untyped:
            views = self.views
            def classify_request_ids(self, ids):
                return self.protection.classify_request_ids(ids)
        other_views = StorageViews.split(self.store.db, self.h, self.delivery, self.d)
        derived_views = ViewsSubclass.split(self.store.db, self.h, self.delivery, self.d)
        shared_views = StorageViews.shared(self.store.db, self.h)
        before = self.store.db.total_changes, self.delivery.total_changes
        for views, operation in ((self.views, Untyped()), (other_views, self.protection),
                                 (derived_views, Typed(derived_views)),
                                 (shared_views, Typed(shared_views))):
            with self.subTest(views=type(views).__name__, operation=type(operation).__name__):
                with self.assertRaises(SplitNotReady):
                    SplitRequestStore(views, operation)
        with patch.object(self.protection, 'classify_request_ids', None):
            with self.assertRaises(SplitNotReady):
                SplitRequestStore(self.views, self.protection)
        with patch.object(self.entry, '_read_rows', return_value=[]) as read:
            for value in (1, 0, None, 'yes', [], object()):
                with self.subTest(nonblocking=type(value).__name__):
                    with self.assertRaises(SplitNotReady):
                        self.entry.rows(nonblocking=value)
            read.assert_not_called()
        self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), before)

    def test_fact_identity_and_canonical_bulk_shapes_fail_closed(self):
        from dataclasses import replace
        identity, row = self.admit_owner()
        fact = self.protection.classify_request_ids((identity.id,))[0]
        damaged_facts = (
            ('two', (fact, fact)),
            ('key', (replace(fact, key=uid()),)),
            ('position', (replace(fact, position=1),)),
            ('bool-verdict', (replace(fact, verdict=False),)),
            ('float-verdict', (replace(fact, verdict=0.0),)),
            ('range-verdict', (replace(fact, verdict=3),)),
        )
        before = self.store.db.total_changes, self.delivery.total_changes
        for name, facts in damaged_facts:
            with self.subTest(facts=name), patch.object(self.protection, 'classify_request_ids', return_value=facts):
                with self.assertRaises(SplitNotReady):
                    self.entry.owner(identity.id, row)
        original = list(self.protection.classified_rows(self.store.db))
        self.assertEqual(len(original), 1)
        first = original[0]
        for name, bulk in (('duplicate', [first, first]),
                           ('bool-verdict', [(first[0], first[1], False)]),
                           ('float-verdict', [(first[0], first[1], 0.0)]),
                           ('range-verdict', [(first[0], first[1], 3)])):
            with self.subTest(bulk=name), patch.object(self.protection, 'classified_rows', return_value=bulk):
                with self.assertRaises(SplitNotReady):
                    self.entry.owner(identity.id, row)
        # Pin the private snapshot contract separately: the public wrappers
        # would also reject the later missing-key error, so this is not claimed
        # as a change to a public answer when the completeness check is removed.
        with patch.object(self.protection, 'classified_rows', return_value=[]):
            with self.h, self.d, self.assertRaises(SplitNotReady):
                self.entry._snapshot()
        self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), before)
        with self.h, self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (identity.id, first[1]))
        before_overlap = self.store.db.total_changes, self.delivery.total_changes
        # Real canonical bulk refuses overlaps too. This local operation result
        # isolates the snapshot's own partition contract from that second gate.
        with patch.object(self.protection, 'classified_rows', return_value=[first]):
            with self.h, self.d, self.assertRaises(SplitNotReady):
                self.entry._snapshot()
        self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), before_overlap)

    def test_historical_binding_is_canonical_and_bound_to_kept_bytes(self):
        row = self.owner_row(state='answered')
        row.update(launched=True, reply='A retained historical answer.')
        raw = json.dumps(row, sort_keys=True, indent=2) + '\n'
        saved = row_import.HistoricalBinding(row['request_id'], raw).dump()
        with self.d, self.delivery:
            self.delivery.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], raw))
            self.delivery.execute('INSERT INTO owner_historical_bindings VALUES (?,?)',
                                  (row['request_id'], json.dumps(saved)))
        alterations = (dict(saved, record_hash='f' * 64), dict(saved, authority='dispatch'),
                       dict(saved, profile='another-profile'), dict(saved, request_id=uid()),
                       dict(saved, stored_text=42), dict(saved, extra=True))
        for value in alterations:
            with self.subTest(changed=set(value) ^ set(saved) or [k for k in saved if value[k] != saved[k]]):
                with self.d, self.delivery:
                    self.delivery.execute('UPDATE owner_historical_bindings SET record=? WHERE id=?',
                                          (json.dumps(value), row['request_id']))
                before = self.delivery.total_changes
                with self.assertRaises(SplitNotReady):
                    self.entry.owner(row['request_id'], row)
                self.assertEqual(self.delivery.total_changes, before)
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_historical_bindings SET record=? WHERE id=?',
                                  (json.dumps(saved), row['request_id']))
            self.delivery.execute('UPDATE requests SET data=? WHERE id=?',
                                  (json.dumps(row), row['request_id']))
        self.assertEqual(self.entry.owner(row['request_id'], row), 'refuse')
        before = self.delivery.total_changes
        self.assertEqual(self.entry.save(row), 'refused')
        self.assertEqual(self.delivery.total_changes, before)

    def test_binding_original_pin_and_multiple_provenance_never_gain_authority(self):
        identity, row = self.admit_owner()
        original_binding = self.delivery.execute('SELECT hash,outcome,at,rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone()
        for field, value in (('at', 'not-a-time'), ('at', float('inf')), ('rev', 0), ('rev', -1), ('rev', 1.5), ('outcome', 'refused')):
            with self.subTest(field=field, value=value):
                with self.d, self.delivery:
                    self.delivery.execute('UPDATE owner_admissions SET ' + field + '=? WHERE id=?', (value, identity.id))
                before = self.delivery.total_changes
                self.assertEqual(self.entry.owner(identity.id, row), 'refuse')
                self.assertEqual(self.entry.save(row), 'refused')
                self.assertEqual(self.delivery.total_changes, before)
                with self.d, self.delivery:
                    self.delivery.execute('UPDATE owner_admissions SET hash=?,outcome=?,at=?,rev=? WHERE id=?', (*original_binding, identity.id))
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_admissions SET hash=? WHERE id=?', ('wrong', identity.id))
        with self.assertRaises(SplitNotReady):
            self.entry.owner(identity.id, row)
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_admissions SET hash=? WHERE id=?', (identity.digest, identity.id))
        original_identity = self.delivery.execute('SELECT identity FROM owner_record_identity WHERE id=?', (identity.id,)).fetchone()[0]
        changed = dict(row, question='Other immutable words.')
        other = owner_protocol.Identity(changed)
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (json.dumps(other.dump()), identity.id))
        self.assertEqual(self.entry.owner(identity.id, row), 'refuse')
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (original_identity, identity.id))
        other_id_row = dict(row, request_id=uid())
        other_id = owner_protocol.Identity(other_id_row)
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (json.dumps(other_id.dump()), identity.id))
            self.delivery.execute('UPDATE owner_admissions SET hash=? WHERE id=?', (other_id.digest, identity.id))
        self.assertEqual(self.entry.owner(identity.id, row), 'refuse')
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (original_identity, identity.id))
            self.delivery.execute('UPDATE owner_admissions SET hash=? WHERE id=?', (identity.digest, identity.id))
        damaged = json.loads(original_identity)
        damaged['body']['transport_pin']['cursor'] = 99
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (json.dumps(damaged), identity.id))
        with self.assertRaises(SplitNotReady):
            self.entry.owner(identity.id, row)
        with self.d, self.delivery:
            self.delivery.execute('UPDATE owner_record_identity SET identity=? WHERE id=?', (original_identity, identity.id))
        for changes in (dict(question='Changed immutable words.'), dict(envelope='Changed envelope.'),
                        dict(author='motet'), dict(runtime='claude'), dict(origin='peer')):
            with self.subTest(incoming=changes):
                before = self.delivery.total_changes
                self.assertEqual(self.entry.save(dict(row, **changes)), 'refused')
                self.assertEqual(self.delivery.total_changes, before)
                self.assertEqual(committed_row(self.f, identity.id), row)
        with self.d, self.delivery:
            raw = self.delivery.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone()[0]
            historical = row_import.HistoricalBinding(identity.id, raw).dump()
            self.delivery.execute('INSERT INTO owner_historical_bindings VALUES (?,?)', (identity.id, json.dumps(historical)))
        before = self.delivery.total_changes
        self.assertEqual(self.entry.owner(identity.id, row), 'refuse')
        self.assertEqual(self.entry.save(row), 'refused')
        self.assertEqual(self.delivery.total_changes, before)

    def test_incoming_mask_and_encoding_refusals_never_write(self):
        from duplum.owner_records import OwnerOperations
        identity, row = self.admit_owner()
        before = self.store.db.total_changes, self.delivery.total_changes
        self.assertEqual(self.entry.save(dict(row, attachment_owner_version=1)), 'refused')
        self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), before)
        captured = self.protection._captured
        for first in ((2, json.dumps(row, allow_nan=False)), (0, 'A different captured value.')):
            seen = []
            def initial_only(cell):
                seen.append(cell)
                return first if len(seen) == 1 else captured(cell)
            with self.subTest(first=first), patch.object(self.protection, '_captured', side_effect=initial_only):
                self.assertEqual(self.entry.save(row), 'refused')
            self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), before)
            self.assertFalse(self.delivery.in_transaction)
        encoding = OwnerOperations.encoding
        def different_encoding(operations):
            if operations.db is self.delivery:
                # Deliberately different read evidence for this check only;
                # the real files and real host scalar operation stay unchanged.
                return SimpleNamespace(fetchone=lambda: ('UTF-16le',))
            return encoding(operations)
        with patch.object(OwnerOperations, 'encoding', different_encoding):
            with self.assertRaises(SplitNotReady):
                self.entry.save(row)
        self.assertEqual((self.store.db.total_changes, self.delivery.total_changes), before)
        self.assertEqual(committed_row(self.f, identity.id), row)

    def test_late_record_error_is_not_a_business_refusal_and_rolls_back(self):
        identity, row = self.admit_owner()
        original = owner_protocol.save_in
        def failed_after_write(conn, ident, digest, value, **kwargs):
            result = original(conn, ident, digest, value, **kwargs)
            self.assertEqual(result['rev'], 2)
            raise owner_protocol.RecordError('Fictional late record error.')
        with patch.object(owner_protocol, 'save_in', side_effect=failed_after_write):
            with self.assertRaisesRegex(owner_protocol.RecordError, 'Fictional late record error'):
                self.entry.save(dict(row, state='answered', reply='A fictional late answer.'))
        self.assertEqual(committed_row(self.f, identity.id), row)
        self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (1,))
        self.assertEqual(self.delivery.execute('SELECT rev,kind FROM owner_changes WHERE id=? ORDER BY seq', (identity.id,)).fetchall(), [(1, 'update')])
        self.assertFalse(self.store.db.in_transaction or self.delivery.in_transaction)



    def test_each_final_encoding_is_classified_after_projection_and_accepted_time_merge(self):
        identity, row = self.admit_owner()
        accepted = dict(row, codex_accepted_at=NOW - 2)
        owner_protocol.BridgeAdmissions(self.delivery, self.d).save(identity.id, identity.digest, accepted)
        detached = dict(row, state='queued', launched=True, cursor=9)
        captured, cells = self.protection._captured, []
        def observed(cell):
            cells.append(cell)
            return captured(cell)
        with patch.object(self.protection, '_captured', side_effect=observed):
            self.assertEqual(self.entry.save(detached), 'saved')
        current = committed_row(self.f, identity.id)
        self.assertEqual(current['codex_accepted_at'], NOW - 2)
        self.assertEqual(len(cells), 3, 'Incoming, retained and final owner bytes must each be classified.')
        self.assertEqual(cells[-1], (1, owner_protocol._json(current).encode('utf-8')))
        owner_protocol.BridgeAdmissions(self.delivery, self.d).prune(identity.id, identity.digest)
        peer = self.peer_row()
        with self.d, self.delivery:
            peer_lifecycle.retire(self.delivery, peer['request_id'], peer_lifecycle.RETIRE_REASON)
        cells.clear()
        before_changes = self.delivery.execute('SELECT count(*) FROM owner_changes').fetchone()[0]
        with patch.object(self.protection, '_captured', side_effect=observed):
            self.assertEqual(self.entry.save(peer), 'saved')
        current = committed_row(self.f, peer['request_id'])
        self.assertEqual(current['state'], 'unknown')
        self.assertNotIn('execution_outcome', current)
        self.assertEqual(peer_lifecycle.get(self.delivery, peer['request_id'])['execution'], 'retired')
        self.assertEqual(len(cells), 3, 'Incoming, retained and final peer bytes must each be classified.')
        self.assertEqual(cells[-1], (1, json.dumps(current, allow_nan=False).encode('utf-8')))
        self.assertEqual(self.delivery.execute('SELECT count(*) FROM owner_changes').fetchone()[0], before_changes)

    def test_each_entry_refuses_the_other_callers_open_transaction(self):
        _, row = self.admit_owner()
        before = committed_row(self.f, row['request_id'])
        with self.h, self.d:
            self.store.db.execute('BEGIN IMMEDIATE')
            self.delivery.execute('BEGIN IMMEDIATE')
            try:
                with self.assertRaises(SplitNotReady):
                    self.entry.write_in(dict(row, state='queued', launched=True))
                self.assertTrue(self.store.db.in_transaction)
                self.assertTrue(self.delivery.in_transaction)
            finally:
                self.delivery.rollback()
                self.store.db.rollback()
        self.assertEqual(committed_row(self.f, row['request_id']), before)
        with self.h, self.d:
            self.delivery.execute('BEGIN IMMEDIATE')
            pending = dict(row, state='queued', launched=True)
            self.delivery.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(pending), row['request_id']))
            try:
                with self.assertRaises(SplitNotReady):
                    self.entry.save(row)
                self.assertTrue(self.delivery.in_transaction, 'Owned save settled its caller D transaction.')
                self.assertEqual(json.loads(self.delivery.execute('SELECT data FROM requests WHERE id=?', (row['request_id'],)).fetchone()[0]), pending)
            finally:
                self.delivery.rollback()
        self.assertEqual(committed_row(self.f, row['request_id']), before)

    def test_a_pruned_peer_body_is_never_recreated_by_a_detached_save(self):
        row = self.peer_row()
        with self.d, self.delivery:
            self.delivery.execute('DELETE FROM requests WHERE id=?', (row['request_id'],))
        before = self.delivery.total_changes
        self.assertEqual(self.entry.save(dict(row, state='awaiting_reply')), 'pruned')
        self.assertEqual(self.delivery.total_changes, before)
        self.assertIsNone(committed_row(self.f, row['request_id']))



    def test_final_compact_owner_bytes_are_checked_after_the_initial_capture(self):
        identity, row = self.admit_owner()
        updated = dict(row, state='queued', reply='Fictional response.')
        expected = owner_protocol._json(updated)
        real = self.protection._captured
        observed = []
        def captured(cell):
            text = cell[1].decode('utf-8')
            observed.append(text)
            return (2, None) if text == expected else real(cell)
        with patch.object(self.protection, '_captured', side_effect=captured):
            self.assertEqual(self.entry.save(updated), 'refused')
        self.assertIn(expected, observed)
        self.assertEqual(committed_row(self.f, identity.id), row)
        self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (1,))

    def _assert_preowned_split_locks_refuse_before_waiting(self, held_side):
        _, row = self.admit_owner()
        before = tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())
        h, d = threading.RLock(), threading.RLock()
        old_lock = self.store.lock
        self.store.lock = h
        try:
            views = StorageViews.split(self.store.db, h, self.delivery, d)
            entry = SplitRequestStore(views, HostProtection(self.store, views))
            held, blocked = (d, h) if held_side == 'D' else (h, d)
            ready, proceed, done = threading.Event(), threading.Event(), threading.Event()
            errors = []
            def action():
                try:
                    with held:
                        if held_side == 'D':
                            self.delivery.execute('BEGIN IMMEDIATE')
                        ready.set()
                        if not proceed.wait(2):
                            raise AssertionError('Split ownership probe did not receive its bounded start.')
                        entry.write_in(dict(row, state='queued', launched=True))
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    if held_side == 'D' and self.delivery.in_transaction:
                        self.delivery.rollback()
                    done.set()
            worker = threading.Thread(target=action, daemon=True)
            promptly = False
            try:
                with blocked:
                    if held_side == 'H':
                        self.delivery.execute('BEGIN IMMEDIATE')
                    worker.start()
                    self.assertTrue(ready.wait(2), 'Split ownership probe failed to acquire its one lock.')
                    proceed.set()
                    promptly = done.wait(.5)
                    if held_side == 'H' and self.delivery.in_transaction:
                        self.delivery.rollback()
            finally:
                proceed.set()
                worker.join(2)
                if self.delivery.in_transaction:
                    self.delivery.rollback()
            self.assertFalse(worker.is_alive(), 'Split ownership probe did not unwind within its bound.')
            self.assertTrue(promptly, 'write_in must refuse before waiting for an unowned split lock.')
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], SplitNotReady)
            self.assertEqual((tuple(self.store.db.iterdump()), tuple(self.delivery.iterdump())), before)
        finally:
            self.store.lock = old_lock

    def test_write_in_rejects_only_d_with_real_locks_before_waiting(self):
        self._assert_preowned_split_locks_refuse_before_waiting('D')

    def test_write_in_rejects_only_h_with_real_locks_before_waiting(self):
        self._assert_preowned_split_locks_refuse_before_waiting('H')

    def test_unrelated_damaged_overlap_does_not_block_a_healthy_save(self):
        identity, row = self.admit_owner()
        unrelated = uid()
        with self.h, self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (unrelated, '{damaged'))
        with self.d, self.delivery:
            self.delivery.execute('INSERT INTO requests VALUES (?,?)', (unrelated, '{damaged'))
        updated = dict(row, state='queued', launched=True)
        with patch.object(self.protection, 'classified_rows', side_effect=AssertionError('A save must not scan other rows.')):
            self.assertEqual(self.entry.save(updated), 'saved')
        self.assertEqual(committed_row(self.f, identity.id), updated)
        self.assertEqual(self.store.db.execute('SELECT data FROM requests WHERE id=?', (unrelated,)).fetchone(), ('{damaged',))
        self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (unrelated,)).fetchone(), ('{damaged',))

    def test_save_query_count_is_constant_when_unrelated_history_grows(self):
        _, row = self.admit_owner()
        def save_queries():
            # Measure two real updates, not an update followed by an idle save.
            # Only this target is reset; unrelated retained history stays put.
            self.assertEqual(self.entry.save(dict(row, state='sending', launched=False)), 'saved')
            statements = []
            self.store.db.set_trace_callback(lambda statement: statements.append(('H', statement)))
            self.delivery.set_trace_callback(lambda statement: statements.append(('D', statement)))
            try:
                self.assertEqual(self.entry.save(dict(row, state='queued', launched=True)), 'saved')
            finally:
                self.store.db.set_trace_callback(None)
                self.delivery.set_trace_callback(None)
            return len(statements)
        first = save_queries()
        with self.d, self.delivery:
            for _ in range(12):
                unrelated = dict(row, request_id=uid())
                self.delivery.execute('INSERT INTO requests VALUES (?,?)',
                                      (unrelated['request_id'], json.dumps(unrelated)))
        self.assertEqual(save_queries(), first,
                         'A target save must use a fixed number of statements independent of retained history.')

if __name__ == '__main__':
    unittest.main()
