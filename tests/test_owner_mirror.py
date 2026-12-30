"""Two-file owner mirrors retain revisions without losing local annotations."""
from contextlib import closing, contextmanager
import copy
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
import officer_owner_mirror as mirror_module
from officer_owner_mirror import HostMirror, InvalidMirrorRecord, MirrorError
from duplum.owner_protocol import BridgeAdmissions, Identity, RecordError, initialize
from attachments_owner_transport import OrdinaryChanges

NOW = 100000


class FaultConnection(sqlite3.Connection):
    before_commit = None
    after_commit = None
    fail_sql = None
    failure = None

    def execute(self, sql, *args, **kwargs):
        if self.fail_sql is not None and sql.startswith(self.fail_sql):
            self.fail_sql = None
            raise self.failure
        return super().execute(sql, *args, **kwargs)

    def commit(self):
        error, self.before_commit = self.before_commit, None
        if error is not None:
            raise error
        super().commit()
        error, self.after_commit = self.after_commit, None
        if error is not None:
            raise error


class AttemptLock:
    """Observe the competing attempt on the same fixture mutex."""
    def __init__(self, lock, attempted, waiter):
        self.lock, self.attempted, self.waiter = lock, attempted, waiter

    def __enter__(self):
        if threading.current_thread().name == self.waiter:
            self.attempted.set()
        self.lock.acquire()
        return self

    def __exit__(self, *args):
        self.lock.release()


class RankedLock:
    def __init__(self, lock, rank, held, events):
        self.lock, self.rank, self.held, self.events = lock, rank, held, events

    def __enter__(self):
        if not self.held.get(self.rank) and any(rank > self.rank for rank in self.held):
            raise AssertionError('mirror acquired the host mutex after the bridge mutex')
        self.lock.acquire()
        self.held[self.rank] = self.held.get(self.rank, 0) + 1
        self.events.append(self.rank)
        return self

    def __exit__(self, *args):
        self.held[self.rank] -= 1
        if not self.held[self.rank]:
            del self.held[self.rank]
        self.lock.release()


class OwnerMirrorTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(os.path.realpath(temporary.name))
        self.host = sqlite3.connect(str(self.root / 'host.sqlite3'), check_same_thread=False,
                                    isolation_level=None, factory=FaultConnection)
        self.delivery = sqlite3.connect(str(self.root / 'bridge.sqlite3'), check_same_thread=False)
        self.addCleanup(self.host.close)
        self.addCleanup(self.delivery.close)
        self.host_lock, self.bridge_lock = threading.RLock(), threading.RLock()
        mirror_module.initialize(self.host)
        initialize(self.delivery)
        self.mirror = HostMirror(self.host, self.host_lock)
        self.bridge = BridgeAdmissions(self.delivery, self.bridge_lock,
                                        limits=dict(max_pending=256, max_records=256))
        self.number = 0

    def identity(self, *, created=NOW, runtime='codex'):
        self.number += 1
        row = dict(request_id=str(uuid.uuid4()), agent='x:11111111-1111-4111-8111-111111111111',
                   question='Fictional question ' + str(self.number), author='motet',
                   envelope='Fictional immutable envelope ' + str(self.number), created=created,
                   state='sending', reply='', error='', launched=False, runtime=runtime,
                   path='fictional-transcript.jsonl', inode=1, device=1, cursor=0, name='Fictional chat')
        if runtime == 'antigravity':
            row.update(agent='a:11111111-1111-4111-8111-111111111111', transport='antigravity_messages')
        return Identity(row)

    @contextmanager
    def writer(self):
        with self.host_lock:
            self.host.execute('BEGIN IMMEDIATE')
            try:
                yield
                self.host.commit()
            except BaseException:
                self.host.rollback()
                raise

    def stage(self, identity, **kwargs):
        with self.writer():
            return self.mirror.stage(identity, identity.row, **kwargs)

    def admitted(self, **kwargs):
        identity = self.identity(**kwargs)
        self.stage(identity)
        self.assertEqual(self.bridge.admit(identity, now=identity.created + 1)['outcome'], 'accepted')
        return identity

    def saved(self, identity, **updates):
        row = self.bridge.record(identity.id, identity.digest)['row']
        row.update(updates)
        return self.bridge.save(identity.id, identity.digest, row)

    def poison_stored_body(self, identity, **updates):
        """Represent an already stored legacy/damaged row, bypassing no reader."""
        row = self.bridge.record(identity.id, identity.digest)['row']
        row.update(updates)
        with self.bridge_lock, self.delivery:
            self.delivery.execute('UPDATE requests SET data=? WHERE id=?', (json.dumps(row), identity.id))

    def cursor(self):
        with self.host_lock:
            return self.host.execute('SELECT cursor FROM owner_mirror_cursor WHERE singleton=1').fetchone()[0]

    @staticmethod
    def batch(record, cursor):
        return dict(changes=[dict(record, seq=cursor)], cursor=cursor, gap=False)

    def test_stage_and_remove_do_not_commit_the_callers_transaction(self):
        identity = self.identity()
        with self.assertRaises(MirrorError):
            self.mirror.stage(identity, identity.row)
        with self.host_lock:
            self.host.execute('BEGIN IMMEDIATE')
            self.assertTrue(self.mirror.stage(identity, identity.row))
            self.assertTrue(self.host.in_transaction)
            self.host.rollback()
        self.assertIsNone(self.mirror.raw(identity.id))
        self.stage(identity)
        with self.assertRaises(MirrorError):
            self.mirror.remove(identity.id, identity.digest)
        with self.host_lock:
            self.host.execute('BEGIN IMMEDIATE')
            self.assertTrue(self.mirror.remove(identity.id, identity.digest))
            self.assertTrue(self.host.in_transaction)
            self.host.rollback()
        self.assertIsNotNone(self.mirror.raw(identity.id))

    def test_same_identity_stage_does_not_reset_revision_data_or_annotations(self):
        identity = self.admitted()
        self.saved(identity, state='answered', reply='Fictional answer.')
        self.mirror.refresh(self.bridge, NOW)
        self.mirror.add_warning(identity.id, identity.digest, 'Fictional local warning.')
        before = self.mirror.raw(identity.id)
        self.assertFalse(self.stage(identity))
        self.assertEqual(self.mirror.raw(identity.id), before)

    def test_different_hash_stage_refuses_without_overwriting(self):
        identity = self.admitted()
        different = Identity(dict(identity.row, question='Different fictional text.'))
        before = self.mirror.raw(identity.id)
        with self.assertRaises(MirrorError):
            self.stage(different)
        self.assertEqual(self.mirror.raw(identity.id), before)

    def test_staging_checks_the_admissions_immutable_message_fields(self):
        identity = self.identity()
        with self.writer():
            with self.assertRaises(MirrorError):
                self.mirror.stage(identity, dict(identity.row, question='Different fictional text.'))
        self.assertIsNone(self.mirror.raw(identity.id))

    def test_creation_times_keep_the_protocols_finite_only_contract(self):
        for created in (-10, 253402300800.0):
            with self.subTest(created=created):
                identity = self.admitted(created=created)
                self.mirror.refresh(self.bridge, created + 1)
                self.assertEqual(self.mirror.copy(identity.id)['created'], created)
        rounded = self.identity(created=1e40)
        self.stage(rounded)
        self.assertEqual(self.mirror.raw(rounded.id)['expiry'], rounded.created)
        self.mirror.prune(rounded.created)
        self.assertIsNone(self.mirror.copy(rounded.id))

    def test_greater_revision_wins_and_stale_delivery_does_not_regress(self):
        identity = self.admitted()
        old = self.bridge.record(identity.id, identity.digest)
        newer = self.saved(identity, state='answered', reply='Fictional answer.')
        self.mirror.apply(self.batch(newer, 2), NOW)
        self.mirror.apply(self.batch(old, 3), NOW)
        self.assertEqual(self.mirror.raw(identity.id)['rev'], newer['rev'])
        self.assertEqual(self.mirror.copy(identity.id)['reply'], 'Fictional answer.')
        self.assertEqual(self.cursor(), 3)

    def test_local_unknown_keeps_high_water_and_same_revision_replaces_overlay(self):
        identity = self.admitted()
        old = self.bridge.record(identity.id, identity.digest)
        current = self.saved(identity, state='answered', reply='Fictional current answer.')
        self.mirror.refresh(self.bridge, NOW)
        with self.writer():
            self.mirror.mark_unknown(identity.id, identity.digest, 'Fictional uncertain admission.')
        self.mirror.apply(self.batch(old, 3), NOW)
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 2)
        self.assertTrue(self.mirror.raw(identity.id)['local_unknown'])
        self.assertEqual(self.mirror.copy(identity.id)['state'], 'unknown')
        self.mirror.apply(self.batch(current, 4), NOW)
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 2)
        self.assertFalse(self.mirror.raw(identity.id)['local_unknown'])
        self.assertEqual((self.mirror.copy(identity.id)['state'], self.mirror.copy(identity.id)['reply']),
                         ('answered', 'Fictional current answer.'))

    def test_late_antigravity_answer_replaces_expired_by_revision(self):
        identity = self.admitted(runtime='antigravity')
        self.saved(identity, state='expired', error='No matching reply yet.')
        self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(self.mirror.copy(identity.id)['state'], 'expired')
        self.saved(identity, state='answered', reply='Fictional late answer.', error='')
        self.mirror.refresh(self.bridge, NOW)
        self.assertEqual((self.mirror.copy(identity.id)['state'], self.mirror.copy(identity.id)['reply']),
                         ('answered', 'Fictional late answer.'))

    def test_annotations_survive_updates_and_warning_lines_are_deduplicated(self):
        identity = self.admitted()
        self.mirror.add_warning(identity.id, identity.digest, 'First warning.\nShared warning.')
        self.mirror.record_opened(identity.id, identity.digest, NOW + 2)
        self.saved(identity, state='answered', reply='Fictional answer.',
                   delivery_warning='Shared warning.\nBridge warning.', host_annotations={'opened': ['forged']})
        self.mirror.refresh(self.bridge, NOW + 3)
        row = self.mirror.copy(identity.id)
        self.assertEqual(row['delivery_warning'].splitlines(), ['Shared warning.', 'Bridge warning.', 'First warning.'])
        self.assertEqual(row['host_annotations']['opened'], [dict(at=NOW + 2, outcome='opened')])
        self.assertEqual(row['host_annotations']['warnings'], ['First warning.', 'Shared warning.'])
        # Host commands never call D.save or copy their whole combined row back.
        self.assertEqual(self.bridge.record(identity.id, identity.digest)['row']['host_annotations'], {'opened': ['forged']})

    def test_copy_and_raw_are_defensive_and_optional_hash_is_bound(self):
        identity = self.admitted()
        row = self.mirror.copy(identity.id)
        row['question'] = 'Changed only in the returned object.'
        row['host_annotations']['warnings'].append('Changed only in the returned object.')
        saved = self.mirror.raw(identity.id)
        saved['data']['question'] = 'Changed only in the returned object.'
        self.assertEqual(self.mirror.copy(identity.id)['question'], identity.row['question'])
        self.assertEqual(self.mirror.copy(identity.id)['host_annotations']['warnings'], [])
        self.assertIsNone(self.mirror.copy(identity.id, 'f' * 64))

    def test_bridge_pruning_does_not_delete_a_retained_local_copy(self):
        identity = self.admitted()
        self.mirror.refresh(self.bridge, NOW)
        self.bridge.prune(identity.id, identity.digest)
        self.mirror.refresh(self.bridge, NOW + 1)
        self.assertIsNotNone(self.mirror.copy(identity.id))
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 2)
        self.assertEqual(self.mirror.copy(identity.id)['question'], identity.row['question'])

    def test_local_expiry_and_explicit_removal_are_never_resurrected(self):
        identity = self.admitted()
        self.mirror.refresh(self.bridge, NOW)
        self.saved(identity, state='answered', reply='A newer fictional answer.')
        self.mirror.refresh(self.bridge, NOW + mirror_module.RETENTION)
        self.assertIsNone(self.mirror.copy(identity.id))
        self.mirror.apply(self.batch(self.bridge.record(identity.id, identity.digest), 20), NOW + mirror_module.RETENTION)
        self.assertIsNone(self.mirror.copy(identity.id))
        other = self.admitted(created=NOW + mirror_module.RETENTION)
        with self.writer():
            self.mirror.remove(other.id, other.digest)
        self.mirror.apply(self.batch(self.bridge.record(other.id, other.digest), 21), NOW + mirror_module.RETENTION)
        self.assertIsNone(self.mirror.copy(other.id))

    def test_public_prune_uses_exact_expiry_and_the_supplied_writer_proof(self):
        expired = self.admitted(created=NOW - mirror_module.RETENTION)
        retained = self.admitted(created=NOW + 1)
        proofs = []
        @contextmanager
        def native_writer():
            with self.writer():
                proof, before = OrdinaryChanges(), self.host.total_changes
                yield proof
                self.assertEqual(proof.changes, self.host.total_changes - before)
                proofs.append(proof.changes)
        self.mirror = HostMirror(self.host, self.host_lock, writer=native_writer)
        self.assertEqual(self.mirror.prune(NOW - 1), 0)
        self.assertIsNotNone(self.mirror.copy(expired.id))
        self.assertEqual(self.mirror.prune(NOW), 1)
        self.assertIsNone(self.mirror.copy(expired.id))
        self.assertIsNotNone(self.mirror.copy(retained.id))
        self.assertEqual(proofs, [0, 1])
        self.assertFalse(self.host.in_transaction)

    def test_changed_hash_is_isolated_while_earlier_copy_and_cursor_commit(self):
        first, second = self.admitted(), self.admitted()
        changed = self.saved(first, state='answered', reply='Fictional answer.')
        other = self.bridge.record(second.id, second.digest)
        old = self.mirror.raw(first.id)
        batch = dict(changes=[dict(changed, seq=1), dict(other, hash='f' * 64, seq=2)], cursor=2, gap=False)
        self.assertEqual(self.mirror.apply(batch, NOW), 2)
        self.assertEqual(self.mirror.raw(first.id)['data'], changed['row'])
        self.assertGreater(self.mirror.raw(first.id)['rev'], old['rev'])
        self.assertEqual(self.mirror.raw(second.id)['rev'], 0)
        self.assertEqual(self.cursor(), 2)
        self.assertEqual(self.mirror.bad_records,
                         [dict(request_id=second.id, hash='f' * 64, rev=other['rev'], reason='identity_mismatch')])

    def test_refusal_or_changed_message_is_not_a_delivery_revision(self):
        identity = self.admitted()
        record = self.bridge.record(identity.id, identity.digest)
        for damaged in (dict(record, kind='refused', row=None), dict(record, kind='refused')):
            with self.subTest(record=damaged):
                with self.assertRaises(MirrorError):
                    self.mirror.apply(self.batch(damaged, 1), NOW)
                self.assertEqual(self.cursor(), 0)
                self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)
        damaged = dict(record, row=dict(record['row'], question='Different fictional words.'))
        with self.writer(), self.assertRaises(InvalidMirrorRecord) as caught:
            self.mirror.apply_record(damaged, NOW)
        descriptor = dict(request_id=identity.id, hash=identity.digest, rev=record['rev'], reason='invalid_record')
        self.assertEqual(caught.exception.descriptor, descriptor)
        self.assertEqual(self.mirror.apply(self.batch(damaged, 1), NOW), 1)
        self.assertEqual(self.mirror.bad_records, [descriptor])
        self.assertEqual(self.cursor(), 1)
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)
        self.assertEqual(self.mirror.copy(identity.id)['question'], identity.row['question'])

    def test_cursor_and_copy_rollback_together_on_sql_or_commit_failure(self):
        identity = self.admitted()
        batch = self.bridge.changes(0)
        before = self.mirror.raw(identity.id)
        for point in ('sql', 'commit'):
            with self.subTest(point=point):
                error = sqlite3.OperationalError('Fictional mirror failure.')
                if point == 'sql':
                    self.host.fail_sql, self.host.failure = 'UPDATE owner_mirror_cursor', error
                else:
                    self.host.before_commit = error
                with self.assertRaises(sqlite3.OperationalError) as caught:
                    self.mirror.apply(batch, NOW)
                self.assertIs(caught.exception, error)
                self.assertEqual(self.mirror.raw(identity.id), before)
                self.assertEqual(self.cursor(), 0)

    def test_lost_commit_acknowledgement_replays_without_regressing(self):
        identity = self.admitted()
        batch = self.bridge.changes(0)
        error = sqlite3.OperationalError('Fictional lost mirror acknowledgement.')
        self.host.after_commit = error
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.mirror.apply(batch, NOW)
        self.assertIs(caught.exception, error)
        saved = self.mirror.raw(identity.id)
        self.assertEqual((saved['rev'], self.cursor()), (1, batch['cursor']))
        self.mirror.apply(batch, NOW)
        self.assertEqual(self.mirror.raw(identity.id), saved)

    def test_upkeep_applies_one_page_per_tick_and_keeps_the_bridge_log(self):
        identities = [self.admitted(created=NOW - (130 - index) * 61) for index in range(130)]
        original = self.bridge.changes
        held, events = {}, []
        self.mirror.lock = RankedLock(self.host_lock, 1, held, events)
        self.bridge.lock = RankedLock(self.bridge_lock, 2, held, events)

        def read(cursor, limit):
            self.assertFalse(self.host.in_transaction)
            self.assertEqual(held, {1: 1, 2: 1})
            return original(cursor, limit)

        with patch.object(self.bridge, 'changes', side_effect=read) as read_page:
            for target in (64, 128, 130):
                with self.subTest(cursor=target):
                    events.clear()
                    self.assertEqual(self.mirror.upkeep(self.bridge, NOW), target)
                    self.assertEqual(self.cursor(), target)
                    self.assertEqual(events[:2], [1, 2])
                    self.assertEqual(held, {})
                    self.assertEqual(self.mirror.raw(identities[target - 1].id)['rev'], 1)
                    if target < len(identities):
                        self.assertEqual(self.mirror.raw(identities[target].id)['rev'], 0)
        self.assertEqual([call.args for call in read_page.call_args_list], [(0, 64), (64, 64), (128, 64)])
        self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM owner_changes').fetchone(), (130,))

    def test_upkeep_resumes_after_a_failed_host_commit_while_delivery_continues(self):
        identity = self.admitted()
        self.host.before_commit = sqlite3.OperationalError('Fictional private database information.')
        with self.assertLogs('officer_owner_mirror', level='WARNING') as lines:
            self.assertIsNone(self.mirror.upkeep(self.bridge, NOW))
        self.assertEqual(lines.output, ['WARNING:officer_owner_mirror:Owner mirror refresh failed.'])
        self.assertFalse(self.host.in_transaction)
        self.assertEqual(self.cursor(), 0)
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)
        self.assertEqual(self.mirror.reports(NOW), [])

        final = self.saved(identity, state='answered', reply='Fictional answer after a mirror failure.')
        self.assertEqual(self.mirror.upkeep(self.bridge, NOW + 1), 2)
        self.assertEqual(self.mirror.copy(identity.id)['reply'], final['row']['reply'])
        self.assertEqual(self.mirror.raw(identity.id)['rev'], final['rev'])

    def test_upkeep_replays_a_restored_older_host_from_its_own_cursor(self):
        saved = self.admitted()
        self.assertEqual(self.mirror.upkeep(self.bridge, NOW), 1)
        path = self.root / 'fictional-restored.sqlite3'
        with closing(sqlite3.connect(str(path), isolation_level=None)) as restored:
            self.host.backup(restored)
            older = HostMirror(restored, threading.RLock())
            final = self.saved(saved, state='answered', reply='Fictional answer after the copy.')
            another = self.admitted()
            self.assertEqual(self.mirror.upkeep(self.bridge, NOW), 3)
            self.assertEqual(older.copy(saved.id)['state'], 'sending')
            self.assertIsNone(older.copy(another.id))

            with patch.object(self.bridge, 'changes', wraps=self.bridge.changes) as changes:
                with patch.object(self.bridge, 'records', wraps=self.bridge.records) as reread:
                    self.assertEqual(older.upkeep(self.bridge, NOW + 1), 3)
                    self.assertEqual(older.upkeep(self.bridge, NOW + 2), 3)
            self.assertEqual([call.args for call in changes.call_args_list], [(1, 64), (3, 64)])
            reread.assert_not_called()
            self.assertEqual(older.copy(saved.id)['reply'], final['row']['reply'])
            self.assertEqual(older.raw(saved.id)['rev'], final['rev'])
            self.assertIsNone(older.copy(another.id))
            self.assertEqual(self.delivery.execute('SELECT COUNT(*) FROM owner_changes').fetchone(), (3,))

    def test_upkeep_reuses_bounds_for_a_real_retained_reread_after_a_gap(self):
        identities = self.many_records(65)
        head = self.delivery.execute("SELECT MAX(seq) FROM owner_changes").fetchone()[0]
        # Emulate a bridge log someone else has shortened.
        self.bridge.trim_changes(head)
        with patch.object(self.bridge, 'records', wraps=self.bridge.records) as reread:
            self.assertEqual(self.mirror.upkeep(self.bridge, NOW), head)
        pages = [call.args[0] for call in reread.call_args_list]
        self.assertEqual([len(page) for page in pages], [64, 1])
        self.assertEqual({(ident, digest) for page in pages for ident, digest in page},
                         {(item.id, item.digest) for item in identities})
        for item in identities:
            self.assertEqual(self.mirror.copy(item.id)['reply'], self.bridge.record(item.id, item.digest)['row']['reply'])

    def many_records(self, count):
        identities = []
        for index in range(count):
            identity = self.admitted(created=NOW - (count - index) * 61)
            state = ('answered', 'failed', 'unknown', 'expired')[index % 4]
            record = self.saved(identity, state=state, reply='Fictional retained answer.' if state == 'answered' else '')
            with self.writer():
                self.mirror.apply_record(record, NOW)
            self.saved(identity, state='answered', reply='Fictional refreshed answer ' + str(index))
            identities.append(identity)
        return identities

    def test_gap_rereads_every_retained_state_in_bounded_pages(self):
        identities = self.many_records(130)
        # Capture the actual head even though a normal page consumes only64.
        with self.bridge_lock:
            head = self.delivery.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone()[0]
        self.bridge.trim_changes(head)
        pages, original = [], self.bridge.records
        def read(keys):
            self.assertFalse(self.host.in_transaction)
            pages.append(list(keys))
            return original(keys)
        with patch.object(self.bridge, 'records', side_effect=read):
            self.assertEqual(self.mirror.refresh(self.bridge, NOW, page_size=17), head)
        self.assertEqual(sum(map(len, pages)), 130)
        self.assertTrue(all(1 <= len(page) <= 17 for page in pages))
        self.assertEqual({key for page in pages for key in page}, {(item.id, item.digest) for item in identities})
        for item in identities:
            expected = self.bridge.record(item.id, item.digest)['row']
            self.assertEqual(self.mirror.copy(item.id)['state'], expected['state'])
            self.assertEqual(self.mirror.copy(item.id)['reply'], expected['reply'])
        self.assertEqual(self.cursor(), head)

    def test_gap_frontier_does_not_skip_an_update_arriving_during_reread(self):
        identities = self.many_records(5)
        with self.bridge_lock:
            head = self.delivery.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone()[0]
        self.bridge.trim_changes(head)
        records, changed = self.bridge.records, []
        def read(keys):
            result = records(keys)
            if not changed:
                changed.append(True)
                self.saved(identities[0], state='answered', reply='Fictional newer answer.')
            return result
        with patch.object(self.bridge, 'records', side_effect=read):
            self.assertEqual(self.mirror.refresh(self.bridge, NOW, page_size=2), head)
        self.assertEqual(self.cursor(), head)
        self.mirror.refresh(self.bridge, NOW, page_size=2)
        self.assertGreater(self.cursor(), head)
        self.assertEqual(self.mirror.copy(identities[0].id)['reply'], 'Fictional newer answer.')

    def test_gap_failure_keeps_all_copies_and_cursor_unchanged(self):
        identities = self.many_records(3)
        with self.bridge_lock:
            head = self.delivery.execute("SELECT seq FROM sqlite_sequence WHERE name='owner_changes'").fetchone()[0]
        self.bridge.trim_changes(head)
        before = [self.mirror.raw(item.id) for item in identities]
        records, calls = self.bridge.records, []
        def incomplete(keys):
            calls.append(True)
            return records(keys) if len(calls) == 1 else []
        with patch.object(self.bridge, 'records', side_effect=incomplete):
            with self.assertRaises(MirrorError):
                self.mirror.refresh(self.bridge, NOW, page_size=2)
        self.assertEqual(self.cursor(), 0)
        self.assertEqual([self.mirror.raw(item.id) for item in identities], before)

    def test_missing_gap_evidence_never_becomes_a_refusal_or_local_deletion(self):
        identity = self.admitted()
        self.bridge.trim_changes(1)
        with patch.object(self.bridge, 'records', return_value=[None]):
            self.mirror.refresh(self.bridge, NOW)
        self.assertIsNotNone(self.mirror.copy(identity.id))
        self.assertEqual(self.mirror.copy(identity.id)['state'], 'admitting')
        self.assertEqual(self.cursor(), 1)

    def test_every_bridge_read_runs_without_a_host_transaction(self):
        identity = self.admitted()
        changes, records = self.bridge.changes, self.bridge.records
        observations = []
        def checked_changes(*args):
            observations.append(self.host.in_transaction)
            return changes(*args)
        def checked_records(*args):
            observations.append(self.host.in_transaction)
            return records(*args)
        with patch.object(self.bridge, 'changes', side_effect=checked_changes), \
                patch.object(self.bridge, 'records', side_effect=checked_records):
            self.mirror.refresh(self.bridge, NOW)
            self.saved(identity, state='answered', reply='Fictional answer.')
            self.bridge.trim_changes(2)
            self.mirror.refresh(self.bridge, NOW)
        self.assertTrue(observations)
        self.assertEqual(observations, [False] * len(observations))

    def test_refresh_acquires_host_then_bridge_mutexes_on_real_two_file_paths(self):
        identity = self.admitted()
        self.bridge.trim_changes(1)
        held, events = {}, []
        self.mirror.lock = RankedLock(self.host_lock, 1, held, events)
        self.bridge.lock = RankedLock(self.bridge_lock, 2, held, events)
        self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(events[:2], [1, 2])
        self.assertEqual(held, {})
        self.assertIsNotNone(self.mirror.copy(identity.id))

    def test_gap_cannot_be_consumed_without_refresh_and_stale_cursor_refuses(self):
        self.admitted()
        with self.assertRaises(MirrorError):
            self.mirror.apply(dict(changes=[], cursor=1, gap=True), NOW)
        self.assertEqual(self.cursor(), 0)
        self.mirror.refresh(self.bridge, NOW)
        with self.assertRaises(MirrorError):
            self.mirror.apply(dict(changes=[], cursor=0, gap=False), NOW)
        self.assertEqual(self.cursor(), 1)

    def test_transaction_participants_record_only_their_exact_sql_cursors(self):
        identity = self.identity()
        self.bridge.admit(identity, now=NOW)
        record = self.bridge.record(identity.id, identity.digest)
        proof = OrdinaryChanges()
        with self.writer():
            before = self.host.total_changes
            self.mirror.stage(identity, identity.row, proof=proof)
            self.mirror.mark_unknown(identity.id, identity.digest, 'Fictional uncertainty.', proof=proof)
            self.mirror.apply_record(record, NOW, proof=proof)
            self.mirror.remove(identity.id, identity.digest, proof=proof)
            self.assertEqual(proof.changes, 4)
            self.assertEqual(self.host.total_changes - before, proof.changes)
            self.assertTrue(self.host.in_transaction)
        self.assertIsNone(self.mirror.copy(identity.id))

    def test_supplied_writer_accounts_for_public_mutations_and_cursor(self):
        identity = self.admitted()
        proofs = []
        @contextmanager
        def native_writer():
            with self.writer():
                proof, before = OrdinaryChanges(), self.host.total_changes
                yield proof
                self.assertEqual(proof.changes, self.host.total_changes - before)
                proofs.append(proof.changes)
        self.mirror = HostMirror(self.host, self.host_lock, writer=native_writer)
        self.mirror.refresh(self.bridge, NOW)
        self.mirror.add_warning(identity.id, identity.digest, 'Fictional warning.')
        self.mirror.record_opened(identity.id, identity.digest, NOW)
        self.assertEqual(proofs, [2, 1, 1])

    def test_refresh_and_public_writers_never_borrow_a_caller_transaction(self):
        identity = self.admitted()
        with self.writer():
            with patch.object(self.bridge, 'changes', wraps=self.bridge.changes) as changes:
                with self.assertRaises(MirrorError):
                    self.mirror.refresh(self.bridge, NOW)
                changes.assert_not_called()
            with self.assertRaises(MirrorError):
                self.mirror.add_warning(identity.id, identity.digest, 'Fictional warning.')
            self.assertTrue(self.host.in_transaction)

    def test_low_level_uncertainty_and_record_apply_require_a_caller_writer(self):
        identity = self.admitted()
        record = self.bridge.record(identity.id, identity.digest)
        with self.assertRaises(MirrorError):
            self.mirror.mark_unknown(identity.id, identity.digest, 'Fictional uncertainty.')
        with self.assertRaises(MirrorError):
            self.mirror.apply_record(record, NOW)
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)

    def test_retained_keys_excludes_expired_and_refuses_overflow_instead_of_truncating(self):
        for index in range(mirror_module.MAX_RETAINED + 1):
            self.stage(self.identity(created=NOW + index))
        with self.assertRaises(MirrorError):
            self.mirror.retained_keys(NOW)
        with self.host_lock:
            first = self.host.execute('SELECT id FROM owner_copies ORDER BY created LIMIT 1').fetchone()[0]
        keys = self.mirror.retained_keys(NOW + mirror_module.RETENTION)
        self.assertEqual(len(keys), mirror_module.MAX_RETAINED)
        self.assertEqual(keys, sorted(keys))
        self.assertNotIn(first, [ident for ident, digest in keys])

    def test_invalid_batches_never_advance_the_cursor(self):
        identity = self.admitted()
        good = self.bridge.changes(0)
        invalid = [dict(good, cursor=True), dict(good, cursor=-1), dict(good, gap='false'),
                   dict(good, changes={}), dict(good, changes=[dict(good['changes'][0], seq=2)]),
                   dict(good, changes=[dict(good['changes'][0], seq=0.5)]),
                   dict(good, changes=[good['changes'][0], good['changes'][0]]),
                   dict(good, changes=[dict(good['changes'][0], seq=seq) for seq in range(1, 66)], cursor=65)]
        for index, batch in enumerate(invalid):
            with self.subTest(case=index):
                with self.assertRaises(MirrorError):
                    self.mirror.apply(batch, NOW)
                self.assertEqual(self.cursor(), 0)
                self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)

    def test_invalid_record_fields_and_nonfinite_json_refuse(self):
        identity = self.admitted()
        record = self.bridge.record(identity.id, identity.digest)
        invalid = [dict(record, rev=True), dict(record, rev=0), dict(record, hash='invalid')]
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(MirrorError):
                    self.mirror.apply(self.batch(value, 1), NOW)
                self.assertEqual(self.cursor(), 0)
        bodies = [dict(record, row=dict(record['row'], request_id='wrong')),
                  dict(record, row=dict(record['row'], state=[])),
                  dict(record, row=dict(record['row'], reply=float('nan'))), dict(record, kind='delete')]
        for value in bodies:
            with self.subTest(value=value), self.writer():
                with self.assertRaises(InvalidMirrorRecord):
                    self.mirror.apply_record(value, NOW)
                self.assertEqual(self.cursor(), 0)
                self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)

    def test_shared_delivery_validation_rejects_new_poison_before_writing(self):
        identity, healthy = self.admitted(), self.admitted()
        before = self.bridge.record(identity.id, identity.digest)
        head = self.bridge.changes(0)['cursor']
        for changes in (dict(delivery_warning=None), dict(state='unsupported'), dict(question=None)):
            with self.subTest(fields=tuple(changes)):
                row = dict(before['row'], **changes)
                with self.assertRaises(RecordError):
                    self.bridge.save(identity.id, identity.digest, row)
                self.assertEqual(self.bridge.record(identity.id, identity.digest), before)
                self.assertEqual(self.bridge.changes(0)['cursor'], head)
        self.saved(healthy, state='answered', reply='Fictional healthy answer.')
        self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(self.mirror.copy(healthy.id)['reply'], 'Fictional healthy answer.')
        self.assertEqual(self.mirror.bad_records, [])

    def test_stored_poison_is_reported_while_healthy_delta_and_cursor_advance(self):
        damaged, healthy = self.admitted(), self.admitted()
        self.mirror.refresh(self.bridge, NOW)
        retained = self.mirror.raw(damaged.id)
        self.saved(damaged, state='queued')
        self.saved(healthy, state='answered', reply='Fictional healthy answer.')
        self.poison_stored_body(damaged, delivery_warning=None)
        bad = self.bridge.record(damaged.id, damaged.digest)
        head = self.bridge.changes(self.cursor())['cursor']
        self.assertEqual(self.mirror.refresh(self.bridge, NOW), head)
        self.assertEqual(self.cursor(), head)
        self.assertEqual(self.mirror.raw(damaged.id), retained)
        self.assertEqual(self.mirror.copy(healthy.id)['reply'], 'Fictional healthy answer.')
        descriptor = dict(request_id=damaged.id, hash=damaged.digest, rev=2, reason='invalid_record')
        self.assertEqual(self.mirror.bad_records, [descriptor])
        returned = self.mirror.bad_records
        returned[0]['reason'] = 'Changed only in the returned object.'
        self.assertEqual(self.mirror.bad_records, [descriptor])
        self.assertNotIn(damaged.row['question'], json.dumps(self.mirror.bad_records))
        self.assertEqual(self.mirror.refresh(self.bridge, NOW), head)
        self.assertEqual(self.mirror.bad_records, [])
        repaired = dict(damaged.row, state='answered', reply='Fictional repaired answer.')
        self.bridge.save(damaged.id, damaged.digest, repaired)
        self.mirror.refresh(self.bridge, NOW)
        current = self.mirror.raw(damaged.id)
        self.mirror.apply(self.batch(bad, self.cursor()), NOW)
        self.assertEqual(self.mirror.raw(damaged.id), current)
        self.assertEqual(self.mirror.copy(damaged.id)['reply'], 'Fictional repaired answer.')
        self.assertEqual(self.mirror.bad_records, [descriptor])

    def test_gap_isolates_poison_and_preserves_healthy_retained_truth(self):
        damaged, healthy = self.admitted(), self.admitted()
        self.mirror.refresh(self.bridge, NOW)
        retained = self.mirror.raw(damaged.id)
        self.saved(damaged, state='queued')
        self.saved(healthy, state='answered', reply='Fictional healthy gap answer.')
        self.poison_stored_body(damaged, state='unsupported')
        head = self.bridge.changes(self.cursor())['cursor']
        self.bridge.trim_changes(head)
        self.assertEqual(self.mirror.refresh(self.bridge, NOW, page_size=1), head)
        self.assertEqual(self.cursor(), head)
        self.assertEqual(self.mirror.raw(damaged.id), retained)
        self.assertEqual(self.mirror.copy(healthy.id)['reply'], 'Fictional healthy gap answer.')
        self.assertEqual(self.mirror.bad_records,
                         [dict(request_id=damaged.id, hash=damaged.digest, rev=2, reason='invalid_record')])

    def test_malformed_poison_descriptors_and_local_hash_ambiguity_still_fail_closed(self):
        first, second = self.admitted(), self.admitted()
        invalid = dict(request_id=second.id, hash=second.digest, rev=1,
                       kind='invalid', row=None, reason='invalid_record')
        missing = dict(invalid)
        missing.pop('reason')
        for damaged in (dict(invalid, reason='untrusted'), dict(invalid, row=second.row),
                        dict(invalid, extra='untrusted'), missing):
            with self.subTest(fields=tuple(damaged)):
                with self.assertRaises(MirrorError):
                    self.mirror.apply(self.batch(damaged, 1), NOW)
                self.assertEqual(self.cursor(), 0)
                self.assertEqual(self.mirror.bad_records, [])
        healthy = self.saved(first, state='answered', reply='Fictional healthy answer.')
        before = self.mirror.raw(first.id)
        changes = [dict(healthy, seq=1), dict(invalid, hash='f' * 64, seq=2)]
        self.assertEqual(self.mirror.apply(dict(changes=changes, cursor=2, gap=False), NOW), 2)
        self.assertEqual(self.cursor(), 2)
        self.assertEqual(self.mirror.raw(first.id)['data'], healthy['row'])
        self.assertGreater(self.mirror.raw(first.id)['rev'], before['rev'])
        self.assertEqual(self.mirror.bad_records,
                         [dict(request_id=second.id, hash='f' * 64, rev=1, reason='identity_mismatch')])
        # Restore only this later fixture's cursor; its malformed gap-response
        # assertions below remain the original, independent fail-closed case.
        with self.writer():
            self.host.execute('UPDATE owner_mirror_cursor SET cursor=0 WHERE singleton=1')
        self.bridge.trim_changes(3)
        wrong = dict(invalid, request_id=str(uuid.uuid4()))
        with patch.object(self.bridge, 'records', return_value=[wrong]):
            with self.assertRaises(MirrorError):
                self.mirror.refresh(self.bridge, NOW, page_size=1)
        self.assertEqual(self.cursor(), 0)

    def test_poison_reporting_does_not_swallow_sql_failure_or_publish_rolled_back_report(self):
        damaged, healthy = self.admitted(), self.admitted()
        self.mirror.refresh(self.bridge, NOW)
        before = [self.mirror.raw(item.id) for item in (damaged, healthy)]
        cursor = self.cursor()
        self.saved(damaged, state='queued')
        self.saved(healthy, state='answered', reply='Fictional healthy answer.')
        self.poison_stored_body(damaged, delivery_warning=None)
        error = sqlite3.OperationalError('Fictional cursor write failure.')
        self.host.fail_sql, self.host.failure = 'UPDATE owner_mirror_cursor', error
        with self.assertRaises(sqlite3.OperationalError) as caught:
            self.mirror.refresh(self.bridge, NOW)
        self.assertIs(caught.exception, error)
        self.assertEqual(self.cursor(), cursor)
        self.assertEqual([self.mirror.raw(item.id) for item in (damaged, healthy)], before)
        self.assertEqual(self.mirror.bad_records, [])
        self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(self.mirror.copy(healthy.id)['reply'], 'Fictional healthy answer.')
        previous_report = self.mirror.bad_records
        with patch.object(self.bridge, 'changes', side_effect=error):
            with self.assertRaises(sqlite3.OperationalError) as caught:
                self.mirror.refresh(self.bridge, NOW)
        self.assertIs(caught.exception, error)
        self.assertEqual(self.mirror.bad_records, previous_report)

    def test_direct_poison_descriptor_is_content_free_and_defensive(self):
        identity = self.admitted()
        bad = dict(request_id=identity.id, hash=identity.digest, rev=1,
                   kind='invalid', row=None, reason='invalid_record')
        before = self.mirror.raw(identity.id)
        with self.writer(), self.assertRaises(InvalidMirrorRecord) as caught:
            self.mirror.apply_record(bad, NOW)
        descriptor = dict(request_id=identity.id, hash=identity.digest, rev=1, reason='invalid_record')
        self.assertEqual(caught.exception.descriptor, descriptor)
        returned = caught.exception.descriptor
        returned['reason'] = 'Changed only in the returned object.'
        self.assertEqual(caught.exception.descriptor, descriptor)
        self.assertEqual(self.mirror.raw(identity.id), before)

    def test_row_validator_rejects_structural_and_text_contract_damage(self):
        identity = self.identity()
        original = identity.row
        nonstring = dict(original)
        nonstring[1] = 'Fictional invalid key.'
        cases = [('object', []), ('key', nonstring),
                 ('id', dict(original, request_id='wrong')),
                 ('state', dict(original, state=[])), ('created', dict(original, created=None)),
                 ('warning', dict(original, delivery_warning=[]))]
        cases += [(field, dict(original, **{field: None})) for field in ('question', 'agent', 'author', 'envelope')]
        for name, row in cases:
            with self.subTest(field=name), self.assertRaises(MirrorError):
                mirror_module._row(row, identity.id)

    def test_finite_time_identity_key_and_json_bounds_are_directly_enforced(self):
        identity = self.admitted()
        record = self.bridge.record(identity.id, identity.digest)
        for now in (True, None, float('nan'), float('inf'), 'invalid', 10 ** 10000):
            with self.subTest(type=type(now).__name__):
                with self.assertRaises(MirrorError):
                    self.mirror.prune(now)
                with self.assertRaises(MirrorError):
                    self.mirror.retained_keys(now)
                with self.assertRaises(MirrorError):
                    self.mirror.apply(dict(changes=[], cursor=0, gap=False), now)
                with self.writer():
                    with self.assertRaises(MirrorError):
                        self.mirror.apply_record(record, now)
        with self.writer():
            with self.assertRaises(MirrorError):
                self.mirror.remove('fictional-id', 'invalid-hash')
        with self.assertRaises(MirrorError):
            mirror_module._json(dict(value=float('nan')))
        with self.assertRaises(MirrorError):
            mirror_module._json('x' * 1_000_001)

    def test_initialize_and_constructor_validate_their_transaction_and_schema(self):
        with self.assertRaises(MirrorError):
            HostMirror(self.host, self.host_lock, writer=object())
        with self.writer():
            with self.assertRaises(MirrorError):
                mirror_module.initialize(self.host)
            self.assertTrue(self.host.in_transaction)
        with self.host_lock:
            self.host.execute('ALTER TABLE owner_copies ADD COLUMN extra TEXT')
        with self.assertRaises(MirrorError):
            mirror_module.initialize(self.host)

    def test_stored_metadata_damage_is_refused_without_repair(self):
        identity = self.admitted()
        invalid = [('hash', 'invalid'), ('rev', -1), ('created', NOW + 1), ('expiry', NOW - 1),
                   ('data', '{'), ('data', json.dumps(dict(identity.row, state=[]))),
                   ('annotations', '[]'),
                   ('annotations', json.dumps(dict(warnings='invalid', opened=[]))),
                   ('annotations', json.dumps(dict(warnings=[], opened=[dict(at=NOW, outcome='invalid')])))]
        for column, value in invalid:
            with self.subTest(column=column), self.host_lock:
                self.host.execute('BEGIN IMMEDIATE')
                try:
                    self.host.execute('UPDATE owner_copies SET ' + column + '=? WHERE id=?', (value, identity.id))
                    with self.assertRaises(MirrorError):
                        self.mirror.raw(identity.id)
                    self.assertTrue(self.host.in_transaction)
                finally:
                    self.host.rollback()
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)
        with self.host_lock:
            self.host.execute('UPDATE owner_mirror_cursor SET cursor=-1')
        with self.assertRaises(MirrorError):
            self.mirror.apply(dict(changes=[], cursor=0, gap=False), NOW)
        self.assertEqual(self.cursor(), -1)

    def test_stage_options_and_local_annotation_fields_are_validated(self):
        identity = self.admitted()
        for state, rev in ((None, 0), ('admitting', -1), ('admitting', True)):
            with self.subTest(state=state, rev=rev), self.writer():
                with self.assertRaises(MirrorError):
                    self.mirror.stage(identity, identity.row, state=state, rev=rev)
        for reason in (None, '', 'x' * 501):
            with self.subTest(reason_type=type(reason).__name__), self.writer():
                with self.assertRaises(MirrorError):
                    self.mirror.mark_unknown(identity.id, identity.digest, reason)
        with self.writer():
            with self.assertRaises(MirrorError):
                self.mirror.mark_unknown(identity.id, 'f' * 64, 'Fictional uncertainty.')
        with self.assertRaises(MirrorError):
            self.mirror.add_warning(identity.id, identity.digest, '')
        with self.assertRaises(MirrorError):
            self.mirror.record_opened(identity.id, identity.digest, NOW, outcome='invalid')
        with self.assertRaises(MirrorError):
            self.mirror.record_opened(identity.id, 'f' * 64, NOW)
        for unused in range(2):
            self.mirror.add_warning(identity.id, identity.digest, 'Repeated fictional warning.')
            self.mirror.record_opened(identity.id, identity.digest, NOW)
        self.assertEqual(self.mirror.raw(identity.id)['annotations'],
                         dict(warnings=['Repeated fictional warning.'], opened=[dict(at=NOW, outcome='opened')]))

    def test_expired_low_level_apply_removes_without_recreating_the_copy(self):
        identity = self.admitted(created=NOW - mirror_module.RETENTION)
        record = self.bridge.record(identity.id, identity.digest)
        proof = OrdinaryChanges()
        with self.writer():
            self.assertFalse(self.mirror.apply_record(record, NOW, proof=proof))
            self.assertEqual(proof.changes, 1)
        self.assertIsNone(self.mirror.copy(identity.id))

    def test_validated_batch_is_detached_from_the_callers_mutable_objects(self):
        identity = self.admitted()
        batch = self.bridge.changes(0)
        apply_records = self.mirror._apply_records
        def changed(records, now, proof=None):
            batch['changes'][0]['row']['question'] = 'Changed after validation.'
            batch['cursor'] = 99
            return apply_records(records, now, proof)
        with patch.object(self.mirror, '_apply_records', side_effect=changed):
            self.mirror.apply(batch, NOW)
        self.assertEqual(self.mirror.copy(identity.id)['question'], identity.row['question'])
        self.assertEqual(self.cursor(), 1)

    def test_retained_page_wrong_identity_refuses_without_any_update(self):
        identity = self.admitted()
        self.bridge.trim_changes(1)
        before = self.mirror.raw(identity.id)
        wrong = dict(self.bridge.record(identity.id, identity.digest), request_id=str(uuid.uuid4()))
        wrong['row'] = dict(wrong['row'], request_id=wrong['request_id'])
        with patch.object(self.bridge, 'records', return_value=[wrong]):
            with self.assertRaises(MirrorError):
                self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(self.mirror.raw(identity.id), before)
        self.assertEqual(self.cursor(), 0)

    def test_refresh_bounds_and_stale_gap_responses_refuse_without_cursor_change(self):
        self.admitted()
        for size in (0, 65, True):
            with self.subTest(size=size), patch.object(self.bridge, 'changes',
                    return_value=dict(changes=[], cursor=0, gap=False)) as changes:
                with self.assertRaises(MirrorError):
                    self.mirror.refresh(self.bridge, NOW, page_size=size)
                changes.assert_not_called()
        self.mirror.refresh(self.bridge, NOW)
        with patch.object(self.bridge, 'changes', return_value=dict(changes=[], cursor=0, gap=True)):
            with self.assertRaises(MirrorError):
                self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(self.cursor(), 1)

    def test_external_cursor_change_during_gap_reread_is_not_overwritten(self):
        identity = self.admitted()
        self.bridge.trim_changes(1)
        other = sqlite3.connect(str(self.root / 'host.sqlite3'), timeout=0)
        self.addCleanup(other.close)
        records = self.bridge.records
        def changed(keys):
            result = records(keys)  # D's read transaction has ended.
            self.assertFalse(self.host.in_transaction)
            with other:
                other.execute('UPDATE owner_mirror_cursor SET cursor=5')
            return result
        with patch.object(self.bridge, 'records', side_effect=changed):
            with self.assertRaises(MirrorError):
                self.mirror.refresh(self.bridge, NOW)
        self.assertEqual(self.cursor(), 5)
        self.assertEqual(self.mirror.raw(identity.id)['rev'], 0)

    def test_invalid_annotation_bindings_and_writer_contract_refuse(self):
        identity = self.admitted()
        with self.assertRaises(MirrorError):
            self.mirror.add_warning(identity.id, 'f' * 64, 'Fictional warning.')
        with self.assertRaises(MirrorError):
            self.mirror.record_opened(identity.id, identity.digest, float('inf'))
        @contextmanager
        def no_transaction():
            yield OrdinaryChanges()
        invalid = HostMirror(self.host, self.host_lock, writer=no_transaction)
        with self.assertRaises(MirrorError):
            invalid.add_warning(identity.id, identity.digest, 'Fictional warning.')
        self.assertEqual(self.mirror.raw(identity.id)['annotations'], dict(warnings=[], opened=[]))

    def annotation_race(self, first):
        identity = self.admitted()
        self.saved(identity, state='answered', reply='Fictional answer.')
        batch = self.bridge.changes(0)
        entered, release, attempted = threading.Event(), threading.Event(), threading.Event()
        other = 'annotation' if first == 'apply' else 'apply'
        self.mirror.lock = AttemptLock(self.host_lock, attempted, other)
        raw, apply_records = self.mirror._raw, self.mirror._apply_records
        paused, errors = [], []
        def pause():
            if threading.current_thread().name == first and not paused:
                paused.append(True)
                entered.set()
                if not release.wait(10):
                    raise AssertionError('mirror race release was not received')
        def checked_raw(ident):
            pause()
            return raw(ident)
        def checked_apply(records, now, proof=None):
            pause()
            return apply_records(records, now, proof)
        def work(name):
            try:
                if name == 'apply':
                    self.mirror.apply(batch, NOW)
                else:
                    self.mirror.add_warning(identity.id, identity.digest, 'Concurrent fictional warning.')
            except BaseException as error:
                errors.append(error)
        first_thread = threading.Thread(target=work, args=(first,), name=first)
        second_thread = threading.Thread(target=work, args=(other,), name=other)
        try:
            with patch.object(self.mirror, '_raw', side_effect=checked_raw), \
                    patch.object(self.mirror, '_apply_records', side_effect=checked_apply):
                first_thread.start()
                self.assertTrue(entered.wait(10))
                second_thread.start()
                self.assertTrue(attempted.wait(10))
                release.set()
                for thread in (first_thread, second_thread):
                    thread.join(10)
                    self.assertFalse(thread.is_alive())
        finally:
            release.set()
            for thread in (first_thread, second_thread):
                if thread.ident is not None:
                    thread.join(10)
        self.assertEqual(errors, [])
        self.assertEqual(self.mirror.copy(identity.id)['reply'], 'Fictional answer.')
        self.assertEqual(self.mirror.copy(identity.id)['host_annotations']['warnings'], ['Concurrent fictional warning.'])
        self.assertEqual(self.cursor(), batch['cursor'])

    def test_annotation_arriving_during_apply_is_preserved(self):
        self.annotation_race('apply')

    def test_apply_arriving_during_annotation_is_preserved(self):
        self.annotation_race('annotation')


if __name__ == '__main__':
    unittest.main()
