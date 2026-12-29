"""Real split routing reads, dormant retention refusal and retry boundaries.

Every fixture uses two physical SQLite files and the actual host descriptor.
At most one auxiliary thread is created, solely to hold D's existing lock;
all waits and joins are bounded. No provider, subprocess or server is started.
"""
from contextlib import closing
import copy
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time
import unittest
import uuid
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

import officer_messaging as messaging
import test_worker_wake_ordered_regions as worker
from duplum.host import RequestStorageError, REQUEST_LAYOUT_UNAVAILABLE
from duplum.owner_api import ReadUnavailable
from duplum.split_requests import SplitNotReady
from duplum.storage_views import StorageViews


def state(f):
    return tuple((tuple(db.iterdump()), db.total_changes, db.in_transaction)
                 for db in (f.store.db, f.db))


def stored(f):
    return json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()[0])


def replace_body(f, body):
    with f.h, f.d, f.db:
        f.db.execute('UPDATE requests SET data=? WHERE id=?', (body, f.ident))


class SplitRequestRoutingTests(unittest.TestCase):
    def idle(self, f):
        self.assertFalse(f.store.db.in_transaction, 'Split routing left H in a transaction.')
        self.assertFalse(f.db.in_transaction, 'Split routing left D in a transaction.')

    def no_unavailable(self, f):
        self.assertEqual(f.store._split_request_counts.get('unavailable', 0), 0,
                         'An ordinary qualified split path was mapped unavailable.')

    def test_delivery_record_is_nonblocking_with_another_thread_holding_d_cold_and_warm(self):
        for warm in (False, True):
            with self.subTest(warm=warm), worker.worker_fixture(True) as f:
                if not warm:
                    f.store._split_requests_entry = None
                if warm:
                    expected = f.store.delivery_record(f.ident)
                    self.assertEqual(expected['agent'], f.row['agent'])
                    self.assertIsNotNone(f.store._split_requests_entry)
                else:
                    self.assertIsNone(f.store._split_requests_entry)
                before = state(f)
                ready, release = threading.Event(), threading.Event()
                failures = []
                def holder():
                    try:
                        with f.d:
                            ready.set()
                            if not release.wait(1.5):
                                raise AssertionError('The delivery read waited for D instead of returning busy.')
                    except BaseException as error:
                        failures.append(error)
                thread = threading.Thread(target=holder, daemon=True)
                thread.start()
                try:
                    self.assertTrue(ready.wait(1), 'The bounded D-lock holder did not enter.')
                    started = time.monotonic()
                    self.assertIs(f.store.delivery_record(f.ident), False,
                                  'A held delivery lock did not produce the nonblocking busy result.')
                    self.assertLess(time.monotonic() - started, 1,
                                    'The split delivery lookup blocked behind another D owner.')
                    if not warm:
                        self.assertIsNone(f.store._split_requests_entry,
                                          'The cold factory ran while D was unavailable.')
                finally:
                    release.set()
                    thread.join(2)
                    self.assertFalse(thread.is_alive(), 'The bounded D-lock holder did not stop.')
                self.assertEqual(failures, [])
                self.assertEqual(state(f), before)
                value = f.store.delivery_record(f.ident)
                self.assertEqual(value['agent'], f.row['agent'])
                self.assertEqual(value['origin'], 'owner')
                self.no_unavailable(f)
                self.idle(f)

    def test_worker_current_reads_the_real_d_body_and_rejects_changed_or_masked_content(self):
        with worker.worker_fixture(True) as f:
            before_host = (tuple(f.store.db.iterdump()), f.store.db.total_changes)
            original = stored(f)
            self.assertTrue(f.store._worker_current(copy.deepcopy(original)))
            changed = dict(original, state='answered', reply='A fictional updated delivery answer.')
            self.assertEqual(f.store._save(changed), 'saved')
            self.assertFalse(f.store._worker_current(original), 'The worker compared a stale H copy.')
            self.assertTrue(f.store._worker_current(stored(f)))
            marked = dict(stored(f), attachment_owner_version=1)
            replace_body(f, json.dumps(marked))
            # Matching raw bytes are insufficient: the actual host-owned policy
            # must mask a marked body even when the candidate equals it exactly.
            self.assertFalse(f.store._worker_current(marked),
                             'The worker accepted a matching but protected D body.')
            self.assertEqual((tuple(f.store.db.iterdump()), f.store.db.total_changes), before_host)
            self.no_unavailable(f)
            self.idle(f)

    def test_split_prune_counts_each_skip_and_never_deletes_or_opens_a_writer(self):
        with worker.worker_fixture(True) as f:
            rows = f.store._rows()
            before = state(f)
            counts = dict(f.store._split_request_counts)
            observed = []
            f.store.db.set_trace_callback(lambda sql: observed.append(('H', sql)))
            f.db.set_trace_callback(lambda sql: observed.append(('D', sql)))
            try:
                for ordinary in (False, True):
                    result = f.store._prune(rows, f.now + messaging.RETENTION + 1,
                                            ordinary_only=ordinary)
                    self.assertIs(result, rows, 'Dormant split pruning changed the retained row set.')
            finally:
                f.store.db.set_trace_callback(None)
                f.db.set_trace_callback(None)
            self.assertEqual(f.store._split_request_counts.get('prune_skipped', 0),
                             counts.get('prune_skipped', 0) + 2)
            self.assertEqual(observed, [], 'Dormant split pruning reached a real statement.')
            self.assertEqual(state(f), before)
            self.no_unavailable(f)
            self.idle(f)

    def test_malformed_body_and_unreadable_delivery_table_map_to_fixed_read_unavailable(self):
        for damage in ('malformed-body', 'unreadable-table'):
            with self.subTest(damage=damage), worker.worker_fixture(True) as f:
                before_host = (tuple(f.store.db.iterdump()), f.store.db.total_changes)
                original = f.db.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()[0]
                if damage == 'malformed-body':
                    replace_body(f, '{"fictional_unreadable_body":')
                else:
                    with f.h, f.d, f.db:
                        f.db.execute('ALTER TABLE requests RENAME TO fictional_unreadable_requests')
                try:
                    before = state(f)
                    with self.assertRaises(ReadUnavailable) as caught:
                        f.store._rows()
                    self.assertEqual(str(caught.exception), REQUEST_LAYOUT_UNAVAILABLE)
                    self.assertEqual(state(f), before, 'An unavailable read tried to repair storage.')
                    self.assertEqual(f.store._split_request_counts.get('unavailable', 0), 1)
                    self.assertEqual((tuple(f.store.db.iterdump()), f.store.db.total_changes), before_host)
                    self.idle(f)
                finally:
                    if damage == 'malformed-body':
                        replace_body(f, original)
                    else:
                        with f.h, f.d, f.db:
                            f.db.execute('ALTER TABLE fictional_unreadable_requests RENAME TO requests')
                self.assertEqual(f.store._rows(), [json.loads(original)])
                self.idle(f)

    def test_real_run_retries_a_mapped_unavailable_then_runs_the_repaired_tick(self):
        with worker.worker_fixture(True) as f:
            original = f.db.execute('SELECT data FROM requests WHERE id=?', (f.ident,)).fetchone()[0]
            replace_body(f, '{"fictional_unreadable_body":')
            tick = f.store.tick
            calls = []
            repaired_counts = []
            def retry_tick():
                calls.append(len(calls) + 1)
                if len(calls) > 2:
                    f.store.stop.set()
                    raise AssertionError('The worker exceeded the bounded two-tick retry proof.')
                if len(calls) == 2:
                    replace_body(f, original)
                    repaired_counts.append(f.store._split_request_counts.get('unavailable', 0))
                try:
                    return tick()
                finally:
                    if len(calls) == 2:
                        f.store.stop.set()
            waits = []
            with patch.object(f.store, 'tick', side_effect=retry_tick), \
                    patch.object(f.store.stop, 'wait', side_effect=lambda seconds: waits.append(seconds)):
                f.store._run()
            self.assertEqual(calls, [1, 2], 'The worker stopped instead of retrying the unavailable read.')
            self.assertFalse(f.store.worker_failed)
            self.assertTrue(f.store.available)
            self.assertEqual(waits, [1, 1])
            self.assertGreaterEqual(repaired_counts[0], 1)
            self.assertEqual(f.store._split_request_counts.get('unavailable', 0), repaired_counts[0],
                             'The repaired real tick still mapped a normal operation unavailable.')
            self.assertEqual(f.store._rows(), [json.loads(original)])
            self.idle(f)

    def test_host_participant_refuses_a_cold_delivery_only_parent_before_factory_acquisition(self):
        with worker.worker_fixture(True) as f:
            f.store._split_requests_entry = None
            with f.d:
                before = list(f.events)
                contents = state(f)
                with self.assertRaises(ReadUnavailable) as caught:
                    f.store.bridge_host.requests.write_in(dict(f.row))
                self.assertEqual(str(caught.exception), REQUEST_LAYOUT_UNAVAILABLE)
                self.assertEqual(f.events, before, 'The cold participant tried to repair its parent lock order.')
                self.assertIsNone(f.store._split_requests_entry)
                self.assertEqual(state(f), contents)
            self.assertEqual(f.store._split_request_counts.get('unavailable', 0), 1)
            self.idle(f)

    def test_detached_save_counts_stale_pruned_without_history_and_a_healthy_row_still_advances(self):
        with worker.worker_fixture(True) as f:
            from duplum.owner_protocol import BridgeAdmissions
            binding = f.db.execute('SELECT hash FROM owner_admissions WHERE id=?', (f.ident,)).fetchone()[0]
            BridgeAdmissions(f.db, f.d).prune(f.ident, binding)
            calls = []
            with patch.object(f.store, 'history_observer', lambda *args: calls.append(args), create=True):
                self.assertEqual(f.store._save(dict(f.row)), 'pruned')
            self.assertEqual(calls, [])
            self.assertEqual(f.store._split_request_counts.get('pruned'), 1)
            self.assertIsNone(f.db.execute('SELECT 1 FROM requests WHERE id=?', (f.ident,)).fetchone())
            self.no_unavailable(f)
            self.idle(f)
            ident = str(uuid.uuid4())
            transport = {key: f.row[key] for key in ('runtime', 'path', 'inode', 'device', 'cursor',
                         'current_turn', 'bound_turn', 'final') if key in f.row}
            prepared = f.store._queue_row(f.row['agent'], f.agents, ident,
                'A distinct fictional healthy request.', f.row['name'], f.now, [], 'owner', transport=transport)
            worker.admit_fixture_owner_row(SimpleNamespace(views=f.views, now=f.now), prepared)
            changed = dict(prepared, state='answered', launched=True,
                           reply='A fictional independent healthy answer.')
            calls = []
            with patch.object(f.store, 'history_observer', lambda *args: calls.append(args), create=True):
                self.assertEqual(f.store._save(changed), 'saved')
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0]['state'], 'answered')
            self.assertEqual(json.loads(f.db.execute('SELECT data FROM requests WHERE id=?', (ident,)).fetchone()[0]), changed)
            self.assertIsNone(f.db.execute('SELECT 1 FROM requests WHERE id=?', (f.ident,)).fetchone())
            self.no_unavailable(f)
            self.idle(f)

    def test_split_save_refuses_a_host_admission_callback_before_any_delivery_write(self):
        with worker.worker_fixture(True) as f:
            calls = []
            before = state(f)
            changed = dict(f.row, state='answered', reply='A fictional outcome requiring a different ingress.')
            with self.assertRaises(ReadUnavailable) as caught:
                f.store._save(changed, admission=lambda *args: calls.append(args))
            self.assertEqual(str(caught.exception), REQUEST_LAYOUT_UNAVAILABLE)
            self.assertEqual(calls, [])
            self.assertEqual(state(f), before)
            self.assertEqual(f.store._split_request_counts.get('unavailable'), 1)
            self.idle(f)

    def test_lifetime_factory_refuses_rebinding_each_physical_connection_or_lock(self):
        with worker.worker_fixture(True) as f, closing(sqlite3.connect(':memory:')) as other:
            original = f.store._split_requests
            self.assertIs(f.store._split_requests, original)
            before = state(f)
            changes = (
                StorageViews.split(other, f.h, f.db, f.d),
                StorageViews.split(f.store.db, threading.RLock(), f.db, f.d),
                StorageViews.split(f.store.db, f.h, other, f.d),
                StorageViews.split(f.store.db, f.h, f.db, threading.RLock()),
            )
            for views in changes:
                with self.subTest(changed=changes.index(views)), \
                        patch.object(type(f.store), '_storage_views', property(lambda owner: views)):
                    with self.assertRaises(SplitNotReady):
                        f.store._split_requests
                self.assertIs(f.store._split_requests, original)
                self.assertEqual(state(f), before)
            self.idle(f)

    def test_real_maintenance_boundary_refuses_an_existing_d_writer_without_settling_it(self):
        with worker.worker_fixture(True) as f:
            with f.h, f.d, f.db:
                f.db.execute('CREATE TABLE fictional_boundary_probe (value INTEGER)')
            filename = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            with closing(sqlite3.connect(filename, timeout=.05)) as observer, f.h, f.d:
                f.db.execute('BEGIN IMMEDIATE')
                f.db.execute('INSERT INTO fictional_boundary_probe VALUES (42)')
                before = state(f)
                observed = []
                f.db.set_trace_callback(observed.append)
                try:
                    self.assertEqual(observer.execute('SELECT value FROM fictional_boundary_probe').fetchall(), [])
                    with self.assertRaises(RequestStorageError) as caught:
                        with f.store._worker_maintenance_scope():
                            self.fail('The maintenance boundary adopted another caller\'s D writer.')
                    self.assertEqual(str(caught.exception), REQUEST_LAYOUT_UNAVAILABLE)
                    self.assertEqual(observed, [], 'Maintenance began or rolled back another D writer.')
                    f.db.set_trace_callback(None)
                    self.assertEqual(state(f), before)
                    self.assertTrue(f.db.in_transaction)
                    self.assertEqual(f.db.execute('SELECT value FROM fictional_boundary_probe').fetchall(), [(42,)])
                    self.assertEqual(observer.execute('SELECT value FROM fictional_boundary_probe').fetchall(), [])
                finally:
                    f.db.set_trace_callback(None)
                    f.db.rollback()
            self.no_unavailable(f)
            self.idle(f)


if __name__ == '__main__':
    unittest.main()
