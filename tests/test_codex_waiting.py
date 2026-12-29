"""An accepted Codex message without an observed start waits for the owner (0.3.1 item 4).

Motet never opens a chat by itself: it queues the message once, shows it as waiting, and opens the chat only when the
owner clicks Open (or releases it on Dismiss). Native dispatch is mocked; the Codex opener is a recorder.
"""
import copy
import http.client
import json
import os
import threading
import shutil
import sqlite3
import subprocess
import time
import unittest
import uuid
from contextlib import nullcontext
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


class WaitingProofTests(unittest.TestCase):
    def test_pruned_hold_requires_a_modern_admission_and_a_valid_unstarted_acceptance(self):
        agent = 'x:' + str(uuid.uuid4())
        admission = (agent, 999, 1000, 2)
        evidence = {'launched': True, 'progress': dict(accepted_at=1001, started_at=None, ended_at=None)}
        self.assertTrue(life.held_for_owner(admission, None, 'submitted', 'pending', evidence))
        self.assertFalse(life.held_for_owner((agent, 999, 1000, 1), None, 'submitted', 'pending', evidence))
        for changes in (dict(accepted_at=None), dict(accepted_at=999), dict(started_at=1002), dict(ended_at=1002)):
            progress = dict(evidence['progress'], **changes)
            with self.subTest(changes=changes):
                self.assertFalse(life.held_for_owner(admission, None, 'submitted', 'pending', dict(evidence, progress=progress)))

        row = dict(origin='peer', bridge_version=2, agent=agent, launched=True, state='queued')
        self.assertTrue(life.held_for_owner(admission, row, 'submitted', 'pending', evidence))
        with self.subTest(disagreement='agent'):
            other = dict(row, agent='x:' + str(uuid.uuid4()))
            self.assertFalse(life.held_for_owner(admission, other, 'submitted', 'pending', evidence))
        with self.subTest(disagreement='state'):
            self.assertFalse(life.held_for_owner(admission, row, 'uncertain', 'pending', evidence))


