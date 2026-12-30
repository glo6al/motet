#!/usr/bin/env python3
"""Fictional native records and scoped helper claims; no provider programs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime
import http.client
import json
import os
import sqlite3
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
import antigravity_messages
import antigravity_messages_install
import officer_messaging
import peer_bridge
import peer_admin
import server
from loopback_http_fixture import LoopbackHTTPServer
import test_antigravity_directory as fixtures
from duplum.host import RequestStorageError


class AntigravityMessagesTests(unittest.TestCase):
    def setUp(self):
        self.f = fixtures.AntigravityDirectoryTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.now = datetime.fromisoformat('2026-12-09T19:03:18+00:00').timestamp()
        clock = patch('time.time', side_effect=lambda: self.now)
        clock.start(); self.addCleanup(clock.stop)
        self.store = officer_messaging.MessagingStore(str(self.f.home / 'state'), str(self.f.home / 'sessions'))
        self.addCleanup(self.store.close)
        self.store.shared.directory = self.f.directory
        self.service = antigravity_messages.Messages(self.store.bridge_host, self.f.home)
        self.assertIs(self.service.store, self.store.bridge_host)
        self.store.antigravity = self.service
        self.read_configuration = antigravity_messages_install.configuration
        config = patch.object(antigravity_messages_install, 'configuration', return_value={'key': 'a' * 64})
        config.start(); self.addCleanup(config.stop)
        self.service.authenticate('a' * 64)
        self.target = self.f.target()
        self.agents = {self.target['agent_id']: dict(runtime='Antigravity', name='Orbit', cwd=str(self.f.project))}
        self.age_log()

    def age_log(self):
        os.utime(self.f.path, (self.now - 20, self.now - 20))

    @unittest.skipIf(os.name == 'nt', 'Windows simulation runs on POSIX; other tests use real Windows storage')
    def test_status_from_another_thread_uses_no_private_storage_under_windows_simulation(self):
        from windows_simulation import simulated_windows
        with antigravity_messages_install._folder(self.f.home, ('.live-room', 'antigravity-messages'), True) as folder:
            raw = json.dumps({'version': 1, 'port': 19001, 'key': 'a' * 64}).encode()
            antigravity_messages_install._write(folder, 'connection.json', raw, None)
        with simulated_windows() as calls, patch.object(antigravity_messages_install, 'configuration', self.read_configuration):
            self.service.configuration()
            self.service.authenticate('a' * 64)
            calls.clear()
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(self.service.status).result(timeout=5), {'installed': True, 'ready': True})
                with patch.object(antigravity_messages.time, 'monotonic', return_value=self.service.seen + 31):
                    self.assertEqual(pool.submit(self.service.status).result(timeout=5), {'installed': True, 'ready': False})
                self.assertEqual(calls, [], 'status never enters private storage on the background thread')
                with antigravity_messages_install._folder(self.f.home, ('.live-room', 'antigravity-messages')) as folder:
                    antigravity_messages_install._remove(folder, 'connection.json', raw)
                self.assertIsNone(self.service.configuration())
                calls.clear()
                self.assertEqual(pool.submit(self.service.status).result(timeout=5), {'installed': False, 'ready': False})
                self.assertEqual(calls, [])

    def queue(self, question='Report the fictional parser result.'):
        request_id = str(uuid.uuid4())
        self.store.owner_action('queue', self.target['agent_id'], question, request_id, self.agents,
            author='owner', directory_revision=self.target['identity_revision'])
        return request_id

    def row(self, request_id):
        return next(row for row in self.store._rows() if row['request_id'] == request_id)

    def claim(self, request_id):
        claim = self.service.poll()
        self.assertIsNotNone(claim)
        self.assertEqual(claim['request_id'], request_id)
        self.assertEqual(claim['chat_id'], self.f.native_id)
        self.assertEqual(claim['envelope'], self.row(request_id)['envelope'])
        self.service.report(request_id, claim['token'], 'accepted')
        return claim

    def append(self, index, kind, content, source='MODEL', **extra):
        step = dict(step_index=index, source=source, type=kind, status='DONE',
                    created_at='2026-12-09T19:03:18Z', content=content, **extra)
        with self.f.path.open('a', encoding='utf-8') as output:
            output.write(json.dumps(step) + '\n')
        self.age_log()

    def bound(self, claim, index=1):
        wrapper = ('The following is a <SYSTEM_MESSAGE> not actually sent by the user.\n\n'
                   '<SYSTEM_MESSAGE>\n[Message] timestamp=2026-12-09T19:03:18Z sender=system '
                   'priority=MESSAGE_PRIORITY_HIGH content=' + claim['envelope'] + '\n</SYSTEM_MESSAGE>')
        self.append(index, 'SYSTEM_MESSAGE', wrapper, 'SYSTEM')

    def answer(self, request_id, text='The fictional parser passed.'):
        self.append(2, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + request_id + '\n' + text)

    @contextmanager
    def http_fixture(self):
        class Handler(server.H):
            def log_message(self, *_):
                pass
        listener = LoopbackHTTPServer(('127.0.0.1', 0), Handler)
        port = listener.server_port
        with patch.multiple(server, HOME=str(self.f.home), KEY='fictional-owner-key', PORT=port,
                            MESSAGING=self.store), patch.object(antigravity_messages_install, 'install') as install:
            thread = threading.Thread(target=listener.serve_forever, daemon=True)
            thread.start()
            try:
                yield port, install
            finally:
                listener.shutdown(); listener.server_close(); thread.join(5)
                self.assertFalse(thread.is_alive())

    def http(self, port, path, *, method='POST', headers=(), body=None, host=None):
        raw = json.dumps({} if body is None else body).encode() if method == 'POST' else b''
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            connection.putrequest(method, path, skip_host=True)
            connection.putheader('Host', host or '127.0.0.1:' + str(port))
            for name, value in headers:
                connection.putheader(name, value)
            connection.putheader('Content-Length', str(len(raw)))
            connection.putheader('Content-Type', 'application/json')
            connection.endheaders(raw)
            response = connection.getresponse()
            result = response.read()
            try:
                result = json.loads(result)
            except ValueError:
                result = result.decode()
            return response.status, result
        finally:
            connection.close()

    def test_competing_sqlite_writer_is_retryable_for_worker_and_helper(self):
        request_id = self.queue(); claim = self.claim(request_id)
        self.bound(claim); self.answer(request_id)
        lock = sqlite3.connect(Path(self.store.state_dir) / 'officer-messages.sqlite3')
        try:
            lock.execute('BEGIN IMMEDIATE')
            self.store.tick()
            self.assertFalse(self.store.worker_failed)
            self.assertEqual(self.row(request_id)['state'], 'queued')
            with self.http_fixture() as (port, _):
                status, _ = self.http(port, '/antigravity-messages/poll',
                    headers=(('Authorization', 'Bearer ' + 'a' * 64),))
                self.assertEqual(status, 503)
        finally:
            lock.rollback(); lock.close()
        self.store.tick()
        self.assertFalse(self.store.worker_failed)
        self.assertEqual(self.row(request_id)['state'], 'answered')

    def test_malformed_native_steps_are_withheld_without_stopping_the_worker(self):
        for malformed in ('array', 'timestamp'):
            with self.subTest(malformed=malformed):
                request_id = self.queue(question='Fictional malformed ' + malformed); claim = self.claim(request_id)
                if malformed == 'array':
                    with self.f.path.open('a') as output:
                        output.write('[]\n')
                else:
                    self.bound(claim)
                    rows = self.f.path.read_text().splitlines()
                    record = json.loads(rows[-1]); record['created_at'] = None
                    rows[-1] = json.dumps(record)
                    self.f.path.write_text('\n'.join(rows) + '\n')
                self.age_log(); self.service.tick()
                row = self.row(request_id)
                self.assertEqual(row['reply'], '')
                self.assertEqual(row['capture_disposition'], 'withheld')
                self.assertIn('requires recovery', row['error'])
                self.assertFalse(self.store.worker_failed)

    def test_native_project_change_after_claim_withholds_an_otherwise_matching_answer(self):
        request_id = self.queue(); claim = self.claim(request_id)
        self.bound(claim); self.answer(request_id)
        self.f.change('project_id', str(uuid.uuid4()))
        self.service.tick()
        row = self.row(request_id)
        self.assertEqual(row['reply'], '')
        self.assertEqual(row['capture_disposition'], 'withheld')
        self.assertIn('identity changed', row['error'])

    def test_long_capture_makes_bounded_progress_and_ignores_tool_only_steps(self):
        request_id = self.queue(); claim = self.claim(request_id); self.bound(claim)
        for index in range(2, 65):
            self.append(index, 'GENERIC', 'Fictional tool output. ' * 2000)
        self.append(65, 'PLANNER_RESPONSE', None, tool_calls=[])
        self.append(66, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + request_id + '\nThe complete fictional result.')
        self.service.tick()
        self.assertNotEqual(self.row(request_id)['state'], 'answered')
        self.assertGreater(self.row(request_id)['cursor'], 0)
        for _ in range(4):
            self.service.tick()
        self.assertEqual(self.row(request_id)['reply'], 'The complete fictional result.')
        self.assertEqual(self.row(request_id)['state'], 'answered')

    def test_raw_owner_refusals_are_structured_without_a_bridge(self):
        self.store.shared.directory = None
        for cause in ('offline', 'missing'):
            with self.subTest(cause=cause):
                if cause == 'offline':
                    self.service.key = None
                else:
                    self.service.authenticate('a' * 64)
                    self.f.path.unlink()
                with self.assertRaises(officer_messaging.MessageNotSubmitted) as refused:
                    self.store.owner_action('queue', self.target['agent_id'], 'Fictional request.',
                        str(uuid.uuid4()), self.agents, author='owner')
                self.assertIn('nothing was sent', str(refused.exception).lower())
                self.assertEqual(self.store._rows(), [])

    def test_scoped_check_in_and_native_quiet_guards_precede_any_claim(self):
        self.assertEqual(self.service.status(), dict(installed=True, ready=True))
        with self.assertRaises(peer_bridge.PeerError):
            self.service.authenticate('b' * 64)
        request_id = self.queue()
        self.f.change('status', 'CASCADE_RUN_STATUS_RUNNING')
        self.assertIsNone(self.service.poll())
        self.f.change('status', 'CASCADE_RUN_STATUS_IDLE')
        self.f.change('not_fully_idle', 1)
        self.assertIsNone(self.service.poll())
        self.f.change('not_fully_idle', 0)
        os.utime(self.f.path, (self.now - 9, self.now - 9))
        self.assertIsNone(self.service.poll())
        self.assertFalse(self.row(request_id)['launched'])
        self.age_log()
        self.assertEqual(self.service.poll()['request_id'], request_id)

    def test_two_simultaneous_polls_claim_only_one_owner_message_per_chat(self):
        first = self.queue()
        self.now += 0.1
        second = self.queue('Report another fictional result.')
        barrier, lock = threading.Barrier(2), threading.Lock()
        calls = 0
        target = self.service.target

        def rendezvous(value):
            nonlocal calls
            result = target(value)
            with lock:
                calls += 1
                waiting = calls <= 2
            if waiting:
                barrier.wait(timeout=10)
            return result

        with patch.object(self.service, 'target', side_effect=rendezvous), ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.service.poll(), range(2)))
        claims = [claim for claim in results if claim is not None]
        self.assertEqual(len(claims), 1)
        self.assertEqual(claims[0]['request_id'], first)
        self.assertFalse(self.row(second)['launched'])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 1)

    def test_unknown_delivery_is_never_claimed_again_and_report_replay_is_exact(self):
        request_id = self.queue()
        claim = self.service.poll()
        self.service.report(request_id, claim['token'], 'unknown')
        self.service.report(request_id, claim['token'], 'unknown')
        with self.assertRaises(peer_bridge.PeerError):
            self.service.report(request_id, claim['token'], 'accepted')
        with self.assertRaises(peer_bridge.PeerError):
            self.service.report(request_id, 'b' * 64, 'unknown')
        for _ in range(3):
            self.assertIsNone(self.service.poll())
        self.assertEqual(self.row(request_id)['state'], 'unknown')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 1)

    def test_bound_delivery_still_counts_in_the_one_per_chat_gate(self):
        first = self.queue(); claim = self.claim(first)
        self.assertEqual(self.row(first)['state'], 'queued', 'accepted is not a native binding')
        self.bound(claim); self.service.tick()
        self.assertEqual(self.row(first)['state'], 'awaiting_reply')
        public = next(row for row in self.store.snapshot()['requests'] if row['request_id'] == first)
        self.assertEqual(public['state'], 'awaiting_reply')
        second = self.queue('Fictional request waiting behind a bound delivery.')
        self.assertIsNone(self.service.poll())
        self.assertFalse(self.row(second)['launched'])
        self.assertEqual(self.row(second)['state'], 'sending')
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 1)

    def test_visible_answer_and_a_later_idle_read_are_both_required(self):
        request_id = self.queue(); claim = self.claim(request_id)
        self.service.tick()
        self.assertEqual(self.row(request_id)['state'], 'queued', 'idle before delivery is not completion')
        self.bound(claim); self.service.tick()
        self.assertEqual(self.row(request_id)['bound_turn'], 'step:1')
        self.assertEqual(self.row(request_id)['state'], 'awaiting_reply', 'binding shows waiting without claiming completion')
        self.f.change('last_modified_time', '2026-12-09 19:03:18+00:00')
        self.answer(request_id); self.service.tick()
        self.assertNotEqual(self.row(request_id)['state'], 'answered', 'the earlier idle snapshot cannot close capture')
        self.f.change('last_modified_time', '2026-12-09 19:03:19.369739+00:00')
        self.service.tick()
        row = self.row(request_id)
        self.assertEqual((row['state'], row['reply']), ('answered', 'The fictional parser passed.'))
        self.assertTrue(row['settled'])

    def test_system_step_requires_the_exact_wrapper_and_envelope(self):
        request_id = self.queue(); claim = self.claim(request_id)
        self.append(1, 'SYSTEM_MESSAGE', claim['envelope'], 'SYSTEM')
        self.answer(request_id); self.service.tick()
        self.assertIsNone(self.row(request_id)['ag_bound'])
        self.assertEqual(self.row(request_id)['state'], 'queued', 'an inexact wrapper cannot show delivered')

    def check_withheld_marker(self, marker):
        request_id = self.queue(); claim = self.claim(request_id); self.bound(claim)
        self.append(2, 'PLANNER_RESPONSE', marker(request_id) + '\nFictional answer.')
        self.service.tick()
        row = self.row(request_id)
        self.assertEqual(row['reply'], '')
        self.assertEqual(row['capture_disposition'], 'withheld')
        self.assertIn('marker did not match', row['error'])
        self.assertTrue(row['tracking_stopped'])

    def test_wrong_marker_withholds_the_reply(self):
        self.check_withheld_marker(lambda _: 'WATCH_REPLY ' + str(uuid.uuid4()))

    def test_duplicate_matching_markers_withhold_the_reply(self):
        self.check_withheld_marker(lambda request_id: ('WATCH_REPLY ' + request_id + '\n') * 2)

    def test_valid_marker_followed_by_a_malformed_marker_withholds_the_reply(self):
        self.check_withheld_marker(lambda request_id: 'WATCH_REPLY ' + request_id + '\nWATCH_REPLY wrong two words')

    def test_owner_input_after_the_bound_step_withholds_an_otherwise_matching_answer(self):
        request_id = self.queue(); claim = self.claim(request_id); self.bound(claim)
        self.service.tick()
        self.assertEqual(self.row(request_id)['state'], 'awaiting_reply')
        self.append(2, 'USER_INPUT', 'A separate fictional question.', 'USER_EXPLICIT')
        self.append(3, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + request_id + '\nFictional answer.')
        self.service.tick()
        row = self.row(request_id)
        self.assertEqual(row['state'], 'unknown')
        self.assertEqual(row['reply'], '')
        self.assertEqual(row['capture_disposition'], 'withheld')
        self.assertIn('mixed', row['error'])

    def test_cut_short_answer_requires_recovery_without_using_a_full_transcript(self):
        request_id = self.queue(); claim = self.claim(request_id); self.bound(claim)
        self.append(2, 'PLANNER_RESPONSE', 'Shortened fictional answer.', truncated_fields=['content'])
        full = self.f.path.with_name('transcript_full.jsonl')
        full.write_text(json.dumps(dict(step_index=2, type='PLANNER_RESPONSE', source='MODEL',
            content='WATCH_REPLY ' + request_id + '\nDo not use this fallback.')) + '\n', encoding='utf-8')
        self.service.tick()
        row = self.row(request_id)
        self.assertEqual(row['reply'], '')
        self.assertEqual(row['capture_disposition'], 'withheld')
        self.assertIn('truncated', row['error'])
        self.assertIn('requires recovery', row['error'])

    def test_truncated_tool_output_does_not_withhold_a_complete_model_answer(self):
        request_id = self.queue(); claim = self.claim(request_id); self.bound(claim)
        self.append(2, 'GENERIC', 'Shortened fictional tool output.', 'TOOL', truncated_fields=['content'])
        self.append(3, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + request_id + '\nComplete fictional answer.')
        self.service.tick()
        row = self.row(request_id)
        self.assertEqual((row['state'], row['reply']), ('answered', 'Complete fictional answer.'))

    def test_truncated_model_tool_step_waits_for_the_later_complete_answer(self):
        request_id = self.queue(); claim = self.claim(request_id); self.bound(claim)
        self.append(2, 'GENERIC', 'Shortened fictional tool output.', 'MODEL', truncated_fields=['content'])
        self.service.tick()
        self.assertEqual((self.row(request_id)['state'], self.row(request_id)['reply']), ('awaiting_reply', ''))
        self.assertFalse(self.row(request_id).get('tracking_stopped', False))
        self.append(3, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + request_id + '\nComplete fictional answer.')
        self.service.tick()
        self.assertEqual((self.row(request_id)['state'], self.row(request_id)['reply']),
                         ('answered', 'Complete fictional answer.'))

    def test_truncated_unfinished_planner_step_withholds_an_earlier_complete_answer(self):
        request_id = self.queue(); claim = self.claim(request_id); self.bound(claim)
        self.answer(request_id)
        with self.f.path.open('a', encoding='utf-8') as output:
            output.write(json.dumps(dict(step_index=3, type='PLANNER_RESPONSE', source='MODEL',
                status='WORKING', content='Shortened fictional answer.', truncated_fields=['content'])) + '\n')
        self.age_log()
        self.service.tick()
        row = self.row(request_id)
        self.assertEqual((row['state'], row['reply'], row['capture_disposition']), ('unknown', '', 'withheld'))
        self.assertTrue(row['tracking_stopped'])
        self.assertIn('requires recovery', row['error'])
        self.assertIn('truncated', row['error'])

    def test_delayed_delivery_keeps_checking_and_captures_an_answer_after_901_seconds(self):
        for evidence in ('accepted', 'bound', 'unknown'):
            with self.subTest(evidence=evidence):
                request_id = self.queue('Fictional slow answer: ' + evidence)
                self.now += 899  # Almost all the initial limit was spent waiting for a quiet chat.
                claim = self.service.poll()
                self.assertEqual(claim['request_id'], request_id)
                if evidence != 'bound':
                    self.service.report(request_id, claim['token'], evidence)
                self.bound(claim)
                self.service.tick()
                self.assertEqual(self.row(request_id)['state'], 'awaiting_reply')
                self.now += 2
                self.service.tick()
                row = self.row(request_id)
                self.assertEqual(row['state'], 'expired')
                self.assertEqual(row['error'], 'No matching reply yet. Motet will keep checking without resending.')
                self.assertFalse(row.get('tracking_stopped'))
                self.assertNotIn('capture_disposition', row)
                self.assertIsNone(self.service.poll(), 'expiry never reissues the consumed claim')
                self.answer(request_id)
                self.service.tick()
                row = self.row(request_id)
                self.assertEqual((row['state'], row['reply']), ('answered', 'The fictional parser passed.'))

    def test_never_handed_out_rows_still_expire_without_a_native_send(self):
        request_id = self.queue()
        self.now += 901
        self.assertIsNone(self.service.poll())
        row = self.row(request_id)
        self.assertEqual((row['state'], row['launched']), ('failed', False))
        self.assertIn('expired before delivery', row['error'])

    def test_expired_unknown_delivery_releases_a_quiet_chat_and_stops_older_capture(self):
        first = self.queue('Fictional first request.')
        claim = self.service.poll()
        self.service.report(first, claim['token'], 'unknown')
        self.bound(claim)
        self.now += 901
        self.service.tick()
        self.assertEqual(self.row(first)['state'], 'expired')
        self.assertFalse(self.row(first).get('tracking_stopped'))
        second = self.queue('Fictional second request.')
        os.utime(self.f.path, (self.now - 9, self.now - 9))
        self.assertIsNone(self.service.poll(), 'the quiet-chat guard still applies')
        self.age_log()
        next_claim = self.service.poll()
        self.assertIsNotNone(next_claim)
        self.assertEqual(next_claim['request_id'], second)
        stopped = self.row(first)
        self.assertTrue(stopped['tracking_stopped'])
        self.assertEqual(stopped['error'], 'A newer message was delivered; any later answer stays in the chat.')
        self.assertIsNone(self.service.poll(), 'the second claim is consumed once')
        self.answer(first)
        self.service.tick()
        self.assertEqual(self.row(first), stopped)
        self.assertEqual(self.row(second)['state'], 'queued')

    def replacement_capture(self):
        first = self.queue('Fictional older request.')
        old_claim = self.service.poll()
        self.service.report(first, old_claim['token'], 'unknown')
        self.bound(old_claim)
        self.now += 901
        second = self.queue('Fictional newer request.')
        new_claim = self.service.poll()
        self.assertEqual(new_claim['request_id'], second)
        self.bound(new_claim, index=3)
        return first, second

    def test_late_marker_for_the_same_pinned_chat_does_not_withhold_the_new_reply(self):
        first, second = self.replacement_capture()
        self.append(4, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + first + '\nFictional late answer.')
        self.service.tick()
        row = self.row(second)
        self.assertEqual((row['state'], row['error']), ('awaiting_reply', ''))
        self.assertFalse(row.get('tracking_stopped'))
        self.append(5, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + second + '\nFictional new answer.')
        self.service.tick()
        self.assertEqual((self.row(second)['state'], self.row(second)['reply']), ('answered', 'Fictional new answer.'))

    def test_unknown_marker_still_withholds_after_a_newer_delivery(self):
        _, second = self.replacement_capture()
        self.append(4, 'PLANNER_RESPONSE', 'WATCH_REPLY ' + str(uuid.uuid4()) + '\nFictional unknown answer.')
        self.service.tick()
        row = self.row(second)
        self.assertTrue(row['tracking_stopped'])
        self.assertEqual(row['capture_disposition'], 'withheld')
        self.assertEqual(row['reply'], '')
        self.assertIn('marker did not match', row['error'])

    def test_capture_does_not_read_beyond_ledger_retention(self):
        request_id = self.queue(); self.claim(request_id)
        self.now += peer_bridge.RETENTION + 1
        with patch.object(self.service, 'capture') as capture:
            self.service.tick()
            capture.assert_not_called()

    def test_late_helper_reports_preserve_the_specific_mixed_input_reason(self):
        for result in ('unknown', 'failed', 'accepted'):
            with self.subTest(result=result):
                request_id = self.queue('Fictional late report: ' + result)
                claim = self.service.poll(); self.bound(claim)
                self.append(2, 'USER_INPUT', 'Separate fictional input.', 'USER_EXPLICIT')
                self.now += 901
                self.service.tick()
                before = self.row(request_id)
                self.assertIn('mixed', before['error'])
                self.service.report(request_id, claim['token'], result)
                self.assertEqual(self.row(request_id), before)
                self.assertEqual(self.store.db.execute('SELECT result FROM antigravity_message_claims WHERE id=?',
                    (request_id,)).fetchone()[0], result)

    def test_a_title_rename_does_not_cancel_the_waiting_delivery(self):
        request_id = self.queue()
        self.f.change('title', 'Brook')
        renamed = self.f.directory.resolve(self.target['agent_id'], self.target['identity_revision'])
        self.assertEqual(renamed['name'], 'Brook')
        claim = self.claim(request_id); self.bound(claim); self.answer(request_id); self.service.tick()
        self.assertEqual(self.row(request_id)['state'], 'answered')

    def test_bridge_send_helper_claim_and_native_capture_publish_the_same_reply(self):
        with self.store.lock:
            credential = peer_bridge.initialize_service(self.store.db, {'providers': ['antigravity'], 'history_days': 'all'})
            credential = peer_bridge.service_credential(self.store.db, credential['credential_id'])
        request_id = str(uuid.uuid4())
        sent = self.store.shared.send(credential, self.target['agent_id'], self.target['identity_revision'],
            'Report the fictional bridge result.', request_id, 'Fictional requester')
        self.assertEqual(sent['target']['provider'], 'antigravity')
        claim = self.service.poll()
        self.assertIsNotNone(claim)
        self.assertEqual(claim['chat_id'], self.f.native_id)
        self.assertIn('UNVERIFIED', claim['envelope'])
        self.service.report(claim['request_id'], claim['token'], 'accepted')
        self.bound(claim); self.answer(claim['request_id'], 'The fictional bridge passed.'); self.service.tick()
        reply = self.store.shared.result(request_id)
        self.assertEqual((reply['state'], reply['reply']), ('answered', 'The fictional bridge passed.'))
        self.assertIsNone(self.service.poll())

    def test_explicit_owner_setup_adds_the_peer_provider_and_uses_the_bound_port(self):
        peer_bridge.initialize_service(self.store.db, {'providers': ['codex', 'claude'], 'history_days': 'all'})
        with self.http_fixture() as (port, install):
            status, value = self.http(port, '/antigravity-messages/setup',
                headers=(('X-Live-Room-Key', 'fictional-owner-key'),))
            self.assertEqual((status, value), (200, {'installed': True, 'ready': True}))
            install.assert_called_once_with(str(self.f.home), str(Path(server.HERE).parent), port)
        policy = json.loads(self.store.db.execute('SELECT policy FROM shared_bridge_service WHERE singleton=1').fetchone()[0])
        self.assertEqual(policy['providers'], ['codex', 'claude', 'antigravity'])
        self.assertIsNone(self.store.shared.directory)

    def test_peer_poll_waits_for_directory_reset_then_uses_the_rebuilt_directory(self):
        credential = peer_bridge.initialize_service(self.store.db, {'providers': ['antigravity'], 'history_days': 'all'})
        credential = peer_bridge.service_credential(self.store.db, credential['credential_id'])
        self.store.shared.send(credential, self.target['agent_id'], self.target['identity_revision'],
            'Fictional reset test.', str(uuid.uuid4()))
        self.store.shared.directory = None
        with patch.object(self.store.shared, 'ensure_directory') as ensure:
            self.assertIsNone(self.service.poll())
            ensure.assert_called_once()
        self.store.shared.directory = self.f.directory
        self.assertIsNotNone(self.service.poll())

    def test_directory_policy_reset_reuses_the_existing_refresh_thread(self):
        bridge = self.store.shared
        peer_bridge.initialize_service(self.store.db, {'providers': ['antigravity'], 'history_days': 'all'})
        bridge.directory_factory = Mock(return_value=self.f.directory)
        bridge.directory = None
        with patch.object(peer_bridge.threading, 'Thread') as thread:
            thread.return_value.is_alive.return_value = True
            bridge.ensure_directory()
            bridge.directory = None
            bridge.ensure_directory()
            thread.assert_called_once()
            thread.return_value.start.assert_called_once()
        bridge.directory_thread = None

    def test_setup_policy_uses_the_guarded_writer_and_sqlite_failure_is_503(self):
        peer_bridge.initialize_service(self.store.db, {'providers': ['codex'], 'history_days': 'all'})
        original = antigravity_messages.writer
        with self.http_fixture() as (port, _):
            headers = (('X-Live-Room-Key', 'fictional-owner-key'),)
            with patch.object(antigravity_messages, 'writer', wraps=original) as writer:
                self.assertEqual(self.http(port, '/antigravity-messages/setup', headers=headers)[0], 200)
                writer.assert_called_once_with(self.store.bridge_host)
            with patch.object(antigravity_messages, 'writer', side_effect=sqlite3.OperationalError('fictional contention')):
                status, text = self.http(port, '/antigravity-messages/setup', headers=headers)
                self.assertEqual((status, text), (503, 'Antigravity messaging setup unavailable.'))

    def test_http_owner_and_helper_credentials_are_not_interchangeable(self):
        scoped = 'a' * 64
        with self.http_fixture() as (port, install):
            for path, method in (('/antigravity-messages/status', 'GET'), ('/antigravity-messages/setup', 'POST')):
                for headers in ((), (('X-Live-Room-Key', scoped),), (('Authorization', 'Bearer ' + scoped),)):
                    with self.subTest(path=path, headers=len(headers)):
                        self.assertEqual(self.http(port, path, method=method, headers=headers)[0], 403)
            install.assert_not_called()
            for headers in ((('X-Live-Room-Key', 'fictional-owner-key'),),
                            (('Authorization', 'Bearer fictional-owner-key'),)):
                self.assertEqual(self.http(port, '/antigravity-messages/poll', headers=headers)[0], 403)
            owner = (('X-Live-Room-Key', 'fictional-owner-key'),)
            status, value = self.http(port, '/antigravity-messages/status', method='GET', headers=owner)
            self.assertEqual((status, value), (200, dict(installed=True, ready=True)))
            status, _ = self.http(port, '/antigravity-messages/setup', headers=owner)
            self.assertEqual(status, 200)
            self.assertEqual(install.call_count, 1)
            self.assertEqual(install.call_args.args[0], str(self.f.home))

    def test_http_helper_framing_refuses_bad_credentials_then_claims_and_reports_once(self):
        request_id = self.queue()
        key = 'a' * 64
        authorization = (('Authorization', 'Bearer ' + key),)
        with self.http_fixture() as (port, _):
            invalid = ((), (('Authorization', 'Bearer ' + 'b' * 64),),
                       (('Authorization', key),), (('Authorization', 'bearer ' + key),),
                       (('Authorization', 'Bearer  ' + key),), authorization + authorization,
                       authorization + (('Origin', 'http://127.0.0.1:' + str(port)),))
            for headers in invalid:
                with self.subTest(headers=headers):
                    self.assertEqual(self.http(port, '/antigravity-messages/poll', headers=headers)[0], 403)
                    self.assertFalse(self.row(request_id)['launched'])
            self.assertEqual(self.http(port, '/antigravity-messages/poll', headers=authorization,
                                       host='example.invalid')[0], 403)
            status, value = self.http(port, '/antigravity-messages/poll', headers=authorization)
            self.assertEqual(status, 200)
            claim = value['claim']; self.assertEqual(claim['request_id'], request_id)
            self.assertEqual(claim['chat_id'], self.f.native_id)
            body = dict(request_id=request_id, token=claim['token'], result='accepted')
            self.assertEqual(self.http(port, '/antigravity-messages/report', headers=authorization,
                                      body=dict(body, token='b' * 64))[0], 403)
            self.assertEqual(self.http(port, '/antigravity-messages/report', headers=authorization, body=body),
                             (200, {'ok': True}))
            self.assertEqual(self.http(port, '/antigravity-messages/poll', headers=authorization),
                             (200, {'claim': None}))
            self.assertEqual(self.row(request_id)['state'], 'queued')

    def test_owner_retirement_releases_an_unknown_peer_attempt_for_a_fresh_message(self):
        with self.store.lock:
            credential = peer_bridge.initialize_service(self.store.db, {'providers': ['antigravity'], 'history_days': 'all'})
            credential = peer_bridge.service_credential(self.store.db, credential['credential_id'])
        request_id = str(uuid.uuid4())
        self.store.shared.send(credential, self.target['agent_id'], self.target['identity_revision'],
                               'Report the fictional first result.', request_id)
        claim = self.service.poll()
        self.service.report(claim['request_id'], claim['token'], 'unknown')
        selected = peer_admin.inspect(self.store, {'request_id': request_id})
        self.assertTrue(selected['eligible'])
        retired = peer_admin.retire(self.store, dict(request_id=request_id, agent=self.target['agent_id'],
                                                    confirm=peer_admin.CONFIRM))
        self.assertEqual((retired['status'], retired['provider_outcome']), ('retired', 'unknown'))
        self.assertTrue(self.row(claim['request_id'])['tracking_stopped'])
        fresh_id = str(uuid.uuid4())
        sent = self.store.shared.send(credential, self.target['agent_id'], self.target['identity_revision'],
                                      'Report the fictional second result.', fresh_id)
        self.assertEqual(sent['state'], 'sending')
        fresh = self.service.poll()
        self.assertIsNotNone(fresh)
        self.assertNotEqual(fresh['request_id'], claim['request_id'])
        self.assertEqual(fresh['chat_id'], self.f.native_id)

    def claim_race(self, mutate):
        request_id = self.queue()
        original = antigravity_messages.writer
        calls = []

        @contextmanager
        def changed_before_writer(store):
            calls.append(True)
            mutate()
            with original(store) as proof:
                yield proof

        with patch.object(antigravity_messages, 'writer', changed_before_writer):
            self.assertIsNone(self.service.poll())
        self.assertEqual(calls, [True], 'the mutation runs after quiet evidence but before the claim writer')
        row = self.row(request_id)
        self.assertEqual((row['state'], row['launched']), ('sending', False))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 0)

    def test_native_append_between_quiet_proof_and_claim_writer_prevents_claim(self):
        self.claim_race(lambda: self.append(1, 'USER_INPUT', 'A new fictional question.', 'USER_EXPLICIT'))

    @unittest.skipIf(os.name == 'nt', 'Windows can refuse replacement while the proof handle is held')
    def test_native_replacement_between_quiet_proof_and_claim_writer_prevents_claim(self):
        def replace():
            raw = self.f.path.read_bytes()
            self.f.path.rename(self.f.path.with_name('previous.jsonl'))
            self.f.path.write_bytes(raw)
            self.age_log()
        self.claim_race(replace)

    def test_native_project_change_between_quiet_proof_and_claim_writer_prevents_claim(self):
        self.claim_race(lambda: self.f.change('project_id', str(uuid.uuid4())))

    def test_native_activity_between_quiet_proof_and_claim_writer_prevents_claim(self):
        def running():
            self.f.change('status', 'CASCADE_RUN_STATUS_RUNNING')
            self.f.change('not_fully_idle', 1)
        self.claim_race(running)

    def test_input_appended_after_capture_read_cannot_publish_the_stale_answer(self):
        request_id = self.queue(); claim = self.claim(request_id)
        self.bound(claim); self.answer(request_id)
        before = self.row(request_id)
        metadata = antigravity_messages.antigravity.messaging_metadata
        calls = []

        def changed_after_read(*args, **kwargs):
            result = metadata(*args, **kwargs)
            if not calls:
                calls.append(True)
                self.append(3, 'USER_INPUT', 'A separate fictional question.', 'USER_EXPLICIT')
            return result

        with patch.object(antigravity_messages.antigravity, 'messaging_metadata', side_effect=changed_after_read):
            self.service.tick()
        self.assertEqual(calls, [True])
        after = self.row(request_id)
        self.assertEqual(after['state'], 'queued')
        self.assertEqual(after['reply'], '')
        self.assertEqual(after['cursor'], before['cursor'], 'changed suffix evidence must be read again')
        self.assertEqual(after['ag_bound'], before['ag_bound'])
        self.assertEqual(after['ag_answer'], before['ag_answer'])
        self.service.tick()
        withheld = self.row(request_id)
        self.assertEqual(withheld['reply'], '')
        self.assertEqual(withheld['capture_disposition'], 'withheld')
        self.assertIn('mixed', withheld['error'])

    def test_claim_storage_refuses_temp_shadows_and_main_triggers(self):
        request_id = self.queue()
        for create, remove in (
                ('CREATE TEMP TABLE antigravity_message_claims (id TEXT, token TEXT, result TEXT)',
                 'DROP TABLE temp.antigravity_message_claims'),
                ('CREATE TEMP TABLE ANTIGRAVITY_MESSAGE_CLAIMS (id TEXT, token TEXT, result TEXT)',
                 'DROP TABLE temp.ANTIGRAVITY_MESSAGE_CLAIMS'),
                ('CREATE TRIGGER fictional_claim_trigger AFTER INSERT ON antigravity_message_claims BEGIN SELECT 1; END',
                 'DROP TRIGGER fictional_claim_trigger')):
            with self.subTest(schema=create):
                with self.store.lock, self.store.db:
                    self.store.db.execute(create)
                try:
                    self.assertIsNone(self.service.poll())
                    self.assertFalse(self.row(request_id)['launched'])
                    self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM main.antigravity_message_claims').fetchone()[0], 0)
                finally:
                    with self.store.lock, self.store.db:
                        self.store.db.execute(remove)

    def test_fallback_writer_requires_the_attachment_guard_to_be_neutral(self):
        self.assertIsNone(self.store._native_owner_runtime)
        guard = SimpleNamespace(require_schema=Mock(), require_neutral=Mock(side_effect=ValueError('Fictional guarded state.')))
        with patch.object(self.store, '_attachment_guard', guard):
            with self.assertRaisesRegex(ValueError, 'Fictional guarded state'):
                with antigravity_messages.writer(self.store):
                    self.fail('A non-neutral attachment guard must refuse before any claim write')
        guard.require_schema.assert_called_once_with()
        guard.require_neutral.assert_called_once_with()

    def test_production_and_replaced_adapters_are_explicitly_bound_to_the_shared_bridge(self):
        made = officer_messaging.MessagingStore(str(self.f.home / 'another-state'), str(self.f.home / 'sessions'))
        self.addCleanup(made.close)
        self.assertIs(made.antigravity.store, made.bridge_host)
        self.assertIs(made.shared.antigravity, made.antigravity)
        self.assertIs(made.antigravity.shared, made.shared)
        self.assertIs(self.store.shared.antigravity, self.service)
        self.assertIs(self.service.shared, self.store.shared)
        self.assertFalse(hasattr(made.bridge_host.requests, 'errors'))
        with self.assertRaises(AttributeError):
            getattr(made.bridge_host, 'antigravity')

    def test_request_rows_replacement_controls_the_real_helper_claim(self):
        request_id = self.queue()
        with patch.object(type(self.store.requests), 'rows', return_value=[]) as rows:
            self.assertIsNone(self.service.poll())
            self.assertTrue(rows.called)
        self.assertEqual((self.row(request_id)['state'], self.row(request_id)['launched']), ('sending', False))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 0)
        self.assertEqual(self.claim(request_id)['request_id'], request_id)

    def test_row_storage_guard_refusal_is_translated_and_retried_without_stopping_the_worker(self):
        request_id = self.queue()
        before = self.row(request_id)
        with patch.object(self.store, '_rows', side_effect=officer_messaging.OwnerGuardError('Fictional row protection.')):
            with self.assertRaises(RequestStorageError):
                self.service.tick()
            self.store.tick()
            self.assertFalse(self.store.worker_failed)
            with self.http_fixture() as (port, _):
                self.assertEqual(self.http(port, '/antigravity-messages/poll',
                    headers=(('Authorization', 'Bearer ' + 'a' * 64),)),
                    (503, {'error': 'Antigravity messaging unavailable.'}))
        self.assertEqual(self.row(request_id), before)
        claim = self.claim(request_id)
        self.bound(claim); self.answer(request_id)
        self.store.tick()
        self.assertFalse(self.store.worker_failed)
        self.assertEqual(self.row(request_id)['state'], 'answered')

    def test_save_storage_guard_refusal_rolls_back_the_claim_and_the_same_request_retries(self):
        request_id = self.queue()
        before = self.row(request_id)
        with patch.object(self.store, '_save', side_effect=officer_messaging.OwnerGuardError('Fictional save protection.')):
            with self.assertRaises(RequestStorageError):
                self.store.requests.save(before, commit=False, ordinary_proof=None)
            with self.http_fixture() as (port, _):
                self.assertEqual(self.http(port, '/antigravity-messages/poll',
                    headers=(('Authorization', 'Bearer ' + 'a' * 64),)), (200, {'claim': None}))
        self.assertEqual(self.row(request_id), before)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 0)
        self.assertEqual(self.claim(request_id)['request_id'], request_id)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 1)

    def test_writer_storage_guard_refusal_preserves_the_claim_and_owner_setup_outcomes(self):
        request_id = self.queue()
        before = self.row(request_id)
        peer_bridge.initialize_service(self.store.db, {'providers': ['codex'], 'history_days': 'all'})
        runtime = SimpleNamespace(ledger=SimpleNamespace(ordinary_writer=Mock(
            side_effect=officer_messaging.OwnerGuardError('Fictional writer protection.'))))
        with patch.object(self.store, '_native_owner_runtime', runtime):
            with self.assertRaises(RequestStorageError):
                with self.store.requests.writer():
                    self.fail('A refused writer cannot yield a proof.')
            with self.http_fixture() as (port, _):
                self.assertEqual(self.http(port, '/antigravity-messages/poll',
                    headers=(('Authorization', 'Bearer ' + 'a' * 64),)), (200, {'claim': None}))
                self.assertEqual(self.http(port, '/antigravity-messages/setup',
                    headers=(('X-Live-Room-Key', 'fictional-owner-key'),)),
                    (503, 'Antigravity messaging setup unavailable.'))
        self.assertEqual(self.row(request_id), before)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 0)
        self.assertEqual(self.claim(request_id)['request_id'], request_id)

    def test_claim_keeps_the_writer_proof_schema_check_and_save_in_one_transaction(self):
        request_id = self.queue()
        order, records = [], []
        proof = SimpleNamespace(eligible=True, record=lambda cursor: records.append(cursor.rowcount))

        @contextmanager
        def ordinary_writer():
            self.assertTrue(self.store.lock._is_owned())
            with peer_bridge.transaction(self.store.db):
                order.append('begin')
                yield proof
                order.append('commit')

        runtime = SimpleNamespace(ledger=SimpleNamespace(ordinary_writer=ordinary_writer))
        request_type = type(self.store.requests)
        save = request_type.save
        schema = antigravity_messages.schema

        def checked_schema(store):
            self.assertTrue(self.store.lock._is_owned())
            self.assertTrue(self.store.db.in_transaction)
            order.append('schema')
            return schema(store)

        def checked_save(requests, row, commit=True, ordinary_proof=None):
            self.assertFalse(commit)
            self.assertIs(ordinary_proof, proof)
            self.assertTrue(self.store.lock._is_owned())
            self.assertTrue(self.store.db.in_transaction)
            result = save(requests, row, commit=commit, ordinary_proof=ordinary_proof)
            with closing(sqlite3.connect(str(Path(self.store.state_dir) / 'officer-messages.sqlite3'))) as observer:
                previous = json.loads(observer.execute('SELECT data FROM requests WHERE id=?', (request_id,)).fetchone()[0])
                self.assertFalse(previous['launched'])
                self.assertEqual(observer.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 0)
            order.append('save')
            return result

        with patch.object(self.store, '_native_owner_runtime', runtime), \
                patch.object(antigravity_messages, 'schema', side_effect=checked_schema), \
                patch.object(request_type, 'save', checked_save):
            claim = self.service.poll()
        self.assertEqual(claim['request_id'], request_id)
        self.assertEqual(order, ['begin', 'schema', 'save', 'commit'])
        self.assertEqual(records, [1])
        self.assertFalse(self.store.db.in_transaction)
        self.assertTrue(self.row(request_id)['launched'])
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 1)
        with closing(sqlite3.connect(str(Path(self.store.state_dir) / 'officer-messages.sqlite3'))) as observer:
            saved = json.loads(observer.execute('SELECT data FROM requests WHERE id=?', (request_id,)).fetchone()[0])
            self.assertTrue(saved['launched'])
            self.assertEqual(observer.execute('SELECT COUNT(*) FROM antigravity_message_claims').fetchone()[0], 1)

    def owner_without_directory(self):
        self.store.shared.directory = None
        with patch.object(self.store.shared, 'ensure_directory', side_effect=AssertionError('Owner messages do not enable discovery')):
            capability = self.store.owner_capabilities(self.target['agent_id'], self.agents)
            self.assertTrue(capability['actions']['queue']['available'])
            self.assertTrue(self.store.snapshot()['available'])
            self.assertTrue(self.store.snapshot()['capabilities']['antigravity'])
            pin = self.service.owner_target(self.target['agent_id'])
            self.assertEqual(pin['identity_revision'], self.target['identity_revision'])
            self.assertEqual(pin['identity'], self.target['identity'])
            request_id = str(uuid.uuid4())
            self.store.owner_action('queue', self.target['agent_id'], 'Report the fictional owner result.',
                                    request_id, self.agents, author='owner')
            self.assertEqual(self.row(request_id)['directory_revision'], self.target['identity_revision'])
            claim = self.claim(request_id)
            self.bound(claim); self.answer(request_id, 'The fictional owner route passed.'); self.service.tick()
        self.assertIsNone(self.store.shared.directory)
        self.assertEqual((self.row(request_id)['state'], self.row(request_id)['reply']),
                         ('answered', 'The fictional owner route passed.'))

    def test_owner_queue_claim_and_capture_work_without_initializing_the_bridge(self):
        self.assertFalse(peer_bridge.shared_enabled(self.store.db))
        self.owner_without_directory()
        self.assertFalse(peer_bridge.shared_enabled(self.store.db))
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM shared_bridge_service').fetchone()[0], 0)

    def test_owner_messaging_does_not_opt_a_disabled_provider_into_peer_discovery(self):
        with self.store.lock:
            peer_bridge.initialize_service(self.store.db, {'providers': ['codex', 'claude'], 'history_days': 'all'})
        before = self.store.db.execute('SELECT * FROM shared_bridge_service').fetchall()
        self.owner_without_directory()
        self.assertEqual(self.store.db.execute('SELECT * FROM shared_bridge_service').fetchall(), before)
        policy = json.loads(self.store.db.execute('SELECT policy FROM shared_bridge_service').fetchone()[0])
        self.assertEqual(policy['providers'], ['codex', 'claude'])


if __name__ == '__main__':
    unittest.main()
