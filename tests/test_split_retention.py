"""Explicit D retention on two fixture files, with caller and owned boundaries.

Past-only historical bindings expire with their bodies; H sweeps are tested separately.
No provider, subprocess, background worker or helper thread is started.
"""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from host_protection import HostProtection
from attachments_owner_transport import OrdinaryChanges
from duplum import owner_protocol, peer_bridge, peer_lifecycle, row_import
from duplum.namespace import Namespace
from duplum.owner_records import OwnerOperations
from duplum.split_requests import SplitRequestStore, SplitNotReady
from duplum.storage_views import StorageViews
from split_fixture_support import admit_fixture_owner_row
import test_split_request_storage as unit_fixture
import test_peer_progress as progress_fixture
from test_owner_intents import fixture as native_fixture, native_supported

NOW = progress_fixture.CREATED + messaging.RETENTION + 10
OLD = NOW - messaging.RETENTION - 1


def uid():
    return str(uuid.uuid4())


def snapshot(db):
    return tuple(db.iterdump()), db.total_changes, db.in_transaction


class SplitRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory()
        cls.root = Path(os.path.realpath(cls.temporary.name))
        sessions = cls.root / 'sessions'
        sessions.mkdir()
        cls.store = messaging.MessagingStore(str(cls.root / 'host'), str(sessions))
        cls.delivery_path = cls.root / 'delivery.sqlite3'
        cls.delivery = sqlite3.connect(str(cls.delivery_path), timeout=.05, check_same_thread=False)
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
        self.previous_lock = self.store.lock
        self.h = unit_fixture.BoundedRankedLock('H-retention', 1)
        self.d = unit_fixture.BoundedRankedLock('D-retention', 2)
        self.store.lock = self.h
        self.views = StorageViews.split(self.store.db, self.h, self.delivery, self.d)
        self.entry = SplitRequestStore(self.views, HostProtection(self.store, self.views))
        for db in (self.store.db, self.delivery):
            self.assertFalse(db.in_transaction, 'A prior retention case left a transaction.')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            with db:
                for name in ('requests', 'controls', 'expired_controls', 'asks', 'request_fulfillments',
                             'owner_changes', 'owner_record_identity', 'owner_refusals', 'owner_admissions',
                             'owner_historical_bindings', 'shared_bridge_requests', 'peer_requests',
                             'peer_execution_events', 'peer_execution', 'peer_reply_admissions', 'foreign_ids'):
                    if name in tables:
                        db.execute('DELETE FROM ' + name)

    def tearDown(self):
        try:
            self.assertFalse(self.store.db.in_transaction, 'Retention left H in a transaction.')
            self.assertFalse(self.delivery.in_transaction, 'Retention left D in a transaction.')
        finally:
            self.store.db.set_trace_callback(None)
            self.delivery.set_trace_callback(None)
            if self.store.db.in_transaction:
                self.store.db.rollback()
            if self.delivery.in_transaction:
                self.delivery.rollback()
            self.store.lock = self.previous_lock

    def prepared_owner(self, *, created=OLD, ident=None):
        ident, agent = ident or uid(), 'x:' + uid()
        agents = {agent: dict(runtime='Codex', name='Fictional parser', cwd=str(self.root))}
        return self.store._queue_row(agent, agents, ident, 'Describe fictional parser ' + ident + '.',
            'Fictional parser', created, [], 'owner', transport=dict(runtime='codex',
            path=str(self.root / 'fictional-transcript.jsonl'), inode=2, device=1, cursor=0))

    def owner(self, **kwargs):
        row = self.prepared_owner(**kwargs)
        identity = admit_fixture_owner_row(SimpleNamespace(views=self.views, now=row['created']), row)
        return identity, row

    def peer(self, *, runtime='codex', created=OLD, launch=True, turn='fictional-turn', state='queued'):
        builder = progress_fixture.ProgressTests('runTest')
        builder.db = self.delivery
        with patch.object(progress_fixture, 'CREATED', created), patch('time.time', return_value=created + 2):
            _, row = builder.admit(runtime=runtime, launch=launch, turn=turn, state=state)
        return row

    def host_unsent(self, created=OLD):
        ident, agent = uid(), 'x:' + uid()
        agents = {agent: dict(runtime='Codex', name='Fictional unsent parser', cwd=str(self.root))}
        with patch('time.time', return_value=created):
            self.store.submit(agent, 'A fictional unsent request.', ident, agents, author='motet',
                failure=dict(name='Fictional unsent parser', reason='A fictional refusal.'))
        return json.loads(self.store.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0])

    def read_other(self, sql, parameters=()):
        with closing(sqlite3.connect(str(self.delivery_path), timeout=.05)) as other:
            return other.execute(sql, parameters).fetchall()

    @contextmanager
    def writer(self):
        with self.h, self.d:
            self.delivery.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.delivery.commit()
            except BaseException:
                self.delivery.rollback()
                raise

    def prune(self, rows, now=NOW, *, ordinary_only=False):
        with self.writer(), patch('time.time', return_value=now):
            return self.entry.prune_in(rows, now, ordinary_only=ordinary_only)

    def assert_refusal(self, action):
        with self.assertRaises(SplitNotReady) as caught:
            action()
        self.assertEqual(str(caught.exception), str(SplitNotReady()))
        self.assertEqual(caught.exception.status, 503)

    def test_owner_delete_revision_and_tombstone_are_private_until_callers_commit_and_repeat_inertly(self):
        identity, row = self.owner()
        before_h = snapshot(self.store.db)
        original = self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,))
        with self.h, self.d:
            self.delivery.execute('BEGIN IMMEDIATE')
            observed = []
            self.delivery.set_trace_callback(observed.append)
            try:
                self.assertEqual(self.entry.prune_in([row], NOW), [])
                self.assertTrue(self.delivery.in_transaction, 'Participant settled its caller writer.')
                self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), original)
                self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(1,)])
                self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (2,))
                self.assertIsNone(self.delivery.execute('SELECT identity FROM owner_record_identity WHERE id=?', (identity.id,)).fetchone())
                self.assertEqual(self.delivery.execute('SELECT hash,rev,kind FROM owner_changes WHERE id=? ORDER BY seq',
                    (identity.id,)).fetchall(), [(identity.digest, 1, 'update'), (identity.digest, 2, 'delete')])
                self.assertFalse(any(sql.split(None, 1)[0].upper() in ('BEGIN', 'COMMIT', 'ROLLBACK')
                    for sql in observed if sql.strip()), 'Participant owned a transaction boundary.')
                self.delivery.set_trace_callback(None)
                self.delivery.commit()
            finally:
                self.delivery.set_trace_callback(None)
                if self.delivery.in_transaction:
                    self.delivery.rollback()
        self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), [])
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
        self.assertEqual(snapshot(self.store.db), before_h)
        for _ in range(2):
            before = self.delivery.total_changes
            self.assertEqual(self.prune([row]), [])
            self.assertEqual(self.delivery.total_changes, before, 'Absent-owner repeat minted another tombstone.')
        self.assertEqual(self.delivery.execute("SELECT COUNT(*) FROM owner_changes WHERE id=? AND kind='delete'",
                                              (identity.id,)).fetchone(), (1,))

    def test_owner_delete_error_leaves_rollback_with_the_caller(self):
        identity, row = self.owner()
        original = self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,))
        with self.h, self.d, self.delivery:
            self.delivery.execute("CREATE TRIGGER fictional_retention_abort AFTER INSERT ON owner_changes "
                "WHEN NEW.kind='delete' BEGIN SELECT RAISE(ABORT,'Fictional retention change fault'); END")
        try:
            with self.h, self.d:
                self.delivery.execute('BEGIN IMMEDIATE')
                try:
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'Fictional retention change fault'):
                        self.entry.prune_in([row], NOW)
                    self.assertTrue(self.delivery.in_transaction, 'Participant rolled back its caller.')
                    self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), original)
                    self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (2,))
                finally:
                    self.delivery.rollback()
            self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), original)
            self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(1,)])
            self.assertEqual(self.delivery.execute("SELECT COUNT(*) FROM owner_changes WHERE kind='delete'").fetchone(), (0,))
        finally:
            with self.h, self.d, self.delivery:
                self.delivery.execute('DROP TRIGGER fictional_retention_abort')

    def test_participant_requires_both_owned_locks_host_idle_and_delivery_active(self):
        _, row = self.owner()
        for held in ('neither', 'host-only', 'delivery-only', 'both-without-writer'):
            with self.subTest(held=held):
                before = snapshot(self.store.db), snapshot(self.delivery)
                if held == 'neither':
                    self.assert_refusal(lambda: self.entry.prune_in([row], NOW))
                elif held == 'host-only':
                    with self.h:
                        self.assert_refusal(lambda: self.entry.prune_in([row], NOW))
                elif held == 'delivery-only':
                    with self.d:
                        self.assert_refusal(lambda: self.entry.prune_in([row], NOW))
                else:
                    with self.h, self.d:
                        self.assert_refusal(lambda: self.entry.prune_in([row], NOW))
                self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
        with self.h, self.d:
            self.store.db.execute('BEGIN IMMEDIATE')
            self.delivery.execute('BEGIN IMMEDIATE')
            try:
                before = snapshot(self.store.db), snapshot(self.delivery)
                self.assert_refusal(lambda: self.entry.prune_in([row], NOW))
                self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
            finally:
                self.delivery.rollback()
                self.store.db.rollback()

    def test_cutoff_is_strict_and_a_stale_input_cannot_supply_a_different_age(self):
        identity, row = self.owner(created=NOW - messaging.RETENTION)
        before = self.delivery.total_changes
        self.assertEqual(self.prune([row]), [row])
        self.assertEqual(self.delivery.total_changes, before)
        self.assertEqual(self.prune([dict(row, created=OLD)]), [row])
        self.assertEqual(self.delivery.total_changes, before)
        self.assertEqual(self.prune([row], NOW + 1), [])
        self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (2,))

    def test_host_unsent_and_marked_rows_are_returned_without_any_host_write(self):
        host = self.host_unsent()
        marked = dict(host, request_id=uid(), attachment_owner_version=1)
        with self.h, self.store.db:
            self.store.db.execute('INSERT INTO requests VALUES (?,?)', (marked['request_id'], json.dumps(marked)))
        _, owner = self.owner()
        before = snapshot(self.store.db)
        retained = self.prune([host, marked, owner])
        self.assertEqual({row['request_id'] for row in retained}, {host['request_id'], marked['request_id']})
        self.assertEqual(retained[0], host)
        self.assertIs(retained[1], marked)
        self.assertEqual(snapshot(self.store.db), before)
        self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM requests').fetchone(), (0,))

    def test_host_retained_age_comes_from_current_storage_instead_of_the_detached_input(self):
        host = self.host_unsent(created=NOW)
        before_h = snapshot(self.store.db)
        stale = dict(host, created=OLD)
        self.assertEqual(self.prune([stale]), [host])
        self.assertEqual(snapshot(self.store.db), before_h)

    def historical(self, *, created=OLD, reply='A fictional historical private answer.'):
        row = self.prepared_owner(created=created)
        row.update(state='answered', launched=True, reply=reply)
        raw = json.dumps(row, sort_keys=True, indent=2) + '\n'
        binding = row_import.HistoricalBinding(row['request_id'], raw)
        with self.d, self.delivery:
            self.delivery.execute('INSERT INTO requests VALUES (?,?)', (row['request_id'], raw))
            self.delivery.execute('INSERT INTO owner_historical_bindings VALUES (?,?)',
                                  (row['request_id'], json.dumps(binding.dump())))
        return row, raw

    def test_historical_body_and_full_text_binding_expire_together_without_minting_authority(self):
        old, raw = self.historical()
        fresh, fresh_raw = self.historical(created=NOW, reply='A distinct fresh historical answer.')
        ident = old['request_id']
        before_h = snapshot(self.store.db)
        binding_before = self.read_other('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,))
        with self.h, self.d:
            self.delivery.execute('BEGIN IMMEDIATE')
            try:
                self.assertEqual(self.entry.prune_in([old, fresh], NOW), [fresh])
                self.assertTrue(self.delivery.in_transaction)
                self.assertIsNone(self.delivery.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone())
                self.assertIsNone(self.delivery.execute('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,)).fetchone())
                self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (ident,)), [(raw,)])
                self.assertEqual(self.read_other('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,)), binding_before)
                self.delivery.commit()
            finally:
                if self.delivery.in_transaction:
                    self.delivery.rollback()
        self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (ident,)), [])
        self.assertEqual(self.read_other('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,)), [])
        self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (fresh['request_id'],)).fetchone(), (fresh_raw,))
        for table in ('owner_admissions', 'owner_refusals', 'owner_record_identity', 'owner_changes'):
            self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM ' + table).fetchone(), (0,))
        self.assertNotIn('A fictional historical private answer.', ''.join(self.delivery.iterdump()))
        before = self.delivery.total_changes
        self.assertEqual(self.entry.save(dict(old, reply='A detached stale historical answer.')), 'refused')
        self.assertEqual(self.delivery.total_changes, before)
        for _ in range(2):
            self.assertEqual(self.prune([old, fresh]), [fresh])
            self.assertEqual(self.delivery.total_changes, before)
        self.assertEqual(snapshot(self.store.db), before_h)

    def test_historical_binding_delete_failure_leaves_body_and_binding_for_callers_rollback(self):
        row, raw = self.historical()
        ident = row['request_id']
        original = self.read_other('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,))
        with self.h, self.d, self.delivery:
            self.delivery.execute("CREATE TRIGGER fictional_history_abort BEFORE DELETE ON owner_historical_bindings "
                "BEGIN SELECT RAISE(ABORT,'Fictional historical binding delete fault'); END")
        try:
            with self.h, self.d:
                self.delivery.execute('BEGIN IMMEDIATE')
                try:
                    with self.assertRaisesRegex(sqlite3.IntegrityError, 'Fictional historical binding delete fault'):
                        self.entry.prune_in([row], NOW)
                    self.assertTrue(self.delivery.in_transaction, 'Participant settled the failed historical writer.')
                    self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (ident,)), [(raw,)])
                    self.assertEqual(self.read_other('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,)), original)
                finally:
                    self.delivery.rollback()
            self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (ident,)), [(raw,)])
            self.assertEqual(self.read_other('SELECT record FROM owner_historical_bindings WHERE id=?', (ident,)), original)
        finally:
            with self.h, self.d, self.delivery:
                self.delivery.execute('DROP TRIGGER fictional_history_abort')

    def test_newly_pruned_running_codex_gets_one_hold_and_retains_its_admission(self):
        row = self.peer()
        ident = row['request_id']
        admission = self.delivery.execute('SELECT * FROM shared_bridge_requests').fetchall()
        before_h = snapshot(self.store.db)
        self.assertEqual(self.prune([row]), [])
        life = peer_lifecycle.get(self.delivery, ident)
        self.assertEqual((life['execution'], life['capture']), ('uncertain', 'withheld'))
        self.assertEqual(life['evidence']['codex_retention_hold'], peer_lifecycle.CODEX_RETENTION_HOLD)
        episode = peer_lifecycle.hold_episode(life)
        self.assertIsNotNone(episode)
        self.assertEqual((episode['since'], episode['due_at']), (NOW, NOW + 300))
        self.assertEqual(self.delivery.execute('SELECT * FROM shared_bridge_requests').fetchall(),
                         [tuple(list(admission[0][:-1]) + [''])])
        self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM owner_changes').fetchone(), (0,))
        before_repeat = self.delivery.total_changes
        for later in (NOW + 100, NOW + 200):
            self.assertEqual(self.prune([row], later), [])
            self.assertEqual(peer_lifecycle.get(self.delivery, ident), life)
            self.assertEqual(self.delivery.total_changes, before_repeat, 'A retained hold was rewritten on repeat.')
        self.assertEqual(snapshot(self.store.db), before_h)

    def test_reserved_peer_drops_but_compatible_claude_turn_never_gets_codex_hold(self):
        reserved = self.peer(launch=False, turn=None, state='sending')
        claude = dict(self.peer(runtime='claude'), bound_turn='fictional-turn')
        self.assertEqual(self.entry.save(claude), 'saved')
        self.assertEqual(self.prune([reserved, claude]), [])
        dropped = peer_lifecycle.get(self.delivery, reserved['request_id'])
        self.assertEqual((dropped['execution'], dropped['capture']), ('dropped', 'withheld'))
        kept = peer_lifecycle.get(self.delivery, claude['request_id'])
        self.assertEqual(kept['execution'], 'running')
        self.assertNotIn('codex_retention_hold', kept['evidence'])
        self.assertNotIn('hold', kept['evidence'])
        self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone(), (2,))
        self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM owner_changes').fetchone(), (0,))

    def test_shared_admission_with_no_remaining_retention_work_skips_repeated_body_preflight(self):
        row = self.peer()
        self.assertEqual(self.prune([row]), [])
        before = snapshot(self.store.db), snapshot(self.delivery)
        with patch.object(self.entry, '_retention_shared_one',
                          side_effect=AssertionError('A shared ID with no retention work repeated its payload preflight.')):
            self.assertEqual(self.entry.prune([], NOW + 1), ([], frozenset()))
        self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)

    def test_already_absent_running_body_does_not_gain_an_observed_hold_start(self):
        row = self.peer()
        with self.d, self.delivery:
            self.delivery.execute('DELETE FROM requests WHERE id=?', (row['request_id'],))
        self.assertEqual(self.prune([row]), [])
        kept = peer_lifecycle.get(self.delivery, row['request_id'])
        self.assertEqual(kept['execution'], 'uncertain')
        self.assertEqual(kept['evidence']['codex_retention_hold'], peer_lifecycle.CODEX_RETENTION_HOLD)
        self.assertIsNone(peer_lifecycle.hold_episode(kept))
        self.assertNotIn('hold', kept['evidence'])

    def test_stale_owner_and_peer_saves_after_real_prune_do_not_restore_bodies_and_healthy_save_advances(self):
        identity, healthy = self.owner(created=NOW)
        _, owner = self.owner()
        peer = self.peer()
        self.prune([owner, peer, healthy])
        before = self.delivery.total_changes
        self.assertEqual(self.entry.save(dict(owner, state='answered', reply='A stale owner answer.')), 'pruned')
        self.assertEqual(self.entry.save(dict(peer, state='awaiting_reply')), 'pruned')
        self.assertEqual(self.delivery.total_changes, before)
        for stale in (owner, peer):
            self.assertIsNone(self.delivery.execute('SELECT data FROM requests WHERE id=?', (stale['request_id'],)).fetchone())
        updated = dict(healthy, state='answered', reply='A healthy fictional answer.')
        self.assertEqual(self.entry.save(updated), 'saved')
        self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)).fetchone(), (2,))
        self.assertEqual(json.loads(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,))[0][0]), updated)

    def test_ordinary_only_keeps_peer_body_lifecycle_and_preview(self):
        peer = self.peer()
        _, owner = self.owner()
        before = self.delivery.execute('SELECT * FROM shared_bridge_requests').fetchall()
        original = self.delivery.execute('SELECT data FROM requests WHERE id=?', (peer['request_id'],)).fetchone()
        lifecycle = peer_lifecycle.get(self.delivery, peer['request_id'])
        self.prune([peer, owner], ordinary_only=True)
        self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (peer['request_id'],)).fetchone(), original)
        self.assertEqual(self.delivery.execute('SELECT * FROM shared_bridge_requests').fetchall(), before)
        self.assertEqual(peer_lifecycle.get(self.delivery, peer['request_id']), lifecycle)
        self.assertIsNone(self.delivery.execute('SELECT data FROM requests WHERE id=?', (owner['request_id'],)).fetchone())

    def test_d_namespace_and_host_protected_conflicts_refuse_before_mutation(self):
        for protected in ('D-namespace', 'H-marker'):
            with self.subTest(protected=protected):
                identity, row = self.owner()
                if protected == 'D-namespace':
                    self.assertIsNone(Namespace(self.store.db, self.h).foreign_class(identity.id))
                    with self.d, self.delivery:
                        self.delivery.execute('INSERT INTO foreign_ids VALUES (?,?)', (identity.id, 'attachment'))
                else:
                    with self.h, self.store.db:
                        self.store.db.execute('INSERT INTO requests VALUES (?,?)',
                            (identity.id, json.dumps(dict(row, attachment_owner_version=1))))
                with self.h, self.d:
                    self.delivery.execute('BEGIN IMMEDIATE')
                    try:
                        before = snapshot(self.store.db), snapshot(self.delivery)
                        self.assert_refusal(lambda: self.entry.prune_in([row], NOW))
                        self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
                    finally:
                        self.delivery.rollback()

    def test_invalid_time_mode_container_and_ids_refuse_before_any_write(self):
        _, row = self.owner()
        cases = [([row], value, False) for value in (True, float('nan'), float('inf'), 'now')]
        cases += [([row], NOW, value) for value in (1, None, 'false')]
        cases += [(value, NOW, False) for value in ({}, iter([row]), [row, row], [row, {}], [row, 'invalid'])]
        for rows, now, ordinary in cases:
            with self.subTest(rows_type=type(rows).__name__, now=now, ordinary=ordinary), self.h, self.d:
                self.delivery.execute('BEGIN IMMEDIATE')
                try:
                    before = snapshot(self.store.db), snapshot(self.delivery)
                    self.assert_refusal(lambda: self.entry.prune_in(rows, now, ordinary_only=ordinary))
                    self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
                finally:
                    self.delivery.rollback()

    @unittest.skipUnless(native_supported(), 'Native attachment markers are unavailable.')
    def test_real_host_writer_counter_is_exact_and_active_d_participant_refuses_before_delete(self):
        host = self.host_unsent(created=NOW)
        with native_fixture(guarded=True) as f:
            peer_bridge.shared_schema(f.bridge_db)
            f.bridge_db.commit()
            with f.bridge_db:
                f.bridge_db.execute('CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL,class TEXT NOT NULL)')
                f.bridge_db.execute(row_import.HISTORICAL_SQL)
            f.bridge.lock = unit_fixture.BoundedRankedLock('D-native-retention', 2)
            views = StorageViews.split(f.store.db, f.store.lock, f.bridge_db, f.bridge.lock)
            entry = SplitRequestStore(views, HostProtection(f.store, views))
            row = f.row(created=f.now - messaging.RETENTION - 1)
            identity = owner_protocol.Identity(row)
            f.bridge.admit(identity, now=row['created'])
            before_h, before_d = f.store.db.total_changes, f.bridge_db.total_changes
            # Deliberately invalid-overlap fixture: D begins while H is idle,
            # then the real H writer opens. This independently exercises the
            # H-active refusal; an inactive D would merely hit its backing check.
            with f.store.lock, f.bridge.lock:
                f.bridge_db.execute('BEGIN IMMEDIATE')
            observed = []
            f.bridge_db.set_trace_callback(observed.append)
            try:
                with f.native.ordinary_writer() as proof:
                    self.assertIsInstance(proof, OrdinaryChanges)
                    f.store._write_request(host, proof)
                    self.assertEqual(proof.changes, 1, 'The H proof did not count its real writer.')
                    with f.bridge.lock:
                        self.assert_refusal(lambda: entry.prune_in([row], f.now))
                    self.assertEqual(proof.changes, 1)
                    self.assertEqual(f.bridge_db.total_changes, before_d, 'The invalid overlap deleted from D.')
                    self.assertTrue(f.bridge_db.in_transaction, 'The participant settled the existing D writer.')
                    self.assertFalse(any(sql.startswith(('BEGIN', 'DELETE', 'UPDATE', 'INSERT', 'COMMIT', 'ROLLBACK'))
                                         for sql in observed), 'D wrote or changed a boundary inside the H writer.')
                    self.assertTrue(proof.eligible)
                self.assertEqual(f.store.db.total_changes - before_h, proof.changes)
                after_h = f.store.db.total_changes
                f.bridge_db.set_trace_callback(None)
                # H has committed. The same caller-owned D transaction can now
                # participate legitimately; the participant still does not begin.
                with f.store.lock, f.bridge.lock:
                    self.assertEqual(entry.prune_in([row], f.now), [])
                    self.assertTrue(f.bridge_db.in_transaction)
                    f.bridge_db.commit()
                self.assertEqual(f.store.db.total_changes, after_h)
                self.assertEqual(proof.changes, 1)
                self.assertEqual(f.bridge_db.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                    (identity.id,)).fetchone(), (2,))
                self.assertFalse(f.store.db.in_transaction or f.bridge_db.in_transaction)
            finally:
                f.bridge_db.set_trace_callback(None)
                if f.bridge_db.in_transaction:
                    f.bridge_db.rollback()

    def test_owned_prune_commits_one_d_unit_and_returns_exact_deleted_ids_without_host_work(self):
        fresh_identity, fresh = self.owner(created=NOW)
        identity, old = self.owner()
        historical, historical_raw = self.historical()
        before_h = snapshot(self.store.db)
        commits = []
        real_commit = OwnerOperations.commit_transaction
        def inspected_commit(operations):
            if operations.db is self.delivery:
                commits.append(True)
                self.assertTrue(self.delivery.in_transaction)
                self.assertFalse(self.store.db.in_transaction, 'D commit overlapped an H writer.')
                self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(1,)])
                self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?',
                                                (historical['request_id'],)), [(historical_raw,)])
                self.assertIsNone(self.delivery.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone())
            return real_commit(operations)
        with patch.object(OwnerOperations, 'commit_transaction', inspected_commit):
            retained, expired = self.entry.prune([old, fresh, historical], NOW)
        self.assertEqual(commits, [True])
        self.assertEqual(retained, [fresh])
        self.assertIsInstance(expired, frozenset)
        self.assertEqual(expired, frozenset((identity.id, historical['request_id'])))
        self.assertFalse(self.delivery.in_transaction or self.store.db.in_transaction)
        self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), [])
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
        self.assertEqual(self.read_other('SELECT record FROM owner_historical_bindings WHERE id=?',
                                        (historical['request_id'],)), [])
        self.assertIsNone(self.delivery.execute('SELECT id FROM owner_admissions WHERE id=?',
                                               (historical['request_id'],)).fetchone())
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (fresh_identity.id,)), [(1,)])
        self.assertEqual(snapshot(self.store.db), before_h)
        for _ in range(2):
            changes = self.delivery.total_changes
            self.assertEqual(self.entry.prune([old, fresh, historical], NOW), ([fresh], frozenset()))
            self.assertEqual(self.delivery.total_changes, changes)

    def test_owned_prune_rolls_back_late_delete_change_failure_and_leaves_connections_idle(self):
        identity, row = self.owner()
        before_h = snapshot(self.store.db)
        original = self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,))
        with self.h, self.d, self.delivery:
            self.delivery.execute("CREATE TRIGGER fictional_owned_retention_abort AFTER INSERT ON owner_changes "
                "WHEN NEW.kind='delete' BEGIN SELECT RAISE(ABORT,'Fictional owned retention fault'); END")
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, 'Fictional owned retention fault'):
                self.entry.prune([row], NOW)
            self.assertFalse(self.delivery.in_transaction or self.store.db.in_transaction)
            self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), original)
            self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(1,)])
            self.assertEqual(self.delivery.execute("SELECT COUNT(*) FROM owner_changes WHERE kind='delete'").fetchone(), (0,))
            self.assertEqual(snapshot(self.store.db), before_h)
        finally:
            with self.h, self.d, self.delivery:
                self.delivery.execute('DROP TRIGGER fictional_owned_retention_abort')

    def test_owned_prune_lost_commit_answer_keeps_the_delete_and_two_repeats_mint_nothing(self):
        identity, row = self.owner()
        before_h = snapshot(self.store.db)
        committed = []
        real_commit = OwnerOperations.commit_transaction
        def committed_then_lost(operations):
            result = real_commit(operations)
            if operations.db is self.delivery:
                committed.append(True)
                self.assertFalse(self.delivery.in_transaction)
                self.assertEqual(self.read_other('SELECT data FROM requests WHERE id=?', (identity.id,)), [])
                raise sqlite3.OperationalError('Fictional lost retention commit answer.')
            return result
        with patch.object(OwnerOperations, 'commit_transaction', committed_then_lost):
            with self.assertRaisesRegex(sqlite3.OperationalError, 'Fictional lost retention commit answer'):
                self.entry.prune([row], NOW)
        self.assertEqual(committed, [True])
        self.assertFalse(self.delivery.in_transaction or self.store.db.in_transaction)
        self.assertEqual(snapshot(self.store.db), before_h)
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
        for _ in range(2):
            before = tuple(self.delivery.iterdump()), self.delivery.total_changes
            self.assertEqual(self.entry.prune([row], NOW), ([], frozenset()))
            self.assertEqual((tuple(self.delivery.iterdump()), self.delivery.total_changes), before)
        self.assertEqual(self.delivery.execute("SELECT COUNT(*) FROM owner_changes WHERE id=? AND kind='delete'",
                                              (identity.id,)).fetchone(), (1,))

    def test_busy_host_read_stays_retryable_at_both_retention_preflights(self):
        host_path = next(item[2] for item in self.store.db.execute('PRAGMA database_list') if item[1] == 'main')
        timeout = self.store.db.execute('PRAGMA busy_timeout').fetchone()[0]
        try:
            self.store.db.execute('PRAGMA busy_timeout=50')
            for boundary in ('owned', 'participant'):
                with self.subTest(boundary=boundary):
                    identity, row = self.owner()
                    before = snapshot(self.store.db), snapshot(self.delivery)
                    with closing(sqlite3.connect(host_path, timeout=.05, isolation_level=None)) as other:
                        other.execute('BEGIN EXCLUSIVE')
                        try:
                            if boundary == 'owned':
                                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'):
                                    self.entry.prune([row], NOW)
                            else:
                                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'), self.writer():
                                    self.entry.prune_in([row], NOW)
                        finally:
                            other.rollback()
                    self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
                    retained, expired = self.entry.prune([row], NOW)
                    self.assertEqual((retained, expired), ([], frozenset({identity.id})))
        finally:
            self.store.db.execute('PRAGMA busy_timeout=' + str(timeout))

    def test_owned_prune_refuses_preexisting_writer_without_adopting_or_settling_it(self):
        _, row = self.owner()
        for side in ('H', 'D'):
            with self.subTest(side=side), self.h, self.d:
                caller = self.store.db if side == 'H' else self.delivery
                caller.execute('BEGIN IMMEDIATE')
                if side == 'D':
                    caller.execute('UPDATE requests SET data=? WHERE id=?',
                                   (json.dumps(dict(row, state='queued', launched=True)), row['request_id']))
                before = snapshot(self.store.db), snapshot(self.delivery)
                observed = []
                self.delivery.set_trace_callback(observed.append)
                try:
                    self.assert_refusal(lambda: self.entry.prune([row], NOW))
                    self.assertEqual(observed, [], 'Owned prune opened or settled a caller D writer.')
                    self.delivery.set_trace_callback(None)
                    self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
                    self.assertTrue(caller.in_transaction)
                finally:
                    self.delivery.set_trace_callback(None)
                    caller.rollback()

    @unittest.skipUnless(native_supported(), 'Native attachment markers are unavailable.')
    def test_owned_prune_refuses_real_native_host_writer_before_d_begin_then_succeeds_after_host_commit(self):
        host = self.host_unsent(created=NOW)
        with native_fixture(guarded=True) as f:
            peer_bridge.shared_schema(f.bridge_db)
            f.bridge_db.commit()
            with f.bridge_db:
                f.bridge_db.execute('CREATE TABLE foreign_ids (id TEXT PRIMARY KEY NOT NULL,class TEXT NOT NULL)')
                f.bridge_db.execute(row_import.HISTORICAL_SQL)
            f.bridge.lock = unit_fixture.BoundedRankedLock('D-owned-native-retention', 2)
            views = StorageViews.split(f.store.db, f.store.lock, f.bridge_db, f.bridge.lock)
            entry = SplitRequestStore(views, HostProtection(f.store, views))
            row = f.row(created=f.now - messaging.RETENTION - 1)
            identity = owner_protocol.Identity(row)
            f.bridge.admit(identity, now=row['created'])
            before_h, before_d = f.store.db.total_changes, f.bridge_db.total_changes
            observed = []
            f.bridge_db.set_trace_callback(observed.append)
            try:
                # Valid product precondition schedule: D is idle throughout H's
                # real writer; the owning prune refuses before opening D.
                with f.native.ordinary_writer() as proof:
                    self.assertIsInstance(proof, OrdinaryChanges)
                    f.store._write_request(host, proof)
                    self.assertEqual(proof.changes, 1, 'The native writer made no counted H change.')
                    self.assert_refusal(lambda: entry.prune([row], f.now))
                    self.assertEqual(proof.changes, 1)
                    self.assertEqual(f.bridge_db.total_changes, before_d)
                    self.assertFalse(f.bridge_db.in_transaction)
                    self.assertFalse(any(sql.startswith('BEGIN') for sql in observed),
                                     'Owned D prune began inside the real H writer.')
                    self.assertTrue(proof.eligible)
            finally:
                f.bridge_db.set_trace_callback(None)
            self.assertEqual(f.store.db.total_changes - before_h, proof.changes)
            after_h = f.store.db.total_changes
            retained, expired = entry.prune([row], f.now)
            self.assertEqual(retained, [])
            self.assertEqual(expired, frozenset((identity.id,)))
            self.assertEqual(f.store.db.total_changes, after_h)
            self.assertEqual(proof.changes, 1)
            self.assertEqual(f.bridge_db.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                (identity.id,)).fetchone(), (2,))
            self.assertFalse(f.store.db.in_transaction or f.bridge_db.in_transaction)


    def test_whole_batch_refuses_changed_owner_immutable_bytes_before_any_peer_or_owner_mutation(self):
        identity, owner = self.owner()
        peer = self.peer()
        changed = dict(owner, question='Different fictional immutable request text.')
        with self.h, self.d, self.delivery:
            self.delivery.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(changed), identity.id))
        # Put a valid peer first: its lifecycle/preview must not be touched before
        # the later invalid owner has completed the whole-batch preflight.
        with self.h, self.d:
            self.delivery.execute('BEGIN IMMEDIATE')
            try:
                before = snapshot(self.store.db), snapshot(self.delivery)
                lifecycle = peer_lifecycle.get(self.delivery, peer['request_id'])
                self.assert_refusal(lambda: self.entry.prune_in([peer, owner], NOW))
                self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
                self.assertEqual(peer_lifecycle.get(self.delivery, peer['request_id']), lifecycle)
                self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                      (identity.id,)).fetchone(), (1,))
                self.assertEqual(self.delivery.execute("SELECT COUNT(*) FROM owner_changes WHERE kind='delete'").fetchone(), (0,))
            finally:
                self.delivery.rollback()

    def test_absent_delivery_body_with_protected_alias_never_changes_hold_or_preview(self):
        for protection in ('D-foreign-reservation', 'H-marker'):
            with self.subTest(protection=protection):
                peer = self.peer()
                ident = peer['request_id']
                with self.h, self.d, self.delivery:
                    self.delivery.execute('DELETE FROM requests WHERE id=?', (ident,))
                    if protection == 'D-foreign-reservation':
                        # Deliberately damaged retained alias: the normal
                        # namespace reservation refuses this admitted peer ID.
                        self.delivery.execute('INSERT INTO foreign_ids VALUES (?,?)', (ident, 'attachment'))
                if protection == 'H-marker':
                    # A stored protected H alias with no D body. No admission
                    # is granted and no ordinary path is used to bypass it.
                    marked = dict(peer, attachment_owner_version=1)
                    with self.h, self.store.db:
                        self.store.db.execute('INSERT INTO requests VALUES (?,?)', (ident, json.dumps(marked)))
                previous = snapshot(self.store.db), snapshot(self.delivery)
                lifecycle = peer_lifecycle.get(self.delivery, ident)
                preview = self.delivery.execute('SELECT preview FROM shared_bridge_requests WHERE transport_id=?',
                                                (ident,)).fetchone()
                self.assertTrue(preview[0], 'The prepared preview must be present to prove protection.')
                self.assertEqual(lifecycle['execution'], 'running')
                for _ in range(2):
                    self.prune([peer])
                    self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), previous)
                    self.assertEqual(peer_lifecycle.get(self.delivery, ident), lifecycle)
                    self.assertEqual(self.delivery.execute('SELECT preview FROM shared_bridge_requests WHERE transport_id=?',
                                                          (ident,)).fetchone(), preview)
                    self.assertIsNone(peer_lifecycle.hold_episode(peer_lifecycle.get(self.delivery, ident)))

    def test_real_delivery_reader_refuses_retention_commit_rolls_back_then_prunes_once_after_release(self):
        identity, row = self.owner()
        before_h = snapshot(self.store.db)
        before_d = tuple(self.delivery.iterdump())
        with closing(sqlite3.connect(str(self.delivery_path), timeout=.05, isolation_level=None)) as reader:
            reader.execute('BEGIN')
            original = reader.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone()
            self.assertIsNotNone(original)
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked|busy'):
                    self.entry.prune([row], NOW)
                self.assertFalse(self.delivery.in_transaction, 'A refused retention COMMIT left the D writer open.')
                self.assertFalse(self.store.db.in_transaction)
                self.assertEqual(tuple(self.delivery.iterdump()), before_d)
                self.assertEqual(reader.execute('SELECT data FROM requests WHERE id=?', (identity.id,)).fetchone(), original)
                self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                      (identity.id,)).fetchone(), (1,))
                self.assertEqual(snapshot(self.store.db), before_h)
            finally:
                reader.rollback()
        self.assertEqual(self.entry.prune([row], NOW), ([], frozenset((identity.id,))))
        self.assertEqual(self.read_other('SELECT rev FROM owner_admissions WHERE id=?', (identity.id,)), [(2,)])
        before_repeat = tuple(self.delivery.iterdump()), self.delivery.total_changes
        for _ in range(2):
            self.assertEqual(self.entry.prune([row], NOW), ([], frozenset()))
            self.assertEqual((tuple(self.delivery.iterdump()), self.delivery.total_changes), before_repeat)
            self.assertEqual(snapshot(self.store.db), before_h)


    def test_old_clear_shared_peer_with_damaged_fixed_metadata_is_set_aside_while_owner_prunes(self):
        identity, owner = self.owner()
        peer = self.peer()
        ident = peer['request_id']
        with self.h, self.d, self.delivery:
            self.delivery.execute('UPDATE requests SET data=? WHERE id=?', ('{}', ident))
        self.assertEqual(self.entry.protection.point(ident), ('clear', ('{}',)))
        original = self.delivery.execute('SELECT target,created FROM shared_bridge_requests WHERE transport_id=?',
                                         (ident,)).fetchone()
        changes = (('target', 'z:' + uid()), ('target', ''), ('target', 'x:not-a-native-uuid'), ('created', float('-inf')))
        for field, value in changes:
            with self.subTest(field=field, value=value):
                # Explicitly damaged immutable table data. Neither the shared
                # admission writer nor a new admission API authorizes this edit.
                with self.h, self.d, self.delivery:
                    self.delivery.execute('UPDATE shared_bridge_requests SET ' + field + '=? WHERE transport_id=?',
                                          (value, ident))
                with self.h, self.d:
                    self.delivery.execute('BEGIN IMMEDIATE')
                    try:
                        before_h = snapshot(self.store.db)
                        before_peer = self.delivery.execute('SELECT * FROM shared_bridge_requests WHERE transport_id=?',
                                                            (ident,)).fetchone()
                        before_execution = self.delivery.execute('SELECT * FROM peer_execution WHERE request_id=?',
                                                                 (ident,)).fetchone()
                        self.assertEqual(self.entry.prune_in([owner], NOW), [])
                        self.assertEqual(snapshot(self.store.db), before_h)
                        self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                              (identity.id,)).fetchone(), (2,))
                        self.assertEqual(self.delivery.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone(), ('{}',))
                        self.assertEqual(self.delivery.execute("SELECT COUNT(*) FROM owner_changes WHERE kind='delete'").fetchone(), (1,))
                        self.assertEqual(self.delivery.execute('SELECT * FROM shared_bridge_requests WHERE transport_id=?',
                                                              (ident,)).fetchone(), before_peer)
                        self.assertEqual(self.delivery.execute('SELECT * FROM peer_execution WHERE request_id=?',
                                                              (ident,)).fetchone(), before_execution)
                    finally:
                        self.delivery.rollback()
                with self.h, self.d, self.delivery:
                    self.delivery.execute('UPDATE shared_bridge_requests SET target=?,created=? WHERE transport_id=?',
                                          (*original, ident))

    def test_old_shared_peer_with_clear_host_overlap_or_owner_authority_refuses_the_whole_batch(self):
        identity, owner = self.owner()
        peer = self.peer()
        ident = peer['request_id']
        built_owner = self.prepared_owner(ident=ident)
        owner_identity = owner_protocol.Identity(built_owner)
        historical = row_import.HistoricalBinding(ident, json.dumps(built_owner)).dump()
        with self.h, self.d, self.delivery:
            self.delivery.execute('DELETE FROM requests WHERE id=?', (ident,))
        for conflict in ('clear-H-body', 'owner-binding', 'historical-binding'):
            with self.subTest(conflict=conflict):
                # These are explicit damaged aliases after real builders ran.
                # Normal owner/historical admission must never create this
                # dual authority, and no admission check is weakened here.
                if conflict == 'clear-H-body':
                    with self.h, self.store.db:
                        self.store.db.execute('INSERT INTO requests VALUES (?,?)', (ident, json.dumps(built_owner)))
                    self.assertEqual(self.entry.protection.point(ident)[0], 'clear')
                elif conflict == 'owner-binding':
                    with self.h, self.d, self.delivery:
                        self.delivery.execute('INSERT INTO owner_admissions VALUES (?,?,?,?,?)',
                                              (ident, owner_identity.digest, 'accepted', OLD, 1))
                        self.delivery.execute('INSERT INTO owner_record_identity VALUES (?,?)',
                                              (ident, json.dumps(owner_identity.dump())))
                else:
                    with self.h, self.d, self.delivery:
                        self.delivery.execute('INSERT INTO owner_historical_bindings VALUES (?,?)',
                                              (ident, json.dumps(historical)))
                with self.h, self.d:
                    self.delivery.execute('BEGIN IMMEDIATE')
                    try:
                        before = snapshot(self.store.db), snapshot(self.delivery)
                        self.assert_refusal(lambda: self.entry.prune_in([owner], NOW))
                        self.assertEqual((snapshot(self.store.db), snapshot(self.delivery)), before)
                        self.assertEqual(self.delivery.execute('SELECT rev FROM owner_admissions WHERE id=?',
                                                              (identity.id,)).fetchone(), (1,))
                        self.assertIsNotNone(self.delivery.execute('SELECT data FROM requests WHERE id=?',
                                                                 (identity.id,)).fetchone())
                    finally:
                        self.delivery.rollback()
                with self.h, self.store.db:
                    self.store.db.execute('DELETE FROM requests WHERE id=?', (ident,))
                with self.h, self.d, self.delivery:
                    self.delivery.execute('DELETE FROM owner_record_identity WHERE id=?', (ident,))
                    self.delivery.execute('DELETE FROM owner_admissions WHERE id=?', (ident,))
                    self.delivery.execute('DELETE FROM owner_historical_bindings WHERE id=?', (ident,))


if __name__ == '__main__':
    unittest.main()
