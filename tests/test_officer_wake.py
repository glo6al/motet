"""Idle loading: fictional native files/ledger, mocked idle/app/opener, no sends."""
from contextlib import contextmanager
from datetime import datetime
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

import officer_messaging as messaging
import officer_wake as wake
import peer_admin
import test_codex_waiting as fixtures


class IdleTests(unittest.TestCase):
    def test_non_mac_never_probes_or_touches_a_store(self):
        for platform in ('win32', 'linux'):
            with self.subTest(platform=platform), patch.object(wake.sys, 'platform', platform), \
                    patch.object(wake.subprocess, 'run', side_effect=AssertionError('No platform probe')), \
                    patch.object(wake, 'idle_seconds', side_effect=AssertionError('No idle probe')):
                wake.tick(object())
        with patch.object(wake.sys, 'platform', 'win32'), patch.object(wake.subprocess, 'run') as probe:
            self.assertIsNone(wake.idle_seconds()); probe.assert_not_called()

    def test_mac_idle_parser_is_bounded_and_fails_closed(self):
        with patch.object(wake.sys, 'platform', 'darwin'), patch.object(wake.subprocess, 'run') as probe:
            probe.return_value = SimpleNamespace(stdout='"HIDIdleTime" = 900000000000')
            self.assertEqual(wake.idle_seconds(), 900)
            self.assertEqual(probe.call_args.kwargs['timeout'], 1)
            for value in ('', '"HIDIdleTime" = -1', '"HIDIdleTime" = 1\n"HIDIdleTime" = 2'):
                probe.return_value.stdout = value
                self.assertIsNone(wake.idle_seconds())
            probe.side_effect = OSError('Fictional probe unavailable')
            self.assertIsNone(wake.idle_seconds())