@unittest.skipIf(os.name == 'nt', 'POSIX private state')
class WaitingTests(unittest.TestCase):
    tearDown = shared.SharedTests.tearDown
    def target(self, name, project=None):
        target = shared.SharedTests.target(self, name, project)
        with sqlite3.connect(Path(self.sessions).parent / 'state_5.sqlite') as db:
            db.execute('CREATE TABLE IF NOT EXISTS threads '
                       '(id TEXT PRIMARY KEY, rollout_path TEXT, cwd TEXT, archived INTEGER, source TEXT)')
            db.execute('INSERT INTO threads VALUES (?,?,?,?,?)',
                       (target['native_id'], target['identity']['path'], target['project'], 0, 'vscode'))
        return target
    append = shared.SharedTests.append
    send = shared.SharedTests.send
    row = shared.SharedTests.row
    answer = shared.SharedTests.answer

    def setUp(self):
        shared.SharedTests.setUp(self)
        self.now = time.time()
        clock = patch('time.time', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.directory.status = lambda: {'complete': True}
        self.directory.resolve = self.resolve_like_the_directory
        self.store.room_quiet = QUIET
        self.opened, self.running = [], True
        self.store.codex_app_running = lambda: self.running
        self.store.codex_open = self.opened.append
        self.cedar = self.quiet_target('Cedar')

    def resolve_like_the_directory(self, ident, revision, require_reachable=True):
        # The refusal texts of chat_directory.ChatDirectory.resolve.
        target = self.directory.targets[ident]
        if target['identity_revision'] != revision:
            raise d.DirectoryError(409, 'Selected chat identity changed or is not verified; discover and select it again.')
        if require_reachable and target['capability'] != 'reachable':
            raise d.DirectoryError(409, 'Selected chat is ' + target['capability'] + ': ' + target['reason'])
        return copy.deepcopy(target)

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

    def queued(self, target=None, *, visible=True):
        cid, _ = self.admitted(target)
        launch = self.tick()
        if visible:
            self.now += life.WAIT_GRACE
        return cid, self.row(cid), launch

    def waiting(self):
        return admin.held(self.store, {})['waiting']

    def observe_start(self, row):
        self.append(row['path'], 'event_msg', {'type': 'task_started', 'turn_id': 'fictional-turn'})
        self.append(row['path'], 'response_item', {'type': 'message', 'role': 'user', 'content': [{'text': row['envelope']}]})
        self.tick().assert_not_called()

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
        self.assertEqual(str(busy), f"Busy: an earlier message (request {cid}) is waiting; the owner can dismiss it in "
                                    "Motet, or it's freed 24 hours after Codex accepted it. The new request was not accepted.")
        # When Codex runs it (after the owner opens the chat), it is tracked and answered as usual.
        self.answer(row, 'Fictional answer from Cedar.')
        self.tick()
        self.assertEqual(self.store.shared.result(cid)['reply'], 'Fictional answer from Cedar.')
        self.assertEqual(self.waiting(), [])

    def refused_after_admission(self, target=None):
        with self.assertRaises(p.PeerError) as caught:
            self.send(target or self.cedar)
        return caught.exception

    def test_admission_needs_pinned_complete_evidence_not_age_or_timestamps(self):
        other = dict(self.quiet_target('Other'), outside_room=False, reason='Other reason.')
        self.directory.targets[other['agent_id']] = other
        self.assertEqual(self.refused(other).status, 409)
        partial = self.quiet_target('Partial')
        with open(partial['identity']['path'], 'ab') as f:
            f.write(b'{"type": "event_msg"')
        self.assertEqual(str(self.refused(partial)),
                         "Motet couldn't confirm Partial is available. Nothing was sent.")
        self.directory.status = lambda: {'complete': False, 'reasons': [d._WALK_PENDING]}
        warming = self.refused(self.cedar)
        self.assertEqual((warming.status, str(warming)),
                         (409, 'Motet is still finding chats, so nothing was sent to Cedar.'))

    def test_recent_records_missing_timestamps_and_disabled_room_age_can_be_admitted(self):
        no_stamp = self.quiet_target('NoStamp', timestamp=False)
        recent = self.quiet_target('Recent', age=600)
        fresh_record = self.quiet_target('FreshRecord')
        self.append_record(fresh_record, time.time() - 60)
        old = time.time() - 3 * 3600
        os.utime(fresh_record['identity']['path'], (old, old))
        touched = self.quiet_target('Touched')
        os.utime(touched['identity']['path'], None)
        self.store.room_quiet = None
        for target in (no_stamp, recent, fresh_record, touched):
            with self.subTest(name=target['name']):
                _, row = self.admitted(target)
                self.assertIsInstance(row['codex_quiet'], dict)

    def test_wake_requires_a_fresh_app_check_even_if_snapshot_still_says_outside_room(self):
        def broken():
            raise RuntimeError('Fictional app status unavailable')
        for checker in (None, lambda: False, broken):
            with self.subTest(checker=checker):
                self.store.codex_app_running = checker
                self.assertEqual(str(self.refused()),
                                 "Motet couldn't confirm Cedar is available. Nothing was sent.")

    def test_still_finding_chats_only_while_discovery_works_and_the_same_quiet_selection_matches(self):
        generic = "Motet couldn't confirm Cedar is available. Nothing was sent."
        working = {'complete': False, 'reasons': [d._WALK_PENDING]}
        # A discovery gap that waiting won't close keeps the generic sentence.
        self.directory.status = lambda: {'complete': False, 'reasons': ['Some chat metadata could not be verified.']}
        self.assertEqual(str(self.refused()), generic)
        self.directory.status = lambda: {'complete': False, 'reasons': []}
        self.assertEqual(str(self.refused()), generic)
        self.directory.status = lambda: {'complete': False, 'reasons': [d._WALK_PENDING, 'Some chat metadata could not be verified.']}
        self.assertEqual(str(self.refused()), generic)           # a gap during active discovery: still generic
        # A status that can't be read keeps the generic sentence (one read serves both decisions).
        self.directory.status = lambda: (_ for _ in ()).throw(RuntimeError('fictional status failure'))
        refusal = self.refused()
        self.assertEqual((refusal.status, str(refusal)), (409, generic))
        self.directory.status = lambda: working
        # A stale selection (for example, a replaced log) keeps "List agents again", even while discovery works.
        strict = self.resolve_like_the_directory
        def changed(ident, revision, require_reachable=True):
            raise d.DirectoryError(409, 'Selected chat identity changed or is not verified; discover and select it again.')
        self.directory.resolve = changed
        self.assertEqual(str(self.refused()), 'The selected chat is unavailable or changed. List agents again.')
        self.directory.resolve = strict
        # A name that can't be sent as text is left out.
        odd = dict(self.quiet_target('Odd'), name='Odd\ud800')
        self.directory.targets[odd['agent_id']] = odd
        self.assertEqual(str(self.refused(odd)), 'Motet is still finding chats, so nothing was sent to the selected chat.')
        # The worker's re-check after admission keeps the generic sentence: the request is already stored.
        with self.assertRaises(p.PeerError) as caught:
            self.store.shared._resolve(self.cedar['agent_id'], self.cedar['identity_revision'], quiet=True)
        self.assertEqual(str(caught.exception), generic)

    def test_the_fresh_lookup_before_reservation_also_names_discovery_in_progress(self):
        # The first admission lookup proves the chat quiet; discovery then restarts before the fresh lookup.
        bridge = self.store.shared
        original, calls = bridge._resolve, []
        def resolve(*args, **kwargs):
            calls.append(kwargs.get('admission'))
            if len(calls) == 2:
                self.directory.status = lambda: {'complete': False, 'reasons': [d._WALK_PENDING]}
            return original(*args, **kwargs)
        with patch.object(bridge, '_resolve', side_effect=resolve):
            refusal = self.refused()
        self.assertEqual(calls, [True, True])
        self.assertEqual((refusal.status, str(refusal)), (409, 'Motet is still finding chats, so nothing was sent to Cedar.'))

    def test_dispatch_allows_a_recent_heartbeat_without_a_stopped_turn(self):
        cid, _ = self.admitted()
        self.append_record(self.cedar, time.time() - 30)
        launch = self.tick()
        launch.assert_called_once()
        self.assertEqual(self.row(cid)['state'], 'queued')
        self.assertIsInstance(self.row(cid)['codex_quiet'], dict)
        self.assertEqual(self.opened, [])

    def append_record(self, target, when):
        path = target['identity']['path']
        with open(path, 'ab') as f:
            f.write(json.dumps({'timestamp': stamp(when), 'type': 'event_msg', 'payload': {'type': 'token_count'}}).encode() + b'\n')

    def test_recent_chat_shows_waiting_and_sender_wording_at_the_grace_boundary(self):
        cid, row, launch = self.queued(self.a, visible=False)
        launch.assert_called_once()
        self.assertNotIn('codex_quiet', row)
        self.assertEqual(row['state'], 'queued')
        self.now += 59
        self.assertEqual(self.waiting(), [])
        self.assertNotIn('accepted the message', self.store.shared.result(cid)['progress']['summary'])
        self.now += 1
        waiting = self.waiting()
        self.assertEqual(len(waiting), 1)
        [item] = waiting
        self.assertEqual((item['name'], item['can_open']), (self.a['name'], True))
        self.assertEqual(self.store.shared.result(cid)['progress']['summary'],
                         f"Codex accepted the message for {self.a['name']}. Motet hasn't seen it start.")
        self.observe_start(row)
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.store.shared.result(cid)['progress']['phase'], 'started')
        selection = {'item_id': item['item_id']}
        self.assertEqual(admin.open_waiting(self.store, selection)['status'], 'not_opened')
        self.assertEqual(admin.dismiss_waiting(self.store, selection)['status'], 'not_dismissed')

    def test_start_inside_the_grace_never_shows_a_waiting_line(self):
        cid, row, _ = self.queued(self.a, visible=False)
        self.now += 59
        self.assertEqual(self.waiting(), [])
        self.observe_start(row)
        self.now += 1
        self.assertEqual(self.waiting(), [])
        self.assertEqual(self.store.shared.result(cid)['progress']['phase'], 'started')
        record = life.get(self.store.db, row['request_id'])
        box = self.release_at(life.release_due(record['evidence']))
        self.assertEqual([item['waited'] for item in box['released']], [False])

    def test_recent_chat_busy_and_settings_inside_the_grace(self):
        accepted = self.now
        cid, row, _ = self.queued(self.a, visible=False)
        expected = f'An earlier message (request {cid}) is still pending. The new request was not accepted.'
        self.now += 10
        self.assertEqual(str(self.refused_after_admission(self.a)), expected)

        # Lose the exact rollout after acceptance, before observing a start.
        shutil.copy2(row['path'], row['path'] + '.copy')
        os.replace(row['path'] + '.copy', row['path'])
        self.tick().assert_not_called()
        self.a['identity']['inode'] = os.stat(row['path']).st_ino
        self.assertEqual(life.get(self.store.db, row['request_id'])['execution'], 'uncertain')
        self.assertEqual(str(self.refused_after_admission(self.a)), expected)
        box = admin.held(self.store, {})
        self.assertEqual(box['waiting'], [])
        [hold] = box['items']
        self.assertIsNone(hold['release_at'])
        self.assertFalse(admin.release_eligible(self.store, row['request_id']))

        self.now = accepted + 60
        [item] = self.waiting()
        self.assertFalse(item['can_open'])
        self.assertIn('the owner can dismiss it in Motet', str(self.refused_after_admission(self.a)))

    def test_legacy_sender_gets_waiting_refusal_without_a_shared_request_id(self):
        self.queued(self.a)
        sender = self.target('Fictional legacy sender')
        with self.store.db:
            source = p.enroll(self.store.db, sender['name'], 'codex', sender['native_id'], sender['project'], sender['identity'])
            target = p.enroll(self.store.db, self.a['name'], 'codex', self.a['native_id'], self.a['project'], self.a['identity'])
        principal = p.principal(self.store.db, source['endpoint_id'])
        with self.assertRaises(p.PeerError) as error:
            self.store.peers.send(principal, target['endpoint_id'], 'Fictional follow-up.', str(uuid.uuid4()))
        self.assertEqual(error.exception.status, 429)
        self.assertEqual(str(error.exception), "Busy: an earlier message is waiting; the owner can dismiss it in Motet, "
                         "or it's freed 24 hours after Codex accepted it. The new request was not accepted.")

    def test_open_and_dismiss_cannot_act_during_the_grace(self):
        cid, row, _ = self.queued(self.a, visible=False)
        self.now += 59
        tid = row['request_id']
        selection = {'item_id': admin._held_id(10, tid, tid)}
        self.assertEqual(admin.open_waiting(self.store, selection)['status'], 'not_opened')
        self.assertEqual(admin.dismiss_waiting(self.store, selection)['status'], 'not_dismissed')
        self.assertEqual(self.opened, [])
        self.assertEqual(self.row(cid)['state'], 'queued')
        self.now += 1
        [item] = self.waiting()
        self.assertEqual(item['item_id'], selection['item_id'])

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
        self.queued(self.a)
        self.store.close()
        self.store = m.MessagingStore(self.state, self.sessions)
        self.store.available = True
        self.store.shared.directory = self.directory
        self.assertEqual([item['name'] for item in self.waiting()], [self.a['name']])

    def test_only_the_exact_outside_room_refusal_is_looked_at_again(self):
        strict = self.resolve_like_the_directory
        def changed(ident, revision, require_reachable=True):
            if require_reachable:      # any other refusal, even if a second look would show the quiet mark
                raise d.DirectoryError(409, 'Selected chat identity changed or is not verified; discover and select it again.')
            return strict(ident, revision, require_reachable)
        self.directory.resolve = changed
        refusal = self.refused()
        self.assertEqual((refusal.status, str(refusal)), (409, 'The selected chat is unavailable or changed. List agents again.'))
        self.directory.resolve = strict
        not_quiet = dict(self.quiet_target('Elsewhere'), outside_room=False)
        self.directory.targets[not_quiet['agent_id']] = not_quiet
        self.assertEqual(str(self.refused(not_quiet)), 'The selected chat is unavailable or changed. List agents again.')

    def test_an_archived_or_replaced_log_keeps_the_message_the_owners_to_dismiss(self):
        cid, row, _ = self.queued()
        copy_path = row['path'] + '.copy'
        shutil.copy2(row['path'], copy_path)
        os.replace(copy_path, row['path'])                  # the log replaced after Codex accepted the message
        self.tick()
        self.cedar['identity']['inode'] = os.stat(row['path']).st_ino   # as discovery sees it after a rescan
        self.assertEqual(self.row(cid)['state'], 'unknown')
        record = life.get(self.store.db, row['request_id'])
        self.assertEqual(record['execution'], 'uncertain')
        [item] = self.waiting()
        self.assertEqual((item['name'], item['can_open']), ('Cedar', False))
        self.assertEqual(self.store.shared.result(cid)['progress']['summary'],
                         "Codex accepted the message for Cedar. Motet hasn't seen it start.")
        self.assertEqual(self.open()['message'], "Motet lost track of Cedar's log, so it can't open it. You can dismiss the message.")
        self.assertEqual(self.opened, [])
        later = life.release_due(record['evidence']) + 3600
        self.store._release_scanned_at = 0
        with patch.object(life, 'time', wraps=time) as clock:
            clock.time.return_value = later
            self.assertEqual(admin.release_overdue(self.store, now=later), [])
        busy = self.refused_after_admission()
        self.assertEqual(busy.status, 429)
        self.assertEqual(str(busy), f"Busy: an earlier message (request {cid}) is waiting; the owner can dismiss it in "
                                    "Motet, or it's freed 24 hours after Codex accepted it. The new request was not accepted.")
        self.assertLessEqual(len(str(busy)), 200)
        self.assertEqual(admin.dismiss_waiting(self.store, {'item_id': item['item_id']})['status'], 'dismissed')
        self.assertEqual(self.store.shared.result(cid)['error'], life.DISMISS_MESSAGE)
        self.assertEqual(self.waiting(), [])

    def test_every_waiting_message_is_listed_a_page_at_a_time_and_stays_actionable(self):
        chats = [self.cedar] + [self.target('Reachable %02d' % n) for n in range(1, 33)]
        start = time.time()
        for batch in range(0, len(chats), 4):          # four open deliveries per 15 minutes at most
            with patch('time.time', return_value=start + batch // 4 * 960):
                for chat in chats[batch:batch + 4]:
                    self.send(chat)
                self.tick()
        self.now = start + 8 * 960 + 59
        before = admin.held(self.store, {})
        self.assertEqual((len(before['waiting']), before['waiting_next_cursor']), (32, None))
        cursor = f'{start + 7 * 960!r}:ffffffff-ffff-4fff-afff-ffffffffffff'
        self.assertEqual(admin.waiting(self.store, {'cursor': cursor})['waiting'], [])
        self.now += 1
        first = admin.held(self.store, {})
        self.assertEqual(len(first['waiting']), 32)
        self.assertIsInstance(first['waiting_next_cursor'], str)
        more = admin.waiting(self.store, {'cursor': first['waiting_next_cursor']})
        self.assertEqual((len(more['waiting']), more['next_cursor']), (1, None))
        listed = [item['name'] for item in first['waiting'] + more['waiting']]
        self.assertEqual(sorted(listed), sorted(chat['name'] for chat in chats))
        with self.serve() as post:
            self.assertEqual(post('waiting', {'cursor': first['waiting_next_cursor']}, key='wrong')[0], 403)
            status, page = post('waiting', {'cursor': first['waiting_next_cursor']})
            self.assertEqual((status, page), (200, more))
        last = more['waiting'][0]
        self.assertEqual(admin.open_waiting(self.store, {'item_id': last['item_id']})['status'], 'opened')
        self.assertEqual(admin.dismiss_waiting(self.store, {'item_id': last['item_id']})['status'], 'dismissed')
        for cursor in ('', 'x', '1:not-a-uuid', '99999999999999:' + str(uuid.uuid4())):
            with self.assertRaises(p.PeerError):
                admin.waiting(self.store, {'cursor': cursor})

    # -- no automatic release ---------------------------------------------------------------------------------------

    def test_a_waiting_reachable_message_skips_the_30_minute_release(self):
        cid, row, _ = self.queued(self.a)
        due = life.release_due(life.get(self.store.db, row['request_id'])['evidence'])
        self.assertIsNotNone(due)
        later = due + 3600
        self.store._release_scanned_at = 0
        with patch.object(life, 'time', wraps=time) as clock:
            clock.time.return_value = later
            self.assertEqual(admin.release_overdue(self.store, now=later), [])
        self.assertEqual(life.get(self.store.db, row['request_id'])['execution'], 'submitted')
        self.assertEqual(len(self.waiting()), 1)

    def test_after_24_hours_it_is_freed_by_the_release_and_the_box_says_so(self):
        # The owner's decision (3 Dec, "Free after 24 hours"): no click for a day, and item 1's release frees it.
        cid, row, _ = self.queued()
        record = life.get(self.store.db, row['request_id'])
        self.assertNotIn('codex_quiet', record['evidence'])
        later = record['created'] + 86400 + 120
        self.store._release_scanned_at = 0
        with patch('time.time', return_value=later):
            self.tick()
            record = life.get(self.store.db, row['request_id'])
            self.assertEqual(record['execution'], 'retired')
            self.assertIsInstance(record['evidence']['automatic_release'], dict)
            box = admin.held(self.store, {})
        self.assertEqual(box['waiting'], [])
        [line] = box['released']
        self.assertEqual((line['name'], line['waited']), ('Cedar', True))
        self.assertEqual(self.store.shared.result(cid)['progress']['summary'], life.AUTO_RELEASE_MESSAGE)
        self.assertEqual(self.opened, [])

    def release_at(self, when):
        self.store._release_scanned_at = 0
        with patch('time.time', return_value=when):
            self.tick()
            return admin.held(self.store, {})

    def accepted_late(self):
        # Sent now, accepted ten minutes later: the day is counted from the acceptance, not the admission.
        sent = time.time()
        with patch('time.time', return_value=sent):
            cid, row = self.admitted(self.a)
        with patch('time.time', return_value=sent + 600):
            self.tick()
        record = life.get(self.store.db, row['request_id'])
        accepted = record['evidence']['progress']['accepted_at']
        self.assertAlmostEqual(accepted, sent + 600, delta=5)
        return cid, row, accepted

    def assert_freed_a_day_after_acceptance(self, cid, row, accepted):
        box = self.release_at(accepted + 86400 - 1)        # its payload is already pruned by now
        self.assertIsNone(self.store.db.execute('SELECT 1 FROM requests WHERE id=?', (row['request_id'],)).fetchone())
        self.assertEqual(life.get(self.store.db, row['request_id'])['execution'], 'submitted')
        [item] = box['waiting']                                # still listed, with Dismiss only
        self.assertEqual((item['name'], item['can_open']), (self.a['name'], False))
        box = self.release_at(accepted + 86400)
        record = life.get(self.store.db, row['request_id'])
        self.assertEqual(record['execution'], 'retired')
        self.assertEqual(record['evidence']['automatic_release']['reason'], life.WAIT_RELEASE_REASON)
        self.assertEqual([(line['name'], line['waited']) for line in box['released']], [(self.a['name'], True)])
        self.assertEqual(box['waiting'], [])

    def test_the_day_is_counted_from_codex_accepting_it(self):
        self.assert_freed_a_day_after_acceptance(*self.accepted_late())

    def test_an_open_that_started_nothing_keeps_it_held_for_the_day(self):
        cid, row, accepted = self.accepted_late()
        with patch('time.time', return_value=accepted + 60):
            self.assertEqual(self.open()['status'], 'opened')
        self.assert_freed_a_day_after_acceptance(cid, row, accepted)

    def test_a_queue_timeout_is_released_at_30_minutes_with_the_ordinary_line(self):
        cid, row = self.admitted(self.a)
        self.tick(subprocess.TimeoutExpired('codex', 10))
        due = life.release_due(life.get(self.store.db, row['request_id'])['evidence'])
        self.assertEqual(self.release_at(due - 1)['released'], [])
        box = self.release_at(due)
        self.assertEqual([(line['name'], line['waited']) for line in box['released']], [(self.a['name'], False)])
        record = life.get(self.store.db, row['request_id'])
        self.assertEqual(record['evidence']['automatic_release']['reason'], life.AUTO_RELEASE_REASON)
        self.assertEqual(box['waiting'], [])

    # -- Open --------------------------------------------------------------------------------------------------------

    def open(self):
        [item] = self.waiting()
        return admin.open_waiting(self.store, {'item_id': item['item_id']})

    def test_open_opens_the_exact_chat_once_and_sends_nothing(self):
        cid, row, _ = self.queued(self.a)
        with patch.object(m.subprocess, 'Popen', side_effect=AssertionError('no second queue')):
            self.assertEqual(self.open(), {'status': 'opened', 'message': ''})
        self.assertEqual(self.opened, ['codex://threads/' + self.a['native_id']])
        events = self.store.db.execute("SELECT kind FROM peer_execution_events WHERE request_id=?",
                                       (row['request_id'],)).fetchall()
        self.assertIn(('owner_opened',), events)
        self.assertEqual(life.get(self.store.db, row['request_id'])['execution'], 'submitted')

    def test_open_refuses_when_a_different_turn_has_started(self):
        _, row, _ = self.queued()
        self.append(row['path'], 'event_msg', {'type': 'task_started', 'turn_id': 'fictional-new-turn'})
        self.append(row['path'], 'response_item', {'type': 'message', 'role': 'user',
                                                  'content': [{'text': 'Fictional unrelated request.\n' + row['envelope']}]})
        result = self.open()
        self.assertEqual(result, {'status': 'not_opened', 'message': "Cedar is busy right now, so it wasn't opened."})
        self.assertEqual(self.opened, [])

    def test_open_refuses_when_the_waiting_request_has_started(self):
        cid, row, _ = self.queued()
        self.append(row['path'], 'event_msg', {'type': 'task_started', 'turn_id': 'fictional-waiting-turn'})
        self.append(row['path'], 'response_item', {'type': 'message', 'role': 'user',
                                                  'content': [{'text': row['envelope'] + '\n'}]})
        result = self.open()
        self.assertEqual(result, {'status': 'not_opened', 'message': "Cedar has already started on it, so it wasn't opened."})
        self.assertEqual(self.opened, [])
        self.assertEqual(self.row(cid), row)

    def test_open_refuses_a_partial_record(self):
        _, row, _ = self.queued()
        with open(row['path'], 'ab') as f:
            f.write(b'{"type": "event_msg"')
        self.assertEqual(self.open()['message'], "Motet can't check Cedar's log right now, so it wasn't opened.")
        self.assertEqual(self.opened, [])

    def test_open_needs_a_complete_read_to_the_end_of_the_log(self):
        _, row, _ = self.queued()
        with open(row['path'], 'ab') as f:
            f.write(b'{"type": "event_msg", "payload": {"type": "token_count"}}\n{"type": "event_msg"')
        self.assertEqual(self.open()['message'], "Motet can't check Cedar's log right now, so it wasn't opened.")
        self.assertEqual(self.opened, [])

    def test_a_short_read_never_permits_open(self):
        _, row, _ = self.queued()
        self.append(row['path'], 'event_msg', {'type': 'token_count'})
        real = admin._pinned_log
        def short(store, current):
            pinned = real(store, current)
            if pinned is None:
                return None
            source, st = pinned
            class Short:
                def __enter__(self): return self
                def __exit__(self, *a): source.close()
                def seek(self, n): source.seek(n)
                def read(self, n): return b''
                def close(self): source.close()
            return Short(), st
        with patch.object(admin, '_pinned_log', side_effect=short):
            self.assertEqual(self.open()['message'], "Motet can't check Cedar's log right now, so it wasn't opened.")
        self.assertEqual(self.opened, [])

    def test_the_log_is_read_again_right_before_the_open(self):
        for write, said in ((b'{"type": "event_msg", "payload": {"type": "task_started"}}\n',
                             "Cedar is busy right now, so it wasn't opened."),
                            (b'{"type": "event_msg"', "Motet can't check Cedar's log right now, so it wasn't opened.")):
            with self.subTest(said):
                self.tearDown(); self.setUp()
                _, row, _ = self.queued()
                real, calls = admin._caught_up, []
                def written_after_the_first_check(store, current, name):
                    result = real(store, current, name)
                    calls.append(result)
                    if len(calls) == 1:
                        with open(current['path'], 'ab') as f:
                            f.write(write)
                    return result
                with patch.object(admin, '_caught_up', side_effect=written_after_the_first_check):
                    self.assertEqual(self.open()['message'], said)
                self.assertEqual((len(calls), calls[0]), (2, None))
                self.assertEqual(self.opened, [])

    def test_a_log_moved_away_keeps_the_notice_and_open_refuses(self):
        _, row, _ = self.queued()
        archived = os.path.join(self.root, 'archived_sessions')
        os.makedirs(archived)
        shutil.move(row['path'], archived)
        self.tick()
        [item] = self.waiting()
        self.assertEqual(self.open()['message'], "Cedar changed or was archived, so it wasn't opened.")
        self.assertEqual(admin.dismiss_waiting(self.store, {'item_id': item['item_id']})['status'], 'dismissed')
        self.assertEqual(self.opened, [])

    def test_a_change_during_the_running_check_is_seen_before_the_open(self):
        _, row, _ = self.queued()
        def running_then_written():
            self.append(row['path'], 'event_msg', {'type': 'task_started', 'turn_id': 'fictional-late-turn'})
            return True
        self.store.codex_app_running = running_then_written
        self.assertEqual(self.open()['message'], "Cedar is busy right now, so it wasn't opened.")
        self.assertEqual(self.opened, [])

    def test_a_failed_open_records_no_open(self):
        _, row, _ = self.queued()
        def broken(url):
            raise OSError('no app opens that link')
        self.store.codex_open = broken
        self.assertEqual(self.open(), {'status': 'not_opened', 'message': "Motet couldn't open Cedar in Codex."})
        events = self.store.db.execute('SELECT kind FROM peer_execution_events WHERE request_id=?',
                                       (row['request_id'],)).fetchall()
        self.assertNotIn(('owner_opened',), events)
        self.assertEqual(len(self.waiting()), 1)                  # still waiting, still the owner's

    def test_open_refuses_a_replaced_or_archived_rollout(self):
        _, row, _ = self.queued()
        copy = row['path'] + '.copy'
        shutil.copy2(row['path'], copy)
        os.replace(copy, row['path'])                    # same name, another file
        self.assertEqual(self.open()['message'], "Cedar changed or was archived, so it wasn't opened.")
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
        cid, row, _ = self.queued(self.a)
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
        self.send(self.a)                                 # the chat is free for the next message

    def serve(self):
        test = self
        class Serving:
            def __enter__(self):
                self.old = server.MESSAGING, server.KEY, server.PORT
                server.MESSAGING, server.KEY = test.store, 'fictional-owner-key'
                self.httpd = server.Server(('127.0.0.1', 0), server.H)
                server.PORT = self.httpd.server_port
                self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True); self.thread.start()
                port = self.httpd.server_port
                def post(route, body, key='fictional-owner-key'):
                    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                    conn.request('POST', '/bridge-admin/v1/' + route, json.dumps(body),
                                 {'X-Live-Room-Key': key, 'Content-Type': 'application/json'})
                    response = conn.getresponse(); value = json.loads(response.read()); status = response.status
                    conn.close()
                    return status, value
                return post
            def __exit__(self, *exc):
                self.httpd.shutdown(); self.httpd.server_close(); self.thread.join()
                server.MESSAGING, server.KEY, server.PORT = self.old
        return Serving()

    def test_the_registered_routes_need_the_owner_and_do_the_work(self):
        cid, row, _ = self.queued()
        old = server.MESSAGING, server.KEY, server.PORT
        server.MESSAGING, server.KEY = self.store, 'fictional-owner-key'
        httpd = server.Server(('127.0.0.1', 0), server.H)
        server.PORT = httpd.server_port
        thread = threading.Thread(target=httpd.serve_forever, daemon=True); thread.start()
        def post(route, body, key='fictional-owner-key'):
            conn = http.client.HTTPConnection('127.0.0.1', httpd.server_port, timeout=5)
            conn.request('POST', '/bridge-admin/v1/' + route, json.dumps(body),
                         {'X-Live-Room-Key': key, 'Content-Type': 'application/json'})
            response = conn.getresponse(); value = json.loads(response.read()); status = response.status; conn.close()
            return status, value
        try:
            status, held = post('held', {})
            self.assertEqual(status, 200)
            [item] = held['waiting']
            self.assertEqual(post('open-waiting', {'item_id': item['item_id']}, key='wrong')[0], 403)
            self.assertEqual(post('dismiss-waiting', {'item_id': item['item_id']}, key='wrong')[0], 403)
            self.assertEqual(self.opened, [])
            self.assertEqual(post('open-waiting', {'item_id': item['item_id']}), (200, {'status': 'opened', 'message': ''}))
            self.assertEqual(self.opened, ['codex://threads/' + self.cedar['native_id']])
            self.assertEqual(post('waiting', {'cursor': None})[0], 400)
            self.assertEqual(post('dismiss-waiting', {'item_id': item['item_id']}), (200, {'status': 'dismissed', 'message': ''}))
            self.assertEqual(life.get(self.store.db, row['request_id'])['execution'], 'retired')
        finally:
            httpd.shutdown(); httpd.server_close(); thread.join()
            server.MESSAGING, server.KEY, server.PORT = old

    def test_the_owner_routes_check_their_body(self):
        for body in ({}, {'item_id': 'x'}, {'item_id': '0' * 64, 'extra': 1}):
            for route in (admin.open_waiting, admin.dismiss_waiting):
                with self.assertRaises(p.PeerError):
                    route(self.store, body)


