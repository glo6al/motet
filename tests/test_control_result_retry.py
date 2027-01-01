"""A carried-out stop survives a failed host commit in memory.

Real fixture files, two bounded SQLite connections, no provider or worker.
The restart case is a copied-file constructor/function proof, not split startup.
"""
from contextlib import closing, contextmanager
import copy
import json
from pathlib import Path
import sqlite3
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import officer_messaging as messaging
import test_control_fulfilment_retry as retry
from test_control_fulfilment_retry import StopBeforeDelivery, uid
from test_split_refusals_until_5c import refusal_fixture


def database_path(db):
    return next(row[2] for row in db.execute('PRAGMA database_list') if row[1] == 'main')


class ControlResultRetryTests(unittest.TestCase):
    prepare = retry.ControlFulfilmentRetryTests.prepare
    control = retry.ControlFulfilmentRetryTests.control
    fulfilments = retry.ControlFulfilmentRetryTests.fulfilments
    stop_after_segment = retry.ControlFulfilmentRetryTests.stop_after_segment

    def submit(self, f, ident, execute, *, when=None, agent=None):
        agent = f.row['agent'] if agent is None else agent
        with patch.object(messaging.sys, 'platform', 'darwin'), \
                patch.object(messaging.time, 'time', return_value=f.now + 10 if when is None else when), \
                patch.object(f.store, '_control_target', return_value=(
                    f.control_turn, str(f.root), f.control_transcript)), \
                patch.object(f.store, '_metadata', return_value=Path(f.control_transcript['path']).stat()):
            return f.store.submit_control('interrupt', agent, '', ident, f.agents,
                                          author='owner', execute=execute)

    @contextmanager
    def failed_result(self, f):
        # The other connections remain locked until the action returns; a
        # short timeout preserves the real commit failure without idle waits.
        f.store.db.execute('PRAGMA busy_timeout=5')
        f.db.execute('PRAGMA busy_timeout=5')
        self.prepare(f)
        ident = uid()
        with closing(sqlite3.connect(database_path(f.db), timeout=.05)) as blocker, \
                closing(sqlite3.connect(database_path(f.store.db), timeout=.05)) as reader:
            def execute(*args, **kwargs):
                self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                blocker.execute('BEGIN EXCLUSIVE')
                reader.execute('BEGIN')
                reader.execute('SELECT count(*) FROM controls').fetchone()
                return {'state': 'interrupted'}
            try:
                with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                    self.submit(f, ident, execute)
                self.assertFalse(f.store.db.in_transaction)
                self.assertTrue(f.store.fulfilment_owed)
                self.assertIn(f.row['agent'], f.store.control_results_owed)
                self.assertEqual(f.store.control_results_owed[f.row['agent']]['request_id'], ident)
                self.assertEqual(self.control(f, ident)['state'], 'sending')
                blocker.rollback()
                yield ident, reader
            finally:
                blocker.rollback()
                reader.rollback()
                if f.store.db.in_transaction:
                    f.store.db.rollback()

    def test_failed_result_then_fifty_ticks_store_result_and_fulfilment_once(self):
        with refusal_fixture(region='U6-rows') as f, self.failed_result(f) as (ident, reader):
            reader.rollback()
            statements = []
            f.store.db.set_trace_callback(statements.append)
            try:
                for _ in range(50):
                    self.stop_after_segment(f)
            finally:
                f.store.db.set_trace_callback(None)
            updates = [sql for sql in statements if sql.startswith('UPDATE controls SET data=')
                       and ident in sql]
            inserts = [sql for sql in statements if sql.startswith('INSERT OR IGNORE INTO request_fulfillments')]
            self.assertEqual(len(updates), 1, 'The owed result was not committed exactly once.')
            self.assertEqual(len(inserts), 1, 'The owed fulfilment was not written exactly once.')
            self.assertEqual(self.control(f, ident)['state'], 'interrupted')
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
            self.assertEqual(f.store.control_results_owed, {})
            self.assertFalse(f.store.fulfilment_owed)
            launches = []
            following = self.submit(f, uid(), lambda *a, **k: launches.append(True) or
                                    {'state': 'interrupted'}, when=f.now + 20)
            self.assertEqual(following['state'], 'interrupted')
            self.assertEqual(launches, [True])
            self.assertFalse(f.store.db.in_transaction)
            self.assertFalse(f.db.in_transaction)

    def test_next_stop_before_any_tick_writes_the_owed_result_first(self):
        with refusal_fixture(region='U6-rows') as f, self.failed_result(f) as (ident, reader):
            reader.rollback()
            inspected = []
            def execute(*args, **kwargs):
                inspected.append(self.control(f, ident)['state'])
                return {'state': 'interrupted'}
            following = self.submit(f, uid(), execute, when=f.now + 20)
            self.assertEqual(following['state'], 'interrupted')
            self.assertEqual(inspected, ['interrupted'])
            self.assertEqual(f.store.control_results_owed, {})
            self.assertFalse(f.store.fulfilment_owed)
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
            self.assertFalse(f.store.db.in_transaction)

    def test_failed_steer_result_is_stored_once_before_the_next_stop_without_a_tick(self):
        self.failed_other_result_before_next_stop('steer', 'acknowledged')

    def test_failed_no_op_result_is_stored_once_before_the_next_stop_without_a_tick(self):
        self.failed_other_result_before_next_stop('interrupt', 'no_op')

    def failed_other_result_before_next_stop(self, action, state):
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            f.store.db.execute('PRAGMA busy_timeout=5')
            ident = uid()
            instruction = 'Continue the fixture task.' if action == 'steer' else ''
            with closing(sqlite3.connect(database_path(f.store.db), timeout=.05)) as reader:
                launches = []
                def execute(*args, **kwargs):
                    self.assertEqual((f.h.depth, f.d.depth), (0, 0))
                    launches.append(action)
                    reader.execute('BEGIN')
                    reader.execute('SELECT count(*) FROM controls').fetchone()
                    return {'state': state}
                try:
                    with patch.object(messaging.sys, 'platform', 'darwin'), \
                            patch.object(messaging.time, 'time', return_value=f.now + 10), \
                            patch.object(f.store, '_control_target', return_value=(
                                f.control_turn, str(f.root), f.control_transcript)), \
                            patch.object(f.store, '_metadata', return_value=Path(f.control_transcript['path']).stat()):
                        with self.assertRaisesRegex(sqlite3.OperationalError, 'locked'):
                            f.store.submit_control(action, f.row['agent'], instruction, ident,
                                                   f.agents, author='owner', execute=execute)
                    self.assertEqual(launches, [action])
                    self.assertFalse(f.store.db.in_transaction,
                                     'A carried-out control left H inside its failed transaction.')
                    self.assertEqual(self.control(f, ident)['state'], 'sending')
                    self.assertEqual(f.store.control_results_owed[f.row['agent']]['state'], state)
                    reader.rollback()
                    statements = []
                    inspected = []
                    f.store.db.set_trace_callback(statements.append)
                    try:
                        def following_execute(*args, **kwargs):
                            inspected.append(self.control(f, ident)['state'])
                            return {'state': 'interrupted'}
                        following = self.submit(f, uid(), following_execute, when=f.now + 20)
                        self.assertEqual(following['state'], 'interrupted')
                        self.assertEqual(inspected, [state],
                                         'The next stop ran before the carried-out result was stored.')
                        self.assertEqual(self.control(f, ident)['state'], state)
                        self.assertEqual(f.store.control_results_owed, {})
                        self.assertFalse(f.store.db.in_transaction)
                        updates = [sql for sql in statements
                                   if sql.startswith('UPDATE controls SET data=') and ident in sql]
                        self.assertEqual(len(updates), 1,
                                         'The carried-out result was not stored exactly once.')
                    finally:
                        f.store.db.set_trace_callback(None)
                finally:
                    reader.rollback()
                    if f.store.db.in_transaction:
                        f.store.db.rollback()

    def test_another_failed_commit_keeps_the_result_and_both_debts(self):
        with refusal_fixture(region='U6-rows') as f, self.failed_result(f) as (ident, reader):
            expected = copy.deepcopy(f.store.control_results_owed)
            with patch.object(f.store.antigravity, 'tick', side_effect=AssertionError(
                    'Delivery ran while the owed host result could not commit.')):
                f.store.tick()
            self.assertEqual(f.store.control_results_owed, expected,
                             'The owed result was cleared before its commit.')
            self.assertTrue(f.store.fulfilment_owed)
            self.assertEqual(self.control(f, ident)['state'], 'sending')
            self.assertFalse(f.store.db.in_transaction)
            reader.rollback()
            self.stop_after_segment(f)
            self.assertEqual(self.control(f, ident)['state'], 'interrupted')
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])
            self.assertEqual(f.store.control_results_owed, {})

    def test_stop_before_tick_while_host_still_busy_gets_busy_not_sending(self):
        with refusal_fixture(region='U6-rows') as f, self.failed_result(f) as (ident, reader):
            launches = []
            try:
                self.submit(f, uid(), lambda *a, **k: launches.append(True) or {'state': 'interrupted'})
            except sqlite3.OperationalError as error:
                self.assertIn('locked', str(error))
            except messaging.MessagingError as error:
                self.assertEqual(error.status, 503, 'An owed result was mistaken for an active dispatch.')
            else:
                self.fail('The real reader did not prevent the owed-result commit.')
            self.assertEqual(launches, [])
            self.assertIn(f.row['agent'], f.store.control_results_owed)
            self.assertFalse(f.store.db.in_transaction)
            reader.rollback()
            following = self.submit(f, uid(), lambda *a, **k: launches.append(True) or
                                    {'state': 'interrupted'}, when=f.now + 20)
            self.assertEqual(following['state'], 'interrupted')
            self.assertEqual(launches, [True])
            self.assertEqual(self.control(f, ident)['state'], 'interrupted')

    def test_another_chat_does_not_consume_this_chats_owed_result(self):
        with refusal_fixture(region='U6-rows') as f, self.failed_result(f) as (ident, reader):
            reader.rollback()
            other = 'x:' + uid()
            expected = copy.deepcopy(f.store.control_results_owed)
            with patch.dict(f.agents, {other: dict(f.agents[f.row['agent']])}):
                following = self.submit(f, uid(), lambda *a, **k: {'state': 'no_op'},
                                        when=f.now + 20, agent=other)
            self.assertEqual(following['state'], 'no_op')
            self.assertEqual(f.store.control_results_owed, expected)
            self.assertEqual(self.control(f, ident)['state'], 'sending')
            self.stop_after_segment(f)
            self.assertEqual(self.control(f, ident)['state'], 'interrupted')

    def test_another_chats_success_does_not_clear_the_owed_results_flag(self):
        with refusal_fixture(region='U6-rows') as f, self.failed_result(f) as (ident, reader):
            reader.rollback()
            other = 'x:' + uid()
            expected = copy.deepcopy(f.store.control_results_owed)
            with patch.dict(f.agents, {other: dict(f.agents[f.row['agent']])}):
                following = self.submit(f, uid(), lambda *a, **k: {'state': 'interrupted'},
                                        when=f.now + 20, agent=other)
            self.assertEqual(following['state'], 'interrupted')
            self.assertEqual(f.store.control_results_owed, expected)
            self.assertTrue(f.store.fulfilment_owed)
            self.stop_after_segment(f)
            self.assertEqual(self.control(f, ident)['state'], 'interrupted')

    def test_restart_copy_keeps_no_memory_and_constructor_settles_without_dispatch(self):
        """Shared constructor on a copied H file; split start-up remains build 8a."""
        with refusal_fixture(region='U6-rows') as f, self.failed_result(f) as (ident, reader):
            reader.rollback()
            state = f.root / 'restart-function-proof'
            seed = messaging.MessagingStore(str(state), f.store.sessions_dir,
                                           cli=f.store.cli, channel_root=f.store.channel_root)
            try:
                f.store.db.backup(seed.db)
            finally:
                seed.close()
            restarted = messaging.MessagingStore(str(state), f.store.sessions_dir,
                                                cli=f.store.cli, channel_root=f.store.channel_root)
            try:
                self.assertEqual(restarted.control_results_owed, {})
                self.assertFalse(restarted.fulfilment_owed)
                row = restarted.db.execute('SELECT data FROM controls WHERE id=?', (ident,)).fetchone()
                self.assertEqual(json.loads(row[0])['state'], 'unknown')
                self.assertFalse(restarted.db.in_transaction)
                with patch.object(messaging.sys, 'platform', 'darwin'), \
                        patch.object(restarted, '_control_target', side_effect=AssertionError(
                            'Restarted control was dispatched again.')):
                    replay = restarted.submit_control('interrupt', f.row['agent'], '', ident,
                                                       f.agents, author='owner')
                self.assertEqual(replay['state'], 'unknown')
            finally:
                restarted.close()

    def test_recheck_under_host_lock_skips_a_debt_another_holder_cleared(self):
        with refusal_fixture(region='U6-rows') as f:
            original = f.store.lock
            class ClearAtEntry:
                def __enter__(self):
                    original.__enter__()
                    f.store.fulfilment_owed = False
                    return self
                def __exit__(self, *args):
                    return original.__exit__(*args)
            f.store.fulfilment_owed = True
            self.assertEqual(f.store.control_results_owed, {})
            with patch.object(f.store, 'lock', ClearAtEntry()), \
                    patch.object(f.store, '_worker_delivery_scope', side_effect=AssertionError(
                        'The cleared debt was not rechecked under H.')), \
                    patch.object(f.store.antigravity, 'tick', side_effect=StopBeforeDelivery):
                with self.assertRaises(StopBeforeDelivery):
                    f.store.tick()
            self.assertFalse(f.store.fulfilment_owed)

    def test_successful_stop_clears_an_owed_annotation_before_any_tick(self):
        with refusal_fixture(region='U6-rows') as f:
            self.prepare(f)
            ident = uid()
            original = f.store._host_id
            with patch.object(f.store, '_host_id', side_effect=lambda value, kind:
                              False if kind == 'fulfilment' else original(value, kind)):
                self.submit(f, ident, lambda *a, **k: {'state': 'interrupted'})
            self.assertTrue(f.store.fulfilment_owed)
            self.assertEqual(f.store.control_results_owed, {})
            self.submit(f, uid(), lambda *a, **k: {'state': 'interrupted'}, when=f.now + 20)
            self.assertFalse(f.store.fulfilment_owed,
                             'A committed successful stop did not clear its annotation debt.')
            self.assertEqual(self.fulfilments(f), [(f.ident, ident, f.now + 10)])


if __name__ == '__main__':
    unittest.main()
