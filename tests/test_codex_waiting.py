"""A message for a quiet Codex chat waits for the owner to open the chat (0.3.1 item 4).

Motet never opens a chat by itself: it queues the message once, shows it as waiting, and opens the chat only when the
owner clicks Open (or releases it on Dismiss). Native dispatch is mocked; the Codex opener is a recorder.
"""
import json
import os
import shutil
import subprocess
import time
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import test_shared_bridge as shared
import chat_directory as d
import officer_messaging as m
import peer_admin as admin
import peer_bridge as p
import peer_lifecycle as life
import server

QUIET = 2 * 3600
OUTSIDE = ('Motet has not seen this Codex chat active in the last 2 hours, or has not found it yet. It can be '
           'messaged once it is active again.')


def stamp(when):
    return datetime.fromtimestamp(when, timezone.utc).isoformat().replace('+00:00', 'Z')


@unittest.skipIf(os.name == 'nt', 'POSIX private state')
class WaitingTests(unittest.TestCase):
    tearDown = shared.SharedTests.tearDown
    target = shared.SharedTests.target
    append = shared.SharedTests.append
    send = shared.SharedTests.send
    row = shared.SharedTests.row
    answer = shared.SharedTests.answer

    def setUp(self):
        shared.SharedTests.setUp(self)
        self.directory.status = lambda: {'complete': True}
        self.store.room_quiet = QUIET
        self.opened, self.running = [], True
        self.store.codex_app_running = lambda: self.running
        self.store.codex_open = self.opened.append
        self.cedar = self.quiet_target('Cedar')

    def quiet_target(self, name, age=3 * 3600, timestamp=True):
        target = self.target(name)
        path, when = target['identity']['path'], time.time() - age
        record = {'type': 'event_msg', 'payload': {'type': 'task_complete', 'turn_id': 'fictional-old-turn'}}
        if timestamp:
            record = dict(record, timestamp=stamp(when))
        with open(path, 'ab') as f:
            f.write(json.dumps(record).encode() + b'\n')
        os.utime(path, (when, when))
        target.update(capability='unverified', reason=OUTSIDE, outside_room=True)
        return target

    def tick(self, wait=0):
        proc = Mock()
        if isinstance(wait, BaseException):
            proc.wait.side_effect = wait
        else:
            proc.wait.return_value = wait
        with patch.object(m.subprocess, 'Popen', return_value=proc) as launch:
            self.store.tick()
        return launch

    def admitted(self, target=None):
        cid = self.send(target or self.cedar)['request_id']
        return cid, self.row(cid)

    def queued(self, target=None):
        cid, _ = self.admitted(target)
        launch = self.tick()
        return cid, self.row(cid), launch

    def waiting(self):
        return admin.held(self.store, {})['waiting']

    def refused(self, target=None):
        with self.assertRaises(p.PeerError) as caught:
            self.send(target or self.cedar)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shared_bridge_requests').fetchone()[0], 0)
        return caught.exception

    # -- admission and dispatch: one quiet check ------------------------------------------------------------------

    def test_a_quiet_chat_is_queued_once_and_waits_for_the_owner(self):
        cid, row, launch = self.queued()
        self.assertEqual(launch.call_count, 1)
        self.assertEqual(launch.call_args[0][0][1:4], ['queue', '--thread', self.cedar['native_id']])
        self.assertEqual(row['state'], 'queued')
        self.assertIsInstance(row['codex_quiet'], dict)
        record = life.get(self.store.db, row['request_id'])
        self.assertEqual(record['execution'], 'submitted')
        [item] = self.waiting()
        self.assertEqual((item['name'], item['provider']), ('Cedar', 'codex'))
        self.assertNotIn(row['request_id'], json.dumps(item))
        progress = self.store.shared.result(cid)['progress']
        self.assertEqual(progress['summary'], "Codex accepted the message for Cedar. Motet hasn't seen it start.")
        self.assertEqual(self.opened, [])            # Motet never opens the chat by itself
        # Another sender meanwhile gets today's busy refusal, naming the waiting request.
        busy = self.refused_after_admission()
        self.assertEqual(busy.status, 429)
        self.assertIn('(' + cid + ')', str(busy))
        # When Codex runs it (after the owner opens the chat), it is tracked and answered as usual.
        self.answer(row, 'Fictional answer from Cedar.')
        self.tick()
        self.assertEqual(self.store.shared.result(cid)['reply'], 'Fictional answer from Cedar.')
        self.assertEqual(self.waiting(), [])

    def refused_after_admission(self):
        with self.assertRaises(p.PeerError) as caught:
            self.send(self.cedar)
        return caught.exception

    def test_admission_needs_positive_quiet_evidence(self):
        cases = {
            'no timestamp': lambda: self.quiet_target('NoStamp', timestamp=False),
            'recent record': lambda: self.quiet_target('Recent', age=600),
            'another refusal': lambda: dict(self.quiet_target('Other'), outside_room=False, reason='Other reason.'),
        }
        for label, make in cases.items():
            with self.subTest(label):
                target = make()
                self.directory.targets[target['agent_id']] = target
                self.assertEqual(self.refused(target).status, 409)
        partial = self.quiet_target('Partial')
        with open(partial['identity']['path'], 'ab') as f:
            f.write(b'{"timestamp": "2026-01-01T00:00:00Z", "type": "event_msg"')
        old = time.time() - 3 * 3600
        os.utime(partial['identity']['path'], (old, old))
        self.assertEqual(self.refused(partial).status, 409)
        fresh_record = self.quiet_target('FreshRecord')
        self.append_record(fresh_record, time.time() - 60)      # a recent record in a file dated hours ago
        old = time.time() - 3 * 3600
        os.utime(fresh_record['identity']['path'], (old, old))
        self.assertEqual(self.refused(fresh_record).status, 409)
        recently_written = self.quiet_target('Touched')
        os.utime(recently_written['identity']['path'], None)      # an old record, but the file was just written
        self.assertEqual(self.refused(recently_written).status, 409)
        self.directory.status = lambda: {'complete': False}
        self.assertEqual(self.refused(self.cedar).status, 409)
        self.store.room_quiet = None
        self.directory.status = lambda: {'complete': True}
        self.assertEqual(self.refused(self.cedar).status, 409)

    def test_dispatch_repeats_the_quiet_check(self):
        cid, row = self.admitted()
        # The chat wrote a recent record after admission and is still outside the room: nothing is queued.
        self.append_record(self.cedar, time.time() - 30)
        launch = self.tick()
        launch.assert_not_called()
        self.assertEqual(self.row(cid)['state'], 'failed')
        self.assertEqual(self.waiting(), [])

    def append_record(self, target, when):
        path = target['identity']['path']
        with open(path, 'ab') as f:
            f.write(json.dumps({'timestamp': stamp(when), 'type': 'event_msg', 'payload': {'type': 'token_count'}}).encode() + b'\n')

    def test_a_recent_chat_takes_todays_path_with_no_notice(self):
        cid = self.send(self.a)['request_id']
        self.tick()
        self.assertNotIn('codex_quiet', self.row(cid))
        self.assertEqual(self.row(cid)['state'], 'queued')
        self.assertEqual(self.waiting(), [])
        self.assertNotIn('accepted the message', self.store.shared.result(cid)['progress']['summary'])

    def test_an_unknown_queue_outcome_shows_no_notice_even_after_a_restart(self):
        cid, _ = self.admitted()
        self.tick(subprocess.TimeoutExpired('codex', 10))
        self.assertEqual(self.row(cid)['state'], 'unknown')
        self.assertEqual(self.waiting(), [])
        self.store.close()
        self.store = m.MessagingStore(self.state, self.sessions)
        self.store.available = True
        self.store.shared.directory = self.directory
        self.store.room_quiet = QUIET
        self.assertEqual(self.waiting(), [])

    def test_a_launch_codex_has_not_confirmed_shows_no_notice(self):
        # The launch fence is written before the queue command runs; until Codex accepts, nothing is waiting.
        cid, row = self.admitted()
        self.assertTrue(self.store.shared.authorize(row))
        self.store._save(row)
        record = life.get(self.store.db, row['request_id'])
        self.assertEqual((self.row(cid)['state'], record['execution']), ('sending', 'submitted'))
        self.assertEqual(self.waiting(), [])
        self.assertNotIn('accepted the message', self.store.shared.result(cid)['progress']['summary'])

    def test_a_waiting_notice_is_rebuilt_after_a_restart(self):
        self.queued()
        self.store.close()
        self.store = m.MessagingStore(self.state, self.sessions)
        self.store.available = True
        self.store.shared.directory = self.directory
        self.assertEqual([item['name'] for item in self.waiting()], ['Cedar'])

    # -- no automatic release ---------------------------------------------------------------------------------------

    def test_a_waiting_message_is_never_released_by_itself(self):
        cid, row, _ = self.queued()
        due = life.release_due(life.get(self.store.db, row['request_id'])['evidence'])
        self.assertIsNotNone(due)
        later = due + 3600
        self.store._release_scanned_at = 0
        with patch.object(life, 'time', wraps=time) as clock:
            clock.time.return_value = later
            self.assertEqual(admin.release_overdue(self.store, now=later), [])
        self.assertEqual(life.get(self.store.db, row['request_id'])['execution'], 'submitted')
        self.assertEqual(len(self.waiting()), 1)

    # -- Open --------------------------------------------------------------------------------------------------------

    def open(self):
        [item] = self.waiting()
        return admin.open_waiting(self.store, {'item_id': item['item_id']})

    def test_open_opens_the_exact_chat_once_and_sends_nothing(self):
        cid, row, _ = self.queued()
        with patch.object(m.subprocess, 'Popen', side_effect=AssertionError('no second queue')):
            self.assertEqual(self.open(), {'status': 'opened', 'message': ''})
        self.assertEqual(self.opened, ['codex://threads/' + self.cedar['native_id']])
        events = self.store.db.execute("SELECT kind FROM peer_execution_events WHERE request_id=?",
                                       (row['request_id'],)).fetchall()
        self.assertIn(('owner_opened',), events)
        self.assertEqual(life.get(self.store.db, row['request_id'])['execution'], 'submitted')

    def test_open_refuses_a_chat_that_has_written_since_motet_last_read_it(self):
        _, row, _ = self.queued()
        self.append(row['path'], 'event_msg', {'type': 'task_started', 'turn_id': 'fictional-new-turn'})
        result = self.open()
        self.assertEqual(result, {'status': 'not_opened', 'message': "Cedar has already started on it, so it wasn't opened."})
        self.assertEqual(self.opened, [])

    def test_open_refuses_a_partial_record(self):
        _, row, _ = self.queued()
        with open(row['path'], 'ab') as f:
            f.write(b'{"type": "event_msg"')
        self.assertEqual(self.open()['message'], "Motet can't check Cedar's log right now, so it wasn't opened.")
        self.assertEqual(self.opened, [])

    def test_open_refuses_a_replaced_or_archived_rollout(self):
        _, row, _ = self.queued()
        copy = row['path'] + '.copy'
        shutil.copy2(row['path'], copy)
        os.replace(copy, row['path'])                    # same name, another file
        self.assertEqual(self.open()['message'], "Cedar changed, so it wasn't opened.")
        archived = os.path.join(self.root, 'archived_sessions')
        os.makedirs(archived)
        shutil.move(row['path'], archived)
        self.assertEqual(self.open()['message'], "Cedar changed or was archived, so it wasn't opened.")
        self.assertEqual(self.opened, [])

    def test_open_refuses_when_codex_is_not_running(self):
        self.queued()
        self.running = False
        self.assertEqual(self.open()['message'], "Codex isn't running, so Cedar wasn't opened.")
        self.assertEqual(self.opened, [])

    def test_open_after_a_start_or_dismissal_opens_nothing(self):
        cid, row, _ = self.queued()
        [item] = self.waiting()
        self.answer(row)
        self.tick()
        self.assertEqual(admin.open_waiting(self.store, {'item_id': item['item_id']}),
                         {'status': 'not_opened', 'message': 'This message is no longer waiting.'})
        self.assertEqual(self.opened, [])

    # -- Dismiss -----------------------------------------------------------------------------------------------------

    def test_dismiss_releases_it_as_the_owner_and_resends_nothing(self):
        cid, row, _ = self.queued()
        [item] = self.waiting()
        ledger = self.store.db.execute('SELECT * FROM shared_bridge_requests').fetchall()
        with patch.object(m.subprocess, 'Popen', side_effect=AssertionError('no resend')):
            self.assertEqual(admin.dismiss_waiting(self.store, {'item_id': item['item_id']}),
                             {'status': 'dismissed', 'message': ''})
        record = life.get(self.store.db, row['request_id'])
        self.assertEqual(record['execution'], 'retired')
        self.assertEqual(record['evidence']['owner_retirement']['source'], life.DISMISS_SOURCE)
        self.assertEqual(ledger, self.store.db.execute('SELECT * FROM shared_bridge_requests').fetchall())
        result = self.store.shared.result(cid)
        self.assertEqual((result['state'], result['error']), ('unknown', life.DISMISS_MESSAGE))
        self.assertEqual(result['progress']['summary'], life.DISMISS_MESSAGE)
        self.assertEqual(self.waiting(), [])
        self.assertEqual(admin.dismiss_waiting(self.store, {'item_id': item['item_id']})['status'], 'not_dismissed')
        self.assertEqual(self.opened, [])
        self.send(self.cedar)                             # the chat is free for the next message

    def test_the_owner_routes_check_their_body(self):
        for body in ({}, {'item_id': 'x'}, {'item_id': '0' * 64, 'extra': 1}):
            for route in (admin.open_waiting, admin.dismiss_waiting):
                with self.assertRaises(p.PeerError):
                    route(self.store, body)