@unittest.skipIf(os.name == 'nt', 'POSIX private state')
class StartupWiringTests(unittest.TestCase):
    def test_start_up_gives_the_store_the_quiet_window_the_running_check_and_the_opener(self):
        import tempfile
        with tempfile.TemporaryDirectory() as home:
            home = os.path.realpath(home)
            os.chmod(home, 0o700)
            with patch.object(server, 'HOME', home), patch.object(server, 'CLAUDE_MANAGED', None), \
                    patch.object(server, 'ATTACHMENTS', None), \
                    patch.object(m.MessagingStore, 'start', lambda store: None):    # no worker, no Codex probe
                store, why = server.start_messaging()
            try:
                self.assertIsNone(why)
                self.assertEqual(store.room_quiet, server.ROOM_QUIET)
                self.assertIs(store.codex_app_running, server.codex_desktop_running)
                self.assertIs(store.codex_open, server.launch)
            finally:
                store.close()


@unittest.skipIf(os.name == 'nt', 'POSIX private state')
class QuietMarkTests(unittest.TestCase):
    """Only Codex's outside-room fallback carries the mark, and only once the scan is ready."""

    def test_soft_links_keep_real_codex_readiness_and_stale_process_refusals(self):
        store = Mock(available=True, codex_available=True, worker_failed=False,
                     lock=threading.RLock(), db=MagicMock(),
                     _worker_delivery_scope=nullcontext, _worker_maintenance_scope=nullcontext)
        store.db.execute.return_value = []
        agent = 'x:' + str(uuid.uuid4()); parent = 'x:' + str(uuid.uuid4())
        for relation, allowed in (({}, True), ({'parent': parent, 'soft': True}, True),
                ({'parent': parent, 'soft': False}, False), ({'parent': parent}, False),
                ({'parent': parent, 'soft': True, 'sub': True}, False),
                ({'parent': parent, 'soft': True, 'observed': True}, False),
                ({'parent': parent, 'how': 'reported'}, True)):
            for stale in (False, True):
                row = dict(runtime='Codex', stale=stale, **relation)
                with self.subTest(relation=relation, stale=stale), patch.object(server, 'AGENTS', {agent: row}), \
                        patch.object(server, 'codex_desktop_running', return_value=True):
                    result = server.shared_directory_snapshot(store)
                if allowed:
                    self.assertEqual(result[agent]['capability'], 'unverified' if stale else 'reachable')
                    self.assertEqual(result[agent]['reason'], server.CODEX_PROCESS_UNREADABLE if stale else '')
                else:
                    self.assertNotIn(agent, result)

    def test_the_snapshot_marks_only_the_ready_outside_room_fallback(self):
        store = Mock(available=True, codex_available=True, worker_failed=False, lock=__import__('threading').RLock(),
                     db=MagicMock(), _worker_delivery_scope=nullcontext, _worker_maintenance_scope=nullcontext)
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
