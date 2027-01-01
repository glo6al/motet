"""A known interrupt result survives deferred split fulfilment preparation.

Real fixture files and ranked locks; no desktop, provider or helper process.
"""
from contextlib import ExitStack, closing
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
from test_split_refusals_until_5c import refusal_fixture
from duplum.storage_views import StorageViews
from attachments_owner_guards import bind_uninstalled_payload_state


class StopBeforeDelivery(Exception):
    pass


def uid():
    return str(uuid.uuid4())


class ControlFulfilmentRetryTests(unittest.TestCase):
    def prepare(self, fixture):
        with fixture.store.db:
            fixture.store.db.execute('DELETE FROM controls WHERE id=?', (fixture.control_id,))

    def submit(self, fixture, ident, execute, *, when=None):
        path = Path(fixture.control_transcript['path'])
        with patch.object(messaging.sys, 'platform', 'darwin'), \
                patch.object(messaging.time, 'time', return_value=fixture.now + 10 if when is None else when), \
                patch.object(fixture.store, '_control_target', return_value=(
                    fixture.control_turn, str(fixture.root), fixture.control_transcript)), \
                patch.object(fixture.store, '_metadata', return_value=path.stat()):
            try:
                return fixture.store.submit_control('interrupt', fixture.row['agent'], '', ident,
                                                     fixture.agents, author='owner', execute=execute)
            except (sqlite3.Error, messaging.peer_admin.ReadUnavailable, messaging.MessagingError) as error:
                self.fail('The carried-out control did not retain its known result: ' + str(error))

    def control(self, fixture, ident):
        row = fixture.store.db.execute('SELECT data FROM controls WHERE id=?', (ident,)).fetchone()
        self.assertIsNotNone(row)
        return json.loads(row[0])

    def fulfilments(self, fixture):
        return fixture.store.db.execute(
            'SELECT request_id,control_request_id,confirmed_at FROM request_fulfillments').fetchall()

    def stop_after_segment(self, fixture):
        with patch.object(fixture.store.antigravity, 'tick', side_effect=StopBeforeDelivery) as delivery:
            with self.assertRaises(StopBeforeDelivery):
                fixture.store.tick()
        self.assertEqual(delivery.call_count, 1)

    def test_failed_owed_commit_releases_host_and_later_ticks_deliver(self):
        self.failed_host_commit(during_stop=False)

    def test_failed_stop_commit_releases_host_and_later_ticks_deliver(self):
        self.failed_host_commit(during_stop=True)

    def failed_host_commit(self, *, during_stop):
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            ident = uid()
            main = lambda db: next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')
            with closing(sqlite3.connect(main(f.db), timeout=.05)) as blocker, \
                    closing(sqlite3.connect(main(f.store.db), timeout=.05)) as reader:
                def hold_reader():
                    reader.execute('BEGIN')
                    reader.execute('SELECT count(*) FROM controls').fetchone()
                def execute(*args, **kwargs):
                    blocker.execute('BEGIN EXCLUSIVE')
                    if during_stop:
                        hold_reader()
                    return {'state': 'interrupted'}
                try:
                    if during_stop:
                        with patch.object(messaging.sys, 'platform', 'darwin'), \
                                patch.object(f.store, '_control_target', return_value=(
                                    f.control_turn, str(f.root), f.control_transcript)), \
                                patch.object(f.store, '_metadata', return_value=Path(f.control_transcript['path']).stat()):
                            with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                                f.store.submit_control('interrupt', f.row['agent'], '', ident,
                                                       f.agents, author='owner', execute=execute)
                    else:
                        self.submit(f, ident, execute)
                    self.assertTrue(f.store.fulfilment_owed)
                    blocker.rollback()
                    if not during_stop:
                        hold_reader()
                    # The read-lock is still held: a real H commit must fail.
                    effect = StopBeforeDelivery if during_stop else AssertionError(
                        'Delivery ran before the failed host transaction was released.')
                    with patch.object(f.store.antigravity, 'tick', side_effect=effect):
                        try:
                            f.store.tick()
                        except StopBeforeDelivery:
                            self.assertTrue(during_stop)
                    self.assertFalse(f.store.db.in_transaction,
                                     'Failed owed commit left H inside a transaction.')
                finally:
                    blocker.rollback()
                    reader.rollback()
                    if f.store.db.in_transaction:
                        f.store.db.rollback()
                for _ in range(2):
                    self.stop_after_segment(f)
                self.assertFalse(f.store.db.in_transaction)
                self.assertFalse(f.store.fulfilment_owed)
                reader.execute('BEGIN IMMEDIATE')
                reader.rollback()
                if not during_stop:
                    self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
                else:
                    # A failed H commit cannot retain the control result; that
                    # pre-existing limit is distinct from a wedged worker.
                    self.assertEqual(self.fulfilments(f), [])

    def test_busy_after_interrupt_preserves_result_and_next_control_is_accepted(self):
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            ident = uid()
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            with closing(sqlite3.connect(path, timeout=.05)) as blocker:
                def execute(*args, **kwargs):
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                    blocker.execute('BEGIN EXCLUSIVE')
                    return {'state': 'interrupted'}
                try:
                    self.assertEqual(self.submit(f, ident, execute)['state'], 'interrupted')
                    self.assertEqual(self.control(f, ident)['state'], 'interrupted')
                    self.assertTrue(f.store.fulfilment_owed)
                    self.assertEqual(self.fulfilments(f), [])
                finally:
                    blocker.rollback()
            launches = []
            following = self.submit(f, uid(), lambda *a, **k: launches.append(True) or {'state': 'no_op'},
                                    when=f.now + 20)
            self.assertEqual(following['state'], 'no_op')
            self.assertEqual(launches, [True])
            self.stop_after_segment(f)
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
            self.assertFalse(f.store.fulfilment_owed)
            before = f.store.db.total_changes
            self.stop_after_segment(f)
            self.assertEqual(f.store.db.total_changes, before)
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])

    def test_still_busy_tick_writes_nothing_and_does_not_start_delivery(self):
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            ident = uid()
            path = next(row[2] for row in f.db.execute('PRAGMA database_list') if row[1] == 'main')
            with closing(sqlite3.connect(path, timeout=.05)) as blocker:
                def execute(*args, **kwargs):
                    blocker.execute('BEGIN EXCLUSIVE')
                    return {'state': 'interrupted'}
                try:
                    self.submit(f, ident, execute)
                    before = tuple(f.store.db.iterdump()), f.store.db.total_changes
                    with patch.object(f.store.antigravity, 'tick', side_effect=AssertionError(
                            'Delivery started while fulfilment preparation was unavailable.')) as delivery:
                        f.store.tick()
                    self.assertEqual(delivery.call_count, 0)
                    self.assertEqual((tuple(f.store.db.iterdump()), f.store.db.total_changes), before)
                    self.assertTrue(f.store.fulfilment_owed)
                finally:
                    blocker.rollback()
            self.stop_after_segment(f)
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
            self.assertFalse(f.store.fulfilment_owed)

    def test_refusing_fulfilment_gate_preserves_result_until_a_later_tick(self):
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            ident = uid()
            original = f.store._host_id
            def gate(value, kind):
                return False if kind == 'fulfilment' else original(value, kind)
            with patch.object(f.store, '_host_id', side_effect=gate):
                result = self.submit(f, ident, lambda *a, **k: {'state': 'interrupted'})
                self.assertEqual(result['state'], 'interrupted')
                self.assertEqual(self.control(f, ident)['state'], 'interrupted')
                self.assertTrue(f.store.fulfilment_owed)
                with patch.object(f.store.antigravity, 'tick', side_effect=AssertionError(
                        'Delivery started after the fulfilment gate refused.')):
                    f.store.tick()
                self.assertEqual(self.fulfilments(f), [])
                self.assertTrue(f.store.fulfilment_owed)
            self.stop_after_segment(f)
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
            self.assertFalse(f.store.fulfilment_owed)

    def test_closed_fixture_files_keep_interrupted_state_and_rebound_functions_write_once(self):
        """A file/rebind function proof, not a claim about split start-up."""
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            ident = uid()
            original_gate = f.store._host_id
            with patch.object(f.store, '_host_id', side_effect=lambda value, kind:
                              False if kind == 'fulfilment' else original_gate(value, kind)):
                self.submit(f, ident, lambda *a, **k: {'state': 'interrupted'})
            expected = tuple(f.store.db.iterdump()), tuple(f.db.iterdump())
            # The seed fixture retains its original handles for its own cleanup.
            # This owned pair is copied once, then closed and reopened at the
            # same names. No private opener or held lock file is read.
            paths = f.root / 'rebound-host.sqlite3', f.root / 'rebound-delivery.sqlite3'
            for old, path in zip((f.store.db, f.db), paths):
                with closing(sqlite3.connect(str(path), timeout=.05)) as seed:
                    old.backup(seed)
                    self.assertFalse(seed.in_transaction)
            with closing(sqlite3.connect(str(paths[0]), timeout=.05)) as host, \
                    closing(sqlite3.connect(str(paths[1]), timeout=.05)) as delivery, ExitStack() as stack:
                self.assertEqual((tuple(host.iterdump()), tuple(delivery.iterdump())), expected)
                self.assertEqual((host.total_changes, delivery.total_changes), (0, 0))
                old_views = f.views
                f.views = StorageViews.split(host, f.h, delivery, f.d)
                stack.callback(setattr, f, 'views', old_views)
                stack.enter_context(patch.object(f.store, 'db', host))
                stack.enter_context(patch.object(f, 'db', delivery))
                stack.enter_context(patch.object(f.store, '_split_requests_entry', None))
                stack.enter_context(patch.object(f.store, '_uninstalled_payload_state',
                                                 bind_uninstalled_payload_state(host)))
                for component in (f.store.mods, f.store.reply_delivery, f.store.shared.inbox):
                    stack.enter_context(patch.object(component, 'db', delivery))
                self.assertEqual(self.control(f, ident)['state'], 'interrupted')
                self.assertEqual(self.fulfilments(f), [])
                self.assertEqual((tuple(host.iterdump()), tuple(delivery.iterdump())), expected)
                self.assertEqual((host.total_changes, delivery.total_changes), (0, 0))
                before_delivery = tuple(delivery.iterdump()), delivery.total_changes
                for number in range(2):
                    before = host.total_changes
                    with f.h, f.d:
                        self.assertFalse(host.in_transaction)
                        prepared = f.store._reconcile_fulfillments(_prepare=True)
                        with host:
                            f.store._reconcile_fulfillments(_prepared=prepared)
                    self.assertEqual(host.total_changes - before, 1 if number == 0 else 0)
                    self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
                    self.assertEqual((tuple(delivery.iterdump()), delivery.total_changes), before_delivery)
                    self.assertFalse(host.in_transaction)
                    self.assertFalse(delivery.in_transaction)

    def test_one_hundred_ticks_without_a_debt_do_not_read_bridge_before_delivery(self):
        with refusal_fixture(region='U6-rows') as f:
            self.assertFalse(f.store.fulfilment_owed)
            statements = []
            f.db.set_trace_callback(statements.append)
            try:
                with patch.object(f.store, '_reconcile_fulfillments', side_effect=AssertionError(
                        'Reconciliation ran without a fulfilment debt.')), \
                        patch.object(f.store.antigravity, 'tick', side_effect=StopBeforeDelivery) as delivery:
                    for _ in range(100):
                        with self.assertRaises(StopBeforeDelivery):
                            f.store.tick()
                    self.assertEqual(delivery.call_count, 100)
            finally:
                f.db.set_trace_callback(None)
            self.assertEqual(statements, [])

    def test_worker_prepares_under_ordered_locks_before_its_host_writer(self):
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            ident = uid()
            original_gate = f.store._host_id
            with patch.object(f.store, '_host_id', side_effect=lambda value, kind:
                              False if kind == 'fulfilment' else original_gate(value, kind)):
                self.submit(f, ident, lambda *a, **k: {'state': 'interrupted'})
            observations, writes = [], []
            original = f.store._reconcile_fulfillments
            def reconcile(**kwargs):
                if kwargs.get('_prepare'):
                    observations.append((f.h.depth, f.d.depth, f.store.db.in_transaction))
                return original(**kwargs)
            def trace(statement):
                if statement.startswith('INSERT OR IGNORE INTO request_fulfillments'):
                    writes.append((f.h.depth, f.d.depth, f.store.db.in_transaction))
            f.store.db.set_trace_callback(trace)
            try:
                with patch.object(f.store, '_reconcile_fulfillments', side_effect=reconcile):
                    self.stop_after_segment(f)
            finally:
                f.store.db.set_trace_callback(None)
            self.assertTrue(observations)
            self.assertTrue(all(h and d and not transaction for h, d, transaction in observations))
            self.assertEqual(len(writes), 1)
            self.assertTrue(all(h and d and transaction for h, d, transaction in writes))
            self.assertFalse(f.store.db.in_transaction)
            self.assertFalse(f.db.in_transaction)


if __name__ == '__main__':
    unittest.main()