@unittest.skipIf(os.name == 'nt', 'Runtime is Mac-only; native fixture uses POSIX identity checks')
class WakeTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.WaitingTests(); self.f.setUp()
        self.addCleanup(self.f.doCleanups); self.addCleanup(self.f.tearDown)
        self.store = self.f.store
        platform = patch.object(wake.sys, 'platform', 'darwin')
        platform.start(); self.addCleanup(platform.stop)
        idle = patch.object(wake, 'idle_seconds', return_value=900)
        self.idle = idle.start(); self.addCleanup(idle.stop)
        self.opened = []
        self.store.codex_wake_open = lambda uri: self.opened.append(uri) is None

    def owner(self, **changes):
        target = self.f.cedar
        info = os.stat(target['identity']['path'])
        row = dict(request_id=str(uuid.uuid4()), agent=target['agent_id'], name='Cedar', runtime='codex',
                   question='Fictional accepted request.', reply='', error='', created=self.f.now - 902,
                   launched=True, state='queued', codex_accepted_at=self.f.now - 901,
                   path=target['identity']['path'], device=info.st_dev, inode=info.st_ino,
                   cursor=info.st_size, bound_turn='', current_turn='', author='motet')
        row.update(changes)
        self.store._save(row)
        return row

    def test_real_native_proofs_open_one_owner_message_and_never_send(self):
        row = self.owner()
        with patch.object(self.store, '_send', side_effect=AssertionError('Never resend')):
            wake.tick(self.store); wake.tick(self.store)
        self.assertEqual(self.opened, ['codex://threads/' + row['agent'][2:]])
        self.assertEqual(wake.record(self.store, row['request_id'])['outcome'], 'opened')
        text = wake.owner_warning(self.store, row)
        self.assertEqual(text, "Motet opened Cedar's chat at " + datetime.fromtimestamp(self.f.now).strftime('%H:%M') + ' so your message could start.')

    def test_actual_accepted_peer_waiting_row_opens_and_projects_its_notice(self):
        _, row, _ = self.f.queued()
        waiting = peer_admin.held(self.store, {})['waiting']
        self.assertTrue(waiting)
        self.f.now = waiting[0]['accepted_at'] + 120
        wake.tick(self.store); wake.tick(self.store)
        self.assertEqual(self.opened, ['codex://threads/' + row['agent'][2:]])
        public = peer_admin.held(self.store, {})['waiting'][0]
        self.assertIn("Motet opened Cedar's chat", public['open_notice'])

    def test_expired_owner_with_acceptance_is_eligible_after_the_idle_threshold(self):
        self.owner(state='expired')
        wake.tick(self.store)
        self.assertEqual(len(self.opened), 1)

    def test_retained_opening_never_labels_a_different_chat_reusing_the_request_id(self):
        row = self.owner(); wake.tick(self.store)
        self.store.db.execute('DELETE FROM requests WHERE id=?', (row['request_id'],)); self.store.db.commit()
        reused = self.owner(request_id=row['request_id'], agent='x:' + str(uuid.uuid4()), name='Brook')
        self.assertEqual(wake.owner_warning(self.store, reused), '')
        self.assertIsNone(wake.record(self.store, row['request_id'], reused['agent']))
        self.assertIn("Motet opened Cedar's chat", wake.owner_warning(self.store, row))

    def test_no_open_while_active_or_without_two_minutes_of_acceptance(self):
        row = self.owner()
        self.idle.return_value = 899
        wake.tick(self.store); self.assertEqual(self.opened, [])
        self.store.db.execute('DELETE FROM requests WHERE id=?', (row['request_id'],)); self.store.db.commit()
        self.idle.return_value = 900
        for proof in (None, True, self.f.now - 119, self.f.now + 1):
            # A recorded native acceptance is immutable; seed a fresh invalid fixture instead of erasing it.
            self.owner(codex_accepted_at=proof)
            wake.tick(self.store); self.assertEqual(self.opened, [])

    def test_start_settlement_and_tracking_loss_never_open(self):
        row = self.owner()
        for key, value in (('bound_turn', 'fictional-turn'), ('current_turn', 'fictional-turn'),
                           ('settled', True), ('tracking_stopped', True), ('execution_outcome', 'dropped'),
                           ('codex_tracking', {'cursor': 0}), ('codex_tail_wait', True)):
            with self.subTest(key=key):
                changed = dict(row, **{key: value}); self.store._save(changed)
                wake.tick(self.store); self.assertEqual(self.opened, [])

    def test_stopped_or_archived_chat_stays_asleep_even_when_reachable(self):
        row = self.owner()
        self.f.cedar['capability'] = 'reachable'
        with open(row['path'], 'rb') as source:
            original = source.read()
        self.f.append(row['path'], 'event_msg', {'type': 'turn_aborted', 'turn_id': 'old-turn'})
        row['cursor'] = os.stat(row['path']).st_size; self.store._save(row)
        wake.tick(self.store); self.assertEqual(self.opened, [])
        with open(row['path'], 'wb') as source:
            source.write(original)
        row['cursor'] = len(original); self.store._save(row)
        with sqlite3.connect(os.path.join(self.f.root, 'state_5.sqlite')) as db:
            db.execute('UPDATE threads SET archived=1 WHERE id=?', (row['agent'][2:],))
        wake.tick(self.store); self.assertEqual(self.opened, [])

    def test_replaced_native_identity_or_unread_started_message_prevents_open(self):
        row = self.owner()
        self.f.append(row['path'], 'event_msg', {'type': 'task_started', 'turn_id': 'new-turn'})
        wake.tick(self.store); self.assertEqual(self.opened, [])
        changed = dict(row, cursor=os.stat(row['path']).st_size, inode=row['inode'] + 1)
        self.store._save(changed)
        wake.tick(self.store); self.assertEqual(self.opened, [])

    def test_an_attempt_is_durable_before_the_os_call_and_survives_restart(self):
        row = self.owner()
        def crash(uri):
            self.assertFalse(self.store.db.in_transaction)
            self.assertEqual(wake.record(self.store, row['request_id'])['outcome'], 'attempted')
            raise SystemExit('Fictional crash before the OS call')
        self.store.codex_wake_open = crash
        with self.assertRaises(SystemExit): wake.tick(self.store)
        self.store.close()
        self.f.store = self.store = messaging.MessagingStore(self.f.state, self.f.sessions)
        self.store.codex_wake_open = lambda uri: self.fail('No repeat after restart')
        wake.tick(self.store)
        self.assertEqual(wake.record(self.store, row['request_id'])['outcome'], 'attempted')
        self.assertIn('Motet tried to open', wake.owner_warning(self.store, row))

    def test_false_or_failed_opener_consumes_attempt_without_claiming_opened(self):
        for outcome in (False, OSError('Fictional opening failure')):
            row = self.owner()
            with self.subTest(outcome=repr(outcome)):
                self.store.codex_wake_open = Mock(return_value=outcome, side_effect=outcome if isinstance(outcome, Exception) else None)
                wake.tick(self.store); wake.tick(self.store)
                self.assertEqual(self.store.codex_wake_open.call_count, 1)
                self.assertEqual(wake.record(self.store, row['request_id'])['outcome'], 'attempted')

    def test_subprocess_failures_consume_attempts_and_continue_to_other_candidates(self):
        rows = [self.owner() for _ in range(3)]
        self.store.codex_wake_open = Mock(side_effect=[subprocess.CalledProcessError(1, 'fictional-open'),
            subprocess.TimeoutExpired('fictional-open', 5), True])
        wake.tick(self.store); wake.tick(self.store)
        self.assertEqual(self.store.codex_wake_open.call_count, 3)
        self.assertEqual([wake.record(self.store, row['request_id'])['outcome'] for row in rows],
                         ['attempted', 'attempted', 'opened'])

    def test_quotas_survive_payload_pruning_and_expire_at_their_rolling_boundaries(self):
        row = self.owner(); wake.initialize(self.store)
        now = self.f.now
        for index in range(3):
            self.store.db.execute('INSERT INTO motet_codex_opens VALUES (?,?,?,?)', (str(uuid.uuid4()), row['agent'], now - 1, 'attempted'))
        self.store.db.commit(); wake.tick(self.store); self.assertEqual(self.opened, [])
        self.store.db.execute('UPDATE motet_codex_opens SET reserved_at=?', (now - 3600,)); self.store.db.commit()
        for index in range(17):
            self.store.db.execute('INSERT INTO motet_codex_opens VALUES (?,?,?,?)', (str(uuid.uuid4()), 'x:' + str(uuid.uuid4()), now - 2, 'opened'))
        self.store.db.commit(); wake.tick(self.store); self.assertEqual(self.opened, [])
        self.store.db.execute('UPDATE motet_codex_opens SET reserved_at=?', (now - 86400,)); self.store.db.commit()
        wake.tick(self.store); self.assertEqual(len(self.opened), 1)
        self.store.db.execute('DELETE FROM requests WHERE id=?', (row['request_id'],)); self.store.db.commit()
        self.assertIsNotNone(wake.record(self.store, row['request_id']))
        self.f.now += 172801; wake.initialize(self.store)
        self.assertIsNone(wake.record(self.store, row['request_id']))

    def test_input_or_stop_change_after_reservation_cannot_open(self):
        self.owner()
        self.idle.side_effect = [900, 900, 0]
        wake.tick(self.store)
        self.assertEqual(self.opened, [])
        self.assertEqual(self.store.db.execute("SELECT outcome FROM motet_codex_opens").fetchall(), [('attempted',)])

    @contextmanager
    def after_reservation(self, request_id, change):
        original = wake._writer
        changed = []
        @contextmanager
        def interposed(store):
            with original(store) as proof:
                yield proof
            if not changed and wake.record(store, request_id) is not None:
                changed.append(True)
                change()
        with patch.object(wake, '_writer', interposed):
            yield
        self.assertEqual(changed, [True], 'The change must occur after the durable reservation')

    def test_peer_dismissal_after_reservation_wins_before_the_open(self):
        _, row, _ = self.f.queued()
        waiting = peer_admin.held(self.store, {})['waiting'][0]
        self.f.now = waiting['accepted_at'] + 120
        with self.after_reservation(row['request_id'],
                lambda: peer_admin.dismiss_waiting(self.store, {'item_id': waiting['item_id']})):
            wake.tick(self.store)
        self.assertEqual(self.opened, [])
        self.assertEqual(wake.record(self.store, row['request_id'])['outcome'], 'attempted')

    def test_settlement_tracking_loss_or_changed_binding_after_reservation_cannot_open(self):
        for changes in ({'settled': True}, {'tracking_stopped': True}, {'question': 'Another fictional request.'}):
            with self.subTest(changes=changes):
                row = self.owner()
                with self.after_reservation(row['request_id'], lambda: self.store._save(dict(row, **changes))):
                    wake.tick(self.store)
                self.assertEqual(self.opened, [])
                self.assertEqual(wake.record(self.store, row['request_id'])['outcome'], 'attempted')


if __name__ == '__main__':
    unittest.main()