@unittest.skipIf(os.name == 'nt', 'POSIX private state')
class QuietMarkTests(unittest.TestCase):
    """Only Codex's outside-room fallback carries the mark, and only once the scan is ready."""

    def test_the_snapshot_marks_only_the_ready_outside_room_fallback(self):
        store = Mock(available=True, codex_available=True, worker_failed=False, lock=__import__('threading').RLock(),
                     db=MagicMock())
        store.db.execute.return_value = []
        store.mods.maintain = lambda: None
        def snapshot(scanned, desktop):
            with patch.object(server, 'AGENTS', {}), patch.dict(server.SCAN, {'ready': scanned}), \
                    patch.object(server.sys, 'platform', 'darwin'), \
                    patch.object(server.subprocess, 'run', return_value=Mock(returncode=0 if desktop else 1)):
                return server.shared_directory_snapshot(store)['__codex_transport__']
        self.assertIs(snapshot(True, True).get('outside_room'), True)
        self.assertNotIn('outside_room', snapshot(False, True))
        self.assertNotIn('outside_room', snapshot(True, False))

    def test_the_directory_keeps_the_mark_only_on_the_untouched_fallback(self):
        fixture = __import__('test_chat_directory').DirectoryTests('setUp')
        fixture.setUp()
        try:
            quiet, _ = fixture.codex_chat('Cedar')
            followed, _ = fixture.codex_chat('Atlas')
            fixture.live['__codex_transport__'] = {'capability': 'unverified', 'reason': OUTSIDE, 'outside_room': True}
            fixture.live[followed] = {'capability': 'unverified', 'reason': 'Process list unreadable.'}
            directory = fixture.directory()
            fixture.complete(directory)
            entries = {aid: directory._entries[aid] for aid in (quiet, followed)}
            self.assertIs(entries[quiet].get('outside_room'), True)
            self.assertNotIn('outside_room', entries[followed])
            self.assertNotIn('outside_room', json.dumps(directory.list_agents()))
            fixture.live['__codex_transport__'] = {'capability': 'unavailable', 'reason': 'Closed.', 'outside_room': True}
            fixture.complete(directory)
            self.assertNotIn('outside_room', directory._entries[quiet])
        finally:
            fixture.tearDown()


if __name__ == '__main__':
    unittest.main()
