"""Idle loading: fictional native files/ledger, mocked idle/app/opener, no sends."""
from contextlib import closing, contextmanager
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


@unittest.skipIf(os.name == 'nt', 'Quiet Codex ownership and opening use POSIX native identity fixtures')
class QuietOwnerTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.WaitingTests(); self.f.setUp()
        self.addCleanup(self.f.doCleanups); self.addCleanup(self.f.tearDown)
        self.store, self.target = self.f.store, self.f.cedar
        platform = patch.object(wake.sys, 'platform', 'darwin')
        platform.start(); self.addCleanup(platform.stop)
        idle = patch.object(wake, 'idle_seconds', return_value=900)
        idle.start(); self.addCleanup(idle.stop)
        self.opened = []
        self.store.codex_wake_open = lambda uri: self.opened.append(uri) is None

    def queue(self, target=None, question='Motet: Report the fictional parser result.'):
        target = target or self.target
        request_id = str(uuid.uuid4())
        self.store.owner_action('queue', target['agent_id'], question, request_id, {}, author='motet',
                                directory_revision=target['identity_revision'])
        return self.row(request_id)

    def row(self, request_id):
        return next(row for row in self.store._rows() if row['request_id'] == request_id)

    def public(self, request_id):
        return next(row for row in self.store.snapshot()['requests'] if row['request_id'] == request_id)

    def native_message(self, row, suffix='\n', *, complete=True):
        turn = 'fictional-owner-turn'
        self.f.append(row['path'], 'event_msg', dict(type='task_started', turn_id=turn))
        self.f.append(row['path'], 'response_item', dict(type='message', role='user',
            content=[dict(type='input_text', text=messaging.outgoing_message(row) + suffix)]))
        if complete:
            self.f.append(row['path'], 'event_msg', dict(type='task_complete', turn_id=turn,
                last_agent_message='WATCH_REPLY ' + row['request_id'] + '\nThe fictional parser passed.'))

    def test_real_owner_queue_acceptance_idle_open_and_native_newline_reply_form_one_flow(self):
        row = self.queue()
        self.assertIsInstance(row['codex_quiet'], dict)
        launch = self.f.tick(); self.assertEqual(launch.call_count, 1)
        accepted = self.row(row['request_id'])
        self.assertEqual(accepted['state'], 'queued')
        self.assertEqual(accepted['codex_accepted_at'], self.f.now)
        self.f.now += 120
        with patch.object(self.store, '_send', side_effect=AssertionError('Opening must never send again')):
            wake.tick(self.store); wake.tick(self.store)
        self.assertEqual(self.opened, ['codex://threads/' + row['agent'][2:]])
        self.assertEqual(wake.record(self.store, row['request_id'])['outcome'], 'opened')
        self.native_message(accepted)
        self.f.tick().assert_not_called()
        answered = self.row(row['request_id'])
        self.assertEqual(answered['state'], 'answered')
        self.assertEqual(answered['bound_turn'], 'fictional-owner-turn')
        self.assertEqual(answered['reply'], 'The fictional parser passed.')

    def test_owner_envelope_binding_accepts_one_host_newline_but_never_trims_other_whitespace(self):
        for index, suffix in enumerate(('\n', '\n\n', ' ', '\r\n')):
            with self.subTest(suffix=repr(suffix)):
                row = self.queue(question='Motet: Fictional whitespace check ' + str(index) + '.')
                self.f.tick()
                self.native_message(row, suffix)
                self.f.tick().assert_not_called()
                stored = self.row(row['request_id'])
                self.assertEqual(stored['state'] == 'answered', suffix == '\n')
                self.assertEqual(bool(stored.get('bound_turn')), suffix == '\n')

    def test_stop_after_queue_refuses_delivery_even_after_the_quiet_chat_rejoins(self):
        for rejoined in (False, True):
            with self.subTest(rejoined=rejoined):
                target = self.f.quiet_target('Sample')
                row = self.queue(target)
                self.assertIsInstance(row['codex_quiet'], dict)
                if rejoined:
                    target.update(capability='reachable', reason='')
                    target.pop('outside_room', None)
                self.f.append(row['path'], 'event_msg', dict(type='turn_aborted', turn_id='stopped-before-delivery'))
                self.f.tick().assert_not_called()
                failed = self.row(row['request_id'])
                self.assertEqual(failed['state'], 'failed')
                self.assertIn('last turn was stopped', failed['error'])
                self.assertFalse(failed.get('launched'))

    def test_outside_room_steer_and_interrupt_remain_refused_before_control_work(self):
        for action in ('steer', 'interrupt'):
            with self.subTest(action=action), patch.object(self.store, '_control_target',
                    side_effect=AssertionError('A quiet chat cannot reach live control preparation')):
                with self.assertRaises(messaging.MessageNotSubmitted):
                    self.store.owner_action(action, self.target['agent_id'],
                        'Focus on the fictional parser.' if action == 'steer' else '', str(uuid.uuid4()), {},
                        directory_revision=self.target['identity_revision'])
        self.assertEqual(self.store._rows(), [])
        self.assertEqual(self.store._controls(), [])

    def test_quiet_queue_that_rejoins_delivers_only_with_a_fresh_app_check(self):
        for available in (True, False):
            with self.subTest(app_check_available=available):
                target = self.f.quiet_target('Sample')
                row = self.queue(target)
                target.update(capability='reachable', reason='')
                target.pop('outside_room', None)
                with patch.object(self.store, 'codex_app_running', self.store.codex_app_running if available else None):
                    launch = self.f.tick()
                stored = self.row(row['request_id'])
                if available:
                    self.assertEqual(launch.call_count, 1)
                    self.assertEqual(stored['state'], 'queued')
                    self.assertEqual(stored['codex_accepted_at'], self.f.now)
                else:
                    launch.assert_not_called()
                    self.assertEqual(stored['state'], 'failed')
                    self.assertEqual(stored['error'], "Motet couldn't confirm the chat is available. Nothing was sent.")

    def test_owner_admission_keeps_archive_identity_project_stop_app_and_discovery_refusals(self):
        for failure in ('archived', 'replacement', 'project', 'stopped', 'app', 'discovery', 'partial', 'unreadable', 'other unverified'):
            with self.subTest(failure=failure):
                target = self.f.quiet_target('Sample')
                path = Path(target['identity']['path'])
                if failure in ('archived', 'project'):
                    with closing(sqlite3.connect(Path(self.f.root) / 'state_5.sqlite')) as db, db:
                        if failure == 'archived': db.execute('UPDATE threads SET archived=1 WHERE id=?', (target['native_id'],))
                        else: db.execute('UPDATE threads SET cwd=? WHERE id=?', (self.f.root + '-different', target['native_id']))
                elif failure == 'replacement':
                    data = path.read_bytes(); path.rename(path.with_suffix('.old')); path.write_bytes(data)
                elif failure == 'stopped':
                    self.f.append(str(path), 'event_msg', dict(type='task_aborted', turn_id='stopped-before-queue'))
                elif failure == 'partial':
                    with path.open('ab') as source: source.write(b'{')
                elif failure == 'unreadable':
                    with path.open('ab') as source: source.write(b'{broken}\n')
                elif failure == 'other unverified':
                    target.pop('outside_room', None); target['reason'] = 'The fictional process list is unreadable.'
                before = len(self.store._rows())
                status = (lambda: {'complete': False, 'reasons': [fixtures.d._WALK_PENDING]}) if failure == 'discovery' else self.f.directory.status
                with patch.object(self.f, 'running', failure != 'app'), patch.object(self.f.directory, 'status', status):
                    with self.assertRaises(messaging.MessagingError) as refused:
                        self.queue(target)
                expected = {
                    'stopped': "Sample's last turn was stopped, so Motet didn't send this. Nothing was sent.",
                    'discovery': 'Motet is still finding chats, so nothing was sent to Sample, so nothing was sent.',
                    'other unverified': "Sample can't take messages right now, so nothing was sent.",
                }.get(failure, "Motet couldn't confirm Sample is available. Nothing was sent.")
                self.assertEqual(str(refused.exception), expected)
                self.assertEqual(len(self.store._rows()), before)

    def test_waiting_line_is_quiet_only_after_acceptance_and_opener_replaces_it(self):
        waiting = 'Queued in Codex. Waiting for the chat to start it.'
        row = self.queue()
        self.assertNotIn(waiting, self.public(row['request_id']).get('delivery_warning', ''))
        unaccepted = dict(row, state='queued')
        unaccepted.pop('codex_accepted_at', None)
        self.assertNotIn(waiting, self.store._public_request(unaccepted).get('delivery_warning', ''))
        self.store._save(dict(row, delivery_warning='Fictional earlier-delivery warning.'))
        self.f.tick()
        warning = self.public(row['request_id'])['delivery_warning']
        self.assertIn(waiting, warning); self.assertIn('Fictional earlier-delivery warning.', warning)
        reachable = self.f.target('Brook')
        ordinary = self.queue(reachable); self.f.tick()
        self.assertNotIn(waiting, self.public(ordinary['request_id']).get('delivery_warning', ''))
        self.f.now += 120; wake.tick(self.store)
        warning = self.public(row['request_id'])['delivery_warning']
        self.assertIn("Motet opened Cedar's chat", warning)
        self.assertIn('Fictional earlier-delivery warning.', warning)
        self.assertNotIn(waiting, warning)

    def test_expired_accepted_quiet_request_keeps_waiting_until_its_exact_start(self):
        waiting = 'Queued in Codex. Waiting for the chat to start it.'
        row = self.queue(); self.f.tick()
        self.f.now += 16 * 60
        self.f.tick().assert_not_called()
        self.assertEqual(self.row(row['request_id'])['state'], 'expired')
        self.assertIn(waiting, self.public(row['request_id'])['delivery_warning'])
        self.native_message(row, complete=False)
        self.f.tick().assert_not_called()
        self.assertEqual(self.row(row['request_id'])['bound_turn'], 'fictional-owner-turn')
        self.assertNotIn(waiting, self.public(row['request_id']).get('delivery_warning', ''))

    def test_unrelated_task_start_keeps_waiting_line_until_the_exact_request_binds(self):
        row = self.queue(); self.f.tick()
        self.f.append(row['path'], 'event_msg', dict(type='task_started', turn_id='unrelated-turn'))
        self.f.tick().assert_not_called()
        stored = self.row(row['request_id'])
        self.assertFalse(stored.get('bound_turn'))
        self.assertIn('Queued in Codex. Waiting for the chat to start it.', self.public(row['request_id'])['delivery_warning'])
        self.f.append(row['path'], 'response_item', dict(type='message', role='user',
            content=[dict(type='input_text', text=messaging.outgoing_message(row) + '\n')]))
        self.f.tick().assert_not_called()
        self.assertEqual(self.row(row['request_id'])['bound_turn'], 'unrelated-turn')
        self.assertNotIn('Queued in Codex. Waiting for the chat to start it.', self.public(row['request_id']).get('delivery_warning', ''))


if __name__ == '__main__':
    unittest.main()
